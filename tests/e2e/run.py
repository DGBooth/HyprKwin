#!/usr/bin/env python3
"""End-to-end tests against a headless nested KWin.

    python3 tests/e2e/run.py            # all tests
    python3 tests/e2e/run.py swap group # tests whose name contains a word
"""
import json
import os
import re
import shutil
import sys
import time
import traceback

from pathlib import Path

from fakeinput import BTN_RIGHT
from sandbox import Sandbox, Skip

ROOT_DIR = Path(__file__).resolve().parents[2]

TESTS = []

def gaps_out_state(n):
    return {"left": n, "top": n, "right": n, "bottom": n}


def test(fn=None, **opts):
    def wrap(f):
        f.opts = opts
        TESTS.append(f)
        return f
    return wrap(fn) if fn else wrap


def eq(actual, expected, what=""):
    if actual != expected:
        raise AssertionError("%s: expected %r, got %r" % (what, expected, actual))


# 1920x1080, gaps_out 10, gaps_in 5 (two windows are 10px apart)
A3 = (10, 10, 945, 1060)
B3 = (965, 10, 945, 525)
C3 = (965, 545, 945, 525)
FULL = (10, 10, 1900, 1060)
LEFT = (10, 10, 945, 1060)
RIGHT = (965, 10, 945, 1060)


def three(sb):
    for t in "ABC":
        sb.spawn(t)


@test
def dwindle_layout(sb):
    sb.spawn("A")
    eq(sb.geometry("A"), FULL, "single window")
    sb.spawn("B")
    s = sb.state()
    eq(sb.geometry("A", s), LEFT, "A")
    eq(sb.geometry("B", s), RIGHT, "B")
    sb.spawn("C")
    s = sb.state()
    eq([sb.geometry(t, s) for t in "ABC"], [A3, B3, C3], "three windows")
    eq(sb.window("A", s)["noBorder"], True, "title bars hidden")


@test
def close_retiles(sb):
    three(sb)
    sb.clients[1].kill()  # B
    sb.wait_for(lambda s: len(s["windows"]) == 2, "B gone")
    sb.settle()
    s = sb.state()
    eq(sb.geometry("C", s), RIGHT, "C takes B's space")


@test
def focus_and_swap(sb):
    three(sb)  # C is active
    sb.invoke("focusLeft")
    s = sb.state()
    eq(s["active"], sb.window("A", s)["id"], "focus left from C")
    sb.invoke("focusRight")
    s = sb.state()
    eq(s["active"], sb.window("C", s)["id"], "focus right returns to most recent (C)")
    sb.invoke("focusUp")
    s = sb.state()
    eq(s["active"], sb.window("B", s)["id"], "focus up")
    sb.invoke("swapLeft")
    s = sb.state()
    eq(sb.geometry("B", s), A3, "B swapped into A's slot")
    eq(sb.geometry("A", s), B3, "A swapped into B's slot")


@test
def toggle_split_and_resize(sb):
    sb.spawn("A")
    sb.spawn("B")
    sb.invoke("toggleSplit")
    s = sb.state()
    eq(sb.geometry("A", s), (10, 10, 1900, 525), "A on top after togglesplit")
    eq(sb.geometry("B", s), (10, 545, 1900, 525), "B below")
    sb.invoke("toggleSplit")
    # Meta+= moves the divider right, whichever side of it the window is:
    # with B (the right window) focused, B shrinks.
    sb.invoke("resizeRight")
    s = sb.state()
    eq(sb.geometry("A", s), (10, 10, 1045, 1060), "divider moved right: A grew")
    eq(sb.geometry("B", s), (1065, 10, 845, 1060), "B shrank")
    sb.invoke("focusLeft")
    sb.invoke("resizeLeft")   # and Meta+- moves it back left, from A's side too
    sb.invoke("resizeLeft")
    s = sb.state()
    eq(sb.geometry("A", s), (10, 10, 845, 1060), "divider moved left twice")
    eq(sb.geometry("B", s), (865, 10, 1045, 1060), "B grew")
    sb.invoke("resizeDown")   # A has nothing above or below it
    eq(sb.geometry("A"), (10, 10, 845, 1060), "no vertical split: nothing moves")


def layout_of(sb, s=None):
    s = s or sb.state()
    spaces = [v for k, v in s["layouts"].items() if not k.startswith("special")]
    return spaces[0] if len(spaces) == 1 else {k: v for k, v in s["layouts"].items()}


@test
def layouts_can_be_switched_per_workspace(sb):
    """Dwindle, master and monocle, chosen per workspace."""
    three(sb)
    eq(layout_of(sb)["layout"], "dwindle", "dwindle to start with")
    sb.invoke("cycleLayout")
    s = sb.state()
    eq(layout_of(sb, s)["layout"], "master", "next layout")
    a, b, c = (sb.geometry(t, s) for t in "ABC")
    eq(a[3], 1060, "the master fills the height")
    eq(a[2] > b[2], True, "and is wider than the stack: %r vs %r" % (a, b))
    eq((b[0], c[0]), (a[0] + a[2] + 10, a[0] + a[2] + 10), "the stack sits beside it")
    eq((b[1], c[1] > b[1], b[3] == c[3]), (10, True, True), "stacked evenly")
    sb.invoke("cycleLayout")
    s = sb.state()
    eq(layout_of(sb, s)["layout"], "monocle", "and the next")
    eq([sb.geometry(t, s) for t in "ABC"], [FULL] * 3, "monocle: all of them full size")
    sb.invoke("cycleLayout")
    eq(layout_of(sb)["layout"], "scrolling", "then the strip")
    sb.invoke("cycleLayout")
    eq(layout_of(sb)["layout"], "stage", "then the stage")
    sb.invoke("cycleLayout")
    s = sb.state()
    eq(layout_of(sb, s)["layout"], "dwindle", "round again")
    eq([sb.geometry(t, s) for t in "ABC"], [A3, B3, C3], "laid out as before")
    # Another workspace keeps its own layout.
    sb.invoke("layoutMonocle")
    sb.invoke("desktop2")
    sb.spawn("D")
    s = sb.state()
    layouts = {v["layout"] for v in s["layouts"].values()}
    eq(layouts, {"monocle", "dwindle"}, "one workspace each: %r" % s["layouts"])
    eq(sb.geometry("D", s), FULL, "the new workspace is still dwindle")


def osd_boxes(sb):
    """Overlay windows that look like the on-screen message, not a border."""
    out = []
    for geom in sb.overlays():
        pos, size = geom.split(" ")
        x, y = (int(v) for v in pos.split(","))
        w, h = (int(v) for v in size.split("x"))
        if y > 600 and 20 < h < 200 and w > 80:
            out.append((x, y, w, h))
    return out


@test(config={"OsdDuration": 4000})
def changing_layout_shows_a_message(sb):
    """Like Plasma's own on-screen display: a short message naming the new
    layout, which fades after a moment."""
    sb.spawn("A")
    sb.spawn("B")
    # Meta+J, which changes how the next window splits, says so too.
    sb.invoke("toggleSplit", settle=False)
    time.sleep(0.4)
    eq(len(osd_boxes(sb)), 1, "the split message shows: %r" % (sb.overlays(),))
    time.sleep(4.5)
    eq(osd_boxes(sb), [], "and it goes away")
    sb.invoke("cycleLayout", settle=False)
    time.sleep(0.4)
    boxes = osd_boxes(sb)
    eq(len(boxes), 1, "the layout message shows: %r" % (sb.overlays(),))
    x, y, w, h = boxes[0]
    eq(abs((x + w / 2) - 960) < 60, True, "centred across the screen: %r" % (boxes,))
    eq(y > 700, True, "near the bottom: %r" % (boxes,))


@test(config={"OsdDuration": 6000, "BorderSize": 6, "ActiveBorderSource": 1,
              "ActiveBorderColor": "255,0,0"})
def the_message_is_framed_in_the_border_colour(sb):
    """The message wears the focus border's colours, so it matches the window
    it is telling you about."""
    sb.spawn("A")
    sb.invoke("cycleLayout", settle=False)
    time.sleep(0.4)
    boxes = osd_boxes(sb)
    eq(len(boxes), 1, "a message is on screen: %r" % (sb.overlays(),))
    x, y, w, h = boxes[0]
    shot = sb.base / "osd-colour.png"
    sb.screenshot(shot)
    eq(near(pixel(sb, shot, x + w // 2, y + 2), (255, 0, 0)), True, "the frame is the border colour")
    # And col.active_border's gradient runs around it, as it does around a window.
    sb.configure(ActiveBorderSource=2, ActiveBorderColor2="0,0,255", BorderGradientAngle=0)
    sb.invoke("cycleLayout", settle=False)
    time.sleep(0.5)
    x, y, w, h = osd_boxes(sb)[0]
    shot = sb.base / "osd-gradient.png"
    sb.screenshot(shot)
    left = pixel(sb, shot, x + 3, y + h // 2)
    right = pixel(sb, shot, x + w - 4, y + h // 2)
    eq(left[0] > left[2] and right[2] > right[0], True,
       "red at one end, blue at the other: %r %r" % (left, right))


@test(config={"LayoutOsd": "false"})
def the_message_can_be_turned_off(sb):
    sb.spawn("A")
    sb.spawn("B")
    sb.invoke("cycleLayout", settle=False)
    time.sleep(0.4)
    eq(osd_boxes(sb), [], "no message: %r" % (sb.overlays(),))


@test(config={"DefaultLayout": 1, "MasterFactor": "0.5"})
def master_layout_can_be_rearranged(sb):
    """Hyprland's layoutmsg: swap with master, more masters, move the master
    area round, and the divider keys resizing it."""
    three(sb)                                    # C focused
    s = sb.state()
    eq(layout_of(sb, s)["layout"], "master", "the default layout is used")
    eq(sb.geometry("A", s)[2], 945, "A is the master at 50%")
    sb.invoke("masterSwap")
    s = sb.state()
    eq(sb.geometry("C", s)[2], 945, "C swapped into the master area")
    eq(sb.geometry("A", s)[0] > 900, True, "A went to the stack: %r" % (sb.geometry("A", s),))
    sb.invoke("masterFocus")
    s = sb.state()
    eq(s["active"], sb.window("C", s)["id"], "focus follows to the master")
    sb.invoke("masterCountIncrease")
    s = sb.state()
    eq(layout_of(sb, s)["masters"], 2, "two masters")
    eq(sb.geometry("B", s)[2], 945, "B joined the master area: %r" % (sb.geometry("B", s),))
    sb.invoke("masterOrientationNext")
    s = sb.state()
    eq(layout_of(sb, s)["orientation"], "right", "master area moved right")
    eq(sb.geometry("C", s)[0] > sb.geometry("A", s)[0], True, "masters are on the right now")
    sb.invoke("resizeRight")                     # the divider goes right: masters shrink
    s = sb.state()
    eq(round(layout_of(sb, s)["factor"], 2), 0.45, "master area resized")
    eq(sb.geometry("C", s)[2], 846, "and the masters with it (a 100px step is a share of the screen)")


@test(config={"DefaultLayout": 2})
def monocle_layout_shows_one_window_at_a_time(sb):
    three(sb)
    s = sb.state()
    eq([sb.geometry(t, s) for t in "ABC"], [FULL] * 3, "all full size")
    eq(s["active"], sb.window("C", s)["id"], "the newest is focused")
    sb.invoke("cycleNext")
    s = sb.state()
    eq(s["active"], sb.window("A", s)["id"], "cycling wraps round to A")
    sb.invoke("cyclePrevious")
    eq(sb.state()["active"], sb.window("C", s)["id"], "and back")


@test(config={"DefaultLayout": 3, "ColumnWidth": "0.5"})
def scrolling_layout_shows_whole_columns(sb):
    """A strip of columns: only whole ones are on screen, focus scrolls the
    strip, and left/right follow the strip rather than the screen."""
    three(sb)                                     # C focused, columns A B C
    s = sb.state()
    eq(layout_of(sb, s)["layout"], "scrolling", "the strip layout")
    b, c = sb.geometry("B", s), sb.geometry("C", s)
    eq((b[0], b[2]), (10, 945), "B fills the left half")
    eq((c[0], c[2]), (965, 945), "C the right half")
    eq(sb.geometry("A", s)[0] > 1920, True, "A is parked past the monitor: %r" % (sb.geometry("A", s),))
    sb.invoke("focusLeft")
    s = sb.state()
    eq(s["active"], sb.window("B", s)["id"], "left moves one column along the strip")
    sb.invoke("focusLeft")
    s = sb.state()
    eq(s["active"], sb.window("A", s)["id"], "and again, scrolling A into view")
    eq(sb.geometry("A", s)[0], 10, "A is now the leftmost column")
    eq(sb.geometry("C", s)[0] > 1920, True, "C has scrolled out: %r" % (sb.geometry("C", s),))
    sb.invoke("resizeRight")                       # widen the focused column
    s = sb.state()
    eq(sb.geometry("A", s)[2] > 1000, True, "the focused column widened: %r" % (sb.geometry("A", s),))
    sb.invoke("swapRight")                         # A changes places with B
    sb.invoke("focusLeft")
    s = sb.state()
    eq(s["active"], sb.window("B", s)["id"], "B is now the column before A")
    eq(sb.geometry("B", s)[0], 10, "and the strip scrolled to it")


@test(outputs=2, config={"DefaultLayout": 3, "ColumnWidth": "0.5"})
def scrolling_columns_never_spill_onto_the_next_monitor(sb):
    """Parked columns go past every monitor, not onto the one next door."""
    for t in "ABCD":
        sb.spawn(t)
    sb.settle(0.8)
    s = sb.state()
    first = sb.window("A", s)["output"]
    screens = {w["output"] for w in s["windows"].values()}
    parked = [sb.geometry(t, s) for t in "ABCD" if sb.geometry(t, s)[0] >= 3840]
    onscreen = [sb.geometry(t, s) for t in "ABCD" if sb.geometry(t, s)[0] < 3840]
    eq(len(parked) >= 1, True, "some columns are parked: %r" % ([sb.geometry(t, s) for t in "ABCD"],))
    eq(all(g[0] + g[2] <= 1920 for g in onscreen), True,
       "nothing on screen crosses onto the second monitor: %r" % (onscreen,))
    eq(first in screens, True, "the strip stays on its own monitor")


@test
def floating_toggle(sb):
    three(sb)
    sb.invoke("toggleFloating")  # C floats
    s = sb.state()
    c = sb.window("C", s)
    eq(c["tiled"], False, "C untiled")
    eq(c["noBorder"], False, "C gets its title bar back")
    eq(sb.geometry("B", s), RIGHT, "B fills the right side")
    sb.invoke("toggleFloating")
    s = sb.state()
    eq(sb.window("C", s)["tiled"], True, "C tiled again")
    eq(sb.geometry("C", s), C3, "C back below B")


@test
def fixed_size_and_dialogs_float(sb):
    sb.spawn("A")
    sb.spawn("Fixed", extra=["--fixed"])
    sb.spawn("P", extra=["--dialog"])
    sb.wait_for(lambda s: any(w["caption"] == "P dialog" for w in s["windows"].values()), "dialog")
    sb.settle()
    s = sb.state()
    eq(sb.window("Fixed", s)["tiled"], False, "fixed-size window floats")
    eq(sb.window("P dialog", s)["tiled"], False, "dialog floats")
    eq(sb.geometry("A", s), LEFT, "A")
    eq(sb.geometry("P", s), RIGHT, "P tiles next to A")


@test(config={"WindowRules": "float, title:^Floater$\ntile, class:^hyprkwin\\.forced$\nworkspace 2 silent, title:^Elsewhere$"})
def window_rules(sb):
    sb.spawn("A")
    sb.spawn("Floater")
    s = sb.state()
    eq(sb.window("Floater", s)["tiled"], False, "float rule")
    eq(sb.geometry("A", s), FULL, "A alone in the layout")
    sb.spawn("Forced", app_id="hyprkwin.forced", extra=["--fixed"])
    eq(sb.window("Forced")["tiled"], False, "tile rule cannot force a fixed-size window")
    sb.spawn("Elsewhere")
    s = sb.state()
    w = sb.window("Elsewhere", s)
    eq(len(s["desktops"]), 2, "desktop 2 created")
    eq(w["desktops"], [s["desktops"][1]], "Elsewhere on desktop 2")
    eq(s["currentDesktop"], s["desktops"][0], "silent: stayed on desktop 1")
    eq(s["ruleErrors"], [], "no rule errors")


@test(config={"WindowRules": "\n".join([
    "float, title:^Sized$", "size 800 600, title:^Sized$", "center, title:^Sized$",
    "float, title:^Moved$", "move 100 50, title:^Moved$", "size 25% 50%, title:^Moved$",
    "size 700 500, floating:1, title:^Maybe$",
])})
def window_rules_place_floating_windows(sb):
    """size / move / center, in pixels or percentages of the monitor, as in
    Hyprland. A floating: rule waits until it is known whether the window floats."""
    sb.spawn("A")
    sb.spawn("Sized")
    s = sb.state()
    eq(sb.window("Sized", s)["tiled"], False, "Sized floats")
    eq(sb.geometry("Sized", s), (560, 240, 800, 600), "800x600, centred")
    sb.spawn("Moved")
    eq(sb.geometry("Moved"), (100, 50, 480, 540), "25% x 50% of 1920x1080, at 100,50")
    sb.spawn("Maybe")
    s = sb.state()
    eq(sb.window("Maybe", s)["tiled"], True, "Maybe tiles")
    eq(sb.geometry("Maybe", s)[2:] != (700, 500), True, "so its floating: size rule does not apply")
    sb.invoke("toggleFloating")               # Sized is floating: back to its rule-given place
    eq(sb.state()["ruleErrors"], [], "no rule errors")


@test(config={"WindowRuleList": [
    "float, title:^Floater$", "size 640 480, floating:1, title:^Floater$", "center, title:^Floater$",
], "WindowRules": "workspace 2 silent, title:^Old$"})
def window_rules_from_the_settings_list(sb):
    """Rules saved by the settings page's list editor apply, and rules in the
    older text form still do."""
    sb.spawn("A")
    sb.spawn("Floater")
    s = sb.state()
    eq(sb.window("Floater", s)["tiled"], False, "list rule: floats")
    eq(sb.geometry("Floater", s), (640, 300, 640, 480), "list rules: 640x480, centred")
    sb.spawn("Old")
    s = sb.state()
    eq(sb.window("Old", s)["desktops"], [s["desktops"][1]], "text rule still applies")
    eq(s["ruleErrors"], [], "no rule errors")


@test(config={"WindowRuleList": ["float, title:^Floater$"], "WindowRules": "workspace 2, title:^Old$"})
def old_window_rules_move_into_the_settings_list(sb):
    """Rules kept the old way (one text entry) apply, but the settings page
    cannot show them: with plasmashell up they move into its list."""
    if with_panel(sb) is None:
        raise Skip("needs plasmashell")
    sb.reload_script()                      # starts again, plasmashell up
    end = time.time() + 15
    while time.time() < end and read_rules_of(sb, "WindowRules"):
        time.sleep(0.3)
    eq(read_rules_of(sb, "WindowRules"), "", "the old entry is gone")
    eq(read_rules_of(sb), r"float\, title:^Floater$,workspace 2\, title:^Old$", "both rules are in the list")
    sb.settle(1.0)                          # KWin reloads the settings
    sb.spawn("A")
    sb.spawn("Old")
    s = sb.state()
    eq(sb.window("Old", s)["desktops"], [s["desktops"][1]], "the moved rule applies")
    eq(s["config"]["windowRules"].count("Old"), 1, "once")


def kwinrules(sb):
    """kwinrulesrc as {group: {key: value}}."""
    groups, group = {}, None
    path = sb.base / "config" / "kwinrulesrc"
    for line in (path.read_text() if path.exists() else "").splitlines():
        if line.startswith("[") and line.endswith("]"):
            group = groups.setdefault(line[1:-1], {})
        elif "=" in line and group is not None:
            k, v = line.split("=", 1)
            group[k] = v
    return groups


@test(config={"WindowRuleList": ["float, title:^Floater$", "fullscreen, title:^Big$",
                                 "maximize, floating:1, title:^Odd$"]})
def fullscreen_and_maximize_rules_become_plasma_rules(sb):
    """Plasma's own window rules open a window full screen or maximized just
    as well, so those rules move there, once, with a notice. A rule Plasma's
    cannot express (floating:) stays, and Plasma's own rules are kept, in
    whichever format this Plasma keeps their order."""
    new_format = kwin_version() >= (6, 7, 80)
    (sb.base / "config" / "kwinrulesrc").write_text(
        "[General]\n" + ("Order=mine\n" if new_format else "count=1\nrules=mine\n")
        + "\n[mine]\nDescription=Mine\nabove=true\naboverule=3\ntitle=^Above$\ntitlematch=3\ntypes=1\n")
    if with_panel(sb) is None:
        raise Skip("needs plasmashell")
    sb.reload_script()                      # starts again, plasmashell up
    end = time.time() + 15
    while time.time() < end and "fullscreen" in read_rules_of(sb):
        time.sleep(0.3)
    eq(read_rules_of(sb), r"float\, title:^Floater$,maximize\, floating:1\, title:^Odd$",
       "the fullscreen rule left HyprKwin's list; the floating: one stayed")
    rules = kwinrules(sb)
    # Plasma 6.8 has rules of its own as well (one for Steam), listed first.
    order = rules["General"].get("Order" if new_format else "rules", "").split(",")
    eq(order[-2], "mine", "the rule set in Plasma is still there: %r" % (rules["General"],))
    moved = rules[order[-1]]
    eq((moved.get("title"), moved.get("titlematch"), moved.get("fullscreen"), moved.get("fullscreenrule")),
       ("^Big$", "3", "true", "3"), "the moved rule: %r" % (moved,))
    if not new_format:
        eq(rules["General"].get("count"), str(len(order)), "with its count")
    sb.settle(3.0)                          # KWin reads its rules again
    sb.spawn("A")
    sb.spawn("Big")
    sb.wait_for(lambda s: sb.geometry("Big", s) == (0, 0, 1920, 1080), "Big opens full screen")
    sb.spawn("Above")
    eq(sb.window("Above")["keepAbove"], True, "Plasma's own rule still applies")
    notices = sb.state()["notices"]
    eq(any("Plasma's window rules" in n or "Plasma\u2019s window rules" in n for n in notices), True,
       "a notice says where it went: %r" % (notices,))
    # Once only: the next start finds nothing to move.
    sb.reload_script()
    sb.settle(4.0)
    eq(len(kwinrules(sb)["General"].get("Order" if new_format else "rules", "").split(",")), len(order),
       "nothing moves twice")


@test(outputs=2, config={"BorderSize": 4, "WindowRules": "\n".join([
    "monitor 1, title:^Right$", "opacity 0.9 0.6, title:^Dim$", "noborder, title:^Plain$",
])})
def window_rules_monitor_opacity_noborder(sb):
    sb.spawn("A")
    first = sb.window("A")["output"]
    sb.spawn("Right")
    s = sb.state()
    right = sb.window("Right", s)
    eq(right["output"] != first, True, "Right opened on the second monitor: %r" % right)
    eq(right["tiled"], True, "and is tiled there")
    eq(right["workspace"], s["shown"][right["output"]], "on the workspace that monitor shows")
    sb.invoke("focusLeft")
    sb.spawn("Dim")
    eq(abs(sb.window("Dim")["opacity"] - 0.9) < 0.01, True, "focused: active opacity")
    sb.invoke("focusLeft")
    s = sb.state()
    eq(s["active"] != sb.window("Dim", s)["id"], True, "focus moved away")
    eq(abs(sb.window("Dim", s)["opacity"] - 0.6) < 0.01, True, "unfocused: inactive opacity")
    sb.spawn("Plain")
    sb.settle(0.5)
    s = sb.state()
    eq(s["active"], sb.window("Plain", s)["id"], "Plain is focused")
    eq(sb.overlays(), [], "but gets no border")


@test
def workspaces(sb):
    three(sb)
    sb.invoke("moveToDesktopSilent2")  # C to desktop 2, stay here
    s = sb.state()
    eq(len(s["desktops"]), 2, "desktop 2 auto-created")
    eq(s["currentDesktop"], s["desktops"][0], "still on desktop 1")
    eq(sb.geometry("B", s), RIGHT, "B fills in")
    eq(sb.window("C", s)["desktops"], [s["desktops"][1]], "C on desktop 2")
    sb.invoke("desktop2")
    s = sb.state()
    eq(s["currentDesktop"], s["desktops"][1], "switched")
    eq(sb.geometry("C", s), FULL, "C alone on desktop 2")
    sb.invoke("formerDesktop")
    s = sb.state()
    eq(s["currentDesktop"], s["desktops"][0], "back to former desktop")
    sb.invoke("focusLeft")
    sb.invoke("moveToDesktop2")  # A follows to desktop 2
    s = sb.state()
    eq(s["currentDesktop"], s["desktops"][1], "followed")
    eq(sb.geometry("C", s), LEFT, "C left")
    eq(sb.geometry("A", s), RIGHT, "A joins on the right")


@test
def plasma_native_desktop_move(sb):
    """Windows moved by Plasma itself (pager, taskbar, KWin actions) retile."""
    three(sb)
    sb._qdbus("org.kde.KWin", "/VirtualDesktopManager", "org.kde.KWin.VirtualDesktopManager.createDesktop", "1", "Two")
    sb.settle()
    sb.invoke("Window to Next Desktop")  # KWin moves C and follows it
    s = sb.state()
    eq(sb.window("C", s)["desktops"], [s["desktops"][1]], "C moved by KWin")
    eq(sb.geometry("C", s), FULL, "C alone on desktop 2")
    # Drawing with QPainter (no GPU), Plasma 6.6 only reports a hidden
    # window's new size once it is shown and has drawn at it.
    if sb.opengl:
        eq(sb.geometry("B", s), RIGHT, "desktop 1 re-laid out while hidden")
    sb.invoke("desktop1")
    sb.wait_for(lambda s: sb.geometry("B", s) == RIGHT, "desktop 1 re-laid out", timeout=5)
    sb.invoke("focusRight")
    s = sb.state()
    eq(s["active"], sb.window("B", s)["id"], "B focused")
    sb.invoke("Window Minimize")
    s = sb.state()
    eq(sb.window("B", s)["minimized"], True, "B minimized by KWin")
    eq(sb.geometry("A", s), FULL, "A fills while B is minimized")


@test
def special_workspace(sb):
    three(sb)
    sb.invoke("moveToSpecial")  # C into scratchpad (hidden)
    s = sb.state()
    c = sb.window("C", s)
    eq((c["special"], c["minimized"], c["onAllDesktops"]), (True, True, True), "C stashed")
    eq(sb.geometry("B", s), RIGHT, "B fills")
    sb.invoke("toggleSpecial")
    s = sb.state()
    c = sb.window("C", s)
    eq((s["special"], c["minimized"], c["keepAbove"]), (True, False, True), "scratchpad shown")
    eq(sb.geometry("C", s), (50, 50, 1820, 980), "C laid out in the scratchpad area")
    eq(s["active"], c["id"], "scratchpad window focused")
    sb.invoke("toggleSpecial")
    s = sb.state()
    eq(sb.window("C", s)["minimized"], True, "hidden again")
    sb.invoke("toggleSpecial")
    sb.invoke("moveToSpecial")  # take C back out
    s = sb.state()
    c = sb.window("C", s)
    eq((c["special"], c["keepAbove"], c["onAllDesktops"], c["minimized"]), (False, False, False, False), "C restored")
    eq(sb.geometry("C", s), C3, "C tiled again")


@test(config={"ScratchpadNames": ["music", "notes"]})
def scratchpads_can_be_named(sb):
    """Hyprland's named special workspaces: several scratchpads, each with its
    own windows, and only one on screen at a time."""
    three(sb)
    sb.invoke("moveToScratchpad2")          # C into "notes"
    sb.invoke("moveToScratchpad1")          # and B, which the focus falls to, into "music"
    s = sb.state()
    eq((sb.window("B", s)["scratchpad"], sb.window("C", s)["scratchpad"]), ("music", "notes"), "one each")
    eq(sb.geometry("A", s), FULL, "A has the workspace to itself")
    sb.invoke("toggleScratchpad1")
    s = sb.state()
    eq(s["scratchpad"], "music", "music is up")
    eq((sb.window("B", s)["minimized"], sb.window("C", s)["minimized"]), (False, True), "only its own window")
    # Opening another puts the first one away, as in Hyprland.
    sb.invoke("toggleScratchpad2")
    s = sb.state()
    eq(s["scratchpad"], "notes", "notes replaced it")
    eq((sb.window("B", s)["minimized"], sb.window("C", s)["minimized"]), (True, False), "they swapped over")
    sb.invoke("toggleScratchpad2")
    s = sb.state()
    eq((s["scratchpad"], s["special"]), (None, False), "and away again")
    eq(sb.geometry("A", s), FULL, "A still has the workspace")


@test(config={"ScratchpadNames": ["music"],
              "WindowRuleList": ["workspace special:music, title:^B$"]})
def a_rule_can_name_a_scratchpad(sb):
    """Hyprland writes these as "workspace special:name"."""
    sb.spawn("A")
    sb.spawn("B")
    s = sb.state()
    b = sb.window("B", s)
    eq((b["scratchpad"], b["minimized"]), ("music", True), "B waits in the music scratchpad")
    eq(sb.geometry("A", s), FULL, "A fills the workspace")
    sb.invoke("toggleScratchpad1")
    s = sb.state()
    eq((s["scratchpad"], sb.window("B", s)["minimized"]), ("music", False), "the key for slot 1 opens it")


@test(config={"Debug": "true"})
def plasma_can_take_a_window_out_of_the_scratchpad(sb):
    """Taking a scratchpad window off all desktops from Plasma's window menu
    takes it out of the scratchpad, onto the current workspace, and the debug
    log says so (issue #10 needs to see when that happens)."""
    three(sb)
    sb.invoke("moveToSpecial")              # C, hidden
    sb.kwin_js("Workspace.stackingOrder.filter(w => w.caption === 'C')[0].onAllDesktops = false")
    sb.settle()
    s = sb.state()
    c = sb.window("C", s)
    eq((c["special"], c["onAllDesktops"], c["minimized"]), (False, False, False), "C out of the scratchpad")
    eq(c["desktops"], [s["currentDesktop"]], "on the current workspace")
    log = sb.log_path.read_text(errors="replace")
    eq("HyprKwin: scratchpad special lost C - Plasma put it on" in log, True, "logged")


@test(config={"BorderSize": 4})
def scratchpad_hides_what_is_underneath(sb):
    """Overlays are drawn above ordinary windows, so the tiles below must not
    show their borders and tab bars through the scratchpad."""
    sb.spawn("A")
    sb.spawn("B")
    sb.invoke("focusLeft")
    sb.invoke("toggleGroup")
    s = sb.state()
    eq(len(s["groupBars"]), 1, "a group bar on the desktop")
    sb.invoke("focusRight")
    sb.invoke("moveToSpecial")
    sb.invoke("toggleSpecial")
    s = sb.state()
    eq(s["special"], True, "scratchpad open")
    eq(s["groupBars"], [], "the group bar below is hidden")
    eq(len(sb.overlays()), 4, "only the scratchpad window is outlined")
    sb.invoke("toggleSpecial")
    s = sb.state()
    eq(len(s["groupBars"]), 1, "and it comes back afterwards")


@test
def groups(sb):
    three(sb)
    sb.invoke("focusLeft")
    sb.invoke("toggleGroup")  # A becomes a group
    s = sb.state()
    eq(len(s["groupBars"]), 1, "group bar")
    bar = s["groupBars"][0]
    eq((bar["x"], bar["y"], bar["width"], bar["height"]), (10, 10, 945, 22), "bar geometry")
    eq(sb.geometry("A", s), (10, 34, 945, 1036), "A below its tab bar")
    sb.invoke("focusRight")
    sb.invoke("focusDown")  # C
    sb.invoke("intoGroupLeft")
    s = sb.state()
    eq(s["groupBars"][0]["tabs"], [sb.window("A", s)["id"], sb.window("C", s)["id"]], "C joined")
    eq(sb.geometry("C", s), sb.geometry("A", s), "members share the tile")
    eq(sb.geometry("B", s), RIGHT, "B takes the right side")
    eq(s["active"], sb.window("C", s)["id"], "C active")
    sb.invoke("groupNext")
    s = sb.state()
    eq(s["active"], sb.window("A", s)["id"], "cycled to A")
    sb.invoke("groupWindow2")
    s = sb.state()
    eq(s["active"], sb.window("C", s)["id"], "selected tab 2")
    sb.invoke("leaveGroup")
    s = sb.state()
    eq(s["groupBars"][0]["tabs"], [sb.window("A", s)["id"]], "C left the group")
    eq(sb.window("C", s)["tiled"], True, "C tiled on its own")
    eq(sb.geometry("C", s), (10, 545, 945, 525), "C tiled below the group")
    sb.invoke("focusUp")
    sb.invoke("toggleGroup")
    s = sb.state()
    eq(s["groupBars"], [], "group dissolved")


@test
def pseudo_and_pin(sb):
    sb.spawn("A", size="600x400")
    sb.spawn("B")
    sb.invoke("focusLeft")
    sb.invoke("pseudo")
    s = sb.state()
    # Pseudotile keeps the window's own size (including whatever decoration it
    # had) and centres it in the tile.
    x, y, w, h = sb.geometry("A", s)
    eq(w, 600, "pseudotiled width is the window's own")
    cx, cy = LEFT[0] + LEFT[2] / 2, LEFT[1] + LEFT[3] / 2
    if abs(x + w / 2 - cx) > 1 or abs(y + h / 2 - cy) > 1:
        raise AssertionError("not centred in A's tile: %r vs centre %r" % ((x, y, w, h), (cx, cy)))
    if h >= LEFT[3]:
        raise AssertionError("pseudotiled window should be smaller than its tile: %r" % (h,))
    sb.invoke("pseudo")
    sb.invoke("pin")
    s = sb.state()
    a = sb.window("A", s)
    eq((a["pinned"], a["tiled"], a["onAllDesktops"], a["keepAbove"]), (True, False, True, True), "pinned")
    eq(sb.geometry("B", s), FULL, "B alone")
    sb.invoke("pin")
    s = sb.state()
    a = sb.window("A", s)
    eq((a["pinned"], a["tiled"], a["onAllDesktops"], a["keepAbove"]), (False, True, False, False), "unpinned")


@test
def fullscreen_and_maximize(sb):
    sb.spawn("A")
    sb.spawn("B")
    sb.invoke("fullscreen")
    s = sb.wait_for(lambda s: sb.geometry("B", s) == (0, 0, 1920, 1080), "B fullscreen")
    eq(sb.geometry("A", s), LEFT, "A keeps its tile")
    sb.invoke("fullscreen")
    sb.wait_for(lambda s: sb.geometry("B", s) == RIGHT, "B back in its tile")
    sb.invoke("maximize")
    sb.wait_for(lambda s: sb.geometry("B", s) == (0, 0, 1920, 1080), "B maximized")
    sb.invoke("maximize")
    sb.wait_for(lambda s: sb.geometry("B", s) == RIGHT, "B restored")


def on_window(sb, title, js):
    """What js, an expression using w for the window titled so, gives in KWin."""
    return sb.kwin_js("(function (w) { return %s; })(Workspace.stackingOrder.find(w => w.caption === '%s'))" % (js, title))


def maximize_mode(sb, title):
    """KWin's: 0 not maximized, 1 vertically, 2 horizontally, 3 both."""
    return int(on_window(sb, title, "w.maximizeMode"))


def stays_maximized(sb, title, mode, what):
    end = time.time() + 5
    while maximize_mode(sb, title) != mode:
        if time.time() > end:
            raise AssertionError("%s: never got there (mode %d)" % (what, maximize_mode(sb, title)))
    sb.settle(1.0)
    eq(maximize_mode(sb, title), mode, what)


@test
def a_tiled_window_stays_maximized_one_way(sb):
    """Maximized only vertically or horizontally, it does not fill the work
    area, but it is no stale flag."""
    sb.spawn("A")
    sb.spawn("B")
    sb.spawn("C")
    on_window(sb, "C", "w.setMaximize(true, false)")
    stays_maximized(sb, "C", 1, "vertically")
    eq(sb.geometry("C")[1::2], (0, 1080), "C as tall as the screen")
    on_window(sb, "C", "w.setMaximize(false, true)")
    stays_maximized(sb, "C", 2, "horizontally")
    eq(sb.geometry("C")[::2], (0, 1920), "C as wide as the screen")


@test
def an_app_can_maximize_itself(sb):
    sb.spawn("A")
    sb.spawn("B", extra=("--maximize-after", "1500"))
    eq(sb.geometry("B"), RIGHT, "B tiled first")
    stays_maximized(sb, "B", 3, "B")
    eq(sb.geometry("B"), (0, 0, 1920, 1080), "over the whole screen")


@test(config={"GapsIn": 0, "GapsOut": 0})
def maximize_without_gaps_stays(sb):
    """A window alone, without gaps: its tile is the work area, so maximizing
    does not move it, and it is still no stale flag."""
    sb.spawn("A")
    sb.invoke("maximize")
    stays_maximized(sb, "A", 3, "A")


def flag_maximized(sb, title):
    """Leave a window flagged maximized where it is, as an app restoring its
    state can. HyprKwin takes the flag off at once, so its log says whether
    the window really got into that state."""
    seen = sb.log_path.read_text(errors="replace").count("stale maximize, unflagging " + title)
    on_window(sb, title, "(g => { w.setMaximize(true, true); w.frameGeometry = g; })"
                         "(Qt.rect(w.frameGeometry.x, w.frameGeometry.y, w.frameGeometry.width, w.frameGeometry.height))")
    sb.settle(1.0)
    if maximize_mode(sb, title) == 3 and sb.geometry(title) == (0, 0, 1920, 1080):
        raise Skip("KWin maximized the window for real")
    eq(sb.log_path.read_text(errors="replace").count("stale maximize, unflagging " + title) > seen, True,
       "%s flagged, and the flag seen" % title)


@test(config={"Debug": "true"})
def a_stale_maximize_flag_is_taken_off(sb):
    sb.spawn("A")
    sb.spawn("B")
    flag_maximized(sb, "B")
    eq(maximize_mode(sb, "B"), 0, "B's flag gone")
    eq(sb.geometry("B"), RIGHT, "B in its tile")


@test(config={"DefaultLayout": 4, "StageWidth": 220, "Debug": "true"})
def a_stale_maximize_flag_is_taken_off_in_the_strip(sb):
    sb.spawn("A")
    sb.spawn("B")
    flag_maximized(sb, "A")
    eq(maximize_mode(sb, "A"), 0, "A's flag gone")
    x, y, w, h = dict(stage_previews(sb))["A"]
    sb.input().click(x + w // 2, y + h // 2)
    sb.wait_for(lambda s: sb.geometry("A", s) == (235, 10, 1675, 1060), "A on the stage", timeout=5)


@test(config={"GapsIn": 0, "GapsOut": 10, "GapsOutLeft": 50, "GapsOutBottom": 0})
def outer_gaps_can_differ_per_side(sb):
    """A side with a gap of its own keeps it; the rest follow GapsOut."""
    sb.spawn("A")
    eq(sb.geometry("A"), (50, 10, 1860, 1070), "left 50, bottom 0, top and right 10")
    sb.configure(GapsOut=30)
    sb.settle(1.0)
    eq(sb.geometry("A"), (50, 30, 1840, 1050), "the sides following GapsOut moved with it")


@test(config={"GapsIn": 0, "GapsOut": 0})
def config_and_reload(sb):
    sb.spawn("A")
    sb.spawn("B")
    s = sb.state()
    eq(sb.geometry("A", s), (0, 0, 960, 1080), "no gaps from config")
    sb.configure(GapsIn=20, GapsOut=30, SplitRatio=1.5)
    s = sb.state()
    # inner area 30..1890 x 30..1050; existing split stays 50/50
    eq(sb.geometry("A", s), (30, 30, 910, 1020), "reconfigured A")
    eq(sb.geometry("B", s), (980, 30, 910, 1020), "reconfigured B")
    # new splits use the new ratio: B's tile is taller than wide -> top gets 75%
    eq((s["config"]["gapsIn"], s["config"]["splitRatio"]), (20, 1.5), "config values")
    sb.spawn("C")
    s = sb.state()
    eq(sb.geometry("B", s), (980, 30, 910, 745), "B keeps 75% of its tile")
    eq(sb.geometry("C", s), (980, 815, 910, 235), "C gets the rest")


@test
def settings_apply_without_reconfigure(sb):
    """System Settings writes kwinrc without notifying KWin; HyprKwin notices."""
    import subprocess
    sb.spawn("A")
    sb.spawn("B")
    time.sleep(5)  # past the startup quiet period
    subprocess.run(["kwriteconfig6", "--file", "kwinrc", "--group", "Script-hyprkwin", "--key", "GapsOut", "0"],
                   env=sb.env, check=True)
    s = sb.wait_for(lambda s: s["config"]["gapsOut"] == gaps_out_state(0), "new gaps picked up", timeout=6)
    sb.settle()
    eq(sb.geometry("A"), (0, 0, 955, 1080), "relaid out with the new gaps")
    # A change made right after a reconfigure (inside the watcher's quiet
    # period) must still be applied, not swallowed.
    subprocess.run(["kwriteconfig6", "--file", "kwinrc", "--group", "Script-hyprkwin", "--key", "GapsOut", "40"],
                   env=sb.env, check=True)
    sb.wait_for(lambda s: s["config"]["gapsOut"] == gaps_out_state(40), "change during the quiet period still applied", timeout=12)
    before = sb.state()["configReloads"]
    time.sleep(8)
    after = sb.state()["configReloads"]
    if after - before > 1:
        raise AssertionError("config reload loop: %d reloads while idle" % (after - before))


@test(outputs=2, config={"WorkspaceRuleList": ["2, monitor:1, default:true"]})
def a_workspace_rule_pins_a_workspace_to_a_monitor(sb):
    """Hyprland's workspace rules: monitor: sends a workspace to one screen,
    and default: says what that screen starts on."""
    s = sb.state()
    outputs = sorted(s["shown"].keys())
    eq(s["shown"][outputs[1]], s["desktops"][1], "the second monitor starts on workspace 2")
    sb.spawn("A")                      # on workspace 1, the first monitor
    sb.invoke("desktop2")              # switching to 2 crosses to its monitor
    sb.spawn("B")
    s = sb.state()
    eq(sb.window("B", s)["output"], outputs[1], "B opened on the pinned monitor")
    eq(sb.window("B", s)["workspace"], s["desktops"][1], "on workspace 2")
    eq(sb.window("A", s)["output"], outputs[0], "A stayed where it was")
    # And a window sent to workspace 2 goes there too.
    sb.invoke("desktop1")
    sb.invoke("moveToDesktop2")
    s = sb.state()
    eq(sb.window("A", s)["output"], outputs[1], "A followed its workspace to the other monitor")


@test(config={"WorkspaceRuleList": ["1, layout:monocle", "2, gapsin:0, gapsout:0"]})
def a_workspace_rule_sets_the_layout_and_gaps(sb):
    sb.spawn("A")
    sb.spawn("B")
    s = sb.state()
    eq((sb.geometry("A", s), sb.geometry("B", s)), (FULL, FULL), "workspace 1 is monocle")
    sb.invoke("desktop2")
    sb.spawn("C")
    sb.spawn("D")
    s = sb.state()
    eq((sb.geometry("C", s), sb.geometry("D", s)), ((0, 0, 960, 1080), (960, 0, 960, 1080)),
       "workspace 2 tiles with no gaps")
    # The layout is where a rule starts it, not where it is nailed down.
    sb.invoke("desktop1")
    sb.invoke("cycleLayout")
    s = sb.state()
    space = sb.window("A", s)["space"]
    eq(s["layouts"][space]["layout"], "scrolling", "Meta+Shift+J still has the last word")


def active_caption(sb, s=None):
    s = s or sb.state()
    w = s["windows"].get(s["active"])
    return w["caption"] if w else None


@test
def closing_a_window_focuses_its_neighbour(sb):
    """Hyprland hands focus to whatever grows into the gap. KWin would pick
    the window used longest ago, which can be anywhere on the screen."""
    three(sb)                       # A left, B top right, C bottom right
    sb.invoke("focusUp")            # B, then A: B is the most recent of the pair
    sb.invoke("focusLeft")
    eq(active_caption(sb), "A", "A focused")
    sb.invoke("close")
    sb.settle(0.6)
    s = sb.state()
    eq(sorted(w["caption"] for w in s["windows"].values()), ["B", "C"], "A is gone")
    eq(active_caption(sb, s), "B", "the side of the split A shared, most recently used first")
    sb.invoke("close")
    sb.settle(0.6)
    eq(active_caption(sb), "C", "and then its sibling")


@test
def the_neighbour_wins_over_the_window_used_longest_ago(sb):
    """The same moves as the test below, with the setting on. KWin would hand
    the focus to A, right across the screen; B is the window that grows."""
    three(sb)
    sb.invoke("focusLeft")          # A
    sb.invoke("focusRight")         # back to C
    eq(active_caption(sb), "C", "C focused")
    sb.invoke("close")
    sb.settle(0.6)
    eq(active_caption(sb), "B", "the window taking C's place, not A")


@test(config={"FocusNeighbourOnClose": "false"})
def focus_after_closing_can_be_left_to_plasma(sb):
    """Turned off, HyprKwin keeps out of it and KWin picks the window used
    before this one — here A, on the other side of the screen, rather than B,
    which grows into the gap."""
    three(sb)                       # A left, B top right, C bottom right
    sb.invoke("focusLeft")          # A
    sb.invoke("focusRight")         # back to C
    eq(active_caption(sb), "C", "C focused")
    sb.invoke("close")
    sb.settle(0.6)
    eq(active_caption(sb), "A", "KWin's choice, not C's neighbour")


@test
def closing_a_grouped_window_focuses_the_next_tab(sb):
    three(sb)
    sb.invoke("focusUp")            # B
    sb.invoke("toggleGroup")        # group B and C
    sb.settle(0.4)
    sb.invoke("close")
    sb.settle(0.6)
    eq(active_caption(sb), "C", "the other tab takes over")


@test(config={"WindowRuleList": ["float, title:^F$"]})
def closing_a_dialog_hands_focus_back_to_its_window(sb):
    """KWin gives the focus back to the window a dialog belongs to; the
    neighbour rule must not send it off to a tiled window instead."""
    sb.spawn("A")
    sb.spawn("F", extra=["--dialog"])
    sb.wait_for(lambda s: any(w["caption"] == "F dialog" for w in s["windows"].values()), "the dialog")
    sb.settle(0.5)
    eq(active_caption(sb), "F dialog", "the dialog has the focus")
    sb.invoke("close")
    sb.settle(0.6)
    eq(active_caption(sb), "F", "focus went back to F, not to A")


@test(outputs=2, config={"Debug": "true"})
def an_upgrade_leaves_one_copy_running(sb):
    """Each tools/install.sh upgrade reloads the script. The copy it replaces
    used to keep running — its signal handlers belong to KWin's shared script
    engine — until ten of them fought over the windows and, when a second
    monitor came on, recursed until KWin froze."""
    sb.spawn("A")
    for _ in range(3):
        sb.reload_script()
    before = sb.log_path.read_text(errors="replace").count("HyprKwin: tile")
    sb.spawn("B")
    sb.settle(0.8)
    tiled = sb.log_path.read_text(errors="replace").count("HyprKwin: tile") - before
    eq(tiled, 1, "one copy of HyprKwin tiled the new window")
    outputs = sorted(sb.state()["shown"].keys())
    sb.output(outputs[1], "disable")
    sb.settle(1.5)
    sb.output(outputs[1], "enable")
    sb.settle(2.0)
    eq("Maximum call stack" in sb.log_path.read_text(errors="replace"), False, "and a monitor coming on is calm")


@test
def upgrading_with_install_sh_keeps_the_workspace_and_leaves_no_marker(sb):
    """The real upgrade path. It must not send you to workspace 1 — and the
    marker that says so must not outlive it, or a login straight after an
    upgrade would be taken for one too and skip workspace 1."""
    import subprocess
    sb.spawn("A")
    sb.invoke("desktop2")
    env = dict(sb.env)
    env["HYPRKWIN_LOG"] = str(sb.log_path)
    r = subprocess.run([str(ROOT_DIR / "tools" / "install.sh")], env=env, capture_output=True, text=True, timeout=120)
    eq(r.returncode, 0, "install.sh succeeded: " + (r.stdout + r.stderr)[-300:])
    s = sb.state()
    eq(s["currentDesktop"], s["desktops"][1], "still on workspace 2 after the upgrade")
    eq(read_rules_of(sb, "ReloadedAt"), "", "and the upgrade marker is gone again")


@test
def zooming_into_part_of_the_layout(sb):
    """After Trellis: Meta+Z zooms towards the focused window one level at a
    time, the rest of the workspace waiting off screen, and Meta+Shift+Z
    zooms back out the same way."""
    three(sb)                               # A left, B top right, C bottom right (focused)
    sb.invoke("zoomIn")
    s = sb.state()
    eq((sb.geometry("B", s), sb.geometry("C", s)), ((10, 10, 1900, 525), (10, 545, 1900, 525)),
       "B and C fill the screen, one above the other")
    eq(sb.geometry("A", s)[0] >= 1920, True, "A waits off screen: %r" % (sb.geometry("A", s),))
    eq(len(osd_boxes(sb)), 1, "and a message says how much is shown")
    sb.invoke("zoomIn")
    s = sb.state()
    eq(sb.geometry("C", s), FULL, "then C alone")
    eq(layout_of(sb, s)["zoom"], {"shown": 1, "total": 3}, "one of three shown")
    sb.invoke("focusUp")
    eq(active_caption(sb), "C", "nothing off screen can be reached by direction")
    sb.invoke("zoomOut")
    sb.invoke("zoomOut")
    s = sb.state()
    eq([sb.geometry(t, s) for t in "ABC"], [A3, B3, C3], "all the way back out")
    eq(layout_of(sb, s)["zoom"], None, "no zoom left")


def cursor(sb):
    c = sb.state()["cursor"]
    return (round(c["x"]), round(c["y"]))


@test
def the_pointer_follows_keyboard_focus(sb):
    """Hyprland moves the pointer to a window focused from the keyboard;
    HyprKwin asks KWin's own "Move Mouse to Focus" action to do it."""
    sb.spawn("A")
    sb.spawn("B")                           # A left, B right, B focused
    fi = sb.input()
    fi.move_to(300, 540)                    # over A
    sb.settle(0.3)
    sb.invoke("focusLeft")                  # to A: the pointer is already there
    sb.settle(0.4)
    eq(cursor(sb), (300, 540), "the pointer stays put when it is already over the window")
    sb.invoke("focusRight")                 # to B
    sb.settle(0.4)
    x, y = cursor(sb)
    eq(965 <= x < 1910 and 10 <= y < 1070, True, "the pointer moved onto B: %r" % ((x, y),))


@test(config={"PointerFollowsFocus": "false"})
def the_pointer_can_stay_put(sb):
    sb.spawn("A")
    sb.spawn("B")
    fi = sb.input()
    fi.move_to(300, 540)
    sb.settle(0.3)
    sb.invoke("focusLeft")
    sb.invoke("focusRight")
    sb.settle(0.4)
    eq(cursor(sb), (300, 540), "cursor:no_warps: the pointer does not move")


@test(config={"IconBelow": 600})
def tiles_too_small_show_as_icons(sb):
    """After Trellis: a tile too small to use shows its app's icon, and
    clicking it zooms in until the window is big enough."""
    three(sb)                               # B and C are 525px tall, under 600
    s = sb.state()
    ids = {t: sb.window(t, s)["id"] for t in "ABC"}
    eq(sorted(s["iconTiles"]), sorted([ids["B"], ids["C"]]), "B and C show as icons, A does not")
    eq("965,10 945x525" in sb.overlays(), True, "an icon lies over B: %r" % (sb.overlays(),))
    sb.input().click(965 + 470, 10 + 260)   # click B's icon
    sb.settle(0.8)
    s = sb.state()
    eq(s["active"], ids["B"], "B has the focus")
    eq(sb.geometry("B", s), FULL, "and has been zoomed into until big enough")
    eq(s["iconTiles"], [], "no icons left on screen")


@test(config={"ZoomEscape": "true"})
def escape_zooms_back_out(sb):
    three(sb)
    eq(sb.state()["zoomEscape"], False, "Escape is the apps' until something is zoomed")
    sb.invoke("zoomIn")
    eq(sb.state()["zoomEscape"], True, "zoomed in: Escape zooms out")
    sb.input().combo("escape")
    sb.settle(0.6)
    s = sb.state()
    eq(layout_of(sb, s)["zoom"], None, "Escape zoomed back out")
    eq(s["zoomEscape"], False, "and gave Escape back")
    eq([sb.geometry(t, s) for t in "ABC"], [A3, B3, C3], "everything back in place")


@test
def focusing_a_window_out_of_view_zooms_out(sb):
    three(sb)
    sb.invoke("zoomIn")
    sb.invoke("zoomIn")                     # C alone
    a = sb.window("A")
    sb.invoke("Walk Through Windows", raw=True)   # Alt+Tab, to B (used before C)
    sb.settle(0.6)
    s = sb.state()
    eq(layout_of(sb, s)["zoom"], None, "focus went outside the zoom, so it ended")
    eq([sb.geometry(t, s) for t in "ABC"], [A3, B3, C3], "everything back in place")


@test
def layouts_survive_a_new_session(sb):
    """A workspace's layout and master settings used to last only for the
    session. They are kept in ~/.config/hyprkwinrc through Plasma's desktop
    scripting (a stand-in answers for Plasma here), and read back when
    HyprKwin next starts."""
    import subprocess
    store = sb.base / "saved-layouts.json"
    fake = subprocess.Popen([sys.executable, str(ROOT_DIR / "tests" / "e2e" / "fakeplasma.py"), str(store)],
                            env=sb.env, stdout=subprocess.PIPE, text=True)
    sb.clients.append(fake)
    fake.stdout.readline()                  # ready
    sb.spawn("A")
    sb.spawn("B")
    sb.wait_for(lambda s: s["layoutsRestored"], "saved layouts read", timeout=12)
    sb.invoke("layoutMaster")
    sb.invoke("masterOrientationNext")      # master area on the right
    time.sleep(2.5)
    space = sb.window("A")["space"]
    saved = json.loads(store.read_text())
    eq(saved["version"], 1, "the saved form says which it is")
    eq((saved["spaces"][space]["layout"], saved["spaces"][space]["orientation"]), ("master", "right"), "saved: %r" % (saved,))
    # A new session: HyprKwin starts again with nothing in memory.
    sb.reload_script()
    s = sb.wait_for(lambda s: s["layoutsRestored"], "saved layouts read again", timeout=12)
    space = sb.window("A", s)["space"]
    eq((s["layouts"][space]["layout"], s["layouts"][space]["orientation"]), ("master", "right"),
       "the workspace is back in its master layout, master on the right")
    eq(json.loads(store.read_text())["spaces"][space]["layout"], "master", "and starting up did not overwrite it")


@test(outputs=2)
def focus_following_a_window_back_does_not_loop(sb):
    """Found by the soak test: a window sent back to its monitor just after
    the split next to it was nudged took the focus while still on its way,
    the current desktop followed it, KWin focused a window on that desktop,
    the desktop followed that one back, and so on until the script ran out
    of stack - in every release since at least 0.12. The emulated per-monitor
    workspaces only: natively KWin keeps each screen's desktop itself."""
    if sb.native_desktops:
        raise Skip("the loop was in the emulated per-monitor workspaces")
    sb.spawn("L0")
    sb.spawn("L1")
    sb.invoke("windowToMonitorRight")
    sb.invoke("focusRight")
    sb.spawn("R0")
    sb.invoke("resizeRight")
    sb.invoke("focusLeft")
    sb.invoke("windowToMonitorLeft")
    sb.settle(1)
    s = sb.state()
    eq(active_caption(sb, s), "L1", "L1 has the focus")
    eq(sb.window("L1", s)["output"], sb.window("L0", s)["output"], "back beside L0")
    eq(sb.window("R0", s)["output"] != sb.window("L0", s)["output"], True, "R0 stays on the other monitor")
    # The test runner fails it on the script error ("Maximum call stack size exceeded") too.


@test(outputs=2)
def focus_reaches_a_monitor_a_window_just_left(sb):
    """Meta+→ with nothing to the right on this monitor goes to the next
    monitor - also just after a window went there and came back, when KWin
    still counted the other monitor as the active one, and the key did
    nothing."""
    sb.spawn("L0")
    sb.spawn("L1")
    sb.invoke("windowToMonitorRight")
    sb.invoke("windowToMonitorLeft")
    sb.invoke("focusRight")                 # from L1, the right-hand tile
    sb.spawn("R0")
    s = sb.state()
    eq(sb.window("R0", s)["output"] != sb.window("L1", s)["output"], True,
       "R0 opened on the monitor the focus went to: %r" % ({w["caption"]: w["output"] for w in s["windows"].values()},))


@test
def many_windows_stay_quick(sb):
    """Forty windows on one workspace: laying them out and drawing their
    borders, tab bars and icon tiles keeps within budgets - generous ones,
    for slow machines, but far below what any slowdown that grows with the
    number of windows would cost."""
    n = 40
    for i in range(n):
        sb.spawn("W%02d" % i, wait=False)
        time.sleep(0.15)
    sb.wait_for(lambda s: len(s["windows"]) >= n, "%d windows" % n, timeout=120)
    sb.settle(2)
    def spent(actions):
        before = sb.state()["timing"]
        for a in actions:
            sb.invoke(a, settle=False)
            time.sleep(0.4)
        after = sb.state()["timing"]
        return {k: (after[k]["total"] - before.get(k, {}).get("total", 0),
                    after[k]["count"] - before.get(k, {}).get("count", 0)) for k in after}
    # Moving about: each costs next to nothing.
    moves = spent(["focusLeft", "swapRight", "focusUp", "swapDown", "toggleSplit", "toggleGroup", "toggleGroup"] * 2)
    for k, (ms, count) in moves.items():
        eq(ms / max(1, count) < 15, True, "%s: %d ms over %d runs while moving about" % (k, ms, count))
    # Switching layout: dozens of tiles become icons, or stop being.
    for a in ("layoutMaster", "layoutMonocle", "layoutScrolling", "layoutDwindle", "layoutMonocle", "layoutDwindle"):
        took = spent([a])
        total = sum(ms for ms, _ in took.values())
        eq(total < 150, True, "%s took %d ms: %r" % (a, total, took))
    t = sb.state()["timing"]
    eq(t["relayout"]["max"] < 50, True, "the layout itself never takes long: %r" % (t["relayout"],))


# ---- upgrades from earlier releases ------------------------------------------

def old_packages(tag):
    """The script and effect packages of an earlier release, out of git."""
    import subprocess
    if not shutil.which("git"):
        raise Skip("needs git, for %s's packages" % tag)
    where = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "hyprkwin-old" / tag
    if not (where / "package" / "metadata.json").exists():
        where.mkdir(parents=True, exist_ok=True)
        archive = subprocess.run(["git", "-C", str(ROOT_DIR), "archive", tag, "package", "package-effect"],
                                 capture_output=True)
        if archive.returncode:
            raise Skip("no %s in this clone" % tag)
        subprocess.run(["tar", "-x", "-C", str(where)], input=archive.stdout, check=True)
    return where / "package", where / "package-effect"


# Settings someone has lived with for a while: an old-style rule, the lists,
# colours and sizes, a named scratchpad.
LIVED_IN = {
    "GapsOut": 20, "GapsIn": 8, "BorderSize": 3, "ActiveBorderColor": "#ff00ff",
    "ScratchpadNames": "music",
    "WindowRules": "float, title:^Floater$",
    "WorkspaceRuleList": ["workspace = 3, layout:monocle"],
    "SubmapList": ["resize = Meta+R, Left: resizeLeft"],
}


def upgrade_keeps_everything(sb, saves_layouts):
    accel = Accel(sb)
    fake_plasma(sb)
    sb.reload_script()                      # the old one, with somewhere to save
    mine = META | ALT | ord("W")
    accel.set("moveToDesktop4", "Move window to workspace 4", [mine])
    sb.spawn("A")
    sb.spawn("B")
    sb.invoke("layoutMaster")
    time.sleep(3)                           # saved
    old = sb.state()
    space = sb.window("A", old)["space"]
    eq("timing" in old, False, "the old version is the one running")

    # The store replaces the files; the new code runs from the next login.
    sb.upgrade()
    sb.restart()
    fake_plasma(sb)
    accel = Accel(sb)
    sb.spawn("A")
    sb.spawn("B")
    sb.spawn("Floater")
    s = sb.wait_for(lambda s: s["layoutsRestored"] or not saves_layouts, "the saved layouts", timeout=15)
    eq("timing" in s, True, "the new version is the one running")
    c = s["config"]
    eq((c["gapsOut"], c["gapsIn"], c["borderSize"], c["activeBorderColor"].lower(), c["scratchpadNames"]),
       (gaps_out_state(20), 8, 3, "#ff00ff", ["music"]), "the settings carried over")
    eq(sb.window("Floater", s)["tiled"], False, "the old-style rule still applies")
    eq(accel.keys("moveToDesktop4"), [mine], "the key you chose carried over")
    eq(accel.keys("showKeys"), [META | ord("K")], "a key the old version did not have is there")
    eq(accel.keys("submap resize"), [META | ord("R")], "the submap's key")
    if saves_layouts:
        eq(s["layouts"].get(space, {}).get("layout"), "master", "the workspace is back in its layout")
    sb.invoke("desktop3")
    sb.spawn("C")
    s = sb.state()
    eq(s["layouts"][sb.window("C", s)["space"]]["layout"], "monocle", "the workspace rule applies")


@test(from_tag="v0.10.0", config=LIVED_IN)
def upgrading_from_0_10_keeps_everything(sb):
    upgrade_keeps_everything(sb, saves_layouts=False)     # layouts were saved from 0.11


@test(from_tag="v0.12.2", config=LIVED_IN)
def upgrading_from_0_12_keeps_everything(sb):
    upgrade_keeps_everything(sb, saves_layouts=True)


@test(from_tag="v0.15.1", config=LIVED_IN)
def upgrading_from_0_15_keeps_everything(sb):
    upgrade_keeps_everything(sb, saves_layouts=True)


def fake_plasma(sb):
    """The stand-in for plasmashell's scripting, where HyprKwin keeps its
    layouts and the notices it has given. Returns the store file."""
    import subprocess
    store = sb.base / "saved-layouts.json"
    fake = subprocess.Popen([sys.executable, str(ROOT_DIR / "tests" / "e2e" / "fakeplasma.py"), str(store)],
                            env=sb.env, stdout=subprocess.PIPE, text=True)
    sb.clients.append(fake)
    fake.stdout.readline()
    return store


def wait_notices(sb, timeout=20):
    """The notices given this session, once the start-up checks are done."""
    end = time.time() + timeout
    while time.time() < end:
        s = sb.state()
        if s.get("keyConflicts") is not None:
            time.sleep(2.5)                 # the animations check comes after
            return sb.state()["notices"]
        time.sleep(0.3)
    raise AssertionError("the start-up checks never ran")


@test(config={"AnimationsNotice": "true"})
def a_notice_says_the_animations_are_off_once(sb):
    """The animations are a separate effect, which the store cannot make a
    dependency of the script: installed but off, HyprKwin says so - once."""
    if not sb.opengl:
        raise Skip("the effect needs OpenGL compositing to be on at all (no GPU here)")
    fake_plasma(sb)
    sb.reload_script()                      # with somewhere to remember it
    notices = wait_notices(sb)
    eq(len(notices), 1, "one notice: %r" % (notices,))
    eq("turn on" in notices[0] and "Desktop Effects" in notices[0], True, notices[0])
    sb.reload_script()
    eq(wait_notices(sb), [], "said once: not at the next start")


@test(config={"AnimationsNotice": "true"}, install_effect=False)
def a_notice_says_where_to_get_the_animations(sb):
    fake_plasma(sb)
    sb.reload_script()
    notices = wait_notices(sb)
    eq(len(notices) == 1 and "Get New" in notices[0] and "log out" in notices[0], True, "%r" % (notices,))


@test(config={"AnimationsNotice": "true"})
def no_notice_when_the_animations_cannot_run_here(sb):
    """Installed, but no OpenGL compositing: nothing anyone could turn on,
    so nothing is said (it used to say the effect was missing)."""
    if sb.opengl:
        raise Skip("needs a KWin without OpenGL compositing (no GPU)")
    fake_plasma(sb)
    sb.reload_script()
    eq(wait_notices(sb), [], "nothing to say")


@test(config={"AnimationsNotice": "true"}, effect=True)
def no_notice_when_the_animations_are_on(sb):
    fake_plasma(sb)
    sb.reload_script()
    eq(wait_notices(sb), [], "nothing to say")


@test(config={"WarnKeyConflicts": "true"})
def the_keys_other_shortcuts_hold_are_mentioned_once(sb):
    """Someone keeping Plasma's keys has heard it the first time; a key that
    comes to clash later is news, and is said again."""
    store = fake_plasma(sb)
    sb.reload_script()
    notices = wait_notices(sb)
    eq(len(notices) == 1 and "hyprkwin-shortcuts.py apply" in notices[0], True, "the command is in it: %r" % (notices,))
    sb.reload_script()
    eq(wait_notices(sb), [], "not at the next start")
    heard = json.loads((store.parent / (store.name + ".notices.json")).read_text())
    heard["keyConflicts"] = " ".join(heard["keyConflicts"].split(" ")[1:])    # as if one were new
    (store.parent / (store.name + ".notices.json")).write_text(json.dumps(heard))
    sb.reload_script()
    eq(len(wait_notices(sb)), 1, "a new clash is said again")


@test
def layouts_saved_before_0_16_are_still_read(sb):
    """Saved layouts had no version before 0.16: the bare map of workspaces
    is still read, and saved again in the new form."""
    import subprocess
    sb.spawn("A")
    sb.spawn("B")
    space = sb.window("A")["space"]
    store = sb.base / "saved-layouts.json"
    store.write_text(json.dumps({space: {"layout": "monocle"}}))
    fake = subprocess.Popen([sys.executable, str(ROOT_DIR / "tests" / "e2e" / "fakeplasma.py"), str(store)],
                            env=sb.env, stdout=subprocess.PIPE, text=True)
    sb.clients.append(fake)
    fake.stdout.readline()
    sb.reload_script()
    s = sb.wait_for(lambda s: s["layoutsRestored"], "saved layouts read", timeout=12)
    eq(s["layouts"][sb.window("A", s)["space"]]["layout"], "monocle", "the old form was read")
    sb.invoke("layoutMaster")
    time.sleep(2.5)
    saved = json.loads(store.read_text())
    eq((saved.get("version"), saved["spaces"][space]["layout"]), (1, "master"), "and saved in the new one")


@test
def reloading_the_script_stays_on_the_workspace(sb):
    """tools/install.sh reloads HyprKwin to upgrade it. That is not a new
    session, so "start on workspace 1" must not apply."""
    sb.spawn("A")
    sb.invoke("desktop2")
    s = sb.state()
    eq(s["currentDesktop"], s["desktops"][1], "on workspace 2")
    sb._write_config(sb.env, "Script-hyprkwin", {"ReloadedAt": str(int(time.time()))})
    sb.reload_script()
    s = sb.state()
    eq(s["currentDesktop"], s["desktops"][1], "still on workspace 2 after an upgrade")
    sb._write_config(sb.env, "Script-hyprkwin", {"ReloadedAt": "0"})
    sb.reload_script()
    s = sb.state()
    eq(s["currentDesktop"], s["desktops"][0], "a fresh start still begins on workspace 1")


@test(config={"ShowInactiveBorders": "true", "BorderSize": 4})
def unfocused_windows_get_borders_too(sb):
    """Every window its own ring, and the focused one keeps its own. They
    once shared a single overlay set, which left only the last window drawn
    with a border — often not the focused one."""
    three(sb)
    sb.invoke("focusLeft")                  # A
    sb.settle(0.6)
    strips = sb.overlays()
    eq(len(strips), 12, "four strips for each of the three windows: %r" % (strips,))
    eq(any(g.startswith("6,") for g in strips), True, "A, the focused window, has its border: %r" % (strips,))


@test(config={"DefaultLayout": 3, "ColumnWidth": "0.5"})
def stopping_brings_parked_columns_back_on_screen(sb):
    """Columns the scrolling layout parks past the monitors come back when
    HyprKwin stops, or they would be out of reach."""
    for t in "ABCD":
        sb.spawn(t)
    sb.settle(0.8)
    s = sb.state()
    eq(any(sb.geometry(t, s)[0] >= 1920 for t in "ABCD"), True, "some columns are parked")
    # Turned off the way uninstall.sh does it, so nothing loads it again.
    sb._write_config(sb.env, "Plugins", {"hyprkwinEnabled": "false"})
    sb._qdbus("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.unloadScript", "hyprkwin")
    sb._qdbus("org.kde.KWin", "/KWin", "org.kde.KWin.reconfigure")
    sb.settle(0.8)
    geos = sb.kwin_geometries()
    eq(sorted(geos), list("ABCD"), "all four windows are still there")
    off = [t for t, g in geos.items() if g[0] >= 1920 or g[0] + g[2] <= 0]
    eq(off, [], "every window is back on the monitor: %r" % (geos,))


@test(config={"StateToLog": "false"})
def hyprkwinctl_reads_state_over_dbus_not_the_journal(sb):
    """Window titles must not end up in the journal every time a status bar
    asks what is open."""
    import subprocess
    sb.spawn("A", wait=False)
    sb.settle(1.5)
    out = subprocess.run([sys.executable, str(ROOT_DIR / "tools" / "hyprkwinctl"), "windows", "--json"],
                         env=sb.env, capture_output=True, text=True, timeout=30)
    eq(out.returncode, 0, "hyprkwinctl answered: %r" % (out.stderr,))
    eq([w["title"] for w in json.loads(out.stdout)], ["A"], "it sees the window")
    eq("HYPRKWIN_STATE" in sb.log_path.read_text(errors="replace"), False, "and nothing was logged")


@test(outputs=2)
def a_swapped_workspace_keeps_its_layout_and_tiles_new_windows(sb):
    """After workspaceToMonitor, each workspace is still itself on its new
    monitor: its layout goes with it, and a new window tiles with the ones
    already there instead of opening on top of them."""
    sb.spawn("A")
    sb.spawn("B")
    sb.invoke("windowToMonitorRight")       # B to the second monitor (workspace 2)
    sb.invoke("focusLeft")                  # A, on workspace 1
    sb.invoke("layoutMaster")
    sb.invoke("workspaceToMonitorRight")
    s = sb.state()
    a = sb.window("A", s)
    eq(s["layouts"][a["space"]]["layout"], "master", "workspace 1 took its master layout along")
    eq(a["space"].split("|")[0], s["desktops"][0], "in workspace 1's own space")
    sb.invoke("focusLeft")                  # B, now on the first monitor
    sb.spawn("C")
    s = sb.state()
    b, c = sb.geometry("B", s), sb.geometry("C", s)
    eq((b[2], c[2]), (945, 945), "C tiles beside B: %r %r" % (b, c))


@test(outputs=2, config={"WorkspaceRuleList": ["3, monitor:1, default:true"]})
def a_default_workspace_that_does_not_exist_yet_is_made(sb):
    s = sb.state()
    outputs = sorted(s["shown"].keys())
    eq(len(s["desktops"]) >= 3, True, "workspace 3 was created")
    eq(s["shown"][outputs[1]], s["desktops"][2], "and the second monitor starts on it")


@test(config={"BuildId": "1/../../../../../evil"})
def the_build_setting_cannot_load_code_from_outside_the_package(sb):
    """BuildId picks which installed copy runs. A value that climbs out of
    the package is ignored, and the packaged copy runs instead."""
    evil = sb.base / "data" / "evil" / "ui"
    eq(evil.exists(), True, "the decoy exists where that BuildId points")
    sb.spawn("A")
    eq(sb.window("A")["tiled"], True, "HyprKwin itself is running")
    eq("HKEVIL" in sb.log_path.read_text(errors="replace"), False, "and the decoy never ran")


@test(config={"FocusIndicator": 0, "BorderOnUndecorated": "false"})
def nothing_polls_for_overview_without_overlays(sb):
    """With nothing drawn over the windows there is nothing to hide from
    Overview, so HyprKwin does not keep waking KWin up to check for it."""
    sb.spawn("A")
    sb.spawn("B")
    eq(sb.state()["effectCheck"], 0, "no overlays, no checking")


@test
def overview_checks_slow_down_when_idle(sb):
    sb.spawn("A")
    sb.spawn("B")
    eq(sb.state()["effectCheck"], 150, "checked closely just after activity")
    time.sleep(10.5)                       # nothing happens; the state dumps do not count
    eq(sb.state()["effectCheck"], 500, "and less often once idle")
    sb.invoke("focusLeft")
    eq(sb.state()["effectCheck"], 150, "until something happens again")


@test(outputs=2, native_desktops=True)
def plasmas_own_per_screen_desktops_are_used(sb):
    """With Plasma 6.7's "switch desktops independently for each screen" on,
    HyprKwin lets KWin show each monitor's desktop instead of putting windows
    on all desktops, and follows a switch made elsewhere (the pager)."""
    sb.spawn("A")
    sb.spawn("B")
    sb.invoke("windowToMonitorRight")       # B to the second monitor, workspace 2
    s = sb.state()
    eq(s["nativeDesktops"], True, "HyprKwin noticed the native mode")
    eq([w["onAllDesktops"] for w in s["windows"].values()], [False, False], "no window is pinned to all desktops")
    second = sb.window("B", s)["output"]
    # The pager switches the second monitor to workspace 3.
    d = sb.base / "pager"
    d.mkdir()
    (d / "main.qml").write_text("""import QtQuick
import org.kde.kwin
Item { Component.onCompleted: {
  while (Workspace.desktops.length < 3) Workspace.createDesktop(Workspace.desktops.length, "");
  const out = Workspace.screens.find(s => s.name === "%s");
  Workspace.setCurrentDesktopForScreen(Workspace.desktops[2], out);
}}""" % second)
    sb._qdbus("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.loadDeclarativeScript", str(d / "main.qml"), "pager")
    sb._qdbus("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.start")
    s = sb.wait_for(lambda s: shown_on(sb, s).get(second) == 3, "HyprKwin followed the pager", timeout=6)
    eq(shown_on(sb, s)[sb.window("A", s)["output"]], 1, "the first monitor stayed on workspace 1")


@test(outputs=2)
def multi_monitor(sb):
    sb.spawn("A")
    sb.spawn("B")
    s = sb.state()
    screens = sorted({w["output"] for w in s["windows"].values()})
    eq(len(screens), 1, "both on one screen initially")
    sb.invoke("swapRight")  # B has no right neighbour on its screen -> next monitor
    s = sb.state()
    a, b = sb.window("A", s), sb.window("B", s)
    if a["output"] == b["output"]:
        raise AssertionError("B should be on the other monitor: %r" % s)
    ga, gb = sb.geometry("A", s), sb.geometry("B", s)
    eq((ga[2], ga[3]), (1900, 1060), "A fills its monitor")
    eq((gb[2], gb[3]), (1900, 1060), "B fills the other monitor")
    sb.invoke("focusLeft")
    s = sb.state()
    eq(s["active"], a["id"], "focus crosses monitors")
    # Plasma's own "Window to Next Screen" must re-home a tiled window.
    sb.invoke("Window to Next Screen")   # A joins B on the second monitor
    s = sb.state()
    a, b = sb.window("A", s), sb.window("B", s)
    eq(a["output"], b["output"], "KWin moved A across: %r" % s["windows"])
    eq(a["tiled"], True, "still tiled after KWin moved it")
    eq(a["workspace"], b["workspace"], "A joined the workspace that monitor shows")
    eq((sb.geometry("A", s)[2], sb.geometry("B", s)[2]), (945, 945), "they share the monitor")


def shown_numbers(sb, s=None):
    """Which workspace (by number) each monitor shows, left to right."""
    s = s or sb.state()
    return tuple(s["desktops"].index(s["shown"][o]) + 1 for o in sorted(s["shown"]))


@test(outputs=2, activities=2)
def a_workspace_key_stays_on_the_activity(sb):
    # Issue #2: every workspace remembers the window used last on it, and
    # going to the workspace focuses it - even one on another activity,
    # which KWin then switched to.
    sb.spawn("A")
    sb.invoke("desktop2")
    sb.spawn("A2")
    sb.invoke("desktop1")
    sb.activity(2)
    sb.spawn("B")
    sb.invoke("desktop2")
    eq(sb.activity(), 2, "workspace 2 (A2 used last there, on activity 1)")
    sb.invoke("desktop1")
    eq(sb.activity(), 2, "workspace 1")
    eq(active_caption(sb), "B", "B, the window on this activity, has the focus")
    sb.activity(1)
    sb.invoke("desktop2")
    sb.invoke("desktop1")
    eq(sb.activity(), 1, "back on activity 1, B used last on workspace 1")
    eq(active_caption(sb), "A", "A has the focus")


@test(outputs=2, activities=2)
def each_activity_keeps_what_its_monitors_show(sb):
    # Issue #2: KWin remembers a desktop per activity and switches to it,
    # which looked like a workspace switch on the monitor in use and
    # shuffled the monitors' workspaces.
    sb.spawn("A")
    sb.invoke("desktop2")
    sb.spawn("A2")              # the right monitor shows 2, and has the focus
    sb.activity(2)
    sb.invoke("desktop3")
    sb.spawn("B")
    eq(shown_numbers(sb), (1, 3), "activity 2")
    sb.invoke("desktop1")       # the focus goes left, Plasma's desktop to 1
    sb.activity(1)
    s = sb.state()
    eq(shown_numbers(sb, s), (1, 2), "activity 1 shows what it did")
    eq(active_caption(sb, s) in ("A", "A2"), True, "a window of activity 1 focused: %r" % active_caption(sb, s))
    eq(sb.geometry("A", s), FULL, "A where it was")
    eq(sb.geometry("A2", s)[0], 1920 + 10, "A2 still on the right")
    sb.activity(2)
    s = sb.state()
    eq(shown_numbers(sb, s), (1, 3), "activity 2 shows what it did")
    eq(active_caption(sb, s) in (None, "B"), True, "nothing from activity 1 focused: %r" % active_caption(sb, s))
    eq(sb.geometry("B", s)[0], 1920 + 10, "B still on the right")


@test
def unload_restores(sb):
    three(sb)
    sb.invoke("moveToSpecial")
    sb._qdbus("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.unloadScript", "hyprkwin")
    time.sleep(0.5)
    from subprocess import run
    # The script is gone, so inspect via a throwaway probe script.
    probe = sb.base / "probe.qml"
    probe.write_text("""import QtQuick
import org.kde.kwin
Item { Component.onCompleted: { for (const w of Workspace.windows) if (w.caption) console.warn("UNLOADPROBE", w.caption, w.noBorder, w.minimized, w.onAllDesktops, w.keepAbove); } }
""")
    sb._qdbus("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.loadDeclarativeScript", str(probe), "probe")
    sb._qdbus("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.start")
    time.sleep(0.5)
    lines = [l.split("UNLOADPROBE ", 1)[1] for l in sb.log_path.read_text().splitlines() if "UNLOADPROBE" in l]
    eq(sorted(lines), ["A false false false false", "B false false false false", "C false false false false"], "restored")


def take_keys(sb):
    import subprocess
    subprocess.run(["python3", str(ROOT_DIR / "tools" / "hyprkwin-shortcuts.py"), "apply"], env=sb.env,
                   capture_output=True, check=True)


@test(xwayland=True)
def a_tiled_window_the_app_moves_goes_back_to_its_tile(sb):
    """Steam re-centres its Settings window just after it opens. Tiled, it
    goes back to its tile, as in Hyprland — not left floating over the other
    window with its own tile standing empty."""
    sb.spawn("A")
    sb.spawn("B", x11=True, extra=("--move-to", "300,200"))
    time.sleep(2.5)                          # it has moved itself, and been put back
    s = sb.state()
    eq((sb.geometry("A", s), sb.geometry("B", s)), (LEFT, RIGHT), "B is back in its tile")


@test(xwayland=True)
def an_app_that_keeps_moving_its_window_gets_its_way(sb):
    """A window the app moves again and again is not fought over forever."""
    sb.spawn("A")
    sb.spawn("B", x11=True, extra=("--move-to", "300,200", "--move-times", "12"))
    time.sleep(7)
    s = sb.state()
    eq(sb.geometry("A", s), LEFT, "A keeps its tile")
    eq(sb.geometry("B", s)[0], 300, "B left where the app insists on")
    eq(sb.window("B", s)["tiled"], True, "still tiled: its tile comes back when it is moved in")


def guide_row(s, label):
    for section in (s["keysGuide"] or []):
        for row in section["rows"]:
            if row["label"] == label:
                return dict(row, section=section["title"])
    return None


def guide_boxes(sb):
    """Overlay windows the size of the keys guide."""
    out = []
    for geom in sb.overlays():
        pos, size = geom.split(" ")
        w, h = (int(v) for v in size.split("x"))
        if w > 500 and h > 300:
            out.append((w, h))
    return out


@test(config={"SubmapList": ["resize = Meta+R, Left: resizeLeft"], "ScratchpadNames": "music"})
def meta_k_shows_every_shortcut_on_its_real_key(sb):
    """Meta+K lists HyprKwin's shortcuts with the keys KDE actually has for
    them, so one rebound in System Settings shows as rebound."""
    import dbus
    sb.spawn("A")
    take_keys(sb)
    bus = dbus.bus.BusConnection(sb.env["DBUS_SESSION_BUS_ADDRESS"])
    accel = dbus.Interface(bus.get_object("org.kde.kglobalaccel", "/kglobalaccel"), "org.kde.KGlobalAccel")
    # A key nothing else has: Plasma 6.6 leaves an action with no key at all
    # when given one another shortcut holds (Meta+W is the Overview's).
    meta_w = 0x10000000 | 0x08000000 | ord("W")
    # As System Settings does it: Close window on Meta+Alt+W instead of Meta+Q.
    accel.setForeignShortcut(["kwin", "HyprKwin close", "KWin", "HyprKwin: Close window"],
                             dbus.Array([meta_w], signature="i"))
    # Plasma 6.6 passes the change on to KWin, which registers the shortcut
    # again, so the key comes, goes for a moment and comes back: wait until it
    # has held for half a second, as a person would before looking.
    comp = dbus.Interface(bus.get_object("org.kde.kglobalaccel", "/component/kwin"), "org.kde.kglobalaccel.Component")
    held = 0
    for _ in range(80):
        bound = any(str(i[0]) == "HyprKwin close" and meta_w in [int(k) for k in i[6]] for i in comp.allShortcutInfos())
        held = held + 1 if bound else 0
        if held >= 10:
            break
        time.sleep(0.05)
    fi = sb.input()
    fi.combo("meta+k")
    sb.settle(0.8)
    s = sb.state()
    eq(s["keysGuide"] is not None, True, "Meta+K opened the guide")
    eq(guide_row(s, "Close window"), {"label": "Close window", "keys": ["Meta+Alt+W"], "section": "Windows"},
       "the key it has now, not the default")
    eq(guide_row(s, "Show keyboard shortcuts")["keys"], ["Meta+K"], "and its own")
    eq(guide_row(s, "Switch to workspace 1–10")["keys"], ["Meta+1…0"], "workspaces in one row")
    eq(guide_row(s, "Toggle scratchpad “music”")["section"], "Scratchpads", "named scratchpads by name")
    eq(guide_row(s, "Enter the resize submap")["keys"], ["Meta+R"], "submaps too")
    eq(len(guide_boxes(sb)), 1, "it is on screen")
    sb.screenshot(sb.base / "keys-guide.png")

    fi.combo("escape")
    sb.settle(0.6)
    s = sb.state()
    eq((s["keysGuide"], len(guide_boxes(sb))), (None, 0), "Escape closed it")

    fi.combo("meta+k")
    sb.settle(0.6)
    eq(sb.state()["keysGuide"] is not None, True, "open again")
    fi.combo("meta+k")
    sb.settle(0.6)
    eq(sb.state()["keysGuide"], None, "Meta+K closes it too")
    fi.combo("escape")                      # Escape is the applications' again
    sb.settle(0.4)
    eq(sb.state()["keysGuide"], None, "nothing happens")


class Accel:
    """KDE's shortcut service on the sandbox's bus."""
    def __init__(self, sb):
        import dbus
        self.dbus = dbus
        bus = dbus.bus.BusConnection(sb.env["DBUS_SESSION_BUS_ADDRESS"])
        self.comp = dbus.Interface(bus.get_object("org.kde.kglobalaccel", "/component/kwin"), "org.kde.kglobalaccel.Component")
        self.accel = dbus.Interface(bus.get_object("org.kde.kglobalaccel", "/kglobalaccel"), "org.kde.KGlobalAccel")
        self.layouts = dbus.Interface(bus.get_object("org.kde.keyboard", "/Layouts"), "org.kde.KeyboardLayouts")

    def keys(self, action):
        for i in self.comp.allShortcutInfos():
            if str(i[0]) == "HyprKwin " + action:
                return [int(k) for k in i[6]]
        return None

    def set(self, action, label, codes):
        self.accel.setForeignShortcut(["kwin", "HyprKwin " + action, "KWin", "HyprKwin: " + label],
                                      self.dbus.Array(codes, signature="i"))

    def wait(self, action, code, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            if self.keys(action) == [code]:
                return
            time.sleep(0.25)
        raise AssertionError("%s never got key %#x: %r" % (action, code, [hex(k) for k in self.keys(action) or []]))


META, ALT = 0x10000000, 0x08000000


def workspace_of(sb, title, s=None):
    s = s or sb.state()
    w = sb.window(title, s)["workspace"]
    return s["desktops"].index(w) + 1 if w in s["desktops"] else 0


@test(keyboard="gb")
def workspace_keys_follow_a_uk_layout(sb):
    """On a UK layout Shift+3 types £, and KDE matches shortcuts by what a key
    types: the US Meta+# never fires. The workspace keys move to the layout's
    own digit row, so the same keys work."""
    sb.spawn("A")
    sb.spawn("B")
    take_keys(sb)
    accel = Accel(sb)
    accel.wait("moveToDesktop3", META | 0xA3)               # Meta+£
    eq(accel.keys("moveToDesktop2"), [META | 0x22], 'Meta+" for Shift+2')
    eq(accel.keys("moveToDesktopSilent3"), [META | ALT | 0xA3], "the silent one too")
    eq(accel.keys("moveToDesktop1"), [META | 0x21], "Shift+1 is ! on both")
    eq(accel.keys("desktop3"), [META | 0x33], "the plain digits are the same")
    fi = sb.input()
    fi.combo("meta+shift+3")
    sb.settle(0.6)
    eq(workspace_of(sb, "B"), 3, "Meta+Shift+3 moved B to workspace 3")
    fi.combo("meta+1")
    sb.settle(0.5)
    s = sb.state()
    eq(s["desktops"].index(s["currentDesktop"]) + 1, 1, "Meta+1 still goes to workspace 1")


@test(keyboard="fr")
def workspace_keys_follow_an_azerty_layout(sb):
    """AZERTY types &é\"'(-è_çà on the digit row, the digits only with Shift:
    the same physical keys go to a workspace and move a window there."""
    sb.spawn("A")
    sb.spawn("B")
    take_keys(sb)
    accel = Accel(sb)
    accel.wait("moveToDesktop3", META | 0x33)               # Shift+3 types 3
    eq(accel.keys("desktop2"), [META | 0xC9], "Meta+é for the 2 key")
    eq(accel.keys("desktop3"), [META | 0x22], 'Meta+" for the 3 key')
    fi = sb.input()
    fi.combo("meta+shift+3")
    sb.settle(0.6)
    eq(workspace_of(sb, "B"), 3, "Meta+Shift+<3> moved B to workspace 3")
    fi.combo("meta+2")
    sb.settle(0.5)
    s = sb.state()
    eq(s["desktops"].index(s["currentDesktop"]) + 1, 2, "Meta+<2> went to workspace 2")


@test(keyboard="de", config={"WarnKeyConflicts": "true"})
def a_workspace_key_another_shortcut_holds_is_left_and_reported(sb):
    """On a German layout Shift+0 types =, and Meta+= already moves a split:
    moving a window to workspace 10 keeps its old key rather than taking it,
    and the key check says so."""
    sb.spawn("A")
    take_keys(sb)
    accel = Accel(sb)
    accel.wait("moveToDesktop3", META | 0xA7)               # Meta+§
    eq(accel.keys("resizeRight"), [META | ord("=")], "the split keeps Meta+=")
    eq(accel.keys("moveToDesktop10"), [META | ord(")")], "workspace 10 keeps its old key")
    s = sb.wait_for(lambda s: s.get("keyConflicts") is not None, "the key check")
    eq([c["action"] for c in s["keyConflicts"] if c["key"] == "Meta+="], ["moveToDesktop10"], "and it is reported")


@test(keyboard=("us,gb", ","))
def workspace_keys_follow_a_layout_switch_but_leave_your_own(sb):
    """Switching layout moves the workspace keys along; a key you chose
    yourself stays."""
    sb.spawn("A")
    accel = Accel(sb)
    # A key nothing else holds (Plasma 6.6 records one another action holds
    # as no key at all).
    mine = META | ALT | ord("W")
    accel.set("moveToDesktop4", "Move window to workspace 4", [mine])
    time.sleep(7)                                             # the first look, on US
    eq(accel.keys("moveToDesktop3"), [META | 0x23], "US: Meta+#")
    accel.layouts.setLayout(1)                                # to UK
    accel.wait("moveToDesktop3", META | 0xA3)
    eq(accel.keys("moveToDesktop4"), [mine], "Meta+Alt+W is yours, and stays")
    eq(accel.keys("moveToDesktop5"), [META | 0x25], "Shift+5 is % on both")
    accel.layouts.setLayout(0)                                # and back
    accel.wait("moveToDesktop3", META | 0x23)


def held_guide_keys(sb):
    """The keys guide's own shortcuts KDE knows of (names have spaces, so
    straight from kglobalaccel rather than split from a list)."""
    import dbus
    bus = dbus.bus.BusConnection(sb.env["DBUS_SESSION_BUS_ADDRESS"])
    comp = dbus.Interface(bus.get_object("org.kde.kglobalaccel", "/component/kwin"), "org.kde.kglobalaccel.Component")
    return [str(i[0]) for i in comp.allShortcutInfos() if str(i[0]).startswith("HyprKwin submap keys ")]


def search_labels(s):
    shown = (s.get("keysSearch") or {}).get("shown") or []
    return [r["label"] for sec in shown for r in sec["rows"]]


@test
def the_keys_guide_can_be_searched(sb):
    """Issue #6: typing into the guide narrows it down, Escape empties the
    search before it closes the guide, and the window you were in has the
    keyboard back after."""
    sb.spawn("A")
    sb.spawn("B")
    take_keys(sb)
    fi = sb.input()
    fi.combo("meta+k")
    sb.settle(0.8)
    full = guide_boxes(sb)
    fi.type_text("close")
    sb.settle(0.4)
    s = sb.state()
    eq(s["keysSearch"]["query"], "close", "what was typed went into the search box")
    eq(s["active"], None, "and to no application: none has the keyboard meanwhile")
    eq("HyprKwin submap keys A" in held_guide_keys(sb), True, "the letters are held while it is up")
    eq(search_labels(s), ["Close window"], "and narrowed the guide to it")
    fi.type_text(" win")
    sb.settle(0.3)
    eq(search_labels(sb.state()), ["Close window"], "every word counts")
    fi.type_text("dow zzz")
    sb.settle(0.3)
    eq(search_labels(sb.state()), [], "nothing matches")
    eq(guide_boxes(sb), full, "the window keeps its size as the list narrows")
    fi.combo("escape")
    sb.settle(0.4)
    s = sb.state()
    eq((s["keysGuide"] is not None, s["keysSearch"]["query"]), (True, ""), "Escape emptied the search, guide still up")
    eq(len(search_labels(s)) > 30, True, "the whole list is back")
    fi.type_text("mvws")
    sb.settle(0.3)
    eq("Move window to workspace 1–10" in search_labels(sb.state()), True, "letters in order find it")
    fi.combo("escape")
    fi.combo("escape")
    sb.settle(0.5)
    s = sb.state()
    eq((s["keysGuide"], s["keysSearch"]), (None, None), "the second Escape closed it")
    eq(active_caption(sb, s), "B", "B has the keyboard back")
    sb.settle(0.5)
    eq(held_guide_keys(sb), [], "the keys it held are not left in System Settings")
    fi.combo("meta+k")
    sb.settle(0.8)
    eq(guide_boxes(sb), full, "opened again, it is the full size again")


@test(kwinrc={"Windows": {"FocusPolicy": "FocusFollowsMouse"}})
def the_keys_guide_stays_up_when_focus_follows_the_pointer(sb):
    """With KWin's focus following the mouse, moving the pointer focuses
    the window under it: that is not going to a window to be done with the
    guide, which stays up until Escape."""
    sb.spawn("A")
    sb.spawn("B")
    take_keys(sb)
    fi = sb.input()
    fi.move_to(1500, 540)                   # over B
    sb.settle(0.4)
    fi.combo("meta+k")
    sb.settle(0.8)
    for x in (300, 1500, 300):              # over A, B, A: each takes the focus
        fi.move_to(x, 540)
        sb.settle(0.5)
    s = sb.state()
    eq((s["keysGuide"] is not None, active_caption(sb, s)), (True, "A"), "still up, A focused by the pointer")
    fi.type_text("close")
    sb.settle(0.4)
    eq(search_labels(sb.state()), ["Close window"], "and typing still searches it")
    fi.combo("escape")
    fi.combo("escape")
    sb.settle(0.5)
    s = sb.state()
    eq((s["keysGuide"], active_caption(sb, s)), (None, "A"), "closed; A, under the pointer, keeps the focus")


@test(config={"SubmapList": ["resize = Meta+R, Left: resizeLeft, Right: resizeRight"], "LayoutOsd": "false"})
def submaps_hold_plain_keys_only_while_they_are_on(sb):
    """Hyprland's submaps: a key puts the keyboard into a mode where plain
    keys act until Escape, and they belong to applications again after."""
    sb.spawn("A")
    sb.spawn("B")
    take_keys(sb)
    fi = sb.input()
    fi.combo("left")                        # nothing is in a submap yet
    sb.settle(0.5)
    s = sb.state()
    eq((sb.geometry("A", s), s["submap"]), (LEFT, None), "a plain key does nothing")
    fi.combo("meta+r")
    sb.settle(0.5)
    eq(sb.state()["submap"], "resize", "in the resize submap")
    time.sleep(1.2)                         # longer than a layout message lasts
    eq(len(osd_boxes(sb)), 1, "and it says so on screen for as long as it is on, "
                              "even with layout messages turned off")
    fi.combo("left")
    sb.settle(0.6)
    s = sb.state()
    eq(sb.geometry("A", s), (10, 10, 845, 1060), "Left moves the split while the submap is on")
    fi.combo("escape")
    sb.settle(0.5)
    s = sb.state()
    eq(s["submap"], None, "Escape leaves it")
    eq(osd_boxes(sb), [], "the message goes with it")
    fi.combo("left")
    sb.settle(0.6)
    eq(sb.geometry("A", sb.state()), (10, 10, 845, 1060), "and the plain key does nothing again")


@test(config={"WarnKeyConflicts": "true"})
def keys_other_shortcuts_hold_are_reported(sb):
    """Installed from the store, nothing hands Plasma's keys over. HyprKwin
    checks who owns each of its keys a few seconds after starting, and says
    so on screen; once they are handed over, it has nothing to report."""
    s = sb.wait_for(lambda s: s["keyConflicts"] is not None, "the key check", timeout=15)
    by_key = {c["key"]: c for c in s["keyConflicts"]}
    eq("Meta+Left" in by_key, True, "Meta+Left is Plasma's: %r" % (sorted(by_key),))
    eq(by_key["Meta+Left"]["owner"], "Quick Tile Window to the Left", "and it says whose")
    eq(by_key["Meta+Left"]["action"], "focusLeft", "and which action goes without")
    eq("Meta+Q" in by_key, False, "keys nobody else wanted are not reported")
    eq(len(osd_boxes(sb)), 1, "a message says so on screen")
    take_keys(sb)
    sb.reload_script()
    s = sb.wait_for(lambda s: s["keyConflicts"] is not None, "the key check again", timeout=15)
    eq(s["keyConflicts"], [], "after handing them over, nothing is left to report")


@test(config={"SubmapList": ["resize = Alt+F3, Left: resizeLeft"]})
def a_submap_whose_key_is_taken_is_reported(sb):
    """A submap's key can belong to another shortcut too (Alt+F3 is KWin's
    window menu - KWin's own, so held with or without a GPU, unlike the
    Overview's Meta+W): the key check says so, and the keys guide marks it."""
    s = sb.wait_for(lambda s: s["keyConflicts"] is not None, "the key check", timeout=15)
    taken = [c for c in s["keyConflicts"] if c["action"] == "submap resize"]
    eq([(c["key"], bool(c["owner"])) for c in taken], [("Alt+F3", True)], "Alt+F3 is reported: %r" % (s["keyConflicts"],))
    sb.input().combo("meta+k")
    sb.settle(0.8)
    row = guide_row(sb.state(), "Enter the resize submap")
    eq((row["keys"], row["note"].startswith("Alt+F3 is ")), ([], True), "the guide marks it: %r" % (row,))


@test
def real_keys(sb):
    """Physical key presses (via fake input) after resolving Plasma conflicts."""
    sb.spawn("A")
    sb.spawn("B")
    fi = sb.input()
    fi.combo("meta+left")  # still owned by Plasma's quick tile: HyprKwin must reclaim the window
    sb.settle(0.6)
    s = sb.state()
    eq((sb.geometry("A", s), sb.geometry("B", s)), (LEFT, RIGHT), "layout survives KWin quick tile")
    take_keys(sb)
    fi.combo("meta+left")
    sb.settle()
    s = sb.state()
    eq(s["active"], sb.window("A", s)["id"], "Meta+Left focuses A")
    fi.combo("meta+shift+right")
    sb.settle()
    s = sb.state()
    eq((sb.geometry("A", s), sb.geometry("B", s)), (RIGHT, LEFT), "Meta+Shift+Right swaps")
    fi.combo("meta+equal")
    sb.settle()
    eq(sb.geometry("A"), (1065, 10, 845, 1060), "Meta+= moves the divider right (A is right of it)")
    fi.combo("meta+minus")
    fi.combo("meta+minus")
    sb.settle()
    eq(sb.geometry("A"), (865, 10, 1045, 1060), "Meta+- moves it back left")
    fi.combo("meta+shift+2")
    sb.settle(0.6)
    s = sb.state()
    eq(s["currentDesktop"], s["desktops"][1], "Meta+Shift+2 follows to workspace 2")
    eq(sb.geometry("A", s), FULL, "A alone there")
    fi.combo("meta+1")
    sb.settle()
    s = sb.state()
    eq(s["currentDesktop"], s["desktops"][0], "Meta+1")
    # Re-laid out while hidden, B takes its new size as the workspace comes
    # back; without a GPU (Plasma 6.6 drawing with QPainter) that is only once
    # the app has drawn at it, which a slow machine takes a moment over.
    sb.wait_for(lambda s: sb.geometry("B", s) == FULL, "B alone on workspace 1", timeout=5)


@test
def mouse_drag_to_retile(sb):
    three(sb)
    fi = sb.input()
    # Meta + left-drag C onto the left edge of A
    fi.drag((1400, 800), (60, 540), modifiers=("meta",))
    sb.settle(0.6)
    s = sb.state()
    eq(sb.geometry("B", s), RIGHT, "B takes the whole right side")
    c, a = sb.geometry("C", s), sb.geometry("A", s)
    eq((c[0], c[1], c[3]), (10, 10, 1060), "C dropped to the left of A")
    eq((a[1], a[3]), (10, 1060), "A shares the left half")
    if not (c[0] + c[2] < a[0]):
        raise AssertionError("C should be left of A: %r %r" % (c, a))


@test
def mouse_resize(sb):
    sb.spawn("A")
    sb.spawn("B")
    fi = sb.input()
    # Meta + right-drag near A's right edge moves the shared edge
    fi.drag((900, 540), (1100, 540), btn=0x111, modifiers=("meta",))
    sb.settle(0.6)
    s = sb.state()
    a, b = sb.geometry("A", s), sb.geometry("B", s)
    if not (1130 <= a[2] <= 1160):
        raise AssertionError("A should be ~1145 wide after dragging its edge by 200px: %r" % (a,))
    eq(b[0], a[0] + a[2] + 10, "B starts one gap after A")
    eq(b[0] + b[2], 1910, "B still reaches the outer gap")


@test(config={"FocusFollowsMouse": "true"})
def focus_follows_mouse(sb):
    sb.spawn("A")
    sb.spawn("B")
    fi = sb.input()
    # Focus must follow the pointer at once, not after it stops moving.
    fi.move_to(400, 500)
    sb.settle(0.1)
    s = sb.state()
    eq(s["active"], sb.window("A", s)["id"], "hovering A focuses it immediately")
    fi.move_to(1500, 500)
    sb.settle(0.1)
    s = sb.state()
    eq(s["active"], sb.window("B", s)["id"], "hovering B focuses it immediately")


@test
def group_tab_click(sb):
    sb.spawn("A")
    sb.invoke("toggleGroup")
    sb.spawn("B")
    sb.invoke("intoGroupLeft")
    s = sb.state()
    eq(len(s["groupBars"]), 1, "one group")
    bar = s["groupBars"][0]
    eq(len(bar["tabs"]), 2, "two tabs")
    eq(s["active"], sb.window("B", s)["id"], "B active")
    fi = sb.input()
    fi.click(bar["x"] + bar["width"] // 4, bar["y"] + bar["height"] // 2)  # first tab = A
    sb.settle()
    s = sb.state()
    eq(s["active"], sb.window("A", s)["id"], "clicking tab 1 activates A")


@test
def overlays_do_not_leak(sb):
    """Border overlays must not pile up across upgrades, and must be gone
    after uninstall. KWin keeps a script's internal windows alive when the
    script is unloaded, so HyprKwin closes leftovers when it starts."""
    import subprocess
    sb.spawn("A")
    sb.spawn("B")
    eq(len(sb.overlays()), 4, "one border = four strips")
    # the upgrade path: install.sh unloads, then KWin reloads enabled scripts
    for _ in range(3):
        sb._qdbus("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.unloadScript", "hyprkwin")
        sb._qdbus("org.kde.KWin", "/KWin", "org.kde.KWin.reconfigure")
        time.sleep(1.5)
    eq(len(sb.overlays()), 4, "no overlays accumulated over three upgrade cycles")
    # no border while the active window floats
    sb.invoke("toggleFloating")
    sb.settle(0.5)
    eq(sb.overlays(), [], "no overlays while the active window floats")
    sb.invoke("toggleFloating")
    sb.settle(0.5)
    eq(len(sb.overlays()), 4, "border back")
    r = subprocess.run([str(ROOT_DIR / "tools" / "uninstall.sh")], env=sb.env, capture_output=True, text=True)
    eq(r.returncode, 0, "uninstall.sh succeeded: " + r.stderr[-200:])
    time.sleep(1)
    eq(sb.overlays(), [], "uninstall leaves no overlay windows behind")


def hyprkwin_shortcut_lines(sb):
    path = Path(sb.env["XDG_CONFIG_HOME"]) / "kglobalshortcutsrc"
    text = path.read_text(errors="replace") if path.exists() else ""
    return [l for l in text.splitlines() if l.startswith("HyprKwin ")]


def until(pred, timeout=8.0):
    """kglobalaccel writes its file a moment after the fact."""
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.2)
    return pred()


@test
def uninstall_removes_the_shortcuts(sb):
    """A clean uninstall forgets HyprKwin's shortcuts and leaves Plasma's."""
    import subprocess
    names = sb._qdbus("org.kde.kglobalaccel", "/component/kwin", "org.kde.kglobalaccel.Component.shortcutNames").splitlines()
    eq(sum(n.startswith("HyprKwin ") for n in names) > 80, True, "HyprKwin's shortcuts are registered")
    eq(until(lambda: len(hyprkwin_shortcut_lines(sb)) > 80), True, "and saved")
    r = subprocess.run([str(ROOT_DIR / "tools" / "uninstall.sh")], env=sb.env, capture_output=True, text=True)
    eq(r.returncode, 0, "uninstall.sh succeeded: " + r.stderr[-300:])
    eq("Removed %d HyprKwin shortcuts." % sum(n.startswith("HyprKwin ") for n in names) in r.stdout, True, r.stdout[-300:])
    time.sleep(1.5)
    after = sb._qdbus("org.kde.kglobalaccel", "/component/kwin", "org.kde.kglobalaccel.Component.shortcutNames").splitlines()
    eq([n for n in after if n.startswith("HyprKwin ")], [], "none left registered")
    eq("Window Close" in after, True, "Plasma's own KWin shortcuts are untouched")
    eq(until(lambda: not hyprkwin_shortcut_lines(sb)), True, "none left in kglobalshortcutsrc")


@test
def uninstall_removes_the_shortcuts_without_a_session(sb):
    """Run from a TTY with Plasma not running, it edits the file instead."""
    import subprocess
    eq(until(lambda: len(hyprkwin_shortcut_lines(sb)) > 80), True, "HyprKwin's shortcuts are saved")
    before = len(hyprkwin_shortcut_lines(sb))
    env = dict(sb.env)
    sb.stop()
    env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/nonexistent"
    r = subprocess.run([str(ROOT_DIR / "tools" / "uninstall.sh")], env=env, capture_output=True, text=True)
    eq(r.returncode, 0, "uninstall.sh succeeded: " + r.stderr[-300:])
    eq("Removed %d HyprKwin shortcuts." % before in r.stdout, True, r.stdout[-300:])
    eq(hyprkwin_shortcut_lines(sb), [], "none left in kglobalshortcutsrc")
    path = Path(env["XDG_CONFIG_HOME"]) / "kglobalshortcutsrc"
    eq("Window Close=" in path.read_text(), True, "Plasma's own entries are still there")


SHORTCUTS_TOOL = ROOT_DIR / "tools" / "hyprkwin-shortcuts.py"


def tool(sb, *args, script=SHORTCUTS_TOOL):
    import subprocess
    r = subprocess.run([sys.executable if str(script).endswith(".py") else "bash", str(script), *args],
                       env=sb.env, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise AssertionError("%s %s failed: %s" % (script.name, " ".join(args), (r.stdout + r.stderr)[-400:]))
    return r.stdout


def live_shortcuts(sb):
    """{(component, action): sorted keys} for every non-HyprKwin shortcut."""
    import subprocess
    code = ("import importlib.util, json; s = importlib.util.spec_from_file_location('t', %r); "
            "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); "
            "print(json.dumps(m.Accel().everything()))" % str(SHORTCUTS_TOOL))
    out = subprocess.run([sys.executable, "-c", code], env=sb.env, capture_output=True, text=True, check=True).stdout
    return {(i["component"], i["name"]): sorted(i["keys"]) for i in json.loads(out)}


def set_shortcut(sb, component, action, keys):
    import subprocess
    code = ("import importlib.util; s = importlib.util.spec_from_file_location('t', %r); "
            "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); a = m.Accel(); "
            "i = [x for x in a.everything() if x['component'] == %r and x['name'] == %r][0]; a.set_keys(i, %r)"
            % (str(SHORTCUTS_TOOL), component, action, list(keys)))
    subprocess.run([sys.executable, "-c", code], env=sb.env, check=True)


def backup_file(sb):
    return Path(sb.env["XDG_DATA_HOME"]) / "hyprkwin" / "shortcuts-before-hyprkwin.json"


def differences(before, after):
    return {k: (before[k], after.get(k)) for k in before if after.get(k, before[k]) != before[k]}


@test
def uninstall_reinstates_every_shortcut(sb):
    """Whatever happened to the shortcuts after installing (keys moved by
    'apply', or changed by hand to settle a clash), uninstalling puts every
    one back as it was."""
    original = live_shortcuts(sb)
    out = tool(sb, "backup")
    eq("Backed up" in out and backup_file(sb).exists(), True, out)
    eq("Keeping the existing" in tool(sb, "backup"), True, "a second backup never overwrites the first")
    moved = tool(sb, "apply")
    eq("freed" in moved, True, "apply moved some of Plasma's keys: " + moved[-300:])
    set_shortcut(sb, "kwin", "Window Maximize", [])          # a change made by hand
    eq(len(differences(original, live_shortcuts(sb))) > 1, True, "shortcuts have changed")
    out = tool(sb, script=ROOT_DIR / "tools" / "uninstall.sh")
    eq("Reinstated" in out, True, out[-400:])
    time.sleep(1.0)
    eq(differences(original, live_shortcuts(sb)), {}, "every shortcut is as it was before")
    eq(backup_file(sb).exists(), False, "the backup has been used up")


@test
def uninstall_can_keep_later_shortcut_changes(sb):
    """--keep-shortcuts only undoes what HyprKwin moved."""
    original = live_shortcuts(sb)
    tool(sb, "backup")
    tool(sb, "apply")
    set_shortcut(sb, "kwin", "Window Maximize", [])
    tool(sb, "--keep-shortcuts", script=ROOT_DIR / "tools" / "uninstall.sh")
    time.sleep(1.0)
    eq(differences(original, live_shortcuts(sb)), {("kwin", "Window Maximize"): (original[("kwin", "Window Maximize")], [])},
       "only the change made by hand remains")


@test
def backup_is_rebuilt_for_an_existing_install(sb):
    """Installs from before backups existed had already run 'apply'; the
    backup undoes the logged moves, so it still holds the original keys."""
    original = live_shortcuts(sb)
    tool(sb, "apply")
    eq(differences(original, live_shortcuts(sb)) != {}, True, "apply changed things")
    out = tool(sb, "backup")
    eq("rebuilt" in out, True, out)
    saved = json.loads(backup_file(sb).read_text())
    eq(saved["reconstructed"], True, "marked as rebuilt")
    snap = {(i["component"], i["name"]): sorted(i["keys"]) for i in saved["shortcuts"]}
    eq(differences(original, snap), {}, "the backup matches the state before apply")


@test(effect=True)
def upgrades_apply_without_logging_out(sb):
    """KWin caches a script's code by file path for as long as it runs.
    install.sh puts each version in a folder of its own for the entry point to
    load, so two upgrades in a row inside one KWin both run their new code."""
    import subprocess
    env = dict(sb.env, HYPRKWIN_LOG=str(sb.log_path))
    for attempt in (1, 2):
        r = subprocess.run(["bash", str(ROOT_DIR / "tools" / "install.sh")], env=env,
                           capture_output=True, text=True, timeout=180)
        eq(r.returncode, 0, "install %d succeeded: %s" % (attempt, (r.stdout + r.stderr)[-400:]))
        eq("running the version just installed" in r.stdout, True,
           "install %d runs its own build: %s" % (attempt, r.stdout[-400:]))
    import re
    log = sb.log_path.read_text(errors="replace")
    scripts = re.findall(r"HYPRKWIN_BUILD (\w+)", log)
    effects = re.findall(r"HYPRKWIN_EFFECT_BUILD (\w+)", log)
    eq(len(set(scripts)), 3, "the script ran three different builds in one KWin: %r" % scripts)
    eq(set(effects[-2:]) <= set(scripts), True, "so did the effect: %r" % effects)
    eq(len(set(effects)), 3, "the effect too: %r" % effects)
    sb.spawn("A")
    sb.spawn("B")
    s = sb.state()
    eq((sb.geometry("A", s), sb.geometry("B", s)), (LEFT, RIGHT), "and it still tiles")
    eq(sb.errors(), [], "no script errors")


@test
def overlays_recover_and_ignore_tiny_windows(sb):
    """Overlays must re-assert themselves after being closed behind our back
    (KWin leaves a script's windows behind, so a later instance closes them),
    and tiny transient windows must never get a border."""
    sb.spawn("A")
    sb.spawn("B")
    eq(len(sb.overlays()), 4, "border present")
    sb.close_overlays()
    eq(sb.overlays(), [], "closed from outside")
    # No geometry change, just another decoration update.
    sb.invoke("retile")
    sb.settle(1.0)
    eq(len(sb.overlays()), 4, "border came back on the next update")
    # A window too small to decorate must not leave slivers behind.
    sb.spawn("Tiny", size="20x20", extra=["--fixed"])
    s = sb.state()
    eq(sb.window("Tiny", s)["tiled"], False, "tiny fixed-size window floats")
    eq(sb.overlays(), [], "floating window gets no border")
    sb.invoke("focusLeft")
    sb.settle(0.6)
    overlays = sb.overlays()
    eq(len(overlays), 4, "border back on a tiled window")
    # Every strip spans one full edge; a stray sliver would be small in both axes.
    for geom in overlays:
        w, h = (int(v) for v in geom.split(" ")[1].split("x"))
        if max(w, h) < 100:
            raise AssertionError("sliver-sized overlay %s in %r" % (geom, overlays))


@test
def focus_indicator_modes(sb):
    """Plasma title bars, our border, or nothing. KWin can only switch a
    window's whole decoration, so title bars and our border are exclusive."""
    sb.spawn("A")
    sb.spawn("B")
    s = sb.state()
    eq((sb.window("A", s)["noBorder"], len(sb.overlays())), (True, 4), "default: border, no title bars")
    sb.configure(FocusIndicator=0)
    s = sb.state()
    eq(sb.window("A", s)["noBorder"], False, "title bars back")
    eq(sb.overlays(), [], "no overlay windows at all with Plasma decorations")
    eq(sb.geometry("A", s), LEFT, "still tiled")
    sb.configure(FocusIndicator=2)
    s = sb.state()
    eq(sb.window("A", s)["noBorder"], True, "title bars hidden again")
    eq(sb.overlays(), [], "no border drawn")
    sb.configure(FocusIndicator=1)
    s = sb.state()
    eq((sb.window("A", s)["noBorder"], len(sb.overlays())), (True, 4), "border back")


@test
def borders_survive_window_decorations(sb):
    """KWin decorates a script's own windows unless told otherwise, which
    squashes each thin strip to the decoration's minimum size."""
    sb.spawn("A")
    sb.spawn("B")
    overlays = sorted(sb.overlays())
    eq(len(overlays), 4, "four strips")
    expected = sorted(["1910,10 2x1060", "963,10 2x1060", "963,1070 949x2", "963,8 949x2"])
    eq(overlays, expected, "strips frame B exactly, undecorated")


@test(config={"FocusIndicator": 0, "WindowRules": "tile, class:^(zenity)$"})
def border_fills_in_for_self_decorated_apps(sb):
    """Chromium/Electron/GTK draw their own frames, so a decoration theme
    cannot mark them focused; HyprKwin covers just those windows."""
    import shutil
    import subprocess
    if not shutil.which("zenity"):
        raise Skip("needs zenity")
    sb.spawn("ServerSide")
    env = dict(sb.env)
    env.update(WAYLAND_DISPLAY=sb.socket, GDK_BACKEND="wayland")
    sb.clients.append(subprocess.Popen(["zenity", "--text-info", "--title=GtkWindow", "--width=600", "--height=400"],
                                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    sb.wait_for(lambda s: any(w["caption"] == "GtkWindow" for w in s["windows"].values()), "gtk window")
    sb.settle(1.0)
    s = sb.state()
    eq(sb.window("GtkWindow", s)["tiled"], True, "rule tiled the GTK window")
    eq(s["active"], sb.window("GtkWindow", s)["id"], "GTK window focused")
    overlays = sb.overlays()
    eq(len(overlays), 4, "border drawn for the self-decorated window")
    for geom in overlays:
        w, h = (int(v) for v in geom.split(" ")[1].split("x"))
        if max(w, h) < 100:
            raise AssertionError("squashed strip %s in %r" % (geom, overlays))
    sb.invoke("focusLeft")
    sb.settle(0.6)
    s = sb.state()
    eq(s["active"], sb.window("ServerSide", s)["id"], "decorated window focused")
    eq(sb.overlays(), [], "decoration marks it instead, no overlays")


@test
def shutdown_with_overlays_does_not_crash_kwin(sb):
    """Showing a window while KWin tears down builds one against a destroyed
    Workspace and segfaults the compositor, which would crash a real logout."""
    sb.spawn("A")
    sb.invoke("toggleGroup")
    sb.spawn("B")
    sb.invoke("intoGroupLeft")
    s = sb.state()
    eq(len(s["groupBars"]), 1, "a group bar is on screen")
    eq(len(sb.overlays()) > 0, True, "overlay windows exist at shutdown")
    sb.stop()
    time.sleep(1)
    if sb.crashed():
        raise AssertionError("KWin crashed on shutdown (KCrash in the log)")


def red_x_range(sb, path, rgb=(255, 0, 0), tol=40):
    """x-extent of everything matching a colour, measured from a screenshot."""
    from PIL import Image
    sb.screenshot(path)
    im = Image.open(path).convert("RGB")
    px = im.load()
    xs = [x for x in range(0, im.width, 4) for y in range(0, im.height, 8)
          if all(abs(px[x, y][i] - rgb[i]) < tol for i in range(3))]
    return (min(xs), max(xs)) if xs else None


@test(config={"SlideDivider": True, "SlideHold": 1500})
def keyboard_resize_holds_the_shrinking_window(sb):
    """Each app resizes once: the one that grows straight away, the one that
    shrinks after the divider has slid over it."""
    sb.spawn("A")
    sb.spawn("B")
    sb.invoke("focusLeft")
    sb.invoke("resizeRight", settle=False)
    time.sleep(0.4)
    s = sb.state()
    eq(sb.geometry("A", s), (10, 10, 1045, 1060), "A grew at once")
    eq(sb.geometry("B", s), RIGHT, "B is held at its old size")
    sb.settle(1.6)
    eq(sb.geometry("B"), (1065, 10, 845, 1060), "then B shrinks, once")
    # Presses during a slide add up and play as the next one; a press back
    # the other way cancels out.
    sb.invoke("resizeRight", settle=False)
    sb.invoke("resizeRight", settle=False)
    sb.invoke("resizeLeft", settle=False)
    sb.invoke("resizeRight", settle=False)
    sb.settle(5.0)
    eq(sb.geometry("A"), (10, 10, 1245, 1060), "three more steps right, one back")
    eq(sb.geometry("B"), (1265, 10, 645, 1060), "B gave up the space")


@test
def keyboard_resize_can_jump(sb):
    """The default: both windows resize at once, nothing is held."""
    sb.spawn("A")
    sb.spawn("B")
    sb.invoke("focusLeft")
    sb.invoke("resizeRight", settle=False)
    time.sleep(0.1)
    s = sb.state()
    eq((sb.geometry("A", s), sb.geometry("B", s)), ((10, 10, 1045, 1060), (1065, 10, 845, 1060)), "both at once")


def extents(sb, path, *colours, tol=40, column=None):
    """Range of each colour along the middle row (or down a column) of ONE
    screenshot, so edges that are moving are all measured at the same instant."""
    from PIL import Image
    sb.screenshot(path)
    im = Image.open(path).convert("RGB")
    px = im.load()
    if column is None:
        line = [(x, im.height // 2) for x in range(im.width)]
    else:
        line = [(column, y) for y in range(im.height)]
    out = []
    for rgb in colours:
        hits = [p[0] if column is None else p[1] for p in line
                if all(abs(px[p][i] - rgb[i]) < tol for i in range(3))]
        out.append((min(hits), max(hits)) if hits else None)
    return out


SLOW_SLIDE = dict(effect=True, effect_config={"SlideDuration": 2400}, config={"SlideDivider": True, "SlideHold": 3000})


@test(**SLOW_SLIDE)
def divider_slides_over_the_windows(sb):
    """Mid-slide the growing window is being uncovered at its final size, the
    shrinking one covered at its old size, with the gap between them kept."""
    shots = sb.base / "shots"
    shots.mkdir(exist_ok=True)
    sb.spawn("A", color="#ff0000")
    sb.spawn("B", color="#0000ff")
    sb.invoke("focusLeft")
    sb.settle(3.0)
    sb.invoke("resizeRightLarge", settle=False)   # 300px
    time.sleep(0.5)
    red, blue = extents(sb, shots / "right-mid.png", (255, 0, 0), (0, 0, 255))
    eq(955 + 20 < red[1] < 1255 - 20, True, "A's visible edge is part-way: %r" % (red,))
    eq(abs(blue[0] - (red[1] + 11)) <= 6, True, "B's visible edge keeps the gap: %r / %r" % (red, blue))
    eq(blue[1] >= 1900, True, "B still reaches its right edge: %r" % (blue,))
    sb.settle(3.5)
    red, blue = extents(sb, shots / "right-end.png", (255, 0, 0), (0, 0, 255))
    eq((abs(red[1] - 1254) <= 2, abs(blue[0] - 1265) <= 2), (True, True), "landed: %r / %r" % (red, blue))

    # And back the other way from the right-hand window: B grows leftwards.
    sb.invoke("focusRight")
    sb.invoke("resizeLeftLarge", settle=False)
    time.sleep(0.5)
    red, blue = extents(sb, shots / "left-mid.png", (255, 0, 0), (0, 0, 255))
    eq(955 + 20 < red[1] < 1255 - 20, True, "A's visible edge is part-way back: %r" % (red,))
    eq(abs(blue[0] - (red[1] + 11)) <= 6, True, "gap kept: %r / %r" % (red, blue))
    sb.settle(3.5)
    red, blue = extents(sb, shots / "left-end.png", (255, 0, 0), (0, 0, 255))
    eq((abs(red[1] - 954) <= 2, abs(blue[0] - 965) <= 2), (True, True), "back where it started: %r / %r" % (red, blue))


@test(**SLOW_SLIDE)
def divider_slides_vertically_too(sb):
    sb.spawn("A", color="#ff0000")
    sb.spawn("B", color="#00ff00")
    sb.spawn("C", color="#0000ff")               # A | (B / C)
    sb.invoke("focusUp")                          # B
    sb.settle(3.0)
    sb.invoke("resizeDownLarge", settle=False)    # B/C divider down by 300
    time.sleep(0.5)
    green, blue = extents(sb, sb.base / "vertical-mid.png", (0, 255, 0), (0, 0, 255), column=1400)
    eq(535 + 20 < green[1] < 835 - 20, True, "B's visible bottom edge is part-way: %r" % (green,))
    eq(abs(blue[0] - (green[1] + 11)) <= 6, True, "C's visible top keeps the gap: %r / %r" % (green, blue))
    sb.settle(3.5)
    s = sb.state()
    eq((sb.geometry("B", s), sb.geometry("C", s)), ((965, 10, 945, 825), (965, 845, 945, 225)), "landed")


@test(effect=True, effect_config={"SlideDuration": 2400},
      config={"SlideDivider": True, "SlideHold": 3000, "BorderSize": 6, "ActiveBorderSource": 1, "ActiveBorderColor": "#00ff00"})
def the_border_slides_with_the_divider(sb):
    """The focused window here is the one being held back: its border must
    follow the edge the user sees, not the size the app still has."""
    shots = sb.base / "shots"
    shots.mkdir(exist_ok=True)
    sb.spawn("A", color="#ff0000")
    sb.spawn("B", color="#0000ff")                  # focused
    sb.settle(3.0)
    sb.invoke("resizeRightLarge", settle=False)     # B shrinks: held and covered
    time.sleep(0.5)
    blue, green = extents(sb, shots / "border-mid.png", (0, 0, 255), (0, 255, 0))
    eq(965 + 20 < blue[0] < 1265 - 20, True, "B's visible edge is part-way: %r" % (blue,))
    eq(abs(green[0] - (blue[0] - 6)) <= 8, True, "the border's left side is at that edge: border %r, B %r" % (green, blue))


@test(effect=True, effect_config={"Duration": 3000, "Curve": 4})
def nudging_a_split_is_quick_and_unstretched(sb):
    """A divider nudge never goes through the stretch-and-cross-fade used for
    re-tiling, however long that is set to: it is over in a fifth of a second."""
    shots = sb.base / "shots"
    shots.mkdir(exist_ok=True)
    sb.spawn("A", color="#ff0000")
    sb.spawn("B", color="#0000ff")
    sb.invoke("focusLeft")
    sb.settle(3.5)                            # let the opening animations finish
    sb.invoke("resizeRight", settle=False)
    time.sleep(0.4)
    red = red_x_range(sb, shots / "nudge.png")
    eq(abs(red[1] - 1055) <= 8, True, "A's edge is already at its new place: %r" % (red,))
    blue = red_x_range(sb, shots / "nudge.png", rgb=(0, 0, 255))
    eq(abs(blue[0] - 1065) <= 8, True, "and so is B's: %r" % (blue,))


@test(effect=True, effect_config={"Duration": 3000, "Curve": 4})
def dragging_a_split_does_not_animate(sb):
    """While an edge is dragged, the neighbour must track the pointer rather
    than chase it through a stream of restarted animations."""
    shots = sb.base / "shots"
    shots.mkdir(exist_ok=True)
    sb.spawn("A", color="#ff0000")
    sb.spawn("B", color="#0000ff")
    sb.settle(3.5)
    fi = sb.input()
    fi.move_to(900, 540)
    fi.key("meta", True)
    fi.button(0x111, True)
    for x in range(900, 1120, 20):
        fi.move_to(x, 540)
        time.sleep(0.03)
    sb.settle(0.5)
    blue = red_x_range(sb, shots / "drag.png", rgb=(0, 0, 255))
    s = sb.state()
    b = sb.geometry("B", s)
    fi.button(0x111, False)
    fi.key("meta", False)
    fi.sync()
    eq(b[0] > 1100, True, "B moved with the drag: %r" % (b,))
    eq(abs(blue[0] - b[0]) <= 8, True, "B is drawn where it is, mid-drag: drawn %r, at %r" % (blue, b))


@test(effect=True, effect_config={"Duration": 3000, "Curve": 4})
def windows_animate_to_their_new_tile(sb):
    """The companion effect slides the rendered window to its new tile.
    A long linear animation makes the intermediate frames measurable."""
    shots = sb.base / "shots"
    shots.mkdir(exist_ok=True)
    sb.spawn("A", color="#ff0000")
    sb.spawn("B", color="#0000ff")
    sb.settle(1.0)
    eq(sb.geometry("A"), LEFT, "A starts on the left")
    # A was still sliding into its first tile when B arrived, and carries on
    # from where it was drawn: wait for it to get there.
    end = time.time() + 6
    start = red_x_range(sb, shots / "start.png")
    while time.time() < end and not (start and start[0] < 100 and start[1] < 1000):
        time.sleep(0.3)
        start = red_x_range(sb, shots / "start.png")
    eq(start[0] < 100, True, "A is on the left before the swap: %r" % (start,))
    sb.invoke("swapLeft", settle=False)
    # A few tenths of a second apart: screenshots are quick, and the first one
    # could otherwise come before the slide has moved a pixel.
    frames = []
    for i in range(3):
        time.sleep(0.4)
        frames.append(red_x_range(sb, shots / ("f%d.png" % i)))
    if not all(frames):
        raise AssertionError("lost track of the window: %r" % (frames,))
    lefts = [f[0] for f in frames]
    if not (lefts[0] > start[0] and lefts == sorted(lefts)):
        raise AssertionError("expected the window to slide right over time, got %r" % (lefts,))
    if lefts[-1] >= 900:
        raise AssertionError("animation finished too early to be visible: %r" % (lefts,))
    sb.settle(4.0)
    eq(sb.geometry("A"), RIGHT, "A ends in B's tile")
    settled = red_x_range(sb, shots / "settled.png")
    eq(settled[0] > 900, True, "and is drawn there once settled: %r" % (settled,))


@test(effect=True, effect_config={"Duration": 3000, "Curve": 4},
      config={"BorderSize": 8, "UseAccentColor": "false", "ActiveBorderColor": "#00ff00"})
def focus_changes_do_not_animate_the_border(sb):
    """A border belongs to its window: moving focus must show it on the new
    window at once, not slide it across the screen."""
    shots = sb.base / "shots"
    shots.mkdir(exist_ok=True)
    sb.spawn("A", color="#ff0000")
    sb.spawn("B", color="#0000ff")
    # Opening B resizes A, and that resize is animated: let it finish first.
    sb.settle(4.0)
    s = sb.state()
    eq(s["active"], sb.window("B", s)["id"], "B focused, so the border is on the right")
    green = red_x_range(sb, shots / "before.png", rgb=(0, 255, 0))
    eq(green[0] > 900, True, "border starts on B: %r" % (green,))
    sb.invoke("focusLeft", settle=False)
    frames = [red_x_range(sb, shots / ("focus%d.png" % i), rgb=(0, 255, 0)) for i in range(4)]
    # Every frame must show the border wholly on one window or the other. A
    # border sliding across would span both halves in some frame.
    for frame in frames:
        if frame is None:
            raise AssertionError("border vanished during the focus change: %r" % (frames,))
        if frame[1] - frame[0] > LEFT[2] + 40:
            raise AssertionError("border was caught mid-slide between windows: %r" % (frames,))
    eq(frames[-1][0] < 100, True, "border ends up on A: %r" % (frames,))
    eq(sb.geometry("A"), LEFT, "no window moved")


@test
def windows_snap_without_the_effect(sb):
    """Without the effect installed nothing animates: the window is drawn in
    its new tile immediately."""
    shots = sb.base / "shots"
    shots.mkdir(exist_ok=True)
    sb.spawn("A", color="#ff0000")
    sb.spawn("B", color="#0000ff")
    sb.settle(1.0)
    sb.invoke("swapLeft", settle=False)
    first = red_x_range(sb, shots / "snap.png")
    eq(first[0] > 900, True, "drawn in the new tile straight away: %r" % (first,))


@test
def starts_on_the_first_workspace(sb):
    """Plasma restores the workspace you left; a tiling session starts at 1."""
    sb.spawn("A")
    sb._qdbus("org.kde.KWin", "/VirtualDesktopManager", "org.kde.KWin.VirtualDesktopManager.createDesktop", "1", "Two")
    sb.settle()
    sb.invoke("desktop2")
    s = sb.state()
    eq(s["currentDesktop"], s["desktops"][1], "on workspace 2")
    # Restarting the script stands in for a fresh session.
    sb._qdbus("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.unloadScript", "hyprkwin")
    sb._qdbus("org.kde.KWin", "/KWin", "org.kde.KWin.reconfigure")
    time.sleep(2)
    s = sb.state()
    eq(s["currentDesktop"], s["desktops"][0], "back on workspace 1 at startup")


@test(config={"StartOnFirstDesktop": "false"})
def start_workspace_can_be_left_alone(sb):
    sb.spawn("A")
    sb._qdbus("org.kde.KWin", "/VirtualDesktopManager", "org.kde.KWin.VirtualDesktopManager.createDesktop", "1", "Two")
    sb.settle()
    sb.invoke("desktop2")
    sb._qdbus("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.unloadScript", "hyprkwin")
    sb._qdbus("org.kde.KWin", "/KWin", "org.kde.KWin.reconfigure")
    time.sleep(2)
    s = sb.state()
    eq(s["currentDesktop"], s["desktops"][1], "stayed where Plasma left it")


@test(config={"TileDialogs": "true"})
def dialogs_can_be_tiled(sb):
    sb.spawn("A")
    sb.spawn("P", extra=["--dialog"])
    sb.wait_for(lambda s: any(w["caption"] == "P dialog" for w in s["windows"].values()), "dialog")
    sb.settle(0.6)
    s = sb.state()
    eq(sb.window("P dialog", s)["tiled"], True, "dialog tiled when asked")
    eq(len([w for w in s["windows"].values() if w["tiled"]]), 3, "all three tiled")


@test(effect=True, effect_config={"OpenCloseEffect": 2})
def open_close_animation_can_be_chosen(sb):
    """Picking one of Plasma's open/close effects loads it and retires the rest
    - by the time a window opens, since Plasma 6.8 can load its own after this
    one at login."""
    sb.spawn("A")
    loaded = sb._qdbus("org.kde.KWin", "/Effects", "org.kde.kwin.Effects.loadedEffects")
    names = loaded.split()
    eq("fade" in names, True, "fade loaded: %r" % ([n for n in names if n in ("fade", "scale", "glide")],))
    eq("scale" in names, False, "scale retired")


@test(config={"BorderSize": 4, "BorderRadius": 12})
def border_can_have_rounded_corners(sb):
    """Rounded corners add four corner windows and shorten the edges so the
    arcs are not overdrawn."""
    sb.spawn("A")
    sb.spawn("B")
    sb.settle(0.6)
    overlays = sb.overlays()
    eq(len(overlays), 8, "four edges plus four corners: %r" % (overlays,))
    corners = [g for g in overlays if g.split(" ")[1] == "12x12"]
    eq(len(corners), 4, "four 12x12 corner windows: %r" % (overlays,))
    # B is focused: outer rect is its tile grown by the 4px border.
    edges = [g for g in overlays if g not in corners]
    for geom in edges:
        w, h = (int(v) for v in geom.split(" ")[1].split("x"))
        if min(w, h) != 4:
            raise AssertionError("edge should be one border thick: %r" % (geom,))
        if max(w, h) > RIGHT[3]:
            raise AssertionError("edge should stop short of the corners: %r" % (geom,))


@test(config={"HideFloatingTitleBars": "true"})
def floating_title_bars_can_be_hidden(sb):
    sb.spawn("A")
    sb.spawn("B")
    sb.invoke("toggleFloating")
    s = sb.state()
    b = sb.window("B", s)
    eq((b["tiled"], b["noBorder"]), (False, True), "floating window keeps no title bar")


@test
def rules_tool_picks_apps_from_open_windows(sb):
    """tools/hyprkwin-rules.py turns an open window into a float rule."""
    import subprocess
    env = dict(sb.env)
    env["HYPRKWIN_LOG"] = str(sb.log_path)
    tool = [sys.executable, str(ROOT_DIR / "tools" / "hyprkwin-rules.py")]
    sb.spawn("A", app_id="hyprkwin.keep")
    sb.spawn("B", app_id="hyprkwin.floaty")
    listing = subprocess.run(tool + ["list"], env=env, capture_output=True, text=True)
    eq("hyprkwin.floaty" in listing.stdout, True, "lists open windows: %r" % (listing.stdout,))
    index = [i for i, line in enumerate(listing.stdout.splitlines()[1:], 1)
             if "hyprkwin.floaty" in line][0]
    added = subprocess.run(tool + ["float", str(index)], env=env, capture_output=True, text=True)
    eq("Added: float, class:^hyprkwin\\.floaty$" in added.stdout, True, "wrote the rule: %r" % (added.stdout,))
    # The rule reaches the running script through the config watcher.
    s = sb.wait_for(lambda s: "floaty" in s["config"]["windowRules"], "rule picked up", timeout=12)
    eq(s["ruleErrors"], [], "rule parses")
    sb.spawn("C", app_id="hyprkwin.floaty")
    s = sb.state()
    eq(sb.window("C", s)["tiled"], False, "new window of that app floats")
    eq(sb.window("A", s)["tiled"], True, "other apps still tile")
    shown = subprocess.run(tool + ["show"], env=env, capture_output=True, text=True)
    eq("float, class:" in shown.stdout, True, "show lists it: %r" % (shown.stdout,))
    subprocess.run(tool + ["remove", "1"], env=env, capture_output=True, text=True)
    eq(read_rules_of(sb), "", "removing leaves no rules")


@test
def rules_added_in_the_settings_page_apply(sb):
    """The settings page is the place to manage rules: a rule typed into its
    list and saved with OK reaches the running script, and the next window
    obeys it. Driven through the real page with real key presses and clicks."""
    import subprocess
    if not shutil.which("kcmshell6"):
        raise Skip("needs kcmshell6")
    env = dict(sb.env)
    env.update(WAYLAND_DISPLAY=sb.socket, QT_QPA_PLATFORM="wayland")
    page = subprocess.Popen(["kcmshell6", "kwin/effects/configs/kcm_kwin4_genericscripted", "--args", "hyprkwin KWin/Script"],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    sb.clients.append(page)
    sb.wait_for(lambda s: any("kcmshell" in w["caption"] for w in s["windows"].values()), "settings page", timeout=20)
    sb.settle(2.0)
    fi = sb.input()
    # The page is the only window, so HyprKwin tiles it to fill the screen.
    fi.click(315, 31)                       # the "Window rules" tab
    sb.settle(1.0)
    # Where the input line and the list sit depends on the help text above
    # them and on the Qt style, so they are found on screen. Add is level
    # with the top of the list; Return in the list is the dialog's OK.
    line, list_top = input_line_above_list(sb, 900)
    fi.click(900, line)
    fi.type_text("float, title:^Floater$")
    fi.click(sb.width - 94, list_top + 10)  # Add
    sb.settle(0.5)
    fi.click(900, sb.height * 3 // 4)       # the list
    fi.combo("return")                      # OK
    page.wait(timeout=10)
    eq(read_rules_of(sb), r"float\, title:^Floater$", "saved as the page's list (items split by unescaped commas)")
    sb.wait_for(lambda s: "Floater" in s["config"]["windowRules"], "rule picked up", timeout=12)
    sb.spawn("A")
    sb.spawn("Floater")
    s = sb.state()
    eq(sb.window("Floater", s)["tiled"], False, "the new rule applies")
    eq(sb.window("A", s)["tiled"], True, "other windows still tile")


def input_line_above_list(sb, x):
    """The middle of the input line above a page's big list, and the top of
    the list, in column x: up from the list's inside, past its frame, to the
    next stretch of the same colour (both are drawn in the theme's view
    background, light or dark)."""
    from PIL import Image
    shot = sb.base / "page.png"
    sb.screenshot(shot)
    img = Image.open(shot).convert("RGB")
    y = sb.height * 3 // 4
    view = img.getpixel((x, y))
    same = lambda y: near(img.getpixel((x, y)), view, tol=3)
    while y > 0 and same(y):
        y -= 1                              # up through the list
    list_top = y
    while y > 0 and not same(y):
        y -= 1                              # its frame, the gap, the line's frame
    bottom = y
    while y > 0 and same(y):
        y -= 1                              # the input line
    return (y + bottom) // 2, list_top


def read_rules_of(sb, key="WindowRuleList"):
    import subprocess
    return subprocess.run(["kreadconfig6", "--file", "kwinrc", "--group", "Script-hyprkwin",
                           "--key", key], env=sb.env, capture_output=True, text=True).stdout.strip()


def pixel(sb, path, x, y):
    from PIL import Image
    return Image.open(path).convert("RGB").getpixel((x, y))


def near(rgb, want, tol=60):
    return all(abs(rgb[i] - want[i]) <= tol for i in range(3))


@test(config={"BorderSize": 8, "ActiveBorderSource": 2, "BorderGradientAngle": 0,
              # KConfig's form, which the settings page's colour buttons save.
              "ActiveBorderColor": "255,0,0", "ActiveBorderColor2": "0,0,255"})
def border_can_be_a_gradient(sb):
    """col.active_border with two colours: the ring runs from one to the other
    across the whole border, here left to right."""
    shots = sb.base / "shots"
    shots.mkdir(exist_ok=True)
    sb.spawn("A", color="#ffffff")
    sb.settle(0.8)
    path = shots / "gradient.png"
    sb.screenshot(path)
    left, mid, right = pixel(sb, path, 20, 5), pixel(sb, path, 960, 5), pixel(sb, path, 1900, 5)
    eq(near(left, (240, 0, 15)), True, "red at the left end of the top edge: %r" % (left,))
    eq(near(right, (15, 0, 240)), True, "blue at the right end: %r" % (right,))
    eq(near(mid, (128, 0, 128)), True, "halfway between in the middle: %r" % (mid,))
    side = pixel(sb, path, 5, 540)
    eq(near(side, (250, 0, 5)), True, "the left edge is the start colour all the way down: %r" % (side,))
    # A single custom colour saved the same way.
    sb.configure(ActiveBorderSource=1, ActiveBorderColor="0,255,0")
    sb.settle(0.8)
    sb.screenshot(path)
    eq(near(pixel(sb, path, 960, 5), (0, 255, 0)), True, "custom colour in the settings page's format")


@test(config={"BorderSize": 8, "ActiveBorderSource": 2, "BorderGradientAngle": 0,
              "BorderGradientSpin": 360, "ActiveBorderColor": "255,0,0", "ActiveBorderColor2": "0,0,255"})
def the_gradient_can_turn(sb):
    """Hyprland's borderangle: the gradient rotates around the border."""
    shots = sb.base / "shots"
    shots.mkdir(exist_ok=True)
    sb.spawn("A", color="#ffffff")
    sb.settle(0.8)
    # A full turn a second, so this point cycles between the two colours.
    seen = []
    for i in range(7):
        sb.screenshot(shots / ("spin%d.png" % i))
        seen.append(pixel(sb, shots / ("spin%d.png" % i), 20, 5))
    reds = [p[0] for p in seen]
    blues = [p[2] for p in seen]
    eq(max(reds) - min(reds) > 60, True, "the colour at that point changes as it turns: %r" % (seen,))
    eq(max(blues) - min(blues) > 60, True, "through the other end of the gradient: %r" % (seen,))
    sb.configure(BorderGradientSpin=0)
    sb.settle(0.8)
    still = []
    for i in range(3):
        sb.screenshot(shots / ("still%d.png" % i))
        still.append(pixel(sb, shots / ("still%d.png" % i), 20, 5))
    eq(max(p[0] for p in still) - min(p[0] for p in still) < 25, True, "and holds still at 0: %r" % (still,))


@test(config={"ActiveOpacity": "0.95", "InactiveOpacity": "0.7"})
def unfocused_windows_can_be_see_through(sb):
    """decoration:active_opacity / inactive_opacity; fullscreen stays opaque."""
    sb.spawn("A")
    sb.spawn("B")
    s = sb.state()
    eq((round(sb.window("A", s)["opacity"], 2), round(sb.window("B", s)["opacity"], 2)), (0.7, 0.95), "B focused")
    sb.invoke("focusLeft")
    s = sb.state()
    eq((round(sb.window("A", s)["opacity"], 2), round(sb.window("B", s)["opacity"], 2)), (0.95, 0.7), "A focused")
    sb.invoke("fullscreen")
    eq(round(sb.window("A")["opacity"], 2), 1.0, "fullscreen is opaque")
    sb.invoke("fullscreen")
    sb.configure(ActiveOpacity="1.0", InactiveOpacity="1.0")
    s = sb.state()
    eq((round(sb.window("A", s)["opacity"], 2), round(sb.window("B", s)["opacity"], 2)), (1.0, 1.0), "back to untouched")


@test(config={"BorderSize": 4, "HideFloatingTitleBars": "true", "WindowRules": "float, title:^F$"})
def floating_windows_without_title_bars_get_the_border(sb):
    sb.spawn("A")
    sb.spawn("F")
    sb.settle(0.5)
    s = sb.state()
    f = sb.window("F", s)
    eq((f["tiled"], f["noBorder"], s["active"] == f["id"]), (False, True, True), "F floats, focused, no title bar")
    g = f["geometry"]
    eq(sorted(sb.overlays()), sorted([
        "%d,%d %dx4" % (g["x"] - 4, g["y"] - 4, g["width"] + 8),
        "%d,%d %dx4" % (g["x"] - 4, g["y"] + g["height"], g["width"] + 8),
        "%d,%d 4x%d" % (g["x"] - 4, g["y"], g["height"]),
        "%d,%d 4x%d" % (g["x"] + g["width"], g["y"], g["height"]),
    ]), "a border around F")


@test(xwayland=True, config={"BorderSize": 4})
def launchers_do_not_get_a_border(sb):
    """A launcher like Albert (an X11 app: a frameless utility window kept
    above) draws its own look inside a larger transparent window, so a border
    would outline the invisible part."""
    sb.spawn("A")
    sb.spawn("Launcher", extra=["--tool"], size="800x230", x11=True)
    # Where it ends up, not where it first appears: through Xwayland it can
    # still be placed a moment after, and the click would land on A.
    sb.settle(1.0)
    g = sb.window("Launcher")["geometry"]
    sb.input().click(g["x"] + g["width"] // 2, g["y"] + g["height"] // 2)   # start typing in it
    sb.settle(0.6)
    s = sb.state()
    launcher = sb.window("Launcher", s)
    eq(launcher["tiled"], False, "the launcher floats")
    eq(s["active"], launcher["id"], "and has the focus")
    eq(sb.overlays(), [], "but gets no border")


@test(config={"BorderSize": 4, "WindowRules": "float, title:^F$\nmove 900 300, title:^F$\nsize 200 200, title:^F$"})
def the_border_hides_under_a_window_above(sb):
    """A floating window, kept in front of the tiles, must not get a tile's
    border painted across it: the border stops where the window starts."""
    sb.spawn("A")
    sb.spawn("B")
    sb.spawn("F")                            # floats over B's left edge
    sb.input().click(1500, 600)              # focus B
    sb.settle(0.6)
    s = sb.state()
    eq(s["active"], sb.window("B", s)["id"], "B focused")
    overlays = sb.overlays()
    eq(len(overlays), 4, "B's border is drawn: %r" % (overlays,))
    for geom in overlays:
        pos, size = geom.split(" ")
        x, y = (int(v) for v in pos.split(","))
        w, h = (int(v) for v in size.split("x"))
        crosses = x < 1100 and x + w > 900 and y < 500 and y + h > 300
        eq(crosses, False, "no strip crosses F: %s in %r" % (geom, overlays))
    sb.clients[-1].kill()
    sb.wait_for(lambda s: all(w["caption"] != "F" for w in s["windows"].values()), "F closed")
    sb.settle(0.6)
    eq(len(sb.overlays()), 4, "border back once nothing covers it")


@test(config={"BorderSize": 4})
def border_gives_way_to_menus(sb):
    """Overlays are drawn above ordinary windows, so a menu spilling past a
    window's edge must not have the border painted across it."""
    sb.spawn("A")
    sb.spawn("B", extra=["--menu"])
    sb.spawn("C")
    sb.settle(0.5)
    fi = sb.input()
    fi.click(1400, 450, BTN_RIGHT)  # inside B; the menu runs on past its bottom edge
    sb.settle(1.0)
    s = sb.state()
    eq(s["windows"][s["active"]]["caption"], "B", "right-click activated B")
    eq(len(s["popups"]), 1, "menu is open")
    eq(sb.overlays(), [], "border hidden while the menu crosses it")
    fi.combo("escape")
    sb.wait_for(lambda s: not s["popups"], "menu closed")
    sb.settle(0.5)
    eq(len(sb.overlays()), 4, "border returns once the menu closes")


@test(config={"BorderSize": 4})
def menus_inside_a_window_keep_the_border(sb):
    """A menu well inside the window never covers the border."""
    sb.spawn("A")
    sb.spawn("B", extra=["--menu"])
    sb.settle(0.5)
    fi = sb.input()
    fi.click(1400, 400, BTN_RIGHT)
    sb.settle(1.0)
    eq(len(sb.state()["popups"]), 1, "menu is open")
    eq(len(sb.overlays()), 4, "border still drawn for a menu inside the window")


def shown_on(sb, s=None):
    """What each monitor is showing, as workspace numbers."""
    s = s or sb.state()
    order = s["desktops"]
    return {name: order.index(d) + 1 for name, d in (s["shown"] or {}).items()}


def colour_on(sb, path, half, rgb, tol=40):
    """Whether a colour appears on half of the screen, or anywhere ("all")."""
    from PIL import Image
    sb.screenshot(path)
    im = Image.open(path).convert("RGB")
    px = im.load()
    x0, x1 = {"left": (0, im.width // 2), "right": (im.width // 2, im.width)}.get(half, (0, im.width))
    return any(all(abs(px[x, y][i] - rgb[i]) < tol for i in range(3))
               for x in range(x0, x1, 8) for y in range(0, im.height, 16))


@test(outputs=2)
def a_hidden_workspace_is_never_drawn_over_another(sb):
    """Issue #1: workspace 1 on the left, 2 on the right, 3 on the left, then
    workspace 1 asked for from the right. Workspace 1 still lives on the left
    monitor, so as in Hyprland the left monitor shows it again and the focus
    goes there — never workspaces 1 and 3 on one monitor with the right one
    left empty."""
    shots = sb.base / "shots"
    shots.mkdir(exist_ok=True)
    s = sb.state()
    left = [n for n, d in shown_on(sb, s).items() if d == 1][0]     # the one on workspace 1
    right = [n for n in s["shown"] if n != left][0]
    sb.invoke("desktop1")
    sb.spawn("A", color="#ff0000")          # workspace 1, left
    sb.invoke("focusNextMonitor")
    sb.invoke("desktop2")
    sb.spawn("B", color="#00ff00")          # workspace 2, right
    sb.invoke("focusNextMonitor")
    sb.invoke("desktop3")
    sb.spawn("C", color="#0000ff")          # workspace 3, left
    s = sb.state()
    eq((sb.window("A", s)["output"], sb.window("B", s)["output"], sb.window("C", s)["output"]),
       (left, right, left), "set up as in the issue")
    eq(shown_on(sb, s), {left: 3, right: 2}, "left on 3, right on 2")
    sb.invoke("focusNextMonitor")
    sb.invoke("desktop1")
    s = sb.state()
    print("  shown", shown_on(sb, s), "active", s["active"],
          {c: (sb.window(c, s)["output"], sb.window(c, s)["onAllDesktops"]) for c in "ABC"})
    eq(shown_on(sb, s), {left: 1, right: 2}, "the left monitor went back to workspace 1")
    eq(s["active"], sb.window("A", s)["id"], "and the focus with it")
    eq(colour_on(sb, shots / "issue1.png", "left", (255, 0, 0)), True, "A on the left")
    eq(colour_on(sb, shots / "issue1.png", "left", (0, 0, 255)), False, "C hidden with workspace 3")
    eq(colour_on(sb, shots / "issue1.png", "right", (0, 255, 0)), True, "B still on the right")


@test(outputs=2)
def a_workspace_shown_elsewhere_brings_its_windows(sb):
    """The pager puts the monitor you are on on workspace 1 while its window
    is on the other monitor: the window comes across with it, rather than
    staying behind, hidden (or drawn over workspace 3, emulated)."""
    shots = sb.base / "shots"
    shots.mkdir(exist_ok=True)
    s = sb.state()
    left = [n for n, d in shown_on(sb, s).items() if d == 1][0]
    right = [n for n in s["shown"] if n != left][0]
    sb.invoke("desktop1")
    sb.spawn("A", color="#ff0000")          # workspace 1, left
    sb.invoke("desktop3")
    sb.spawn("C", color="#0000ff")          # workspace 3, left
    sb.invoke("focusNextMonitor")           # the right monitor, on workspace 2
    s = sb.state()
    eq(shown_on(sb, s), {left: 3, right: 2}, "set up")
    # As the pager does it.
    sb._qdbus("org.kde.KWin", "/VirtualDesktopManager", "org.freedesktop.DBus.Properties.Set",
              "org.kde.KWin.VirtualDesktopManager", "current", s["desktops"][0])
    sb.settle(1.0)
    s = sb.state()
    eq(shown_on(sb, s), {left: 3, right: 1}, "the right monitor is on workspace 1")
    eq(sb.window("A", s)["output"], right, "A came with it")
    eq(colour_on(sb, shots / "pager.png", "right", (255, 0, 0)), True, "A on the right")
    eq(colour_on(sb, shots / "pager.png", "left", (255, 0, 0)), False, "and not on the left")
    eq(colour_on(sb, shots / "pager.png", "left", (0, 0, 255)), True, "C still up on the left")


@test(outputs=2)
def a_second_monitor_gets_its_own_workspace(sb):
    """Hyprland gives each monitor its own workspaces: the second display
    comes up on workspace 2, and switching workspace here leaves it alone."""
    shots = sb.base / "shots"
    shots.mkdir(exist_ok=True)
    sb.spawn("A", color="#ff0000")
    s = sb.state()
    first = sb.window("A", s)["output"]
    second = [n for n in s["shown"] if n != first][0]
    eq(shown_on(sb, s), {first: 1, second: 2}, "the second monitor starts on workspace 2")

    sb.invoke("windowToMonitorRight")      # A across, focus follows
    s = sb.state()
    a = sb.window("A", s)
    eq(a["output"], second, "A moved to the second monitor")
    eq(s["active"], a["id"], "focus followed A")
    eq(a["workspace"], s["desktops"][1], "A joined workspace 2")
    eq(s["currentDesktop"], s["desktops"][1], "Plasma followed the focused monitor")

    sb.invoke("desktop1")                  # workspace 1 lives on the other monitor
    sb.spawn("B", color="#0000ff")         # so B opens there
    s = sb.state()
    b = sb.window("B", s)
    eq(b["output"], first, "focus jumped to the monitor showing workspace 1")
    eq(shown_on(sb, s), {first: 1, second: 2}, "nothing moved between monitors")
    eq(sb.geometry("B", s), FULL, "B has the first monitor to itself")
    eq(colour_on(sb, shots / "both.png", "right", (255, 0, 0)), True, "A still up on its own monitor")
    if not s["nativeDesktops"]:
        # Emulated, A is kept visible by being on all desktops; natively,
        # KWin shows each monitor's own desktop and the screenshots below
        # are the check.
        eq(sb.window("A", s)["onAllDesktops"], True, "A is kept visible there")

    sb.invoke("desktop3")                  # this monitor alone moves on
    s = sb.state()
    eq(shown_on(sb, s), {first: 3, second: 2}, "only this monitor switched")
    eq(colour_on(sb, shots / "ws3.png", "left", (0, 0, 255)), False, "B hidden with workspace 1")
    eq(colour_on(sb, shots / "ws3.png", "right", (255, 0, 0)), True, "A untouched on workspace 2")


@test(outputs=2)
def focus_across_monitors_carries_the_workspace(sb):
    """Plasma has one current desktop; it follows the monitor you focus."""
    sb.spawn("A")
    sb.spawn("B")
    sb.invoke("windowToMonitorRight")      # B to the second monitor (workspace 2)
    s = sb.state()
    first, second = sb.window("A", s)["output"], sb.window("B", s)["output"]
    eq(s["currentDesktop"], s["desktops"][1], "the focused monitor drives Plasma")
    sb.invoke("focusLeft")                 # back onto A, which is on workspace 1
    s = sb.state()
    eq(s["active"], sb.window("A", s)["id"], "A focused")
    eq(s["currentDesktop"], s["desktops"][0], "current desktop came along")
    eq(shown_on(sb, s), {first: 1, second: 2}, "nothing moved")


@test(outputs=2)
def focus_crossing_monitors_slides_nothing(sb):
    """Emulated, Plasma's one current desktop follows the focused monitor, and
    its desktop-switch animation slides whatever is not on all desktops. So
    every window on show is already on all of them when focus crosses, and
    only a real switch on a monitor lets that monitor's windows slide out."""
    sb.spawn("A")
    sb.spawn("B")
    sb.invoke("windowToMonitorRight")      # B to the second monitor (workspace 2)
    s = sb.state()
    if s["nativeDesktops"]:
        return                              # KWin switches per screen itself
    probe = sb.base / "switchprobe.qml"
    probe.write_text("""import QtQuick
import org.kde.kwin
Item {
    Connections {
        target: Workspace
        function onCurrentDesktopChanged() {
            for (const w of Workspace.windows) if (w.caption === "A" || w.caption === "B")
                console.warn("SWITCHPROBE", Workspace.currentDesktop.x11DesktopNumber, w.caption, w.onAllDesktops);
        }
    }
}
""")
    sb._qdbus("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.loadDeclarativeScript", str(probe), "switchprobe")
    sb._qdbus("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.start")
    time.sleep(0.5)

    seen = [0]

    def switches(to):
        """How each window stood as Plasma's desktop became `to`. KWin can
        also signal once while the old desktop is still current; those
        lines carry the old number and are left out."""
        lines = [l.split("SWITCHPROBE ", 1)[1] for l in sb.log_path.read_text().splitlines() if "SWITCHPROBE" in l]
        new, seen[0] = lines[seen[0]:], len(lines)
        return sorted(set(l.split(" ", 1)[1] for l in new if l.split(" ", 1)[0] == str(to)))

    switches(0)
    sb.invoke("focusLeft")                 # onto A: Plasma's desktop 2 -> 1
    eq(sb.state()["currentDesktop"], s["desktops"][0], "the current desktop followed the focus")
    eq(switches(1), ["A true", "B true"], "both monitors' windows stayed put through the switch")

    sb.invoke("desktop3")                  # a real switch on A's monitor
    s = sb.state()
    eq(s["currentDesktop"], s["desktops"][2], "switched")
    eq(switches(3), ["A false", "B true"], "A slides out with its workspace; B stays")
    eq(sb.window("A", s)["onAllDesktops"], False, "A is hidden on workspace 1")


@test(outputs=2)
def workspaces_trade_places_between_monitors(sb):
    """movecurrentworkspacetomonitor: the two monitors swap workspaces."""
    sb.spawn("A")
    sb.spawn("B")
    sb.invoke("windowToMonitorRight")      # B to the second monitor (workspace 2)
    sb.invoke("focusLeft")                 # A, on workspace 1 of the first
    s = sb.state()
    first, second = sb.window("A", s)["output"], sb.window("B", s)["output"]
    eq(shown_on(sb, s), {first: 1, second: 2}, "set up")
    sb.invoke("workspaceToMonitorRight")
    s = sb.state()
    eq(shown_on(sb, s), {first: 2, second: 1}, "the monitors traded workspaces")
    eq(sb.window("A", s)["output"], second, "A went with workspace 1")
    eq(sb.window("B", s)["output"], first, "B came the other way with workspace 2")
    eq(sb.geometry("A", s), (1930, 10, 1900, 1060), "A fills the second monitor")
    eq(sb.geometry("B", s), FULL, "B fills the first one")


@test(outputs=2)
def a_window_can_be_sent_to_the_other_monitor(sb):
    """Workspace 2 lives on the second monitor, so the workspace bindings
    double as "send this to the other display"."""
    sb.spawn("A")
    sb.spawn("B")
    s = sb.state()
    first = sb.window("A", s)["output"]
    second = [n for n in s["shown"] if n != first][0]
    sb.invoke("moveToDesktop2")            # B follows to workspace 2
    s = sb.state()
    b = sb.window("B", s)
    eq(b["output"], second, "B crossed to the second monitor")
    eq(b["workspace"], s["desktops"][1], "on workspace 2")
    eq(s["active"], b["id"], "focus followed it")
    eq(sb.geometry("A", s), FULL, "A has the first monitor to itself")
    eq(sb.geometry("B", s), (1930, 10, 1900, 1060), "B fills the second")

    sb.invoke("moveToDesktopSilent1")      # and back, without following
    s = sb.state()
    b = sb.window("B", s)
    eq(b["output"], first, "B returned to the monitor showing workspace 1")
    eq(s["active"], None, "focus did not chase it to the other monitor")
    eq(shown_on(sb, s), {first: 1, second: 2}, "monitors kept their workspaces")
    eq(sb.geometry("A", s)[2], 945, "A and B share the first monitor again")


@test(outputs=2)
def a_monitor_can_come_and_go(sb):
    """Turning a display off mid-session must not strand its windows or leave
    another workspace's windows on screen; turning it back on restores it."""
    if not shutil.which("kscreen-doctor"):
        raise Skip("needs kscreen-doctor")
    shots = sb.base / "shots"
    shots.mkdir(exist_ok=True)
    sb.spawn("A", color="#ff0000")
    sb.invoke("windowToMonitorRight")      # A on the second monitor, workspace 2
    sb.spawn("B", color="#0000ff")
    sb.invoke("moveToDesktopSilent1")      # B back on the first, workspace 1
    s = sb.state()
    first, second = sb.window("B", s)["output"], sb.window("A", s)["output"]
    eq(shown_on(sb, s), {first: 1, second: 2}, "set up")

    sb.output(second, "disable")           # the monitor is switched off
    sb.wait_for(lambda s: s["shown"] is None, "down to one monitor")
    sb.settle(1.0)
    s = sb.state()
    a = sb.window("A", s)
    eq(a["output"], first, "A came across to the monitor that is left")
    eq(a["workspace"], s["desktops"][1], "and kept workspace 2")
    eq(sb.geometry("A", s), FULL, "A has the screen")
    eq(sb.window("B", s)["onAllDesktops"], False, "B is no longer held on screen")
    eq(colour_on(sb, shots / "off.png", "all", (0, 0, 255)), False, "B hidden with workspace 1")
    eq(colour_on(sb, shots / "off.png", "all", (255, 0, 0)), True, "A on screen")

    sb.output(second, "enable")            # and switched back on
    sb.wait_for(lambda s: s["shown"] is not None and len(s["shown"]) == 2, "both monitors back")
    sb.settle(1.5)
    s = sb.state()
    eq(shown_on(sb, s), {first: 1, second: 2}, "the second monitor got its workspace back")
    eq(sb.window("A", s)["output"], second, "A went home")
    eq(sb.window("B", s)["workspace"], s["desktops"][0], "B still belongs to workspace 1")


@test(outputs=2)
def a_monitor_that_comes_back_gets_its_layout_back(sb):
    """A monitor that goes away comes back with its windows where they
    were, not re-tiled in whatever order they return."""
    if not shutil.which("kscreen-doctor"):
        raise Skip("needs kscreen-doctor")
    sb.spawn("A")
    sb.spawn("B")
    sb.spawn("C")                          # A | B over C
    sb.invoke("resizeRight")               # an uneven split
    sb.invoke("swapLeft")                  # and C where a new window never goes
    sb.settle(0.5)
    s = sb.state()
    home = sb.window("A", s)["output"]
    before = {t: sb.geometry(t, s) for t in "ABC"}
    sb.output(home, "disable")
    sb.wait_for(lambda s: all(sb.window(t, s)["output"] != home for t in "ABC"), "windows moved off")
    sb.settle(1.0)
    sb.output(home, "enable")
    sb.wait_for(lambda s: all(sb.window(t, s)["output"] == home for t in "ABC"), "windows back home")
    sb.settle(1.5)
    s = sb.state()
    eq({t: sb.geometry(t, s) for t in "ABC"}, before, "same layout as before")


@test(outputs=2, config={"PerOutputWorkspaces": False})
def workspaces_can_span_both_monitors(sb):
    """Turned off, a workspace covers every monitor as Plasma's own do."""
    sb.spawn("A")
    sb.spawn("B")
    sb.invoke("windowToMonitorRight")      # B across, still on workspace 1
    s = sb.state()
    eq(s["shown"], None, "per-monitor workspaces off")
    eq(sb.window("B", s)["desktops"], [s["desktops"][0]], "B stayed on workspace 1")
    sb.invoke("desktop2")
    s = sb.state()
    eq(s["currentDesktop"], s["desktops"][1], "switched to workspace 2")
    eq(sb.window("A", s)["onAllDesktops"], False, "nothing is pinned to keep a monitor alive")
    eq(sb.window("B", s)["onAllDesktops"], False, "both monitors went to workspace 2")


def relaunch_setup(sb, app="Spotify", app_id="hyprkwin.test"):
    """An app parked on workspace 3 and the user busy in an editor, so KWin's
    focus stealing prevention will turn the app's activation request down."""
    flag = sb.base / ("relaunch-" + app)
    sb.spawn(app, app_id=app_id, extra=["--activate-on", str(flag)])
    sb.invoke("moveToDesktopSilent3")
    sb.spawn("Editor")
    fi = sb.input()
    fi.click(500, 500)
    fi.combo("a")
    time.sleep(0.3)
    return flag


def relaunch(sb, flag):
    flag.touch()
    sb.wait_for(lambda s: not flag.exists(), "the app noticed the relaunch")
    sb.settle(1.0)
    return sb.state()


@test
def relaunching_an_app_goes_to_its_workspace(sb):
    """Launching an already-open app again takes you to it, instead of KWin
    just flagging it (misc:focus_on_activate)."""
    flag = relaunch_setup(sb)
    s = relaunch(sb, flag)
    app = sb.window("Spotify", s)
    eq(s["currentDesktop"], s["desktops"][2], "switched to workspace 3")
    eq(s["active"], app["id"], "the app has the focus")
    eq(app["demandsAttention"], False, "and is no longer flagged")
    eq(sb.geometry("Spotify", s), FULL, "laid out on its workspace")


@test(outputs=2)
def relaunching_an_app_brings_its_workspace_up_on_its_monitor(sb):
    flag = relaunch_setup(sb)
    s = sb.state()
    first = sb.window("Editor", s)["output"]
    second = [n for n in s["shown"] if n != first][0]
    s = relaunch(sb, flag)
    eq(s["active"], sb.window("Spotify", s)["id"], "the app has the focus")
    eq(sb.window("Spotify", s)["output"], first, "on the monitor it was on")
    eq(shown_on(sb, s), {first: 3, second: 2}, "only that monitor switched")
    eq(s["currentDesktop"], s["desktops"][2], "Plasma followed")


@test
def relaunching_a_minimized_app_restores_it(sb):
    flag = relaunch_setup(sb)
    sb.invoke("desktop3")
    sb.invoke("Window Minimize")
    sb.invoke("desktop1")
    fi = sb.input()
    fi.click(500, 500)
    fi.combo("a")
    time.sleep(0.3)
    s = relaunch(sb, flag)
    app = sb.window("Spotify", s)
    eq(app["minimized"], False, "restored")
    eq(s["active"], app["id"], "focused")
    eq(s["currentDesktop"], s["desktops"][2], "on its workspace")


@test(config={"WindowRules": "focusonactivate off, class:^hyprkwin\\.chat$"})
def apps_can_opt_out_of_focus_on_activate(sb):
    """A chat app asking for attention on a new message must not pull you
    over when a rule says so; it just stays flagged."""
    flag = relaunch_setup(sb, app="Chat", app_id="hyprkwin.chat")
    s = relaunch(sb, flag)
    eq(s["currentDesktop"], s["desktops"][0], "stayed on workspace 1")
    eq(s["active"], sb.window("Editor", s)["id"], "the editor keeps the focus")
    eq(sb.window("Chat", s)["demandsAttention"], True, "Plasma's own flag is left for the taskbar")


@test(config={"FocusOnActivate": False})
def focus_on_activate_can_be_turned_off(sb):
    flag = relaunch_setup(sb)
    s = relaunch(sb, flag)
    eq(s["currentDesktop"], s["desktops"][0], "stayed on workspace 1")
    eq(sb.window("Spotify", s)["demandsAttention"], True, "flagged, as Plasma does")


def shell_env(sb):
    """How plasmashell runs in the sandbox. Drawn in software: with OpenGL,
    nested on an NVIDIA GPU, its panel never gets a frame out
    (eglSwapBuffers fails), so it never shows or takes its strip of the
    screen. The tests only need where it is."""
    env = dict(sb.env)
    env.update(WAYLAND_DISPLAY=sb.socket, QT_QPA_PLATFORM="wayland", QT_QUICK_BACKEND="software")
    return env


def with_panel(sb):
    """A real plasmashell (and so a real panel) in the sandbox; None if it is
    not installed. Returns a function that sets the panel's height."""
    import shutil
    import subprocess
    if not shutil.which("plasmashell"):
        return None
    sb.activity_manager()
    env = shell_env(sb)
    running = []

    def shell(js):
        return subprocess.run(["qdbus6", "org.kde.plasmashell", "/PlasmaShell", "org.kde.PlasmaShell.evaluateScript", js],
                              env=env, capture_output=True, text=True).stdout.strip()

    def start():
        p = subprocess.Popen(["plasmashell", "--no-respawn"], env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        sb.clients.append(p)
        running.append(p)
        # Until its panel is up: a script sent before then changes nothing.
        for _ in range(60):
            if shell("print(panels().length)") == "1":
                break
            time.sleep(0.5)
        else:
            raise AssertionError("plasmashell's panel never came up")
        time.sleep(2)

    def restart(settings):
        """plasmashell again, with these plasmashellrc settings
        ({group: {key: value}}), for what its scripting cannot set."""
        import configparser
        shell("")                                    # its config written out
        p = running.pop()
        p.terminate()
        p.wait(10)
        path = sb.base / "config" / "plasmashellrc"
        cfg = configparser.RawConfigParser(strict=False, interpolation=None)
        cfg.optionxform = str
        if path.exists():
            cfg.read(path)
        for group, keys in settings.items():
            if not cfg.has_section(group):
                cfg.add_section(group)
            for k, v in keys.items():
                cfg.set(group, k, v)
        with open(path, "w") as f:
            cfg.write(f, space_around_delimiters=False)
        start()

    start()

    def height(px):
        shell("panels().forEach(p => p.height = %d)" % px)
        if shell("print(panels()[0].height)") != str(px):
            raise AssertionError("the panel did not take %dpx" % px)
    height.shell = shell
    height.restart = restart
    return height


@test(effect=True, effect_config={"Duration": 100}, config={"SpecialDim": 50})
def the_scratchpad_dims_what_is_behind_it(sb):
    """With "Dim behind the scratchpad" set, the animations effect darkens
    the windows behind an open scratchpad, and not the scratchpad's own;
    closing it brings them back."""
    sb.spawn("A", color="#ffffff")
    sb.spawn("C", color="#00ff00")
    sb.invoke("moveToSpecial")
    shots = sb.base / "shots"
    shots.mkdir(exist_ok=True)
    sb.settle(0.5)
    sb.screenshot(shots / "before.png")
    eq(near(pixel(sb, shots / "before.png", 25, 540), (255, 255, 255), 20), True, "A white to begin with")
    sb.invoke("toggleSpecial")
    sb.settle(1.0)
    s = sb.state()
    eq((s["dim"]["amount"], s["dim"]["exempt"]),
       (0.5, [dict(zip("x y width height".split(), sb.geometry("C", s)))]), "the dim asked for, sparing C")
    sb.screenshot(shots / "open.png")
    a = pixel(sb, shots / "open.png", 25, 540)
    eq(near(a, (128, 128, 128), 25), True, "A, beside the scratchpad, at half brightness: %r" % (a,))
    x, y, w, h = sb.geometry("C", s)
    c = pixel(sb, shots / "open.png", x + w // 2, y + h // 2)
    eq(near(c, (0, 255, 0), 20), True, "C, in the scratchpad, not dimmed: %r" % (c,))
    sb.invoke("toggleSpecial")
    sb.settle(1.0)
    eq(sb.state()["dim"], None, "no dim once it is closed")
    sb.screenshot(shots / "closed.png")
    a = pixel(sb, shots / "closed.png", 25, 540)
    eq(near(a, (255, 255, 255), 20), True, "A bright again: %r" % (a,))


def panel_rect(sb):
    """Where the panel is, as KWin has it."""
    got = sb.kwin_js("JSON.stringify(Workspace.stackingOrder.filter(w => w.dock)"
                     ".map(w => [w.frameGeometry.x, w.frameGeometry.y, w.frameGeometry.width, w.frameGeometry.height]))")
    rects = json.loads(got)
    if not rects:
        raise AssertionError("no panel window")
    return tuple(rects[0])


@test(config={"FocusIndicator": 1, "BorderSize": 4})
def panels_are_drawn_over_borders(sb):
    """A panel that lets windows go below it covers their border, as it does
    the windows: the border stops where the panel starts. Set back to an
    ordinary panel, the windows tile above it with their borders whole."""
    height = with_panel(sb)
    if not height:
        raise Skip("needs plasmashell")
    # Plasma's scripting cannot set this mode; its config can, read at start.
    pid = height.shell("print(panels()[0].id)")
    height.shell("panels()[0].floating = false")
    height.restart({"PlasmaViews][Panel %s" % pid: {"panelVisibility": "3"}})
    sb.spawn("A")
    sb.spawn("B")
    sb.wait_for(lambda s: sb.geometry("B", s)[1] + sb.geometry("B", s)[3] > panel_rect(sb)[1],
                "B reaching under the panel")
    sb.settle(1.0)
    px, py, pw, ph = panel_rect(sb)
    x, y, w, h = sb.geometry("B")
    left = x - 2                                     # in B's border, beside it
    eq(overlays_at(sb, left, py + ph // 2), [], "no border over the panel")
    above = overlays_at(sb, left, py - 20)
    eq(len(above), 1, "the border is there above the panel: %r" % (above,))
    eq(above[0][1] + above[0][3], py, "and stops where the panel starts")
    eq(overlays_at(sb, x + w // 2, y + h + 2), [], "no bottom edge over the panel")
    # An ordinary panel again: the windows above it, their borders whole.
    height.restart({"PlasmaViews][Panel %s" % pid: {"panelVisibility": "0"}})
    sb.wait_for(lambda s: sb.geometry("B", s)[1] + sb.geometry("B", s)[3] <= py, "B above the panel")
    sb.settle(1.0)
    x, y, w, h = sb.geometry("B")
    eq(len(overlays_at(sb, x + w // 2, y + h + 2)), 1, "the bottom edge back")
    # Floating, the panel's window runs on past what it draws, into the gap
    # beside the windows; that margin does not cut their borders.
    height.shell("panels()[0].floating = true")
    sb.wait_for(lambda s: panel_rect(sb)[3] > ph, "the floating panel's window grown")
    sb.settle(1.0)
    x, y, w, h = sb.geometry("B")
    py = panel_rect(sb)[1]
    assert py < y + h + 2, "the panel's window reaching into the gap"
    eq(len(overlays_at(sb, x + w // 2, y + h + 2)), 1, "the bottom edge whole beside a floating panel")


def y_range(sb, path, rgb, tol=40):
    """y-extent of everything matching a colour, measured from a screenshot."""
    from PIL import Image
    sb.screenshot(path)
    im = Image.open(path).convert("RGB")
    px = im.load()
    ys = [y for y in range(0, im.height, 4) for x in range(0, im.width, 8)
          if all(abs(px[x, y][i] - rgb[i]) < tol for i in range(3))]
    return (min(ys), max(ys)) if ys else None


@test
def a_panel_change_retiles_at_once(sb):
    """KWin tells scripts nothing when the work area changes, but panels are
    windows and say when they change: the layout follows the work area
    straight away instead of at the next once-a-second check. (Timed from
    the work area itself, which KWin sometimes updates a while after the
    panel.)"""
    height = with_panel(sb)
    if not height:
        raise Skip("needs plasmashell")
    sb.spawn("A")
    sb.spawn("B")
    sb.settle(1.0)
    probe = sb.base / ("probe-%d" % time.time_ns())
    probe.mkdir()
    (probe / "main.qml").write_text("""import QtQuick
import org.kde.kwin
Item {
    property string area: ""
    property string geo: ""
    Timer {
        interval: 5; repeat: true; running: true
        onTriggered: {
            const r = Workspace.clientArea(KWin.MaximizeArea, Workspace.activeScreen, Workspace.currentDesktop);
            const a = String(r.y + r.height);
            if (a !== parent.area) { if (parent.area) console.warn("AREAPROBE", Date.now(), "area", a); parent.area = a; }
            for (const w of Workspace.windows) if (w.caption === "A") {
                const g = String(w.frameGeometry.y + w.frameGeometry.height);
                if (g !== parent.geo) { if (parent.geo) console.warn("AREAPROBE", Date.now(), "window", g); parent.geo = g; }
            }
        }
    }
}
""")
    sb._qdbus("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.loadDeclarativeScript", str(probe / "main.qml"), "areaprobe")
    sb._qdbus("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.start")
    time.sleep(0.5)
    for px in (90, 50, 80, 44):
        height(px)
        time.sleep(2.0)
    events = [l.split("AREAPROBE ", 1)[1].split() for l in sb.log_path.read_text().splitlines() if "AREAPROBE" in l]
    # From each change of the work area's bottom to A's bottom edge sitting
    # in its tile for it (the outer gap above it). KWin moves windows into a
    # work area that shrinks by itself; only the tile counts.
    lags = []
    for i, (t, kind, bottom) in enumerate(events):
        if kind != "area":
            continue
        after = [int(t2) - int(t) for t2, k2, b2 in events[i + 1:] if k2 == "window" and int(b2) == int(bottom) - 10]
        if after:
            lags.append(after[0])
    eq(len(lags) >= 3, True, "the work area changed and A followed, several times: %r" % (events,))
    eq(max(lags) < 120, True, "A followed the work area within 120ms each time: %r ms" % lags)


@test(effect=True, effect_config={"Duration": 3000, "Curve": 4})
def a_panel_change_glides_the_windows(sb):
    """After a panel change every window glides to its new tile quickly and
    together, however long a re-tile is set to take; a window that moves and
    shrinks no longer takes the full re-tile animation."""
    height = with_panel(sb)
    if not height:
        raise Skip("needs plasmashell")
    if not sb.opengl:
        raise Skip("the effect needs OpenGL compositing (no GPU here)")
    shots = sb.base / "shots"
    shots.mkdir(exist_ok=True)
    sb.spawn("A", color="#ff0000")
    sb.spawn("B", color="#0000ff")
    sb.spawn("C", color="#00ff00")          # below B: it moves and shrinks
    sb.settle(3.5)                            # let the opening animations finish
    before = sb.geometry("C")
    # KWin sometimes leaves the work area as it was after a panel grows, until
    # the panel changes again: give it another pixel if nothing moved.
    for px in (90, 91, 92):
        height(px)
        start = time.time()
        while sb.geometry("C") == before and time.time() - start < 2:
            time.sleep(0.02)
        if sb.geometry("C") != before:
            break
    else:
        raise AssertionError("the work area never followed the panel")
    time.sleep(0.6)                           # a fifth of the re-tile animation
    c = sb.geometry("C")
    green = y_range(sb, shots / "glide.png", (0, 255, 0))
    eq(abs(green[0] - c[1]) <= 8 and abs(green[1] - (c[1] + c[3])) <= 8, True,
       "C is drawn at its new tile %r already: %r" % (c, green))


@test
def plasma_shell(sb):
    """A real plasmashell: panel struts respected, shell surfaces left alone,
    overlays hidden from and during Overview."""
    import shutil
    import subprocess
    if not shutil.which("plasmashell"):
        raise Skip("needs plasmashell")
    sb.activity_manager()
    env = shell_env(sb)
    sb.clients.append(subprocess.Popen(["plasmashell", "--no-respawn"], env=env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    time.sleep(10)
    sb.spawn("A")
    sb.invoke("toggleGroup")
    sb.spawn("B")
    s = sb.state()
    eq(sorted(w["caption"] for w in s["windows"].values()), ["A", "B"], "only app windows are managed")
    a = sb.geometry("A", s)
    if not (a[1] + a[3] < 1080 - 30):
        raise AssertionError("A should stop above the panel: %r" % (a,))
    if not sb.opengl:
        print("  (Overview needs OpenGL compositing: its part skipped)")
        return
    sb.invoke("Overview", raw=True, settle=False)
    sb.wait_for(lambda s: s["effectActive"], "overlays hidden during Overview")
    sb.invoke("Overview", raw=True, settle=False)
    sb.wait_for(lambda s: not s["effectActive"], "overlays back after Overview")


def kwin_version():
    """KWin's version as a tuple, e.g. (6, 6, 6); (0,) if it cannot tell."""
    import subprocess
    try:
        out = subprocess.run(["kwin_wayland", "--version"], capture_output=True, text=True).stdout
        return tuple(int(v) for v in re.search(r"(\d+)\.(\d+)\.(\d+)", out).groups())
    except Exception:
        return (0,)


@test
def the_window_menu_can_float_an_app(sb):
    """HyprKwin's entries in the window menu (Alt+F3 > Extensions >
    HyprKwin, added by the small script code/menu.js): "Always float" floats
    the window, as a rule for its app."""
    eq(sb._qdbus("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.isScriptLoaded", "hyprkwin-menu",
                 check=False).strip(), "true", "the menu script is running")
    sb.spawn("A"); sb.spawn("B")
    inp = sb.input()

    def popups():
        got = sb.kwin_js("JSON.stringify(Workspace.stackingOrder.filter(w => w.popupWindow).map(w => "
                         "[w.frameGeometry.x, w.frameGeometry.y, w.frameGeometry.width, w.frameGeometry.height]))")
        return json.loads(got)
    sb.invoke("Window Operations Menu", raw=True, settle=False)
    time.sleep(1.0)
    menu = popups()[-1]
    # Extensions is the row above Close, the last one.
    row = (menu[3] - 16) / 6
    inp.move_to(menu[0] + 90, menu[1] + menu[3] - 8 - row * 1.5); time.sleep(1.0)
    sub = popups()[-1]
    inp.move_to(sub[0] + 30, sub[1] + sub[3] / 2); time.sleep(1.0)
    items = popups()[-1]
    inp.move_to(items[0] + 60, items[1] + 17); time.sleep(0.5)
    inp.click(items[0] + 60, items[1] + 17); time.sleep(2)
    eq(sb.window("B")["tiled"], False, "B floats after Always float")


@test(config={"WindowRuleList": ["float, class:^(org\\.kde\\.kcalc)$"]})
def always_float_this_app_writes_its_rule(sb):
    """The window menu's actions write a rule for the app into the settings
    page's list (through plasmashell): float, then tile in its place, and new
    windows of the app follow it after a restart."""
    if with_panel(sb) is None:
        raise Skip("needs plasmashell")
    sb.spawn("A")
    sb.spawn("B")

    def rules_become(text):
        end = time.time() + 15
        while time.time() < end and read_rules_of(sb) != text:
            time.sleep(0.3)
        eq(read_rules_of(sb), text, "the rules")
    sb.invoke("ruleFloatApp")
    eq(sb.window("B")["tiled"], False, "B floats at once")
    rules_become(r"float\, class:^(org\\.kde\\.kcalc)$,float\, class:^(hyprkwin\\.test)$")
    sb.invoke("ruleTileApp")
    eq(sb.window("B")["tiled"], True, "and tiles again")
    rules_become(r"float\, class:^(org\\.kde\\.kcalc)$,tile\, class:^(hyprkwin\\.test)$")
    sb.invoke("ruleFloatApp")
    rules_become(r"float\, class:^(org\\.kde\\.kcalc)$,float\, class:^(hyprkwin\\.test)$")
    sb.restart()
    sb.spawn("C")
    eq(sb.window("C")["tiled"], False, "a new window of the app floats after a restart")


def stage_previews(sb, s=None):
    """The stage strip as [(caption, (x, y, width, height))], top first."""
    s = s or sb.state()
    out = []
    for strip in s.get("stagePreviews", []):
        for wid, r in zip(strip["ids"], strip["rects"]):
            out.append((s["windows"][wid]["caption"], tuple(r)))
    return out


@test(config={"DefaultLayout": 4, "StageWidth": 220})
def stage_layout_previews_the_other_windows(sb):
    """After macOS's Stage Manager: the focused window on the stage, beside a
    strip of previews of the rest, which has room of its own. The rest wait
    off screen; clicking a preview brings that window onto the stage, and the
    one leaving it goes to the top of the strip."""
    sb.spawn("A")
    eq(sb.geometry("A"), FULL, "one window: no strip, the whole area")
    sb.spawn("B")
    sb.spawn("C")
    s = sb.state()
    # gaps_out 10, the strip 220, gaps_in 5 beside it.
    eq(sb.geometry("C", s), (235, 10, 1675, 1060), "C, focused, on the stage beside the strip")
    eq([sb.geometry(t, s)[0] > 1920 for t in "AB"], [True, True], "A and B wait off screen")
    previews = stage_previews(sb, s)
    eq([c for c, _ in previews], ["B", "A"], "previews, the last one replaced first")
    eq(all(10 <= r[0] and r[0] + r[2] <= 230 for _, r in previews), True, "inside the strip: %r" % (previews,))
    x, y, w, h = previews[1][1]
    sb.input().click(x + w // 2, y + h // 2)        # A's preview
    sb.settle(0.6)
    s = sb.state()
    eq(s["windows"][s["active"]]["caption"], "A", "clicking A's preview focuses it")
    eq(sb.geometry("A", s), (235, 10, 1675, 1060), "and brings it onto the stage")
    eq(sb.geometry("C", s)[0] > 1920, True, "C waits off screen now")
    eq([c for c, _ in stage_previews(sb, s)], ["C", "B"], "at the top of the strip")
    sb.invoke("cycleNext")
    s = sb.state()
    eq(s["windows"][s["active"]]["caption"], "B", "cycling brings the next one on")
    sb.wait_for(lambda s: sb.geometry("B", s) == (235, 10, 1675, 1060), "B onto the stage once its card lands")
    sb.invoke("layoutDwindle")
    s = sb.state()
    eq(stage_previews(sb, s), [], "another layout has no strip")
    eq(all(sb.geometry(t, s)[0] < 1920 for t in "ABC"), True, "and every window back on screen")


@test(config={"DefaultLayout": 4, "StageWidth": 260, "StageSide": 1})
def stage_previews_are_live(sb):
    """The previews are the windows themselves, live, though they wait off
    screen; on the right, with StageSide."""
    sb.spawn("A", color="#ff0000")
    sb.spawn("B", color="#0000ff", extra=("--blink", "#00ff00"))
    sb.spawn("C", color="#ffff00")
    s = sb.state()
    eq(sb.geometry("C", s), (10, 10, 1635, 1060), "the stage on the left, the strip on the right")
    previews = dict(stage_previews(sb, s))
    x, y, w, h = previews["B"]
    shots = sb.base / "shots"
    shots.mkdir(exist_ok=True)
    seen = []
    for i in range(5):
        path = shots / ("b%d.png" % i)
        sb.screenshot(path)
        seen.append(pixel(sb, path, x + w // 2, y + h // 2))
        time.sleep(0.45)
    blue = any(c[2] > 150 and c[0] < 80 and c[1] < 80 for c in seen)
    green = any(c[1] > 150 and c[0] < 80 and c[2] < 80 for c in seen)
    eq((blue, green), (True, True), "B's preview follows it as it changes: %r" % (seen,))
    rx, ry, rw, rh = previews["A"]
    a = pixel(sb, shots / "b0.png", rx + rw // 2, ry + rh // 2)
    eq(a[0] > 150 and a[1] < 80 and a[2] < 80, True, "A's preview shows A: %r" % (a,))


@test(config={"WindowRuleList": ["float, title:^Shot$"]})
def floating_windows_stay_in_front_of_tiled_ones(sb):
    """A floating window (a small dialog, say) would otherwise sink behind a
    tiled window as soon as that has the focus, hidden behind it."""
    def stacking():
        return sb.kwin_js("Workspace.stackingOrder.filter(w => w.caption !== 'HyprKwin overlay')"
                          ".map(w => w.caption).join(',')").split(",")
    sb.spawn("A")
    sb.spawn("B")
    sb.spawn("Shot")
    sb.invoke("focusLeft")                      # a tiled window takes the focus
    s = sb.state()
    focused = s["windows"][s["active"]]["caption"]
    eq(focused in ("A", "B"), True, "a tiled window is focused: %r" % (focused,))
    sb.settle(0.5)
    order = stacking()
    eq(order.index("Shot") > order.index("A") and order.index("Shot") > order.index("B"), True,
       "in front of the tiled windows: %r" % (order,))
    eq(sb.state()["windows"][s["active"]]["caption"], focused, "which keep the focus")


@test(config={"DefaultLayout": 4, "WindowRuleList": ["float, title:^Shot$"]})
def floating_windows_stay_in_front_of_the_stage(sb):
    """A floating window would otherwise sink behind the stage window as soon
    as that has the focus, with nothing on screen leading back to it."""
    def stacking():
        return sb.kwin_js("Workspace.stackingOrder.filter(w => w.caption !== 'HyprKwin overlay')"
                          ".map(w => w.caption).join(',')").split(",")
    sb.spawn("A")
    sb.spawn("Shot")
    order = stacking()
    eq(order.index("Shot") > order.index("A"), True, "in front of a lone stage window: %r" % (order,))
    sb.spawn("B")
    sb.spawn("C")
    sb.invoke("cyclePrevious")                  # another window takes the stage, focused
    s = sb.state()
    stage = s["windows"][s["active"]]["caption"]
    sb.settle(0.5)
    order = stacking()
    eq(order.index("Shot") > order.index(stage), True, "still in front of %s: %r" % (stage, order))
    eq(sb.state()["windows"][s["active"]]["caption"], stage, "which keeps the focus")


def overlays_at(sb, x, y):
    """HyprKwin's overlay windows over a point: [(x, y, width, height)]."""
    got = sb.kwin_js("JSON.stringify(Workspace.stackingOrder.filter(w => w.caption === 'HyprKwin overlay' && !w.hidden"
                     " && w.frameGeometry.x <= %d && %d < w.frameGeometry.x + w.frameGeometry.width"
                     " && w.frameGeometry.y <= %d && %d < w.frameGeometry.y + w.frameGeometry.height)"
                     ".map(w => [w.frameGeometry.x, w.frameGeometry.y, w.frameGeometry.width, w.frameGeometry.height]))"
                     % (x, x, y, y))
    return json.loads(got)


@test(config={"DefaultLayout": 4})
def stage_switch_flies_the_windows_across(sb):
    """The strip between previews is the desktop's. Switching, the new
    window's card grows out of its preview while the old one's shrinks into
    the strip. The window leaving goes as soon as its card covers it; the one
    arriving waits until the cards land.
    Slowed down (Plasma's animation speed) so the middle can be seen."""
    (sb.base / "config" / "kdeglobals").write_text("[KDE]\nAnimationDurationFactor=8\n")
    sb.restart()
    sb.spawn("A")
    sb.spawn("B")
    sb.spawn("C")
    previews = dict(stage_previews(sb))
    eq(overlays_at(sb, 100, 100), [], "nothing over the strip above the previews")
    x, y, w, h = previews["A"]
    eq(len(overlays_at(sb, x + w // 2, y + h // 2)), 1, "but the preview itself is there to click")
    sb.input().click(x + w // 2, y + h // 2)
    time.sleep(0.6)
    s = sb.state()
    eq(s["windows"][s["active"]]["caption"], "A", "A has the focus at once")
    eq(sb.geometry("C", s)[0] > 1920, True, "C gone from behind its card: %r" % (sb.geometry("C", s),))
    eq(sb.geometry("A", s)[0] > 1920, True, "A out of sight until its card lands: %r" % (sb.geometry("A", s),))
    eq(any(r[2] > 1000 for r in overlays_at(sb, 960, 540)), True, "the transition is over the stage")
    sb.wait_for(lambda s: sb.geometry("A", s)[:2] == (235, 10), "A on the stage once the cards land", timeout=8)
    s = sb.state()
    eq(sb.geometry("C", s)[0] > 1920, True, "and C waits off screen")
    eq([c for c, _ in stage_previews(sb, s)], ["C", "B"], "at the top of the strip")
    end = time.time() + 6                       # KWin fades it out, slowly here
    while time.time() < end and overlays_at(sb, 960, 540):
        time.sleep(0.3)
    eq(overlays_at(sb, 960, 540), [], "the transition has gone")


@test(config={"DefaultLayout": 4}, effect=True, effect_config={"Duration": 2000, "Curve": 4})
def stage_new_windows_open_on_the_stage(sb):
    """A window opening onto the stage appears there, not animated in from
    where KWin first put it, across the strip. Closing the stage window from
    the keyboard gives the focus to the one taking the stage: the top of the
    strip."""
    sb.spawn("A", color="#ff0000")
    sb.spawn("B", color="#00ff00")
    shots = sb.base / "shots"
    shots.mkdir(exist_ok=True)
    sb.spawn("C", color="#0000ff", wait=False)
    seen = []
    for i in range(12):
        path = shots / ("open%d.png" % i)
        sb.screenshot(path)
        seen.append(pixel(sb, path, 60, 60))       # the strip, above its previews
        time.sleep(0.1)
    eq([c for c in seen if c[2] > 150 and c[0] < 80], [], "C never drawn over the strip: %r" % (seen,))
    sb.settle(2.5)
    s = sb.state()
    eq(s["windows"][s["active"]]["caption"], "C", "C has the focus")
    eq([c for c, _ in stage_previews(sb, s)], ["B", "A"], "B tops the strip")
    sb.invoke("close")
    sb.wait_for(lambda s: s["active"] and s["windows"].get(s["active"], {}).get("caption") == "B", "B focused after C closes")
    sb.wait_for(lambda s: sb.geometry("B", s)[:2] == (235, 10), "and on the stage")


def stage_sets(sb, s=None):
    """Each stage preview's windows, by caption, top first."""
    s = s or sb.state()
    out = []
    for strip in s.get("stagePreviews", []):
        for ids in strip["sets"]:
            out.append([s["windows"][i]["caption"] for i in ids])
    return out


@test(config={"DefaultLayout": 4})
def stage_sets_share_the_stage(sb):
    """A preview dragged onto the stage joins the window there: they share
    it, split as dwindle splits. Choosing another preview, the set waits in
    the strip as one preview; clicking it brings both back. A window can be
    taken out of its set again."""
    sb.spawn("A")
    sb.spawn("B")
    sb.spawn("C")                                  # C on the stage; B, A waiting
    x, y, w, h = dict(stage_previews(sb))["B"]
    sb.input().drag((x + w // 2, y + h // 2), (1000, 540))
    sb.settle(1.0)
    s = sb.state()
    eq(sorted(sb.geometry(t, s)[2] for t in "BC"), [830, 835], "B and C share the stage, half each (less the gaps)")
    eq(sorted(sb.geometry(t, s)[0] for t in "BC"), [235, 1075], "side by side")
    eq(stage_sets(sb, s), [["A"]], "A waits alone")
    x, y, w, h = dict(stage_previews(sb, s))["A"]
    sb.input().click(x + w // 2, y + h // 2)
    sb.settle(1.0)
    s = sb.state()
    eq(sb.geometry("A", s)[:3], (235, 10, 1675), "A takes the whole stage")
    sets = stage_sets(sb, s)
    eq((len(sets), sorted(sets[0])), (1, ["B", "C"]), "B and C wait as one preview: %r" % (sets,))
    eq(sorted(sb.geometry(t, s)[2:] for t in "BC"), [(830, 1060), (835, 1060)],
       "each waiting at its size on the stage, so coming back resizes nothing")
    x, y, w, h = stage_previews(sb, s)[0][1]
    sb.input().click(x + w // 2, y + h // 2)
    sb.settle(1.0)
    s = sb.state()
    eq(sorted(sb.geometry(t, s)[0] for t in "BC"), [235, 1075], "and come back together")
    eq(sb.geometry("A", s)[0] > 1920, True, "A waits")
    focused = s["windows"][s["active"]]["caption"]
    sb.invoke("stageLeave")
    s = sb.state()
    eq(sb.geometry(focused, s)[:3], (235, 10, 1675), "%s out of the set, alone on the stage" % focused)
    eq(len(stage_sets(sb, s)), 2, "the other waits by itself")


@test(config={"DefaultLayout": 4})
def stage_sets_come_apart(sb):
    """A window sharing the stage, dragged onto the strip, leaves its set and
    waits there; the other keeps the stage. A set's preview, right-clicked,
    separates its windows; a single window's closes it."""
    sb.spawn("A")
    sb.spawn("B")
    sb.spawn("C")
    x, y, w, h = dict(stage_previews(sb))["B"]
    sb.input().drag((x + w // 2, y + h // 2), (1000, 540))
    sb.settle(1.0)
    s = sb.state()
    left = min("BC", key=lambda t: sb.geometry(t, s)[0])
    other = "B" if left == "C" else "C"
    sb.input().drag((500, 540), (110, 100), modifiers=("meta",))   # the left one, onto the strip
    sb.settle(1.0)
    s = sb.state()
    eq(sb.geometry(other, s)[:3], (235, 10, 1675), "%s keeps the stage, alone" % other)
    eq(s["windows"][s["active"]]["caption"], other, "and has the focus")
    eq(sorted(c for c, in stage_sets(sb, s)), sorted([left, "A"]), "%s waits on its own" % left)
    # Together again, then apart from the preview.
    x, y, w, h = dict(stage_previews(sb, s))[left]
    sb.input().drag((x + w // 2, y + h // 2), (1000, 540))
    sb.settle(1.0)
    x, y, w, h = dict(stage_previews(sb))["A"]
    sb.input().click(x + w // 2, y + h // 2)
    sb.settle(1.0)
    eq([len(m) for m in stage_sets(sb)], [2], "B and C wait as one preview")
    x, y, w, h = stage_previews(sb)[0][1]
    sb.input().click(x + w // 2, y + h // 2, BTN_RIGHT)    # a right-click separates them
    sb.settle(1.0)
    eq(sorted(m for m, in stage_sets(sb)), ["B", "C"], "each waits on its own again")
    # A window's own preview, right-clicked: the window closes.
    x, y, w, h = dict(stage_previews(sb))["B"]
    sb.input().click(x + w // 2, y + h // 2, BTN_RIGHT)
    sb.wait_for(lambda s: "B" not in [v["caption"] for v in s["windows"].values()], "B closed")
    eq(sorted(m for m, in stage_sets(sb)), ["C"], "C still waits")

@test(config={"DefaultLayout": 4, "StageKeepOrder": "true"})
def stage_strip_scrolls_when_full(sb):
    """More windows waiting than the strip has room for: the wheel over a
    preview scrolls it by whole previews. With its order kept, choosing one leaves
    it there, the window that left in its place; a new window takes it back
    to the top, where the one it replaced waits."""
    for i in range(10):
        sb.spawn("W%d" % i)
    s = sb.state()
    strip = s["stagePreviews"][0]
    eq((strip["total"], strip["first"]), (9, 0), "nine waiting")
    shown = [c for c, _ in stage_previews(sb, s)]
    eq(len(shown) < 9, True, "not all fit: %r" % (shown,))
    eq(shown[0], "W8", "the most recent at the top")
    x, y, w, h = stage_previews(sb, s)[0][1]
    for _ in range(2):                              # two notches, as a hand turns it
        sb.input().scroll(x + w // 2, y + h // 2, 1, 1 if kwin_version() >= (6, 8) else 8)
        sb.settle(0.5)
    s = sb.state()
    eq(s["stagePreviews"][0]["first"], 2, "two previews down")
    later = [c for c, _ in stage_previews(sb, s)]
    eq(later[0], shown[2], "the third now at the top")
    eq(later[-1], "W0", "and the last one in view")
    x, y, w, h = stage_previews(sb, s)[-1][1]
    sb.input().click(x + w // 2, y + h // 2)        # the oldest onto the stage
    sb.settle(1.0)
    s = sb.state()
    eq(s["windows"][s["active"]]["caption"], "W0", "W0 on the stage")
    eq((s["stagePreviews"][0]["first"], stage_previews(sb, s)[-1][0]), (2, "W9"),
       "the strip where it was, the window that left in W0's place")
    x, y, w, h = stage_previews(sb, s)[0][1]
    sb.input().scroll(x + w // 2, y + h // 2, -1, 1 if kwin_version() >= (6, 8) else 8)
    sb.settle(0.5)
    eq(sb.state()["stagePreviews"][0]["first"], 1, "and the wheel still scrolls it")
    sb.spawn("New")
    sb.settle(1.0)
    s = sb.state()
    eq((s["stagePreviews"][0]["first"], stage_previews(sb, s)[0][0]), (0, "W0"),
       "a new window: back at the top, where the one it replaced waits")


@test(config={"DefaultLayout": 4, "StageKeepOrder": "true"})
def stage_strip_scrolls_to_the_window_that_left(sb):
    """A window out of view in the strip, focused without its preview (from
    the task manager, say): the strip scrolls down to its place, where the
    window that left now waits."""
    for i in range(10):
        sb.spawn("W%d" % i)
    s = sb.state()
    eq(s["stagePreviews"][0]["first"], 0, "at the top")
    eq("W0" in [c for c, _ in stage_previews(sb, s)], False, "W0 out of view")
    on_window(sb, "W0", "(Workspace.activeWindow = w).caption")
    sb.settle(1.0)
    s = sb.state()
    eq(active_caption(sb, s), "W0", "W0 on the stage")
    eq((s["stagePreviews"][0]["first"], stage_previews(sb, s)[-1][0]), (2, "W9"), "W9 in view, in W0's place")


@test(config={"DefaultLayout": 4})
def stage_strip_puts_the_last_used_first(sb):
    """By default the window that left tops the strip, which goes back
    there."""
    for i in range(10):
        sb.spawn("W%d" % i)
    x, y, w, h = stage_previews(sb)[0][1]
    for _ in range(2):
        sb.input().scroll(x + w // 2, y + h // 2, 1, 1 if kwin_version() >= (6, 8) else 8)
        sb.settle(0.5)
    s = sb.state()
    eq(s["stagePreviews"][0]["first"], 2, "scrolled down")
    x, y, w, h = stage_previews(sb, s)[-1][1]
    sb.input().click(x + w // 2, y + h // 2)
    sb.settle(1.0)
    s = sb.state()
    eq((s["stagePreviews"][0]["first"], stage_previews(sb, s)[0][0]), (0, "W9"), "W9 on top, and in view")


@test(config={"DefaultLayout": 4, "StageKeepOrder": "true"})
def stage_switch_is_animated_from_a_scrolled_strip(sb):
    """The card of the window leaving needs a place in view to land."""
    (sb.base / "config" / "kdeglobals").write_text("[KDE]\nAnimationDurationFactor=8\n")
    sb.restart()
    for i in range(10):
        sb.spawn("W%d" % i)
    sb.settle(1.0)
    x, y, w, h = stage_previews(sb)[0][1]
    for _ in range(2):
        sb.input().scroll(x + w // 2, y + h // 2, 1, 1 if kwin_version() >= (6, 8) else 8)
        sb.settle(0.5)
    eq(overlays_at(sb, 960, 540), [], "nothing over the stage yet")
    s = sb.state()
    caption, (x, y, w, h) = stage_previews(sb, s)[-1]
    eq(caption, "W0", "scrolled to the last")
    sb.input().click(x + w // 2, y + h // 2)
    time.sleep(0.6)
    eq(any(r[2] > 1000 for r in overlays_at(sb, 960, 540)), True, "the transition is over the stage")


@test(outputs=2, config={"DefaultLayout": 4, "StageKeepOrder": "true"})
def stage_strips_scroll_on_their_own_monitor(sb):
    """A stage on each monitor: choosing far down one strip keeps it there,
    and leaves the other alone."""
    for i in range(10):
        sb.spawn("L%d" % i)
    sb.invoke("focusNextMonitor")
    sb.spawn("R0")
    sb.spawn("R1")
    sb.invoke("focusNextMonitor")

    def strip(s):
        return [p for p in s["stagePreviews"] if p["total"] == 9][0]

    def previews(s):
        p = strip(s)
        return [(s["windows"][i]["caption"], r) for i, r in zip(p["ids"], p["rects"])]

    s = sb.state()
    eq(len(s["stagePreviews"]), 2, "a strip on each monitor")
    x, y, w, h = previews(s)[0][1]
    for _ in range(2):
        sb.input().scroll(x + w // 2, y + h // 2, 1, 1 if kwin_version() >= (6, 8) else 8)
        sb.settle(0.5)
    s = sb.state()
    caption, (x, y, w, h) = previews(s)[-1]
    eq(caption, "L0", "scrolled to the last")
    leaving = active_caption(sb, s)

    def other(s):
        return [(p["ids"], p["first"]) for p in s["stagePreviews"] if p["total"] != 9]

    before = other(s)
    sb.input().click(x + w // 2, y + h // 2)
    sb.settle(1.0)
    s = sb.state()
    eq((strip(s)["first"], previews(s)[-1][0]), (2, leaving), "the strip where it was, the window that left in L0's place")
    eq(active_caption(sb, s), "L0", "L0 on the stage")
    eq(sb.geometry(leaving, s)[0] > 3840, True, "the window that left past the last monitor")
    eq(other(s), before, "the other monitor's strip as it was")


@test(config={"DefaultLayout": 4, "StageSide": 1, "StageWidth": 260})
def stage_previews_give_way_to_menus(sb):
    """A menu or Plasma popup in front of the strip (the app launcher, in a
    corner) is not painted over: the previews it reaches step aside."""
    sb.spawn("A")
    sb.spawn("B")
    sb.spawn("C", extra=["--menu"])
    s = sb.state()
    shown = s["stagePreviews"][0]["shown"]
    eq(len(shown), 2, "both previews up")
    x, y, w, h = stage_previews(sb, s)[0][1]
    fi = sb.input()
    fi.click(1600, y + 10, BTN_RIGHT)            # in C, by the strip: the menu runs on over it
    sb.settle(1.0)
    s = sb.state()
    eq(len(s["popups"]), 1, "menu is open")
    eq(len(s["stagePreviews"][0]["shown"]) < 2, True, "the preview under it stepped aside")
    fi.combo("escape")
    sb.wait_for(lambda s: not s["popups"], "menu closed")
    sb.settle(0.5)
    eq(len(sb.state()["stagePreviews"][0]["shown"]), 2, "and is back once it closes")


def main():
    words = [w for w in sys.argv[1:] if not w.startswith("-")]
    selected = [t for t in TESTS if not words or any(w in t.__name__ for w in words)]
    failed, skipped = [], []
    # Plasma's own per-screen desktops arrived in 6.7; before that HyprKwin
    # emulates them, which every other test covers.
    per_screen = kwin_version() >= (6, 7)
    print("KWin %s" % ".".join(map(str, kwin_version())))
    if os.environ.get("HK_NATIVE") == "1" and not per_screen:
        sys.exit("HK_NATIVE=1 needs KWin 6.7 or later")
    for t in selected:
        opts = t.opts
        if opts.get("native_desktops") and not per_screen:
            skipped.append(t.__name__)
            print("SKIP %-32s needs KWin 6.7's per-screen desktops" % t.__name__)
            continue
        start = time.time()
        try:
            packages = old_packages(opts["from_tag"]) if opts.get("from_tag") else (None, None)
            sandbox = Sandbox(package=packages[0], effect_package=packages[1],outputs=opts.get("outputs", 1), config=opts.get("config"),
                              effect=opts.get("effect", False), effect_config=opts.get("effect_config"),
                              xwayland=opts.get("xwayland", False),
                              native_desktops=opts.get("native_desktops", False),
                              activities=opts.get("activities", 0), keyboard=opts.get("keyboard"),
                              kwinrc=opts.get("kwinrc"), install_effect=opts.get("install_effect", True))
            with sandbox as sb:
                try:
                    if opts.get("effect") and not sb.opengl:
                        raise Skip("the effect needs OpenGL compositing (no GPU here)")
                    t(sb)
                    errs = [e for e in sb.errors() if "bluez" not in e]
                    if errs:
                        raise AssertionError("script errors:\n  " + "\n  ".join(errs[:10]))
                except Skip:
                    raise
                except Exception:
                    shot = sb.base.parent / ("hyprkwin-fail-%s.png" % t.__name__)
                    try:
                        sb.screenshot(shot)
                    except Exception:
                        pass
                    log = sb.base.parent / ("hyprkwin-fail-%s.log" % t.__name__)
                    log.write_text(sb.log_path.read_text(errors="replace"))
                    raise
            # KWin must survive shutdown: a script that crashes it here would
            # crash a real logout too.
            if sandbox.crashed():
                raise AssertionError("KWin crashed (KCrash in %s)" % sandbox.log_path)
            print("PASS %-32s %.1fs" % (t.__name__, time.time() - start))
        except Skip as e:
            skipped.append(t.__name__)
            print("SKIP %-32s %s" % (t.__name__, e))
        except Exception as e:
            failed.append(t.__name__)
            print("FAIL %-32s %s" % (t.__name__, e))
            if "-v" in sys.argv or len(selected) == 1:
                traceback.print_exc()
    print("\n%d passed, %d failed" % (len(selected) - len(failed) - len(skipped), len(failed))
          + (", %d skipped" % len(skipped) if skipped else ""))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
