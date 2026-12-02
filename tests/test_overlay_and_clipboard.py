"""클립보드 감시자(방식 ②) 및 오버레이 사이드바 통합 테스트."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from hallucheck.clipboard_watch import ClipboardTracker, classify_clipboard_text
from hallucheck.config import Settings
from hallucheck.local_report import save_local_report
from hallucheck.local_verifier import run_local_check
from hallucheck.overlay import OPACITY_CHOICES, OverlayApp, event_file_path, is_overlay_alive, publish_report_event
from hallucheck.permissions import PermissionManager


def _make_settings(tmp: Path) -> Settings:
    return Settings("gpt-5.4-mini", "gpt-5.4-mini", "gpt-5.4", "openai", "g", "low", 12, 4, "ctrl+alt+h", tmp)


class OverlayAndClipboardTests(unittest.TestCase):
    def test_clipboard_tracker_debounce_and_dedup(self) -> None:
        seq = [100]
        clip = ["시작 전부터 들어 있던 오래된 클립보드 텍스트 (근거: old.pdf, 1페이지)"]

        tracker = ClipboardTracker(
            seq_fn=lambda: seq[0],
            read_fn=lambda: clip[0],
            debounce_sec=0.15,
        )
        # 1) 시작 시점 기존 텍스트는 무시되어야 함
        self.assertIsNone(tracker.poll(now=1.0))

        # 2) 새 텍스트 복사 시 시퀀스 증가 → 디바운스 전에는 None, 디바운스 후 반환
        seq[0] = 101
        clip[0] = "계약 기간은 2년입니다 (근거: 계약서.pdf, 3페이지)."
        self.assertIsNone(tracker.poll(now=2.0))
        self.assertIsNone(tracker.poll(now=2.05))
        got = tracker.poll(now=2.20)
        self.assertEqual(got, clip[0])

        # 3) 같은 내용을 한 번 더 복사(시퀀스만 증가)해도 해시 중복 제거로 무시됨
        seq[0] = 102
        self.assertIsNone(tracker.poll(now=3.0))
        self.assertIsNone(tracker.poll(now=3.25))

        # 4) 다른 내용이 복사되면 정상 반환
        seq[0] = 103
        clip[0] = "예산은 3,500만 원입니다 (근거: 예산안.hwpx, 표 1)."
        self.assertIsNone(tracker.poll(now=4.0))
        self.assertEqual(tracker.poll(now=4.25), clip[0])

    def test_classify_clipboard_text_modes(self) -> None:
        # 짧은 문자열 / 단순 URL / 단순 경로 무시
        self.assertEqual(classify_clipboard_text("안녕").recommended_action, "ignore")
        self.assertEqual(classify_clipboard_text("https://example.com/a/b/c").recommended_action, "ignore")
        self.assertEqual(classify_clipboard_text(r"C:\Users\pixax\Documents\a.pdf").recommended_action, "ignore")

        # 로컬 인용 포함 → 어느 모드든 run_local
        cited = "총 계약 금액은 3,500만 원입니다 (근거: 계약서_최종.pdf, 2페이지)."
        c_res = classify_clipboard_text(cited, auto_mode="local_auto")
        self.assertEqual(c_res.recommended_action, "run_local")
        self.assertEqual(c_res.citation_count, 1)

        # 인용 없는 일반 긴 답변: local_auto에서는 실수 과금 방지를 위해 prompt_manual, all_auto에서는 run_web
        prose = "에펠탑은 1889년 프랑스 파리 만국박람회를 기념하여 완공된 철탑이며 높이는 안테나를 포함해 약 330미터입니다."
        self.assertEqual(classify_clipboard_text(prose, auto_mode="local_auto").recommended_action, "prompt_manual")
        self.assertEqual(classify_clipboard_text(prose, auto_mode="all_auto").recommended_action, "run_web")

    def test_overlay_widget_lifecycle_and_event_sync(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            doc_dir = tmp / "docs"
            rep_dir = tmp / "reports"
            doc_dir.mkdir()
            (doc_dir / "spec.md").write_text("# 1. 개요\n응답 제한 시간은 5초이다.\n", encoding="utf-8")

            s = _make_settings(rep_dir)
            app = OverlayApp(settings=s, mock=True)
            try:
                # 하트비트 파일 생성 확인
                self.assertTrue(is_overlay_alive(rep_dir))

                # 접기(알약 모드) ↔ 펼치기 동작 확인 + 메뉴에서 투명도 선택
                app.collapse()
                self.assertTrue(app._collapsed)
                app.expand()
                self.assertFalse(app._collapsed)
                app.opacity_menu.invoke(OPACITY_CHOICES.index(80))
                self.assertAlmostEqual(float(app.root.attributes("-alpha")), 0.8)
                self.assertEqual(app.opacity_var.get(), 80)
                self.assertTrue(app.settings_btn.cget("image"))
                self.assertTrue(app.local_btn.cget("image"))

                # 실제 로컬 검증 리포트를 렌더링해 카드 생성 확인
                perms = PermissionManager(allow_prompt=False)
                perms.grant(doc_dir, scope="once")
                rep = run_local_check(
                    "응답 제한 시간은 10초이다 (근거: spec.md, 1~2행).",
                    s,
                    permissions=perms,
                    use_llm=False,
                    progress=lambda _: None,
                )
                hpath = save_local_report(rep, rep_dir)
                app._render_local_report(rep, hpath)
                self.assertEqual(len(app.cards_frame.winfo_children()), 1)
                self.assertIn("❌1", app._pill_badge_text)

                # 외부 MCP 이벤트 발행 → 오버레이가 감지해 JSON 렌더링하는지 확인
                publish_report_event(rep_dir, "local", hpath)
                self.assertTrue(event_file_path(rep_dir).exists())
                app._last_event_ts = 0.0
                app._check_external_event()
                self.assertEqual(len(app.cards_frame.winfo_children()), 1)
            finally:
                app.close()

            # 종료 시 하트비트 파일 정리 확인
            self.assertFalse(is_overlay_alive(rep_dir))
            restored = OverlayApp(settings=s, mock=True)
            try:
                self.assertEqual(restored.opacity_var.get(), 80)
                self.assertAlmostEqual(float(restored.root.attributes("-alpha")), 0.8)
            finally:
                restored.close()


if __name__ == "__main__":
    unittest.main()
