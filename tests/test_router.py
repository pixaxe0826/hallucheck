"""동적 모델 라우터(Terra → Luna / Terra / Sol) 및 코드 범위 가드 테스트."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from hallucheck.config import Settings
from hallucheck.local_verifier import LocalLLMJudge, run_local_check
from hallucheck.permissions import PermissionManager
from hallucheck.router import TerraModelRouter, reasoning_kwargs_for_model


class FakeRouterClient:
    """첫 호출(model_route)은 Terra 라우터 응답, 두 번째 호출(local_verdict)은 선택된 모델 판정 응답을 반환."""

    def __init__(self, chosen_tier: str, reason: str, quote: str = "핵심 근거 문장입니다."):
        self.chosen_tier = chosen_tier
        self.reason = reason
        self.quote = quote
        self.calls: list[dict] = []
        self.responses = self

    def create(self, **kw):
        self.calls.append(kw)
        fmt_name = kw["text"]["format"]["name"]
        if fmt_name == "model_route":
            payload = {"tier": self.chosen_tier, "reason": self.reason}
        else:
            payload = {
                "verdict": "matched",
                "confidence": 0.94,
                "explanation": "원문 조항과 정확히 일치합니다.",
                "evidence_quote": self.quote,
                "diff_note": None,
            }
        return NS(output_text=json.dumps(payload, ensure_ascii=False))


class RouterTests(unittest.TestCase):
    def test_default_settings_use_gpt6_family(self) -> None:
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test"}, clear=False):
            for k in ("HC_EXTRACT_MODEL", "HC_SEARCH_MODEL", "HC_JUDGE_MODEL", "HC_LUNA_MODEL", "HC_TERRA_MODEL", "HC_SOL_MODEL"):
                os.environ.pop(k, None)
            s = Settings.from_env(Path(d) / ".env")
            self.assertEqual(s.luna_model, "gpt-6-luna")
            self.assertEqual(s.terra_model, "gpt-6.1-terra")
            self.assertEqual(s.sol_model, "gpt-6.1-sol")
            self.assertEqual(s.extract_model, "gpt-6-luna")
            self.assertEqual(s.search_model, "gpt-6-luna")
            self.assertEqual(s.judge_model, "gpt-6.1-terra")
            self.assertTrue(s.dynamic_routing)

    def test_reasoning_kwargs_clamps_sol_none_to_low(self) -> None:
        self.assertEqual(reasoning_kwargs_for_model("gpt-6.1-terra", "none"), {"reasoning": {"effort": "none"}})
        self.assertEqual(reasoning_kwargs_for_model("gpt-6-luna", "none"), {"reasoning": {"effort": "none"}})
        self.assertEqual(reasoning_kwargs_for_model("gpt-6.1-sol", "none"), {"reasoning": {"effort": "low"}})
        self.assertEqual(reasoning_kwargs_for_model("gpt-6-astra", "minimal"), {"reasoning": {"effort": "low"}})

    def test_terra_routes_to_sol_with_large_passage_and_medium_effort(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            s = Settings(
                "gpt-6-luna", "gpt-6-luna", "gpt-6.1-terra", "openai", "g", "low",
                12, 4, "ctrl+alt+h", Path(d),
                luna_model="gpt-6-luna", terra_model="gpt-6.1-terra", sol_model="gpt-6.1-sol", dynamic_routing=True,
            )
            tail_quote = "제99조 단서 조항에 따라 위약금은 면제된다."
            # 15,000자 길이의 대용량 문서 생성 (기존 6,000자 제한이었다면 뒷부분 인용문이 잘렸을 크기!)
            huge_passage = ("일반 조항 내용입니다.\n" * 1100) + tail_quote
            self.assertGreater(len(huge_passage), 12000)

            fake_client = FakeRouterClient("sol", "대용량 다중 조항 문서 확인", quote=tail_quote)
            judge = LocalLLMJudge(s, client=fake_client)
            res = judge.judge_passage(
                claim="단서 조항에 의해 위약금이 면제됩니다.",
                passage=huge_passage,
                source_kind="local:hwpx (.hwpx)",
                locator_desc="섹션 '제99조'",
            )

            # 1차 호출: Terra 라우터 (effort='none')
            self.assertEqual(fake_client.calls[0]["model"], "gpt-6.1-terra")
            self.assertEqual(fake_client.calls[0]["reasoning"]["effort"], "none")

            # 2차 호출: Terra가 고른 Sol 모델 (effort='medium', 12,000자 뒤쪽 문장까지 잘리지 않고 전달됨!)
            self.assertEqual(fake_client.calls[1]["model"], "gpt-6.1-sol")
            self.assertEqual(fake_client.calls[1]["reasoning"]["effort"], "medium")
            self.assertEqual(res["routed_model"], "gpt-6.1-sol")
            self.assertTrue(res["quote_verified"])

    def test_terra_router_fallback_on_error(self) -> None:
        class BrokenClient:
            responses = self

            def create(self, **kw):
                raise RuntimeError("timeout")

        s = Settings("gpt-6-luna", "gpt-6-luna", "gpt-6.1-terra", "openai", "g", "low", 12, 4, "ctrl+alt+h", Path("."))
        router = TerraModelRouter(BrokenClient(), s)
        dec = router.route("주장", "본문", "web_evidence")
        self.assertEqual(dec.tier, "terra")
        self.assertEqual(dec.model, "gpt-6.1-terra")

    def test_whole_code_file_review_is_declined_while_specific_item_works(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            code_lines = []
            for idx in range(1, 8):
                code_lines.append(f"def helper_{idx}(x: int) -> int:\n    return x + {idx}\n")
            code_lines.append(
                "def calculate_tier_discount(amount: int, vip: bool) -> int:\n"
                "    if vip and amount >= 100000:\n"
                "        return int(amount * 0.15)\n"
                "    return 0\n"
            )
            # 여러 청크가 생기도록 충분한 길이의 코드 파일 작성
            big_py = tmp / "pricing_engine.py"
            big_py.write_text("\n\n".join(code_lines * 5), encoding="utf-8")

            perms = PermissionManager(allow_prompt=False)
            perms.grant(tmp, scope="session")
            s = Settings("gpt-6-luna", "gpt-6-luna", "gpt-6.1-terra", "openai", "g", "low", 12, 4, "ctrl+alt+h", tmp / "rep")

            # 1) 위치 없이 코드 전체 품질/무결성을 묻는 포괄적 주장 → 도구 영역 밖으로 안내(file_uncertain)
            broad = "이 모듈 전체에는 메모리 누수나 보안 취약점이 전혀 없습니다 (근거: pricing_engine.py)."
            rep_broad = run_local_check(broad, s, permissions=perms, use_llm=False, progress=lambda _: None)
            self.assertEqual(rep_broad.items[0].verdict, "file_uncertain")
            self.assertIn("영역이 아닙니다", rep_broad.items[0].explanation)

            # 2) 특정 함수 항목을 지정해 확인 → 정상 검증!
            specific = "VIP 고객이 100,000 이상 결제할 때 calculate_tier_discount 함수의 할인율은 25%이다 (근거: pricing_engine.py, calculate_tier_discount 함수)."
            rep_spec = run_local_check(specific, s, permissions=perms, use_llm=False, progress=lambda _: None)
            # 코드는 0.15이고 주장은 25%이거나 심볼 부분 일치/대조 수행 (전체 거부가 아님)
            self.assertNotEqual(rep_spec.items[0].verdict, "file_uncertain")


if __name__ == "__main__":
    unittest.main()
