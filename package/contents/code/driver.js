// HyprKwin driver: binds the pure engine to KWin.
//
// A "space" is a virtual desktop on one output ("<desktopId>|<outputName>"),
// or the special workspace. Plasma stays in charge of desktops, activities,
// minimizing, fullscreen and maximizing; the driver only decides where tiled
// windows go and reacts when Plasma moves them.

var SPECIAL = "special";

// Scratchpads are Hyprland's special workspaces. The unnamed one is called
// "special"; extra ones are named in the settings page. Only one is ever on
// screen at a time, as in Hyprland.
function specialSpace(name) { return SPECIAL + ":" + name; }
function isSpecialSpace(space) { return String(space).indexOf(SPECIAL + ":") === 0; }

function createDriver(env) {
    var ws = env.workspace;
    var E = env.engine;
    var R = env.rules;
    var SC = env.shortcuts;

    var cfg = {};
    var rules = [];
    var ruleErrors = [];
    var lastActiveId = null;        // the tracked window that has the focus
    var prevActiveId = null;        // and the one before it
    var lastActivation = 0;         // when the focus last moved
    var submaps = {};               // name -> {name, key, binds}
    var activeSubmap = null;        // the submap the keyboard is in, if any
    var workspaceRules = {};        // workspace number -> rule
    // Layout choices from earlier sessions. Nothing is saved until they have
    // been read back, or the first save would wipe them.
    var layoutsRestored = false;
    var lastSavedLayouts = null;
    var ruledSpaces = {};           // spaces whose layout: rule has been applied
    var engine = E.createEngine({});
    var tracked = {};         // id -> state
    var syncing = 0;          // >0 while we mutate KWin state ourselves
    // name: the scratchpad currently on screen, or null when none is.
    var special = { name: null, screen: null };
    function specialShown() { return special.name !== null; }
    var previousDesktop = null;
    var lastAreas = "";
    var drag = null;          // {st, mode, last}
    var stopped = false;
    var reloads = 0;
    // Declared here, ahead of the functions that use them, for Plasma 6.8's
    // QML engine, which warns about any use before the declaration:
    // The divider slide (see slideDivider).
    var slidePhase = "idle";
    var holdShrinks = false;
    var slideQueue = null;
    var releasing = null;
    // Windows that grew in the current slide and have yet to take their new
    // size. Borders wait for them: the effect only knows a slide is under
    // way once one of them has, and a border moved before that would jump.
    var slideGrowers = null;
    var lastIconTiles = [];         // ids of the windows drawn as icon tiles
    var stageStrips = {};           // space -> {area, ids} of a stage layout on screen
    var lastDim = null;             // what the scratchpad has dimmed (see scratchpadDim)
    var stageScroll = {};           // space -> the first set its strip shows, when not all fit
    var stageReveal = {};           // space -> windows that just left its stage, to scroll into view
    var stageWheel = {};            // space -> wheel turned over its strip, short of a notch
    var lastStagePreviews = [];     // [{space, ids}] as drawn
    var zoomKeysOn = false;         // Escape held to zoom back out
    var keysOpen = false;           // the keys guide (Meta+K) is up
    var keysReturnTo = null;        // the window that had the focus before it
    var actions = null;             // action name -> function, filled in below

    // ---- helpers -----------------------------------------------------------

    function log() {
        if (!cfg.debug) return;
        env.log("HyprKwin: " + Array.prototype.join.call(arguments, " "));
    }

    function bool(v, d) {
        if (v === undefined || v === null || v === "") return d;
        return v === true || v === "true" || v === 1 || v === "1";
    }

    function num(v, d) {
        var n = parseFloat(v);
        return isNaN(n) ? d : n;
    }

    function idOf(w) {
        return w ? String(w.internalId) : "";
    }

    function stOf(w) {
        return w ? tracked[idOf(w)] : null;
    }

    // Every connection to KWin goes through here. A script's QML goes away
    // when KWin unloads it, but functions connected to KWin's signals from
    // JavaScript belong to KWin's shared script engine and would live on:
    // each upgrade used to leave the previous driver running beside the new
    // one, all of them fighting over the same windows. stop() undoes these,
    // and a stopped driver ignores anything already queued.
    var connections = [];
    function listen(signal, handler, owner) {
        var wrapped = function () {
            if (stopped) return;
            return handler.apply(null, arguments);
        };
        signal.connect(wrapped);
        connections.push({ signal: signal, handler: wrapped, owner: owner || null });
    }

    // A window's own connections go with it.
    function forgetConnections(owner) {
        connections = connections.filter(function (c) { return c.owner !== owner; });
    }

    function disconnectAll() {
        connections.forEach(function (c) {
            try { c.signal.disconnect(c.handler); } catch (e) { /* the window is gone */ }
        });
        connections = [];
    }

    function guarded(fn) {
        syncing++;
        try { fn(); } finally { syncing--; }
    }

    // The smallest rect holding both.
    function unite(a, b) {
        var x = Math.min(a.x, b.x), y = Math.min(a.y, b.y);
        return { x: x, y: y, width: Math.max(a.x + a.width, b.x + b.width) - x,
                 height: Math.max(a.y + a.height, b.y + b.height) - y };
    }

    function copyRect(r) {
        return { x: r.x, y: r.y, width: r.width, height: r.height };
    }

    function sameRect(a, b, tol) {
        tol = tol || 0;
        return !!a && !!b && Math.abs(a.x - b.x) <= tol && Math.abs(a.y - b.y) <= tol &&
            Math.abs(a.width - b.width) <= tol && Math.abs(a.height - b.height) <= tol;
    }

    function encloses(outer, inner) {
        return inner.x >= outer.x && inner.y >= outer.y &&
            inner.x + inner.width <= outer.x + outer.width && inner.y + inner.height <= outer.y + outer.height;
    }

    function contains(r, p) {
        return p.x >= r.x && p.x < r.x + r.width && p.y >= r.y && p.y < r.y + r.height;
    }

    function screens() {
        var list = ws.screenOrder && ws.screenOrder.length ? ws.screenOrder : ws.screens;
        var out = [];
        for (var i = 0; i < list.length; i++) if (!isPlaceholder(list[i])) out.push(list[i]);
        return out;
    }

    // With no monitor at all (the only one switched off, or asleep and
    // disconnected behind the lock screen), KWin puts every window on a
    // stand-in output until one comes back. It is not a monitor: it gets no
    // workspace and windows keep their places in the layout of the monitor
    // they came from, ready for its return.
    function isPlaceholder(output) {
        return !!output && /^Placeholder-\d+$/.test(String(output.name));
    }

    // Hyprland gives every monitor its own workspaces. KWin's virtual desktops
    // are global (its currentDesktopForScreen pair is a stub that still
    // switches every screen), so HyprKwin keeps the workspace each output
    // shows here: the focused output drives Plasma's current desktop, and
    // windows visible on the other outputs are put on all desktops so a
    // switch here leaves them where they are.
    var shown = {};                 // output name -> desktop id
    var formerShown = {};           // output name -> the desktop before that
    // Natively: what KWin showed on each screen when HyprKwin last looked or
    // told it. A difference from this is someone else's doing (the pager);
    // a difference from `shown` alone is ours, still to be passed on.
    var kwinShown = {};
    // The workspace on the monitor in use, while there were several: when
    // the others go away, that is the one to stay on.
    var focusedWorkspace = null;
    // Each activity remembers what every monitor showed on it, as KWin
    // remembers a current desktop per activity: switching back brings the
    // same workspaces up on the same monitors.
    var shownActivity = ws.currentActivity;
    var shownByActivity = {};       // activity id -> {shown, formerShown}

    function perOutput() {
        return !!cfg.perOutputWorkspaces && screens().length > 1;
    }

    // Plasma 6.7 can switch virtual desktops per screen by itself ("Switch
    // desktops independently for each screen"). When that is on, HyprKwin
    // hands its per-monitor workspaces to KWin instead of emulating them by
    // putting windows on all desktops, so the pager and Overview agree.
    function native() {
        return perOutput() && !!env.options && !!env.options.perOutputVirtualDesktops &&
            typeof ws.setCurrentDesktopForScreen === "function";
    }

    // Show a desktop on one screen: natively just that screen; otherwise by
    // moving Plasma's one current desktop.
    function pushDesktop(screen, d) {
        if (!d) return;
        if (native()) {
            if (screen && ws.currentDesktopForScreen(screen) !== d) {
                guarded(function () { ws.setCurrentDesktopForScreen(d, screen); });
            }
            if (screen) kwinShown[screen.name] = d.id;
        } else if (d !== ws.currentDesktop) {
            guarded(function () { ws.currentDesktop = d; });
        }
    }

    // The monitor the user is on: where the focused window is, since KWin's
    // own activeScreen can follow the pointer instead.
    function focusedScreen() {
        var act = stOf(ws.activeWindow);
        if (act && !act.special) {
            var space = engine.spaceOf(act.id);
            var p = (space && !isSpecialSpace(space)) ? parseSpace(space) : null;
            if (p && p.screen) return p.screen;
            if (act.w.output && !isPlaceholder(act.w.output)) return act.w.output;
        }
        if (ws.activeScreen && !isPlaceholder(ws.activeScreen)) return ws.activeScreen;
        return screens()[0] || null;
    }

    // ---- workspace rules ---------------------------------------------------

    function workspaceNumber(d) {
        var ds = ws.desktops;
        for (var i = 0; i < ds.length; i++) if (ds[i] === d) return i + 1;
        return 0;
    }

    function workspaceRuleFor(d) {
        return d ? (workspaceRules[workspaceNumber(d)] || null) : null;
    }

    // The monitor a workspace rule pins this workspace to, if any.
    function screenForWorkspace(d) {
        var r = workspaceRuleFor(d);
        return r && r.monitor ? screenForRule(r.monitor) : null;
    }

    // The workspace a monitor starts on, from "default:true".
    function defaultDesktopFor(screen, used) {
        for (var n in workspaceRules) {
            var r = workspaceRules[n];
            if (!r.isDefault) continue;
            if (r.monitor && screenForRule(r.monitor) !== screen) continue;
            var d = ensureDesktop(r.index);
            if (d && !used[d.id]) return d;
        }
        return null;
    }

    function desktopFor(screen) {
        if (screen && perOutput()) {
            var d = desktopById(shown[screen.name]);
            if (d) return d;
        }
        return ws.currentDesktop;
    }

    // The first workspace nobody is showing, creating one if we may.
    function freeDesktop(used, screen) {
        var ds = ws.desktops;
        for (var i = 0; i < ds.length; i++) {
            if (used[ds[i].id]) continue;
            var pinned = screen ? screenForWorkspace(ds[i]) : null;
            if (pinned && pinned !== screen) continue;
            return ds[i];
        }
        if (!cfg.autoCreateDesktops) return null;
        ws.createDesktop(ds.length, "");
        ds = ws.desktops;
        var made = ds[ds.length - 1];
        return (made && !used[made.id]) ? made : null;
    }

    // Remember what each output shows, forget outputs that went away, and
    // give a monitor we have not seen before a workspace of its own: a second
    // display comes up on workspace 2, as it would under Hyprland.
    function refreshShown() {
        var ss = screens(), live = {}, used = {};
        if (!perOutput() && focusedWorkspace) {
            // Down to one monitor: stay on the workspace you were using, as
            // the emulation always did by moving Plasma's current desktop
            // with the focus. (Natively the monitor left would otherwise
            // keep whatever it happened to show.)
            var keep = desktopById(focusedWorkspace);
            focusedWorkspace = null;
            if (keep && keep !== ws.currentDesktop) guarded(function () { ws.currentDesktop = keep; });
            // Our doing, not the pager's: when the other monitor comes back,
            // this one returns to its own workspace rather than adopting it.
            if (keep) ss.forEach(function (s) { kwinShown[s.name] = keep.id; });
        }
        var cur = ws.currentDesktop;
        if (native() && !syncing) {
            // KWin is the truth for what each screen shows: the pager or
            // Plasma's own shortcuts may have switched one.
            ss.forEach(function (s) {
                var kd = ws.currentDesktopForScreen(s);
                if (!kd) return;
                if (kwinShown[s.name] && kwinShown[s.name] !== kd.id && shown[s.name] !== kd.id) {
                    formerShown[s.name] = shown[s.name];
                    shown[s.name] = kd.id;
                }
                kwinShown[s.name] = kd.id;
            });
        }
        // The monitor being used comes first: it keeps its workspace, and
        // holds whatever workspace Plasma is on.
        var focused = focusedScreen();
        var order = ss.slice();
        if (focused) order = [focused].concat(order.filter(function (s) { return s !== focused; }));
        ss.forEach(function (s) { live[s.name] = true; });
        order.forEach(function (s) {
            var d = desktopById(shown[s.name]);
            if (d && !used[d.id]) used[d.id] = true;
            else shown[s.name] = null;
        });
        for (var name in shown) if (!live[name]) delete shown[name];
        order.forEach(function (s) {
            if (shown[s.name]) return;
            var d = null;
            if (s === focused || !cfg.perOutputWorkspaces || ss.length < 2) d = used[cur.id] ? null : cur;
            if (!d) d = defaultDesktopFor(s, used);
            if (!d) d = freeDesktop(used, s) || cur;
            log("monitor", s.name, "shows workspace", d.name || d.id);
            shown[s.name] = d.id;
            used[d.id] = true;
        });
        if (native()) ss.forEach(function (s) { pushDesktop(s, desktopById(shown[s.name])); });
        if (perOutput() && focused) focusedWorkspace = shown[focused.name] || null;
        if (perOutput()) gatherShown(ss);
    }

    // A workspace on show brings its windows with it. A workspace's windows
    // live on the monitor it was last shown on; shown on another one instead
    // (the pager, a monitor coming or going), they would stay behind, hidden
    // there — or, emulated, drawn over that monitor's own workspace, since
    // theirs is now Plasma's current desktop (issue #1).
    function gatherShown(ss) {
        var showing = {};
        ss.forEach(function (s) { if (shown[s.name]) showing[shown[s.name]] = s; });
        ss.forEach(function (from) {
            var here = desktopById(shown[from.name]);
            for (var id in showing) {
                var to = showing[id];
                if (to === from) continue;
                var d = desktopById(id);
                if (!d || d === here) continue;
                var space = spaceFor(d, from);
                var moved = engine.windows(space);
                var floating = [];
                for (var wid in tracked) {
                    var st = tracked[wid];
                    if (st.desktop === d.id && !isTiled(st) && !st.pinned && !st.special && st.w.output === from) floating.push(st);
                }
                if (!moved.length && !floating.length) continue;
                log("workspace", d.id, "shown on", to.name, "- its windows follow from", from.name);
                if (moved.length) {
                    engine.moveSpace(space, spaceFor(d, to));
                    carryRuled(space, spaceFor(d, to));
                    moved.forEach(function (wid) { if (tracked[wid]) syncDesktop(tracked[wid]); });
                }
                floating.forEach(function (st) { guarded(function () { ws.sendClientToScreen(st.w, to); }); });
            }
        });
    }

    // The activity changed: put away what the monitors showed on the old one
    // and bring back what they showed on this one. KWin switches to the
    // desktop it remembers for the activity first, before saying the activity
    // changed; that is not the user switching workspace on the monitor they
    // are on, so it must not count as one.
    function activityChanged() {
        var now = ws.currentActivity;
        if (now === shownActivity) return false;
        if (shownActivity) shownByActivity[shownActivity] = { shown: copyMap(shown), formerShown: copyMap(formerShown) };
        shownActivity = now;
        var saved = shownByActivity[now];
        if (saved && perOutput()) {
            screens().forEach(function (s) {
                if (desktopById(saved.shown[s.name])) shown[s.name] = saved.shown[s.name];
                if (saved.formerShown[s.name]) formerShown[s.name] = saved.formerShown[s.name];
            });
        }
        if (native()) {
            // Whatever KWin has just done to the screens was its own part of
            // the switch: ours wins, and is passed back to it.
            screens().forEach(function (s) {
                var kd = ws.currentDesktopForScreen(s);
                if (kd) kwinShown[s.name] = kd.id;
            });
        } else if (perOutput()) {
            var screen = ws.activeScreen || focusedScreen();
            var d = screen ? desktopById(shown[screen.name]) : null;
            if (d && d !== ws.currentDesktop) guarded(function () { ws.currentDesktop = d; });
        }
        log("activity", now, "shows", JSON.stringify(shown));
        return true;
    }

    // After an activity switch KWin may leave nothing focused (or something
    // it is about to hide): take up where you left off on this activity, on
    // the monitor you are on.
    function focusAfterActivity() {
        var w = ws.activeWindow;
        if (w && onCurrentActivity(w) && kwinVisible(w)) return;
        var screen = ws.activeScreen || screens()[0];
        if (!screen) return;
        var id = engine.lastFocused(spaceFor(desktopFor(screen), screen), true);
        if (id && tracked[id]) activate(tracked[id].w);
    }

    function copyMap(m) {
        var out = {};
        for (var k in m) out[k] = m[k];
        return out;
    }

    // Put every window on the Plasma desktop that makes it visible where
    // HyprKwin wants it. Windows shown on an output other than the focused
    // one go on all desktops, so switching workspace here does not disturb
    // them; the rest sit on their own workspace, which Plasma then hides.
    // Whether KWin itself would draw a window right now. A client on a hidden
    // desktop ignores the geometry we send it, so the layout has to know.
    function kwinVisible(w) {
        if (w.minimized) return false;
        if (w.onAllDesktops) return true;
        var showing = native() && w.output ? ws.currentDesktopForScreen(w.output) : ws.currentDesktop;
        for (var i = 0; i < w.desktops.length; i++) if (w.desktops[i] === showing) return true;
        return false;
    }

    function syncWorkspaces() {
        if (!perOutput()) {
            releaseAutoPins();
            return;
        }
        if (native()) {
            // KWin shows each screen's own desktop, so every window simply
            // lives on its workspace — no pinning to all desktops.
            var moved = false;
            guarded(function () {
                for (var id in tracked) {
                    var st = tracked[id], w = st.w;
                    if (st.special || st.pinned || (w.onAllDesktops && !st.autoPinned)) continue;
                    var d = desktopById(st.desktop);
                    if (!d) continue;
                    // A window on its way to another monitor: KWin still
                    // counts it on the old one for a moment. On neither
                    // desktop would it be hidden (and lose the focus), so it
                    // is on all of them until it arrives.
                    var space = engine.spaceOf(id);
                    var p = (space && !isSpecialSpace(space)) ? parseSpace(space) : null;
                    var arrived = !p || !p.screen || !w.output || p.screen === w.output;
                    if (!arrived) {
                        if (!w.onAllDesktops) { w.onAllDesktops = true; moved = true; }
                        st.autoPinned = true;
                        continue;
                    }
                    var landed = st.autoPinned;
                    if (st.autoPinned) {
                        st.autoPinned = false;
                        if (w.onAllDesktops) { w.onAllDesktops = false; moved = true; }
                    }
                    if (w.desktops.length !== 1 || w.desktops[0] !== d) {
                        w.desktops = [d];
                        moved = true;
                    }
                    // Focused while still on its way, it left KWin's active
                    // screen behind; activating it again now that it is here
                    // brings the active screen (and so Plasma's current
                    // desktop, and where new windows open) over with it.
                    if (landed && w === ws.activeWindow) {
                        ws.activeWindow = null;
                        ws.activeWindow = w;
                    }
                }
            });
            if (moved) schedule();
            return;
        }
        var cur = ws.currentDesktop;
        var changed = false;
        guarded(function () {
            for (var id in tracked) {
                var st = tracked[id], w = st.w;
                if (st.special || st.pinned || !w.output) continue;
                var mine = desktopById(st.desktop) || cur;
                // Where we have put it, not where KWin has it yet: a window
                // that is on its way to another monitor still reports the old
                // one until the client has caught up.
                var space = engine.spaceOf(id);
                var p = (space && !isSpecialSpace(space)) ? parseSpace(space) : null;
                var here = desktopFor((p && p.screen) || w.output);
                // On show on its monitor: on all desktops, even when it is on
                // Plasma's current one, so that focus crossing to another
                // monitor (which moves the current desktop) slides nothing.
                // A real switch on this monitor unpins first (releaseShown).
                if (mine === here) {
                    if (!w.onAllDesktops) { w.onAllDesktops = true; changed = true; }
                    st.autoPinned = true;
                    continue;
                }
                // Hidden, but its own workspace is the one on show elsewhere:
                // park it on this output's workspace or Plasma would draw it.
                var target = (mine !== here && mine === cur) ? here : mine;
                // Parking the active window would make KWin switch desktop to
                // follow it; leave it be until it settles.
                if (target !== mine && w === ws.activeWindow) continue;
                st.autoPinned = false;
                if (w.onAllDesktops) { w.onAllDesktops = false; changed = true; }
                if (w.desktops.length !== 1 || w.desktops[0] !== target) {
                    w.desktops = [target];
                    changed = true;
                }
            }
        });
        // A window only takes a new size once KWin is actually showing it, so
        // lay out again on the next tick.
        if (changed) schedule();
    }

    // Before a workspace switch on one monitor in the emulation: its windows,
    // on all desktops while on show, go back on their own workspace. They are
    // on the current desktop, so nothing changes on screen, and the switch
    // then slides them out as Plasma would.
    function releaseShown(screen) {
        if (!screen) return;
        var cur = ws.currentDesktop;
        guarded(function () {
            for (var id in tracked) {
                var st = tracked[id], w = st.w;
                if (!st.autoPinned || st.special || st.pinned) continue;
                var space = engine.spaceOf(id);
                var p = (space && !isSpecialSpace(space)) ? parseSpace(space) : null;
                if (((p && p.screen) || w.output) !== screen) continue;
                var mine = desktopById(st.desktop);
                if (mine !== cur) continue;
                st.autoPinned = false;
                w.onAllDesktops = false;
                w.desktops = [mine];
            }
        });
    }

    // A monitor went away (or the setting was turned off): windows we had
    // pinned to keep them visible there go back on their own workspace.
    function releaseAutoPins() {
        var any = false;
        guarded(function () {
            for (var id in tracked) {
                var st = tracked[id], w = st.w;
                if (!st.autoPinned) continue;
                st.autoPinned = false;
                if (st.special || st.pinned) continue;
                var d = desktopById(st.desktop);
                if (w.onAllDesktops) { w.onAllDesktops = false; any = true; }
                if (d && (w.desktops.length !== 1 || w.desktops[0] !== d)) { w.desktops = [d]; any = true; }
            }
        });
        if (any) schedule();
    }

    // The workspace a window joins when it appears, or lands on an output.
    function desktopIdFor(w) {
        var here = desktopFor(w.output);
        if (!perOutput() || w.onAllDesktops || !w.desktops || w.desktops.length !== 1) {
            return here ? here.id : ws.currentDesktop.id;
        }
        // Opening "on the current desktop" really means "here", which on a
        // second monitor is whatever that monitor is showing.
        var d = w.desktops[0];
        return (d === ws.currentDesktop && here) ? here.id : d.id;
    }

    function spaceFor(desktop, screen) {
        return desktop.id + "|" + screen.name;
    }

    function screenByName(name) {
        var ss = screens();
        for (var i = 0; i < ss.length; i++) if (ss[i].name === name) return ss[i];
        return null;
    }

    function desktopById(id) {
        var ds = ws.desktops;
        for (var i = 0; i < ds.length; i++) if (ds[i].id === id) return ds[i];
        return null;
    }

    function parseSpace(space) {
        var i = space.lastIndexOf("|");
        return { desktop: desktopById(space.slice(0, i)), screen: screenByName(space.slice(i + 1)) };
    }

    function workArea(screen, desktop) {
        return copyRect(ws.clientArea(env.maximizeArea, screen, desktop));
    }

    function onCurrentActivity(w) {
        var acts = w.activities;
        return !acts || acts.length === 0 || acts.indexOf(ws.currentActivity) >= 0;
    }

    function onVisibleDesktop(w) {
        if (w.onAllDesktops) return true;
        var d = desktopFor(w.output);
        for (var i = 0; i < w.desktops.length; i++) if (w.desktops[i] === d) return true;
        return false;
    }

    function isMaximized(w) {
        return w.maximizeMode !== undefined && w.maximizeMode !== 0;
    }

    // ---- configuration -----------------------------------------------------

    // The settings page stores these as the index of a combo box.
    var LAYOUT_NAMES = ["dwindle", "master", "monocle", "scrolling", "stage"];
    var ORIENTATION_NAMES = ["left", "right", "top", "bottom", "center"];

    // 0: let Plasma draw title bars (no overlays at all)
    // 1: hide title bars, draw our own border
    // 2: hide title bars, no focus indicator
    var INDICATOR_DECORATIONS = 0, INDICATOR_BORDER = 1;

    // The settings page's colour buttons save KConfig's "r,g,b[,a]" form;
    // QML wants "#aarrggbb". Hex and colour names pass through.
    function colour(value, fallback) {
        var v = String(value || "").trim();
        var m = /^(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*(\d{1,3}))?$/.exec(v);
        if (m) {
            var hex = function (n) { n = Math.max(0, Math.min(255, parseInt(n, 10))); return (n < 16 ? "0" : "") + n.toString(16); };
            return "#" + hex(m[4] === undefined ? 255 : m[4]) + hex(m[1]) + hex(m[2]) + hex(m[3]);
        }
        return v || fallback;
    }

    // A StringList setting as plain strings, however KWin hands it over.
    function nameList(list) {
        var items = [];
        if (list && typeof list === "object" && list.length !== undefined) {
            for (var i = 0; i < list.length; i++) items.push(String(list[i]));
        } else if (list) {
            items = splitConfigList(String(list));
        }
        return items.map(function (n) { return n.trim(); }).filter(function (n) { return n !== ""; });
    }

    // The settings page keeps rules as a list, one per row; configs from
    // before it did kept them as newline-separated text. Both are read.
    function ruleText(list, legacy) {
        var items = [];
        if (list && typeof list === "object" && list.length !== undefined) {
            for (var i = 0; i < list.length; i++) items.push(String(list[i]));
        } else if (list) {
            items = splitConfigList(String(list));
        }
        var text = items.join("\n");
        legacy = String(legacy || "");
        if (legacy) text = text ? text + "\n" + legacy : legacy;
        return text;
    }

    // KConfig's list form (items separated by commas, "\," for a comma in an
    // item), for when a list comes back as a single string.
    function splitConfigList(text) {
        var out = [], cur = "";
        for (var i = 0; i < text.length; i++) {
            var c = text.charAt(i);
            if (c === "\\" && i + 1 < text.length) { cur += text.charAt(++i); continue; }
            if (c === ",") { out.push(cur); cur = ""; continue; }
            cur += c;
        }
        out.push(cur);
        return out.filter(function (x) { return x.trim() !== ""; });
    }

    function loadConfig() {
        var rc = env.readConfig;
        var indicator = num(rc("FocusIndicator", -1), -1);
        if (indicator < 0) {
            // Older configs only had a "hide title bars" switch.
            indicator = bool(rc("HideTitleBars", true), true) ? INDICATOR_BORDER : INDICATOR_DECORATIONS;
        }
        // 0: follow the colour scheme, 1: custom colour. The old boolean is
        // still honoured so existing configs keep their look.
        var activeSource = num(rc("ActiveBorderSource", -1), -1);
        if (activeSource < 0) activeSource = bool(rc("UseAccentColor", true), true) ? 0 : 1;
        var base = num(rc("GapsOut", 10), 10);
        function side(k) { var v = num(rc(k, -1), -1); return v < 0 ? base : v; }
        cfg = {
            gapsIn: num(rc("GapsIn", 5), 5),
            gapsOut: {
                left: side("GapsOutLeft"),
                top: side("GapsOutTop"),
                right: side("GapsOutRight"),
                bottom: side("GapsOutBottom"),
            },
            splitRatio: num(rc("SplitRatio", "1.0"), 1.0),
            splitWidthMultiplier: num(rc("SplitWidthMultiplier", "1.0"), 1.0),
            preserveSplit: bool(rc("PreserveSplit", true), true),
            forceSplit: num(rc("ForceSplit", 2), 2),
            noGapsWhenOnly: bool(rc("NoGapsWhenOnly", false), false),
            groupBarHeight: num(rc("GroupBarHeight", 22), 22),
            groupBarGap: 2,
            focusIndicator: indicator,
            borderOnUndecorated: bool(rc("BorderOnUndecorated", true), true),
            activeBorderSource: activeSource,
            inactiveBorderSource: num(rc("InactiveBorderSource", 0), 0),
            startOnFirstDesktop: bool(rc("StartOnFirstDesktop", true), true),
            tileDialogs: bool(rc("TileDialogs", false), false),
            dragToRetile: bool(rc("DragToRetile", true), true),
            borderSize: num(rc("BorderSize", 2), 2),
            borderRadius: num(rc("BorderRadius", 0), 0),
            hideFloatingTitleBars: bool(rc("HideFloatingTitleBars", false), false),
            activeBorderColor: colour(rc("ActiveBorderColor", "#33ccff"), "#33ccff"),
            inactiveBorderColor: colour(rc("InactiveBorderColor", "#595959"), "#595959"),
            activeBorderColor2: colour(rc("ActiveBorderColor2", "#00ff99"), "#00ff99"),
            borderGradientAngle: num(rc("BorderGradientAngle", 45), 45),
            borderGradientSpin: Math.max(0, num(rc("BorderGradientSpin", 0), 0)),
            activeOpacity: Math.max(0.1, Math.min(1, num(rc("ActiveOpacity", "1.0"), 1.0))),
            inactiveOpacity: Math.max(0.1, Math.min(1, num(rc("InactiveOpacity", "1.0"), 1.0))),
            showInactiveBorders: bool(rc("ShowInactiveBorders", false), false),
            focusFollowsMouse: bool(rc("FocusFollowsMouse", false), false),
            autoCreateDesktops: bool(rc("AutoCreateDesktops", true), true),
            defaultLayout: LAYOUT_NAMES[num(rc("DefaultLayout", 0), 0)] || "dwindle",
            columnWidth: Math.max(0.1, Math.min(1, num(rc("ColumnWidth", "0.5"), 0.5))),
            stageSide: num(rc("StageSide", 0), 0) === 1 ? "right" : "left",
            stageWidth: Math.max(80, Math.min(600, num(rc("StageWidth", 220), 220))),
            stageGap: Math.max(-1, Math.min(200, num(rc("StageGap", -1), -1))),
            previewQuality: Math.max(1, Math.min(4, num(rc("PreviewQuality", 3), 3))),
            masterFactor: Math.max(0.05, Math.min(0.95, num(rc("MasterFactor", "0.55"), 0.55))),
            masterCount: Math.max(1, num(rc("MasterCount", 1), 1)),
            masterOrientation: ORIENTATION_NAMES[num(rc("MasterOrientation", 0), 0)] || "left",
            masterNewIsMaster: bool(rc("MasterNewIsMaster", false), false),
            perOutputWorkspaces: bool(rc("PerOutputWorkspaces", true), true),
            focusOnActivate: bool(rc("FocusOnActivate", true), true),
            focusNeighbourOnClose: bool(rc("FocusNeighbourOnClose", true), true),
            // Hyprland moves the pointer to a window focused from the
            // keyboard, unless cursor:no_warps is set.
            pointerFollowsFocus: bool(rc("PointerFollowsFocus", true), true),
            warnKeyConflicts: bool(rc("WarnKeyConflicts", true), true),
            animationsNotice: bool(rc("AnimationsNotice", true), true),
            // Tiles narrower or shorter than this show as their app's icon
            // until zoomed into (0: never).
            iconBelow: Math.max(0, num(rc("IconBelow", 120), 120)),
            // While zoomed in, Escape zooms back out (it is taken from apps
            // for as long as the zoom lasts).
            zoomEscape: bool(rc("ZoomEscape", false), false),
            layoutOsd: bool(rc("LayoutOsd", true), true),
            stageKeepOrder: bool(rc("StageKeepOrder", false), false),
            // How long that message stays up; not in the settings page.
            osdDuration: Math.max(200, num(rc("OsdDuration", 1200), 1200)),
            slideDivider: bool(rc("SlideDivider", false), false),
            // How long a shrinking window keeps its old size while the
            // animations effect slides the divider over it (the effect's
            // slide takes 180ms).
            slideHold: Math.max(0, num(rc("SlideHold", 220), 220)),
            specialMargin: num(rc("SpecialMargin", 40), 40),
            // How much the windows behind an open scratchpad are darkened,
            // in percent (Hyprland's dim_special); the animations effect
            // does the darkening.
            specialDim: Math.max(0, Math.min(100, num(rc("SpecialDim", 0), 0))),
            // Names for the extra scratchpads, in the order their shortcuts
            // are numbered. Unnamed slots still work, as "scratchpad N".
            scratchpadNames: nameList(rc("ScratchpadNames", "")),
            resizeStep: num(rc("ResizeStep", 100), 100),
            windowRules: ruleText(rc("WindowRuleList", ""), rc("WindowRules", "")),
            workspaceRules: ruleText(rc("WorkspaceRuleList", ""), ""),
            submaps: ruleText(rc("SubmapList", ""), ""),
            debug: bool(rc("Debug", false), false),
            // Also log the state dump; the test sandbox reads it from there.
            stateToLog: bool(rc("StateToLog", false), false),
            // Set by tools/install.sh just before it reloads the script.
            reloadedAt: num(rc("ReloadedAt", 0), 0),
        };
        engine.setConfig(cfg);
        var parsed = R.parseRules(cfg.windowRules + "\n" + R.DEFAULT_RULES.join("\n"));
        rules = parsed.rules;
        ruleErrors = parsed.errors;
        var spaces = R.parseWorkspaceRules(cfg.workspaceRules);
        workspaceRules = spaces.rules;
        // A changed rule applies again, even to a space that has one already.
        ruledSpaces = {};
        spaces.errors.forEach(function (e) { ruleErrors.push("workspace rule, " + e); });
        loadSubmaps();
        ruleErrors.forEach(function (e) { env.log("HyprKwin rule error: " + e); });
    }

    // ---- window classification --------------------------------------------

    function trackable(w) {
        if (!w || w.deleted || !w.managed) return false;
        if (w.specialWindow || w.popupWindow || w.desktopWindow || w.dock) return false;
        if (w.inputMethod || w.lockScreen || w.outline) return false;
        // The login splash covers the screen for a few seconds: tiling it
        // squeezes it into a tile and makes the session wait on it.
        if (isSplash(w)) return false;
        // KWin-internal windows (including our own overlays) have no owner.
        if (w.pid <= 0 && !w.resourceClass) return false;
        return !!(w.normalWindow || w.dialog || w.utility);
    }

    var OVERLAY_TITLE = "HyprKwin overlay";

    // Plasma's login splash (ksplashqml). Matched by window class, since it
    // may not carry the splash window type and belongs to no desktop or
    // activity of its own.
    function isLoginSplash(w) {
        return !!w && String(w.resourceClass) === "ksplashqml";
    }

    // Any splash window: the login splash, or an app's own (GIMP, LibreOffice).
    function isSplash(w) {
        return !!w && (!!w.splash || isLoginSplash(w));
    }

    function isOverlay(w) {
        return !!w && w.pid <= 0 && String(w.caption) === OVERLAY_TITLE;
    }

    // Keep our border/tab-bar windows out of the task manager, pager,
    // Alt+Tab and Overview.
    function hideOverlay(w) {
        if (!w || w.pid > 0 || String(w.caption) !== OVERLAY_TITLE) return;
        if (!w.skipTaskbar) w.skipTaskbar = true;
        if (!w.skipPager) w.skipPager = true;
        if (!w.skipSwitcher) w.skipSwitcher = true;
        // KWin decorates script windows despite FramelessWindowHint, which
        // forces a thin strip up to the decoration's minimum size.
        if (!w.noBorder) w.noBorder = true;
    }

    function fixedSize(w) {
        var mn = w.minSize, mx = w.maxSize;
        return mn && mx && mn.width > 0 && mn.height > 0 && mn.width === mx.width && mn.height === mx.height;
    }

    // wl-clipboard opens a short-lived window to reach the clipboard, on every
    // selection when a clipboard syncer (VirtualBox's shared clipboard) runs
    // it. Tiled, each one took the stage.
    var HELPER_CLASSES = ["wl-clipboard", "wl-copy", "wl-paste"];
    function isHelperWindow(w) {
        return HELPER_CLASSES.indexOf(String(w.resourceClass || "").toLowerCase()) >= 0 ||
               HELPER_CLASSES.indexOf(String(w.caption || "")) >= 0;
    }

    function shouldTile(st) {
        var w = st.w;
        if (st.floating || st.pinned) return false;
        if (isHelperWindow(w)) return false;
        if (!w.resizeable || !w.moveable || fixedSize(w)) return false;
        if (st.ruleTile) return true;
        // Apps mark these in different ways: a Qt "dialog" often arrives as a
        // transient normal window. Modal ones always float.
        if (cfg.tileDialogs && !w.modal && !w.skipTaskbar) return true;
        if (!w.normalWindow || w.transient || w.modal || w.skipTaskbar) return false;
        return true;
    }

    // Tiles a window that should be tiled but is not, and that the user did not
    // float: it opened before KWin gave it a monitor or desktop. Returns whether
    // it did.
    function retileStray(st, why) {
        if (!st || isTiled(st) || st.floating || st.pinned || st.special) return false;
        var w = st.w;
        if (w.minimized || w.fullScreen || !shouldTile(st) || !spaceOfWindow(st)) return false;
        log("re-tiling stray window", w.caption, "(" + why + ")");
        return tile(st);
    }

    function spaceOfWindow(st) {
        if (st.special) return specialSpace(st.special);
        var w = st.w;
        if (!w.output || isPlaceholder(w.output)) return null;
        if (perOutput() && !st.pinned) {
            var d = desktopById(st.desktop);
            return d ? spaceFor(d, w.output) : null;
        }
        if (w.onAllDesktops || !w.desktops || w.desktops.length !== 1) return null;
        return spaceFor(w.desktops[0], w.output);
    }

    function isTiled(st) {
        return !!st && engine.has(st.id);
    }

    // Whether a window currently takes part in the layout of its space.
    function visible(id) {
        var st = tracked[id];
        if (!st) return false;
        var w = st.w;
        if (w.minimized) return false;
        if (st.special) return st.special === special.name;
        return onCurrentActivity(w);
    }

    // ---- tiling state transitions ------------------------------------------

    function setTiledDecoration(st, tiled) {
        var w = st.w;
        var hide = st.ruleNoBorder || (tiled ? cfg.focusIndicator !== INDICATOR_DECORATIONS : cfg.hideFloatingTitleBars);
        if (hide) {
            if (st.origNoBorder === undefined) st.origNoBorder = w.noBorder;
            if (!w.noBorder) w.noBorder = true;
        } else if (st.origNoBorder !== undefined) {
            if (w.noBorder !== st.origNoBorder) w.noBorder = st.origNoBorder;
            st.origNoBorder = undefined;
        }
    }

    function tile(st, opts) {
        var space = spaceOfWindow(st);
        if (!space) {
            var w0 = st.w;
            log("cannot tile yet, no workspace for", w0.caption, "output:", w0.output ? w0.output.name : "-",
                "desktops:", w0.desktops ? w0.desktops.length : "-", "onAll:", w0.onAllDesktops);
            return false;
        }
        var w = st.w;
        opts = opts || {};
        if (!opts.cursor) opts.cursor = ws.cursorPos;
        engine.add(st.id, space, opts);
        if (isMaximized(w)) w.setMaximize(false, false);
        setTiledDecoration(st, true);
        st.placed = null;
        log("tile", w.caption, "->", space);
        return true;
    }

    function untile(st) {
        if (!isTiled(st)) return;
        log("untile", st.w.caption);
        engine.detach(st.id);
        setTiledDecoration(st, false);
        st.placed = null;
    }

    function centeredRect(st, screen) {
        var w = st.w;
        var area = workArea(screen || w.output, desktopFor(screen || w.output));
        var size = st.natural || { width: w.width, height: w.height };
        var width = Math.min(size.width, area.width * 0.9), height = Math.min(size.height, area.height * 0.9);
        if (width < 200 || height < 150) { width = area.width * 0.6; height = area.height * 0.6; }
        return {
            x: Math.round(area.x + (area.width - width) / 2), y: Math.round(area.y + (area.height - height) / 2),
            width: Math.round(width), height: Math.round(height),
        };
    }

    function makeFloating(st) {
        var w = st.w;
        var wasTiled = isTiled(st);
        st.floating = true;
        untile(st);
        if (wasTiled) {
            var r = st.floatGeom && contains(workArea(w.output, desktopFor(w.output)), { x: st.floatGeom.x + 10, y: st.floatGeom.y + 10 })
                ? st.floatGeom : centeredRect(st);
            w.frameGeometry = env.rect(r.x, r.y, r.width, r.height);
            ws.raiseWindow(w);
        }
    }

    // ---- tracking ------------------------------------------------------------

    function track(w, initial) {
        if (!trackable(w)) return null;
        var id = idOf(w);
        if (tracked[id]) return tracked[id];
        var st = {
            w: w, id: id, floating: false, pinned: false, special: null, ruleTile: false,
            natural: { width: w.width, height: w.height }, placed: null, floatGeom: null,
        };
        tracked[id] = st;
        st.fresh = !initial;        // opened just now: not placed by HyprKwin yet
        st.desktop = desktopIdFor(w);
        st.output = w.output ? w.output.name : null;
        connectWindow(st);

        var rule = R.matchRules(rules, { "class": w.resourceClass, title: w.caption });
        if (rule.float === true) st.floating = true;
        if (rule.float === false) st.ruleTile = true;
        if (!initial && rule.workspace) {
            var d = ensureDesktop(rule.workspace.index);
            if (d) {
                st.desktop = d.id;
                guarded(function () { w.desktops = [d]; });
                if (!rule.workspace.silent) showDesktop(focusedScreen(), d);
            }
        }
        if (rule.special) {
            st.special = String(rule.special);
            guarded(function () { w.onAllDesktops = true; if (st.special !== special.name) w.minimized = true; });
        }
        if (rule.pin) pin(st, true);
        if (shouldTile(st) && !tile(st, initial ? { target: null } : {}) && isPlaceholder(w.output)) {
            st.tileOnReturn = true;     // opened with no monitor: tiled once one is back
        }
        if (rule.pseudo) engine.setPseudo(id, st.natural);
        if (rule.group) {
            var act = stOf(ws.activeWindow);
            if (act && act !== st && engine.isGrouped(act.id) && isTiled(st)) engine.joinGroup(id, act.id);
        }
        if (rule.fullscreen) w.fullScreen = true;
        if (rule.maximize) w.setMaximize(true, true);
        if (!isTiled(st)) {
            st.floatGeom = copyRect(w.frameGeometry);
            setTiledDecoration(st, false);
        }
        // Now that it is known whether the window floats, the rules about
        // where it goes and how it looks (floating: rules included).
        applyWindowRules(st, R.matchRules(rules, { "class": w.resourceClass, title: w.caption, floating: !isTiled(st) }),
                         !initial && !rule.workspace);
        // KWin may activate a window before announcing it (a new one, as it
        // opens): it is the focused one for closing it, too.
        if (w.active) {
            engine.focused(id);
            if (lastActiveId !== id) {
                prevActiveId = lastActiveId;
                lastActiveId = id;
                lastActivation = Date.now();
            }
        }
        return st;
    }

    // Hyprland's size / move / center / monitor / opacity / noborder rules.
    // Where a window goes is only decided when it opens; how it looks also
    // applies to windows that were already open when HyprKwin started.
    function applyWindowRules(st, rule, opening) {
        var w = st.w;
        if (rule.noborder) {
            st.ruleNoBorder = true;
            setTiledDecoration(st, isTiled(st));
        }
        if (rule.opacity) st.ruleOpacity = rule.opacity;
        applyOpacity(st);
        if (!opening || st.special) return;
        var screen = rule.monitor ? screenForRule(rule.monitor) : null;
        if (screen && screen !== w.output) moveToScreen(st, screen);
        if (!isTiled(st) && (rule.size || rule.move || rule.center)) placeFloating(st, rule, screen || w.output);
    }

    // "1" is the second monitor, as in Hyprland; anything else is a name.
    function screenForRule(which) {
        var ss = screens();
        if (/^\d+$/.test(which)) return ss[parseInt(which, 10)] || null;
        for (var i = 0; i < ss.length; i++) if (ss[i].name.toLowerCase() === which.toLowerCase()) return ss[i];
        log("no monitor", which, "for a window rule");
        return null;
    }

    function placeFloating(st, rule, screen) {
        var w = st.w;
        var area = workArea(screen, desktopFor(screen));
        var g = w.frameGeometry;
        var len = function (l, total) { return l.percent ? total * l.value / 100 : l.value; };
        var width = rule.size ? len(rule.size.width, area.width) : g.width;
        var height = rule.size ? len(rule.size.height, area.height) : g.height;
        var x, y;
        if (rule.move) {
            x = area.x + len(rule.move.x, area.width);
            y = area.y + len(rule.move.y, area.height);
        } else if (rule.center) {
            x = area.x + (area.width - width) / 2;
            y = area.y + (area.height - height) / 2;
        } else {
            // Keep Plasma's placement, but never let the new size run off
            // the monitor.
            x = Math.max(area.x, Math.min(g.x, area.x + area.width - width));
            y = Math.max(area.y, Math.min(g.y, area.y + area.height - height));
        }
        var r = { x: Math.round(x), y: Math.round(y), width: Math.round(width), height: Math.round(height) };
        guarded(function () { w.frameGeometry = env.rect(r.x, r.y, r.width, r.height); });
        st.floatGeom = r;
    }

    // decoration:active_opacity / inactive_opacity, which an opacity rule
    // overrides. Fullscreen windows stay opaque, as Hyprland's
    // fullscreen_opacity does by default. At 1.0 HyprKwin leaves a window's
    // opacity alone entirely, so Plasma's own opacity rules still work.
    function wantedOpacity(st) {
        var w = st.w;
        if (w.fullScreen) return null;
        var focused = w === ws.activeWindow;
        if (st.ruleOpacity) return focused ? st.ruleOpacity.active : st.ruleOpacity.inactive;
        var v = focused ? cfg.activeOpacity : cfg.inactiveOpacity;
        return v < 0.999 ? v : null;
    }

    function applyOpacity(st) {
        var w = st.w;
        var want = wantedOpacity(st);
        if (want === null) {
            if (st.origOpacity !== undefined) {
                var back = st.origOpacity;
                st.origOpacity = undefined;
                if (Math.abs(w.opacity - back) > 0.001) guarded(function () { w.opacity = back; });
            }
            return;
        }
        if (st.origOpacity === undefined) st.origOpacity = w.opacity;
        if (Math.abs(w.opacity - want) > 0.001) guarded(function () { w.opacity = want; });
    }

    function applyAllOpacity() {
        for (var id in tracked) applyOpacity(tracked[id]);
    }

    function untrack(w) {
        var id = idOf(w);
        var st = tracked[id];
        if (!st) return;
        log("untrack (window gone)", w.caption);
        if (drag && drag.st === st) drag = null;
        var heir = wasFocused(id) ? successor(st) : null;
        engine.remove(id);
        forgetConnections(st);
        delete tracked[id];
        if (heir) {
            // KWin will not focus a window waiting off screen: in the stage
            // layout the heir is brought onto the stage first...
            var heirSpace = engine.spaceOf(heir);
            if (heirSpace && engine.layoutOf(heirSpace) === "stage") {
                // ... and focused once it is there: in the same tick, while
                // KWin is still seeing the closed window out, the focus is
                // lost.
                relayout();
                if (env.after) env.after(50, function () { takeOver(heir); });
                else takeOver(heir);
            } else {
                takeOver(heir);
            }
        }
    }

    // Whether this window is the one the user was on. KWin hands the focus
    // to its own pick in the same tick as it tells us the window has gone,
    // so the one focused a moment ago counts too — but only just, or
    // switching away from a window that then closes would pull focus back.
    function wasFocused(id) {
        if (id === lastActiveId) return true;
        return id === prevActiveId && Date.now() - lastActivation < 100;
    }

    // Who should have the focus once this window goes: the one taking its
    // place in the layout, as Hyprland hands focus to whatever grows into the
    // gap. KWin would otherwise pick the window used longest ago, which can
    // be anywhere on the screen.
    function successor(st) {
        if (!cfg.focusNeighbourOnClose) return null;
        // A dialog hands the focus back to the window it belongs to, which
        // KWin already does; its neighbour in the layout is not the point.
        if (st.w.transient || st.w.transientFor) return null;
        // In the stage layout, the window that takes the stage: the top of
        // the strip.
        var where = engine.spaceOf(st.id);
        var strip = where ? stageStrips[where] : null;
        if (strip && strip.stageIds.indexOf(st.id) >= 0) {
            // Another window sharing the stage, or else the top of the strip.
            var mate = strip.stageIds.filter(function (i) { return i !== st.id && tracked[i]; })[0];
            if (mate) return mate;
            var top = strip.ids.filter(function (i) { return i !== st.id && tracked[i]; })[0];
            if (top) return top;
        }
        var next = engine.neighbourOf(st.id);
        if (!next) {
            // Floating windows are not in the layout: fall back to the last
            // window used on the workspace this one was on.
            var space = spaceOfWindow(st);
            next = space ? engine.lastFocused(space, true) : null;
        }
        return next && next !== st.id ? next : null;
    }

    function takeOver(id) {
        var st = tracked[id];
        if (!st || st.w.minimized || !kwinVisible(st.w)) return;
        activate(st.w);
    }

    function connectWindow(st) {
        var w = st.w;
        listen(w.desktopsChanged, function () { onDesktopsChanged(st); }, st);
        listen(w.outputChanged, function () { onOutputChanged(st); }, st);
        listen(w.minimizedChanged, function () { onMinimizedChanged(st); }, st);
        if (w.demandsAttentionChanged) listen(w.demandsAttentionChanged, function () { onDemandsAttention(st); }, st);
        listen(w.activitiesChanged, schedule, st);
        listen(w.fullScreenChanged, function () { st.placed = null; applyOpacity(st); schedule(); }, st);
        listen(w.maximizedChanged, function () { log("maximizedChanged", w.caption, w.maximizeMode, JSON.stringify(w.frameGeometry), w.output ? w.output.name : "-", "move:" + w.move, "space:" + engine.spaceOf(st.id)); st.placed = null; schedule(); }, st);
        // Plasma's quick tiling / tile editor would fight our layout: take
        // tiled windows back from KWin's tiles and re-apply our geometry.
        if (w.tileChanged) listen(w.tileChanged, function () { onKWinTile(st); }, st);
        if (w.quickTileModeChanged) listen(w.quickTileModeChanged, function () { onKWinTile(st); }, st);
        listen(w.frameGeometryChanged, function () { onGeometryChanged(st); }, st);
        listen(w.captionChanged, scheduleDecorations, st);
        // Whether the decoration covers a window decides if we draw a border.
        if (w.decorationChanged) listen(w.decorationChanged, scheduleDecorations, st);
        if (w.clientGeometryChanged) listen(w.clientGeometryChanged, scheduleDecorations, st);
        listen(w.interactiveMoveResizeStarted, function () { onDragStart(st); }, st);
        listen(w.interactiveMoveResizeStepped, function (g) { onDragStep(st, g); }, st);
        listen(w.interactiveMoveResizeFinished, function () { onDragEnd(st); }, st);
    }

    // ---- reactions to Plasma ---------------------------------------------------

    function onDesktopsChanged(st) {
        if (syncing) return;
        var w = st.w;
        if (st.special) {
            // Plasma took it off all desktops (its window menu, or something
            // else entirely: see issue #10), so it leaves the scratchpad.
            if (!w.onAllDesktops) {
                log("scratchpad", st.special, "lost", w.caption, "- Plasma put it on",
                    w.desktops.map(function (d) { return d.name; }).join(", ") || "no desktop",
                    w.minimized ? "(minimized)" : "(not minimized)");
                leaveSpecial(st, false);
            }
            schedule();
            return;
        }
        if (st.pinned && !w.onAllDesktops) st.pinned = false;
        if (!w.onAllDesktops && w.desktops.length === 1) st.desktop = w.desktops[0].id;
        if (isPlaceholder(w.output)) { schedule(); return; }   // keeps its place for now
        var space = spaceOfWindow(st);
        if (isTiled(st)) {
            if (!space) untile(st);
            else if (space !== engine.spaceOf(st.id)) engine.moveToSpace(st.id, space, {});
        } else if (space && shouldTile(st)) {
            tile(st);
        }
        schedule();
    }

    function onOutputChanged(st) {
        var w = st.w;
        log("output changed", w.caption, st.output, "->", w.output ? w.output.name : null, syncing ? "(syncing)" : "");
        if (syncing || w.move || w.resize || st.special) return;
        // Parked with no monitor: it stays in its layout, and st.output
        // still names the monitor it is waiting for.
        if (isPlaceholder(w.output)) return;
        if (st.tileOnReturn) {
            st.tileOnReturn = false;
            st.output = w.output ? w.output.name : null;
            st.desktop = desktopIdFor(w);
            if (!isTiled(st) && shouldTile(st)) tile(st);
            schedule();
            return;
        }
        // A window parked past the last monitor counts as on the nearest one. That
        // is no move: taken as one, it would join that monitor's workspace and take
        // its stage.
        if (st.parkedFor && st.parkedFor === engine.spaceOf(st.id)) {
            log("parked, ignoring output change", w.caption, w.output ? w.output.name : "-");
            st.output = w.output ? w.output.name : null;
            return;
        }
        // A window dragged (or sent) to another monitor joins that monitor's
        // workspace — but one whose monitor was unplugged keeps its own, so
        // plugging the monitor back in puts everything where it was.
        var wasMoved = !st.output || !!screenByName(st.output);
        if (perOutput() && !st.pinned && w.output && wasMoved) {
            var here = desktopFor(w.output);
            if (here) st.desktop = here.id;
        }
        st.output = w.output ? w.output.name : null;
        if (!isTiled(st)) { retileStray(st, "got a monitor"); schedule(); return; }
        // Our own placement landing on another output is already reflected in
        // the engine; only react to moves made by someone else. (A window
        // kept on all desktops while it travelled can now settle on its own.)
        if (st.placed && sameRect(w.frameGeometry, st.placed, 2)) {
            if (st.autoPinned) schedule();
            return;
        }
        var space = spaceOfWindow(st);
        if (space && space !== engine.spaceOf(st.id)) engine.moveToSpace(st.id, space, {});
        schedule();
    }

    // An app asked to be brought forward — typically a single-instance app
    // launched again — and KWin's focus stealing prevention turned it down,
    // leaving only the "demands attention" flag. Like Hyprland's
    // misc:focus_on_activate, go to it instead. Chat apps flag new messages
    // the same way, so a "focusonactivate off" rule opts an app out.
    function onDemandsAttention(st) {
        var w = st.w;
        if (!w.demandsAttention || drag || w === ws.activeWindow) return;
        var rule = R.matchRules(rules, { "class": w.resourceClass, title: w.caption });
        var wanted = rule.focusonactivate !== undefined ? rule.focusonactivate : cfg.focusOnActivate;
        if (!wanted || !onCurrentActivity(w)) return;
        log("activation request from", w.caption);
        focusWindow(st);
    }

    // Bring a window forward wherever it is, the way Hyprland's focuswindow
    // does: its workspace comes up on its monitor, the scratchpad opens, and
    // a minimized window is restored.
    function focusWindow(st) {
        var w = st.w;
        if (st.special) {
            if (st.special !== special.name) toggleSpecial(st.special);
            activate(w);
            return;
        }
        if (w.minimized) guarded(function () { w.minimized = false; });
        if (perOutput() && !st.pinned) {
            var d = desktopById(st.desktop);
            var space = engine.spaceOf(st.id);
            var p = (space && !isSpecialSpace(space)) ? parseSpace(space) : null;
            var screen = (p && p.screen) || w.output;
            // Switch before activating, or KWin would move the desktop itself.
            if (d && screen) showDesktop(screen, d, true);
        } else if (!w.onAllDesktops && w.desktops.length && w.desktops.indexOf(ws.currentDesktop) < 0) {
            ws.currentDesktop = w.desktops[0];
        }
        activate(w);
        relayout();
    }

    function onKWinTile(st) {
        if (syncing || !isTiled(st)) return;
        var w = st.w;
        if (w.tile) guarded(function () { w.tile = null; });
        st.placed = null;
        schedule();
    }

    function onMinimizedChanged(st) {
        if (syncing) return;
        if (st.special && !st.w.minimized && st.special !== special.name) {
            log("scratchpad", st.special, "opened: Plasma restored", st.w.caption);
            toggleSpecial(st.special);
            return;
        }
        st.placed = null;
        schedule();
    }

    function onGeometryChanged(st) {
        if (slideGrowers && slideGrowers[st.id]) slideGrowers = null;
        if (releasing && releasing[st.id]) {
            delete releasing[st.id];
            if (!Object.keys(releasing).length) playQueued();
        }
        scheduleDecorations();
        if (syncing || drag) return;
        var w = st.w;
        if (!isTiled(st) && !w.fullScreen && !isMaximized(w) && !w.minimized) st.floatGeom = copyRect(w.frameGeometry);
        if (isTiled(st)) snapBack(st);
    }

    // A tiled window the app moved by itself (Steam re-centres its Settings
    // window just after it opens) goes back to its tile, as in Hyprland;
    // otherwise its tile stays empty while it sits wherever the app put it.
    // Only moves count: a window that refuses a size keeps its place, and
    // apply() already leaves those alone. An app that keeps moving the window
    // back gets its way after a few tries rather than a tug of war.
    function snapBack(st) {
        var w = st.w, p = st.placed, g = w.frameGeometry;
        if (!p || w.fullScreen || isMaximized(w) || w.minimized || w.move || w.resize) return;
        if (Math.abs(g.x - p.x) <= 2 && Math.abs(g.y - p.y) <= 2) return;
        var now = Date.now();
        if (!st.snaps || now - st.snaps.since > 3000) st.snaps = { since: now, count: 0 };
        if (++st.snaps.count > 4) {
            if (st.snaps.count === 5) log("giving up moving", w.caption, "back into its tile");
            return;
        }
        log("moved itself:", w.caption, "back into its tile");
        st.placed = null;
        schedule();
    }

    function onDragStart(st) {
        var w = st.w;
        drag = { st: st, mode: w.resize ? "resize" : "move", last: copyRect(w.frameGeometry) };
        log("drag start", w.caption, drag.mode);
    }

    function onDragStep(st, g) {
        if (!drag || drag.st !== st) return;
        if (drag.mode === "resize" && isTiled(st)) {
            engine.resizeByRects(st.id, drag.last, g);
            drag.last = copyRect(g);
            relayout();
        }
    }

    function onDragEnd(st) {
        var d = drag;
        drag = null;
        if (!d || d.st !== st) { schedule(); return; }
        var w = st.w;
        log("drag end", w.caption, d.mode, JSON.stringify(ws.cursorPos));
        if (d.mode === "move" && isTiled(st) && cfg.dragToRetile) {
            var pos = ws.cursorPos;
            // In the stage layout, a window sharing the stage dragged onto
            // the strip leaves its set and waits there.
            var dragSpace = engine.spaceOf(st.id), strip = dragSpace ? stageStrips[dragSpace] : null;
            if (strip && strip.stageIds.length > 1 && strip.stageIds.indexOf(st.id) >= 0 && contains(strip.area, pos)) {
                sendToStrip(st, strip);
                st.placed = null;
                return;
            }
            // On a stage layout the window takes the stage and the one there goes to
            // the strip, rather than the tiling drop's swap, which crossed monitors.
            var dropScreen = ws.screenAt(pos) || w.output;
            var dropSpace = dropScreen ? spaceFor(desktopFor(dropScreen), dropScreen) : null;
            if (dropSpace && engine.layoutOf(dropSpace) === "stage") {
                log("drop onto stage", w.caption, "->", dropSpace);
                if (dropSpace !== engine.spaceOf(st.id)) {
                    engine.moveToSpace(st.id, dropSpace, { cursor: pos });
                    syncDesktop(st);
                }
                engine.focused(st.id);
                st.placed = null;
                relayout();
                return;
            }
            var target = tiledWindowAt(pos, st.id);
            log("drop target", target ? tracked[target].w.caption : "none");
            if (target) {
                engine.dropOnto(st.id, target, pos);
                syncDesktop(st);
            } else {
                var screen = ws.screenAt(pos) || w.output;
                var space = spaceFor(desktopFor(screen), screen);
                if (space !== engine.spaceOf(st.id)) {
                    engine.moveToSpace(st.id, space, { cursor: pos });
                    syncDesktop(st);
                }
            }
        } else if (!isTiled(st)) {
            st.floatGeom = copyRect(w.frameGeometry);
        }
        st.placed = null;
        relayout();
    }

    // Make a tiled window's Plasma desktop match the space the engine put it in.
    function syncDesktop(st) {
        var space = engine.spaceOf(st.id);
        if (!space || isSpecialSpace(space)) return;
        var p = parseSpace(space);
        if (!p.desktop) return;
        st.desktop = p.desktop.id;
        if (perOutput()) return;   // syncWorkspaces() applies it at the next layout
        var w = st.w;
        if (w.desktops.length !== 1 || w.desktops[0] !== p.desktop) {
            guarded(function () { w.desktops = [p.desktop]; });
        }
    }

    function tiledWindowAt(pos, exclude) {
        var vis = visibleSpaces();
        for (var i = 0; i < vis.length; i++) {
            var ids = engine.windows(vis[i].space);
            for (var j = 0; j < ids.length; j++) {
                var id = ids[j];
                if (id === exclude || !visible(id)) continue;
                var r = engine.tileRect(id);
                if (r && contains(r, pos)) return id;
            }
        }
        return null;
    }

    // ---- layout ------------------------------------------------------------------

    function visibleSpaces() {
        var out = [];
        screens().forEach(function (s) {
            var d = desktopFor(s);
            if (!d) return;
            out.push({ space: spaceFor(d, s), screen: s, desktop: d, area: workArea(s, d) });
        });
        if (specialShown()) {
            var s = screenByName(special.screen) || ws.activeScreen;
            var a = workArea(s, desktopFor(s)), m = cfg.specialMargin;
            out.push({
                space: specialSpace(special.name), screen: s, desktop: desktopFor(s),
                area: { x: a.x + m, y: a.y + m, width: Math.max(100, a.width - 2 * m), height: Math.max(100, a.height - 2 * m) },
            });
        }
        return out;
    }

    // Just off the right-hand end of every monitor.
    function parkingSpot() {
        var right = 0, top = 0;
        screens().forEach(function (s) {
            var g = s.geometry;
            right = Math.max(right, g.x + g.width);
            top = Math.min(top, g.y);
        });
        return { x: right + 200, y: top };
    }

    function fillsWorkArea(w) {
        if (!w.output) return false;
        var a = workArea(w.output, desktopFor(w.output)), g = w.frameGeometry;
        return !!a && g.width >= a.width - 2 && g.height >= a.height - 2;
    }

    // A tiled window can end up flagged maximized without being resized (an app
    // restoring its state, or one maximized while parked for the stage): it is
    // then drawn with square corners and no longer placed. A real maximize
    // changes its size, or its tile is the work area; one in a single direction
    // is never stale. The size is what tells, not the position: KWin pulls a
    // parked window it flags part way back on screen.
    // r is where the window belongs: st.placed is cleared when the flag changes.
    function staleMaximize(st, r) {
        var w = st.w, g = w.frameGeometry;
        if (w.maximizeMode !== 3 || w.fullScreen || !isTiled(st) || fillsWorkArea(w)) return false;
        return Math.abs(g.width - r.width) <= 2 && Math.abs(g.height - r.height) <= 2;
    }

    function apply(st, r, shown) {
        var w = st.w;
        if (staleMaximize(st, r)) {
            log("stale maximize, unflagging", w.caption, JSON.stringify(w.frameGeometry), w.output ? w.output.name : "-", JSON.stringify(w.output ? workArea(w.output, desktopFor(w.output)) : null));
            w.setMaximize(false, false);
            st.placed = null;
            return;
        }
        if (w.fullScreen || isMaximized(w) || w.move || w.resize) return;
        // Clients on hidden desktops don't commit resizes, so send the
        // geometry again once their space is shown.
        if (shown && st.placedHidden) {
            st.placedHidden = false;
            if (!sameRect(w.frameGeometry, r)) st.placed = null;
        }
        // Hidden before it took the size it was just given (its workspace
        // went away straight after, as when a window is sent elsewhere and
        // followed): KWin may keep the old one, so send it again on return.
        if (!shown && st.placed && sameRect(st.placed, r) && !sameRect(w.frameGeometry, r)) st.placedHidden = true;
        // Only push geometry when our target changes, so windows that refuse
        // a size (minimum size hints) don't cause a resize loop.
        if (st.placed && sameRect(st.placed, r)) return;
        // Mid-slide, a window that loses area keeps its old size until the
        // divider has slid over it; see slideDivider().
        if (shown && (holdShrinks || st.hold) && !encloses(r, w.frameGeometry)) {
            st.hold = copyRect(r);
            return;
        }
        st.hold = null;
        st.placed = r;
        if (!shown) st.placedHidden = true;
        if (!sameRect(w.frameGeometry, r)) {
            if (holdShrinks && slideGrowers) slideGrowers[st.id] = true;
            w.frameGeometry = env.rect(r.x, r.y, r.width, r.height);
        }
    }

    var groupBars = [];

    // Spaces to lay out: every space that has windows (so a desktop is
    // already arranged when Plasma switches to it) plus the visible ones.
    function layoutSpaces() {
        var vis = visibleSpaces();
        var seen = {};
        vis.forEach(function (v) { seen[v.space] = true; v.visible = true; });
        engine.spaces().forEach(function (space) {
            if (seen[space] || isSpecialSpace(space)) return;
            var p = parseSpace(space);
            if (!p.desktop || !p.screen) return;
            vis.push({ space: space, screen: p.screen, desktop: p.desktop, area: workArea(p.screen, p.desktop), visible: false });
        });
        return vis;
    }

    // What a workspace rule says about how this space is laid out. The
    // layout is set once, so Meta+Shift+J still has the last word afterwards.
    function applyWorkspaceRule(vs) {
        var r = workspaceRuleFor(vs.desktop);
        var gaps = r && (r.gapsIn !== null || r.gapsOut !== null) ? { inner: r.gapsIn, outer: r.gapsOut } : null;
        engine.setGaps(vs.space, gaps);
        if (r && r.layout && !ruledSpaces[vs.space]) {
            ruledSpaces[vs.space] = true;
            engine.setLayout(vs.space, r.layout);
        }
    }

    // How long the layout and the decorations take, for the state dump: the
    // test suite holds them to a budget with many windows open.
    var timing = {};

    function timeIt(name, fn) {
        var t0 = Date.now();
        try {
            fn();
        } finally {
            var ms = Date.now() - t0;
            var t = timing[name] || (timing[name] = { count: 0, last: 0, max: 0, total: 0 });
            t.count++;
            t.last = ms;
            t.total += ms;
            if (ms > t.max) t.max = ms;
        }
    }

    function relayout() { timeIt("relayout", relayoutNow); }

    function relayoutNow() {
        if (stopped) return;
        refreshShown();
        // Natively, a window changes desktop only once it has reached its
        // monitor (below): switched while still on the old one, it would be
        // on a desktop that monitor is not showing, and KWin would take the
        // focus off it.
        if (!native()) syncWorkspaces();
        engine.setVisibility(visible);
        var bars = [];
        stageStrips = {};
        layoutSpaces().forEach(function (vs) {
            applyWorkspaceRule(vs);
            var L = engine.layout(vs.space, vs.area);
            if (vs.visible && L.stripArea && L.strip.length) {
                // The windows on the stage, each one's tile, and the box the
                // stage takes (a window waiting alone has its shape).
                var stageRects = {}, box = null;
                L.stage.forEach(function (sid) {
                    var r = L.windows[sid];
                    if (!r) return;
                    stageRects[sid] = r;
                    box = box ? unite(box, r) : copyRect(r);
                });
                stageStrips[vs.space] = { area: L.stripArea, ids: L.strip, sets: L.stripSets,
                                          stageId: engine.lastFocused(vs.space, true), stageIds: L.stage.slice(),
                                          stageRects: stageRects, stageRect: box };
                stageSwitch(vs.space, L.stage);
            } else if (stageHeld[vs.space]) {
                delete stageHeld[vs.space];          // no strip any more: no transition
            }
            var held = stageHeld[vs.space];
            var stage = engine.layoutOf(vs.space) === "stage";
            for (var id in L.windows) {
                var st = tracked[id];
                if (isHeld(held, id)) continue;
                if (!st) continue;
                // A window opening onto the stage would be animated in from
                // where KWin first put it, across the strip. Out of sight
                // first (at the stage's size, so the two moves are not taken
                // as one), it is not animated at all: it appears on the stage,
                // with Plasma's own open animation.
                if (st.fresh && stage) {
                    var fp = parkingSpot(), fr = L.windows[id];
                    apply(st, { x: fp.x, y: fp.y, width: fr.width, height: fr.height }, false);
                }
                st.fresh = false;
                st.parkedFor = null;
                apply(st, L.windows[id], vs.visible && kwinVisible(st.w));
            }
            // The windows coming onto the stage wait out of sight until their
            // cards land: KWin pulls a window it focuses part way back on
            // screen.
            if (held) {
                held.incoming.forEach(function (hid) {
                    var hst = tracked[hid];
                    if (!hst) return;
                    var hp = parkingSpot(), hg = hst.w.frameGeometry;
                    hst.parkedFor = vs.space;
                    if (hg.x < hp.x) apply(hst, { x: hp.x, y: hp.y, width: hg.width, height: hg.height }, false);
                });
            }
            // A scrolling layout keeps only whole columns on screen. The rest
            // wait past the last monitor, where KWin draws nothing, rather
            // than half on the neighbouring screen.
            if (L.offscreen.length) {
                var park = parkingSpot();
                // In the stage layout they wait at the size they will have on
                // the stage (half of it, in a set of two), so the previews
                // have that shape and a switch has nothing to resize
                // (a window redrawing at a new size shows half transparent in
                // its thumbnail until it catches up).
                var stageRect = stageStrips[vs.space] ? stageStrips[vs.space].stageRect : null;
                L.offscreen.forEach(function (id) {
                    var st = tracked[id];
                    if (!st) return;
                    if (isHeld(held, id)) return;
                    st.fresh = false;
                    if (held && held.leaving.indexOf(id) >= 0) log("parking leaving window", st.w.caption, "at", Date.now());
                    st.parkedFor = vs.space;
                    var g = L.waiting[id] || stageRect || st.w.frameGeometry;
                    apply(st, { x: park.x, y: park.y, width: g.width, height: g.height }, false);
                });
            }
            if (!vs.visible) return;
            if (specialShown() && vs.space !== specialSpace(special.name)) return;
            L.groups.forEach(function (g) {
                if (!usableRect(g.rect)) {
                    log("skipping group bar", JSON.stringify(g.rect));
                    return;
                }
                bars.push({
                    id: g.wins[0],
                    x: g.rect.x, y: g.rect.y, width: g.rect.width, height: g.rect.height,
                    tabs: g.wins.map(function (id, i) {
                        var st = tracked[id];
                        return { id: id, caption: st ? String(st.w.caption) : "", active: i === g.active };
                    }),
                });
            });
        });
        groupBars = bars;
        if (native()) syncWorkspaces();
        scheduleDecorations();
        saveLayouts();
        updateZoomKeys();
    }

    // The saved form: {version, spaces: {space: {layout, …}}}. The version is
    // for whatever comes next to read it by; before 0.16 the spaces were all
    // there was.
    var LAYOUTS_VERSION = 1;

    function layoutsText() {
        return JSON.stringify({ version: LAYOUTS_VERSION, spaces: engine.exportSettings() });
    }

    function saveLayouts() {
        if (!layoutsRestored || !env.store) return;
        var text = layoutsText();
        if (text === lastSavedLayouts) return;
        lastSavedLayouts = text;
        env.store.save(text);
    }

    // What the last session chose for each workspace. The choice wins over a
    // workspace rule's layout, as a Meta+Shift+J in this session would.
    function restoreLayouts(text) {
        if (stopped) return;
        var saved = null;
        if (text) {
            try { saved = JSON.parse(text); } catch (e) { log("unreadable saved layouts:", e); }
        }
        var spaces = saved && typeof saved === "object" && saved.version !== undefined ? saved.spaces : saved;
        if (spaces && typeof spaces === "object") {
            var n = engine.importSettings(spaces);
            Object.keys(spaces).forEach(function (space) { if (spaces[space] && spaces[space].layout) ruledSpaces[space] = true; });
            log("restored layouts for", n, "workspaces");
        }
        layoutsRestored = true;
        lastSavedLayouts = layoutsText();
        relayout();
    }

    function schedule() {
        if (!stopped) env.scheduleLayout();
    }

    function scheduleDecorations() {
        if (!stopped) env.scheduleDecorations();
    }

    // Chromium, Electron and GTK apps draw their own decorations on Wayland,
    // so KWin has no frame to paint for them (noBorder stays false; the frame
    // simply has the same size as the client area).
    function isDecorated(w) {
        var f = w.frameGeometry, c = w.clientGeometry;
        if (!f || !c) return false;
        return Math.round(f.width) > Math.round(c.width) || Math.round(f.height) > Math.round(c.height);
    }

    // Windows briefly report tiny geometry while they are mapped or restored
    // at login; a border drawn then would be a stray sliver on screen.
    var MIN_DECORATED_SIZE = 32;

    // Menus, combo boxes and tooltips are ordinary windows to KWin, and our
    // overlays are drawn above them, so a menu spilling past a window's edge
    // would have the border painted over it.
    function popupRects() {
        var out = [];
        var all = ws.windows || [];
        for (var i = 0; i < all.length; i++) {
            var w = all[i];
            if (!w || w.minimized || w.deleted) continue;
            // Plasma's own popups too: the app launcher, the calendar, the
            // system tray.
            if (!(w.popupWindow || w.popupMenu || w.dropdownMenu || w.menu || w.comboBox || w.tooltip || w.appletPopup)) continue;
            if (String(w.caption) === OVERLAY_TITLE) continue;
            out.push(copyRect(w.frameGeometry));
        }
        return out;
    }

    function overlaps(a, b) {
        return a.x < b.x + b.width && b.x < a.x + a.width &&
            a.y < b.y + b.height && b.y < a.y + a.height;
    }

    // True when the rect crosses the band an overlay occupies: the ring
    // between `outer` and `outer` shrunk by `thickness`. A menu that stays
    // inside the window never hides its border.
    function crossesBand(rect, outer, thickness) {
        if (!overlaps(rect, outer)) return false;
        var inner = {
            x: outer.x + thickness, y: outer.y + thickness,
            width: Math.max(0, outer.width - 2 * thickness),
            height: Math.max(0, outer.height - 2 * thickness),
        };
        var insideInner = rect.x >= inner.x && rect.y >= inner.y &&
            rect.x + rect.width <= inner.x + inner.width &&
            rect.y + rect.height <= inner.y + inner.height;
        return !insideInner;
    }

    // The windows stacked above `w` that cross the ring its border occupies.
    function windowsAbove(w, outer, thickness) {
        var order = ws.stackingOrder || [];
        var i = 0;
        while (i < order.length && order[i] !== w) i++;
        var out = [];
        for (var j = i + 1; j < order.length; j++) {
            var o = order[j];
            if (!o || o.deleted || o.minimized || String(o.caption) === OVERLAY_TITLE) continue;
            if (o.desktopWindow || o.dock || o.popupWindow) continue;
            var splash = isSplash(o);
            if (!splash && !(o.normalWindow || o.dialog || o.utility || o.notification || o.criticalNotification)) continue;
            // An app's splash only hides the border while it is on show on
            // this desktop and activity, like any other window. The login
            // splash sits above the first windows of a session whatever the
            // desktop or activity, and a border painted over it would show
            // through before it fades.
            if (!isLoginSplash(o) && (!kwinVisible(o) || !onCurrentActivity(o))) continue;
            var r = copyRect(o.frameGeometry);
            if (crossesBand(r, outer, thickness)) out.push({ w: o, rect: r, splash: splash });
        }
        return out;
    }

    // Panels stacked above `w` that reach over its border. Overlays are drawn
    // above panels, and KWin gives scripts no way to put them lower, so the
    // border is cut away where a panel set to let windows go below it covers
    // it, as if the panel were drawn on top. A panel that keeps windows clear
    // of it, reserving its space, never covers them: it is passed over, as a
    // floating one's window runs on past what it draws, into the border.
    function panelsAbove(w, outer) {
        var order = ws.stackingOrder || [];
        var i = 0;
        while (i < order.length && order[i] !== w) i++;
        var out = [];
        for (var j = i + 1; j < order.length; j++) {
            var o = order[j];
            if (!o || !o.dock || o.deleted || o.minimized || o.hidden) continue;
            var r = copyRect(o.frameGeometry);
            if (!usableRect(r) || !overlaps(r, outer) || reservesSpace(o, r)) continue;
            out.push(r);
        }
        return out;
    }

    // Whether a panel keeps windows out of its space: it lies partly outside
    // the work area of its monitor.
    function reservesSpace(panel, r) {
        if (!panel.output) return false;
        var a = workArea(panel.output, desktopFor(panel.output));
        return r.x < a.x || r.y < a.y || r.x + r.width > a.x + a.width || r.y + r.height > a.y + a.height;
    }

    // A rect KWin can actually render an overlay for.
    function usableRect(r) {
        return !!r && isFinite(r.x) && isFinite(r.y) && isFinite(r.width) && isFinite(r.height) &&
            r.width >= 1 && r.height >= 1;
    }

    function updateDecorations() { timeIt("decorations", updateDecorationsNow); }

    function updateDecorationsNow() {
        if (stopped) return;
        if (slideGrowers) return;   // see slideGrowers
        keepFloatingInFront();
        var borders = [];
        var active = ws.activeWindow;
        var visible = visibleWindows();
        var popups = popupRects();
        var fullscreenScreens = {};
        visible.forEach(function (st) {
            if (st.w.fullScreen) fullscreenScreens[st.w.output ? st.w.output.name : ""] = true;
        });
        var decorationMode = cfg.focusIndicator === INDICATOR_DECORATIONS;
        var drawBorders = cfg.borderSize > 0 &&
            (cfg.focusIndicator === INDICATOR_BORDER || (decorationMode && cfg.borderOnUndecorated));
        if (drawBorders) {
            visible.forEach(function (st) {
                var w = st.w;
                if (st.ruleNoBorder) return;
                if (w.fullScreen || isMaximized(w)) return;
                // A floating window's own title bar already shows focus; one
                // without (hidden, or an app drawing its own) gets a border,
                // as every window does in Hyprland. Launchers and tool
                // palettes (Albert, for one) are left alone: they draw their
                // own look, often inside a larger transparent window, so a
                // border would outline the invisible part.
                if (!isTiled(st)) {
                    if (isDecorated(w)) return;
                    if (w.utility || w.skipTaskbar || !(w.normalWindow || w.dialog)) return;
                }
                // The scratchpad floats over everything: its windows are the
                // only ones worth outlining while it is open.
                if (specialShown() && st.special !== special.name) return;
                // In decoration mode only fill in for windows the decoration
                // cannot cover, so the two styles never stack.
                if (decorationMode && isDecorated(w)) return;
                if (fullscreenScreens[w.output ? w.output.name : ""]) return;
                var g = engine.groupOf(st.id);
                if (g && g.wins[g.active] !== st.id) return;
                var isActive = w === active;
                if (!isActive && !cfg.showInactiveBorders) return;
                // A window held back mid-slide is drawn where it is going;
                // the effect slides its border there with the divider.
                var r = st.hold || w.frameGeometry, b = cfg.borderSize;
                // The focused window's border reuses one overlay set, so a
                // focus change is a move rather than new windows; unfocused
                // borders need one set each or they would overwrite it.
                var outer = { id: isActive ? "focus-border" : st.id, x: r.x - b, y: r.y - b,
                              width: r.width + 2 * b, height: r.height + 2 * b, active: isActive };
                if (!usableRect(outer) || r.width < MIN_DECORATED_SIZE || r.height < MIN_DECORATED_SIZE) {
                    log("skipping border for", w.caption, JSON.stringify(outer));
                    return;
                }
                var band = b + Math.max(0, cfg.borderRadius);
                for (var p = 0; p < popups.length; p++) {
                    if (crossesBand(popups[p], outer, band)) {
                        log("border hidden behind a popup", w.caption);
                        return;
                    }
                }
                // Overlays are drawn above everything, so a window stacked
                // over this one must not have the border painted across it.
                // Floating windows are kept in front of tiled ones (see
                // keepFloatingInFront): a tiled window's border stops where
                // one covers it, as a panel's does, rather than vanishing
                // whenever a dialog reaches its edge. Anything else above
                // hides the border.
                var above = windowsAbove(w, outer, band);
                var cuts = panelsAbove(w, outer);
                for (var a = 0; a < above.length; a++) {
                    var ost = stOf(above[a].w);
                    if (!above[a].splash && isTiled(st) && ost && !isTiled(ost) && !above[a].w.fullScreen) {
                        cuts.push(above[a].rect);
                        continue;
                    }
                    log("border hidden behind a window above", w.caption);
                    return;
                }
                outer.cuts = cuts;
                borders.push(outer);
            });
        }
        var bars = groupBars.filter(function (bar) {
            // A menu must never have a tab bar painted over it.
            for (var p = 0; p < popups.length; p++) {
                if (overlaps(popups[p], bar)) return false;
            }
            return !Object.keys(fullscreenScreens).some(function (name) {
                var s = screenByName(name);
                return s && contains(s.geometry, { x: bar.x + 1, y: bar.y + 1 });
            });
        }).map(function (bar) {
            bar.tabs.forEach(function (t) {
                var st = tracked[t.id];
                if (st) t.caption = String(st.w.caption);
                t.focused = !!st && st.w === active;
            });
            return bar;
        });
        env.ui.setBorders(borders, cfg);
        env.ui.setGroupBars(bars, cfg);
        var tiles = iconTiles(visible, popups, fullscreenScreens);
        lastIconTiles = tiles.map(function (t) { return t.id; });
        if (env.ui.setIconTiles) env.ui.setIconTiles(tiles);
        var strips = stagePreviews(fullscreenScreens, popups);
        lastStagePreviews = strips.map(function (s) {
            return { space: s.id, ids: s.items.map(function (i) { return i.id; }),
                     rects: s.items.map(function (i) { return [i.x, i.y, i.width, i.height]; }),
                     sets: s.items.map(function (i) { return i.members.map(function (m) { return m.id; }); }),
                     shown: s.shown.map(function (i) { return i.id; }), total: s.total, first: s.first };
        });
        var flat = [];
        strips.forEach(function (s) { flat = flat.concat(s.shown); });
        if (env.ui.setStagePreviews) env.ui.setStagePreviews(flat);
        stageTransitions(strips);
        lastDim = scratchpadDim();
        if (env.ui.setDim) env.ui.setDim(lastDim);
    }

    // What the animations effect dims while the scratchpad is open: every
    // window on its monitor but the scratchpad's own (see DimMarker.qml).
    function scratchpadDim() {
        if (!specialShown() || cfg.specialDim <= 0) return null;
        var screen = screenByName(special.screen) || ws.activeScreen;
        if (!screen) return null;
        var exempt = [];
        for (var id in tracked) {
            var st = tracked[id];
            if (st.special !== special.name || st.w.minimized) continue;
            exempt.push(copyRect(st.w.frameGeometry));
        }
        return { amount: cfg.specialDim / 100, output: screen.name, exempt: exempt };
    }

    // New windows on the stage: they grow out of their previews while the
    // ones they replace shrink into the strip (see StageTransition.qml), a
    // card per window, when each has a place there to fly from and to. A
    // dropped preview flies from where it was dropped, and the windows already
    // on the stage make room as any re-tile does. Meanwhile the windows coming
    // stay parked (so their thumbnails keep drawing) until the cards land; the
    // ones going are parked as soon as their cards cover them (LEAVE_DELAY).
    var lastStage = {};             // space -> {ids, rects, slots: {id: rect}} as last drawn
    var stageHeld = {};             // space -> {target, incoming, outgoing, from, fromRects, played, until}
    var pendingDrop = null;         // {rects}: a preview just dropped on the stage
    var pendingLeave = null;        // {id, from}: a window just dragged off it

    // Leaving windows are parked only once their cards are on screen: the
    // overlay takes a frame or two to show, and parking sooner flashes an empty
    // stage.
    var LEAVE_DELAY = 60;
    function isHeld(held, id) {
        if (!held) return false;
        if (held.incoming.indexOf(id) >= 0 || held.outgoing.indexOf(id) >= 0) return true;
        return held.leaving.indexOf(id) >= 0 && (!held.played || Date.now() < held.leaveAt);
    }

    function stageSwitch(space, stageIds) {
        // A new stage: the strip shows where the windows that just left it
        // wait. That is its top, or with stageKeepOrder the chosen preview's
        // slot, which can be anywhere: stagePreviews() scrolls to it.
        var shownBefore = lastStage[space];
        if (shownBefore && shownBefore.ids.join() !== stageIds.join()) {
            if (cfg.stageKeepOrder) stageReveal[space] = shownBefore.ids.filter(function (id) { return stageIds.indexOf(id) < 0; });
            else stageScroll[space] = 0;
        }
        var held = stageHeld[space];
        if (held) {
            if (held.target.join() === stageIds.join() && Date.now() < held.until) return;
            delete stageHeld[space];                 // switched again: no waiting
        }
        var drop = pendingDrop;
        pendingDrop = null;
        var before = lastStage[space];
        if (!before || !env.ui.playStageTransition) return;
        var incoming = stageIds.filter(function (id) { return before.ids.indexOf(id) < 0; });
        var outgoing = before.ids.filter(function (id) { return stageIds.indexOf(id) < 0; });
        // Leaving windows do not wait for the arriving card to land, or they would
        // sit at full size behind their own shrinking card.
        if (!incoming.length && !outgoing.length) return;
        var leaving = outgoing;
        outgoing = [];
        var left = pendingLeave;
        pendingLeave = null;
        var from = {};
        for (var i = 0; i < incoming.length; i++) {
            var id = incoming[i];
            from[id] = (drop && drop.rects[id]) || before.slots[id];
            if (!from[id] || !tracked[id]) return;
        }
        var fromRects = {};
        var both = outgoing.concat(leaving);
        for (var j = 0; j < both.length; j++) {
            var oid = both[j];
            fromRects[oid] = (left && left.id === oid && left.from) || before.rects[oid];
            if (!tracked[oid] || !fromRects[oid]) return;
        }
        stageHeld[space] = { target: stageIds.slice(), incoming: incoming, outgoing: outgoing, leaving: leaving,
                             from: from, fromRects: fromRects, played: false, until: Date.now() + 1500 };
        if (env.after) env.after(1600, function () {
            if (stageHeld[space] && Date.now() >= stageHeld[space].until) {
                delete stageHeld[space];             // in case it never says it is done
                relayout();
            }
        });
    }

    // The timer can fire a little early, so it releases the leaving windows
    // itself rather than leave it to a clock comparison. On its own, so each
    // monitor's timer keeps its own space.
    function parkLeavingSoon(space, held) {
        env.after(LEAVE_DELAY, function () {
            if (stageHeld[space] === held) held.leaveAt = 0;
            log("stage leave timer fired at", Date.now(), "held:", !!stageHeld[space]);
            relayout();
        });
    }

    function stageTransitions(strips) {
        var now = {};
        strips.forEach(function (s) {
            var slots = {}, landing = {};
            s.items.forEach(function (it) {
                it.members.forEach(function (m) {
                    slots[m.id] = { x: it.x + m.dx, y: it.y + m.dy, width: m.width, height: m.height };
                    landing[m.id] = it.id;
                });
            });
            now[s.id] = { ids: s.stageIds, rects: s.stageRects, slots: slots, landing: landing, strip: s };
        });
        for (var space in now) {
            var cur = now[space], held = stageHeld[space];
            if (!held || held.played) continue;
            var cards = [], landingIds = [], ok = true;
            held.incoming.forEach(function (id) {
                var st = tracked[id], to = cur.rects[id];
                if (!st || !to) { ok = false; return; }
                cards.push({ id: id, window: st.w, icon: st.w.icon, from: held.from[id], to: to, arriving: true });
            });
            held.outgoing.concat(held.leaving).forEach(function (id) {
                var st = tracked[id], to = cur.slots[id];
                if (!st || !to) { ok = false; return; }
                cards.push({ id: id, window: st.w, icon: st.w.icon, from: held.fromRects[id], to: to, arriving: false });
                if (landingIds.indexOf(cur.landing[id]) < 0) landingIds.push(cur.landing[id]);
            });
            if (!ok) {
                delete stageHeld[space];
                relayout();
                continue;
            }
            held.played = true;
            held.leaveAt = env.after ? Infinity : Date.now() + LEAVE_DELAY;
            log("stage transition played", space, "leaving:", held.leaving.length, "at", Date.now());
            if (held.leaving.length && env.after) parkLeavingSoon(space, held);
            var box = copyRect(cur.strip);
            cards.forEach(function (c) { box = unite(unite(box, c.from), c.to); });
            // The strip's horizon, so the cards turn as its previews do.
            var horizon = cur.strip.items.length ? cur.strip.items[0].horizon : undefined;
            env.ui.playStageTransition({
                id: space, side: cfg.stageSide, x: box.x, y: box.y, width: box.width, height: box.height,
                horizon: horizon,
                cards: cards, landing: landingIds,
            });
        }
        for (var sp in now) lastStage[sp] = now[sp];
        for (var gone in lastStage) if (!now[gone]) delete lastStage[gone];
    }

    // The cards have landed: the windows take their places for real.
    function stageTransitionDone(space) {
        if (!stageHeld[space]) return;
        delete stageHeld[space];
        relayout();
    }

    // A preview dragged by (dx, dy) and let go: on the stage, its window (and
    // any set it is in) joins the windows there, and is focused once it has
    // arrived. Anywhere else, it goes back to its place (false).
    function dropOnStage(id, dx, dy) {
        var space = engine.spaceOf(id), strip = space ? stageStrips[space] : null;
        var before = space ? lastStage[space] : null;
        var slot = before ? before.slots[id] : null;
        if (!strip || !strip.stageRect || !slot || !tracked[id]) return false;
        var centre = { x: slot.x + dx + slot.width / 2, y: slot.y + dy + slot.height / 2 };
        if (!contains(strip.stageRect, centre)) return false;
        if (!engine.joinStage(id, strip.stageIds[0])) return false;
        var rects = {};
        engine.stageSet(id).forEach(function (m) {
            var r = before.slots[m];
            if (r) rects[m] = { x: r.x + dx, y: r.y + dy, width: r.width, height: r.height };
        });
        pendingDrop = { rects: rects };
        relayout();
        if (env.after) env.after(60, function () { if (tracked[id]) activate(tracked[id].w); });
        return true;
    }

    // A window sharing the stage dragged onto the strip: it leaves its set
    // and waits there, flying from where it was let go, and the rest keep
    // the stage (one of them focused).
    function sendToStrip(st, strip) {
        var mate = strip.stageIds.filter(function (i) { return i !== st.id && tracked[i]; })[0];
        if (!mate || !engine.leaveStage(st.id)) return;
        pendingLeave = { id: st.id, from: copyRect(st.w.frameGeometry) };
        engine.focused(mate);
        relayout();
        activate(tracked[mate].w);
    }

    // A set's preview asked to come apart: each window waits on its own.
    function separateStage(id) {
        engine.stageSet(id).forEach(function (m) { engine.leaveStage(m); });
        relayout();
    }

    // A single window's preview asked to close: the window closes, as from
    // its title bar (so it can still ask to save first).
    function closeStagePreview(id) {
        if (engine.stageSet(id).length > 1 || !tracked[id]) return;
        tracked[id].w.closeWindow();
    }

    // A window taken out of the set it shares the stage with: it keeps the
    // stage, and the rest wait in the strip, together.
    function leaveStage() {
        var st = active();
        if (st && engine.leaveStage(st.id)) relayout();
    }

    // A floating window (a small dialog, say) would sink behind a tiled
    // window whenever that has the focus, hidden with nothing on screen
    // leading back to it, so floating windows are kept in front of the tiled
    // ones on their monitor, as Hyprland does. Raising does not move the
    // focus. A full-screen window is left in front.
    function keepFloatingInFront() {
        var order = ws.stackingOrder || [];
        var tiledAbove = {}, fullScreenAbove = {}, below = [];
        for (var i = order.length - 1; i >= 0; i--) {     // from the top down
            var w = order[i], st = stOf(w);
            if (!st || w.minimized || !onCurrentActivity(w) || !onVisibleDesktop(w)) continue;
            var out = w.output ? w.output.name : "";
            if (w.fullScreen) fullScreenAbove[out] = true;
            else if (isTiled(st)) tiledAbove[out] = true;
            else if (!st.special && !st.pinned && tiledAbove[out] && !fullScreenAbove[out]) below.push(w);
        }
        for (var j = below.length - 1; j >= 0; j--) ws.raiseWindow(below[j]);   // keeping their order
    }

    // The stage layout's strip: a live preview of each window waiting off
    // stage, in the engine's order (see stageKeepOrder), sized to the window's
    // shape and as many as fit, centred down the strip.
    var STAGE_PAD = 18, STAGE_SPACING = 22;

    // The wheel over a preview (Qt's angle delta, 120 to a notch, upwards
    // positive): the strip moves by whole previews. A touchpad's little
    // deltas add up per strip, as the preview under the pointer changes.
    function scrollStage(id, delta) {
        var space = engine.spaceOf(id);
        if (!space) return;
        var wheel = (stageWheel[space] || 0) - delta, steps = 0;
        while (Math.abs(wheel) >= 120) {
            steps += wheel > 0 ? 1 : -1;
            wheel -= wheel > 0 ? 120 : -120;
        }
        stageWheel[space] = wheel;
        if (!steps) return;
        stageScroll[space] = Math.max(0, (stageScroll[space] || 0) + steps);
        updateDecorations();
    }

    function stagePreviews(fullscreenScreens, popups) {
        var out = [];
        for (var space in stageStrips) {
            var strip = stageStrips[space], a = strip.area;
            if (specialShown()) continue;          // the scratchpad is over it
            var mid = { x: a.x + a.width / 2, y: a.y + a.height / 2 };
            var screen = screens().filter(function (sc) { return contains(sc.geometry, mid); })[0];
            if (screen && fullscreenScreens[screen.name]) continue;
            var w = a.width - 2 * STAGE_PAD, all = [];
            var reveal = stageReveal[space] || [], revealAt = -1;
            delete stageReveal[space];
            var sets = strip.sets || strip.ids.map(function (id) { return [id]; });
            for (var i = 0; i < sets.length; i++) {
                var members = sets[i].map(function (id) { return tracked[id]; }).filter(function (m) { return !!m; });
                if (!members.length) continue;
                if (revealAt < 0 && sets[i].some(function (id) { return reveal.indexOf(id) >= 0; })) revealAt = all.length;
                var st = members[0], g = st.w.frameGeometry;
                var h = Math.round(Math.max(w * 0.45, Math.min(w * 1.3, w * g.height / Math.max(1, g.width))));
                // A set's windows are stacked, the most recently used in
                // front, a little lower and nearer the edge than the rest.
                var n = Math.min(members.length, 3), off = n > 1 ? 10 : 0;
                var icons = [];
                members.forEach(function (m) { if (icons.length < 4) icons.push(m.w.icon); });
                all.push({ id: st.id, window: st.w, caption: String(st.w.caption), icon: st.w.icon, icons: icons,
                           members: members.slice(0, n).map(function (m, k) {
                               return { id: m.id, window: m.w, icon: m.w.icon, dx: k * off, dy: (n - 1 - k) * off,
                                        width: w - off * (n - 1), height: h - off * (n - 1) };
                           }),
                           x: a.x + STAGE_PAD, y: 0, width: w, height: h });
            }
            if (!all.length) continue;
            // More than fit: the strip scrolls (the mouse wheel over a
            // preview), a whole preview at a time, from the first shown.
            var room = a.height - 2 * STAGE_PAD;
            var span = function (from, to) {
                var t = 0;
                for (var k = from; k < to; k++) t += all[k].height + (k > from ? STAGE_SPACING : 0);
                return t;
            };
            var first = 0;
            if (span(0, all.length) > room) {
                var lastFirst = all.length - 1;
                while (lastFirst > 0 && span(lastFirst - 1, all.length) <= room) lastFirst--;
                first = Math.max(0, Math.min(stageScroll[space] || 0, lastFirst));
                // No further than it takes to show the window that just left.
                if (revealAt >= 0) {
                    first = Math.min(first, revealAt);
                    while (first < revealAt && span(first, revealAt + 1) > room) first++;
                }
            }
            stageScroll[space] = first;
            var items = [], used = 0;
            for (var j = first; j < all.length; j++) {
                var next = used + (items.length ? STAGE_SPACING : 0) + all[j].height;
                if (next > room) break;
                all[j].y = used + (items.length ? STAGE_SPACING : 0);
                items.push(all[j]);
                used = next;
            }
            if (!items.length) continue;
            var top = first > 0 || items.length < all.length ? a.y + STAGE_PAD : a.y + Math.round((a.height - used) / 2);
            // One horizon for the whole strip, its middle, so the previews lean
            // together as in Stage Manager instead of fanning out.
            var horizon = a.y + a.height / 2;
            items.forEach(function (it) { it.y += top; it.side = cfg.stageSide; it.space = space; it.horizon = horizon; it.quality = cfg.previewQuality; });
            items[0].moreAbove = first > 0;
            items[items.length - 1].moreBelow = first + items.length < all.length;
            // Previews step aside for a menu or one of Plasma's popups (the
            // app launcher, say), as borders do: it is in front of them.
            var shown = items.filter(function (it) {
                var r = { x: it.x - 14, y: it.y - 14, width: it.width + 28, height: it.height + 28 };
                return !popups.some(function (pr) { return overlaps(pr, r); });
            });
            out.push({ id: space, x: a.x, y: a.y, width: a.width, height: a.height, side: cfg.stageSide,
                       items: items, shown: shown, total: all.length, first: first,
                       stageIds: strip.stageIds, stageRects: strip.stageRects });
        }
        return out;
    }

    // A preview was clicked: that window takes the stage.
    function openStage(id) {
        var st = tracked[id];
        if (!st) return;
        activate(st.w);
        relayout();
    }

    // Tiles too small to use, after Trellis: they show as their app's icon
    // until zoomed into.
    function tooSmall(r) {
        return cfg.iconBelow > 0 && r && (r.width < cfg.iconBelow || r.height < cfg.iconBelow);
    }

    function iconTiles(visible, popups, fullscreenScreens) {
        var out = [];
        visible.forEach(function (st) {
            if (!isTiled(st) || st.w.fullScreen) return;
            if (specialShown() && st.special !== special.name) return;
            if (fullscreenScreens[st.w.output ? st.w.output.name : ""]) return;
            var r = copyRect(st.w.frameGeometry);
            if (!tooSmall(r) || !usableRect(r) || !onSomeScreen(r)) return;
            // A menu must never have an icon painted over it.
            for (var p = 0; p < popups.length; p++) if (overlaps(popups[p], r)) return;
            out.push({ id: st.id, x: r.x, y: r.y, width: r.width, height: r.height,
                       caption: String(st.w.caption), icon: st.w.icon });
        });
        return out;
    }

    // An icon was clicked: focus that window and zoom in until it is big
    // enough to use (or as far as the zoom goes).
    function openTile(id) {
        var st = tracked[id];
        if (!st) return;
        activate(st.w);
        var space = engine.spaceOf(id);
        var zoomed = false;
        for (var i = 0; i < 20 && engine.zoomIn(id); i++) {
            zoomed = true;
            relayout();
            if (!tooSmall(engine.tileRect(id))) break;
        }
        if (zoomed) announceZoom(space);
        relayout();
    }

    // Windows the user can currently see, excluding inactive group members.
    function visibleWindows() {
        var out = [];
        for (var id in tracked) {
            var st = tracked[id], w = st.w;
            if (w.minimized || !onCurrentActivity(w) || !onVisibleDesktop(w)) continue;
            if (st.special && st.special !== special.name) continue;
            var g = engine.groupOf(id);
            if (g && g.wins[g.active] !== id) continue;
            out.push(st);
        }
        return out;
    }

    // A panel showing, hiding or changing size changes the work area, and
    // KWin tells scripts nothing about that. Panels are windows (docks),
    // though, and report their own changes: each one has the work area checked
    // again over the next moments, as KWin catches up, rather than at the next
    // once-a-second check.
    function watchPanel(w) {
        if (!w || !w.dock) return;
        listen(w.frameGeometryChanged, panelChanged, w);
        if (w.hiddenChanged) listen(w.hiddenChanged, panelChanged, w);
    }

    function panelChanged() {
        if (env.areaSoon) env.areaSoon();
        scheduleDecorations();      // a border it covers is cut to it
    }

    function checkAreas() {
        var sig = visibleSpaces().map(function (v) { return v.space + ":" + JSON.stringify(v.area); }).join(";");
        if (sig !== lastAreas) {
            lastAreas = sig;
            relayout();
        }
    }

    // ---- actions ---------------------------------------------------------------

    function active() {
        return stOf(ws.activeWindow);
    }

    function activate(w) {
        if (w) ws.activeWindow = w;
    }

    // After a focus change made from the keyboard, bring the pointer to the
    // window, as Hyprland does — unless it is already over it.
    function warp() {
        if (!cfg.pointerFollowsFocus || !env.warpPointer) return;
        var w = ws.activeWindow;
        if (!w || contains(copyRect(w.frameGeometry), ws.cursorPos)) return;
        env.warpPointer();
    }

    var screenSlots = {
        left: "slotSwitchToLeftScreen", right: "slotSwitchToRightScreen",
        up: "slotSwitchToAboveScreen", down: "slotSwitchToBelowScreen",
    };

    // In a strip of columns, left and right mean the next and previous
    // column, not whatever happens to be in that direction on screen: the
    // columns out of view are parked off the end of the monitors.
    function scrollingNeighbour(st, dir) {
        if (!st || dir === "up" || dir === "down") return null;
        var space = engine.spaceOf(st.id);
        if (!space || engine.layoutOf(space) !== "scrolling") return null;
        return engine.cycleWindow(st.id, dir === "right" ? 1 : -1);
    }

    function focusDirection(dir) {
        var st = active();
        var along = scrollingNeighbour(st, dir);
        if (along) {
            focusWindowId(along);
            return;
        }
        var from = st ? copyRect(st.w.frameGeometry) : { x: ws.cursorPos.x, y: ws.cursorPos.y, width: 1, height: 1 };
        var cands = visibleWindows().filter(function (c) { return c !== st && onSomeScreen(copyRect(c.w.frameGeometry)); })
            .map(function (c) { return { id: c.id, rect: copyRect(c.w.frameGeometry) }; });
        var id = E.pickInDirection(from, cands, dir, engine.focusHistory());
        if (id) {
            activate(tracked[id].w);
            return;
        }
        // Nothing that way on this monitor: the monitor that way, found from
        // where the focus is. KWin's own "switch to the screen on the right"
        // goes from its idea of the active screen, which can still be the
        // other monitor just after a window came back from it.
        var here = focusedScreen();
        var there = here ? screenInDirection(here, dir) : null;
        if (there) focusScreen(there);
        else if (!here && ws[screenSlots[dir]]) ws[screenSlots[dir]]();
    }

    function tiledNeighbour(st, dir) {
        var cands = visibleWindows().filter(function (c) {
            if (c === st || !isTiled(c)) return false;
            var g = engine.groupOf(st.id);
            return !(g && g.wins.indexOf(c.id) >= 0);
        }).map(function (c) { return { id: c.id, rect: engine.tileRect(c.id) || copyRect(c.w.frameGeometry) }; });
        var from = engine.tileRect(st.id) || copyRect(st.w.frameGeometry);
        return E.pickInDirection(from, cands, dir, engine.focusHistory());
    }

    function screenInDirection(screen, dir) {
        var cands = screens().filter(function (s) { return s !== screen; })
            .map(function (s) { return { id: s.name, rect: copyRect(s.geometry) }; });
        var name = E.pickInDirection(copyRect(screen.geometry), cands, dir);
        return name ? screenByName(name) : null;
    }

    function moveToScreen(st, screen) {
        if (!screen || screen === st.w.output) return;
        var d = desktopFor(screen);
        if (isTiled(st)) {
            engine.moveToSpace(st.id, spaceFor(d, screen), {});
            syncDesktop(st);
        } else {
            if (d) st.desktop = d.id;
            guarded(function () { ws.sendClientToScreen(st.w, screen); });
        }
    }

    // Hyprland's "movewindow mon:<dir>": the window changes monitor and the
    // focus goes with it.
    function windowToMonitor(dir) {
        var st = active();
        if (!st) return;
        var to = screenInDirection(st.w.output || focusedScreen(), dir);
        if (!to) return;
        moveToScreen(st, to);
        // Hand the window to KWin on its new workspace before switching to it,
        // or the desktop change would take the focus off it.
        relayout();
        // It was already the active window, so nothing else would bring
        // Plasma's current desktop over to the monitor it just landed on.
        if (perOutput() && !native()) {
            var d = desktopFor(to);
            if (d && d !== ws.currentDesktop) guarded(function () { ws.currentDesktop = d; });
        }
        activate(st.w);
        relayout();
        warp();
    }

    function swapDirection(dir) {
        var st = active();
        if (!st) return;
        var along = scrollingNeighbour(st, dir);
        if (along) {
            engine.swap(st.id, along);
            syncDesktop(st);
            relayout();
            return;
        }
        if (!isTiled(st)) { moveToScreen(st, screenInDirection(st.w.output, dir)); return; }
        var t = tiledNeighbour(st, dir);
        if (t) {
            engine.swap(st.id, t);
            syncDesktop(st);
            syncDesktop(tracked[t]);
        } else {
            moveToScreen(st, screenInDirection(st.w.output, dir));
        }
        relayout();
    }

    function moveDirection(dir) {
        var st = active();
        if (!st) return;
        if (!isTiled(st)) { moveToScreen(st, screenInDirection(st.w.output, dir)); return; }
        var t = tiledNeighbour(st, dir);
        if (t) {
            engine.moveNextTo(st.id, t, dir);
            syncDesktop(st);
        } else {
            moveToScreen(st, screenInDirection(st.w.output, dir));
        }
        relayout();
    }

    // A keyboard resize slides the divider instead of jumping, without
    // making the apps redraw more than once: a window that grows gets its new
    // size at once, and one that shrinks keeps its old size a moment longer.
    // The animations effect meanwhile uncovers the first and covers the
    // second as the edge travels, so neither is ever scaled. Presses made
    // during a slide are added up and played as the next one.
    // "slide": holding the shrinking windows while the divider slides;
    // "release": they have been let go, and the next slide waits until they
    // have actually taken their new size (so it finds them where they are).
    // (Its state, slidePhase and the rest, is declared at the top.)

    function slideDivider(st, dx, dy) {
        if (slidePhase !== "idle") {
            if (slideQueue && slideQueue.id === st.id) {
                slideQueue.dx += dx;
                slideQueue.dy += dy;
            } else {
                slideQueue = { id: st.id, dx: dx, dy: dy };
            }
            return;
        }
        if (!engine.moveDivider(st.id, dx, dy)) return;
        holdShrinks = cfg.slideHold > 0;
        slideGrowers = {};
        relayout();
        holdShrinks = false;
        // A window may take its new size during that very layout pass, which
        // clears this; only an empty set means nothing grew.
        if (slideGrowers && !Object.keys(slideGrowers).length) slideGrowers = null;
        var any = false;
        for (var id in tracked) if (tracked[id].hold) any = true;
        if (!any) return;
        slidePhase = "slide";
        env.later(cfg.slideHold);
    }

    function later() {
        if (stopped) return;
        if (slidePhase === "slide") endSlide();
        else if (slidePhase === "release") playQueued();
    }

    // The divider has slid over the held windows: let them shrink.
    function endSlide() {
        slideGrowers = null;
        var held = {}, any = false;
        for (var id in tracked) {
            if (tracked[id].hold) {
                held[id] = true;
                any = true;
                tracked[id].hold = null;
            }
        }
        relayout();
        if (slideQueue && any) {
            slidePhase = "release";
            releasing = held;
            env.later(150);   // in case one never answers
        } else {
            playQueued();
        }
    }

    function playQueued() {
        slidePhase = "idle";
        releasing = null;
        var q = slideQueue;
        slideQueue = null;
        if (q && tracked[q.id] && (q.dx || q.dy)) slideDivider(tracked[q.id], q.dx, q.dy);
    }

    // The space the layout actions work on: where the focused window is, or
    // what the monitor in use is showing.
    function currentSpace() {
        var st = active();
        if (st && !st.special) {
            var space = engine.spaceOf(st.id);
            if (space) return space;
        }
        var screen = focusedScreen();
        return screen ? spaceFor(desktopFor(screen), screen) : null;
    }

    var LAYOUT_LABELS = { dwindle: "Dwindle", master: "Master", monocle: "Monocle", scrolling: "Scrolling", stage: "Stage" };

    // A short message on the monitor in use, the way Plasma announces a
    // volume change. Plasma's own OSD service only takes fixed kinds of
    // message, so HyprKwin draws its own.
    function announce(text, duration, always) {
        if ((!cfg.layoutOsd && !always) || !env.ui.showOsd) return;
        var screen = focusedScreen();
        if (!screen) return;
        env.ui.showOsd(text, workArea(screen, desktopFor(screen)),
                       duration === undefined ? cfg.osdDuration : duration);
    }

    // ---- keys other shortcuts hold ---------------------------------------------
    //
    // KDE gives a key to the first action that claims it, and Plasma already
    // uses several of HyprKwin's (Meta+Left, Meta+1…). tools/install.sh
    // offers to move them; installed from the store nothing does, so check
    // each default key's owner and say when it is not HyprKwin.
    var keyConflicts = null;

    // ---- the workspace keys on this keyboard layout ---------------------------
    //
    // Meta with the digit row, as the layout types it: Meta+£ for Meta+Shift+3
    // on a UK layout. An action still on a key HyprKwin gave it (the US one, or
    // another layout's) moves to this layout's; one the user rebound stays.
    var keyboard = null;                  // "layout(variant)" last seen
    var layoutDigitKeys = {};             // action -> its key on that layout
    var rebinding = false;

    function checkKeyboard(thenKeys) {
        if (stopped || !env.keyboardLayout || !env.digitTable || !SC || !SC.layoutKeys) {
            if (thenKeys) checkKeys();
            return;
        }
        env.keyboardLayout(function (lv) {
            if (stopped) return;
            var name = lv ? lv.layout + (lv.variant ? "(" + lv.variant + ")" : "") : null;
            if (!lv || name === keyboard || rebinding) {
                if (thenKeys) checkKeys();
                return;
            }
            keyboard = name;
            layoutDigitKeys = SC.layoutKeys(env.digitTable, lv.layout, lv.variant);
            fitDigitKeys(function () { checkKeys(); });
        });
    }

    function fitDigitKeys(done) {
        env.shortcutInfos(function (infos) {
            if (stopped) return;
            var current = {};
            (infos || []).forEach(function (row) {
                if (!row) return;
                current[String(row[0])] = (row[6] || []).map(Number);
            });
            var candidates = [];
            Object.keys(layoutDigitKeys).forEach(function (action) {
                var cur = current["HyprKwin " + action];
                var want = SC.keyCode(layoutDigitKeys[action]);
                if (!cur || cur.length !== 1 || !want || cur[0] === want) return;
                if (SC.ownDigitCodes(env.digitTable, action).indexOf(cur[0]) < 0) return;   // the user's
                candidates.push(action);
            });
            if (!candidates.length) {
                done();
                return;
            }
            // A key something else holds stays its: the action keeps the one
            // it has, and checkKeys says so. Another of these giving it up is
            // fine.
            var moving = {};
            candidates.forEach(function (a) { moving["HyprKwin " + a] = true; });
            var changes = {}, pending = candidates.length;
            candidates.forEach(function (action) {
                env.keyOwner(SC.keyCode(layoutDigitKeys[action]), function (owner) {
                    var holder = owner && owner.length >= 2 ? String(owner[1]) : "";
                    if (!holder || moving[holder]) changes[action] = layoutDigitKeys[action];
                    if (--pending > 0) return;
                    log("keyboard", keyboard + ":", Object.keys(changes).length, "workspace keys to its digit row");
                    if (!Object.keys(changes).length || !env.ui.rebindDigits) {
                        done();
                        return;
                    }
                    rebinding = true;
                    env.ui.rebindDigits(changes, function () {
                        rebinding = false;
                        done();
                    });
                });
            });
        });
    }

    function checkKeys() {
        if (stopped) return;
        if (!env.keyOwner || !SC || !SC.shortcutList || !SC.keyCode) {
            noticeAnimations();
            return;
        }
        // The workspace keys as this layout has them.
        var list = SC.shortcutList().map(function (s) {
            return layoutDigitKeys[s.action] ? { action: s.action, name: s.name, key: layoutDigitKeys[s.action] } : s;
        });
        // And the keys that enter a submap, which are always held too.
        Object.keys(submaps).forEach(function (name) {
            list.push({ action: "submap " + name, name: "HyprKwin submap " + name, key: submaps[name].key });
        });
        list = list.filter(function (s) { return s.key && SC.keyCode(s.key); });
        var pending = list.length, found = [];
        if (!pending) {
            noticeAnimations();
            return;
        }
        list.forEach(function (s) {
            env.keyOwner(SC.keyCode(s.key), function (owner) {
                // Nobody (or no answer) proves nothing; only another owner counts.
                if (owner && owner.length >= 2 && String(owner[1]) !== s.name) {
                    found.push({ key: s.key, action: s.action, owner: String(owner[3] || owner[1]) });
                }
                if (--pending === 0) reportKeys(found);
            });
        });
    }

    // Said once, not at every login: someone who keeps Plasma's keys has
    // heard it. A key that comes to clash later (a Plasma update) is news,
    // and is said again. The keys guide marks every one either way.
    var noticeShownUntil = 0;
    var noticesShown = [];          // this session's, for the state dump

    function reportKeys(found) {
        if (stopped) return;
        keyConflicts = found;
        found.forEach(function (c) {
            env.log("HyprKwin: " + c.key + " belongs to \"" + c.owner + "\", so " + c.action + " has no key");
        });
        var keys = found.map(function (c) { return c.key; }).sort();
        if (!keys.length || !cfg.warnKeyConflicts) {
            noticeAnimations();
            return;
        }
        once("keyConflicts", keys.join(" "), function (heard) {
            var said = heard ? heard.split(" ") : [];
            var fresh = keys.filter(function (k) { return said.indexOf(k) < 0; });
            if (heard !== null && !fresh.length) {
                noticeAnimations();
                return;
            }
            var more = keys.length > 1 ? " and " + (keys.length - 1) + " more" : "";
            notice(keys[0] + more + " still belong to other shortcuts, so those do nothing yet.\n"
                   + "Meta+K marks them. To hand them over, run in a terminal:\n"
                   + "python3 ~/.local/share/kwin/scripts/hyprkwin/contents/tools/hyprkwin-shortcuts.py apply\n"
                   + "(or rebind them in System Settings › Keyboard › Shortcuts)");
            noticeAnimations();
        });
    }

    // A message that stays up a while, after the one before it has gone.
    function notice(text) {
        var wait = Math.max(0, noticeShownUntil - Date.now());
        noticeShownUntil = Date.now() + wait + 13000;
        noticesShown.push(text);
        var show = function () { if (!stopped) announce(text, 12000, true); };
        if (wait > 0 && env.after) env.after(wait + 500, show);
        else show();
    }

    // Has this notice been given, with this value? callback(the value it was
    // given with, "" for never, or null where that cannot be known). The new
    // value is remembered either way.
    function once(key, value, callback) {
        if (!env.notices) {
            callback(null);
            return;
        }
        env.notices.get(key, function (heard) {
            if (stopped) return;
            if (heard !== null && heard !== value) env.notices.set(key, value);
            callback(heard);
        });
    }

    // The animations are a separate KWin effect, which the store cannot make
    // a dependency of this script, and which cannot say anything itself.
    var animationsChecked = false;

    function noticeAnimations() {
        if (animationsChecked || stopped || !cfg.animationsNotice || !env.animationsState) return;
        animationsChecked = true;
        env.animationsState(function (state) {
            // Installed but unable to run here (no OpenGL compositing):
            // nothing anyone could do about it from Desktop Effects.
            if (stopped || !state || state.on || (state.installed && !state.supported)) return;
            var what = state.installed ? "off" : "missing";
            once("animations", what, function (heard) {
                if (heard === what) return;
                notice(state.installed
                    ? "Window animations are off: turn on \u201cHyprKwin animations\u201d in\n"
                      + "System Settings › Window Management › Desktop Effects."
                    : "Window animations: get \u201cHyprKwin animations\u201d from\n"
                      + "System Settings › Window Management › Desktop Effects › Get New…,\n"
                      + "then log out and back in (KWin finds new effects when it starts).");
            });
        });
    }

    // ---- submaps -----------------------------------------------------------

    function loadSubmaps() {
        if (!SC || !SC.parseSubmaps || !env.ui.setSubmaps) return;
        var parsed = SC.parseSubmaps(cfg.submaps, Object.keys(actions));
        parsed.errors.forEach(function (e) { ruleErrors.push("submap, " + e); });
        submaps = {};
        var entries = [];
        parsed.submaps.forEach(function (s) {
            submaps[s.name] = s;
            entries.push({ name: s.name, key: s.key });
        });
        if (activeSubmap && !submaps[activeSubmap]) leaveSubmap();
        env.ui.setSubmaps(entries);
    }

    // A submap's keys exist only while it is on, so plain keys such as Left
    // belong to applications the rest of the time. Escape always leaves, as
    // Hyprland's "submap reset" does.
    function toggleSubmap(name) {
        if (activeSubmap === name) {
            leaveSubmap();
            return;
        }
        if (keysOpen) closeKeys();
        var submap = submaps[name];
        if (!submap) return;
        activeSubmap = name;
        zoomKeysOn = false;             // a submap's keys replace the zoom's
        var binds = submap.binds.map(function (b) {
            return { submap: name, key: b.key, action: b.action };
        });
        if (!binds.some(function (b) { return b.key.toLowerCase() === "escape"; })) {
            binds.push({ submap: name, key: "Escape", action: "leaveSubmap" });
        }
        env.ui.setSubmapBinds(binds);
        log("submap", name, "on");
        announce(name, 0, true);
    }

    // Escape zooms back out while a zoom lasts, when that is turned on: it
    // borrows the submap keys, and gives Escape back the moment the zoom ends.
    function updateZoomKeys() {
        if (!env.ui.setSubmapBinds) return;
        var space = currentSpace();
        var want = !!(cfg.zoomEscape && !activeSubmap && !keysOpen && space && engine.zoomInfo(space));
        if (want === zoomKeysOn) return;
        zoomKeysOn = want;
        env.ui.setSubmapBinds(want ? [{ submap: "zoom", key: "Escape", action: "zoomOut" }] : []);
    }

    // ---- the keys guide (Meta+K) --------------------------------------------
    //
    // Every HyprKwin shortcut on the key it actually has: KDE is asked each
    // time, so keys rebound in System Settings show as they are. While it is
    // up, Escape closes it and the arrow and page keys scroll it — held the
    // way a submap's keys are, so they are the applications' again after.
    var keysShown = null;
    var KEYS_BINDS = [
        ["Escape", "keysEscape"], ["Up", "keysLineUp"], ["Down", "keysLineDown"],
        ["PgUp", "keysPageUp"], ["PgDown", "keysPageDown"], ["Home", "keysTop"], ["End", "keysBottom"],
    ];
    // Typing searches it (issue #6). KWin gives a script's windows no
    // keyboard, so these keys are held too while it is up, and the search is
    // put together here; nothing else has the keyboard meanwhile, so a key
    // that is not held reaches no application either.
    var KEYS_TYPED = "abcdefghijklmnopqrstuvwxyz0123456789".split("").concat(["Space", "Backspace"]);

    function keysGuideBinds() {
        return KEYS_BINDS.map(function (b) { return { submap: "keys", key: b[0], action: b[1] }; })
            .concat(KEYS_TYPED.map(function (k) { return { submap: "keys", key: k.length === 1 ? k.toUpperCase() : k, type: k }; }));
    }

    function showKeys() {
        if (keysOpen) {
            closeKeys();
            return;
        }
        if (!env.shortcutInfos || !env.ui.showKeys || !SC || !SC.keysGuide) return;
        env.shortcutInfos(function (infos) {
            if (stopped || keysOpen) return;
            var screen = focusedScreen();
            if (!screen) return;
            if (activeSubmap) leaveSubmap();
            var labels = {};
            for (var slot = 1; slot <= 4; slot++) {
                var name = cfg.scratchpadNames[slot - 1];
                if (!name) continue;
                labels["toggleScratchpad" + slot] = "Toggle scratchpad “" + name + "”";
                labels["moveToScratchpad" + slot] = "Move window to/from scratchpad “" + name + "”";
            }
            var submapList = SC.parseSubmaps ? SC.parseSubmaps(cfg.submaps, Object.keys(actions)).submaps : [];
            keysShown = SC.keysGuide(infos || [], submapList, keyConflicts || [], labels);
            keysOpen = true;
            // Typing is for the search box now: the window you were in gets
            // the keyboard back when the guide closes.
            keysReturnTo = isOverlay(ws.activeWindow) ? null : ws.activeWindow;
            if (ws.activeWindow) ws.activeWindow = null;
            zoomKeysOn = false;             // the guide's Escape replaces the zoom's
            env.ui.setSubmapBinds(keysGuideBinds());
            env.ui.showKeys(keysShown, workArea(screen, desktopFor(screen)));
            log("keys guide on", screen.name);
        });
    }

    // giveBack: the focus goes back to the window you were in, unless you
    // closed the guide by going to another one.
    function closeKeys(giveBack) {
        if (!keysOpen) return;
        keysOpen = false;
        keysShown = null;
        var back = keysReturnTo;
        keysReturnTo = null;
        // Unless the pointer has given the focus to a window meanwhile.
        var now = ws.activeWindow;
        if (now && !isOverlay(now)) giveBack = false;
        if (giveBack !== false && back && (ws.windows || []).indexOf(back) >= 0) activate(back);
        if (env.ui.hideKeys) env.ui.hideKeys();
        env.ui.setSubmapBinds([]);
        // Held only while it was up: not left behind in System Settings.
        if (env.ui.forgetBinds) env.ui.forgetBinds(keysGuideBinds());
        updateZoomKeys();
        log("keys guide off");
    }

    // Whether the focus follows the pointer, by HyprKwin's setting or KWin's
    // own focus policy (anything but click to focus).
    function focusFollowsPointer() {
        if (cfg.focusFollowsMouse) return true;
        var policy = env.options ? env.options.focusPolicy : undefined;
        return policy !== undefined && policy !== null && Number(policy) !== 0;
    }

    function typeKeys(k) {
        if (keysOpen && env.ui.typeKeys) env.ui.typeKeys(k);
    }

    function keysEscape() {
        if (env.ui.clearKeysSearch && env.ui.clearKeysSearch()) return;
        closeKeys();
    }

    function scrollKeys(how) {
        if (keysOpen && env.ui.scrollKeys) env.ui.scrollKeys(how);
    }

    function leaveSubmap() {
        if (!activeSubmap) return;
        log("submap", activeSubmap, "off");
        activeSubmap = null;
        env.ui.setSubmapBinds([]);
        if (env.ui.hideOsd) env.ui.hideOsd();
    }

    function setLayout(mode) {
        var space = currentSpace();
        if (!space || !engine.setLayout(space, mode)) return;
        log("layout", space, "->", mode);
        announce(LAYOUT_LABELS[mode] || mode);
        relayout();
    }

    function cycleLayout(delta) {
        var space = currentSpace();
        if (!space) return;
        var mode = engine.cycleLayout(space, delta);
        log("layout", space, "->", mode);
        announce(LAYOUT_LABELS[mode] || mode);
        relayout();
    }

    // How much of the workspace a zoom leaves on screen.
    function announceZoom(space) {
        var z = engine.zoomInfo(space);
        announce(z ? "Zoom: " + z.shown + " of " + z.total : "Zoomed out");
    }

    function masterAction(fn) {
        var space = currentSpace();
        if (space && fn(space) !== false) relayout();
    }

    function focusWindowId(id) {
        if (id && tracked[id]) activate(tracked[id].w);
    }

    function resizeActive(dx, dy) {
        var st = active();
        if (!st || st.w.fullScreen) return;
        if (isTiled(st)) {
            if (cfg.slideDivider && env.later) slideDivider(st, dx, dy);
            else if (engine.moveDivider(st.id, dx, dy)) relayout();
        } else if (st.w.resizeable) {
            var g = st.w.frameGeometry;
            st.w.frameGeometry = env.rect(g.x - dx / 2, g.y - dy / 2, Math.max(100, g.width + dx), Math.max(100, g.height + dy));
        }
    }

    function toggleFloating() {
        var st = active();
        if (!st) return;
        if (isTiled(st)) {
            makeFloating(st);
        } else {
            if (st.pinned) unpin(st);
            st.floating = false;
            st.ruleTile = true;
            if (!shouldTile(st) || !tile(st)) st.ruleTile = false;
        }
        relayout();
    }

    // "Always float this app" and the like, from the window menu (or a key):
    // a rule for the focused window's app, added to the settings page's list
    // in place of an earlier float, tile or scratchpad rule for that app, and
    // applied to the window straight away.
    function appRule(action) {
        var st = active();
        if (!st || !env.moveRules) return;
        var cls = String(st.w.resourceClass || "");
        if (!cls) return;
        var match = "class:^(" + cls.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + ")$";
        var items = ruleText(env.readConfig("WindowRuleList", ""), "").split("\n").filter(function (l) {
            var parts = l.split(",");
            return l.trim() && !(parts.length === 2 && parts[1].trim() === match
                                 && /^(float|tile|special)\b/.test(parts[0].trim()));
        });
        items.push(action + ", " + match);
        log("window menu:", items[items.length - 1]);
        env.moveRules(items);
        if ((action === "float") === isTiled(st) && action !== "special") toggleFloating();
        if (action === "special" && !st.special) toggleActiveSpecial("special");
    }

    function togglePseudo() {
        var st = active();
        if (!st || !isTiled(st)) return;
        engine.setPseudo(st.id, engine.isPseudo(st.id) ? null : (st.floatGeom || st.natural));
        relayout();
    }

    function pin(st, on) {
        var w = st.w;
        if (on) {
            st.pinned = true;
            makeFloating(st);
            guarded(function () {
                st.prevKeepAbove = w.keepAbove;
                w.onAllDesktops = true;
                w.keepAbove = true;
            });
        } else {
            unpin(st);
        }
    }

    function unpin(st) {
        var w = st.w;
        st.pinned = false;
        guarded(function () {
            w.onAllDesktops = false;
            w.desktops = [desktopFor(w.output)];
            w.keepAbove = !!st.prevKeepAbove;
        });
    }

    function togglePin() {
        var st = active();
        if (!st) return;
        if (st.pinned) {
            unpin(st);
            st.floating = false;
            if (shouldTile(st)) tile(st);
        } else {
            pin(st, true);
        }
        relayout();
    }

    function ensureDesktop(n) {
        if (n < 1) return null;
        if (ws.desktops.length < n && cfg.autoCreateDesktops) {
            for (var i = ws.desktops.length; i < n; i++) ws.createDesktop(i, "");
        }
        return ws.desktops[n - 1] || null;
    }

    // Show a workspace on one output. The focused output is the one Plasma's
    // own current desktop follows, so everything else stays put.
    function showDesktop(screen, d, focus) {
        if (!d) return;
        if (!perOutput() || !screen) {
            if (d !== ws.currentDesktop) ws.currentDesktop = d;
            return;
        }
        if (shown[screen.name] !== d.id) {
            formerShown[screen.name] = shown[screen.name];
            shown[screen.name] = d.id;
        }
        if (native()) pushDesktop(screen, d);
        else if ((focus || screen === focusedScreen()) && d !== ws.currentDesktop) {
            releaseShown(screen);
            guarded(function () { ws.currentDesktop = d; });
        }
        relayout();
    }

    // Move the keyboard focus to another monitor, taking Plasma's current
    // desktop with it.
    function focusScreen(screen) {
        if (!screen) return;
        var d = desktopFor(screen);
        if (perOutput() && !native() && d && d !== ws.currentDesktop) guarded(function () { ws.currentDesktop = d; });
        var id = engine.lastFocused(spaceFor(d, screen), true);
        if (id && tracked[id] && !tracked[id].w.minimized) {
            activate(tracked[id].w);
            return;
        }
        // Nothing to focus there: nudge KWin's own screen focus across and
        // take the keyboard off whatever is on the other monitor.
        // (KWin's own idea of the active screen: ours follows the focused
        // window, which is still on the other monitor.)
        if (ws.slotSwitchToNextScreen) {
            var ss = screens(), guardCount = ss.length;
            while (guardCount-- > 0 && ws.activeScreen !== screen) ws.slotSwitchToNextScreen();
        }
        var act = stOf(ws.activeWindow);
        if (perOutput() && act && desktopById(act.desktop) !== d) {
            log("nothing to focus on", screen.name);
            ws.activeWindow = null;
        }
    }

    function gotoDesktop(n) {
        var d = ensureDesktop(n);
        if (!d) return;
        if (!perOutput()) {
            ws.currentDesktop = d;
            return;
        }
        var screen = focusedScreen();
        // Hyprland jumps to the monitor a workspace is already up on, or the
        // one its rule pins it to, or — hidden — the one its windows are on,
        // rather than pulling it across.
        var other = screenForWorkspace(d) || screenShowing(d, null) || screenHolding(d, screen) || screen;
        if (other !== screen) {
            if (desktopFor(other) !== d) showDesktop(other, d, true);
            focusScreen(other);
            return;
        }
        var already = desktopFor(screen) === d;
        showDesktop(screen, d);
        var id = engine.lastFocused(spaceFor(d, screen), true);
        if (id && tracked[id] && !tracked[id].w.minimized) activate(tracked[id].w);
        else if (!already) focusEmptyWorkspace(screen);
    }

    // Nothing to focus on the workspace we just switched to: make sure focus
    // does not linger on a window the user can no longer see.
    function focusEmptyWorkspace(screen) {
        var w = ws.activeWindow;
        var st = stOf(w);
        if (!st || !w.output) return;
        if (w.output === screen || desktopFor(w.output) !== desktopFor(screen)) {
            if (ws.activeWindow) ws.activeWindow = null;
        }
    }

    function cycleDesktop(delta) {
        if (!perOutput()) {
            if (delta > 0) ws.slotSwitchDesktopNext();
            else ws.slotSwitchDesktopPrevious();
            return;
        }
        var screen = focusedScreen();
        var ds = ws.desktops, cur = desktopFor(screen);
        var i = 0;
        for (var j = 0; j < ds.length; j++) if (ds[j] === cur) i = j;
        gotoDesktop(((i + delta) % ds.length + ds.length) % ds.length + 1);
    }

    function goFormerDesktop() {
        if (!perOutput()) {
            var d = desktopById(previousDesktop);
            if (d) ws.currentDesktop = d;
            return;
        }
        var screen = focusedScreen();
        var prev = desktopById(formerShown[screen.name]) || desktopById(previousDesktop);
        if (!prev) return;
        for (var i = 0; i < ws.desktops.length; i++) if (ws.desktops[i] === prev) gotoDesktop(i + 1);
    }

    // The screen on which `desktop` is currently shown, if desktops are per screen.
    // The monitor a hidden workspace's windows are on: this one if any are,
    // otherwise the one with most of them.
    function screenHolding(desktop, prefer) {
        if (prefer && engine.windows(spaceFor(desktop, prefer)).length) return prefer;
        var best = null, most = 0;
        screens().forEach(function (s) {
            var n = engine.windows(spaceFor(desktop, s)).length;
            if (n > most) { most = n; best = s; }
        });
        return best;
    }

    function screenShowing(desktop, fallback) {
        if (fallback && desktopFor(fallback) === desktop) return fallback;
        var ss = screens();
        for (var i = 0; i < ss.length; i++) if (desktopFor(ss[i]) === desktop) return ss[i];
        return fallback;
    }

    function moveToDesktop(n, follow) {
        var st = active();
        if (!st) return;
        var d = ensureDesktop(n);
        if (!d) return;
        var w = st.w;
        var origin = focusedScreen();
        if (st.special) leaveSpecial(st, true);
        if (st.pinned) unpin(st);
        st.desktop = d.id;
        guarded(function () { w.desktops = [d]; });
        var screen = screenForWorkspace(d) || screenShowing(d, w.output);
        if (isTiled(st)) {
            engine.moveToSpace(st.id, spaceFor(d, screen), {});
        } else if (shouldTile(st)) {
            tile(st);
        }
        if (screen !== w.output && !isTiled(st)) guarded(function () { ws.sendClientToScreen(w, screen); });
        // Lay out first: KWin would otherwise switch desktop by itself when we
        // activate a window it still thinks is somewhere else.
        relayout();
        if (follow) {
            showDesktop(screen, d, true);
            activate(w);
        } else if (perOutput() && screen !== origin) {
            // The window left for another monitor; stay on this one.
            focusScreen(origin);
        }
        relayout();
    }

    // Show the named scratchpad, or put it away when it is already on screen.
    // Opening one closes whichever was open, the way Hyprland only ever has
    // one special workspace on screen.
    function toggleSpecial(name) {
        name = name || SPECIAL;
        special.name = special.name === name ? null : name;
        if (specialShown()) special.screen = ws.activeScreen ? ws.activeScreen.name : null;
        var screen = screenByName(special.screen) || ws.activeScreen;
        var first = null;
        guarded(function () {
            for (var id in tracked) {
                var st = tracked[id];
                if (!st.special) continue;
                var w = st.w;
                if (st.special === special.name) {
                    w.minimized = false;
                    w.keepAbove = true;
                    if (!isTiled(st) && screen && w.output !== screen) ws.sendClientToScreen(w, screen);
                } else {
                    w.minimized = true;
                }
            }
        });
        if (specialShown()) {
            var last = engine.lastFocused(specialSpace(special.name), true);
            first = last ? tracked[last] : null;
            if (!first) {
                for (var id in tracked) {
                    if (tracked[id].special === special.name) { first = tracked[id]; break; }
                }
            }
            if (first) activate(first.w);
        }
        relayout();
    }

    function enterSpecial(st, name) {
        var w = st.w;
        if (st.pinned) unpin(st);
        st.special = name || SPECIAL;
        guarded(function () {
            st.prevKeepAbove = w.keepAbove;
            w.onAllDesktops = true;
            if (st.special === special.name) w.keepAbove = true;
            else w.minimized = true;
        });
        if (isTiled(st)) engine.moveToSpace(st.id, specialSpace(st.special), {});
        else if (shouldTile(st)) tile(st);
    }

    function leaveSpecial(st, keepDesktop) {
        var w = st.w;
        st.special = null;
        var screen = ws.activeScreen || w.output;
        guarded(function () {
            if (!keepDesktop || w.onAllDesktops) {
                w.onAllDesktops = false;
                w.desktops = [desktopFor(screen)];
            }
            w.keepAbove = !!st.prevKeepAbove;
            w.minimized = false;
        });
        if (isTiled(st)) engine.moveToSpace(st.id, spaceFor(w.desktops[0] || desktopFor(screen), screen), {});
    }

    // Slot 1 is the first name in the settings page; a slot with no name
    // still has a scratchpad of its own.
    function scratchpadName(slot) {
        return cfg.scratchpadNames[slot - 1] || ("scratchpad " + slot);
    }

    // Stash the focused window in a scratchpad, or take it out again. A
    // window already in another scratchpad moves to this one.
    function toggleActiveSpecial(name) {
        var st = active();
        if (!st) return;
        name = name || SPECIAL;
        if (st.special === name) leaveSpecial(st, false);
        else {
            if (st.special) leaveSpecial(st, false);
            enterSpecial(st, name);
        }
        relayout();
    }

    function moveWorkspaceToMonitor(dir) {
        var from = focusedScreen();
        if (!from) return;
        var to = screenInDirection(from, dir);
        if (!to) return;
        var dFrom = desktopFor(from), dTo = desktopFor(to);
        var fromSpace = spaceFor(dFrom, from), toSpace = spaceFor(dTo, to);
        var floatingOn = function (screen) {
            return visibleWindows().filter(function (st) {
                return !isTiled(st) && !st.pinned && !st.special && st.w.output === screen;
            });
        };
        if (perOutput() && dFrom !== dTo) {
            // Two workspaces trade monitors, windows and all, the way
            // Hyprland's movecurrentworkspacetomonitor does.
            var back = floatingOn(to);
            // Each workspace keeps its windows and its layout; only the
            // monitor changes, so its space is its own desktop on the other
            // monitor. (Keeping the old space ids left a new window on the
            // moved workspace in a tree of its own, on top of the others.)
            var fromDest = spaceFor(dFrom, to), toDest = spaceFor(dTo, from);
            var TMP = "swap|" + from.name;
            engine.moveSpace(fromSpace, TMP);
            engine.moveSpace(toSpace, toDest);
            engine.moveSpace(TMP, fromDest);
            carryRuled(fromSpace, fromDest);
            carryRuled(toSpace, toDest);
            shown[from.name] = dTo.id;
            shown[to.name] = dFrom.id;
            back.forEach(function (st) { guarded(function () { ws.sendClientToScreen(st.w, from); }); });
            floatingOn(from).forEach(function (st) { guarded(function () { ws.sendClientToScreen(st.w, to); }); });
            engine.windows(fromDest).concat(engine.windows(toDest)).forEach(function (id) {
                if (tracked[id]) syncDesktop(tracked[id]);
            });
            focusScreen(to);
            relayout();
            // Natively the screens switch desktops before the windows have
            // moved, which can take the focus away for a moment: give it back.
            if (native()) focusScreen(to);
            return;
        }
        // Both monitors show the same workspace: merge into the other one.
        var moved = engine.windows(fromSpace);
        engine.moveSpace(fromSpace, toSpace);
        moved.forEach(function (id) { if (tracked[id]) syncDesktop(tracked[id]); });
        floatingOn(from).forEach(function (st) { guarded(function () { ws.sendClientToScreen(st.w, to); }); });
        relayout();
    }

    // A workspace rule's layout was applied to a space that has moved: it
    // must not be applied again on top of what the user has since chosen.
    function carryRuled(from, to) {
        if (ruledSpaces[from]) ruledSpaces[to] = true;
        delete ruledSpaces[from];
    }

    function focusMonitor(delta) {
        var ss = screens();
        if (ss.length < 2) return;
        var idx = ss.indexOf(focusedScreen());
        focusScreen(ss[((idx + delta) % ss.length + ss.length) % ss.length]);
    }

    function groupAction(fn) {
        var st = active();
        if (!st || !isTiled(st)) return;
        var next = fn(st);
        if (typeof next === "string" && tracked[next]) activate(tracked[next].w);
        relayout();
    }

    actions = {
        close: function () { var st = active(); if (st) st.w.closeWindow(); else if (ws.activeWindow) ws.activeWindow.closeWindow(); },
        toggleSplit: function () {
            var st = active();
            if (!st) return;
            var dir = engine.toggleSplit(st.id);
            if (!dir) return;
            announce(dir === "h" ? "Split: side by side" : "Split: stacked");
            relayout();
        },
        swapSplit: function () { var st = active(); if (st && engine.swapSplit(st.id)) relayout(); },
        toggleFloating: toggleFloating,
        ruleFloatApp: function () { appRule("float"); },
        ruleTileApp: function () { appRule("tile"); },
        ruleScratchpadApp: function () { appRule("special"); },
        pseudo: togglePseudo,
        fullscreen: function () { var w = ws.activeWindow; if (w) w.fullScreen = !w.fullScreen; },
        maximize: function () { var w = ws.activeWindow; if (w) w.setMaximize(!isMaximized(w), !isMaximized(w)); },
        pin: togglePin,
        focusLeft: function () { focusDirection("left"); warp(); },
        focusRight: function () { focusDirection("right"); warp(); },
        focusUp: function () { focusDirection("up"); warp(); },
        focusDown: function () { focusDirection("down"); warp(); },
        swapLeft: function () { swapDirection("left"); },
        swapRight: function () { swapDirection("right"); },
        swapUp: function () { swapDirection("up"); },
        swapDown: function () { swapDirection("down"); },
        moveLeft: function () { moveDirection("left"); },
        moveRight: function () { moveDirection("right"); },
        moveUp: function () { moveDirection("up"); },
        moveDown: function () { moveDirection("down"); },
        resizeLeft: function () { resizeActive(-cfg.resizeStep, 0); },
        resizeRight: function () { resizeActive(cfg.resizeStep, 0); },
        resizeUp: function () { resizeActive(0, -cfg.resizeStep); },
        resizeDown: function () { resizeActive(0, cfg.resizeStep); },
        resizeLeftSmall: function () { resizeActive(-cfg.resizeStep / 4, 0); },
        resizeRightSmall: function () { resizeActive(cfg.resizeStep / 4, 0); },
        resizeUpSmall: function () { resizeActive(0, -cfg.resizeStep / 4); },
        resizeDownSmall: function () { resizeActive(0, cfg.resizeStep / 4); },
        resizeLeftLarge: function () { resizeActive(-cfg.resizeStep * 3, 0); },
        resizeRightLarge: function () { resizeActive(cfg.resizeStep * 3, 0); },
        resizeUpLarge: function () { resizeActive(0, -cfg.resizeStep * 3); },
        resizeDownLarge: function () { resizeActive(0, cfg.resizeStep * 3); },
        nextDesktop: function () { cycleDesktop(1); },
        previousDesktop: function () { cycleDesktop(-1); },
        formerDesktop: goFormerDesktop,
        toggleSpecial: function () { toggleSpecial(SPECIAL); },
        moveToSpecial: function () { toggleActiveSpecial(SPECIAL); },
        workspaceToMonitorLeft: function () { moveWorkspaceToMonitor("left"); },
        workspaceToMonitorRight: function () { moveWorkspaceToMonitor("right"); },
        workspaceToMonitorUp: function () { moveWorkspaceToMonitor("up"); },
        workspaceToMonitorDown: function () { moveWorkspaceToMonitor("down"); },
        windowToMonitorLeft: function () { windowToMonitor("left"); },
        windowToMonitorRight: function () { windowToMonitor("right"); },
        windowToMonitorUp: function () { windowToMonitor("up"); },
        windowToMonitorDown: function () { windowToMonitor("down"); },
        focusNextMonitor: function () { focusMonitor(1); warp(); },
        focusPreviousMonitor: function () { focusMonitor(-1); warp(); },
        toggleGroup: function () { groupAction(function (st) { engine.toggleGroup(st.id); }); },
        leaveGroup: function () { groupAction(function (st) { engine.leaveGroup(st.id); return st.id; }); },
        groupNext: function () { groupAction(function (st) { return engine.groupCycle(st.id, 1); }); },
        groupPrevious: function () { groupAction(function (st) { return engine.groupCycle(st.id, -1); }); },
        intoGroupLeft: function () { intoGroup("left"); },
        intoGroupRight: function () { intoGroup("right"); },
        intoGroupUp: function () { intoGroup("up"); },
        intoGroupDown: function () { intoGroup("down"); },
        groupNextAlt: function () { actions.groupNext(); },
        groupPreviousAlt: function () { actions.groupPrevious(); },
        cycleLayout: function () { cycleLayout(1); },
        cycleLayoutBack: function () { cycleLayout(-1); },
        layoutDwindle: function () { setLayout("dwindle"); },
        layoutMaster: function () { setLayout("master"); },
        layoutMonocle: function () { setLayout("monocle"); },
        layoutScrolling: function () { setLayout("scrolling"); },
        layoutStage: function () { setLayout("stage"); },
        stageLeave: leaveStage,
        masterSwap: function () {
            var st = active();
            if (st && engine.swapWithMaster(st.id)) {
                syncDesktop(st);
                relayout();
            }
        },
        masterFocus: function () {
            var space = currentSpace();
            if (space) focusWindowId(engine.firstMaster(space));
            warp();
        },
        masterCountIncrease: function () { masterAction(function (space) { return engine.setMasterCount(space, 1); }); },
        masterCountDecrease: function () { masterAction(function (space) { return engine.setMasterCount(space, -1); }); },
        masterOrientationNext: function () {
            masterAction(function (space) { log("master area", engine.cycleMasterOrientation(space, 1)); });
        },
        masterOrientationPrevious: function () {
            masterAction(function (space) { log("master area", engine.cycleMasterOrientation(space, -1)); });
        },
        zoomIn: function () {
            var st = active();
            if (!st || !isTiled(st) || !engine.zoomIn(st.id)) return;
            announceZoom(engine.spaceOf(st.id));
            relayout();
        },
        zoomOut: function () {
            var space = currentSpace();
            if (!space || !engine.zoomOut(space)) return;
            announceZoom(space);
            relayout();
        },
        cycleNext: function () { var st = active(); if (st) focusWindowId(engine.cycleWindow(st.id, 1)); warp(); },
        cyclePrevious: function () { var st = active(); if (st) focusWindowId(engine.cycleWindow(st.id, -1)); warp(); },
        retile: function () { reloadConfig(); },
        leaveSubmap: leaveSubmap,
        toggleSubmap: toggleSubmap,
        showKeys: showKeys,
        closeKeys: function () { closeKeys(); },
        keysEscape: keysEscape,
        keysLineUp: function () { scrollKeys("lineUp"); },
        keysLineDown: function () { scrollKeys("lineDown"); },
        keysPageUp: function () { scrollKeys("pageUp"); },
        keysPageDown: function () { scrollKeys("pageDown"); },
        keysTop: function () { scrollKeys("top"); },
        keysBottom: function () { scrollKeys("bottom"); },
    };
    for (var n = 1; n <= 10; n++) {
        (function (i) {
            actions["desktop" + i] = function () { gotoDesktop(i); };
            actions["moveToDesktop" + i] = function () { moveToDesktop(i, true); };
            actions["moveToDesktopSilent" + i] = function () { moveToDesktop(i, false); };
            if (i <= 5) actions["groupWindow" + i] = function () { groupAction(function (st) { return engine.groupSelect(st.id, i - 1); }); };
        })(n);
    }
    for (var k = 1; k <= 4; k++) {
        (function (slot) {
            actions["toggleScratchpad" + slot] = function () { toggleSpecial(scratchpadName(slot)); };
            actions["moveToScratchpad" + slot] = function () { toggleActiveSpecial(scratchpadName(slot)); };
        })(k);
    }

    function intoGroup(dir) {
        groupAction(function (st) {
            var t = tiledNeighbour(st, dir);
            if (t && engine.joinGroup(st.id, t)) {
                syncDesktop(st);
                return st.id;
            }
        });
    }

    // ---- focus follows mouse ----------------------------------------------------

    function onCursorMoved() {
        if (!cfg.focusFollowsMouse || drag) return;
        var under = ws.windowAt(ws.cursorPos, 1);
        if (!under || !under.length) return;
        var w = under[0];
        var st = stOf(w);
        if (!st || w === ws.activeWindow || w.minimized || !w.wantsInput) return;
        var act = ws.activeWindow;
        // Don't steal focus from an open popup/menu of the active window.
        if (act && (act.popupWindow || act.transient && !stOf(act))) return;
        activate(w);
    }

    // ---- lifecycle -----------------------------------------------------------------

    // Rules from before the settings page had its list were kept as one text
    // entry. They still apply, but the page cannot show them, so they move
    // into the list - through plasmashell, as KWin scripts cannot write their
    // own settings. Without plasmashell they keep applying from where they
    // are, and the next start tries again.
    var legacyRulesMoved = false;

    function moveLegacyRules() {
        if (legacyRulesMoved || !env.moveRules) return;
        var rc = env.readConfig;
        var legacy = String(rc("WindowRules", "") || "");
        if (!legacy.trim()) return;
        legacyRulesMoved = true;
        var items = ruleText(rc("WindowRuleList", ""), legacy).split("\n").filter(function (l) { return l.trim(); });
        log("moving", items.length, "window rules into the settings page's list");
        env.moveRules(items);
    }

    // Fullscreen and maximize rules move to Plasma's own window rules, which
    // do the same (see plasmaRule in rules.js), once and for good: a line
    // added to the list later moves at the next start or settings change.
    // Lines Plasma's rules cannot express (floating:) stay and keep working,
    // as do all of them without plasmashell, until it is there.
    var plasmaRulesMoving = false;

    function movePlasmaRules() {
        if (plasmaRulesMoving || !env.toPlasmaRules) return;
        var rc = env.readConfig;
        if (String(rc("WindowRules", "") || "").trim()) return;     // moveLegacyRules goes first
        var items = ruleText(rc("WindowRuleList", ""), "").split("\n").filter(function (l) { return l.trim(); });
        var moved = [], keep = [];
        items.forEach(function (line) {
            var p = R.plasmaRule(line);
            if (p && p.entries) moved.push(p.entries);
            else keep.push(line);
            if (p && p.why) log("window rule kept:", line, "-", p.why);
        });
        if (!moved.length) return;
        plasmaRulesMoving = true;
        log("moving", moved.length, "window rules to Plasma's window rules");
        env.toPlasmaRules(moved, keep, function (done) {
            plasmaRulesMoving = false;
            if (!done || stopped) return;
            notice(moved.length === 1
                ? "A fullscreen or maximize window rule is now one of Plasma's window rules, which do the same: System Settings › Window Management › Window Rules"
                : moved.length + " fullscreen and maximize window rules are now Plasma's window rules, which do the same: System Settings › Window Management › Window Rules");
        });
    }

    function reloadConfig() {
        loadConfig();
        moveLegacyRules();
        movePlasmaRules();
        reloads++;
        log("configuration reloaded");
        for (var id in tracked) {
            var st = tracked[id];
            setTiledDecoration(st, isTiled(st));
            st.placed = null;
        }
        applyAllOpacity();
        relayout();
    }

    function start() {
        loadConfig();
        moveLegacyRules();
        movePlasmaRules();
        // A previous instance (an upgrade, or a crash) can leave its overlay
        // windows behind; they are ownerless, so close them before we draw ours.
        var stale = ws.windows || [];
        for (var k = 0; k < stale.length; k++) {
            var sw = stale[k];
            if (sw && sw.pid <= 0 && !sw.resourceClass && String(sw.caption) === OVERLAY_TITLE) {
                log("closing stale overlay window");
                sw.closeWindow();
            }
        }
        var initial = [];
        var list = ws.windows || ws.stackingOrder;
        for (var i = 0; i < list.length; i++) initial.push(list[i]);
        // Insert left-to-right, top-to-bottom so the initial tree roughly
        // matches where windows already are.
        initial.sort(function (a, b) { return (a.x - b.x) || (a.y - b.y); });
        initial.forEach(function (w) {
            hideOverlay(w);
            watchPanel(w);
            var st = track(w, true);
            if (st && isTiled(st)) engine.focused(st.id);
        });
        if (ws.activeWindow && stOf(ws.activeWindow)) engine.focused(idOf(ws.activeWindow));

        // Plasma restores the desktop you left; a tiling session normally
        // wants to start from the first workspace. An upgrade reloading the
        // script mid-session leaves you where you are.
        var upgrading = cfg.reloadedAt > 0 && Math.abs(Date.now() / 1000 - cfg.reloadedAt) < 120;
        if (cfg.startOnFirstDesktop && ws.desktops.length && !upgrading) {
            ws.currentDesktop = ws.desktops[0];
        }
        // A new session starts with the current workspace on the first
        // monitor, as Hyprland does, rather than wherever KWin happened to
        // put the pointer. An upgrade keeps each monitor as it was.
        var first = screens()[0];
        if (!upgrading && first && perOutput()) {
            shown[first.name] = ws.currentDesktop.id;
            // Natively, say so to KWin at once, or the next pass would take
            // in whatever that screen was showing instead.
            if (native()) pushDesktop(first, ws.currentDesktop);
        }
        refreshShown();
        for (var tid in tracked) tracked[tid].desktop = desktopIdFor(tracked[tid].w);

        listen(ws.windowAdded, function (w) {
            hideOverlay(w);
            if (w.dock) {
                watchPanel(w);
                panelChanged();
            }
            var st = track(w, false);
            if (st) relayout();
            else if (!isOverlay(w)) scheduleDecorations();  // a menu may cover a border
        });
        listen(ws.windowRemoved, function (w) {
            if (w.dock) {
                forgetConnections(w);
                panelChanged();
            }
            if (!stOf(w)) {
                if (!isOverlay(w)) scheduleDecorations();   // a menu closing frees a border
                return;
            }
            untrack(w);
            relayout();
        });
        listen(ws.windowActivated, function (w) {
            applyAllOpacity();
            // Going to a window means you are done reading.
            // Going to a window means you are done reading - unless the focus
            // only followed the pointer there.
            if (keysOpen && w && !isOverlay(w) && !focusFollowsPointer()) closeKeys(false);
            var st = stOf(w);
            if (st && !drag && retileStray(st, "focused")) schedule();
            if (st) {
                if (st.id !== lastActiveId) {
                    prevActiveId = lastActiveId;
                    lastActiveId = st.id;
                    lastActivation = Date.now();
                }
                var before = engine.groupOf(st.id);
                if (!engine.inZoom(st.id)) {
                    engine.zoomReset(engine.spaceOf(st.id));
                    schedule();
                }
                engine.focused(st.id);
                // A strip of columns is laid out around the focused one, so
                // moving the focus scrolls it.
                var space = engine.spaceOf(st.id);
                if (space && (engine.layoutOf(space) === "scrolling" || engine.layoutOf(space) === "stage")) schedule();
                // The focused monitor is the one Plasma's current desktop
                // follows, so focus crossing monitors brings it along. Not
                // for a focus change our own switch made: KWin focuses a
                // window on the desktop it has just switched to, which may
                // belong to another (one still on its way to its monitor),
                // and following that back and forth never ends.
                if (perOutput() && !native() && !syncing && w.output && !st.special && !st.pinned) {
                    // Its own workspace, not the output's: a window that has
                    // just been moved may not have landed yet.
                    var d = desktopById(st.desktop) || desktopFor(w.output);
                    if (d && d !== ws.currentDesktop) {
                        guarded(function () { ws.currentDesktop = d; });
                        schedule();
                    }
                }
                if (before && before.wins[before.active] !== st.id) relayout();
            }
            scheduleDecorations();
        });
        listen(ws.currentDesktopChanged, function (prev) {
            if (prev) previousDesktop = prev.id;
            // Plasma switched desktop by itself (pager, its own shortcuts):
            // that applies to the monitor the user is on.
            if (activityChanged()) {
                // Part of an activity switch, not a workspace switch.
            } else if (!syncing && perOutput() && !native()) {
                var screen = focusedScreen();
                if (screen && shown[screen.name] !== ws.currentDesktop.id) {
                    formerShown[screen.name] = shown[screen.name];
                    shown[screen.name] = ws.currentDesktop.id;
                }
            }
            schedule();
        });
        listen(ws.desktopsChanged, schedule);
        if (ws.stackingOrderChanged) listen(ws.stackingOrderChanged, scheduleDecorations);
        listen(ws.screensChanged, function () {
            log("monitors now", screens().map(function (s) {
                var g = s.geometry;
                return s.name + " " + g.width + "x" + g.height + "+" + g.x + "+" + g.y;
            }).join(", ") || "none");
            // KWin resizes windows itself when monitors come and go (onto
            // its stand-in output and back, say), and a tile we already gave
            // a window is otherwise never sent again: send every one afresh.
            for (var id in tracked) tracked[id].placed = null;
            schedule();
        });
        listen(ws.currentActivityChanged, function () {
            activityChanged();
            focusAfterActivity();
            schedule();
        });
        listen(ws.virtualScreenGeometryChanged, schedule);
        if (env.options && env.options.perOutputVirtualDesktopsChanged) {
            listen(env.options.perOutputVirtualDesktopsChanged, schedule);
        }
        relayout();
        if (env.store) env.store.load(restoreLayouts);
        else layoutsRestored = true;
    }

    // Restore windows to a plain Plasma state when the script is unloaded.
    function onSomeScreen(r) {
        return screens().some(function (s) { return overlaps(r, copyRect(s.geometry)); });
    }

    function stop() {
        stopped = true;
        disconnectAll();
        guarded(function () {
            for (var id in tracked) {
                var st = tracked[id], w = st.w;
                // A column the scrolling layout parked past the monitors.
                var g = copyRect(w.frameGeometry);
                if (!w.minimized && !onSomeScreen(g)) {
                    var space = engine.spaceOf(id);
                    var p = space && !isSpecialSpace(space) ? parseSpace(space) : null;
                    var screen = (p && p.screen) || w.output || screens()[0];
                    if (screen) {
                        var a = workArea(screen, desktopFor(screen));
                        var width = Math.min(g.width, a.width), height = Math.min(g.height, a.height);
                        w.frameGeometry = env.rect(Math.round(a.x + (a.width - width) / 2),
                                                   Math.round(a.y + (a.height - height) / 2), width, height);
                    }
                }
                st.ruleNoBorder = false;
                setTiledDecoration(st, false);
                if (st.origOpacity !== undefined) w.opacity = st.origOpacity;
                // Undo the all-desktops trick that kept other monitors visible.
                if (!st.special && !st.pinned && w.onAllDesktops) {
                    var d = desktopById(st.desktop);
                    w.onAllDesktops = false;
                    if (d) w.desktops = [d];
                }
                if (st.special) {
                    w.onAllDesktops = false;
                    w.keepAbove = !!st.prevKeepAbove;
                    w.minimized = false;
                }
            }
        });
        // The QML side has already hidden the overlays; pushing empty lists
        // here would re-run their visibility bindings mid-teardown.
    }

    return {
        start: start,
        stop: stop,
        relayout: relayout,
        later: later,
        updateDecorations: updateDecorations,
        checkAreas: checkAreas,
        reloadConfig: reloadConfig,
        checkKeys: checkKeys,
        checkKeyboard: checkKeyboard,
        openTile: openTile,
        openStage: openStage,
        dropOnStage: dropOnStage,
        separateStage: separateStage,
        closeStagePreview: closeStagePreview,
        scrollStage: scrollStage,
        stageTransitionDone: stageTransitionDone,
        onCursorMoved: onCursorMoved,
        actions: actions,
        typeKeys: typeKeys,
        config: function () { return cfg; },
        ruleErrors: function () { return ruleErrors.slice(); },
        selectTab: function (id) {
            var st = tracked[id];
            if (!st) return;
            engine.focused(id);
            activate(st.w);
            relayout();
        },
        // Introspection for tests and debugging.
        state: function () {
            var act = stOf(ws.activeWindow);
            var out = {
                special: specialShown(), scratchpad: special.name, submap: activeSubmap, spaces: {}, windows: {}, active: act ? act.id : null,
                desktops: ws.desktops.map(function (d) { return d.id; }), currentDesktop: ws.currentDesktop.id,
                groupBars: groupBars.map(function (b) { return { id: b.id, x: b.x, y: b.y, width: b.width, height: b.height, tabs: b.tabs.map(function (t) { return t.id; }) }; }),
                ruleErrors: ruleErrors.slice(),
                config: cfg,
                configReloads: reloads,
                cursor: { x: ws.cursorPos.x, y: ws.cursorPos.y },
                popups: popupRects(),
                layouts: (function () {
                    var out = {};
                    engine.spaces().forEach(function (space) {
                        var p = engine.masterParams(space);
                        out[space] = { layout: engine.layoutOf(space), factor: Math.round(p.factor * 1000) / 1000,
                                       masters: p.count, orientation: p.orientation, zoom: engine.zoomInfo(space) };
                    });
                    return out;
                })(),
                shown: perOutput() ? shown : null,
                layoutsRestored: layoutsRestored,
                nativeDesktops: native(),
                keyConflicts: keyConflicts,
                keysGuide: keysOpen ? keysShown : null,
                notices: noticesShown.slice(),
                timing: JSON.parse(JSON.stringify(timing)),
                // HyprKwin's own windows that KWin has: borders, tab bars,
                // icon tiles, messages. The soak test watches for a leak.
                overlayWindows: (ws.windows || []).filter(isOverlay).length,
                iconTiles: lastIconTiles,
                stagePreviews: lastStagePreviews,
                dim: lastDim,
                zoomEscape: zoomKeysOn,
            };
            engine.spaces().forEach(function (s) { out.spaces[s] = engine.dump(s); });
            for (var id in tracked) {
                var st = tracked[id], g = st.w.frameGeometry;
                out.windows[id] = {
                    caption: String(st.w.caption), "class": String(st.w.resourceClass), tiled: isTiled(st), floating: st.floating, special: !!st.special, scratchpad: st.special || null,
                    pinned: st.pinned, space: engine.spaceOf(id), geometry: { x: g.x, y: g.y, width: g.width, height: g.height },
                    minimized: st.w.minimized, noBorder: st.w.noBorder, keepAbove: st.w.keepAbove,
                    demandsAttention: !!st.w.demandsAttention, opacity: st.w.opacity,
                    onAllDesktops: st.w.onAllDesktops, desktops: st.w.desktops.map(function (d) { return d.id; }),
                    output: st.w.output ? st.w.output.name : null, workspace: st.desktop,
                };
            }
            return out;
        },
    };
}
