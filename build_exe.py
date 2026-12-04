"""현재 OS용 실행파일/앱 빌드 및 무결성 자동 검증 스크립트.

사용법:
    python build_exe.py
"""
from __future__ import annotations

import importlib.metadata
import json
import os
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def build_options() -> list[str]:
    if sys.platform == "darwin":
        return ["--onedir", "--windowed", "--osx-bundle-identifier=io.github.pixaxe0826.hallucheck"]
    if sys.platform == "win32":
        return ["--onefile", "--windowed"]
    return ["--onefile", "--console"]


def executable_path() -> Path:
    if sys.platform == "darwin":
        return ROOT / "dist" / "hallucheck.app" / "Contents" / "MacOS" / "hallucheck"
    return ROOT / "dist" / ("hallucheck.exe" if sys.platform == "win32" else "hallucheck")


def hotkey_imports() -> list[str]:
    if sys.platform == "win32":
        return []
    backend = "darwin" if sys.platform == "darwin" else "xorg"
    return [f"--hidden-import=pynput.{part}._{backend}" for part in ("keyboard", "mouse")]


def check_mcp_stdio(exe_path: Path) -> None:
    request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "hallucheck-build-check", "version": "1"},
    }}
    proc = subprocess.run([str(exe_path), "--mcp"], input=json.dumps(request) + "\n",
                          capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    if proc.returncode != 0 or not any(r.get("id") == 1 and "serverInfo" in r.get("result", {}) for r in responses):
        raise RuntimeError(f"MCP stdio 초기화 실패: {proc.stderr}")
    print("✅ MCP stdio initialize 응답 확인")


def check_gui_startup(exe_path: Path) -> None:
    from hallucheck.app_runtime import APP_ID
    if sys.platform == "win32":
        with exe_path.open("rb") as binary:
            binary.seek(0x3c)
            pe_offset = struct.unpack("<I", binary.read(4))[0]
            binary.seek(pe_offset + 4 + 20 + 68)
            if struct.unpack("<H", binary.read(2))[0] != 2:
                raise RuntimeError("Windows 실행파일이 GUI subsystem이 아닙니다.")
    with tempfile.TemporaryDirectory() as tmp:
        result = Path(tmp) / "startup.json"
        command = [str(exe_path), "--startup-test", str(result)]
        if sys.platform == "win32":
            # CREATE_NO_WINDOW를 사용하면 console 빌드의 회귀를 숨기므로 지정하지 않는다.
            subprocess.run(command, check=True, timeout=60)
        else:
            import pty
            master, slave = pty.openpty()
            try:
                parent = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave)
                parent.wait(timeout=60)
                if parent.returncode:
                    raise RuntimeError("GUI 백그라운드 시작 부모 프로세스 실패")
            finally:
                os.close(master)
                os.close(slave)
        deadline = time.monotonic() + 60
        while not result.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        state = json.loads(result.read_text(encoding="utf-8"))
        assert state["web_source"]["url"].startswith("https://") and state["web_source"]["characters"] > 1000
        assert len(state["web_source"]["sha256"]) == 64
        print("✅ 실제 패키지의 HTTPS 원문 다운로드·문서 파싱 검사 통과")
        if sys.platform == "win32":
            assert state["console_window"] == 0, "GUI가 콘솔을 생성했습니다."
            taskbar = state["taskbar"]
            assert taskbar["app_window"] and not taskbar["tool_window"]
            assert taskbar["app_id"] == APP_ID and taskbar["display_name"] == "hallucheck"
            assert taskbar["relaunch_command"] == subprocess.list2cmdline([str(exe_path.resolve())])
        else:
            assert not any(state["stdio_tty"]), "GUI가 터미널에 연결되어 있습니다."
            assert state["session_id"] != os.getsid(0), "GUI가 기존 터미널 세션에 남았습니다."
            if sys.platform.startswith("linux"):
                assert state["terminal_false"]
                subprocess.run(["desktop-file-validate", state["launcher"]], check=True, timeout=10)
            if sys.platform == "darwin":
                shutil.copytree(Path(tmp) / "ui-check", ROOT / "dist" / "ui-check", dirs_exist_ok=True)
                print("✅ macOS 작업 영역·컨트롤 잘림 검사 및 실제 앱 화면 캡처 통과")
    print("✅ GUI 콘솔 없음·작업 표시줄/독립 백그라운드 시작 검사 통과")


def check_document_input(exe_path: Path) -> None:
    """Exercise all three input formats through the packaged CLI, without APIs."""
    import pymupdf
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        refs = root / "references"
        refs.mkdir()
        (refs / "spec.md").write_text("The timeout is 10 seconds.", encoding="utf-8")
        text = "The timeout is 10 seconds (source: spec.md#L1)."
        for extension in ("pdf", "docx", "hwpx"):
            source = root / ("입력 문서." + extension)
            if extension == "pdf":
                with pymupdf.open() as pdf:
                    pdf.new_page().insert_text((30, 40), text)
                    pdf.save(source)
            else:
                with zipfile.ZipFile(source, "w") as archive:
                    if extension == "docx":
                        archive.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>' + text + '</w:t></w:r></w:p></w:body></w:document>')
                    else:
                        archive.writestr("Contents/section0.xml", '<sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"><hp:p><hp:run><hp:t>' + text + '</hp:t></hp:run></hp:p></sec>')
            reports = root / ("reports-" + extension)
            env = {**os.environ, "HC_REPORT_DIR": str(reports)}
            result = subprocess.run([str(exe_path), "--document", str(source), "--document-mode", "local",
                                     "--folder", str(refs), "--deterministic", "--no-prompt", "--no-open"],
                                    capture_output=True, encoding="utf-8", errors="replace", env=env, timeout=60)
            files = list(reports.glob("document_check_*.json"))
            if result.returncode or len(files) != 1:
                raise RuntimeError(f"{extension} 문서 입력 검사 실패: {result.stderr}")
            data = json.loads(files[0].read_text(encoding="utf-8"))
            assert data["source_type"] == extension and data["citation_status"] == "completed"
            items = data["citation_report"]["items"]
            assert len(items) == 1 and items[0]["verdict"] == "matched", data
            assert items[0]["citation"]["input_location"]
    print("✅ 실제 패키지의 PDF·DOCX·HWPX 입력·파싱·로컬 검증·통합 보고서 검사 통과")


def _existing_metadata_flags(pkgs: list[str]) -> list[str]:
    flags: list[str] = []
    for pkg in pkgs:
        try:
            importlib.metadata.distribution(pkg)
            flags.append(f"--copy-metadata={pkg}")
        except importlib.metadata.PackageNotFoundError:
            pass
    return flags


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    dist_dir = ROOT / "dist"
    build_dir = ROOT / "build"
    exe_path = executable_path()

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        *build_options(),
        "--name",
        "hallucheck",
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(build_dir),
        "--specpath",
        str(ROOT),
        # 동적/지연 임포트 모듈 및 패키지 메타데이터 명시
        "--hidden-import=fitz",
        "--hidden-import=pymupdf",
        "--hidden-import=openai",
        "--hidden-import=google.genai",
        "--hidden-import=google.genai.types",
        "--hidden-import=mcp",
        "--hidden-import=mcp.server.mcpserver",
        "--hidden-import=mcp.server.stdio",
        "--hidden-import=hallucheck.mcp_server",
        "--hidden-import=hallucheck.settings_dialog",
        "--hidden-import=hallucheck.claude_setup",
        *hotkey_imports(),
        *_existing_metadata_flags(["openai", "google-genai", "mcp", "pydantic", "httpx"]),
        # 불필요한 대형 패키지 제외 (onnxruntime·ML 레이아웃·노트북 등 90MB 이상 절감)
        "--exclude-module=onnxruntime",
        "--exclude-module=pymupdf.layout",
        "--exclude-module=matplotlib",
        "--exclude-module=numpy",
        "--exclude-module=pandas",
        "--exclude-module=scipy",
        "--exclude-module=PIL",
        "--exclude-module=IPython",
        "--exclude-module=traitlets",
        "--exclude-module=jedi",
        "--exclude-module=pytest",
        str(ROOT / "run_app.py"),
    ]

    print(f"🔨 PyInstaller {sys.platform}/{platform.machine()} 빌드 시작...")
    subprocess.run(cmd, cwd=str(ROOT), check=True)

    if not exe_path.exists():
        raise FileNotFoundError(f"빌드 결과물이 생성되지 않았습니다: {exe_path}")

    size_mb = exe_path.stat().st_size / (1024 * 1024)
    print(f"✅ 빌드 성공: {exe_path} ({size_mb:.1f} MB)")

    print("🧪 단일 EXE 자체 점검(--self-test) 실행 중...")
    with tempfile.TemporaryDirectory() as tmp:
        res_file = Path(tmp) / "self_test_result.txt"
        proc = subprocess.run(
            [str(exe_path), "--self-test", str(res_file)],
            timeout=60,
        )
        verdict_txt = res_file.read_text(encoding="utf-8") if res_file.exists() else ""

    if proc.returncode != 0 or "SELF_TEST_OK" not in verdict_txt:
        print("❌ EXE 자체 점검 실패!", file=sys.stderr)
        print(verdict_txt, file=sys.stderr)
        return 1

    print("🎉 단일 실행파일 검증 완료 (SELF_TEST_OK)!")
    check_mcp_stdio(exe_path)
    check_gui_startup(exe_path)
    check_document_input(exe_path)
    if sys.platform != "win32":
        arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64"}.get(platform.machine().lower(), platform.machine().lower())
        os_name = "macos" if sys.platform == "darwin" else "linux"
        member = "hallucheck.app" if sys.platform == "darwin" else "hallucheck"
        archive = shutil.make_archive(str(dist_dir / f"hallucheck-{os_name}-{arch}"), "gztar", root_dir=dist_dir, base_dir=member)
        print(f"📦 배포 파일: {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
