"""Fetch cited public HTTP(S) sources and parse their actual response bodies.

No search snippets, browser cookies, JavaScript execution or local-file fallback.
"""
from __future__ import annotations

import hashlib
import http.client
import io
import ipaddress
import re
import socket
import ssl
import tempfile
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

from .documents import SUPPORTED_EXTS, ParsedDocument, load_document

MAX_BYTES = 16 * 1024 * 1024
FETCH_TIMEOUT = 25


class WebSourceError(ValueError):
    pass


def _public_addresses(host: str, port: int) -> list[str]:
    try:
        addresses = list(dict.fromkeys(r[4][0] for r in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))
    except OSError as exc:
        raise WebSourceError(f"웹 주소를 찾을 수 없습니다: {exc}") from exc
    if not addresses or any(not ipaddress.ip_address(a.split("%")[0]).is_global for a in addresses):
        raise WebSourceError("공개 웹 주소만 가져올 수 있습니다. 로컬·사설 네트워크 주소는 확인하지 않았습니다.")
    return addresses


def fetch_public_url(url: str) -> tuple[bytes, str, str]:
    """Bounded, redirect-aware fetch pinned to a validated public address."""
    current = urldefrag(url)[0]
    deadline = time.monotonic() + FETCH_TIMEOUT
    for _ in range(6):
        parsed = urlsplit(current)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise WebSourceError("인증 정보가 없는 HTTP·HTTPS URL만 지원합니다.")
        try:
            port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        except ValueError as exc:
            raise WebSourceError("웹 주소의 포트가 올바르지 않습니다.") from exc
        addresses = _public_addresses(parsed.hostname, port)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WebSourceError("웹 원문 다운로드 시간이 초과되었습니다.")
        cls = http.client.HTTPSConnection if parsed.scheme.lower() == "https" else http.client.HTTPConnection
        options = {}
        if parsed.scheme.lower() == "https":
            import certifi  # Already required and bundled by OpenAI/httpx.
            context = ssl.create_default_context()
            context.load_verify_locations(cafile=certifi.where())
            options["context"] = context
        connection = cls(parsed.hostname, port, timeout=remaining, **options)
        # HTTPSConnection still uses the original hostname for TLS/SNI and
        # certificate verification. Connect only to the already checked IP.
        connection._create_connection = lambda address, timeout, source_address=None: socket.create_connection(
            (addresses[0], address[1]), timeout, source_address)
        target = parsed.path or "/"
        if parsed.query:
            target += "?" + parsed.query
        # Preserve already-escaped paths and support non-ASCII document names.
        from urllib.parse import quote
        target = quote(target, safe="/%?=&:+,;@!$'()*~-._")
        response = None
        try:
            connection.request("GET", target, headers={"User-Agent": "hallucheck/1.1 citation-checker",
                                                       "Accept-Encoding": "identity", "Accept": "*/*"})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                if not location:
                    raise WebSourceError("웹 리디렉션에 이동 주소가 없습니다.")
                current = urldefrag(urljoin(current, location))[0]
                continue
            if response.status != 200:
                raise WebSourceError(f"HTTP {response.status}: 원문을 가져오지 못했습니다. 로그인·접근 권한·삭제 여부를 확인하세요.")
            if response.getheader("Content-Encoding", "identity").lower() not in ("", "identity"):
                raise WebSourceError("서버의 압축 응답을 안전하게 읽을 수 없어 확인하지 않았습니다.")
            length = response.getheader("Content-Length")
            if length and int(length) > MAX_BYTES:
                raise WebSourceError("웹 파일이 다운로드 한도(16 MiB)를 초과합니다.")
            body = bytearray()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise WebSourceError("웹 원문 다운로드 시간이 초과되었습니다.")
                if connection.sock:
                    connection.sock.settimeout(remaining)
                chunk = response.read1(min(65536, MAX_BYTES + 1 - len(body)))
                if not chunk:
                    break
                body.extend(chunk)
                if len(body) > MAX_BYTES:
                    raise WebSourceError("웹 파일이 다운로드 한도(16 MiB)를 초과합니다.")
            if length and len(body) != int(length):
                raise WebSourceError("웹 원문 다운로드가 중간에 끊겨 확인하지 못했습니다.")
            return bytes(body), response.getheader("Content-Type", ""), current
        except (OSError, http.client.HTTPException) as exc:
            raise WebSourceError(f"웹 원문을 가져오지 못했습니다: {exc}") from exc
        finally:
            if response is not None:
                response.close()
            connection.close()
    raise WebSourceError("웹 리디렉션 횟수가 한도를 초과했습니다.")


class _VisibleHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0
        self.skip = {"script", "style", "head", "noscript", "svg", "template"}
        self.blocks = {"p", "div", "section", "article", "main", "li", "tr", "br", "pre", "blockquote"}
        self.anchors = {}
        self.heading = None

    def handle_starttag(self, tag, attrs):
        if tag in self.skip:
            self.hidden += 1
        if not self.hidden:
            if re.fullmatch(r"h[1-6]", tag):
                self.parts.append("\n\n" + "#" * int(tag[1]) + " ")
                self.heading = (dict(attrs).get("id"), [])
            elif tag in self.blocks:
                self.parts.append("\n")

    def handle_endtag(self, tag):
        if re.fullmatch(r"h[1-6]", tag) and self.heading:
            key, parts = self.heading
            if key:
                self.anchors[key] = "".join(parts).strip()
            self.heading = None
        if tag in self.skip:
            self.hidden = max(0, self.hidden - 1)
        elif not self.hidden and (tag in self.blocks or re.fullmatch(r"h[1-6]", tag)):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(re.sub(r"\s+", " ", data))
            if self.heading:
                self.heading[1].append(data)


@dataclass
class WebDocument:
    document: ParsedDocument
    url: str
    fetched_at: str
    sha256: str


def load_web_document(url: str) -> WebDocument:
    body, content_type, final_url = fetch_public_url(url)
    digest = hashlib.sha256(body).hexdigest()
    mime = content_type.split(";")[0].strip().lower()
    suffix = Path(unquote(urlsplit(final_url).path)).suffix.lower()
    anchors = {}
    html = mime in ("text/html", "application/xhtml+xml") or (mime in ("", "application/octet-stream") and
           (suffix in (".html", ".htm") or body.lstrip().lower().startswith((b"<!doctype html", b"<html"))))
    if body.startswith(b"%PDF-") or mime == "application/pdf":
        suffix = ".pdf"
    elif html:
        match = re.search(r"charset\s*=\s*[\"']?([\w.-]+)", content_type, re.I) or re.search(
            r"charset\s*=\s*[\"']?([\w.-]+)", body[:4096].decode("ascii", errors="ignore"), re.I)
        encoding = match.group(1) if match else "utf-8"
        try:
            text = body.decode(encoding, errors="replace")
        except LookupError:
            text = body.decode("utf-8", errors="replace")
        parser = _VisibleHTML()
        parser.feed(text)
        anchors = parser.anchors
        body_text = "\n".join(line.strip() for line in "".join(parser.parts).splitlines() if line.strip())
        # A sign-in, CAPTCHA or browser-check document is not the cited source.
        title = re.search(r"<title[^>]*>(.*?)</title", text, re.I | re.S)
        if title and re.search(r"^\s*(?:sign.?in|log.?in|just a moment|access denied|captcha|로그인|접근.*제한)(?:\s*[-|:]|\s*$)", title.group(1), re.I):
            raise WebSourceError("로그인 또는 접근 차단 화면이 반환되어 해당 원문을 확인하지 못했습니다.")
        body, suffix = body_text.encode("utf-8"), ".md"
    elif mime in ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",):
        suffix = ".docx"
    elif body.startswith(b"PK\x03\x04"):
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            names = set(archive.namelist())
        if "word/document.xml" in names:
            suffix = ".docx"
        elif any(re.fullmatch(r"Contents/section\d+\.xml", n) for n in names):
            suffix = ".hwpx"
    elif suffix not in SUPPORTED_EXTS and (mime.startswith("text/") or mime in ("application/json", "application/xml")):
        suffix = ".txt"
    if suffix not in SUPPORTED_EXTS or (mime.startswith("image/") or mime.startswith("video/")):
        raise WebSourceError(f"지원하지 않는 웹 파일 형식입니다: {mime or suffix or '알 수 없음'}")
    with tempfile.TemporaryDirectory(prefix="hallucheck-web-") as temp:
        path = Path(temp) / ("source" + suffix)
        path.write_bytes(body)
        if suffix in (".docx", ".hwpx"):
            with zipfile.ZipFile(path) as archive:
                entries = archive.infolist()
                if len(entries) > 5000 or sum(i.file_size for i in entries) > 64 * 1024 * 1024:
                    raise WebSourceError("웹 문서의 압축 해제 크기가 한도를 초과합니다.")
        document = load_document(path)
    document.path = Path("web-source" + suffix)
    document.source_url = final_url
    document.url_anchors = anchors
    document.is_web_page = html
    if not document.full_text.strip() or document.unverifiable_reason:
        raise WebSourceError(document.unverifiable_reason or "읽을 수 있는 웹 원문이 없습니다. JavaScript 렌더링·스캔 이미지 문서는 확인하지 못했습니다.")
    return WebDocument(document, final_url, datetime.now(timezone.utc).isoformat(timespec="seconds"), digest)
