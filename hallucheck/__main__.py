"""CLI 진입점.

사용 예:
  # 1) Claude Desktop 연동 (최초 1회 자동 등록)
  python -m hallucheck --install-claude

  # 2) 로컬 파일 인용 검증 (PDF, Markdown, 코드, HWPX, DOCX)
  python -m hallucheck --local --clipboard                # 클립보드 답변 검증 (폴더 권한 팝업)
  python -m hallucheck --local --folder ./docs --file a.txt
  python -m hallucheck --local --deterministic --clipboard # API 호출 없이 100% 로컬 검증

  # 3) 웹 검색 기반 일반 팩트체크 (기존 모드)
  python -m hallucheck "검증할 답변 텍스트"
  python -m hallucheck --clipboard

  # 4) 단축키 상주 모드 (Ctrl+Alt+H: 웹 검증 / Ctrl+Alt+J: 로컬 인용 검증)
  python -m hallucheck --hotkey
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import webbrowser
from pathlib import Path

from .config import Settings, is_frozen
from .history import list_history
from .local_report import local_console_summary, save_local_report
from .local_verifier import run_local_check, run_mixed_check
from .permissions import PermissionManager, default_permissions_file
from .pipeline import make_backend, run_check
from .report import console_summary, save_report
from .document_verifier import DOCUMENT_EXTS, run_document_check
from .document_report import document_console_summary, save_document_report, build_document_feedback_prompt


def _utf8_console() -> None:
    # PyInstaller --windowed(콘솔 숨김) 단일 EXE에서는 stdout/stderr가 None일 수 있으므로 안전 보정
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _run_self_test() -> int:
    """단일 EXE 패키징 무결성 검증용 자체 점검 모드."""
    _utf8_console()
    import openai  # noqa: F401
    import pymupdf  # noqa: F401
    from google import genai  # noqa: F401

    from . import mcp_server  # noqa: F401
    from .overlay import OverlayApp
    from .settings_dialog import SettingsDialog
    if sys.platform != "win32":
        from pynput import keyboard, mouse  # noqa: F401 -- 패키징된 OS 백엔드 포함 확인

    with tempfile.TemporaryDirectory() as tmp:
        env_p = Path(tmp) / ".env"
        rep_d = Path(tmp) / "reports"
        env_p.write_text(f"HC_REPORT_DIR={rep_d}\n", encoding="utf-8")
        s = Settings.from_env(env_p)
        app = OverlayApp(settings=s, mock=True)
        dlg = SettingsDialog(parent=app.root, env_path=env_p)
        dlg.close()
        app.close()
    print("SELF_TEST_OK")
    return 0


def _run_startup_test(result_file: Path) -> int:
    """패키지의 실제 GUI 시작·콘솔·작업 표시줄·터미널 분리를 검증한다."""
    from .app_runtime import APP_WM_CLASS, install_linux_launcher
    from .overlay import OverlayApp
    settings = Settings.from_env()
    settings.report_dir = result_file.parent / "startup-reports"
    settings.auto_watch = False
    app = OverlayApp(settings, mock=True)
    try:
        app.root.update()
        state = {"stdio_tty": [bool(s and s.isatty()) for s in (sys.stdin, sys.stdout, sys.stderr)],
                 "wm_class": app.root.winfo_class(), "pid": os.getpid()}
        if sys.platform == "win32":
            import ctypes
            from .winapp import taskbar_state
            state["console_window"] = ctypes.windll.kernel32.GetConsoleWindow()
            state["taskbar"] = taskbar_state(app.root)
        else:
            state["session_id"] = os.getsid(0)
        if sys.platform == "darwin":
            from .macos_ui_check import check_and_capture
            state["macos_ui"] = check_and_capture(app, result_file.parent / "ui-check")
        if sys.platform.startswith("linux"):
            launcher = install_linux_launcher(Path(sys.executable), result_file.parent / "desktop-data")
            state["launcher"] = str(launcher)
            state["terminal_false"] = "Terminal=false\n" in launcher.read_text(encoding="utf-8")
            assert state["wm_class"] == APP_WM_CLASS
        # Test HTTPS with the certificate bundle shipped inside the executable,
        # rather than relying on a Python installation on the build machine.
        from .web_documents import load_web_document
        source = load_web_document("https://raw.githubusercontent.com/pixaxe0826/hallucheck/main/README.md")
        assert "hallucheck" in source.document.full_text and len(source.document.full_text) > 1000
        state["web_source"] = {"url": source.url, "characters": len(source.document.full_text), "sha256": source.sha256}
        temporary = result_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(state), encoding="utf-8")
        temporary.replace(result_file)
    finally:
        app.close()
    return 0


def check_and_report(text: str, settings: Settings, mock: bool, open_browser: bool, copy_prompt: bool = False) -> Path:
    backend = make_backend(settings, mock=mock)
    report = run_check(text, settings, backend=backend)
    print(console_summary(report))
    path = save_report(report, settings.report_dir)
    print(f"\n📄 리포트: {path}")
    if copy_prompt:
        from .feedback_prompt import build_web_feedback_prompt
        from .desktop import set_clipboard_text
        set_clipboard_text(build_web_feedback_prompt(report))
        print("📋 재검토용 피드백 프롬프트가 클립보드에 복사되었습니다.")
    if open_browser:
        webbrowser.open(path.as_uri())
    return path


def local_check_and_report(
    text: str,
    settings: Settings,
    permissions: PermissionManager,
    use_llm: bool,
    open_browser: bool,
    copy_prompt: bool = False,
    combined: bool = False,
) -> Path:
    report = (run_mixed_check if combined else run_local_check)(text, settings, permissions=permissions, use_llm=use_llm)
    print(local_console_summary(report))
    path = save_local_report(report, settings.report_dir)
    print(f"\n📄 로컬 검증 리포트: {path}")
    if copy_prompt:
        from .feedback_prompt import build_local_feedback_prompt
        from .desktop import set_clipboard_text
        set_clipboard_text(build_local_feedback_prompt(report))
        print("📋 구현 세션 전달용 피드백 프롬프트가 클립보드에 복사되었습니다.")
    if open_browser:
        webbrowser.open(path.as_uri())
    return path


def document_check_and_report(path: Path, settings: Settings, permissions: PermissionManager, mode: str,
                              use_llm: bool, mock: bool, open_browser: bool, copy_prompt: bool = False) -> Path:
    from dataclasses import asdict
    from .overlay import publish_report_event
    report = run_document_check(path, settings, permissions, mode=mode, use_llm=use_llm, mock=mock)
    html_path = save_document_report(report, settings.report_dir)
    publish_report_event(settings.report_dir, "document", html_path)
    print(document_console_summary(report))
    print(f"\n📄 문서 검증 리포트: {html_path}")
    if copy_prompt:
        from .desktop import set_clipboard_text
        set_clipboard_text(build_document_feedback_prompt(asdict(report)))
    if open_browser:
        webbrowser.open(html_path.as_uri())
    return html_path


def hotkey_mode(settings: Settings, mock: bool, deterministic: bool, open_browser: bool) -> None:
    from .desktop import get_clipboard_text, listen_hotkeys, notify

    busy = threading.Lock()
    session_perms = PermissionManager(allow_prompt=True, state_file=default_permissions_file(settings.report_dir))

    def make_handler(is_local: bool):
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
                    notify("ok")
                    mode_name = "로컬 인용 검증" if is_local else "웹 환각 검증"
                    print(f"\n🔎 {mode_name} 시작 ({len(text)}자): {text[:60]!r}...")
                    if is_local:
                        local_check_and_report(
                            text,
                            settings,
                            permissions=session_perms,
                            use_llm=not (mock or deterministic),
                            open_browser=open_browser,
                        )
                    else:
                        check_and_report(text, settings, mock, open_browser)
                    notify("done")
                except Exception as e:
                    print(f"❌ 검증 실패: {e}")
                    notify("error")
                finally:
                    busy.release()

            # macOS 승인 창은 별도 프로세스에서 생성한다. 리스너를 계속 돌려
            # 검증 중 재입력은 busy 잠금으로 버리고 중복 API 호출을 막는다.
            threading.Thread(target=job, daemon=True).start()

        return on_hotkey

    bindings = {settings.hotkey: make_handler(False)}
    if settings.local_hotkey.lower() != settings.hotkey.lower():
        bindings[settings.local_hotkey] = make_handler(True)

    print(
        f"🟢 hallucheck 대기 중 — 답변 복사(Ctrl+C) 후:\n"
        f"   · [{settings.hotkey}] : 웹 검색 팩트체크\n"
        f"   · [{settings.local_hotkey}] : 로컬 파일 인용 검증 (폴더 권한 승인 창)\n"
        f"   종료: Ctrl+C"
    )
    try:
        listen_hotkeys(bindings)
    except KeyboardInterrupt:
        print("\n종료합니다.")


def main(argv: list[str] | None = None) -> int:
    _utf8_console()
    p = argparse.ArgumentParser(prog="hallucheck", description="LLM 답변 환각 및 로컬 파일 인용 검사기")
    p.add_argument("text", nargs="?", help="검증할 텍스트")
    p.add_argument("--clipboard", "-c", action="store_true", help="클립보드 내용을 검증")
    p.add_argument("--file", "-f", type=Path, help="파일 내용을 검증")
    p.add_argument("--document", type=Path, help="PDF·DOCX·HWPX 문서를 읽어 검증")
    p.add_argument("--document-mode", choices=["auto", "local", "web"], default="auto", help="문서 검증 방식 (기본: auto 통합)")
    p.add_argument("--local", "-l", action="store_true", help="로컬 문서(PDF·MD·코드·HWPX·DOCX) 인용 검증 모드")
    p.add_argument("--combined", action="store_true", help="로컬 파일과 직접 가져온 웹 페이지·파일의 인용을 통합 검증")
    p.add_argument("--folder", "-d", type=Path, action="append", default=[], help="이번 실행(1회)에 허용할 로컬 폴더 (생략 시 폴더 선택 팝업)")
    p.add_argument("--deterministic", action="store_true", help="로컬·통합 모드에서 API 호출 없이 결정적 검사만 수행")
    p.add_argument("--no-prompt", action="store_true", help="폴더 권한 GUI 창을 띄우지 않음")
    p.add_argument("--overlay", "-o", action="store_true", help="우측 도킹 오버레이 사이드바 실행 (복사 감지 자동 검증)")
    p.add_argument("--hotkey", action="store_true", help="상주 모드 (단축키로 클립보드 검증)")
    p.add_argument("--mcp", action="store_true", help="Claude Desktop용 MCP stdio 서버 실행")
    p.add_argument("--install-claude", action="store_true", help="Claude Desktop에 hallucheck MCP 서버 자동 등록")
    p.add_argument("--mock", action="store_true", help="API 호출 없이 가짜 결과로 실행")
    p.add_argument("--no-open", action="store_true", help="브라우저로 리포트를 열지 않음")
    p.add_argument("--copy-prompt", "-p", action="store_true", help="검증 결과를 구현 세션 전달용 프롬프트로 묶어 클립보드에 자동 복사")
    p.add_argument("--history", action="store_true", help="저장된 이전 검증 기록 목록 출력")
    p.add_argument("--settings", action="store_true", help="API 키 · 검증 모델 · 화면 크기 GUI 설정창 열기")
    p.add_argument("--self-test", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--startup-test", type=Path, help=argparse.SUPPRESS)
    p.add_argument("--permission-dialog", nargs=2, type=Path, help=argparse.SUPPRESS)

    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    args = p.parse_args(raw_argv)
    if args.local and args.combined:
        p.error("--local과 --combined 중 하나를 선택하세요.")
    if args.document and args.file:
        p.error("--document와 --file 중 하나를 선택하세요.")

    if args.permission_dialog:
        from .permissions import run_permission_dialog
        return run_permission_dialog(*args.permission_dialog)

    if args.startup_test:
        return _run_startup_test(args.startup_test)

    if args.self_test:
        return _run_self_test()

    if args.mcp:
        from .mcp_server import main as mcp_main
        mcp_main()
        return 0

    if args.settings:
        from .settings_dialog import SettingsDialog
        SettingsDialog().run()
        return 0

    if args.install_claude:
        from .claude_setup import install_claude_desktop_config
        updated = install_claude_desktop_config()
        print("✅ Claude Desktop 설정에 hallucheck MCP 서버를 등록했습니다:")
        for up in updated:
            print(f"   - {up}")
        print("\n💡 Claude Desktop 앱을 완전히 종료(트레이 포함)한 뒤 다시 실행하면 바로 사용할 수 있습니다.")
        return 0

    settings = Settings.from_env()
    open_browser = not args.no_open

    # 단일 실행파일(hallucheck.exe)을 더블클릭해 인자 없이 실행한 경우 자동으로 오버레이 사이드바 실행!
    if is_frozen() and len(raw_argv) == 0:
        args.overlay = True

    if args.history:
        entries = list_history(settings.report_dir, limit=30)
        if not entries:
            print("저장된 검증 기록이 없습니다.")
            return 0
        print(f"🕘 최근 검증 기록 ({len(entries)}건):")
        for idx, e in enumerate(entries, 1):
            print(f"{idx:>2}. {e.label_line()}\n      └ {e.html_path}")
        return 0

    if args.overlay:
        from .overlay import OverlayApp
        app = OverlayApp(settings=settings, mock=args.mock or args.deterministic)
        for folder in args.folder:
            app.permissions.grant(folder, scope="session")
        app._refresh_perm_label()
        app.run()
        return 0

    if args.hotkey:
        hotkey_mode(settings, args.mock, args.deterministic, open_browser)
        return 0

    document_path = args.document or (args.file if args.file and args.file.suffix.lower() in DOCUMENT_EXTS else None)
    if document_path:
        try:
            perms = PermissionManager(allow_prompt=not args.no_prompt, state_file=default_permissions_file(settings.report_dir))
            for folder in args.folder:
                perms.grant(folder, scope="once")
            document_check_and_report(document_path, settings, perms, mode="local" if args.local else args.document_mode,
                                      use_llm=not args.deterministic, mock=args.mock, open_browser=open_browser,
                                      copy_prompt=args.copy_prompt)
            return 0
        except Exception as exc:
            print(f"❌ 문서 검증 실패: {exc}", file=sys.stderr)
            return 2
    if args.file:
        text = args.file.read_text(encoding="utf-8")
    elif args.clipboard:
        from .desktop import get_clipboard_text
        text = get_clipboard_text()
    elif args.text:
        text = args.text
    elif sys.stdin is not None and not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        p.print_help()
        return 1

    try:
        if args.local or args.combined:
            perms = PermissionManager(
                allow_prompt=not args.no_prompt,
                state_file=default_permissions_file(settings.report_dir),
            )
            for folder in args.folder:
                perms.grant(folder, scope="once")
            local_check_and_report(
                text,
                settings,
                permissions=perms,
                use_llm=not (args.mock or args.deterministic),
                open_browser=open_browser,
                copy_prompt=args.copy_prompt,
                combined=args.combined,
            )
        else:
            check_and_report(text, settings, args.mock, open_browser, copy_prompt=args.copy_prompt)
    except Exception as e:
        print(f"❌ {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
