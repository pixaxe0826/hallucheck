"""API 호출 없이 돌아가는 테스트: python -m unittest discover tests"""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from hallucheck.config import Settings
from hallucheck.mock_backend import MockBackend
from hallucheck.models import Evidence, Source
from hallucheck.openai_backend import OpenAIBackend, clean_url, line_at
from hallucheck.pipeline import run_check
from hallucheck.report import _locate_spans, render_html, save_report
from hallucheck.winutil import parse_hotkey

TEXT = "에펠탑은 1889년에 완공되었다. 높이는 약 330미터이다.\n파리는 프랑스의 수도이다."


def settings(tmp: Path) -> Settings:
    return Settings("gpt-5.4-mini", "gpt-5.4-mini", "gpt-4.1", "openai", "g", "low", 12, 4, "ctrl+alt+h", tmp)


class FakeResponses:
    """OpenAI responses.create 를 흉내낸다. tools 유무로 검색/JSON 호출을 구분."""

    def __init__(self):
        self.calls = []

    def create(self, **kw):
        self.calls.append(kw)
        if kw.get("tools"):
            text = '- "The tower was completed in 1889." ([Wikipedia](https://en.wikipedia.org/wiki/Eiffel_Tower?utm_source=openai))\n- 다른 근거'
            ann = NS(type="url_citation", url="https://en.wikipedia.org/wiki/Eiffel_Tower?utm_source=openai",
                     title="Eiffel Tower - Wikipedia", start_index=40, end_index=100)
            dup = NS(type="url_citation", url="https://en.wikipedia.org/wiki/Eiffel_Tower?utm_source=openai",
                     title="dup", start_index=5, end_index=10)
            content = NS(type="output_text", text=text, annotations=[ann, dup])
            return NS(output=[NS(type="web_search_call"), NS(type="message", content=[content])], output_text=text)
        name = kw["text"]["format"]["name"]
        if name == "claims":
            payload = {"claims": [{"claim": "에펠탑은 1889년에 완공되었다.", "span": "에펠탑은 1889년에 완공되었다."}]}
        else:
            payload = {"verdict": "supported", "confidence": 1.4, "explanation": "위키백과 인용.",
                       "correction": None, "used_sources": [1, 7]}
        return NS(output_text=json.dumps(payload, ensure_ascii=False))


class Tests(unittest.TestCase):
    def test_mock_pipeline_and_report(self):
        with tempfile.TemporaryDirectory() as d:
            s = settings(Path(d))
            rep = run_check(TEXT, s, backend=MockBackend(), progress=lambda _: None)
            self.assertEqual(len(rep.results), 3)
            self.assertEqual(sum(rep.counts().values()), 3)
            self.assertEqual(len(_locate_spans(rep.text, rep)), 3)
            html = render_html(rep)
            self.assertIn('class="hl', html)
            path = save_report(rep, Path(d))
            self.assertTrue(path.exists() and path.with_suffix(".json").exists())

    def test_openai_backend_parsing(self):
        b = object.__new__(OpenAIBackend)
        b.s = settings(Path("."))
        b.client = NS(responses=FakeResponses())
        b._gemini = None

        claims = b.extract_claims(TEXT)
        self.assertEqual(claims[0].span, "에펠탑은 1889년에 완공되었다.")

        ev = b.search(claims[0].claim)
        self.assertEqual(len(ev.sources), 1)  # 중복 URL 제거
        self.assertNotIn("utm_source", ev.sources[0].url)
        self.assertEqual(ev.sources[0].quote, '"The tower was completed in 1889."')
        self.assertNotIn("](", ev.summary)

        v = b.judge(claims[0].claim, ev)
        self.assertEqual(v.verdict, "supported")
        self.assertEqual(v.confidence, 1.0)        # 0~1로 clamp
        self.assertEqual(v.used_sources, [1])      # 범위 밖 번호 제거
        self.assertIn("reasoning", b.client.responses.calls[0])       # gpt-5.x → reasoning 전달
        self.assertNotIn("reasoning", b.client.responses.calls[-1])   # gpt-4.1 → 전달 안 함

    def test_judge_without_sources(self):
        b = object.__new__(OpenAIBackend)
        b.s = settings(Path("."))
        b.client = NS(responses=FakeResponses())
        b._gemini = None
        b.judge("x", Evidence("", []))
        self.assertIn("(출처 없음)", b.client.responses.calls[-1]["input"])

    def test_errors_do_not_crash(self):
        class Boom(MockBackend):
            def search(self, claim):
                raise RuntimeError("network down")

        with tempfile.TemporaryDirectory() as d:
            rep = run_check(TEXT, settings(Path(d)), backend=Boom(), progress=lambda _: None)
            self.assertTrue(all(r.verdict.verdict == "error" for r in rep.results))
            render_html(rep)

    def test_utils(self):
        self.assertEqual(parse_hotkey("ctrl+alt+h"), (0x3, ord("H")))
        self.assertEqual(parse_hotkey("Ctrl+Shift+F9"), (0x6, 0x78))
        with self.assertRaises(ValueError):
            parse_hotkey("ctrl+alt")
        self.assertEqual(clean_url("https://a.com/x?utm_source=openai&id=3"), "https://a.com/x?id=3")
        self.assertEqual(line_at("- a\n- b ([t](https://u))\n- c", 6), "b")

    def test_html_escapes(self):
        with tempfile.TemporaryDirectory() as d:
            rep = run_check("<script>alert(1)</script> 은 위험한 문장이다.", settings(Path(d)),
                            backend=MockBackend(), progress=lambda _: None)
            self.assertNotIn("<script>alert", render_html(rep))


if __name__ == "__main__":
    unittest.main()
