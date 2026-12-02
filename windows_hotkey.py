"""Register SayLect's shortcut without installing a global keyboard hook."""

import ctypes
import threading
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
HOTKEY_ID = 1
VK_SPACE = 0x20
VK_CONTROL = 0x11
VK_C = 0x43
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000
COPY_BLOCKING_KEYS = (VK_CONTROL, 0x10, 0x12, 0x5B, 0x5C, VK_SPACE, VK_C)

user32.RegisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT)
user32.UnregisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int)
user32.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                              wintypes.UINT, wintypes.UINT)
user32.PostThreadMessageW.argtypes = (wintypes.DWORD, wintypes.UINT,
                                     wintypes.WPARAM, wintypes.LPARAM)
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.GetForegroundWindow.restype = wintypes.HWND


class Hotkey:
    def __init__(self, callback):
        self._callback = callback
        self._ready = threading.Event()
        self._error = None
        self._thread_id = None
        self._thread = threading.Thread(target=self._listen, name="windows-hotkey", daemon=True)

    def start(self):
        self._thread.start()
        self._ready.wait()
        if self._error is not None:
            raise self._error

    def _listen(self):
        if not user32.RegisterHotKey(None, HOTKEY_ID,
                                     MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, VK_SPACE):
            self._error = ctypes.WinError(ctypes.get_last_error())
            self._ready.set()
            return
        self._thread_id = kernel32.GetCurrentThreadId()
        self._ready.set()
        try:
            message = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                if message.message == WM_HOTKEY and message.wParam == HOTKEY_ID:
                    self._callback()
        finally:
            user32.UnregisterHotKey(None, HOTKEY_ID)

    def close(self):
        if self._thread_id is not None and self._thread.is_alive():
            if user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0):
                self._thread.join()


def copy_keys_released():
    return not any(user32.GetAsyncKeyState(key) & 0x8000 for key in COPY_BLOCKING_KEYS)


def wait_for_copy_keys(foreground, cancelled):
    deadline = time.monotonic() + 1.5
    while not cancelled() and user32.GetForegroundWindow() == foreground:
        if copy_keys_released():
            return True
        if time.monotonic() >= deadline:
            break
        time.sleep(0.015)
    return False


class _KeyboardInput(ctypes.Structure):
    _fields_ = [("vk", wintypes.WORD), ("scan", wintypes.WORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("extra", ctypes.c_size_t)]


class _MouseInput(ctypes.Structure):
    # Include the largest INPUT member so SendInput sees the native stride.
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG), ("data", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("extra", ctypes.c_size_t)]


class _InputData(ctypes.Union):
    _fields_ = [("keyboard", _KeyboardInput), ("mouse", _MouseInput)]


class _Input(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("data", _InputData)]


user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(_Input), ctypes.c_int)
user32.SendInput.restype = wintypes.UINT


def send_copy():
    keystrokes = ((VK_CONTROL, 0), (VK_C, 0), (VK_C, 2), (VK_CONTROL, 2))
    events = (_Input * len(keystrokes))(*[
        _Input(1, _InputData(keyboard=_KeyboardInput(key, 0, flags)))
        for key, flags in keystrokes
    ])
    sent = user32.SendInput(len(events), events, ctypes.sizeof(_Input))
    if sent != len(events):
        error = ctypes.get_last_error()
        # If Windows accepted only a prefix, release only our injected keys.
        if sent in (1, 3):
            user32.SendInput(1, ctypes.pointer(events[3]), ctypes.sizeof(_Input))
        elif sent == 2:
            user32.SendInput(2, ctypes.pointer(events[2]), ctypes.sizeof(_Input))
        raise OSError(error, f"Windows accepted only {sent} of {len(events)} copy keystrokes")
