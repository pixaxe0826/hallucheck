"""OS별 클립보드, 전역 단축키, 파일 관리자 연결.

Windows는 기존 Win32 구현을 사용한다. macOS는 pbcopy/pbpaste,
Linux는 Wayland(wl-clipboard) 또는 X11(xclip/xsel)을 사용한다.
"""
from __future__ import annotations

import hashlib
import os
import queue
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable


def _clipboard_command(write: bool) -> list[str]:
    if sys.platform == "darwin":
        return ["pbcopy" if write else "pbpaste"]
    if os.environ.get("WAYLAND_DISPLAY"):
        tool = "wl-copy" if write else "wl-paste"
        if shutil.which(tool):
            return [tool] if write else [tool, "--no-newline", "--type", "text"]
    if shutil.which("xclip"):
        return ["xclip", "-selection", "clipboard", "-in" if write else "-out"]
    if shutil.which("xsel"):
        return ["xsel", "--clipboard", "--input" if write else "--output"]
    raise RuntimeError("클립보드를 사용하려면 Linux에 wl-clipboard(Wayland) 또는 xclip/xsel(X11)을 설치하세요.")


def get_clipboard_text(retries: int = 5) -> str:
    if sys.platform == "win32":
        from .winutil import get_clipboard_text as read
        return read(retries)
    try:
        result = subprocess.run(
            _clipboard_command(False), capture_output=True,
            timeout=3, encoding="utf-8", errors="replace",
        )
        if result.returncode:
            # 빈 X11/Wayland 선택은 정상적인 빈 클립보드다. 연결/권한 오류는 전파한다.
            if "target STRING not available" in result.stderr or "target UTF8_STRING not available" in result.stderr or "No selection" in result.stderr:
                return ""
            result.check_returncode()
        return result.stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("클립보드를 읽을 수 없습니다. 데스크톱 세션과 클립보드 도구를 확인하세요.") from exc


def set_clipboard_text(text: str, retries: int = 5) -> None:
    if sys.platform == "win32":
        from .winutil import set_clipboard_text as write
        write(text, retries)
        return
    try:
        subprocess.run(
            _clipboard_command(True), input=text.encode("utf-8"),
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("클립보드에 복사할 수 없습니다.") from exc


def get_clipboard_sequence_number() -> int:
    if sys.platform == "win32":
        import ctypes
        return int(ctypes.windll.user32.GetClipboardSequenceNumber())
    # POSIX에는 공통 시퀀스 API가 없으므로 내용 변경을 감지한다.
    # 읽기 실패는 상태 변경으로 취급하지 않는다(ClipboardTracker에서 재시도).
    return int.from_bytes(hashlib.sha256(get_clipboard_text().encode("utf-8")).digest()[:8], "big")


def _pynput_hotkey(hotkey: str) -> str:
    aliases = {"control": "ctrl", "win": "cmd", "command": "cmd", "option": "alt", "enter": "enter"}
    parts = []
    for part in hotkey.lower().split("+"):
        key = aliases.get(part.strip(), part.strip())
        if not key:
            raise ValueError(f"잘못된 단축키: {hotkey}")
        parts.append(key if len(key) == 1 else f"<{key}>")
    return "+".join(parts)


def listen_hotkeys(bindings: dict[str, Callable[[], None]]) -> None:
    if sys.platform == "win32":
        from .winutil import listen_hotkeys as listen
        listen(bindings)
        return
    if os.environ.get("WAYLAND_DISPLAY"):
        raise RuntimeError("Wayland 전역 단축키는 데스크톱 설정에서 hallucheck --local --clipboard 또는 --clipboard 명령에 연결하세요. 앱 내부 --hotkey는 X11에서 지원합니다.")
    try:
        from pynput import keyboard
    except ImportError as exc:
        raise RuntimeError("전역 단축키에는 pynput과 macOS 입력 모니터링 권한 또는 X11 DISPLAY가 필요합니다.") from exc
    callbacks: queue.Queue[Callable[[], None]] = queue.Queue()
    with keyboard.GlobalHotKeys({
        _pynput_hotkey(key): lambda cb=cb: callbacks.put(cb)
        for key, cb in bindings.items()
    }) as listener:
        # Cocoa/Tk 폴더 승인 창은 반드시 메인 스레드에서 생성한다.
        while listener.is_alive():
            try:
                callback = callbacks.get(timeout=0.1)
            except queue.Empty:
                continue
            callback()
        listener.join()  # 리스너 오류를 호출자에게 전달


def notify(kind: str = "ok") -> None:
    if sys.platform == "win32":
        import winsound
        flag = {"ok": winsound.MB_OK, "done": winsound.MB_ICONASTERISK, "error": winsound.MB_ICONHAND}[kind]
        winsound.MessageBeep(flag)


def open_path(path: str, reveal: bool = False) -> None:
    p = Path(path).resolve()
    if sys.platform == "win32":
        if reveal:
            subprocess.Popen(["explorer", f"/select,{p}"])
        else:
            os.startfile(str(p))
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(p)] if reveal else ["open", str(p)])
    else:
        subprocess.Popen(["xdg-open", str(p.parent if reveal else p)])
