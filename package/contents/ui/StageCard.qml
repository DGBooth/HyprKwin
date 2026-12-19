// A window's card in the stage layout: its live thumbnail, framed, with its
// app's icon, turned towards the stage by `tilt` (0 flat, as on the stage,
// to 1, as in the strip). The strip's previews and the transition between
// stage and strip both draw these, so a window looks the same in each.
import QtQuick
import org.kde.kirigami as Kirigami
import org.kde.kwin as KWin

Item {
    id: card

    property var window: null
    property var icon: ""
    property bool onLeft: true
    property real tilt: 1
    property bool highlighted: false
    property color accent: Kirigami.Theme.highlightColor
    // Animate tilt changes here (a hover); a transition drives it itself.
    property bool animateTilt: true
    // A set's preview draws one row of icons for all its windows instead.
    property bool showIcon: true

    Behavior on tilt {
        enabled: card.animateTilt
        NumberAnimation { duration: Kirigami.Units.shortDuration; easing.type: Easing.OutCubic }
    }
    scale: 1
    Behavior on scale { NumberAnimation { duration: Kirigami.Units.shortDuration; easing.type: Easing.OutCubic } }

    // Turned about its upright axis so it faces the stage, its outer edge
    // nearest. Built as a matrix (a rotation seen in perspective from
    // `distance` away, depth flattened as Qt's own does), as Rotation's own
    // perspective needs a newer Qt than Plasma 6.6 has.
    // Mirrored by the engine's stageTilt and stageDistance: keep in sync.
    readonly property real angle: tilt * (onLeft ? 30 : -30)
    readonly property real distance: 420
    // Height, in the card's coordinates, its edges recede towards: the strip
    // passes its middle so all cards share one perspective. NaN: own centre.
    property real vanishY: NaN
    // PreviewQuality. KWin hands the thumbnail over at the window's full size;
    // shrunk in one step and then turned, it shimmers. Above 1 it is mipmapped
    // flat to 2 * quality times the card's size, then shrunk to 2x and turned
    // without mipmaps: chosen for the most foreshortened side, they would blur
    // the whole card.
    property int quality: 3
    // The thumbnail and its frame tilt; the app's icon, below, stays upright.
    Item {
        id: face
        anchors.fill: parent

        transform: Matrix4x4 {
            matrix: {
                const a = card.angle * Math.PI / 180;
                const c = Math.cos(a), k = Math.sin(a) / card.distance;
                const ox = card.onLeft ? 0 : card.width;
                const oy = isNaN(card.vanishY) ? card.height / 2 : card.vanishY;
                // Translate the outer edge to the origin, rotate and project,
                // and translate back.
                return Qt.matrix4x4(c + ox * k, 0, 0, -c * ox + ox * (1 - k * ox),
                                    oy * k,     1, 0, -oy + oy * (1 - k * ox),
                                    0,          0, 1, 0,
                                    k,          0, 0, 1 - k * ox);
            }
        }

        // A soft shadow behind it.
        Rectangle {
            anchors.fill: parent
            anchors.margins: -3
            radius: 10
            color: Qt.rgba(0, 0, 0, 0.28 * card.tilt)
        }

        // The thumbnail keeps the window's own shape, which a card in flight
        // may not quite have: nothing is drawn around it.
        Item {
            anchors.fill: parent
            clip: true
            layer.enabled: card.quality > 1
            layer.smooth: true
            layer.textureSize: Qt.size(Math.max(1, Math.ceil(width * 2)), Math.max(1, Math.ceil(height * 2)))

            Item {
                anchors.fill: parent
                layer.enabled: card.quality > 1
                layer.mipmap: true
                layer.smooth: true
                layer.textureSize: Qt.size(Math.max(1, Math.ceil(width * 2 * card.quality)),
                                           Math.max(1, Math.ceil(height * 2 * card.quality)))

                KWin.WindowThumbnail {
                    anchors.fill: parent
                    client: card.window
                }
            }
        }

        // Muted in the strip, full colour when hovered, as in Stage Manager. Tied
        // to the tilt, so a card flying onto the stage clears as it lands.
        Rectangle {
            anchors.fill: parent
            color: "black"
            opacity: card.highlighted ? 0 : 0.22 * card.tilt
            Behavior on opacity {
                enabled: card.animateTilt
                NumberAnimation { duration: Kirigami.Units.shortDuration; easing.type: Easing.OutCubic }
            }
        }

        Rectangle {
            anchors.fill: parent
            radius: 8
            color: "transparent"
            border.width: 1
            border.color: Qt.rgba(1, 1, 1, 0.22 * card.tilt)
        }
    }

    // The app's icon on the corner nearest the screen edge, upright. That
    // edge is what the card turns about, so it stays on the corner.
    Kirigami.Icon {
        visible: card.showIcon
        source: card.icon || ""
        fallback: "application-x-executable"
        width: 30
        height: 30
        opacity: card.tilt
        x: card.onLeft ? -8 : card.width - width + 8
        y: card.height - height + 8
    }
}
