"""로컬 인용 검증기 종합 테스트: PDF · Markdown · 코드 · HWPX · DOCX + 온디맨드 권한 + MCP 서버."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unicodedata
import unittest
import zipfile
from pathlib import Path

import pymupdf

from hallucheck.citations import parse_citations_regex, parse_locator_text
from hallucheck.claude_setup import install_claude_desktop_config
from hallucheck.config import ROOT, Settings
from hallucheck.documents import load_document, resolve_locator
from hallucheck.local_report import render_local_html, save_local_report
from hallucheck.local_verifier import run_local_check
from hallucheck.permissions import PermissionManager, PromptDecision
from hallucheck.resolver import FileResolver


def _make_settings(tmp: Path) -> Settings:
    return Settings("gpt-5.4-mini", "gpt-5.4-mini", "gpt-5.4", "openai", "g", "low", 12, 4, "ctrl+alt+h", tmp)


def _create_sample_pdf(path: Path) -> None:
    """표지(i, ii) 뒤 실제 3페이지가 인쇄 쪽 번호 '1'을 갖는 4쪽짜리 PDF 생성."""
    doc = pymupdf.open()
    texts = [
        "표지: 2026년도 클라우드 구축 계약서",
        "목차: 1. 목적 ... p.1 / 2. 대금 지급 ... p.2",
        "제1조 (계약 기간)\n본 용역의 계약 기간은 2년으로 한다.\n착수일은 2026년 3월 1일이다.",
        "제2조 (계약 금액)\n총 계약 금액은 35,000,000원(부가세 별도)으로 한다.\n지체상금률은 0.15%이다.",
    ]
    for t in texts:
        page = doc.new_page()
        # 한글 폰트 지원(cjk/helv): insert_htmlbox로 유니코드 텍스트 안전 삽입
        page.insert_htmlbox(pymupdf.Rect(50, 50, 540, 750), f"<p>{t.replace(chr(10), '<br>')}</p>")
    # 0~1번 페이지(표지·목차)는 로마자 i, ii / 2번 페이지(실제 3쪽)부터 아라비아 숫자 1, 2
    doc.set_page_labels([
        {"startpage": 0, "prefix": "", "style": "r", "firstpagenum": 1},
        {"startpage": 2, "prefix": "", "style": "D", "firstpagenum": 1},
    ])
    doc.save(path)
    doc.close()


def _create_sample_hwpx(path: Path) -> None:
    """헤더 스타일, 본문 문단, 표(<hp:tbl>), 쪽 나눔(pageBreak)을 포함한 실제 구조의 HWPX 생성."""
    header_xml = """<?xml version="1.0" encoding="UTF-8"?>
<hh:head xmlns:hh="http://www.owpml.org/owpml/2021/head">
  <hh:refList>
    <hh:styles>
      <hh:style id="0" name="바탕글" engName="Normal"/>
      <hh:style id="1" name="개요 1" engName="Outline 1"/>
    </hh:styles>
  </hh:refList>
</hh:head>"""
    section0_xml = """<?xml version="1.0" encoding="UTF-8"?>
<hp:sec xmlns:hp="http://www.owpml.org/owpml/2021/paragraph">
  <hp:p styleIDRef="1" pageBreak="0">
    <hp:run><hp:t>1. 사업 개요</hp:t></hp:run>
  </hp:p>
  <hp:p styleIDRef="0" pageBreak="0">
    <hp:run><hp:t>본 사업의 주관 기관은 한국데이터연구원이며 참여 인력은 12명이다.</hp:t></hp:run>
  </hp:p>
  <hp:p styleIDRef="1" pageBreak="1">
    <hp:run><hp:t>2. 예산 계획</hp:t></hp:run>
  </hp:p>
  <hp:p styleIDRef="0" pageBreak="0">
    <hp:run>
      <hp:t>세부 예산 내역은 아래 표와 같다.</hp:t>
      <hp:tbl>
        <hp:tr>
          <hp:tc><hp:subList><hp:p><hp:run><hp:t>항목</hp:t></hp:run></hp:p></hp:subList></hp:tc>
          <hp:tc><hp:subList><hp:p><hp:run><hp:t>금액</hp:t></hp:run></hp:p></hp:subList></hp:tc>
        </hp:tr>
        <hp:tr>
          <hp:tc><hp:subList><hp:p><hp:run><hp:t>GPU 서버 임차</hp:t></hp:run></hp:p></hp:subList></hp:tc>
          <hp:tc><hp:subList><hp:p><hp:run><hp:t>3,500만 원</hp:t></hp:run></hp:p></hp:subList></hp:tc>
        </hp:tr>
      </hp:tbl>
    </hp:run>
  </hp:p>
</hp:sec>"""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Contents/header.xml", header_xml)
        zf.writestr("Contents/section0.xml", section0_xml)


def _create_sample_docx(path: Path) -> None:
    """스타일, 헤딩, 렌더링 페이지 나눔(lastRenderedPageBreak), 표(<w:tbl>)를 포함한 DOCX 생성."""
    styles_xml = """<?xml version="1.0" encoding="UTF-8"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:style w:type="paragraph" w:styleId="Heading1">
    <w:name w:val="heading 1"/>
    <w:pPr><w:outlineLvl w:val="0"/></w:pPr>
  </w:style>
</w:styles>"""
    doc_xml = """<?xml version="1.0" encoding="UTF-8"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p>
      <w:pPr><w:pStyle w:val="Heading1"/></w:pPr>
      <w:r><w:t>1. 보안 수칙</w:t></w:r>
    </w:p>
    <w:p>
      <w:r><w:t>외부 반출 시 보안 담당자의 사전 승인을 받아야 한다.</w:t></w:r>
    </w:p>
    <w:p>
      <w:pPr><w:pStyle w:val="Heading1"/></w:pPr>
      <w:r><w:lastRenderedPageBreak/><w:t>2. 계약 해지</w:t></w:r>
    </w:p>
    <w:p>
      <w:r><w:t>을은 정당한 사유 없이 계약을 임의로 해지할 수 없다.</w:t></w:r>
    </w:p>
    <w:tbl>
      <w:tr>
        <w:tc><w:p><w:r><w:t>위약금 비율</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>10%</w:t></w:r></w:p></w:tc>
      </w:tr>
    </w:tbl>
  </w:body>
</w:document>"""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/styles.xml", styles_xml)
        zf.writestr("word/document.xml", doc_xml)


def _create_sample_markdown(path: Path) -> None:
    md = """# 프로젝트 운영 가이드

```python
# 코드블록 내부 주석은 마크다운 헤딩으로 오인되면 안 됨
x = 1
```

## 1. 배포 주기
정기 배포는 매주 화요일 오후 2시에 진행한다.

## 2. 장애 대응
심각도 1등급 장애 발생 시 15분 이내에 상황실을 개설한다.
"""
    path.write_text(md.strip() + "\n", encoding="utf-8")


def _create_sample_code(path: Path) -> None:
    code = '''"""결제 수수료 계산 모듈."""

DEFAULT_RATE = 0.03


class BillingService:
    def calc_fee(self, amount: int) -> int:
        """기본 수수료율은 3%이며 최소 수수료는 500원이다."""
        return max(500, int(amount * DEFAULT_RATE))


def retry_limit() -> int:
    """최대 재시도 횟수는 5회이다."""
    return 5
'''
    path.write_text(code, encoding="utf-8")


class LocalCitationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "docs"
        self.out = Path(self._tmp.name) / "reports"
        self.root.mkdir(parents=True)

        _create_sample_pdf(self.root / "계약서_최종.pdf")
        _create_sample_hwpx(self.root / "사업계획서.hwpx")
        _create_sample_docx(self.root / "운영규정.docx")
        _create_sample_markdown(self.root / "guide.md")
        _create_sample_code(self.root / "billing.py")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_all_five_formats_and_planted_hallucinations(self) -> None:
        """PDF, HWPX, DOCX, Markdown, 코드 5종 문서에 대해 정상 인용과 심어둔 환각들을 모두 잡아내는지 검증."""
        answer = "\n".join([
            # 1) PDF 인쇄 쪽 번호 '1'(실제 3쪽) + 직접 인용문 일치 → matched
            '1. 용역 계약 기간은 "본 용역의 계약 기간은 2년으로 한다"라고 명시되어 있습니다 (근거: 계약서_최종.pdf, 1페이지).',
            # 2) PDF 금액 표기 변환 일치 (3,500만 원 == 35,000,000원) → matched
            "2. 총 계약 금액은 3,500만 원입니다 (근거: 계약서_최종.pdf, 2페이지).",
            # 3) PDF 존재하지 않는 페이지 → location_not_found
            "3. 하자보수 기간은 5년입니다 (근거: 계약서_최종.pdf, 40페이지).",
            # 4) HWPX 표 수치 충돌 (3,200만 원 vs 실제 3,500만 원) → conflict
            "4. GPU 서버 임차 예산은 3,200만 원으로 책정되었습니다 (근거: 사업계획서.hwpx, 표 1).",
            # 5) HWPX 섹션 일치 → matched
            "5. 주관 기관은 한국데이터연구원이며 참여 인력은 12명입니다 (근거: 사업계획서.hwpx, '1. 사업 개요' 항목).",
            # 6) DOCX 부정 극성 반전 ('해지할 수 있다' vs '해지할 수 없다') → conflict
            "6. 을은 계약을 임의로 해지할 수 있다 (근거: 운영규정.docx, '2. 계약 해지' 섹션).",
            # 7) Markdown 위치만 틀림 (장애 대응 내용을 1. 배포 주기 섹션으로 잘못 인용) → wrong_location
            "7. 심각도 1등급 장애 발생 시 15분 이내에 상황실을 개설합니다 (근거: guide.md, '1. 배포 주기' 섹션).",
            # 8) Python 코드 심볼(메서드) 일치 → matched
            "8. `billing.py`의 `calc_fee` 메서드는 기본 수수료율 3%와 최소 수수료 500원을 적용합니다.",
            # 9) 존재하지 않는 파일 환각 → file_not_found
            "9. 별도 보안 서약서는 3년간 보관합니다 (근거: 보안서약서_2026.hwpx, 1페이지).",
            # 10) 유사 파일명 오타(사업계획서_초안.hwpx vs 사업계획서.hwpx) → file_uncertain
            "10. 참여 인력은 12명입니다 (근거: 사업계획서_초안.hwpx, 1페이지).",
            # 11) 근거 표기가 누락된 구체 수치 주장 → uncited
            "11. 별도 유지보수 비용은 매월 150만 원씩 추가로 청구됩니다.",
        ])

        perms = PermissionManager(allow_prompt=False)
        perms.grant(self.root, scope="once")
        report = run_local_check(
            answer,
            _make_settings(self.out),
            permissions=perms,
            use_llm=False,
            progress=lambda _: None,
        )

        # 'once' 권한은 실행 직후 자동 회수되어야 함!
        self.assertEqual(perms.allowed_roots(), [])

        self.assertEqual(len(report.items), 11)
        verdicts = [it.verdict for it in report.items]
        self.assertEqual(verdicts[0], "matched")            # PDF 인쇄 쪽 라벨 + 인용문
        self.assertEqual(verdicts[1], "matched")            # PDF 3,500만 원 == 35,000,000원
        self.assertEqual(verdicts[2], "location_not_found") # PDF 40페이지 범위 초과
        self.assertEqual(verdicts[3], "conflict")           # HWPX 표 금액 충돌
        self.assertIn("3,200만 원", report.items[3].diff_note or "")
        self.assertIn("3,500만 원", report.items[3].diff_note or "")
        self.assertEqual(verdicts[4], "matched")            # HWPX 섹션 일치
        self.assertEqual(verdicts[5], "conflict")           # DOCX 있다 vs 없다 극성 반전
        self.assertEqual(verdicts[6], "wrong_location")     # Markdown 위치만 틀림
        self.assertIn("2. 장애 대응", report.items[6].actual_location or "")
        self.assertEqual(verdicts[7], "matched")            # Python AST 메서드 일치
        self.assertEqual(verdicts[8], "file_not_found")     # 없는 파일
        self.assertEqual(verdicts[9], "file_uncertain")     # 유사 이름 파일 후보 존재
        self.assertEqual(verdicts[10], "uncited")           # 근거 미표기 사실 문장

        # HTML + JSON 리포트 생성 검증
        html_path = save_local_report(report, self.out)
        self.assertTrue(html_path.exists())
        self.assertTrue(html_path.with_suffix(".json").exists())
        html = render_local_html(report)
        self.assertIn("주장: 3,200만 원", html)
        self.assertIn("#page=3", html)  # PDF 인쇄 1쪽 → 실제 3페이지 딥링크!

    def test_on_demand_permission_callback_and_security(self) -> None:
        """온디맨드 권한 프롬프트(once vs session), 경로 탈출 차단, 민감 파일(.env) 차단을 검증."""
        # 허용 폴더 내부에 민감 파일(.env) 생성 + 허용 폴더 외부에 비밀 파일 생성
        (self.root / ".env").write_text("OPENAI_API_KEY=sk-secret\n", encoding="utf-8")
        outside = Path(self._tmp.name) / "outside_secret.md"
        outside.write_text("외부 비공개 문서 내용입니다.\n", encoding="utf-8")

        prompt_calls: list[list[str]] = []

        def fake_prompt(refs: list[str], cand: Path | None, reason: str) -> PromptDecision:
            prompt_calls.append(refs)
            return PromptDecision(approved_folders=[self.root], scope="session")

        perms = PermissionManager(allow_prompt=True, prompt_fn=fake_prompt)
        self.assertEqual(perms.allowed_roots(), [])

        # 첫 호출: 허용 폴더가 없으므로 fake_prompt가 자동 호출되어 session 권한 부여
        ans = "정기 배포는 매주 화요일 오후 2시에 진행한다 (근거: guide.md, 7~9행)."
        rep1 = run_local_check(ans, _make_settings(self.out), permissions=perms, use_llm=False, progress=lambda _: None)
        self.assertEqual(len(prompt_calls), 1)
        self.assertEqual(rep1.items[0].verdict, "matched")
        # session 범위이므로 여전히 유지됨
        self.assertEqual(len(perms.allowed_roots()), 1)

        # 허용 폴더 밖 절대경로 인용 시 보안 차단(file_uncertain / denied)
        evil_ans = f"외부 문서입니다 (근거: {outside}, 1행)."
        rep2 = run_local_check(evil_ans, _make_settings(self.out), permissions=perms, use_llm=False, progress=lambda _: None)
        self.assertEqual(rep2.items[0].verdict, "file_uncertain")
        self.assertEqual(rep2.items[0].file_res.status, "denied")

        # 허용 폴더 내부여도 .env 파일은 인덱싱·접근 차단
        self.assertFalse(perms.is_path_allowed(self.root / ".env"))

        # 권한 전체 회수
        self.assertEqual(perms.revoke_all(), 1)
        self.assertEqual(perms.allowed_roots(), [])

    def test_nfd_korean_filename_and_multi_citation_line(self) -> None:
        """macOS식 NFD 자모 분리 파일명 매칭과 한 줄 다중 인용 분리를 검증."""
        nfd_name = unicodedata.normalize("NFD", "회의록_요약.md")
        (self.root / nfd_name).write_text("# 결정 사항\n출시일은 2026년 5월 10일이다.\n", encoding="utf-8")

        perms = PermissionManager(allow_prompt=False)
        perms.grant(self.root, scope="session")
        resolver = FileResolver(perms)
        res = resolver.resolve("회의록_요약.md")  # NFC 질의
        self.assertEqual(res.status, "found")

        # 한 문장에 두 개의 인용이 들어간 경우 각각 독립 절로 파싱·검증
        multi = "출시일은 2026년 5월 10일이고 (근거: 회의록_요약.md, 2행), 최대 재시도 횟수는 5회입니다 (근거: billing.py:12-14)."
        rep = run_local_check(multi, _make_settings(self.out), permissions=perms, use_llm=False, progress=lambda _: None)
        self.assertEqual([it.verdict for it in rep.items], ["matched", "matched"])

    def test_markdown_codefence_comment_not_heading_and_binary_hwp_guard(self) -> None:
        """마크다운 코드펜스 안의 # 주석이 섹션으로 잡히지 않고, 구형 바이너리 .hwp는 친절히 안내하는지 확인."""
        md_doc = load_document(self.root / "guide.md")
        titles = [s.title for s in md_doc.sections]
        self.assertEqual(titles, ["프로젝트 운영 가이드", "1. 배포 주기", "2. 장애 대응"])

        # OLE 헤더를 가진 가짜 구형 .hwp 파일
        fake_hwp = self.root / "legacy.hwpx"
        fake_hwp.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)
        hwp_doc = load_document(fake_hwp)
        loc_res = resolve_locator(hwp_doc, parse_locator_text("1페이지"))
        self.assertEqual(loc_res.status, "unverifiable")
        self.assertIn(".hwpx", loc_res.note or "")

    def test_claude_config_installer_and_mcp_stdio_roundtrip(self) -> None:
        """Claude 설정 병합 설치기와 실제 MCP stdio 서버 프로토콜 왕복 호출을 검증."""
        cfg_file = Path(self._tmp.name) / "Claude" / "claude_desktop_config.json"
        cfg_file.parent.mkdir(parents=True)
        cfg_file.write_text(json.dumps({"mcpServers": {"other": {"command": "node"}}}), encoding="utf-8")

        updated = install_claude_desktop_config([cfg_file])
        self.assertEqual(updated, [cfg_file])
        self.assertTrue(cfg_file.with_suffix(".json.bak").exists())
        merged = json.loads(cfg_file.read_text(encoding="utf-8"))
        self.assertIn("other", merged["mcpServers"])
        self.assertIn("hallucheck", merged["mcpServers"])

        # MCP 서버 도구 등록 상태 및 온디맨드 권한·문서 읽기·검증 도구 왕복 호출 검증
        import hallucheck.mcp_server as ms

        registered = [t.name for t in ms.mcp._tool_manager.list_tools()]
        for expected in (
            "verify_local_citations",
            "grant_folder_access",
            "manage_folder_permissions",
            "list_allowed_files",
            "read_local_document",
            "verify_web_claims",
        ):
            self.assertIn(expected, registered)

        orig_perms = ms.SESSION_PERMISSIONS
        try:
            ms.SESSION_PERMISSIONS = PermissionManager(
                allow_prompt=True,
                prompt_fn=lambda refs, cand, reason: PromptDecision(approved_folders=[self.root], scope="session"),
            )
            self.assertIn("허용된 로컬 폴더가 없습니다", ms.manage_folder_permissions("list"))

            # HWPX 문서 읽기 → 위치 표지 포함 확인 (자동으로 폴더 승인 콜백 호출됨)
            doc_txt = ms.read_local_document("사업계획서.hwpx", locator="표 1")
            self.assertIn("GPU 서버 임차", doc_txt)
            self.assertIn("3,500만 원", doc_txt)

            # Claude가 작성한 답변을 verify_local_citations 도구로 검증
            check_out = ms.verify_local_citations(
                "GPU 서버 임차 예산은 3,500만 원입니다 (근거: 사업계획서.hwpx, 표 1).",
                deterministic_only=True,
                open_report=False,
            )
            self.assertIn("일치 1", check_out)
            self.assertIn("권한 1개를 모두 회수", ms.manage_folder_permissions("revoke_all"))
        finally:
            ms.SESSION_PERMISSIONS = orig_perms


if __name__ == "__main__":
    unittest.main()
