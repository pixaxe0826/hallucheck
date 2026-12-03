"""콘솔을 만들지 않는 GUI 시작 및 데스크톱 런처 연결."""
from __future__ import annotations

import io
import os
from pathlib import Path
import subprocess
import sys

APP_ID = "io.github.pixaxe0826.hallucheck"
APP_WM_CLASS = "Hallucheck"


def restore_windows_stdio() -> None:
    """windowed EXE에 부모가 전달한 MCP/CLI 파이프만 복원한다. 콘솔은 생성/연결하지 않는다."""
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes as wt
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetStdHandle.argtypes = [wt.DWORD]
    kernel.GetStdHandle.restype = wt.HANDLE
    kernel.GetCurrentProcess.restype = wt.HANDLE
    kernel.DuplicateHandle.argtypes = [wt.HANDLE, wt.HANDLE, wt.HANDLE, ctypes.POINTER(wt.HANDLE), wt.DWORD, wt.BOOL, wt.DWORD]
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    process = kernel.GetCurrentProcess()
    for name, number, read in (("stdin", -10, True), ("stdout", -11, False), ("stderr", -12, False)):
        if getattr(sys, name) is not None:
            continue
        handle = kernel.GetStdHandle(number & 0xffffffff)
        if not handle or handle == ctypes.c_void_p(-1).value:
            continue
        duplicate = wt.HANDLE()
        if not kernel.DuplicateHandle(process, handle, process, ctypes.byref(duplicate), 0, False, 2):
            continue
        try:
            fd = msvcrt.open_osfhandle(duplicate.value, (os.O_RDONLY if read else os.O_WRONLY) | os.O_BINARY)
        except OSError:
            kernel.CloseHandle(duplicate)
            continue
        binary = os.fdopen(fd, "rb" if read else "wb", buffering=0)
        stream = io.TextIOWrapper(binary, encoding="utf-8", errors="replace", line_buffering=not read)
        setattr(sys, name, stream)
        setattr(sys, f"__{name}__", stream)


def is_gui_launch(args: list[str]) -> bool:
    if any(flag in args for flag in ("--mcp", "--self-test", "--permission-dialog", "--hotkey")):
        return False
    return not args or any(flag in args for flag in ("--overlay", "-o", "--settings", "--startup-test"))


def detach_gui_from_terminal(args: list[str]) -> bool:
    """POSIX GUI를 터미널에서 실행했을 때 독립 프로세스를 시작하고 호출자를 종료한다."""
    if sys.platform == "win32" or not getattr(sys, "frozen", False) or not is_gui_launch(args):
        return False
    if not any(stream is not None and stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr)):
        return False
    subprocess.Popen(
        [sys.executable, *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
        env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
    )
    return True


def desktop_entry(executable: Path) -> str:
    path = str(executable.resolve())
    if any(c in path for c in ("\n", "\r")):
        raise ValueError("실행파일 경로에는 줄바꿈을 사용할 수 없습니다.")
    # Desktop Entry 문자열 이스케이프와 Exec 인수 이스케이프를 각각 적용한다.
    argument = path.replace("%", "%%")
    for char in ("\\", '"', "`", "$"):
        argument = argument.replace(char, "\\" + char)
    argument = argument.replace("\\", "\\\\")
    return (
        "[Desktop Entry]\nType=Application\nName=hallucheck\n"
        # GLib는 첫 실행파일을 %% 확장 전에 조회하므로 env를 통해 실제 경로를 전달한다.
        f'Exec=/usr/bin/env "{argument}" --overlay\nTerminal=false\n'
        f"Icon=accessories-text-editor\nStartupWMClass={APP_WM_CLASS}\n"
        "Categories=Utility;\nStartupNotify=false\n"
    )


def install_linux_launcher(executable: Path, data_home: Path | None = None) -> Path:
    if data_home is None:
        xdg = Path(os.environ.get("XDG_DATA_HOME", ""))
        data_home = xdg if xdg.is_absolute() else Path.home() / ".local" / "share"
    target = data_home / "applications" / f"{APP_ID}.desktop"
    target.parent.mkdir(parents=True, exist_ok=True)
    content = desktop_entry(executable)
    if not target.exists() or target.read_text(encoding="utf-8") != content:
        target.write_text(content, encoding="utf-8")
    return target


def prepare_runtime(args: list[str]) -> bool:
    restore_windows_stdio()
    if detach_gui_from_terminal(args):
        return True
    if sys.platform.startswith("linux") and getattr(sys, "frozen", False) and is_gui_launch(args) and "--startup-test" not in args:
        try:
            install_linux_launcher(Path(sys.executable))
        except (OSError, ValueError):
            pass  # 앱 메뉴를 쓸 수 없어도 GUI 자체는 실행 가능해야 한다.
    return False
