"""파이프라인에서 주고받는 데이터 구조."""
from __future__ import annotations

from dataclasses import dataclass, field

VERDICTS = ("supported", "partially_supported", "refuted", "insufficient", "error")

ICON = {
    "supported": "✅",
    "partially_supported": "🟡",
    "refuted": "❌",
    "insufficient": "❓",
    "error": "⚠️",
}

LABEL = {
    "supported": "근거 있음",
    "partially_supported": "일부만 맞음",
    "refuted": "근거와 충돌",
    "insufficient": "근거 부족",
    "error": "오류",
}


@dataclass
class Claim:
    claim: str   # 문맥 없이도 이해되는 독립적인 사실 주장
    span: str    # 원문에서 그대로 복사한 해당 구간 (하이라이트용)
    input_location: str | None = None


@dataclass
class Source:
    url: str
    title: str
    quote: str


@dataclass
class Evidence:
    summary: str
    sources: list[Source] = field(default_factory=list)


@dataclass
class Verdict:
    verdict: str
    confidence: float
    explanation: str
    correction: str | None
    used_sources: list[int] = field(default_factory=list)  # 1부터 시작하는 출처 번호
    routed_model: str | None = None
    route_reason: str | None = None


@dataclass
class ClaimResult:
    claim: Claim
    evidence: Evidence
    verdict: Verdict


@dataclass
class CheckReport:
    text: str
    results: list[ClaimResult]
    created_at: str
    elapsed: float
    models: str

    def counts(self) -> dict[str, int]:
        out = {k: 0 for k in VERDICTS}
        for r in self.results:
            out[r.verdict.verdict] = out.get(r.verdict.verdict, 0) + 1
        return out
