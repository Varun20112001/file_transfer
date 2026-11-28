"""Small, dependency-free Windows text clipboard writer."""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes


CF_UNICODETEXT = 13
CF_DIB = 8
GMEM_MOVEABLE = 0x0002


def set_text(text: str) -> None:
    """Replace the current Windows clipboard text, retrying while it is busy."""
    if sys.platform != "win32":
        raise OSError("Clipboard sending is supported by the Windows SBM app.")

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p

    encoded = text.encode("utf-16-le") + b"\x00\x00"
    memory = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
    if not memory:
        raise ctypes.WinError(ctypes.get_last_error(), "Could not allocate clipboard memory.")

    locked = kernel32.GlobalLock(memory)
    if not locked:
        error = ctypes.get_last_error()
        kernel32.GlobalFree(memory)
        raise ctypes.WinError(error, "Could not lock clipboard memory.")
    ctypes.memmove(locked, encoded, len(encoded))
    kernel32.GlobalUnlock(memory)

    opened = False
    for attempt in range(20):
        if user32.OpenClipboard(None):
            opened = True
            break
        if attempt < 19:
            time.sleep(0.025)
    if not opened:
        error = ctypes.get_last_error()
        kernel32.GlobalFree(memory)
        raise ctypes.WinError(error, "The Windows clipboard is busy.")

    transferred = False
    try:
        if not user32.EmptyClipboard():
            raise ctypes.WinError(ctypes.get_last_error(), "Could not clear the Windows clipboard.")
        if not user32.SetClipboardData(CF_UNICODETEXT, memory):
            raise ctypes.WinError(ctypes.get_last_error(), "Could not set Windows clipboard text.")
        transferred = True  # Windows owns the global memory after this succeeds.
    finally:
        user32.CloseClipboard()
        if not transferred:
            kernel32.GlobalFree(memory)


def set_image_dib(image_dib: bytes) -> None:
    """Replace the Windows clipboard with a CF_DIB device-independent bitmap."""
    if sys.platform != "win32":
        raise OSError("Clipboard image sending is supported by the Windows SBM app.")
    if not image_dib:
        raise ValueError("The bitmap data is empty.")

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p

    memory = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(image_dib))
    if not memory:
        raise ctypes.WinError(ctypes.get_last_error(), "Could not allocate clipboard bitmap memory.")
    locked = kernel32.GlobalLock(memory)
    if not locked:
        error = ctypes.get_last_error()
        kernel32.GlobalFree(memory)
        raise ctypes.WinError(error, "Could not lock clipboard bitmap memory.")
    ctypes.memmove(locked, image_dib, len(image_dib))
    kernel32.GlobalUnlock(memory)

    opened = False
    for attempt in range(20):
        if user32.OpenClipboard(None):
            opened = True
            break
        if attempt < 19:
            time.sleep(0.025)
    if not opened:
        error = ctypes.get_last_error()
        kernel32.GlobalFree(memory)
        raise ctypes.WinError(error, "The Windows clipboard is busy.")

    transferred = False
    try:
        if not user32.EmptyClipboard():
            raise ctypes.WinError(ctypes.get_last_error(), "Could not clear the Windows clipboard.")
        if not user32.SetClipboardData(CF_DIB, memory):
            raise ctypes.WinError(ctypes.get_last_error(), "Could not set the Windows clipboard image.")
        transferred = True  # Windows owns the global memory after success.
    finally:
        user32.CloseClipboard()
        if not transferred:
            kernel32.GlobalFree(memory)
