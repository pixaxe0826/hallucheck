"""Document input formats, complete text batching, modes, provenance and entrypoints."""
import io
import gc
import json
import re
import tempfile
import time
import threading
import weakref
import unittest
import zipfile
from contextlib import redirect_stdout
from dataclasses import asdict
from html import escape
from pathlib import Path
from unittest.mock import patch

import pymupdf

from hallucheck.config import Settings
from hallucheck.document_report import build_document_feedback_prompt, document_summary, save_document_report
from hallucheck.document_verifier import run_document_check
from hallucheck.documents import DocumentChunk, ParsedDocument
from hallucheck.history import list_history
from hallucheck.models import Claim, Evidence, Source, Verdict
from hallucheck.overlay import OverlayApp
from hallucheck.permissions import PermissionManager
from hallucheck.web_documents import WebDocument


def create_input(path, paragraphs):
    if path.suffix == ".pdf":
        with pymupdf.open() as pdf:
            for paragraph in paragraphs:
                page = pdf.new_page()
                if paragraph:
                    page.insert_textbox(pymupdf.Rect(25, 25, 570, 800), paragraph, fontsize=10)
            pdf.save(path)
    elif path.suffix == ".docx":
        body = "".join(f"<w:p><w:r><w:t>{escape(p)}</w:t></w:r></w:p>" for p in paragraphs)
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>' + body + '</w:body></w:document>')
    else:
        body = "".join(f"<hp:p><hp:run><hp:t>{escape(p)}</hp:t></hp:run></hp:p>" for p in paragraphs)
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("Contents/section0.xml", '<sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph">' + body + '</sec>')


class ResearchBackend:
    def __init__(self):
        self.inputs, self.searched = [], []
        self.fail_first = False
        self.invalid_span = False
    def describe(self):
        return "controlled test backend"
    def extract_claims(self, text):
        self.inputs.append(text)
        if self.fail_first and len(self.inputs) == 1:
            raise RuntimeError("must-not-copy-sensitive-error-detail")
        if self.invalid_span:
            return [Claim("Invented fact is 900 days.", "not actually in the document")]
        return [Claim(line.strip(), line.strip()) for line in text.splitlines() if line.strip()]
    def search(self, claim):
        self.searched.append(claim)
        return Evidence("Controlled evidence", [Source("https://example.org/policy", "Test source", claim)])
    def judge(self, claim, evidence):
        return Verdict("supported", 0.9, "Controlled test verdict", None, [1])


class DocumentInputTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.inputs = self.root / "inputs"
        self.refs = self.root / "references"
        self.inputs.mkdir()
        self.refs.mkdir()
        (self.refs / "spec.md").write_text("The timeout is 10 seconds.", encoding="utf8")
        self.settings = Settings.from_env(self.root / ".env")
        self.settings.report_dir = self.root / "reports"
        self.settings.max_workers = 3
        self.settings.max_claims = 12
        self.local_fact = "The timeout is 10 seconds (source: spec.md#L1)."
        self.public_fact = "Public policy lasts 20 days."
    def tearDown(self):
        self.temp.cleanup()
    def permissions(self, include_input=False):
        permissions = PermissionManager(allow_prompt=False)
        permissions.grant(self.refs, "once")
        if include_input:
            permissions.grant(self.inputs, "once")
        return permissions
    def run_document(self, path, **kwargs):
        return run_document_check(path, self.settings, kwargs.pop("permissions", self.permissions()),
                                  progress=lambda _: None, **kwargs)

    def test_pdf_docx_hwpx_read_and_verify_local_plus_uncited_claim(self):
        for extension in ("pdf", "docx", "hwpx"):
            with self.subTest(extension=extension):
                path = self.inputs / ("input." + extension)
                create_input(path, [self.local_fact, self.public_fact])
                backend = ResearchBackend()
                permissions = self.permissions()
                with patch.object(permissions, "grant", wraps=permissions.grant) as grant:
                    report = self.run_document(path, permissions=permissions, backend=backend, use_llm=False, mock=True)
                    grant.assert_not_called()
                self.assertEqual(report.source_type, extension)
                self.assertEqual(report.citation_report.items[0].verdict, "matched")
                self.assertTrue(report.citation_report.items[0].citation.input_location)
                if extension != "pdf":
                    self.assertIn("페이지 미확정", report.citation_report.items[0].citation.input_location)
                self.assertEqual(report.web_status, "completed")
                self.assertEqual(backend.searched, [self.public_fact])
                self.assertNotIn("timeout", " ".join(backend.inputs))
                self.assertTrue(report.web_report.results[0].claim.input_location)
                self.assertFalse(permissions.allowed_roots())

    def test_web_url_citation_uses_direct_source_and_uncited_uses_search(self):
        path = self.inputs / "input.docx"
        create_input(path, [self.local_fact, "The delay is 20 seconds [policy](https://example.org/policy).", self.public_fact])
        document = ParsedDocument(Path("web.md"), "markdown", lines=["The delay is 20 seconds."],
                                  source_url="https://example.org/policy")
        remote = WebDocument(document, "https://example.org/policy", "2026-12-04", "0" * 64)
        backend = ResearchBackend()
        with patch("hallucheck.web_documents.load_web_document", return_value=remote) as download:
            report = self.run_document(path, backend=backend, use_llm=False, mock=True)
        download.assert_called_once_with("https://example.org/policy")
        self.assertEqual([i.verdict for i in report.citation_report.items], ["matched", "matched"])
        self.assertEqual(backend.searched, [self.public_fact])

    def test_local_mode_avoids_web_and_web_mode_avoids_local_grants(self):
        path = self.inputs / "input.hwpx"
        create_input(path, [self.local_fact, self.public_fact])
        backend = ResearchBackend()
        report = self.run_document(path, mode="local", backend=backend, use_llm=False)
        self.assertEqual(report.web_status, "not_requested")
        self.assertFalse(backend.inputs)
        permissions = PermissionManager(allow_prompt=False)
        with patch.object(permissions, "ensure_roots_for_verification") as ask:
            report = self.run_document(path, mode="web", backend=backend, permissions=permissions)
        ask.assert_not_called()
        self.assertIsNone(report.citation_report)
        self.assertEqual(len(report.web_report.results), 2)

    def test_no_api_reports_not_run_and_never_all_verified(self):
        path = self.inputs / "input.pdf"
        create_input(path, [self.public_fact])
        with patch("hallucheck.document_verifier.has_any_llm_api_key", return_value=False), patch("hallucheck.document_verifier.make_backend") as make:
            report = self.run_document(path)
        make.assert_not_called()
        self.assertEqual(report.web_status, "not_run")
        prompt = build_document_feedback_prompt(asdict(report))
        self.assertIn("NOT RUN", prompt)
        self.assertNotIn("모두 일치", prompt)
        self.assertEqual(document_summary(asdict(report))[1], "warning")

    def test_scanned_empty_and_partial_pdf_are_explicit(self):
        path = self.inputs / "scan.pdf"
        create_input(path, [""])
        with self.assertRaisesRegex(ValueError, "스캔|텍스트"):
            self.run_document(path)
        path = self.inputs / "partial.pdf"
        create_input(path, [self.public_fact, ""])
        report = self.run_document(path, backend=ResearchBackend())
        self.assertEqual(report.total_units, 2)
        self.assertTrue(any("PDF 페이지 1개" in w for w in report.warnings))

    def test_long_document_is_batched_through_the_last_paragraph(self):
        path = self.inputs / "long.docx"
        paragraphs = [f"Public policy number {i} lasts {i + 1} days." for i in range(400)]
        create_input(path, paragraphs)
        self.settings.max_claims = 1000
        backend = ResearchBackend()
        report = self.run_document(path, backend=backend)
        self.assertGreater(report.total_batches, 1)
        self.assertEqual(report.analyzed_batches, report.total_batches)
        self.assertEqual(len(report.web_report.results), len(paragraphs))
        self.assertIn(paragraphs[-1], backend.searched)
        self.assertEqual(report.extracted_characters, len(report.text))

    def test_failed_batch_and_untraceable_claims_are_not_silently_accepted(self):
        path = self.inputs / "long.docx"
        create_input(path, [f"Public policy number {i} lasts {i + 1} days." for i in range(400)])
        backend = ResearchBackend()
        backend.fail_first = True
        report = self.run_document(path, backend=backend)
        self.assertEqual(report.web_status, "partial")
        self.assertEqual(report.analyzed_batches, report.total_batches - 1)
        self.assertTrue(report.web_report.results)
        self.assertNotIn("must-not-copy", " ".join(report.warnings))
        backend = ResearchBackend()
        backend.invalid_span = True
        report = self.run_document(path, backend=backend)
        self.assertFalse(report.web_report.results)
        self.assertEqual(report.web_status, "partial")

    def test_repeated_claims_preserve_locations_and_search_once(self):
        path = self.inputs / "repeat.docx"
        create_input(path, [self.public_fact, self.public_fact])
        backend = ResearchBackend()
        report = self.run_document(path, backend=backend)
        self.assertEqual(len(backend.searched), 1)
        self.assertIn("2", report.web_report.results[0].claim.input_location)

    def test_pdf_wrapped_quote_preserves_actual_source_span(self):
        path = self.inputs / "wrapped.pdf"
        create_input(path, ["Public policy\nlasts 20 days."])
        backend = ResearchBackend()
        with patch.object(backend, "extract_claims", return_value=[Claim("Public policy lasts 20 days.", "Public policy lasts 20 days.")]):
            report = self.run_document(path, backend=backend)
        self.assertEqual(len(report.web_report.results), 1)
        self.assertIn("\n", report.web_report.results[0].claim.span)
        self.assertEqual(report.web_status, "completed")

    def test_cli_auto_detects_binary_file_and_mcp_requires_input_permission(self):
        from hallucheck.__main__ import main
        from hallucheck import mcp_server
        path = self.inputs / "input.pdf"
        create_input(path, [self.local_fact])
        with patch("hallucheck.__main__.Settings.from_env", return_value=self.settings), redirect_stdout(io.StringIO()):
            code = main(["--file", str(path), "--local", "--folder", str(self.refs), "--deterministic", "--no-open", "--no-prompt"])
        self.assertEqual(code, 0)
        entry = list_history(self.settings.report_dir)[0]
        self.assertEqual(entry.kind, "document")
        denied = PermissionManager(allow_prompt=False)
        with patch.object(mcp_server, "SESSION_PERMISSIONS", denied), patch("hallucheck.document_verifier.load_document") as load:
            result = mcp_server.verify_document(str(path), deterministic_only=True, open_report=False)
        self.assertIn("NOT RUN", result)
        load.assert_not_called()
        with patch.object(mcp_server, "SESSION_PERMISSIONS", self.permissions(include_input=True)), patch.object(mcp_server.Settings, "from_env", return_value=self.settings):
            result = mcp_server.verify_document(str(path), mode="local", deterministic_only=True, open_report=False)
        self.assertIn("문서:", result)

    def test_gui_file_choice_result_history_and_scale_rebuild(self):
        path = self.inputs / "input.docx"
        create_input(path, [self.local_fact, self.public_fact])
        app = OverlayApp(self.settings, mock=True)
        try:
            app.root.update()
            with patch.object(app.filedialog, "askopenfilename", new=lambda **_: ""), patch.object(app, "_start_document_verification") as start:
                app.document_btn.invoke()
                start.assert_not_called()
            with patch.object(app.filedialog, "askopenfilename", new=lambda **_: str(path)), patch.object(app, "_start_document_verification") as start:
                app.document_mode_var.set("웹 검증")
                app.document_btn.invoke()
                start.assert_called_once_with(path, "web")
            app.permissions.grant(self.refs, "once")
            app._start_document_verification(path, "auto")
            deadline = time.monotonic() + 12
            while app._last_report_kind != "document" and time.monotonic() < deadline:
                app.root.update()
                time.sleep(.02)
            self.assertEqual(app._last_report_kind, "document")
            self.assertEqual(len(app.cards_frame.winfo_children()), 2)
            self.assertTrue(app._last_html_path.exists())
            data = json.loads(app._last_html_path.with_suffix(".json").read_text(encoding="utf8"))
            self.assertEqual(data["source_type"], "docx")
            self.assertIn("입력 문서 위치", app._last_html_path.read_text(encoding="utf8"))
            self.assertEqual(list_history(self.settings.report_dir)[0].kind, "document")
            self.assertTrue(app.load_history_at(0))
            app._rebuild_for_ui_scale()
            self.assertEqual(app._last_report_kind, "document")
            self.assertEqual(len(app.cards_frame.winfo_children()), 2)
        finally:
            app.close()

    def test_closing_during_document_job_does_not_retain_tk_in_worker(self):
        path = self.inputs / "closing.docx"
        create_input(path, [self.local_fact])
        app = OverlayApp(self.settings, mock=True)
        app.permissions.grant(self.refs, "once")
        started, release = threading.Event(), threading.Event()
        busy = app._busy
        reference = weakref.ref(app)
        def slow(*args, **kwargs):
            started.set()
            if not release.wait(5):
                raise TimeoutError("test release missing")
            gc.collect()  # A worker collection must not own a dead Tk interpreter.
            return run_document_check(*args, **kwargs)
        with patch("hallucheck.overlay.run_document_check", side_effect=slow):
            try:
                app._start_document_verification(path, "local")
                self.assertTrue(started.wait(3))
                app.close()
                del app
                gc.collect()
                self.assertIsNone(reference())
            finally:
                release.set()
                deadline = time.monotonic() + 6
                while busy.locked() and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertFalse(busy.locked())


if __name__ == "__main__":
    unittest.main()
