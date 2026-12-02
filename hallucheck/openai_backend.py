"""실제 API 백엔드: OpenAI(주장 분해·검색·판정) + 선택적으로 Gemini(검색)."""
from __future__ import annotations

import json
import os
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from .config import Settings, get_gemini_api_key, get_openai_api_key, has_any_llm_api_key
from .llm_client import (
    generate_gemini_json,
    is_gemini_model,
    make_gemini_client,
    make_openai_client,
    normalize_gemini_model_id,
)
from .models import Claim, Evidence, Source, Verdict, VERDICTS
from .router import TerraModelRouter, reasoning_kwargs_for_model

# ──────────────────────────── 프롬프트 ────────────────────────────

EXTRACT_INSTRUCTIONS = """너는 팩트체크용 주장 추출기다. 입력은 AI 어시스턴트의 답변이다(앞에 사용자 질문이 붙어 있을 수도 있다).
답변에서 외부 자료로 참/거짓을 확인할 수 있는 '사실 주장'만 뽑아라.

규칙:
- 하나의 주장에는 하나의 사실만 담는다(원자적 주장).
- 각 claim은 문맥 없이 읽어도 이해되도록 대명사·생략을 풀어 쓴다. (예: "그는 1995년에 설립했다" → "제프 베이조스는 아마존을 1994년에 설립했다"처럼 주어를 명시)
- 숫자, 날짜, 고유명사, 인용, 출처/논문/URL, 버전·사양·가격 같은 구체적 정보를 우선한다.
- 의견, 추천, 감상, 가정, 일반 조언, 코드 자체, 너무 당연한 상식은 제외한다.
- span에는 해당 주장이 나온 원문 구간을 '한 글자도 바꾸지 말고' 그대로 복사한다(짧게, 한 문장 이내).
- claim은 원문과 같은 언어로 쓴다.
- 중요한 순서대로 최대 {max_claims}개."""

EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "claim": {"type": "string"},
                    "span": {"type": "string"},
                },
                "required": ["claim", "span"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["claims"],
    "additionalProperties": False,
}

SEARCH_INSTRUCTIONS = """너는 중립적인 팩트체크 리서처다. 주어진 주장에 대해 웹을 검색해 '뒷받침하는 근거'와 '반박하는 근거'를 모두 찾아라.

규칙:
- 주장이 맞다고 가정하지 마라. 찬반 근거를 모두 찾는다.
- 공식 문서, 1차 출처, 신뢰할 수 있는 매체를 우선한다.
- 근거 하나당 글머리표 한 줄로 쓰고, 출처 원문의 핵심 문장을 큰따옴표로 직접 인용한 뒤 그 출처를 인용(citation)한다.
- 숫자·날짜가 있으면 출처의 정확한 값을 인용한다.
- 관련 근거를 찾지 못했으면 솔직하게 "관련 근거를 찾지 못함"이라고 쓴다.
- 참/거짓 판정은 하지 마라. 근거만 정리한다.
- 한국어로 정리하되 인용문은 원문 언어 그대로 둔다."""

JUDGE_INSTRUCTIONS = """너는 엄격한 팩트체크 판정관이다. '주장'과 리서처가 모은 '근거'만 보고 판정하라.

판정 기준:
- supported: 신뢰할 만한 근거가 주장의 핵심 내용을 직접 뒷받침한다.
- partially_supported: 큰 줄기는 맞지만 숫자·날짜·범위 등 세부가 틀리거나 과장됐다.
- refuted: 근거가 주장과 명백히 충돌한다.
- insufficient: 근거가 없거나, 간접적이거나, 주장을 판단하기에 부족하다.

중요:
- 너의 사전 지식만으로 supported 판정을 내리지 마라. 근거에 없으면 insufficient다.
- '근거 없음'은 '거짓'이 아니다. 반박 근거가 있을 때만 refuted다.
- explanation은 한국어 1~2문장으로, 어떤 출처의 어떤 내용 때문인지 밝힌다.
- correction은 partially_supported/refuted일 때 근거에 기반한 올바른 내용을 쓰고, 아니면 null.
- used_sources에는 판정에 실제로 쓴 출처 번호(1부터)를 넣는다.
- confidence는 0~1 사이 판정 확신도."""

JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": [v for v in VERDICTS if v != "error"]},
        "confidence": {"type": "number"},
        "explanation": {"type": "string"},
        "correction": {"type": ["string", "null"]},
        "used_sources": {"type": "array", "items": {"type": "integer"}},
    },
    "required": ["verdict", "confidence", "explanation", "correction", "used_sources"],
    "additionalProperties": False,
}

# ──────────────────────────── 유틸 ────────────────────────────

_MD_CITE = re.compile(r"\(\s*\[[^\]]*\]\([^)]*\)\s*\)|\[[^\]]*\]\(https?://[^)]*\)")


def clean_url(url: str) -> str:
    """utm_* 추적 파라미터 제거."""
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not k.lower().startswith("utm_")]
    return urlunparse(p._replace(query=urlencode(q)))


def line_at(text: str, index: int) -> str:
    """index가 속한 줄(글머리표 한 개)을 꺼내 마크다운 인용 링크를 지운다."""
    index = max(0, min(index, len(text) - 1)) if text else 0
    start = text.rfind("\n", 0, index) + 1
    end = text.find("\n", index)
    line = text[start: end if end != -1 else len(text)]
    line = _MD_CITE.sub("", line)
    return line.strip().lstrip("-*•· ").strip()


def _reasoning_kwargs(model: str, effort: str) -> dict:
    return reasoning_kwargs_for_model(model, effort)


# ──────────────────────────── 백엔드 ────────────────────────────

class OpenAIBackend:
    def __init__(self, settings: Settings):
        if not has_any_llm_api_key():
            raise RuntimeError("OpenAI 또는 Gemini API 키가 없습니다. 오버레이의 [⚙️ 설정] 창이나 .env 파일에서 설정해 주세요.")
        self.s = settings
        self.client = make_openai_client() if get_openai_api_key() else None
        self._gemini_client = make_gemini_client() if get_gemini_api_key() else None
        self._router = TerraModelRouter(self.client, settings, gemini_client=self._gemini_client)
        self._gemini = None
        use_gem_search = (
            settings.search_provider == "gemini"
            or is_gemini_model(settings.search_model)
            or (self.client is None and self._gemini_client is not None)
        )
        if use_gem_search:
            g_search_model = settings.search_model if is_gemini_model(settings.search_model) else settings.gemini_model
            self._gemini = _GeminiSearch(g_search_model, client=self._gemini_client)

    def describe(self) -> str:
        search = f"gemini:{self._gemini.model}" if self._gemini else f"openai:{self.s.search_model}"
        if getattr(self, "_router", None) and self.s.dynamic_routing:
            judge_desc = f"동적라우팅({self.s.terra_model}→{self.s.luna_model}/{self.s.terra_model}/{self.s.sol_model})"
        else:
            judge_desc = self.s.judge_model
        return f"분해={self.s.extract_model} · 검색={search} · 판정={judge_desc}"

    def _json(self, model: str, instructions: str, user_input: str, name: str, schema: dict) -> dict:
        if is_gemini_model(model):
            return generate_gemini_json(
                model,
                instructions,
                user_input,
                schema,
                gemini_client=getattr(self, "_gemini_client", None),
            )
        if self.client is None:
            raise RuntimeError(f"'{model}' 모델 호출에는 OpenAI API 키가 필요합니다. [⚙️ 설정]에서 키를 입력하거나 Gemini 모델로 변경하세요.")
        resp = self.client.responses.create(
            model=model,
            instructions=instructions,
            input=user_input,
            text={"format": {"type": "json_schema", "name": name, "schema": schema, "strict": True}},
            **_reasoning_kwargs(model, self.s.reasoning_effort),
        )
        return json.loads(resp.output_text)

    # ① 주장 분해
    def extract_claims(self, text: str) -> list[Claim]:
        data = self._json(
            self.s.extract_model,
            EXTRACT_INSTRUCTIONS.format(max_claims=self.s.max_claims),
            text,
            "claims",
            EXTRACT_SCHEMA,
        )
        return [Claim(c["claim"].strip(), c["span"].strip()) for c in data["claims"] if c["claim"].strip()]

    # ② 근거 검색
    def search(self, claim: str) -> Evidence:
        if self._gemini:
            return self._gemini.search(claim)
        resp = self.client.responses.create(
            model=self.s.search_model,
            instructions=SEARCH_INSTRUCTIONS,
            input=f"주장: {claim}",
            tools=[{"type": "web_search", "search_context_size": "medium"}],
            **_reasoning_kwargs(self.s.search_model, self.s.reasoning_effort),
        )
        sources: list[Source] = []
        seen: set[str] = set()
        for item in resp.output:
            if getattr(item, "type", None) != "message":
                continue
            for content in item.content:
                if getattr(content, "type", None) != "output_text":
                    continue
                for ann in content.annotations or []:
                    if getattr(ann, "type", None) != "url_citation":
                        continue
                    url = clean_url(ann.url)
                    if url in seen:
                        continue
                    seen.add(url)
                    sources.append(Source(url=url, title=ann.title or url, quote=line_at(content.text, ann.start_index)))
        return Evidence(summary=_MD_CITE.sub("", resp.output_text).strip(), sources=sources)

    # ③ 판정 (Terra 라우터가 근거 복잡도에 따라 luna / terra / sol 선택)
    def judge(self, claim: str, evidence: Evidence) -> Verdict:
        if evidence.sources:
            src = "\n".join(
                f"[{i}] {s.title} ({s.url})\n    인용: {s.quote}" for i, s in enumerate(evidence.sources, 1)
            )
        else:
            src = "(출처 없음)"
        user_input = f"## 주장\n{claim}\n\n## 리서처 정리\n{evidence.summary or '(없음)'}\n\n## 출처 목록\n{src}"

        router = getattr(self, "_router", None)
        if router is not None and self.s.dynamic_routing:
            decision = router.route(
                claim=claim,
                passage=f"{evidence.summary}\n{src}",
                source_kind="web_evidence",
                locator_desc=f"웹 출처 {len(evidence.sources)}건",
            )
            chosen_model = decision.model
            routed_model: str | None = decision.model
            route_reason: str | None = decision.reason
        else:
            chosen_model = self.s.judge_model
            routed_model = None
            route_reason = None

        d = self._json(chosen_model, JUDGE_INSTRUCTIONS, user_input, "verdict", JUDGE_SCHEMA)
        n = len(evidence.sources)
        return Verdict(
            verdict=d["verdict"],
            confidence=max(0.0, min(1.0, float(d["confidence"]))),
            explanation=d["explanation"].strip(),
            correction=(d.get("correction") or None),
            used_sources=[i for i in d["used_sources"] if 1 <= i <= n],
            routed_model=routed_model,
            route_reason=route_reason,
        )


class _GeminiSearch:
    """Gemini + Google 검색 그라운딩으로 근거 수집. `pip install google-genai` 필요."""

    def __init__(self, model: str, client: Any = None):
        try:
            from google.genai import types
        except ImportError as e:  # pragma: no cover
            raise RuntimeError("Gemini 검색을 쓰려면 `pip install google-genai`가 필요합니다.") from e
        self.types = types
        self.client = client or make_gemini_client()
        self.model = normalize_gemini_model_id(model)

    def search(self, claim: str) -> Evidence:
        t = self.types
        resp = self.client.models.generate_content(
            model=self.model,
            contents=f"{SEARCH_INSTRUCTIONS}\n\n주장: {claim}",
            config=t.GenerateContentConfig(tools=[t.Tool(google_search=t.GoogleSearch())]),
        )
        gm = resp.candidates[0].grounding_metadata if resp.candidates else None
        chunks = (gm.grounding_chunks or []) if gm else []
        quotes: dict[int, str] = {}
        for sup in (gm.grounding_supports or []) if gm else []:
            for idx in sup.grounding_chunk_indices or []:
                quotes.setdefault(idx, sup.segment.text if sup.segment else "")
        sources = [
            Source(url=c.web.uri, title=c.web.title or c.web.uri, quote=quotes.get(i, ""))
            for i, c in enumerate(chunks)
            if getattr(c, "web", None)
        ]
        return Evidence(summary=resp.text or "", sources=sources)
