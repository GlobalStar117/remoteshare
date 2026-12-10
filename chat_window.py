"""RemoteShare chat window with WDA_EXCLUDEFROMCAPTURE.

Launches a Qt window that loads the host chat URL, excluded from all
screen capture via SetWindowDisplayAffinity.  The window has no taskbar
button; use the global hotkeys to reach it.

Usage:  python chat_window.py <url>

Hotkeys (global):
    Ctrl+Shift+Alt+S   show / hide the window
    Ctrl+Shift+Alt+F   toggle capture exclusion on / off
"""
import ctypes
import sys
from ctypes import wintypes

from PySide6.QtCore import QAbstractNativeEventFilter, QEvent, Qt, QUrl
from PySide6.QtWidgets import QApplication, QMainWindow, QWidget
from PySide6.QtWebEngineWidgets import QWebEngineView

WDA_NONE = 0x0
WDA_EXCLUDEFROMCAPTURE = 0x11

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
ID_SHOW_HIDE = 1
ID_CAPTURE = 2

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
user32.GetWindowDisplayAffinity.argtypes = [
    wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
]
user32.GetWindowDisplayAffinity.restype = wintypes.BOOL
user32.RegisterHotKey.argtypes = [
    wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT,
]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wintypes.BOOL
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL


def is_excluded(hwnd):
    val = wintypes.DWORD()
    return (
        bool(user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(val)))
        and val.value == WDA_EXCLUDEFROMCAPTURE
    )


def apply_exclusion(hwnd):
    return (
        bool(user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE))
        and is_excluded(hwnd)
    )


class HotkeyFilter(QAbstractNativeEventFilter):
    def __init__(self, callbacks):
        super().__init__()
        self.callbacks = callbacks

    def nativeEventFilter(self, event_type, message):
        if event_type.data() == b"windows_generic_MSG":
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == WM_HOTKEY and msg.wParam in self.callbacks:
                self.callbacks[msg.wParam]()
                return True, 0
        return False, 0


class ChatWindow(QMainWindow):
    def __init__(self, owner):
        super().__init__(owner)
        self.setWindowFlag(Qt.WindowType.WindowMinimizeButtonHint, False)
        self.capture_excluded = False
        self.protected_hwnd = None
        self.view = None

    def protect(self):
        hwnd = int(self.winId())
        if apply_exclusion(hwnd):
            self.capture_excluded = True
            self.protected_hwnd = hwnd
            return True
        return False

    def unprotect(self):
        user32.SetWindowDisplayAffinity(int(self.winId()), WDA_NONE)
        self.capture_excluded = False

    def toggle_visibility(self):
        hwnd = int(self.winId())
        if self.isVisible() and user32.GetForegroundWindow() == hwnd:
            self.hide()
            return
        was_excluded = self.capture_excluded
        if self.view:
            self.view.hide()
        self.show()
        self.setWindowState(
            self.windowState() & ~Qt.WindowState.WindowMinimized
        )
        if was_excluded:
            user32.SetWindowDisplayAffinity(int(self.winId()), WDA_NONE)
            self.protect()
        if self.view:
            self.view.show()
        self.raise_()
        self.activateWindow()
        user32.SetForegroundWindow(int(self.winId()))

    def toggle_capture(self):
        if self.capture_excluded:
            self.unprotect()
        else:
            self.protect()

    def event(self, ev):
        result = super().event(ev)
        if (
            ev.type() == QEvent.Type.WinIdChange
            and self.capture_excluded
        ):
            self.protect()
        return result

    def closeEvent(self, event):
        super().closeEvent(event)
        QApplication.instance().quit()


def main():
    if len(sys.argv) < 2:
        print("Usage: chat_window.py <url>")
        return 1
    url = sys.argv[1]

    app = QApplication(sys.argv)
    app.setApplicationName("RemoteShare-Chat")
    app.setApplicationDisplayName(" ")

    owner = QWidget()
    owner.winId()

    window = ChatWindow(owner)
    window.setWindowTitle(" ")
    window.resize(440, 680)

    view = QWebEngineView(window)
    window.view = view
    window.setCentralWidget(view)

    window.show()
    if not window.protect():
        print("[chat] WDA_EXCLUDEFROMCAPTURE failed — window may be visible in capture")

    hk = HotkeyFilter({
        ID_SHOW_HIDE: window.toggle_visibility,
        ID_CAPTURE: window.toggle_capture,
    })
    app.installNativeEventFilter(hk)

    mods = MOD_CONTROL | MOD_SHIFT | MOD_ALT | MOD_NOREPEAT
    ok1 = user32.RegisterHotKey(None, ID_SHOW_HIDE, mods, ord("S"))
    ok2 = user32.RegisterHotKey(None, ID_CAPTURE, mods, ord("F"))
    if ok1 or ok2:
        app.aboutToQuit.connect(lambda: (
            user32.UnregisterHotKey(None, ID_SHOW_HIDE),
            user32.UnregisterHotKey(None, ID_CAPTURE),
        ))
    if not ok1:
        print("[chat] hotkey Ctrl+Shift+Alt+S registration failed")
    if not ok2:
        print("[chat] hotkey Ctrl+Shift+Alt+F registration failed")

    view.load(QUrl(url))
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
