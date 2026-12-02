"""Claude Desktop 설정(claude_desktop_config.json) 자동 등록 도우미.

일반 설치 경로(%APPDATA%\\Claude)와 Windows Store / MSIX 가상화 경로
(%LOCALAPPDATA%\\Packages\\Claude_*\\LocalCache\\Roaming\\Claude)를 모두 감지해 등록한다.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

from .config import ROOT, is_frozen


def find_claude_config_paths() -> list[Path]:
    """시스템에서 사용 중이거나 생성 가능한 Claude Desktop 설정 파일 경로들을 반환한다."""
    if sys.platform == "darwin":
        return [Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"]
    if sys.platform != "win32":
        xdg = Path(os.environ.get("XDG_CONFIG_HOME", ""))
        base = xdg if xdg.is_absolute() else Path.home() / ".config"
        return [base / "Claude" / "claude_desktop_config.json"]
    paths: list[Path] = []
    local_app = os.environ.get("LOCALAPPDATA")
    roaming_app = os.environ.get("APPDATA")

    # 1) Windows Store / MSIX 설치 경로 (실제 앱이 읽는 경로 우선!)
    if local_app:
        pkg_root = Path(local_app) / "Packages"
        if pkg_root.is_dir():
            for pkg in sorted(pkg_root.glob("Claude_*")):
                msix_claude = pkg / "LocalCache" / "Roaming" / "Claude"
                if (pkg / "LocalCache").exists():
                    paths.append(msix_claude / "claude_desktop_config.json")

    # 2) 기본 Roaming 설치 경로 (%APPDATA%\Claude\claude_desktop_config.json)
    if roaming_app:
        paths.append(Path(roaming_app) / "Claude" / "claude_desktop_config.json")
    else:
        paths.append(Path.home() / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json")

    # 중복 제거
    dedup: list[Path] = []
    for p in paths:
        if p not in dedup:
            dedup.append(p)
    return dedup


def build_mcp_server_entry(python_exe: str | None = None, repo_root: Path = ROOT) -> dict:
    if python_exe is None and is_frozen():
        exe_path = str(Path(sys.executable).resolve())
        return {
            "command": exe_path,
            "args": ["--mcp"],
            "env": {
                "PYTHONIOENCODING": "utf-8",
            },
        }
    py = python_exe or sys.executable
    root_str = str(repo_root.resolve())
    return {
        "command": py,
        "args": ["-m", "hallucheck.mcp_server"],
        "cwd": root_str,
        "env": {
            "PYTHONPATH": root_str,
            "PYTHONIOENCODING": "utf-8",
        },
    }


def install_claude_desktop_config(target_paths: list[Path] | None = None) -> list[Path]:
    """Claude Desktop 설정 파일에 hallucheck MCP 서버 항목을 병합·저장한다."""
    targets = target_paths if target_paths is not None else find_claude_config_paths()
    updated: list[Path] = []
    entry = build_mcp_server_entry()

    for cfg_path in targets:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        data: dict = {}
        if cfg_path.exists():
            raw = cfg_path.read_text(encoding="utf-8-sig").strip()
            if raw:
                data = json.loads(raw)
            bak = cfg_path.with_suffix(".json.bak")
            shutil.copy2(cfg_path, bak)

        if not isinstance(data.get("mcpServers"), dict):
            data["mcpServers"] = {}
        data["mcpServers"]["hallucheck"] = entry
        cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        updated.append(cfg_path)

    return updated
