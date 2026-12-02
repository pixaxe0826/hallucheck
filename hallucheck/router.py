"""동적 모델 라우터: Terra(gpt-6.1-terra)가 검증 대상의 특성과 난이도를 보고
Luna / Terra / Sol 중 최적의 판정 모델을 그때그때 선택한다.

라우팅 원칙:
- luna (gpt-6-luna): 짧고 직관적인 단일 사실·수치·날짜 대조
- terra (gpt-6.1-terra): 일반적인 문서(PDF·HWPX·DOCX·MD) 문단·표·조항의 요약/의역 대조 및 일반 웹 근거 종합
- sol (gpt-6.1-sol):
  1) 인용된 특정 코드 항목(함수·메서드·클래스·줄 구간) 내부의 복잡한 분기·수식·예외 로직을 추적해 확인해야 하는 경우
     (단, 전체 코드베이스 검증이나 코드 리뷰는 도구의 영역 밖이므로 수행하지 않음)
  2) 가져온 원본 문서 구간이 매우 크거나(대용량 섹션·다중 페이지), 다중 조건·예외 단서·복잡한 표 교차 계산이 필요한 경우
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from .config import Settings
from .llm_client import generate_gemini_json, is_gemini_model

TIERS = ("luna", "terra", "sol")

ROUTER_INSTRUCTIONS = """너는 팩트체크 및 문서·코드 인용 검증 시스템의 '모델 라우터'다.
검증할 '주장'과 가져온 '원본 근거 자료(미리보기 및 크기 정보)'를 보고, 최종 판정을 맡길 최적의 모델 티어(`luna`, `terra`, `sol`)를 결정하라.

선택 기준:
1. `luna` (경량·고속):
   - 단일 날짜, 연도, 이름, 단순 수치·용어 일치처럼 직관적이고 짧은 사실 대조
   - 근거 텍스트가 짧고 문맥 해석 난도가 낮은 경우
2. `terra` (표준 문서·일반 사실 주력):
   - 일반 문서(PDF, HWPX, DOCX, Markdown)의 문단·표·조항을 읽고 의역/요약된 주장의 참·거짓을 가리는 표준 검증
   - 여러 웹 검색 인용문을 종합해 판정하는 일반 팩트체크
   - 단순 상수·설정값만 확인하면 되는 짧은 코드 조각
3. `sol` (고난도 특정 코드 항목 · 대용량/복잡한 원본 문서 전용):
   - [복잡한 특정 코드 항목] 코드 파일에서 인용된 특정 함수·메서드·클래스·줄 구간 내부의 조건 분기, 수식, 상태 변화, 예외 처리 로직을 따라가야 주장이 맞는지 확인할 수 있는 경우
     *(주의: 파일/프로젝트 전체 코드 검증은 이 도구의 역할이 아니며, 오직 인용된 특정 항목의 동작·조건 확인이 복잡할 때만 선택)*
   - [대용량·고복잡도 원본 문서] 가져온 원본 문서 구간이 매우 길거나(예: 수천 자 이상의 대형 섹션/다중 페이지), 다중 예외 조항·복잡한 표 교차 비교 등 깊은 추론이 필요한 경우

반드시 JSON 스키마에 맞춰 `tier`와 짧은 한국어 선택 사유(`reason`, 35자 이내)만 출력하라."""

ROUTER_SCHEMA = {
    "type": "object",
    "properties": {
        "tier": {"type": "string", "enum": list(TIERS)},
        "reason": {"type": "string"},
    },
    "required": ["tier", "reason"],
    "additionalProperties": False,
}


@dataclass
class RouteDecision:
    tier: str       # "luna" | "terra" | "sol"
    model: str      # 실제 호출할 모델 ID
    reason: str     # 라우팅 사유


def reasoning_kwargs_for_model(model: str, effort: str) -> dict[str, Any]:
    """모델별 추론(reasoning.effort) 호환 파라미터 생성.
    특히 sol / astra 계열은 'none'을 지원하지 않으므로 최소 'low'로 자동 보정한다.
    """
    eff = (effort or "").strip().lower()
    if not eff:
        return {}
    if not re.match(r"^(gpt-5|gpt-6|o\d)", model):
        return {}
    m_low = model.lower()
    if ("sol" in m_low or "astra" in m_low) and eff in ("none", "minimal"):
        eff = "low"
    return {"reasoning": {"effort": eff}}


def _build_preview(text: str, head: int = 1400, tail: int = 800) -> str:
    if len(text) <= head + tail + 100:
        return text
    omitted = len(text) - head - tail
    return f"{text[:head]}\n\n... [중간 {omitted:,}자 생략] ...\n\n{text[-tail:]}"


class TerraModelRouter:
    """표준/라우터 모델(Terra 또는 Gemini Flash 등)을 사용해 건별로 luna / terra / sol 중 어떤 판정 모델을 부를지 결정한다."""

    def __init__(self, client: Any, settings: Settings, gemini_client: Any = None):
        self.client = client
        self.gemini_client = gemini_client
        self.settings = settings

    def model_for_tier(self, tier: str) -> str:
        if tier == "luna":
            return self.settings.luna_model
        if tier == "sol":
            return self.settings.sol_model
        return self.settings.terra_model

    def route(
        self,
        claim: str,
        passage: str,
        source_kind: str,
        locator_desc: str = "",
    ) -> RouteDecision:
        """검증 1건에 대해 최적의 판정 모델을 선택한다."""
        if not self.settings.dynamic_routing:
            return RouteDecision(tier="terra", model=self.settings.judge_model, reason="고정 판정 모델 설정")

        char_len = len(passage)
        line_cnt = passage.count("\n") + 1 if passage else 0
        preview = _build_preview(passage)

        router_input = (
            f"- 자료 종류: {source_kind}\n"
            f"- 인용 위치: {locator_desc or '(지정 없음)'}\n"
            f"- 가져온 원본 크기: {char_len:,}자 ({line_cnt:,}줄)\n"
            f"- 검증할 주장: {claim}\n\n"
            f"## 원본 근거 미리보기\n{preview or '(원본 없음)'}"
        )

        if is_gemini_model(self.settings.terra_model):
            try:
                data = generate_gemini_json(
                    self.settings.terra_model,
                    ROUTER_INSTRUCTIONS,
                    router_input,
                    ROUTER_SCHEMA,
                    gemini_client=self.gemini_client,
                )
                tier = data.get("tier", "terra")
                if tier not in TIERS:
                    tier = "terra"
                reason = (data.get("reason") or "").strip() or f"{tier} 선택"
                return RouteDecision(tier=tier, model=self.model_for_tier(tier), reason=reason)
            except Exception as e:
                return RouteDecision(
                    tier="terra",
                    model=self.settings.terra_model,
                    reason=f"라우터 폴백 ({type(e).__name__})",
                )

        try:
            resp = self._call_terra_router(router_input, effort="none")
        except Exception:
            try:
                # 일부 커스텀 모델이 effort='none'을 거부할 경우 'low'로 재시도
                resp = self._call_terra_router(router_input, effort="low")
            except Exception as e:
                return RouteDecision(
                    tier="terra",
                    model=self.settings.terra_model,
                    reason=f"라우터 폴백 ({type(e).__name__})",
                )

        try:
            data = json.loads(resp.output_text)
            tier = data.get("tier", "terra")
            if tier not in TIERS:
                tier = "terra"
            reason = (data.get("reason") or "").strip() or f"{tier} 선택"
            return RouteDecision(tier=tier, model=self.model_for_tier(tier), reason=reason)
        except Exception:
            return RouteDecision(tier="terra", model=self.settings.terra_model, reason="기본 표준 판정")

    def _call_terra_router(self, router_input: str, effort: str) -> Any:
        return self.client.responses.create(
            model=self.settings.terra_model,
            instructions=ROUTER_INSTRUCTIONS,
            input=router_input,
            text={"format": {"type": "json_schema", "name": "model_route", "schema": ROUTER_SCHEMA, "strict": True}},
            **reasoning_kwargs_for_model(self.settings.terra_model, effort),
        )
