"""현재 OS용 실행파일/앱 빌드 및 무결성 자동 검증 스크립트.

사용법:
    python build_exe.py
"""
from __future__ import annotations

import importlib.metadata
import json
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def build_options() -> list[str]:
    if sys.platform == "darwin":
        return ["--onedir", "--windowed", "--osx-bundle-identifier=io.github.pixaxe0826.hallucheck"]
    if sys.platform == "win32":
        # GUI로 실행하면 콘솔을 숨기면서 CLI/MCP의 stdin/stdout 파이프는 보존한다.
        return ["--onefile", "--console", "--hide-console=hide-early"]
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
    if sys.platform != "win32":
        arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64"}.get(platform.machine().lower(), platform.machine().lower())
        os_name = "macos" if sys.platform == "darwin" else "linux"
        member = "hallucheck.app" if sys.platform == "darwin" else "hallucheck"
        archive = shutil.make_archive(str(dist_dir / f"hallucheck-{os_name}-{arch}"), "gztar", root_dir=dist_dir, base_dir=member)
        print(f"📦 배포 파일: {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
