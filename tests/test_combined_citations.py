"""Real HTTP downloads, mixed-source routing and independent failure results."""
import io
import json
import tempfile
import threading
import unittest
import zipfile
from contextlib import redirect_stdout
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pymupdf

from hallucheck.citations import parse_citations_regex
from hallucheck.clipboard_watch import classify_clipboard_text
from hallucheck.config import Settings
from hallucheck.feedback_prompt import build_local_feedback_prompt
from hallucheck.history import list_history
from hallucheck.local_report import save_local_report
from hallucheck.local_verifier import run_local_check, run_mixed_check
from hallucheck.overlay import OverlayApp
from hallucheck.permissions import PermissionManager
from hallucheck.web_documents import WebSourceError, _public_addresses, load_web_document


class CombinedCitationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.settings = Settings.from_env(self.root / ".env")
        self.settings.report_dir = self.root / "reports"
        self.settings.max_workers = 4
        self.docs = self.root / "docs"
        self.docs.mkdir()
        (self.docs / "spec.md").write_text("The timeout is 10 seconds.\n", encoding="utf8")
        self.permissions = PermissionManager(allow_prompt=False)
        self.permissions.grant(self.docs, scope="once")
        self.requests = Counter()
        self.routes = {
            "/policy": (200, "text/html; charset=utf-8", b"<html><head><script>False timeout 99 seconds</script></head><body><h1>Policy</h1><p>The timeout is 20 seconds.</p></body></html>"),
            "/blocked": (403, "text/html", b"access denied"),
            "/login": (200, "text/html", b"<title>Sign in</title><p>The timeout is 20 seconds.</p>"),
            "/large": (200, "text/plain", b"x" * 1024),
            "/redirect": (302, "/policy", b""),
            "/private-redirect": (302, "http://127.0.0.1/secret", b""),
        }
        requests, routes = self.requests, self.routes
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests[self.path] += 1
                status, kind, body = routes.get(self.path, (404, "text/plain", b"missing"))
                if callable(body):
                    body = body()
                self.send_response(status)
                self.send_header("Location" if status == 302 else "Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *_):
                pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://example.test:{self.server.server_port}"
        # Exercise actual HTTP transport against a controlled server; keep the
        # production address policy for every other hostname, including redirects.
        self.dns = patch("hallucheck.web_documents._public_addresses",
                         side_effect=lambda h, p: ["127.0.0.1"] if h == "example.test" else _public_addresses(h, p))
        self.dns.start()

    def tearDown(self):
        self.dns.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def check(self, text):
        return run_mixed_check(text, self.settings, self.permissions, use_llm=False, progress=lambda _: None)

    def test_mixed_local_and_actual_html_with_separate_verdicts(self):
        text = f'The timeout is 10 seconds (source: spec.md#L1).\nThe timeout is 99 seconds [policy]({self.base}/policy).'
        report = self.check(text)
        self.assertEqual(len(report.items), 2)
        self.assertEqual(report.items[0].verdict, "matched")
        self.assertEqual(report.items[1].verdict, "conflict")
        self.assertIn("20 seconds", report.items[1].excerpt)
        self.assertNotIn("False timeout", report.items[1].excerpt)
        self.assertEqual(report.items[1].source_url, self.base + "/policy")
        self.assertEqual(report.items[1].loc_res.open_uri, self.base + "/policy")
        self.assertEqual(len(report.items[1].source_sha256), 64)
        self.assertFalse(self.permissions.allowed_roots(), "once grants must be consumed")

    def test_web_files_pdf_and_office_without_filename(self):
        with pymupdf.open() as pdf:
            pdf.new_page().insert_text((30, 40), "The timeout is 20 seconds.")
            pdf.new_page().insert_text((30, 40), "The timeout is 30 seconds.")
            self.routes["/download?id=1"] = (200, "application/pdf", pdf.tobytes())
        report = self.check(f'The timeout is 30 seconds [report]({self.base}/download?id=1#page=2).')
        item = report.items[0]
        self.assertEqual(item.verdict, "matched")
        self.assertIn("#page=2", item.loc_res.open_uri)
        for ext, name, xml in [
            ("docx", "word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>The timeout is 20 seconds.</w:t></w:r></w:p></w:body></w:document>'),
            ("hwpx", "Contents/section0.xml", '<sec xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"><hp:p><hp:run><hp:t>The timeout is 20 seconds.</hp:t></hp:run></hp:p></sec>'),
        ]:
            data = io.BytesIO()
            with zipfile.ZipFile(data, "w") as archive:
                archive.writestr(name, xml)
            self.routes["/" + ext] = (200, "application/octet-stream", data.getvalue())
            remote = load_web_document(self.base + "/" + ext)
            self.assertEqual(remote.document.doc_type, ext)
            self.assertIn("20 seconds", remote.document.full_text)

    def test_blocked_source_is_not_false_and_does_not_discard_local(self):
        report = self.check(f'The timeout is 10 seconds (source: spec.md#L1).\nThe timeout is 20 seconds [policy]({self.base}/blocked).')
        self.assertEqual([i.verdict for i in report.items], ["matched", "source_unavailable"])
        self.assertIn("403", report.items[1].explanation)
        prompt = build_local_feedback_prompt(report)
        self.assertNotIn("모두 일치", prompt)
        self.assertIn("웹 확인 불가", prompt)
        with self.assertRaises(WebSourceError):
            load_web_document(self.base + "/login")

    def test_routing_never_sends_web_url_to_local_permissions(self):
        with patch.object(self.permissions, "ensure_roots_for_verification") as ask:
            report = self.check(f'The timeout is 20 seconds [policy]({self.base}/policy).')
            ask.assert_not_called()
        self.assertEqual(report.items[0].verdict, "matched")
        self.assertEqual(parse_citations_regex(self.base + "/report.pdf", include_uncited=False), [])
        with patch("hallucheck.web_documents.load_web_document") as fetch:
            run_local_check(f'The timeout is 20 seconds [policy]({self.base}/report.pdf).', self.settings,
                            self.permissions, use_llm=False, progress=lambda _: None)
            fetch.assert_not_called()

    def test_parallel_download_and_local_check_and_duplicate_url(self):
        from hallucheck import local_verifier
        local_started = threading.Event()
        original = local_verifier._verify_one
        def local_work(*args):
            local_started.set()
            return original(*args)
        def serve():
            if not local_started.wait(5):
                raise AssertionError("local verification did not run while the web request was pending")
            return b"<p>The timeout is 20 seconds.</p>"
        self.routes["/wait"] = (200, "text/html", serve)
        text = f'The timeout is 10 seconds (source: spec.md#L1).\nThe timeout is 20 seconds [policy]({self.base}/wait).\nThe timeout is 99 seconds [policy]({self.base}/wait#L1).'
        with patch.object(local_verifier, "_verify_one", side_effect=local_work):
            report = self.check(text)
        self.assertEqual([i.verdict for i in report.items], ["matched", "matched", "conflict"])
        self.assertEqual(self.requests["/wait"], 1)

    def test_public_address_policy_and_redirect_and_size_limit(self):
        for address in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1"):
            with self.assertRaises(WebSourceError):
                _public_addresses(address, 80)
        with self.assertRaises(WebSourceError):
            load_web_document(self.base + "/private-redirect")
        self.assertEqual(load_web_document(self.base + "/redirect").url, self.base + "/policy")
        with patch("hallucheck.web_documents.MAX_BYTES", 64), self.assertRaises(WebSourceError):
            load_web_document(self.base + "/large")

    def test_combined_history_and_overlay_restore(self):
        report = self.check(f'The timeout is 20 seconds [policy]({self.base}/policy).')
        path = save_local_report(report, self.settings.report_dir)
        data = json.loads(path.with_suffix(".json").read_text(encoding="utf8"))
        self.assertEqual(data["source_mode"], "mixed")
        self.assertIn("로컬·웹", path.read_text(encoding="utf8"))
        entry = list_history(self.settings.report_dir)[0]
        self.assertEqual(entry.kind, "mixed")
        app = OverlayApp(self.settings, mock=True)
        try:
            app.root.update()
            self.assertEqual(app._current_mode_code(), "mixed_auto")
            with patch.object(app, "trigger_manual") as trigger:
                app.local_btn.invoke()
                trigger.assert_called_once_with("mixed")
            self.assertTrue(app.load_history_at(0))
            self.assertEqual(app._last_report_kind, "mixed")
            self.assertEqual(len(app.cards_frame.winfo_children()), 1)
        finally:
            app.close()

    def test_clipboard_routes_cited_web_and_mixed_answers(self):
        text = f'The timeout is 10 seconds (source: spec.md#L1).\nThe timeout is 20 seconds [policy]({self.base}/policy).'
        self.assertEqual(classify_clipboard_text(text, "mixed_auto").recommended_action, "run_mixed")
        self.assertEqual(classify_clipboard_text(text, "local_det_only").recommended_action, "run_local")

    def test_html_heading_anchor_and_unresolved_anchor(self):
        self.routes["/anchors"] = (200, "text/html", b'<h1 id="custom-id">Service policy</h1><p>The timeout is 20 seconds.</p>')
        for anchor, status in [("custom-id", "valid"), ("unknown", "unverifiable")]:
            report = self.check(f'The timeout is 20 seconds [policy]({self.base}/anchors#{anchor}).')
            self.assertEqual(report.items[0].loc_res.status, status)
            self.assertEqual(report.items[0].verdict, "matched")
            self.assertEqual(report.items[0].loc_res.open_uri, f"{self.base}/anchors#{anchor}")

    def test_cli_combined_mode_produces_report(self):
        from hallucheck.__main__ import main
        text = f'The timeout is 10 seconds (source: spec.md#L1).\nThe timeout is 20 seconds [policy]({self.base}/policy).'
        with patch("hallucheck.__main__.Settings.from_env", return_value=self.settings), redirect_stdout(io.StringIO()):
            status = main(["--combined", "--deterministic", "--folder", str(self.docs), "--no-open", "--no-prompt", text])
        self.assertEqual(status, 0)
        entry = list_history(self.settings.report_dir)[0]
        self.assertEqual(entry.kind, "mixed")
        self.assertEqual(entry.item_count, 2)

    def test_mcp_combined_tool_uses_the_same_source_pipeline(self):
        from hallucheck import mcp_server
        with patch.object(mcp_server.Settings, "from_env", return_value=self.settings), patch.object(mcp_server, "SESSION_PERMISSIONS", self.permissions):
            result = mcp_server.verify_citations(f'The timeout is 20 seconds [policy]({self.base}/policy).',
                                                 deterministic_only=True, open_report=False)
        self.assertIn("통합", result)
        self.assertEqual(list_history(self.settings.report_dir)[0].kind, "mixed")


if __name__ == "__main__":
    unittest.main()
