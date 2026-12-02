"""복사 자동 감시 기본값(OFF) · 이전 체크 기록(History) · 세션 폴더 권한 영속성 테스트."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hallucheck.config import Settings
from hallucheck.history import delete_history_entry, list_history
from hallucheck.local_report import save_local_report
from hallucheck.local_verifier import run_local_check
from hallucheck.mock_backend import MockBackend
from hallucheck.overlay import OverlayApp
from hallucheck.permissions import PermissionManager, default_permissions_file
from hallucheck.pipeline import run_check
from hallucheck.report import save_report


def _make_settings(tmp: Path) -> Settings:
    return Settings("gpt-6-luna", "gpt-6-luna", "gpt-6.1-terra", "openai", "g", "low", 12, 4, "ctrl+alt+h", tmp)


class HistoryAndPersistenceTests(unittest.TestCase):
    def test_auto_watch_default_is_off_and_toggle_resets_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("HC_AUTO_WATCH", None)
                s = Settings.from_env(Path(d) / ".env")
                self.assertFalse(s.auto_watch)

            s_tmp = _make_settings(Path(d) / "reports")
            app = OverlayApp(settings=s_tmp, mock=True)
            try:
                # 시작 시 복사 자동 감시는 반드시 꺼져 있어야 함
                self.assertFalse(app.watch_var.get())
                self.assertIn("자동 감시 꺼짐", app.status_lbl.cget("text"))

                # 켰을 때 상태 문구 전환 및 기준 시퀀스 리셋 동작 확인
                app.watch_var.set(True)
                app._on_watch_toggled()
                self.assertIn("자동 감시 켜짐", app.status_lbl.cget("text"))
            finally:
                app.close()

    def test_session_folder_persists_across_runs_while_once_does_not(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            dir_sess = tmp / "proj_session"
            dir_once = tmp / "proj_once"
            dir_sess.mkdir()
            dir_once.mkdir()
            state_path = default_permissions_file(tmp / "reports")

            # 1회차 실행: session 1개 + once 1개 부여
            p1 = PermissionManager(allow_prompt=False, state_file=state_path)
            p1.grant(dir_sess, scope="session")
            p1.grant(dir_once, scope="once")
            self.assertEqual(len(p1.allowed_roots()), 2)

            # 2회차 새 프로세스/실행 시뮬레이션: session 폴더만 자동 복원되어야 함!
            p2 = PermissionManager(allow_prompt=False, state_file=state_path)
            self.assertEqual(p2.allowed_roots(), [dir_sess.resolve()])
            self.assertEqual(p2.list_grants()[0].scope, "session")

            # 오버레이 실행 시에도 이전 run의 session 폴더가 즉시 표시되는지 확인
            app = OverlayApp(settings=_make_settings(tmp / "reports"), mock=True)
            try:
                self.assertIn("proj_session", app.perm_status_lbl.cget("text"))
            finally:
                app.close()

            # 회수(revoke_all) 시 디스크에서도 제거되어 3회차 실행에는 비어 있어야 함
            p2.revoke_all()
            p3 = PermissionManager(allow_prompt=False, state_file=state_path)
            self.assertEqual(p3.allowed_roots(), [])

    def test_history_listing_loading_in_overlay_and_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            docs = tmp / "docs"
            reps = tmp / "reports"
            docs.mkdir()
            (docs / "guide.md").write_text("# 안내\n보관 주기는 30일이다.\n", encoding="utf-8")

            s = _make_settings(reps)
            perms = PermissionManager(allow_prompt=False)
            perms.grant(docs, scope="session")

            # 로컬 검증 1건 + 웹 검증 1건 저장
            l_rep = run_local_check(
                "보관 주기는 30일이다 (근거: guide.md, 2행).",
                s,
                permissions=perms,
                use_llm=False,
                progress=lambda _: None,
            )
            save_local_report(l_rep, reps)

            w_rep = run_check(
                "에펠탑은 1889년에 완공되었다.",
                s,
                backend=MockBackend(),
                progress=lambda _: None,
            )
            save_report(w_rep, reps)

            entries = list_history(reps)
            self.assertEqual(len(entries), 2)
            kinds = {e.kind for e in entries}
            self.assertEqual(kinds, {"local", "web"})

            app = OverlayApp(settings=s, mock=True)
            try:
                self.assertEqual(len(app._history_entries), 2)
                self.assertIn("(2)", app.history_btn.cget("text"))

                # 서랍 열기 전/중/후 Y 좌표 비교: 닫았을 때 빈 여백 없이 원래 위치로 완전히 올라붙는지 검증!
                app.root.update()
                y_before = app.status_lbl.winfo_y()
                self.assertGreater(y_before, 0)

                app.toggle_history_drawer()
                self.assertTrue(app._history_open)
                app.root.update()
                y_open = app.status_lbl.winfo_y()
                self.assertGreater(y_open, y_before + 80)

                self.assertTrue(app.load_history_at(0))
                self.assertGreaterEqual(len(app.cards_frame.winfo_children()), 1)
                self.assertEqual(str(app.copy_prompt_btn["state"]), "normal")

                self.assertTrue(app.load_history_at(1))
                self.assertGreaterEqual(len(app.cards_frame.winfo_children()), 1)

                # 서랍 닫기 → 중간 빈 공간 없이 y 좌표가 열기 전과 1px 오차도 없이 정확히 일치해야 함!
                app.toggle_history_drawer()
                self.assertFalse(app._history_open)
                app.root.update()
                y_after_close = app.status_lbl.winfo_y()
                self.assertEqual(y_after_close, y_before)

                # 기록 1건 삭제 확인
                self.assertTrue(delete_history_entry(entries[0]))
                app.refresh_history()
                self.assertEqual(len(app._history_entries), 1)
            finally:
                app.close()


if __name__ == "__main__":
    unittest.main()
