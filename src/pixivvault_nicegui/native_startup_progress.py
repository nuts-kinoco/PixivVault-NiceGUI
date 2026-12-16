"""An optional Windows startup window with a parent-owned stdin pipe."""

import atexit
import os
import sys
from threading import Lock

WORKER_FLAG = '--internal-startup-progress'
_ERROR_DISPLAY_SECONDS = 20
_WORKER_CLOSE_SECONDS = 0.25
_FAILED = {
    b'P': '起動に必要なデータを準備できませんでした。\n設定と保存先を確認して起動し直してください。',
    b'W': 'PixivVault のウィンドウを開けませんでした。\nこのウィンドウを閉じて起動し直してください。',
}


def _launch(layout):
    from pathlib import Path
    import subprocess

    left, top, right, bottom = layout.physical_bounds
    width = min(right - left, round(380 * layout.dpi / 96))
    height = min(bottom - top, round(130 * layout.dpi / 96))
    bounds = (left + (right - left - width) // 2,
              top + (bottom - top - height) // 2, width, height)
    command = [sys.executable, WORKER_FLAG] if getattr(sys, 'frozen', False) else [
        sys.executable, '-I', '-S', '-B', str(Path(__file__).resolve()),
    ]
    return subprocess.Popen(
        [*command, *map(str, bounds)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, bufsize=0, creationflags=subprocess.CREATE_NO_WINDOW,
    )


class StartupProgress:
    def __init__(self):
        self._process = None
        self._lock = Lock()
        self._opening_window = False

    def start(self, layout, native):
        try:
            self._process = _launch(layout)
        except (OSError, ValueError):
            return
        if self._process is not None:
            native.on('shown', self.close)

    def enter_window_loop(self):
        self._opening_window = True
        if self._process is not None:
            # NiceGUI's native watchdog runs atexit before os._exit when its
            # window child dies. A previously shown window has no pipe left.
            atexit.register(self.finish, True)

    def close(self):
        self.finish(False)

    def finish(self, failed):
        with self._lock:
            process = self._process
            self._process = None
        if process is None:
            return
        from subprocess import TimeoutExpired

        try:
            if failed:
                # Keep the writer open while the user reads the error. EOF
                # still closes the window if the parent disappears or times out.
                process.stdin.write(b'W' if self._opening_window else b'P')
                process.wait(timeout=_ERROR_DISPLAY_SECONDS)
                return
        except (OSError, TimeoutExpired):
            pass
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass

        try:
            process.wait(timeout=1)
        except TimeoutExpired:
            process.terminate()
            process.wait()


def _watch_parent(read, ended, errors, finished):
    """The only writer is in the app. EOF covers both normal close and crash."""
    try:
        while code := read(1):
            if code in _FAILED:
                errors.put(_FAILED[code])
    except OSError:
        pass
    finally:
        ended.set()
        # DefWindowProc can stay in a move/menu loop after EOF. Give the
        # window thread a chance to return, then exit this worker directly.
        if not finished.wait(_WORKER_CLOSE_SECONDS):
            os._exit(0)


def _show(bounds, ended, errors):
    import ctypes as c
    from ctypes import wintypes as w
    from queue import Empty

    user = c.WinDLL('user32', use_last_error=True)
    kernel = c.WinDLL('kernel32', use_last_error=True)
    user.SetProcessDPIAware()  # Same system-aware coordinate space as WinForms.
    kernel.GetModuleHandleW.argtypes = [w.LPCWSTR]
    kernel.GetModuleHandleW.restype = w.HINSTANCE
    user.CreateWindowExW.argtypes = [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                                   c.c_int, c.c_int, c.c_int, c.c_int,
                                   w.HWND, w.HMENU, w.HINSTANCE, c.c_void_p]
    user.CreateWindowExW.restype = w.HWND
    user.SetWindowTextW.argtypes = [w.HWND, w.LPCWSTR]
    user.ShowWindow.argtypes = [w.HWND, c.c_int]
    user.DestroyWindow.argtypes = [w.HWND]
    user.IsWindow.argtypes = [w.HWND]
    user.GetClientRect.argtypes = [w.HWND, c.POINTER(w.RECT)]
    user.GetSystemMenu.argtypes = [w.HWND, w.BOOL]
    user.GetSystemMenu.restype = w.HMENU
    user.EnableMenuItem.argtypes = [w.HMENU, w.UINT, w.UINT]
    user.DrawMenuBar.argtypes = [w.HWND]
    user.PeekMessageW.argtypes = [c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT]
    user.TranslateMessage.argtypes = [c.POINTER(w.MSG)]
    user.DispatchMessageW.argtypes = [c.POINTER(w.MSG)]
    user.DispatchMessageW.restype = w.LPARAM

    class WindowClass(c.Structure):
        _fields_ = [('style', w.UINT), ('procedure', c.c_void_p),
                    ('class_extra', c.c_int), ('window_extra', c.c_int),
                    ('instance', w.HINSTANCE), ('icon', w.HICON), ('cursor', w.HANDLE),
                    ('background', w.HBRUSH), ('menu_name', w.LPCWSTR), ('name', w.LPCWSTR)]

    user.RegisterClassW.argtypes = [c.POINTER(WindowClass)]
    user.RegisterClassW.restype = w.ATOM
    user.LoadCursorW.argtypes = [w.HINSTANCE, c.c_void_p]
    user.LoadCursorW.restype = w.HANDLE
    instance = kernel.GetModuleHandleW(None)
    window_class = WindowClass(procedure=c.cast(user.DefWindowProcW, c.c_void_p),
                               instance=instance, cursor=user.LoadCursorW(None, 32512),
                               background=6, name='PixivVaultStartupProgress')  # COLOR_WINDOW + 1
    if not user.RegisterClassW(c.byref(window_class)):
        return

    # WS_EX_TOOLWINDOW and WS_POPUP | WS_CAPTION | WS_SYSMENU.
    hwnd = user.CreateWindowExW(0x80, window_class.name, 'PixivVault', 0x80C80000,
                                *bounds, None, None, instance, None)
    if not hwnd:
        return
    try:
        area = w.RECT()
        if not user.GetClientRect(hwnd, c.byref(area)):
            return
        # WS_CHILD | WS_VISIBLE | SS_CENTER.
        label = user.CreateWindowExW(0, 'STATIC', 'PixivVault を起動中…', 0x50000001,
                                     8, area.bottom // 4, area.right - 16, area.bottom * 3 // 4,
                                     hwnd, None, instance, None)
        if not label or ended.is_set():
            return
        menu = user.GetSystemMenu(hwnd, False)
        if menu:
            user.EnableMenuItem(menu, 0xF060, 1)  # SC_CLOSE, MF_GRAYED
        user.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
        msg = w.MSG()
        while user.IsWindow(hwnd) and not ended.is_set():
            while user.PeekMessageW(c.byref(msg), None, 0, 0, 1):
                user.TranslateMessage(c.byref(msg))
                user.DispatchMessageW(c.byref(msg))
            try:
                error = errors.get_nowait()
            except Empty:
                pass
            else:
                user.SetWindowTextW(hwnd, 'PixivVault — 起動エラー')
                user.SetWindowTextW(label, error)
                if menu:
                    user.EnableMenuItem(menu, 0xF060, 0)  # SC_CLOSE, MF_ENABLED
                    user.DrawMenuBar(hwnd)
            ended.wait(0.03)
    finally:
        if user.IsWindow(hwnd):
            user.DestroyWindow(hwnd)


def worker_main(args, *, show=_show):
    from queue import SimpleQueue
    from stat import S_ISFIFO
    from threading import Event, Thread

    if sys.platform != 'win32' or len(args) != 4:
        return 1
    try:
        bounds = tuple(map(int, args))
        if bounds[2] <= 0 or bounds[3] <= 0:
            return 1
        if sys.stdin is not None:
            fd = sys.stdin.fileno()
        else:
            # PyInstaller windowed builds can have a Win32 stdin handle even
            # when Python does not initialize sys.stdin.
            import _winapi
            import msvcrt

            handle = _winapi.GetStdHandle(_winapi.STD_INPUT_HANDLE)
            if not handle or handle == _winapi.INVALID_HANDLE_VALUE:
                return 1
            fd = msvcrt.open_osfhandle(handle, os.O_BINARY)
        if not S_ISFIFO(os.fstat(fd).st_mode):
            return 1
        ended, finished, errors = Event(), Event(), SimpleQueue()
        Thread(target=_watch_parent, args=(lambda count: os.read(fd, count), ended, errors, finished),
               daemon=True).start()
        try:
            if not ended.is_set():
                show(bounds, ended, errors)
        finally:
            finished.set()
    except (OSError, ValueError):
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(worker_main(sys.argv[1:]))
