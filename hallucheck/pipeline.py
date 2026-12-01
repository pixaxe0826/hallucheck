"""검증 파이프라인: ① 주장 분해 → ② 주장별 근거 검색 → ③ 판정 (②③은 병렬)."""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Callable, Protocol

from .config import Settings
from .models import ICON, CheckReport, Claim, ClaimResult, Evidence, Verdict


class Backend(Protocol):
    def describe(self) -> str: ...
    def extract_claims(self, text: str) -> list[Claim]: ...
    def search(self, claim: str) -> Evidence: ...
    def judge(self, claim: str, evidence: Evidence) -> Verdict: ...


def make_backend(settings: Settings, mock: bool = False) -> Backend:
    if mock:
        from .mock_backend import MockBackend
        return MockBackend()
    from .openai_backend import OpenAIBackend
    return OpenAIBackend(settings)


def run_check(
    text: str,
    settings: Settings,
    backend: Backend | None = None,
    progress: Callable[[str], None] = print,
) -> CheckReport:
    text = text.strip()
    if not text:
        raise ValueError("검증할 텍스트가 비어 있습니다.")
    backend = backend or make_backend(settings)
    t0 = time.time()

    progress("① 주장 분해 중...")
    claims = backend.extract_claims(text)[: settings.max_claims]
    progress(f"   → 검증할 사실 주장 {len(claims)}개")

    def work(c: Claim) -> ClaimResult:
        try:
            ev = backend.search(c.claim)
        except Exception as e:  # 검색 실패해도 나머지는 계속
            ev = Evidence(summary="", sources=[])
            v = Verdict("error", 0.0, f"근거 검색 중 오류: {e}", None, [])
        else:
            try:
                v = backend.judge(c.claim, ev)
            except Exception as e:
                v = Verdict("error", 0.0, f"판정 중 오류: {e}", None, [])
        progress(f"   {ICON.get(v.verdict, '?')} {c.claim[:70]}")
        return ClaimResult(c, ev, v)

    if claims:
        progress("② 근거 검색 + ③ 판정 중... (주장별 병렬)")
        with ThreadPoolExecutor(max_workers=max(1, settings.max_workers)) as ex:
            results = list(ex.map(work, claims))
    else:
        results = []

    return CheckReport(
        text=text,
        results=results,
        created_at=datetime.now().isoformat(timespec="seconds"),
        elapsed=time.time() - t0,
        models=backend.describe(),
    )
