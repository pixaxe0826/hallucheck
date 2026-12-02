"""설정: 환경변수 / .env 파일에서 읽는다 (외부 의존성 없음)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """아주 단순한 .env 로더. 이미 설정된 환경변수는 덮어쓰지 않는다."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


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
    extract_model: str      # 주장 분해 (기본: gpt-6-luna)
    search_model: str       # 웹 근거 검색 (기본: gpt-6-luna)
    judge_model: str        # 기본 판정 / 라우터 비활성 시 판정 모델 (기본: gpt-6.1-terra)
    search_provider: str    # "openai" | "gemini"
    gemini_model: str
    reasoning_effort: str   # "none", "low", "medium", "high" 등
    max_claims: int
    max_workers: int
    hotkey: str
    report_dir: Path
    local_hotkey: str = "ctrl+alt+j"
    luna_model: str = "gpt-6-luna"
    terra_model: str = "gpt-6.1-terra"
    sol_model: str = "gpt-6.1-sol"
    dynamic_routing: bool = True
    auto_watch: bool = False  # 복사 자동 감시 기본값: 꺼짐(False)

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        luna = _env("HC_LUNA_MODEL", "gpt-6-luna")
        terra = _env("HC_TERRA_MODEL", "gpt-6.1-terra")
        sol = _env("HC_SOL_MODEL", "gpt-6.1-sol")
        return cls(
            extract_model=_env("HC_EXTRACT_MODEL", luna),
            search_model=_env("HC_SEARCH_MODEL", luna),
            judge_model=_env("HC_JUDGE_MODEL", terra),
            search_provider=_env("HC_SEARCH_PROVIDER", "openai").lower(),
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
        )
