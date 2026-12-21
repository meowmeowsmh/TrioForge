"""System-tray icon for TrioForge (Windows only, no extra dependencies).

The app already has its own window; this adds the notification-area entry that
NVIDIA / Steam-style background apps have: a TrioForge icon in the hidden-icons
popup with a right-click menu to open the app or quit the server.

Built on Shell_NotifyIconW through ctypes rather than a third-party package, so a
fresh install has nothing new to download. Everything is best-effort: on
non-Windows, or when Explorer refuses the icon, start_tray() returns False and the
app keeps running exactly as before.

    from tools.tray import start_tray
    start_tray("http://localhost:5003")

Click the icon to open TrioForge; right-click for Open / Quit. Those actions run
on a small Win32 window in a daemon thread, so the Flask server is untouched.
"""

import ctypes
import logging
import os
import sys
import threading
import time
import webbrowser

logger = logging.getLogger(__name__)

# ── constants (plain ints, safe to import on any platform) ───────────────────
WM_APP = 0x8000
WM_TRAYICON = WM_APP + 1
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
WM_DESTROY = 0x0002
WM_COMMAND = 0x0111
NIM_ADD = 0x00000000
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040
MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100
IDI_APPLICATION = 32512
CMD_OPEN = 1
CMD_QUIT = 2
TRAY_CLASS = "TrioForgeTrayWindow"

# The Win32 ctypes types only exist on Windows; importing this module elsewhere
# (Linux/macOS CI, the test suite) must stay harmless.
if sys.platform == "win32":
    from ctypes import wintypes

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HANDLE),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
            ("guidItem", ctypes.c_byte * 16),
            ("hBalloonIcon", wintypes.HANDLE),
        ]

    WNDPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    )

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HANDLE),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HANDLE),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    class _Tray:
        def __init__(self, url: str):
            self.url = url
            self.user32 = ctypes.windll.user32
            self.kernel32 = ctypes.windll.kernel32
            self.shell32 = ctypes.windll.shell32
            self.hwnd = None
            self.hicon = None
            self.hmenu = None
            self.nid = None
            self.taskbar_created = 0
            self._proc = None
            self._declare_prototypes()

        def _declare_prototypes(self):
            """64-bit-safe prototypes; without them ctypes truncates HWND/LPARAM."""
            u = self.user32
            u.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                                         wintypes.WPARAM, wintypes.LPARAM]
            u.DefWindowProcW.restype = ctypes.c_ssize_t
            u.PostQuitMessage.argtypes = [ctypes.c_int]
            u.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
            u.RegisterWindowMessageW.restype = wintypes.UINT
            u.RegisterClassW.argtypes = [ctypes.c_void_p]
            u.RegisterClassW.restype = ctypes.c_ushort
            u.CreateWindowExW.argtypes = [
                wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
            ]
            u.CreateWindowExW.restype = wintypes.HWND
            u.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR,
                                     wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
            u.LoadImageW.restype = wintypes.HANDLE
            u.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
            u.LoadIconW.restype = wintypes.HANDLE
            u.GetMessageW.argtypes = [ctypes.c_void_p, wintypes.HWND,
                                      wintypes.UINT, wintypes.UINT]
            u.GetMessageW.restype = ctypes.c_int
            u.TranslateMessage.argtypes = [ctypes.c_void_p]
            u.DispatchMessageW.argtypes = [ctypes.c_void_p]
            u.DispatchMessageW.restype = ctypes.c_ssize_t
            u.CreatePopupMenu.restype = wintypes.HMENU
            u.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT,
                                      ctypes.c_size_t, wintypes.LPCWSTR]
            u.TrackPopupMenu.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int,
                                         ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                         ctypes.c_void_p]
            u.TrackPopupMenu.restype = ctypes.c_int
            u.SetForegroundWindow.argtypes = [wintypes.HWND]
            u.GetCursorPos.argtypes = [ctypes.c_void_p]
            self.kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            self.kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
            self.shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.c_void_p]
            self.shell32.Shell_NotifyIconW.restype = wintypes.BOOL

        def _icon(self):
            path = os.path.join(
                os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                "static", "logo", "triorforge.ico",
            )
            hicon = None
            if os.path.isfile(path):
                hicon = self.user32.LoadImageW(
                    None, path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE
                )
            if not hicon:
                hicon = self.user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))
            return hicon

        def _add_icon(self) -> bool:
            """Register the tray icon; retried because Explorer can still be starting."""
            if not self.hwnd:
                return False
            self.nid = NOTIFYICONDATAW()
            self.nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            self.nid.hWnd = self.hwnd
            self.nid.uID = 1
            self.nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
            self.nid.uCallbackMessage = WM_TRAYICON
            self.nid.hIcon = self.hicon
            self.nid.szTip = "TrioForge — open the app or quit"
            for attempt in range(1, 11):
                if self.shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(self.nid)):
                    logger.info("System tray icon added (attempt %d).", attempt)
                    return True
                time.sleep(0.5)
            logger.warning("Could not add the system tray icon after 10 attempts.")
            return False

        def _remove_icon(self):
            try:
                if self.nid:
                    self.shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self.nid))
            except Exception:
                pass

        def _open(self):
            try:
                webbrowser.open(self.url)
            except Exception:
                logger.exception("Could not open %s", self.url)

        def _quit(self):
            self._remove_icon()
            logger.info("Quit requested from the tray icon.")
            self._close_app_window()
            os._exit(0)

        def _close_app_window(self):
            """Close the desktop app window too, so Quit stops the whole app.

            The window writes its pid to %LOCALAPPDATA%/TrioForge/app_window.pid.
            Without this, quitting from the tray killed the server but left the
            window showing a dead page. Only a TrioForge/python process is touched
            (a stale pid may have been recycled) and never this process.
            """
            try:
                base = os.environ.get("LOCALAPPDATA")
                if not base:
                    return
                pid_file = os.path.join(base, "TrioForge", "app_window.pid")
                if not os.path.isfile(pid_file):
                    return
                with open(pid_file, "r", encoding="utf-8") as fh:
                    parts = fh.read().split()
                if not parts:
                    return
                pid = int(parts[0])
                if pid == os.getpid():
                    return
                try:
                    import psutil
                    proc = psutil.Process(pid)
                except Exception:
                    return
                name = (proc.name() or "").lower()
                if "trio" not in name and "python" not in name:
                    return
                proc.terminate()
                logger.info("Closed the app window (pid %d).", pid)
            except Exception:
                logger.debug("Could not close the app window", exc_info=True)

        def _build_menu(self):
            self.hmenu = self.user32.CreatePopupMenu()
            self.user32.AppendMenuW(self.hmenu, MF_STRING, CMD_OPEN, "Open TrioForge")
            self.user32.AppendMenuW(self.hmenu, MF_SEPARATOR, 0, None)
            self.user32.AppendMenuW(self.hmenu, MF_STRING, CMD_QUIT, "Quit TrioForge")

        def _show_menu(self):
            self.user32.SetForegroundWindow(self.hwnd)
            x = wintypes.POINT()
            self.user32.GetCursorPos(ctypes.byref(x))
            cmd = self.user32.TrackPopupMenu(
                self.hmenu, TPM_RIGHTBUTTON | TPM_RETURNCMD, x.x, x.y, 0, self.hwnd, None
            )
            if cmd == CMD_OPEN:
                self._open()
            elif cmd == CMD_QUIT:
                self._quit()

        def _wndproc(self, hwnd, msg, wparam, lparam):
            if msg == WM_TRAYICON:
                event = lparam & 0xFFFF
                if event == WM_LBUTTONUP:
                    self._open()
                elif event == WM_RBUTTONUP:
                    self._show_menu()
                return 0
            if msg == WM_COMMAND:
                cmd = wparam & 0xFFFF
                if cmd == CMD_OPEN:
                    self._open()
                elif cmd == CMD_QUIT:
                    self._quit()
                return 0
            if self.taskbar_created and msg == self.taskbar_created:
                # Explorer restarted: the icon was dropped with it, add it back.
                self._add_icon()
                return 0
            if msg == WM_DESTROY:
                self.user32.PostQuitMessage(0)
                return 0
            return self.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        def run(self):
            self.hicon = self._icon()
            self.taskbar_created = self.user32.RegisterWindowMessageW("TaskbarCreated")

            hinst = self.kernel32.GetModuleHandleW(None)
            self._proc = WNDPROC(self._wndproc)
            wc = WNDCLASSW()
            wc.lpfnWndProc = self._proc
            wc.hInstance = hinst
            wc.lpszClassName = TRAY_CLASS
            if not self.user32.RegisterClassW(ctypes.byref(wc)):
                logger.warning("Tray window class registration failed (error %d).",
                               ctypes.GetLastError())
                return

            self.hwnd = self.user32.CreateWindowExW(
                0, TRAY_CLASS, "TrioForge", 0, 0, 0, 0, 0, None, None, hinst, None
            )
            if not self.hwnd:
                logger.warning("Tray window could not be created (error %d).",
                               ctypes.GetLastError())
                return

            self._build_menu()
            self._add_icon()

            msg = wintypes.MSG()
            while self.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                self.user32.TranslateMessage(ctypes.byref(msg))
                self.user32.DispatchMessageW(ctypes.byref(msg))
else:                                    # pragma: no cover - non-Windows
    _Tray = None


def start_tray(url: str) -> bool:
    """Start the tray icon in a daemon thread. Returns False when unavailable."""
    if os.environ.get("TRIOFORGE_TRAY", "").strip().lower() in ("0", "false", "off"):
        return False
    if sys.platform != "win32" or _Tray is None:
        return False
    tray = _Tray(url)

    def _run_with_retry():
        for attempt in range(1, 4):
            try:
                tray.run()
                return                 # clean exit (WM_QUIT): nothing to retry
            except Exception:
                logger.exception("Tray icon loop failed (attempt %d).", attempt)
                time.sleep(1.0)

    thread = threading.Thread(target=_run_with_retry, name="tf-tray", daemon=True)
    thread.start()
    return True
