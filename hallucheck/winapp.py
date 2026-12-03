"""Windows 작업 표시줄의 앱 정체성과 고정 후 재실행 경로."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
from pathlib import Path
import subprocess
import sys
import uuid

from .app_runtime import APP_ID


class GUID(ctypes.Structure):
    _fields_ = [("bytes", ctypes.c_ubyte * 16)]

    @classmethod
    def parse(cls, value: str):
        return cls((ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(value).bytes_le))


class PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", GUID), ("pid", wt.DWORD)]


class _Value(ctypes.Union):
    _fields_ = [("text", ctypes.c_wchar_p), ("storage", ctypes.c_ubyte * (16 if ctypes.sizeof(ctypes.c_void_p) == 8 else 8))]


class PROPVARIANT(ctypes.Structure):
    _fields_ = [("vt", wt.USHORT), ("reserved", wt.USHORT * 3), ("value", _Value)]


def relaunch_command() -> str:
    if getattr(sys, "frozen", False):
        return subprocess.list2cmdline([str(Path(sys.executable).resolve())])
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    return subprocess.list2cmdline([str(pythonw if pythonw.exists() else Path(sys.executable)),
                                   str(Path(__file__).resolve().parent.parent / "run_app.py"), "--overlay"])


def _user32():
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetAncestor.argtypes = [wt.HWND, wt.UINT]
    user.GetAncestor.restype = wt.HWND
    get_style = user.GetWindowLongPtrW if ctypes.sizeof(ctypes.c_void_p) == 8 else user.GetWindowLongW
    set_style = user.SetWindowLongPtrW if ctypes.sizeof(ctypes.c_void_p) == 8 else user.SetWindowLongW
    get_style.argtypes, get_style.restype = [wt.HWND, ctypes.c_int], ctypes.c_ssize_t
    set_style.argtypes, set_style.restype = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t], ctypes.c_ssize_t
    return user, get_style, set_style


def window_properties(hwnd, values: dict[int, str] | None = None) -> dict[int, str]:
    """IPropertyStore의 문자열 AppUserModel 속성을 설정하거나 읽는다."""
    shell = ctypes.WinDLL("shell32")
    ole = ctypes.WinDLL("ole32")
    shell.SHGetPropertyStoreForWindow.argtypes = [wt.HWND, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
    shell.SHGetPropertyStoreForWindow.restype = ctypes.c_long
    ole.PropVariantClear.argtypes = [ctypes.POINTER(PROPVARIANT)]
    store = ctypes.c_void_p()
    iid = GUID.parse("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99")
    result = shell.SHGetPropertyStoreForWindow(hwnd, ctypes.byref(iid), ctypes.byref(store))
    if result < 0:
        raise OSError(f"작업 표시줄 속성 연결 실패: {result:#x}")
    table = ctypes.cast(store, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    call = ctypes.WINFUNCTYPE
    release = call(wt.ULONG, ctypes.c_void_p)(table[2])
    get_value = call(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT))(table[5])
    set_value = call(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT))(table[6])
    commit = call(ctypes.c_long, ctypes.c_void_p)(table[7])
    fmtid = GUID.parse("9f4c2855-9f79-4b39-a8d0-e1d42de1d5f3")
    output = {}
    try:
        for pid in (values if values is not None else (2, 3, 4, 5)):
            key, value = PROPERTYKEY(fmtid, pid), PROPVARIANT()
            if values is not None:
                value.vt, value.value.text = 31, values[pid]  # VT_LPWSTR; SetValue가 문자열을 복사한다.
                result = set_value(store, ctypes.byref(key), ctypes.byref(value))
            else:
                result = get_value(store, ctypes.byref(key), ctypes.byref(value))
                try:
                    output[pid] = value.value.text if value.vt == 31 else ""
                finally:
                    ole.PropVariantClear(ctypes.byref(value))
            if result < 0:
                raise OSError(f"작업 표시줄 속성 {pid} 처리 실패: {result:#x}")
        if values is not None and commit(store) < 0:
            raise OSError("작업 표시줄 속성 저장 실패")
    finally:
        release(store)
    return output


def configure_taskbar(root) -> None:
    shell = ctypes.WinDLL("shell32")
    shell.SetCurrentProcessExplicitAppUserModelID.argtypes = [wt.LPCWSTR]
    shell.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    user, get_style, set_style = _user32()
    hwnd = user.GetAncestor(root.winfo_id(), 2)
    # Tk의 frameless 창을 콘솔 대신 작업 표시줄에 표시되는 앱 창으로 등록한다.
    root.withdraw()
    set_style(hwnd, -20, (get_style(hwnd, -20) & ~0x80) | 0x40000)
    values = {2: relaunch_command(), 4: "hallucheck", 5: APP_ID}
    if getattr(sys, "frozen", False):
        values[3] = str(Path(sys.executable).resolve()) + ",0"
    window_properties(hwnd, values)
    root.deiconify()
    root.update_idletasks()


def taskbar_state(root) -> dict:
    user, get_style, _ = _user32()
    hwnd = user.GetAncestor(root.winfo_id(), 2)
    style = get_style(hwnd, -20)
    properties = window_properties(hwnd)
    return {"app_window": bool(style & 0x40000), "tool_window": bool(style & 0x80),
            "app_id": properties[5], "relaunch_command": properties[2], "display_name": properties[4]}
