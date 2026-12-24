// The stage layout's switch, after macOS's Stage Manager: windows coming
// onto the stage grow out of their previews (or from where a preview was
// dropped), and those leaving shrink into their places in the strip. Each is
// a live thumbnail (StageCard) flying across an overlay over the workspace
// for the length of Plasma's animations; the windows themselves stay where
// they were underneath until the cards land.
import QtQuick
import QtQuick.Window
import org.kde.kirigami as Kirigami

Window {
    id: win

    // {id (the space), x, y, width, height, side, landing: [preview ids],
    //  cards: [{id, window, icon, from, to, arriving}]}, from and to being
    // {x, y, width, height} on the screen.
    property var transition: null
    property bool overlaysHidden: false
    signal finished(string space)

    // About Stage Manager's pace: 550 ms at Plasma's default animation speed
    // (longDuration is 200 ms there, and follows the speed setting).
    readonly property int duration: Math.round(Kirigami.Units.longDuration * 2.75)
    readonly property bool onLeft: !transition || transition.side !== "right"
    // 0 to 1, eased: where every card is between its from and its to.
    property real progress: 0

    title: "HyprKwin overlay"
    flags: Qt.X11BypassWindowManagerHint | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus
    color: "transparent"

    // Shown once and kept, parked out of sight between switches: showing a
    // window brings KWin's open animation with it, and a card must not fade
    // in. Moved into place for a switch, it is never animated.
    readonly property int parked: -32000
    x: parked
    y: parked
    width: 1
    height: 1

    function hideAll() {
        anim.stop();
        parkTimer.stop();
        hide();
    }
    function park() {
        x = parked;
        y = parked;
        width = 1;
        height = 1;
    }
    onOverlaysHiddenChanged: {
        if (overlaysHidden) hideAll();
        else { park(); show(); }
    }
    Component.onCompleted: if (!overlaysHidden) show()
    Component.onDestruction: hide()

    function play(t) {
        anim.stop();
        parkTimer.stop();
        progress = 0;
        transition = t;
        if (!t || overlaysHidden || duration <= 0) {
            done();
            return;
        }
        x = t.x;
        y = t.y;
        width = Math.max(1, t.width);
        height = Math.max(1, t.height);
        if (!visible) show();
        anim.restart();
    }

    // The cards stay a moment after the windows take their places: a window
    // moved onto the stage takes a frame or two to show.
    function done() {
        const space = transition ? transition.id : "";
        finished(space);
        parkTimer.restart();
    }

    Timer {
        id: parkTimer
        interval: 60
        onTriggered: {
            win.park();
            win.transition = null;
        }
    }

    function lerp(a, b) {
        return a + (b - a) * progress;
    }

    Repeater {
        model: win.transition ? win.transition.cards : []

        // As in Stage Manager, the arriving card passes behind the leaving one,
        // swings out past the stage's middle and comes forward; the leaving one
        // shrinks early, out of its way.
        delegate: StageCard {
            id: flying
            required property var modelData
            readonly property real p: win.progress
            readonly property bool arriving: modelData.arriving
            readonly property var f: modelData.from
            readonly property var t: modelData.to
            // Size: late for the arriving card, early for the leaving one.
            readonly property real sp: arriving ? p * p : 1 - (1 - p) * (1 - p)
            readonly property real cw: Math.max(1, f.width + (t.width - f.width) * sp)
            readonly property real ch: Math.max(1, f.height + (t.height - f.height) * sp)
            // Path of its centre: a curve whose control point lies past the
            // stage's middle, so the card overshoots it and comes back.
            readonly property real fx: f.x + f.width / 2
            readonly property real fy: f.y + f.height / 2
            readonly property real tx: t.x + t.width / 2
            readonly property real ty: t.y + t.height / 2
            readonly property real swing: arriving ? (win.onLeft ? 1 : -1) * 0.4 * t.width : 0
            readonly property real q: 1 - p
            readonly property real cx: q * q * fx + 2 * q * p * (tx + swing) + p * p * tx
            readonly property real cy: fy + (ty - fy) * p

            z: arriving ? (p < 0.5 ? -1 : 1) : 0
            animateTilt: false
            x: cx - cw / 2 - win.x
            y: cy - ch / 2 - win.y
            width: cw
            height: ch
            tilt: arriving ? 1 - p : p
            // Not sharpened: the size changes every frame, and the layers, up to
            // several times the stage's size, would be redrawn each time and stutter.
            quality: 1
            // The strip's horizon, so a card leaves and lands at its preview's angle.
            vanishY: win.transition && win.transition.horizon !== undefined
                     ? win.transition.horizon - (cy - ch / 2) : NaN
            window: modelData.window
            icon: modelData.icon
            onLeft: win.onLeft
        }
    }

    // Eased at both ends, so the swing has time to read.
    NumberAnimation {
        id: anim
        target: win
        property: "progress"
        from: 0
        to: 1
        duration: win.duration
        easing.type: Easing.InOutCubic
        onFinished: win.done()
    }
}
