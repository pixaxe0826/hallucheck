"""Gemini API 백엔드, GUI 설정창, 4K 해상도 스케일링, 접힌 플로팅 버튼 드래그 이동 통합 테스트."""
from __future__ import annotations

import gc
import json
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from hallucheck.claude_setup import build_mcp_server_entry
from hallucheck.config import (
    Settings,
    get_gemini_api_key,
    has_any_llm_api_key,
    load_dotenv,
    resolve_data_root,
    save_env_values,
)
from hallucheck.llm_client import generate_gemini_json, is_gemini_model, normalize_gemini_model_id
from hallucheck.local_verifier import LocalLLMJudge
from hallucheck.models import Evidence, Source
from hallucheck.openai_backend import OpenAIBackend
from hallucheck.overlay import OverlayApp
from hallucheck.router import TerraModelRouter
from hallucheck.settings_dialog import SettingsDialog
from hallucheck.ui_scale import (
    UI_ZOOM_CHOICES,
    UIScale,
    compute_auto_scale,
    load_ui_state,
    parse_ui_zoom,
)


class FakeGeminiModels:
    def __init__(self, responses: list[dict]):
        self._responses = list(responses)
        self.calls: list[dict] = []

    def generate_content(self, *, model: str, contents: str, config=None):
        self.calls.append({"model": model, "contents": contents, "config": config})
        payload = self._responses.pop(0) if self._responses else {}
        return types.SimpleNamespace(text=json.dumps(payload, ensure_ascii=False), candidates=[])


class FakeGeminiClient:
    def __init__(self, responses: list[dict]):
        self.models = FakeGeminiModels(responses)


class TestUIScalingAnd4KReadability(unittest.TestCase):
    def test_resolution_and_dpi_scaling_across_monitors(self) -> None:
        # 1) FHD (1920x1080 @ 96 DPI) -> 1.0x
        s_fhd = compute_auto_scale(1920, 1080, dpi=96.0)
        self.assertAlmostEqual(s_fhd, 1.0, places=2)

        # 2) QHD (2560x1440 @ 96 DPI) & UWQHD (3440x1440 @ 96 DPI) -> ~1.29x (울트라와이드 과확대 방지)
        s_qhd = compute_auto_scale(2560, 1440, dpi=96.0)
        s_uwqhd = compute_auto_scale(3440, 1440, dpi=96.0)
        self.assertGreaterEqual(s_qhd, 1.25)
        self.assertAlmostEqual(s_qhd, s_uwqhd, places=2)

        # 3) 4K UHD (3840x2160 @ 144 DPI = Windows 150% 배율) -> ~1.88x 이상 보장!
        s_4k_150 = compute_auto_scale(3840, 2160, dpi=144.0)
        self.assertGreaterEqual(s_4k_150, 1.85)
        ui_4k = UIScale(scale=s_4k_150, screen_w=3840, screen_h=2160, dpi=144.0)
        # 음수 픽셀 폰트 크기 확인: 본문(f_sm) 최소 25px, 주장 제목(f_md_b) 최소 28px, 사이드바 폭 최소 820px
        self.assertGreaterEqual(abs(int(ui_4k.f_sm[1])), 25)
        self.assertGreaterEqual(abs(int(ui_4k.f_md_b[1])), 28)
        self.assertGreaterEqual(ui_4k.sidebar_width(3840), 820)

        # 4) 4K UHD @ 200% DPI (192 DPI) -> 2.0x
        s_4k_200 = compute_auto_scale(3840, 2160, dpi=192.0)
        self.assertAlmostEqual(s_4k_200, 2.0, places=2)

        # 5) 사용자 추가 배율(zoom) 곱셈 동작 확인
        self.assertAlmostEqual(parse_ui_zoom("auto"), 1.0)
        self.assertAlmostEqual(parse_ui_zoom("115%"), 1.15)
        s_4k_zoomed = compute_auto_scale(3840, 2160, dpi=144.0, ui_zoom="1.15")
        self.assertGreater(s_4k_zoomed, s_4k_150 * 1.12)


class TestCollapsedPillDragAndPersistence(unittest.TestCase):
    def tearDown(self) -> None:
        gc.collect()

    def test_pill_drag_moves_without_expanding_and_persists_across_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rep_dir = Path(tmp) / "reports"
            env_file = Path(tmp) / ".env"
            env_file.write_text(f"HC_REPORT_DIR={rep_dir}\n", encoding="utf-8")

            with patch.dict(os.environ, {"HC_REPORT_DIR": str(rep_dir)}, clear=False):
                settings = Settings.from_env(env_file)
                app = OverlayApp(settings=settings, mock=True)
                try:
                    app.root.update_idletasks()
                    # 상단 헤더가 사이드바 폭 안에 잘리지 않고 들어가는지 확인
                    self.assertLessEqual(app.pill_frame.winfo_reqwidth(), app._expanded_width)

                    # 1) 접기 전환
                    app.collapse()
                    app.root.update_idletasks()
                    self.assertTrue(app._collapsed)
                    orig_x, orig_y = app.root.winfo_x(), app.root.winfo_y()

                    # 2) 접힌 상태에서 마우스로 드래그 이동 시뮬레이션 -> 펼쳐지지 않고 위치만 이동해야 함!
                    ev_press = types.SimpleNamespace(x_root=orig_x + 20, y_root=orig_y + 15)
                    ev_drag = types.SimpleNamespace(x_root=orig_x - 220, y_root=orig_y + 180)
                    ev_rel = types.SimpleNamespace(x_root=orig_x - 220, y_root=orig_y + 180)

                    app._on_pill_press(ev_press)
                    app._on_pill_drag(ev_drag)
                    app._on_pill_release(ev_rel)
                    app.root.update_idletasks()

                    self.assertTrue(app._collapsed, "드래그 후 마우스를 뗐을 때 창이 멋대로 펼쳐지면 안 됩니다.")
                    self.assertIsNotNone(app._pill_pos)
                    moved_x, moved_y = app._pill_pos  # type: ignore[misc]
                    self.assertNotEqual((moved_x, moved_y), (orig_x, orig_y))

                    # .ui_state.json 영속 저장 확인
                    saved_state = load_ui_state(rep_dir)
                    self.assertEqual(saved_state.get("pill_x"), moved_x)
                    self.assertEqual(saved_state.get("pill_y"), moved_y)

                    # 3) 제자리 클릭 시에는 정상적으로 펼쳐져야 함
                    ev_click = types.SimpleNamespace(x_root=moved_x + 15, y_root=moved_y + 10)
                    app._on_pill_press(ev_click)
                    app._on_pill_release(ev_click)
                    self.assertFalse(app._collapsed, "드래그 없는 클릭 시에는 사이드바가 펼쳐져야 합니다.")

                    # 4) 다시 접으면 초기 우상단이 아니라 사용자가 옮겨둔 위치로 복귀해야 함
                    app.collapse()
                    app.root.update_idletasks()
                    self.assertEqual(app._pill_pos, (moved_x, moved_y))
                finally:
                    app.close()

                # 5) 새 인스턴스 실행 시에도 이전 실행에서 옮겨둔 플로팅 버튼 위치 복원
                app2 = OverlayApp(settings=settings, mock=True)
                try:
                    self.assertEqual(app2._pill_pos, (moved_x, moved_y))
                finally:
                    app2.close()


class TestGeminiBackendAndSettingsDialog(unittest.TestCase):
    def tearDown(self) -> None:
        gc.collect()

    def test_env_save_load_and_gemini_only_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                "# 주석 보존 확인\nOPENAI_API_KEY=\n# GEMINI_API_KEY=\nHC_AUTO_WATCH=false\n",
                encoding="utf-8",
            )
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY") and not k.startswith("HC_")
            }
            with patch.dict(os.environ, clean_env, clear=True):
                save_env_values({"GEMINI_API_KEY": "AIzaSy-test-key"}, env_path)
                raw = env_path.read_text(encoding="utf-8")
                self.assertIn("# 주석 보존 확인", raw)
                self.assertIn("GEMINI_API_KEY=AIzaSy-test-key", raw)
                self.assertNotIn("# GEMINI_API_KEY=", raw)

                load_dotenv(env_path)
                self.assertEqual(get_gemini_api_key(), "AIzaSy-test-key")
                self.assertTrue(has_any_llm_api_key())

                # OpenAI 키 없이 Gemini 키만 있을 때 자동으로 Gemini 모델 티어가 선택되는지 확인
                s = Settings.from_env(env_path)
                self.assertEqual(s.luna_model, "gemini-2.5-flash-lite")
                self.assertEqual(s.terra_model, "gemini-2.5-flash")
                self.assertEqual(s.sol_model, "gemini-2.5-pro")
                self.assertEqual(s.search_provider, "gemini")

    def test_gemini_router_local_judge_and_web_backend(self) -> None:
        self.assertTrue(is_gemini_model("gemini-2.5-flash"))
        self.assertTrue(is_gemini_model("models/gemini-2.5-pro"))
        self.assertFalse(is_gemini_model("gpt-6.1-terra"))
        self.assertEqual(normalize_gemini_model_id("models/gemini-2.5-pro"), "gemini-2.5-pro")

        with tempfile.TemporaryDirectory() as tmp:
            override_env = {
                "OPENAI_API_KEY": "",
                "GEMINI_API_KEY": "AIzaSy-mock",
                "GOOGLE_API_KEY": "",
                "HC_LUNA_MODEL": "",
                "HC_TERRA_MODEL": "",
                "HC_SOL_MODEL": "",
                "HC_EXTRACT_MODEL": "",
                "HC_SEARCH_MODEL": "",
                "HC_JUDGE_MODEL": "",
                "HC_SEARCH_PROVIDER": "",
                "HC_REPORT_DIR": str(Path(tmp) / "reports"),
            }
            with patch.dict(os.environ, override_env, clear=False):
                s = Settings.from_env(Path(tmp) / ".env")

                # 1) Gemini JSON 생성 및 라우터 테스트
                fake_gem = FakeGeminiClient(
                    [
                        {"tier": "sol", "reason": "복잡한 함수 분기 확인"},
                    ]
                )
                router = TerraModelRouter(client=None, settings=s, gemini_client=fake_gem)
                dec = router.route("최대 재시도는 3회다.", "def run():\n    MAX_RETRIES = 3\n", "code_symbol", "run()")
                self.assertEqual(dec.tier, "sol")
                self.assertEqual(dec.model, "gemini-2.5-pro")

                # 2) LocalLLMJudge에서 Gemini 라우팅 + 판정 + 원문 인용 기계적 검증
                fake_gem2 = FakeGeminiClient(
                    [
                        {"tier": "sol", "reason": "코드 검증"},
                        {
                            "verdict": "matched",
                            "confidence": 0.95,
                            "explanation": "코드 상수와 일치합니다.",
                            "evidence_quote": "MAX_RETRIES = 3",
                            "diff_summary": None,
                        },
                    ]
                )
                judge = LocalLLMJudge(settings=s, client=None, gemini_client=fake_gem2)
                res = judge.judge_passage(
                    "최대 재시도는 3회다.",
                    "1: MAX_RETRIES = 3\n2: TIMEOUT = 10",
                    source_kind="code",
                    locator_desc="line 1",
                )
                self.assertEqual(res["verdict"], "matched")
                self.assertEqual(res["routed_model"], "gemini-2.5-pro")
                self.assertTrue(res["quote_verified"])

                # 3) OpenAIBackend에서 Gemini 단독 키로 주장 추출 및 판정 수행
                fake_web_gem = FakeGeminiClient(
                    [
                        {
                            "claims": [
                                {
                                    "claim": "파이썬 3.12는 2023년에 출시되었다.",
                                    "span": "파이썬 3.12는 2023년에 출시되었다.",
                                }
                            ]
                        },
                        {"tier": "luna", "reason": "단순 연도 사실 확인"},
                        {
                            "verdict": "supported",
                            "confidence": 0.98,
                            "explanation": "공식 릴리스 노트에 2023년 10월 출시로 명시됨.",
                            "correction": None,
                            "used_sources": [1],
                        },
                    ]
                )
                with patch("hallucheck.openai_backend.make_gemini_client", return_value=fake_web_gem):
                    backend = OpenAIBackend(s)
                    claims = backend.extract_claims("파이썬 3.12는 2023년에 출시되었다.")
                    self.assertEqual(len(claims), 1)
                    ev = Evidence(
                        summary="Python 3.12 released Oct 2023",
                        sources=[Source(url="https://python.org", title="Python 3.12", quote="Oct 2, 2023")],
                    )
                    verdict = backend.judge(claims[0].claim, ev)
                    self.assertEqual(verdict.verdict, "supported")
                    self.assertEqual(verdict.routed_model, "gemini-2.5-flash-lite")

    def test_settings_dialog_presets_save_and_live_overlay_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            rep_dir = Path(tmp) / "reports"
            env_path.write_text(f"HC_REPORT_DIR={rep_dir}\n", encoding="utf-8")

            with patch.dict(os.environ, {"HC_REPORT_DIR": str(rep_dir)}, clear=False):
                init_settings = Settings.from_env(env_path)
                app = OverlayApp(settings=init_settings, mock=True)
                try:
                    dlg = SettingsDialog(parent=app.root, env_path=env_path, on_saved=app._on_settings_saved)
                    try:
                        # Gemini 단독 프리셋 + 배율 변경 후 저장
                        dlg.openai_key_var.set("")
                        dlg.gemini_key_var.set("AIzaSy-live-save-test")
                        dlg.apply_preset_gemini()
                        dlg.ui_zoom_var.set(dict(UI_ZOOM_CHOICES)["1.15"])

                        saved = dlg.save_settings()
                        self.assertEqual(saved.terra_model, "gemini-2.5-flash")
                        self.assertEqual(saved.sol_model, "gemini-2.5-pro")
                        self.assertEqual(saved.ui_scale, "1.15")

                        # 오버레이에 재시작 없이 즉시 반영되었는지 확인
                        self.assertEqual(app.settings.sol_model, "gemini-2.5-pro")
                        self.assertEqual(app.settings.ui_scale, "1.15")
                        self.assertIn("즉시 적용", app.status_lbl.cget("text"))
                    finally:
                        dlg.close()
                finally:
                    app.close()


    def test_frozen_exe_data_root_and_claude_mcp_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "bin" / "hallucheck.exe"
            fake_exe.parent.mkdir(parents=True)
            fake_exe.write_bytes(b"MZ")
            fake_localapp = Path(tmp) / "LocalAppData"

            with (
                patch.object(sys_mod := __import__("sys"), "frozen", True, create=True),
                patch.object(sys_mod, "executable", str(fake_exe)),
                patch.object(sys_mod, "platform", "win32"),
                patch.dict(os.environ, {"LOCALAPPDATA": str(fake_localapp)}, clear=False),
            ):
                # 1) 기본은 %LOCALAPPDATA%/hallucheck 사용 (바탕화면/다운로드 폴더 오염 방지)
                self.assertEqual(resolve_data_root(), fake_localapp / "hallucheck")
                # 2) EXE 옆에 .env가 있으면 포터블 모드로 동작
                (fake_exe.parent / ".env").write_text("HC_AUTO_WATCH=false\n", encoding="utf-8")
                self.assertEqual(resolve_data_root(), fake_exe.parent.resolve())
                # 3) Claude MCP 설정은 Python 없이 hallucheck.exe --mcp 를 직접 가리켜야 함
                mcp_entry = build_mcp_server_entry()
                self.assertEqual(mcp_entry["command"], str(fake_exe.resolve()))
                self.assertEqual(mcp_entry["args"], ["--mcp"])


if __name__ == "__main__":
    unittest.main()
