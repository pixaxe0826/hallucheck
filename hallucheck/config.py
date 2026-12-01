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


@dataclass
class Settings:
    extract_model: str      # 주장 분해
    search_model: str       # 근거 검색 (OpenAI web_search)
    judge_model: str        # 판정
    search_provider: str    # "openai" | "gemini"
    gemini_model: str
    reasoning_effort: str   # "", "minimal", "low", "medium", "high"
    max_claims: int
    max_workers: int
    hotkey: str
    report_dir: Path
    local_hotkey: str = "ctrl+alt+j"

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        return cls(
            extract_model=_env("HC_EXTRACT_MODEL", "gpt-5.4-mini"),
            search_model=_env("HC_SEARCH_MODEL", "gpt-5.4-mini"),
            judge_model=_env("HC_JUDGE_MODEL", "gpt-5.4"),
            search_provider=_env("HC_SEARCH_PROVIDER", "openai").lower(),
            gemini_model=_env("HC_GEMINI_MODEL", "gemini-2.5-flash"),
            reasoning_effort=_env("HC_REASONING_EFFORT", "low").lower(),
            max_claims=int(_env("HC_MAX_CLAIMS", "12")),
            max_workers=int(_env("HC_MAX_WORKERS", "6")),
            hotkey=_env("HC_HOTKEY", "ctrl+alt+h"),
            report_dir=Path(_env("HC_REPORT_DIR", str(ROOT / "reports"))),
            local_hotkey=_env("HC_LOCAL_HOTKEY", "ctrl+alt+j"),
        )
