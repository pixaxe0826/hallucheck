"""설정: 환경변수 / .env 파일에서 읽고, GUI 설정창에서 변경한 값을 .env에 안전하게 저장한다."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path


def is_frozen() -> bool:
    """PyInstaller 등으로 패키징된 단일 실행파일(.exe) 환경인지 여부."""
    return bool(getattr(sys, "frozen", False))


def resolve_data_root() -> Path:
    """소스 실행 시에는 프로젝트 루트, 단일 EXE 실행 시에는 포터블(.env 인접) 또는 %LOCALAPPDATA%/hallucheck 반환."""
    if is_frozen():
        exe_dir = Path(sys.executable).resolve().parent
        if (exe_dir / ".env").exists():
            return exe_dir
        if sys.platform == "darwin":
            base = Path.home() / "Library" / "Application Support"
        elif sys.platform == "win32":
            local_app = os.environ.get("LOCALAPPDATA")
            base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
        else:
            xdg = Path(os.environ.get("XDG_DATA_HOME", ""))
            base = xdg if xdg.is_absolute() else Path.home() / ".local" / "share"
        return base / "hallucheck"
    return Path(__file__).resolve().parent.parent


ROOT = resolve_data_root()
DEFAULT_ENV_PATH = ROOT / ".env"


def load_dotenv(path: Path = DEFAULT_ENV_PATH) -> None:
    """.env 로더. 비어 있지 않은 값은 환경변수에 반영하고, 빈 값(예: OPENAI_API_KEY=)은 기존 시스템 환경변수를 덮어쓰지 않는다."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        k = key.strip()
        v = value.strip().strip('"').strip("'")
        if v:
            os.environ[k] = v
        else:
            os.environ.setdefault(k, "")


def save_env_values(updates: dict[str, str], path: Path = DEFAULT_ENV_PATH) -> Path:
    """주어진 키-값 쌍들을 .env 파일(주석·기존 줄 보존)과 현재 프로세스 os.environ에 즉시 반영한다."""
    existing_lines: list[str] = []
    if path.exists():
        existing_lines = path.read_text(encoding="utf-8").splitlines()
    elif (ROOT / ".env.example").exists():
        existing_lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()

    remaining = dict(updates)
    new_lines: list[str] = []

    for raw in existing_lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in remaining:
                val = remaining.pop(k)
                new_lines.append(f"{k}={val}")
                continue
        # 주석 처리되어 있던 선택 항목(예: '# GEMINI_API_KEY=')도 값이 들어오면 활성화
        if stripped.startswith("#") and "=" in stripped[1:]:
            k_comment = stripped.lstrip("#").strip().split("=", 1)[0].strip()
            if k_comment in remaining and remaining[k_comment]:
                val = remaining.pop(k_comment)
                new_lines.append(f"{k_comment}={val}")
                continue
        new_lines.append(raw)

    for k, val in remaining.items():
        new_lines.append(f"{k}={val}")

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(new_lines).rstrip() + "\n", encoding="utf-8")

    # 현재 실행 중인 프로세스에도 즉시 반영
    for k, val in updates.items():
        if val != "":
            os.environ[k] = val
        elif k.startswith("HC_"):
            os.environ.pop(k, None)

    return path


def get_openai_api_key() -> str:
    return os.environ.get("OPENAI_API_KEY", "").strip()


def get_gemini_api_key() -> str:
    return (os.environ.get("GEMINI_API_KEY", "").strip() or os.environ.get("GOOGLE_API_KEY", "").strip())


def has_any_llm_api_key() -> bool:
    return bool(get_openai_api_key() or get_gemini_api_key())


def _env(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


def _env_bool(name: str, default: bool) -> bool:
    val = os.environ.get(name, "").strip().lower()
    if not val:
        return default
    return val not in ("0", "false", "no", "off")


@dataclass
class Settings:
    extract_model: str      # 주장 분해 (기본: gpt-6-luna 또는 gemini)
    search_model: str       # 웹 근거 검색
    judge_model: str        # 고정 판정 모델 (동적 라우팅 꺼짐 시 사용)
    search_provider: str    # "openai" | "gemini" | "auto"
    gemini_model: str       # Gemini 검색 기본 모델
    reasoning_effort: str   # "none", "low", "medium", "high"
    max_claims: int
    max_workers: int
    hotkey: str
    report_dir: Path
    local_hotkey: str = "ctrl+alt+j"
    luna_model: str = "gpt-6-luna"          # 경량/고속 티어 (OpenAI 또는 Gemini 모델 ID 모두 가능)
    terra_model: str = "gpt-6.1-terra"      # 표준/라우터 티어 (OpenAI 또는 Gemini 모델 ID 모두 가능)
    sol_model: str = "gpt-6.1-sol"          # 고난도 코드·문서 티어 (OpenAI 또는 Gemini 모델 ID 모두 가능)
    dynamic_routing: bool = True
    auto_watch: bool = False
    ui_scale: str = "auto"                  # "auto" | "0.9" | "1.0" | "1.15" | "1.3" | "1.5"

    @classmethod
    def from_env(cls, env_path: Path = DEFAULT_ENV_PATH) -> "Settings":
        load_dotenv(env_path)
        # 만약 OpenAI 키는 없고 Gemini 키만 등록된 상태인데 모델 설정이 비어 있으면 Gemini 기본 프리셋 자동 선택!
        only_gemini = bool(get_gemini_api_key()) and not bool(get_openai_api_key())
        def_luna = "gemini-2.5-flash-lite" if only_gemini else "gpt-6-luna"
        def_terra = "gemini-2.5-flash" if only_gemini else "gpt-6.1-terra"
        def_sol = "gemini-2.5-pro" if only_gemini else "gpt-6.1-sol"
        def_search_prov = "gemini" if only_gemini else "openai"

        luna = _env("HC_LUNA_MODEL", def_luna)
        terra = _env("HC_TERRA_MODEL", def_terra)
        sol = _env("HC_SOL_MODEL", def_sol)
        return cls(
            extract_model=_env("HC_EXTRACT_MODEL", luna),
            search_model=_env("HC_SEARCH_MODEL", luna),
            judge_model=_env("HC_JUDGE_MODEL", terra),
            search_provider=_env("HC_SEARCH_PROVIDER", def_search_prov).lower(),
            gemini_model=_env("HC_GEMINI_MODEL", "gemini-2.5-flash"),
            reasoning_effort=_env("HC_REASONING_EFFORT", "low").lower(),
            max_claims=int(_env("HC_MAX_CLAIMS", "12")),
            max_workers=int(_env("HC_MAX_WORKERS", "6")),
            hotkey=_env("HC_HOTKEY", "ctrl+alt+h"),
            report_dir=Path(_env("HC_REPORT_DIR", str(ROOT / "reports"))),
            local_hotkey=_env("HC_LOCAL_HOTKEY", "ctrl+alt+j"),
            luna_model=luna,
            terra_model=terra,
            sol_model=sol,
            dynamic_routing=_env_bool("HC_DYNAMIC_ROUTING", True),
            auto_watch=_env_bool("HC_AUTO_WATCH", False),
            ui_scale=_env("HC_UI_SCALE", "auto").lower(),
        )
