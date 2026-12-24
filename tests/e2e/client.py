#!/usr/bin/env python3
"""Tiny Wayland test client: a coloured window with a given title and app id."""
import argparse
import random
import sys

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QGuiApplication, QPainter
from PySide6.QtWidgets import QApplication, QDialog, QMenu, QWidget


class Canvas(QWidget):
    def __init__(self, title, color=None, menu=False):
        super().__init__()
        self.color = QColor(color) if color else QColor.fromHsvF(random.random(), 0.5, 0.8)
        self.setWindowTitle(title)
        self.menu = None
        if menu:
            # Wayland only lets a window open a popup once it has had input,
            # so this waits for a real right-click.
            self.menu = QMenu(self)
            for i in range(10):
                self.menu.addAction("Item %d" % i)

    def contextMenuEvent(self, event):
        if self.menu:
            self.menu.popup(event.globalPos())

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), self.color)
        p.setPen(Qt.black)
        f = p.font()
        f.setPixelSize(28)
        p.setFont(f)
        p.drawText(self.rect(), Qt.AlignCenter, self.windowTitle())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--title", default="client")
    ap.add_argument("--app-id", default="hyprkwin.test")
    ap.add_argument("--size", default="400x300")
    ap.add_argument("--fixed", action="store_true", help="fixed size (min == max)")
    ap.add_argument("--maximize-after", type=int, help="maximize itself this many ms after opening")
    ap.add_argument("--dialog", action="store_true", help="open a transient dialog too")
    ap.add_argument("--color", help="fill colour, e.g. #ff0000 (default: random)")
    ap.add_argument("--menu", action="store_true", help="open a context menu on right-click")
    ap.add_argument("--blink", help="a second colour to switch to and back every second (a window whose contents change)")
    ap.add_argument("--activate-on", help="ask to be activated when this file appears (like a relaunched single-instance app)")
    ap.add_argument("--tool", action="store_true", help="a frameless tool window, the way launchers such as Albert open")
    ap.add_argument("--move-to", help="X,Y: move itself there a moment after opening, as Steam does (X11 only)")
    ap.add_argument("--move-times", type=int, default=1, help="how many times to repeat --move-to, 400 ms apart")
    args = ap.parse_args()

    QGuiApplication.setDesktopFileName(args.app_id)
    app = QApplication(sys.argv[:1])
    w, h = (int(v) for v in args.size.split("x"))
    win = Canvas(args.title, args.color, menu=args.menu)
    win.resize(w, h)
    if args.fixed:
        win.setFixedSize(QSize(w, h))
    if args.tool:
        win.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
    win.show()
    if args.blink:
        from PySide6.QtCore import QTimer
        colours = [QColor(args.color or "#888888"), QColor(args.blink)]
        def swap():
            win.color = colours[1] if win.color == colours[0] else colours[0]
            win.update()
        blink = QTimer()
        blink.timeout.connect(swap)
        blink.start(1000)
    if args.dialog:
        d = QDialog(win)
        d.setWindowTitle(args.title + " dialog")
        d.resize(300, 200)
        d.show()
    if args.maximize_after:
        from PySide6.QtCore import QTimer
        QTimer.singleShot(args.maximize_after, win.showMaximized)
    if args.move_to:
        from PySide6.QtCore import QTimer
        x, y = (int(v) for v in args.move_to.split(","))
        left = [args.move_times]

        def move():
            win.move(x, y)
            left[0] -= 1
            if left[0] > 0:
                QTimer.singleShot(400, move)
        QTimer.singleShot(1500, move)
    if args.activate_on:
        import os
        from PySide6.QtCore import QTimer

        def poll():
            if os.path.exists(args.activate_on):
                os.unlink(args.activate_on)
                # What a single-instance app does when launched a second time.
                win.show()
                win.raise_()
                win.activateWindow()
        timer = QTimer(win)
        timer.timeout.connect(poll)
        timer.start(100)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
