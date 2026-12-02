"""Windows 전용 유틸: 클립보드 읽기 + 전역 단축키 (ctypes만 사용, 추가 설치 불필요)."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import time
from typing import Callable

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
WM_HOTKEY = 0x0312
PM_REMOVE = 0x0001
MOD_NOREPEAT = 0x4000
MODIFIERS = {"alt": 0x0001, "ctrl": 0x0002, "control": 0x0002, "shift": 0x0004, "win": 0x0008}
SPECIAL_KEYS = {"space": 0x20, "enter": 0x0D, "tab": 0x09, "insert": 0x2D, "pause": 0x13}


def parse_hotkey(hotkey: str) -> tuple[int, int]:
    """'ctrl+alt+h' → (modifier 비트, 가상 키코드)."""
    mods, vk = 0, None
    for part in (p.strip().lower() for p in hotkey.split("+") if p.strip()):
        if part in MODIFIERS:
            mods |= MODIFIERS[part]
        elif len(part) == 1 and part.isalnum():
            vk = ord(part.upper())
        elif part.startswith("f") and part[1:].isdigit() and 1 <= int(part[1:]) <= 24:
            vk = 0x70 + int(part[1:]) - 1
        elif part in SPECIAL_KEYS:
            vk = SPECIAL_KEYS[part]
        else:
            raise ValueError(f"알 수 없는 키: {part!r}")
    if vk is None:
        raise ValueError(f"단축키에 일반 키가 없습니다: {hotkey!r}")
    return mods, vk


def get_clipboard_text(retries: int = 5) -> str:
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [wt.HWND]
    user32.GetClipboardData.restype = wt.HANDLE
    kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]

    for _ in range(retries):  # 다른 앱이 클립보드를 잡고 있을 수 있음
        if user32.OpenClipboard(None):
            break
        time.sleep(0.1)
    else:
        raise RuntimeError("클립보드를 열 수 없습니다.")
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def set_clipboard_text(text: str, retries: int = 5) -> None:
    """유니코드 문자열을 Windows 클립보드에 안전하게 복사한다 (64비트 포인터 안전)."""
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [wt.HWND]
    user32.EmptyClipboard.argtypes = []
    user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
    user32.SetClipboardData.restype = wt.HANDLE
    kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wt.HGLOBAL
    kernel32.GlobalFree.argtypes = [wt.HGLOBAL]
    kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]

    # NULL 소유자로 EmptyClipboard를 호출하면 SetClipboardData가 실패할 수 있다.
    # 콘솔이 없는 EXE에서도 유효한 소유자를 보장하는 숨김 메시지 창을 사용한다.
    user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                                      ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                      wt.HWND, wt.HMENU, wt.HINSTANCE, ctypes.c_void_p]
    user32.CreateWindowExW.restype = wt.HWND
    user32.DestroyWindow.argtypes = [wt.HWND]
    owner = user32.CreateWindowExW(0, "STATIC", "hallucheck clipboard", 0, 0, 0, 0, 0, -3, None, None, None)
    if not owner:
        raise RuntimeError("클립보드 소유자 창 생성 실패")

    normalized = text.replace("\r\n", "\n").replace("\n", "\r\n")
    raw = normalized.encode("utf-16-le") + b"\x00\x00"

    for _ in range(retries):
        if user32.OpenClipboard(owner):
            break
        time.sleep(0.1)
    else:
        user32.DestroyWindow(owner)
        raise RuntimeError("클립보드를 열 수 없습니다.")

    h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
    if not h_mem:
        user32.CloseClipboard()
        user32.DestroyWindow(owner)
        raise MemoryError("클립보드 메모리 할당 실패")
    try:
        ptr = kernel32.GlobalLock(h_mem)
        if not ptr:
            kernel32.GlobalFree(h_mem)
            raise MemoryError("클립보드 메모리 잠금 실패")
        try:
            ctypes.memmove(ptr, raw, len(raw))
        finally:
            kernel32.GlobalUnlock(h_mem)
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
            kernel32.GlobalFree(h_mem)
            raise RuntimeError("클립보드 데이터 설정 실패")
        # SetClipboardData 성공 이후에는 OS가 h_mem 소유권을 가짐 (GlobalFree 호출 금지)
    finally:
        user32.CloseClipboard()
        user32.DestroyWindow(owner)


def listen_hotkey(hotkey: str, callback: Callable[[], None]) -> None:
    """단축키를 등록하고 누를 때마다 callback 호출. Ctrl+C로 종료."""
    listen_hotkeys({hotkey: callback})


def listen_hotkeys(bindings: dict[str, Callable[[], None]]) -> None:
    """여러 전역 단축키를 동시에 등록하고 대기한다. Ctrl+C로 종료."""
    user32 = ctypes.windll.user32
    id_to_cb: dict[int, Callable[[], None]] = {}
    try:
        for idx, (hk, cb) in enumerate(bindings.items(), 1):
            mods, vk = parse_hotkey(hk)
            if not user32.RegisterHotKey(None, idx, mods | MOD_NOREPEAT, vk):
                raise RuntimeError(
                    f"단축키 {hk} 등록 실패 — 다른 프로그램이 이미 쓰고 있을 수 있습니다. HC_HOTKEY / HC_LOCAL_HOTKEY로 바꿔보세요."
                )
            id_to_cb[idx] = cb
        msg = wt.MSG()
        while True:  # GetMessage 대신 PeekMessage 폴링 → Ctrl+C가 먹힌다
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                if msg.message == WM_HOTKEY and msg.wParam in id_to_cb:
                    id_to_cb[msg.wParam]()
            time.sleep(0.05)
    finally:
        for idx in id_to_cb:
            user32.UnregisterHotKey(None, idx)
