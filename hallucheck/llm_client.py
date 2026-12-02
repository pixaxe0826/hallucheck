"""통합 LLM 클라이언트: 모델 이름에 따라 OpenAI(gpt-*, o*)와 Google Gemini(gemini-*)를 자동 분기한다.

또한 GUI 설정창에서 API 키 연결을 테스트하고 사용 가능한 모델 목록을 실시간 조회하는 도우미를 제공한다.
"""
from __future__ import annotations

import json
from typing import Any

from .config import get_gemini_api_key, get_openai_api_key

PRESET_OPENAI_MODELS = [
    "gpt-6-luna",
    "gpt-6.1-terra",
    "gpt-6.1-sol",
    "gpt-6-astra",
    "gpt-5.6-luna",
    "gpt-5.6-terra",
    "gpt-5.6-sol",
]

PRESET_GEMINI_MODELS = [
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gemini-3.8-flash",
    "gemini-3.1-pro-preview",
]

ALL_PRESET_MODELS = PRESET_OPENAI_MODELS + PRESET_GEMINI_MODELS


def is_gemini_model(model: str) -> bool:
    m = (model or "").strip().lower()
    return m.startswith("gemini") or m.startswith("models/gemini")


def normalize_gemini_model_id(model: str) -> str:
    m = (model or "").strip()
    if m.lower().startswith("models/"):
        return m.split("/", 1)[1]
    return m


def make_openai_client(api_key: str | None = None) -> Any:
    from openai import OpenAI

    key = (api_key if api_key is not None else get_openai_api_key()).strip()
    if not key:
        raise RuntimeError("OpenAI API 키가 설정되지 않았습니다. [⚙️ 설정] 창에서 입력해 주세요.")
    return OpenAI(api_key=key)


def make_gemini_client(api_key: str | None = None) -> Any:
    from google import genai

    key = (api_key if api_key is not None else get_gemini_api_key()).strip()
    if not key:
        raise RuntimeError("Gemini API 키가 설정되지 않았습니다. [⚙️ 설정] 창에서 입력해 주세요.")
    return genai.Client(api_key=key)


def generate_gemini_json(
    model: str,
    instructions: str,
    user_input: str,
    schema: dict,
    gemini_client: Any = None,
) -> dict:
    """Google GenAI SDK의 response_json_schema를 사용해 엄격한 JSON 출력을 생성한다."""
    from google.genai import types

    client = gemini_client or make_gemini_client()
    clean_model = normalize_gemini_model_id(model)
    resp = client.models.generate_content(
        model=clean_model,
        contents=user_input,
        config=types.GenerateContentConfig(
            system_instruction=instructions,
            response_mime_type="application/json",
            response_json_schema=schema,
        ),
    )
    raw = (resp.text or "").strip()
    return json.loads(raw)


def fetch_available_models(provider: str, api_key: str) -> list[str]:
    """입력된 API 키로 실제 서버에 질의해 키 유효성을 검증하고 텍스트/추론용 모델 ID 목록을 반환한다."""
    prov = provider.strip().lower()
    key = api_key.strip()
    if not key:
        raise ValueError("API 키를 먼저 입력해 주세요.")

    if prov == "openai":
        client = make_openai_client(key)
        skip_tokens = ("whisper", "tts", "dall-e", "embedding", "moderation", "realtime", "audio", "image", "transcribe", "babbage", "davinci")
        out: list[str] = []
        for m in client.models.list():
            mid = getattr(m, "id", "")
            low = mid.lower()
            if not mid or any(s in low for s in skip_tokens):
                continue
            if low.startswith(("gpt-", "o1", "o3", "o4")):
                out.append(mid)
        return sorted(set(out), reverse=True)

    if prov == "gemini":
        client = make_gemini_client(key)
        skip_tokens = ("embedding", "imagen", "veo", "aqa", "tts", "vision-latest")
        out_g: list[str] = []
        for m in client.models.list():
            name = getattr(m, "name", "") or ""
            actions = getattr(m, "supported_actions", None) or []
            clean = normalize_gemini_model_id(name)
            low = clean.lower()
            if not low.startswith("gemini") or any(s in low for s in skip_tokens):
                continue
            if actions and "generateContent" not in actions:
                continue
            out_g.append(clean)
        return sorted(set(out_g), reverse=True)

    raise ValueError(f"알 수 없는 제공자: {provider}")
