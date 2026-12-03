"""클립보드 변경 감시자 (방식 ②: 복사 버튼 클릭 시 자동 검증).

특징:
- Win32 `GetClipboardSequenceNumber()`를 사용해 평상시 클립보드를 전혀 열거나 잠그지 않는다
  (다른 앱의 복사·붙여넣기와 충돌 0, CPU 부하 거의 0).
- 시작 시점의 기존 클립보드 내용은 건너뛰고, 실행 이후 새로 복사(📋 / Ctrl+C)된 텍스트만 감지한다.
- 동일 텍스트 중복 실행 방지(해시 비교) 및 짧은 단어·단순 URL·단순 파일경로 오작동 필터를 포함한다.
"""
from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass

from .citations import is_web_reference, parse_citations_regex
from .desktop import get_clipboard_text, get_clipboard_sequence_number

AUTO_MODES = (
    "local_auto",       # 로컬 인용이 있으면 즉시 자동 검증, 일반 답변은 원클릭 대기 (기본·추천: API 오남용 방지)
    "all_auto",         # 로컬 인용은 로컬 검증, 인용 없는 답변(문장형)도 웹 검증까지 완전 자동 실행
    "local_det_only",   # 로컬 인용 자동 검증 (100% 로컬 결정적 모드 — API 비용 0원)
)

FEEDBACK_PROMPT_MARKER = "[hallucheck 검증 피드백]"
_SINGLE_URL_RE = re.compile(r"^https?://\S+$", re.I)
_SINGLE_PATH_RE = re.compile(r"^(?:[A-Za-z]:[\\/][^\n\r]+|\\\\[^\n\r]+)$")


@dataclass
class ClipboardCandidate:
    text: str
    digest: str
    has_local_citations: bool
    citation_count: int
    recommended_action: str     # "run_local" | "run_web" | "prompt_manual" | "ignore"
    reason: str


def text_digest(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8", errors="replace")).hexdigest()[:16]


def classify_clipboard_text(text: str, auto_mode: str = "local_auto") -> ClipboardCandidate:
    """복사된 텍스트가 AI 답변 검증 대상인지 분류한다."""
    cleaned = text.strip()
    digest = text_digest(cleaned)

    if len(cleaned) < 15:
        return ClipboardCandidate(cleaned, digest, False, 0, "ignore", "너무 짧은 텍스트 (15자 미만)")
    if cleaned.startswith(FEEDBACK_PROMPT_MARKER) or FEEDBACK_PROMPT_MARKER in cleaned[:120]:
        return ClipboardCandidate(cleaned, digest, False, 0, "ignore", "hallucheck 자체 생성 피드백 프롬프트 (재검증 제외)")
    if _SINGLE_URL_RE.match(cleaned):
        return ClipboardCandidate(cleaned, digest, False, 0, "ignore", "단일 URL 복사")
    if _SINGLE_PATH_RE.match(cleaned):
        return ClipboardCandidate(cleaned, digest, False, 0, "ignore", "단일 파일 경로 복사")

    all_citations = parse_citations_regex(cleaned, include_uncited=False, include_web=True)
    web_count = sum(is_web_reference(c.file_ref) for c in all_citations)
    if web_count and auto_mode in ("mixed_auto", "all_auto"):
        return ClipboardCandidate(cleaned, digest, any(not is_web_reference(c.file_ref) for c in all_citations),
                                  len(all_citations), "run_mixed", f"로컬·웹 인용 {len(all_citations)}건 감지됨")
    citations = parse_citations_regex(cleaned, include_uncited=False)
    cite_count = len(citations)
    has_local = cite_count > 0

    if has_local:
        return ClipboardCandidate(
            text=cleaned,
            digest=digest,
            has_local_citations=True,
            citation_count=cite_count,
            recommended_action="run_local",
            reason=f"로컬 파일 인용 {cite_count}건 감지됨",
        )

    # 로컬 인용이 없는 텍스트
    looks_like_prose = len(cleaned) >= 60 and (" " in cleaned) and any(
        p in cleaned for p in ("다.", "요.", "니다", ". ", "\n- ", "\n1.")
    )
    if auto_mode == "all_auto" and looks_like_prose:
        return ClipboardCandidate(
            text=cleaned,
            digest=digest,
            has_local_citations=False,
            citation_count=0,
            recommended_action="run_web",
            reason="일반 답변 감지됨 → 웹 검색 팩트체크 자동 실행",
        )

    if len(cleaned) >= 25:
        return ClipboardCandidate(
            text=cleaned,
            digest=digest,
            has_local_citations=False,
            citation_count=0,
            recommended_action="prompt_manual",
            reason="복사 감지됨 (로컬 인용 표기 없음 — 원하면 아래 버튼으로 검증)",
        )

    return ClipboardCandidate(cleaned, digest, False, 0, "ignore", "검증 대상 아님")


class ClipboardTracker:
    """시퀀스 번호 변화 + 디바운스 + 해시 중복 제거를 관리하는 상태기."""

    def __init__(
        self,
        seq_fn=get_clipboard_sequence_number,
        read_fn=get_clipboard_text,
        debounce_sec: float = 0.15,
    ):
        self._seq_fn = seq_fn
        self._read_fn = read_fn
        self._debounce_sec = debounce_sec
        self._last_seq: int = 0
        self.reset_baseline()
        self._pending_seq: int | None = None
        self._pending_since: float = 0.0
        self._last_digest: str = ""

    def reset_baseline(self) -> None:
        try:
            self._last_seq = self._seq_fn()
        except (RuntimeError, OSError):
            pass
        self._pending_seq = None

    def mark_processed(self, digest: str) -> None:
        self._last_digest = digest

    def poll(self, now: float | None = None) -> str | None:
        """주기적으로(예: 150ms마다) 호출. 새 텍스트가 안정화되면 문자열을 반환하고, 아니면 None."""
        now = time.monotonic() if now is None else now
        try:
            cur_seq = self._seq_fn()
        except (RuntimeError, OSError):
            return None
        if cur_seq != self._last_seq:
            if self._pending_seq != cur_seq:
                self._pending_seq = cur_seq
                self._pending_since = now
                return None
            if now - self._pending_since < self._debounce_sec:
                return None
            # 디바운스 통과 → 클립보드 읽기
            self._last_seq = cur_seq
            self._pending_seq = None
            try:
                txt = self._read_fn()
            except Exception:
                return None
            cleaned = (txt or "").strip()
            if not cleaned:
                return None
            dg = text_digest(cleaned)
            if dg == self._last_digest:
                return None
            self._last_digest = dg
            return cleaned
        return None
