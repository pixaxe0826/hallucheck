"""피드백 프롬프트 생성기 · 루프 차단 · 하위 폴더 재귀 파일명 색인 검색 회귀 테스트."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from hallucheck.citations import parse_citations_regex
from hallucheck.clipboard_watch import FEEDBACK_PROMPT_MARKER, classify_clipboard_text
from hallucheck.config import Settings
from hallucheck.feedback_prompt import build_local_feedback_prompt, build_web_feedback_prompt
from hallucheck.local_report import save_local_report
from hallucheck.local_verifier import run_local_check
from hallucheck.mock_backend import MockBackend
from hallucheck.overlay import OverlayApp
from hallucheck.permissions import PermissionManager
from hallucheck.pipeline import run_check
from hallucheck.resolver import FileResolver


def _make_settings(tmp: Path) -> Settings:
    return Settings("gpt-6-luna", "gpt-6-luna", "gpt-6.1-terra", "openai", "g", "low", 12, 4, "ctrl+alt+h", tmp)


class FeedbackAndSubfolderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "RNDPlatformDevelopment"
        self.out = Path(self._tmp.name) / "reports"

        # 1) 점(.)으로 시작하는 하위 폴더(.claude/plans) 안의 설계 문서
        d1 = self.root / ".claude" / "plans"
        d1.mkdir(parents=True)
        (d1 / "NMINUS1-COMPATIBILITY-DESIGN.ko.md").write_text(
            "# 호환성 설계\n각 릴리스는 직전 운영 릴리스로 정상 rollback되어야 한다.\n두 단계(호환 reader 사전 릴리스 → 기능 릴리스)로 전환한다.\n",
            encoding="utf-8",
        )

        # 2) 깊은 하위 폴더 안의 다중 점 확장자(.ko.md) 문서
        d2 = self.root / "docs" / "architecture" / "p8"
        d2.mkdir(parents=True)
        (d2 / "NMINUS1-P8-DESIGN-BOUNDARY.ko.md").write_text(
            "# P8 경계 설계\nswitch to the two-step plan for rollout safety.\n각 릴리스는 직전 운영 릴리스로 정상 rollback되어야 한다.\n",
            encoding="utf-8",
        )

        # 3) 'build', 'target' 같은 이름의 Go 패키지 하위 폴더 안 소스 파일들
        d3 = self.root / "services" / "internal" / "build" / "agent"
        d3.mkdir(parents=True)
        go_lines = ["package agent", ""] + [f"// line {i}" for i in range(3, 57)] + [
            "func (v *Validator) CheckContinuity() error {",
            '    // 실행 횟수 1, PID>0 조건을 필수로 검증한다',
            "    return nil",
            "}",
        ]
        (d3 / "continuity_native.go").write_text("\n".join(go_lines) + "\n", encoding="utf-8")

        d4 = self.root / "pkg" / "target" / "runner"
        d4.mkdir(parents=True)
        (d4 / "execution_owner.go").write_text(
            'package runner\n// 미실행 상태 기록: 횟수 0, PID 0 기록\nfunc WriteOwner() {}\n',
            encoding="utf-8",
        )

        # 노이즈용 .json 파일 여러 개 (유사 후보 오탐 방지 확인용)
        for sub in ("a", "b", "c"):
            sd = self.root / "configs" / sub
            sd.mkdir(parents=True)
            (sd / "execution.json").write_text('{"ok": true}\n', encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_real_world_screenshot_citations_and_deep_subfolder_index(self) -> None:
        """실제 스크린샷에서 오탐이 났던 4개 문장 패턴과 깊은 하위 폴더(.claude, build, target) 색인 검색을 검증."""
        answer = "\n".join([
            '1. 두 단계(호환 reader 사전 릴리스 → 기능 릴리스)로 전환하는 것을 권합니다. 어제 정하신 "각 릴리스는 직전 운영 릴리스로 정상 rollback되어야 한다"는 규칙을 지키는 안은 지금 이것 하나뿐입니다 (`NMINUS1-COMPATIBILITY-DESIGN.ko.md`, `NMINUS1-P8-DESIGN-BOUNDARY.ko.md`).',
            '**2. JSON만 고쳐서는 부족합니다.** n-1 Agent는 native 종료 기록에 "실행 횟수 1, PID>0"을 필수로 요구합니다 (`continuity_native.go:58`).',
            '3. 그런데 새 P8 기록은 실제로 실행되지 않은 경우 "횟수 0, PID 0"을 씁니다 (`execution_owner.go`).',
            "4. Operator decision (2026-12-02): switch to the two-step plan in NMINUS1-P8-DESIGN-BOUNDARY.ko.md.",
        ])

        parsed = parse_citations_regex(answer, include_uncited=False)
        # 1번 문장의 괄호 내 2개 파일이 각각 분리되어 총 5개 인용이어야 함!
        self.assertEqual(len(parsed), 5)
        self.assertEqual(parsed[0].file_ref, "NMINUS1-COMPATIBILITY-DESIGN.ko.md")
        self.assertEqual(parsed[1].file_ref, "NMINUS1-P8-DESIGN-BOUNDARY.ko.md")
        self.assertEqual(parsed[2].file_ref, "continuity_native.go")
        self.assertEqual(parsed[2].locator.kind, "line")
        self.assertEqual(parsed[2].locator.start, 58)
        self.assertNotIn("**", parsed[2].claim)
        self.assertEqual(parsed[3].file_ref, "execution_owner.go")
        # 영어 평문 구절 삼킴 없이 정확한 파일명만 추출되어야 함!
        self.assertEqual(parsed[4].file_ref, "NMINUS1-P8-DESIGN-BOUNDARY.ko.md")

        # 상위 루트(self.root)만 허용했을 때 모든 하위 폴더 파일을 절대경로 없이 색인으로 찾아야 함!
        perms = PermissionManager(allow_prompt=False)
        perms.grant(self.root, scope="session")
        rep = run_local_check(answer, _make_settings(self.out), permissions=perms, use_llm=False, progress=lambda _: None)

        for it in rep.items:
            self.assertNotEqual(it.verdict, "file_not_found", f"파일 누락 오탐 발생: {it.citation.file_ref}")
            self.assertNotEqual(it.verdict, "file_uncertain", f"파일 불확실 오탐 발생: {it.citation.file_ref}")

    def test_container_or_wrong_subpath_still_resolves_via_filename_index(self) -> None:
        """컨테이너 가상 절대경로('/workspace/...')나 잘못된 중간 폴더명이 적혀도 파일명 색인으로 찾는지 확인."""
        perms = PermissionManager(allow_prompt=False)
        perms.grant(self.root, scope="session")
        resolver = FileResolver(perms)

        r1 = resolver.resolve("/workspace/src/continuity_native.go")
        self.assertEqual(r1.status, "found")
        self.assertTrue(str(r1.resolved_path).endswith("continuity_native.go"))

        r2 = resolver.resolve("wrong_dir/sub/execution_owner.go")
        self.assertEqual(r2.status, "found")
        self.assertIn("색인", r2.note or "")

        # 동명 파일이 여러 하위 폴더에 있을 때 부분 경로('b/execution.json')로 정확히 구분
        r3 = resolver.resolve("b/execution.json")
        self.assertEqual(r3.status, "found")
        self.assertEqual(r3.resolved_path, (self.root / "configs" / "b" / "execution.json").resolve())

    def test_feedback_prompt_generation_and_loop_prevention(self) -> None:
        """검증 결과가 구현 세션 전달용 단일 프롬프트로 잘 묶이고, 클립보드 감시기가 자기 프롬프트를 무시하는지 확인."""
        perms = PermissionManager(allow_prompt=False)
        perms.grant(self.root, scope="once")
        s = _make_settings(self.out)

        mixed_answer = "\n".join([
            '1. 각 릴리스는 직전 운영 릴리스로 정상 rollback되어야 한다 (`NMINUS1-COMPATIBILITY-DESIGN.ko.md`).',
            '2. 실행 횟수 5회를 필수로 요구합니다 (`continuity_native.go:58`).',
            '3. 별도 배포 승인 문서는 `NON_EXISTENT_DOC.md` 3페이지에 있습니다.',
        ])
        rep = run_local_check(mixed_answer, s, permissions=perms, use_llm=False, progress=lambda _: None)
        prompt = build_local_feedback_prompt(rep)

        self.assertTrue(prompt.startswith(FEEDBACK_PROMPT_MARKER))
        self.assertIn("수정 및 재확인이 필요한 항목", prompt)
        self.assertIn("NON_EXISTENT_DOC.md", prompt)
        self.assertIn("일치 확인된 항목", prompt)

        # 클립보드 자동 감시기가 이 피드백 프롬프트를 다시 검증(무한 루프)하지 않고 즉시 ignore 하는지 확인!
        cand = classify_clipboard_text(prompt, auto_mode="all_auto")
        self.assertEqual(cand.recommended_action, "ignore")

        # 리포트 저장 시 *_prompt.md 도 함께 생성되는지 확인
        hpath = save_local_report(rep, self.out)
        prompt_file = hpath.with_name(hpath.stem + "_prompt.md")
        self.assertTrue(prompt_file.exists())

        # 웹 검증 리포트용 피드백 프롬프트 생성 확인
        w_rep = run_check("에펠탑은 1889년에 완공되었다. 높이는 450미터이다.", s, backend=MockBackend(), progress=lambda _: None)
        w_prompt = build_web_feedback_prompt(w_rep)
        self.assertTrue(w_prompt.startswith(FEEDBACK_PROMPT_MARKER))
        self.assertEqual(classify_clipboard_text(w_prompt, auto_mode="all_auto").recommended_action, "ignore")

        # 오버레이 UI에서 프롬프트 복사 버튼 활성화 및 복사 동작 확인
        app = OverlayApp(settings=s, mock=True)
        try:
            app._render_local_report(rep, hpath)
            self.assertEqual(str(app.copy_prompt_btn["state"]), "normal")
            self.assertTrue(app.copy_feedback_prompt())
        finally:
            app.close()


if __name__ == "__main__":
    unittest.main()
