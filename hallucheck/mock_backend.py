"""API 호출 없이 리포트 화면을 미리 보거나 테스트할 때 쓰는 가짜 백엔드."""
from __future__ import annotations

import re

from .models import Claim, Evidence, Source, Verdict


class MockBackend:
    def describe(self) -> str:
        return "mock (API 호출 없음)"

    def extract_claims(self, text: str) -> list[Claim]:
        sentences = [s.strip() for s in re.split(r"(?<=[.!?。])\s+|\n+", text) if len(s.strip()) > 8]
        return [Claim(claim=s, span=s) for s in sentences[:6]]

    def search(self, claim: str) -> Evidence:
        return Evidence(
            summary=f'- "{claim[:40]}..." 관련 예시 근거 (mock)',
            sources=[
                Source("https://example.com/a", "예시 출처 A", f'"{claim[:30]}" 와 관련된 인용문 (mock)'),
                Source("https://example.org/b", "예시 출처 B", "반대되는 내용의 인용문 (mock)"),
            ],
        )

    def judge(self, claim: str, evidence: Evidence) -> Verdict:
        kinds = ["supported", "partially_supported", "refuted", "insufficient"]
        v = kinds[sum(map(ord, claim)) % len(kinds)]
        return Verdict(
            verdict=v,
            confidence=0.7,
            explanation=f"mock 판정입니다 ({v}).",
            correction="올바른 내용 예시 (mock)" if v in ("partially_supported", "refuted") else None,
            used_sources=[1] if v != "insufficient" else [],
        )
