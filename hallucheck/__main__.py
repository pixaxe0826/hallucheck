"""CLI 진입점.

사용 예:
  python -m hallucheck "검증할 답변 텍스트"
  python -m hallucheck --clipboard          # 클립보드 내용 검증
  python -m hallucheck --file answer.txt
  python -m hallucheck --hotkey             # 상주 모드: 답변 복사 → Ctrl+Alt+H
  python -m hallucheck --clipboard --mock   # API 호출 없이 리포트 화면 미리보기
"""
from __future__ import annotations

import argparse
import sys
import threading
import webbrowser
from pathlib import Path

from .config import Settings
from .pipeline import make_backend, run_check
from .report import console_summary, save_report


def _utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def check_and_report(text: str, settings: Settings, mock: bool, open_browser: bool) -> Path:
    backend = make_backend(settings, mock=mock)
    report = run_check(text, settings, backend=backend)
    print(console_summary(report))
    path = save_report(report, settings.report_dir)
    print(f"\n📄 리포트: {path}")
    if open_browser:
        webbrowser.open(path.as_uri())
    return path


def hotkey_mode(settings: Settings, mock: bool, open_browser: bool) -> None:
    from .winutil import get_clipboard_text, listen_hotkey
    import winsound

    busy = threading.Lock()

    def on_hotkey() -> None:
        if not busy.acquire(blocking=False):
            print("⏳ 이전 검증이 아직 진행 중입니다.")
            return
        try:
            text = get_clipboard_text().strip()
        except Exception as e:
            busy.release()
            print(f"클립보드 읽기 실패: {e}")
            return
        if len(text) < 10:
            busy.release()
            print("클립보드가 비어 있거나 너무 짧습니다. 답변을 먼저 복사하세요.")
            return

        def job() -> None:
            try:
                winsound.MessageBeep(winsound.MB_OK)
                print(f"\n🔎 검증 시작 ({len(text)}자): {text[:60]!r}...")
                check_and_report(text, settings, mock, open_browser)
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception as e:
                print(f"❌ 검증 실패: {e}")
                winsound.MessageBeep(winsound.MB_ICONHAND)
            finally:
                busy.release()

        threading.Thread(target=job, daemon=True).start()

    print(f"🟢 hallucheck 대기 중 — 답변을 복사(Ctrl+C)한 뒤 [{settings.hotkey}] 를 누르세요. 종료: Ctrl+C")
    try:
        listen_hotkey(settings.hotkey, on_hotkey)
    except KeyboardInterrupt:
        print("\n종료합니다.")


def main(argv: list[str] | None = None) -> int:
    _utf8_console()
    p = argparse.ArgumentParser(prog="hallucheck", description="LLM 답변 환각(hallucination) 검사기")
    p.add_argument("text", nargs="?", help="검증할 텍스트")
    p.add_argument("--clipboard", "-c", action="store_true", help="클립보드 내용을 검증")
    p.add_argument("--file", "-f", type=Path, help="파일 내용을 검증")
    p.add_argument("--hotkey", action="store_true", help="상주 모드 (단축키로 클립보드 검증)")
    p.add_argument("--mock", action="store_true", help="API 호출 없이 가짜 결과로 실행")
    p.add_argument("--no-open", action="store_true", help="브라우저로 리포트를 열지 않음")
    args = p.parse_args(argv)

    settings = Settings.from_env()
    open_browser = not args.no_open

    if args.hotkey:
        hotkey_mode(settings, args.mock, open_browser)
        return 0

    if args.file:
        text = args.file.read_text(encoding="utf-8")
    elif args.clipboard:
        from .winutil import get_clipboard_text
        text = get_clipboard_text()
    elif args.text:
        text = args.text
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        p.print_help()
        return 1

    try:
        check_and_report(text, settings, args.mock, open_browser)
    except Exception as e:
        print(f"❌ {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
