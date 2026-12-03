"""다중 문서 추출 및 위치(페이지·줄·섹션·문단·표·함수) 해석기.

지원 형식:
- PDF (.pdf): 물리 페이지 + 인쇄 쪽 번호(page label) 동시 확인, 스캔/암호 PDF 감지
- Markdown / 텍스트 (.md, .mdx, .rst, .txt): 줄 범위, 마크다운 헤딩 섹션 (코드펜스 내부 # 무시)
- 코드 (.py, .ts, .js, .java, .go, .rs, .c, .cpp 등): 줄 범위, AST/정규식 함수·클래스 심볼
- HWPX (.hwpx): 구역(section*.xml), 스타일/번호 제목, 문단, 표, 쪽 나눔(pageBreak + lineseg)
- DOCX (.docx): 스타일/번호 제목, 문단, 표, 렌더링된 쪽 나눔(lastRenderedPageBreak / page break)
"""
from __future__ import annotations

import ast
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

MARKDOWN_EXTS = {".md", ".mdx", ".markdown", ".rst", ".adoc", ".txt"}
CODE_EXTS = {
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".java", ".kt", ".kts", ".go", ".mod", ".sum", ".rs", ".c", ".h", ".cpp", ".hpp", ".cc", ".cxx",
    ".cs", ".fs", ".vb", ".rb", ".php", ".swift", ".scala", ".dart", ".zig", ".ex", ".exs", ".erl", ".clj",
    ".sql", ".proto", ".graphql", ".gql", ".prisma", ".tf", ".hcl", ".rego", ".cue",
    ".sh", ".bash", ".zsh", ".fish", ".ps1", ".psm1", ".bat", ".cmd",
    ".yaml", ".yml", ".json", ".jsonc", ".json5", ".toml", ".ini", ".cfg", ".conf", ".properties",
    ".dockerfile", ".mk", ".cmake", ".gradle", ".csv", ".tsv",
    ".xml", ".xsd", ".html", ".htm", ".css", ".scss", ".less", ".vue", ".svelte", ".astro", ".r", ".lua",
}
SUPPORTED_EXTS = {".pdf", ".hwpx", ".docx"} | MARKDOWN_EXTS | CODE_EXTS

LOCATOR_STATUSES = ("valid", "out_of_range", "no_locator", "unverifiable")

_NUMBERED_HEADING_RE = re.compile(
    r"^(?:제\s*\d+\s*[조장절관항]|(?:\d+\.)+\d*\s+\S|[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+\.\s+\S|[가나다라마바사아자차카타파하]\.\s+\S|\[\s*붙임[^\]]*\]|【[^】]+】)"
)
_CODE_SYMBOL_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:public|private|protected|internal|static|async|final|abstract|virtual|override|\s)*"
    r"(?:func\s*\([^)]*\)\s*([A-Za-z_][\w]*)|(?:def|class|function|interface|type|enum|struct|impl|trait|fn|func|sub)\s+([A-Za-z_가-힣][\w가-힣]*))"
)
_CONST_FN_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"
)


@dataclass
class LocatorSpec:
    kind: str = "none"          # page | line | section | paragraph | table | symbol | none
    raw: str = ""
    start: int | None = None
    end: int | None = None
    label: str | None = None    # 섹션명, 함수명, 로마자 쪽 번호 등


@dataclass
class SectionSpan:
    title: str
    level: int
    start_idx: int              # 줄 번호(1-based) 또는 청크 인덱스(0-based)
    end_idx: int
    unit: str                   # "line" | "chunk"


@dataclass
class DocumentChunk:
    index: int                  # 1-based 순번
    unit_kind: str              # "page" | "line_block" | "paragraph" | "table"
    text: str
    page: int | None = None
    page_label: str | None = None
    line_start: int | None = None
    line_end: int | None = None
    section: str | None = None


@dataclass
class ParsedDocument:
    path: Path
    doc_type: str               # "pdf" | "markdown" | "code" | "hwpx" | "docx" | "unsupported"
    chunks: list[DocumentChunk] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    sections: list[SectionSpan] = field(default_factory=list)
    total_pages: int | None = None
    has_reliable_pages: bool = False
    unverifiable_reason: str | None = None
    source_url: str | None = None
    url_anchors: dict[str, str] = field(default_factory=dict)
    is_web_page: bool = False

    @property
    def full_text(self) -> str:
        if self.lines:
            return "\n".join(self.lines)
        return "\n\n".join(c.text for c in self.chunks if c.text.strip())


@dataclass
class LocatorResult:
    status: str                 # valid | out_of_range | no_locator | unverifiable
    primary_text: str
    window_text: str
    resolved_label: str
    open_uri: str
    note: str | None = None


# ──────────────────────────── 공통 유틸 ────────────────────────────

def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _norm_title(s: str) -> str:
    s = unicodedata.normalize("NFC", s).strip()
    s = re.sub(r"^[#*\-•·\s`'\"]+|[\s`'\":]+$", "", s)
    return re.sub(r"\s+", " ", s).lower()


def _strip_heading_num(s: str) -> str:
    s = _norm_title(s)
    return re.sub(r"^(?:제\s*\d+\s*[조장절관항]\s*|(?:[\dⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ가-하]+[\.\)\-]\s*)+)", "", s).strip()


def _read_text_with_fallback(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "cp949", "euc-kr"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def classify_doc_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".pdf":
        return "pdf"
    if ext == ".hwpx":
        return "hwpx"
    if ext == ".docx":
        return "docx"
    if ext in MARKDOWN_EXTS:
        return "markdown"
    if ext in CODE_EXTS:
        return "code"
    return "unsupported"


def document_open_uri(doc: ParsedDocument, page: int | None = None, line: int | None = None) -> str:
    if doc.source_url:
        from urllib.parse import urldefrag
        base = urldefrag(doc.source_url)[0]
        if doc.is_web_page:
            return doc.source_url
        if page is not None and doc.doc_type == "pdf":
            return f"{base}#page={page}"
        if line is not None and doc.doc_type in ("code", "markdown"):
            return f"{base}#L{line}"
        return doc.source_url
    return make_open_uri(doc.path, doc.doc_type, page=page, line=line)


def make_open_uri(path: Path, doc_type: str, page: int | None = None, line: int | None = None) -> str:
    resolved = path.resolve()
    base = resolved.as_uri()
    if doc_type == "pdf" and page:
        return f"{base}#page={page}"
    if doc_type in ("markdown", "code") and line:
        posix = resolved.as_posix()
        return f"vscode://file/{posix.lstrip('/')}:{line}"
    return base


# ──────────────────────────── 형식별 파서 ────────────────────────────

def _parse_pdf(path: Path) -> ParsedDocument:
    import pymupdf

    with pymupdf.open(path) as doc:
        if doc.is_encrypted and not doc.authenticate(""):
            return ParsedDocument(
                path=path,
                doc_type="pdf",
                unverifiable_reason="암호가 설정된 PDF 파일이라 내용을 읽을 수 없습니다.",
            )
        total = len(doc)
        chunks: list[DocumentChunk] = []
        sections: list[SectionSpan] = []

        # PDF 내장 목차(TOC)가 있으면 섹션으로 등록
        toc = doc.get_toc() or []
        for idx, item in enumerate(toc):
            if len(item) >= 3 and isinstance(item[2], int) and 1 <= item[2] <= total:
                lvl, title, start_p = int(item[0]), str(item[1]).strip(), int(item[2])
                end_p = total
                for nxt in toc[idx + 1 :]:
                    if len(nxt) >= 3 and int(nxt[0]) <= lvl and isinstance(nxt[2], int):
                        end_p = max(start_p, int(nxt[2]) - 1)
                        break
                sections.append(SectionSpan(title=title, level=lvl, start_idx=start_p - 1, end_idx=end_p - 1, unit="chunk"))

        non_empty = 0
        for i, page in enumerate(doc):
            txt = unicodedata.normalize("NFC", page.get_text("text") or "").strip()
            if txt:
                non_empty += 1
            lbl = (page.get_label() or "").strip() or None
            chunks.append(DocumentChunk(index=i + 1, unit_kind="page", text=txt, page=i + 1, page_label=lbl))

        unverifiable = None
        if total > 0 and non_empty == 0:
            unverifiable = "스캔본 PDF이거나 추출 가능한 텍스트 레이어가 없습니다."
        return ParsedDocument(
            path=path,
            doc_type="pdf",
            chunks=chunks,
            sections=sections,
            total_pages=total,
            has_reliable_pages=True,
            unverifiable_reason=unverifiable,
        )


def _parse_markdown(path: Path) -> ParsedDocument:
    text = unicodedata.normalize("NFC", _read_text_with_fallback(path))
    lines = text.splitlines()
    raw_headings: list[tuple[int, str, int]] = []  # (level, title, 1-based line)
    in_fence = False
    fence_marker = ""

    for idx, line in enumerate(lines, 1):
        stripped = line.strip()
        m_fence = re.match(r"^(`{3,}|~{3,})", stripped)
        if m_fence:
            marker = m_fence.group(1)[0]
            if not in_fence:
                in_fence, fence_marker = True, marker
            elif marker == fence_marker:
                in_fence = False
            continue
        if in_fence:
            continue
        m_atx = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
        if m_atx:
            raw_headings.append((len(m_atx.group(1)), m_atx.group(2).strip(), idx))
        elif idx > 1 and stripped and re.match(r"^(=+|-+)\s*$", stripped) and lines[idx - 2].strip():
            prev = lines[idx - 2].strip()
            if not prev.startswith(("-", "*", "|", ">")):
                lvl = 1 if stripped[0] == "=" else 2
                raw_headings.append((lvl, prev, idx - 1))

    sections: list[SectionSpan] = []
    total_lines = max(1, len(lines))
    for i, (lvl, title, start_l) in enumerate(raw_headings):
        end_l = len(lines)
        for nxt_lvl, _, nxt_start in raw_headings[i + 1 :]:
            if nxt_lvl <= lvl:
                end_l = max(start_l, nxt_start - 1)
                break
        sections.append(SectionSpan(title=title, level=lvl, start_idx=start_l, end_idx=end_l, unit="line"))

    # 전체 문서 재검색용 섹션 경계 기준 블록 청크 생성
    chunks = _build_line_chunks(lines, sections, max_block=30)
    return ParsedDocument(path=path, doc_type="markdown", chunks=chunks, lines=lines, sections=sections)


def _build_line_chunks(lines: list[str], sections: list[SectionSpan], max_block: int = 30) -> list[DocumentChunk]:
    """헤딩/심볼 경계를 존중해 줄 단위 청크를 만든다 (위치 재탐색 시 정확한 섹션명·줄 번호 제공)."""
    if not lines:
        return [DocumentChunk(index=1, unit_kind="line_block", text="", line_start=1, line_end=1)]
    total = len(lines)
    # 모든 섹션 시작점과 끝점 다음 줄을 경계로 수집
    cuts = {1, total + 1}
    for sec in sections:
        if 1 <= sec.start_idx <= total:
            cuts.add(sec.start_idx)
        if 1 <= sec.end_idx + 1 <= total + 1:
            cuts.add(sec.end_idx + 1)
    sorted_cuts = sorted(cuts)

    chunks: list[DocumentChunk] = []
    for seg_s, seg_e_plus1 in zip(sorted_cuts, sorted_cuts[1:]):
        seg_e = seg_e_plus1 - 1
        for start in range(seg_s, seg_e + 1, max_block):
            end = min(seg_e, start + max_block - 1)
            # 해당 줄을 감싸는 가장 구체적인(가장 안쪽) 섹션 선택
            sec_title = None
            for sec in reversed(sections):
                if sec.start_idx <= start <= sec.end_idx:
                    sec_title = sec.title
                    break
            block = "\n".join(f"{ln}: {lines[ln - 1]}" for ln in range(start, end + 1))
            chunks.append(
                DocumentChunk(
                    index=len(chunks) + 1,
                    unit_kind="line_block",
                    text=block,
                    line_start=start,
                    line_end=end,
                    section=sec_title,
                )
            )
    return chunks


def _extract_python_symbols(text: str, total_lines: int) -> list[SectionSpan]:
    spans: list[SectionSpan] = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return spans

    def visit(node: ast.AST, prefix: str = "", level: int = 1) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                decos = [d.lineno for d in getattr(child, "decorator_list", []) if hasattr(d, "lineno")]
                start = min([child.lineno] + decos)
                end = getattr(child, "end_lineno", None) or total_lines
                qname = f"{prefix}.{child.name}" if prefix else child.name
                spans.append(SectionSpan(title=qname, level=level, start_idx=start, end_idx=end, unit="line"))
                if isinstance(child, ast.ClassDef):
                    visit(child, qname, level + 1)

    visit(tree)
    return spans


def _extract_generic_symbols(lines: list[str]) -> list[SectionSpan]:
    raw: list[tuple[str, int, int]] = []  # (name, line_no, indent)
    for idx, line in enumerate(lines, 1):
        m = _CODE_SYMBOL_RE.match(line) or _CONST_FN_RE.match(line)
        if m:
            sym_name = next((g for g in m.groups() if g), "")
            if sym_name:
                indent = len(line) - len(line.lstrip())
                raw.append((sym_name, idx, indent))
    spans: list[SectionSpan] = []
    for i, (name, start, indent) in enumerate(raw):
        end = len(lines)
        for _, nxt_start, nxt_indent in raw[i + 1 :]:
            if nxt_indent <= indent:
                end = max(start, nxt_start - 1)
                break
        spans.append(SectionSpan(title=name, level=1 if indent == 0 else 2, start_idx=start, end_idx=end, unit="line"))
    return spans


def _parse_code(path: Path) -> ParsedDocument:
    text = unicodedata.normalize("NFC", _read_text_with_fallback(path))
    lines = text.splitlines()
    if path.suffix.lower() in (".py", ".pyi"):
        sections = _extract_python_symbols(text, len(lines)) or _extract_generic_symbols(lines)
    else:
        sections = _extract_generic_symbols(lines)

    chunks = _build_line_chunks(lines, sections, max_block=30)
    return ParsedDocument(path=path, doc_type="code", chunks=chunks, lines=lines, sections=sections)


# ──────────────────────────── HWPX 파서 ────────────────────────────

def _hwpx_heading_styles(zf: zipfile.ZipFile) -> dict[str, tuple[str, int]]:
    """header.xml에서 스타일 ID → (이름, 개요 레벨) 매핑 추출."""
    styles: dict[str, tuple[str, int]] = {}
    header_names = [n for n in zf.namelist() if n.lower().endswith("header.xml")]
    if not header_names:
        return styles
    try:
        root = ET.fromstring(zf.read(header_names[0]))
    except ET.ParseError:
        return styles
    for elem in root.iter():
        if _local_tag(elem.tag) != "style":
            continue
        sid = elem.attrib.get("id")
        if sid is None:
            continue
        name = elem.attrib.get("name", "")
        eng = elem.attrib.get("engName", "")
        combined = f"{name} {eng}".lower()
        lvl = 0
        m_num = re.search(r"(?:개요|제목|heading|outline)\s*(\d+)", combined)
        if m_num:
            lvl = int(m_num.group(1))
        elif any(k in combined for k in ("제목", "title", "heading", "개요")):
            lvl = 1
        if lvl > 0:
            styles[sid] = (name or eng, lvl)
    return styles


def _hwpx_collect_p_text_and_tables(p_elem: ET.Element) -> tuple[str, list[list[list[str]]]]:
    """문단(<hp:p>)의 직접 텍스트와 내부 표(<hp:tbl>)들을 분리해 추출한다."""
    parts: list[str] = []
    tables: list[list[list[str]]] = []

    def walk_inline(node: ET.Element) -> None:
        tag = _local_tag(node.tag)
        if tag == "tbl":
            tables.append(_hwpx_extract_table(node))
            return
        if tag in ("subList", "linesegarray"):
            return
        if tag == "t":
            if node.text:
                parts.append(node.text)
            for child in node:
                ctag = _local_tag(child.tag)
                if ctag == "tab":
                    parts.append("\t")
                elif ctag == "lineBreak":
                    parts.append("\n")
                elif ctag in ("fwSpace", "nbSpace"):
                    parts.append(" ")
                if child.tail:
                    parts.append(child.tail)
            return
        if tag == "tab":
            parts.append("\t")
        elif tag == "lineBreak":
            parts.append("\n")
        for child in node:
            walk_inline(child)

    for child in p_elem:
        walk_inline(child)
    return unicodedata.normalize("NFC", "".join(parts)).strip(), tables


def _hwpx_extract_table(tbl_elem: ET.Element) -> list[list[str]]:
    rows: list[list[str]] = []
    for tr in tbl_elem:
        if _local_tag(tr.tag) != "tr":
            continue
        row_cells: list[str] = []
        for tc in tr:
            if _local_tag(tc.tag) != "tc":
                continue
            cell_lines: list[str] = []
            for sub in tc.iter():
                if _local_tag(sub.tag) == "p":
                    txt, _ = _hwpx_collect_p_text_and_tables(sub)
                    if txt:
                        cell_lines.append(txt.replace("\n", " "))
            row_cells.append(" / ".join(cell_lines))
        if any(row_cells):
            rows.append(row_cells)
    return rows


def _format_table_rows(table_idx: int, rows: list[list[str]]) -> str:
    body = "\n".join("| " + " | ".join(r) + " |" for r in rows)
    return f"[표 {table_idx}]\n{body}" if body else f"[표 {table_idx}]"


def _parse_hwpx(path: Path) -> ParsedDocument:
    head_bytes = path.read_bytes()[:8]
    if head_bytes.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return ParsedDocument(
            path=path,
            doc_type="hwpx",
            unverifiable_reason="구형 바이너리 .hwp 파일입니다. 한글에서 .hwpx 또는 .pdf 형식으로 저장해 주세요.",
        )
    if not zipfile.is_zipfile(path):
        return ParsedDocument(path=path, doc_type="hwpx", unverifiable_reason="유효한 HWPX(ZIP) 파일이 아닙니다.")

    with zipfile.ZipFile(path, "r") as zf:
        heading_styles = _hwpx_heading_styles(zf)
        sec_files = sorted(
            [n for n in zf.namelist() if re.search(r"(?:^|/)section\d+\.xml$", n, re.I)],
            key=lambda s: int(re.search(r"(\d+)\.xml$", s).group(1)),  # type: ignore[union-attr]
        )
        if not sec_files:
            return ParsedDocument(path=path, doc_type="hwpx", unverifiable_reason="HWPX 내부에 본문(section*.xml)이 없습니다.")

        chunks: list[DocumentChunk] = []
        raw_headings: list[tuple[int, str, int]] = []  # (level, title, 0-based chunk_idx)
        current_page = 1
        has_page_breaks = False
        has_lineseg = False
        prev_vert: int | None = None
        para_no = 0
        table_no = 0
        current_section: str | None = None

        for sec_idx, sec_name in enumerate(sec_files):
            if sec_idx > 0:
                current_page += 1
                has_page_breaks = True
                prev_vert = None
            root = ET.fromstring(zf.read(sec_name))
            for p_elem in root:
                if _local_tag(p_elem.tag) != "p":
                    continue
                p_break = p_elem.attrib.get("pageBreak", "0") in ("1", "true")
                if p_break and chunks:
                    current_page += 1
                    has_page_breaks = True
                    prev_vert = None

                # 한글 레이아웃 캐시(linesegarray)로 렌더링된 쪽 바뀜 추적
                for child in p_elem:
                    if _local_tag(child.tag) == "linesegarray":
                        for ls in child:
                            if _local_tag(ls.tag) == "lineseg" and "vertpos" in ls.attrib:
                                has_lineseg = True
                                try:
                                    v = int(ls.attrib["vertpos"])
                                except ValueError:
                                    continue
                                if prev_vert is not None and v < prev_vert and not p_break:
                                    current_page += 1
                                    has_page_breaks = True
                                prev_vert = v

                txt, tables = _hwpx_collect_p_text_and_tables(p_elem)
                style_id = p_elem.attrib.get("styleIDRef", "")
                if txt:
                    para_no += 1
                    h_lvl = 0
                    if style_id in heading_styles:
                        h_lvl = heading_styles[style_id][1]
                    elif len(txt) <= 90 and _NUMBERED_HEADING_RE.match(txt):
                        h_lvl = 2
                    if h_lvl > 0:
                        current_section = txt
                        raw_headings.append((h_lvl, txt, len(chunks)))
                    chunks.append(
                        DocumentChunk(
                            index=para_no,
                            unit_kind="paragraph",
                            text=txt,
                            page=current_page,
                            section=current_section,
                        )
                    )
                for rows in tables:
                    table_no += 1
                    chunks.append(
                        DocumentChunk(
                            index=table_no,
                            unit_kind="table",
                            text=_format_table_rows(table_no, rows),
                            page=current_page,
                            section=current_section,
                        )
                    )

        sections = _build_chunk_sections(raw_headings, len(chunks))
        reliable_pages = has_page_breaks or has_lineseg
        return ParsedDocument(
            path=path,
            doc_type="hwpx",
            chunks=chunks,
            sections=sections,
            total_pages=current_page if reliable_pages else None,
            has_reliable_pages=reliable_pages,
        )


# ──────────────────────────── DOCX 파서 ────────────────────────────

def _docx_heading_styles(zf: zipfile.ZipFile) -> dict[str, int]:
    styles: dict[str, int] = {}
    if "word/styles.xml" not in zf.namelist():
        return styles
    try:
        root = ET.fromstring(zf.read("word/styles.xml"))
    except ET.ParseError:
        return styles
    for st in root.iter():
        if _local_tag(st.tag) != "style":
            continue
        sid = None
        for k, v in st.attrib.items():
            if _local_tag(k) == "styleId":
                sid = v
                break
        if not sid:
            continue
        lvl = 0
        name_val = ""
        for child in st.iter():
            ctag = _local_tag(child.tag)
            if ctag == "name":
                for k, v in child.attrib.items():
                    if _local_tag(k) == "val":
                        name_val = v.lower()
            elif ctag == "outlineLvl":
                for k, v in child.attrib.items():
                    if _local_tag(k) == "val" and v.isdigit():
                        lvl = int(v) + 1
        if lvl == 0:
            m = re.search(r"(?:heading|제목|개요)\s*(\d+)", f"{sid.lower()} {name_val}")
            if m:
                lvl = int(m.group(1))
            elif "title" in name_val or name_val == "제목":
                lvl = 1
        if lvl > 0:
            styles[sid] = lvl
    return styles


def _docx_extract_p(p_elem: ET.Element, heading_styles: dict[str, int]) -> tuple[str, int, bool, int]:
    """반환: (텍스트, 헤딩 레벨, 문단 앞 페이지 나눔 여부, 문단 내부 페이지 나눔 수)."""
    parts: list[str] = []
    h_lvl = 0
    page_break_before = False
    mid_breaks = 0

    for child in p_elem:
        ctag = _local_tag(child.tag)
        if ctag == "pPr":
            for prop in child.iter():
                ptag = _local_tag(prop.tag)
                if ptag == "pStyle":
                    for k, v in prop.attrib.items():
                        if _local_tag(k) == "val" and v in heading_styles:
                            h_lvl = heading_styles[v]
                elif ptag == "outlineLvl":
                    for k, v in prop.attrib.items():
                        if _local_tag(k) == "val" and v.isdigit():
                            h_lvl = int(v) + 1
                elif ptag == "pageBreakBefore":
                    val = next((v for k, v in prop.attrib.items() if _local_tag(k) == "val"), "1")
                    if val not in ("0", "false"):
                        page_break_before = True
            continue

        for sub in child.iter():
            stag = _local_tag(sub.tag)
            if stag == "lastRenderedPageBreak":
                if "".join(parts).strip():
                    mid_breaks += 1
                else:
                    page_break_before = True
            elif stag == "br":
                btype = next((v for k, v in sub.attrib.items() if _local_tag(k) == "type"), "")
                if btype == "page":
                    if "".join(parts).strip():
                        mid_breaks += 1
                    else:
                        page_break_before = True
                else:
                    parts.append("\n")
            elif stag == "tab":
                parts.append("\t")
            elif stag == "t" and sub.text:
                parts.append(sub.text)

    txt = unicodedata.normalize("NFC", "".join(parts)).strip()
    if h_lvl == 0 and txt and len(txt) <= 90 and _NUMBERED_HEADING_RE.match(txt):
        h_lvl = 2
    return txt, h_lvl, page_break_before, mid_breaks


def _docx_extract_table(tbl_elem: ET.Element, heading_styles: dict[str, int]) -> tuple[list[list[str]], int]:
    rows: list[list[str]] = []
    breaks = 0
    for tr in tbl_elem:
        if _local_tag(tr.tag) != "tr":
            continue
        cells: list[str] = []
        for tc in tr:
            if _local_tag(tc.tag) != "tc":
                continue
            c_parts: list[str] = []
            for p in tc:
                if _local_tag(p.tag) == "p":
                    txt, _, pb_before, pb_mid = _docx_extract_p(p, heading_styles)
                    breaks += int(pb_before) + pb_mid
                    if txt:
                        c_parts.append(txt.replace("\n", " "))
            cells.append(" / ".join(c_parts))
        if any(cells):
            rows.append(cells)
    return rows, breaks


def _parse_docx(path: Path) -> ParsedDocument:
    if not zipfile.is_zipfile(path):
        return ParsedDocument(path=path, doc_type="docx", unverifiable_reason="유효한 DOCX(ZIP) 파일이 아닙니다.")
    with zipfile.ZipFile(path, "r") as zf:
        if "word/document.xml" not in zf.namelist():
            return ParsedDocument(path=path, doc_type="docx", unverifiable_reason="DOCX 내부에 word/document.xml이 없습니다.")
        heading_styles = _docx_heading_styles(zf)
        root = ET.fromstring(zf.read("word/document.xml"))
        body = next((el for el in root if _local_tag(el.tag) == "body"), root)

        chunks: list[DocumentChunk] = []
        raw_headings: list[tuple[int, str, int]] = []
        current_page = 1
        has_page_breaks = False
        para_no = 0
        table_no = 0
        current_section: str | None = None

        for elem in body:
            etag = _local_tag(elem.tag)
            if etag == "p":
                txt, h_lvl, pb_before, pb_mid = _docx_extract_p(elem, heading_styles)
                if pb_before and chunks:
                    current_page += 1
                    has_page_breaks = True
                if txt:
                    para_no += 1
                    if h_lvl > 0:
                        current_section = txt
                        raw_headings.append((h_lvl, txt, len(chunks)))
                    chunks.append(
                        DocumentChunk(
                            index=para_no,
                            unit_kind="paragraph",
                            text=txt,
                            page=current_page,
                            section=current_section,
                        )
                    )
                if pb_mid:
                    current_page += pb_mid
                    has_page_breaks = True
            elif etag == "tbl":
                rows, tbl_breaks = _docx_extract_table(elem, heading_styles)
                table_no += 1
                chunks.append(
                    DocumentChunk(
                        index=table_no,
                        unit_kind="table",
                        text=_format_table_rows(table_no, rows),
                        page=current_page,
                        section=current_section,
                    )
                )
                if tbl_breaks:
                    current_page += tbl_breaks
                    has_page_breaks = True

        sections = _build_chunk_sections(raw_headings, len(chunks))
        return ParsedDocument(
            path=path,
            doc_type="docx",
            chunks=chunks,
            sections=sections,
            total_pages=current_page if has_page_breaks else None,
            has_reliable_pages=has_page_breaks,
        )


def _build_chunk_sections(raw_headings: list[tuple[int, str, int]], total_chunks: int) -> list[SectionSpan]:
    sections: list[SectionSpan] = []
    if total_chunks == 0:
        return sections
    for i, (lvl, title, start_c) in enumerate(raw_headings):
        end_c = total_chunks - 1
        for nxt_lvl, _, nxt_start in raw_headings[i + 1 :]:
            if nxt_lvl <= lvl:
                end_c = max(start_c, nxt_start - 1)
                break
        sections.append(SectionSpan(title=title, level=lvl, start_idx=start_c, end_idx=end_c, unit="chunk"))
    return sections


def load_document(path: Path) -> ParsedDocument:
    dtype = classify_doc_type(path)
    if dtype == "pdf":
        return _parse_pdf(path)
    if dtype == "markdown":
        return _parse_markdown(path)
    if dtype == "code":
        return _parse_code(path)
    if dtype == "hwpx":
        return _parse_hwpx(path)
    if dtype == "docx":
        return _parse_docx(path)
    # 확장자가 목록에 없더라도(예: Dockerfile, Makefile, 커스텀 설정파일) 텍스트 파일이면 코드/줄 단위로 읽음
    try:
        if path.is_file() and path.stat().st_size <= 5_000_000:
            sample = path.read_bytes()[:4096]
            if b"\x00" not in sample:
                return _parse_code(path)
    except OSError:
        pass
    return ParsedDocument(path=path, doc_type="unsupported", unverifiable_reason=f"지원하지 않는 바이너리 파일 형식입니다: {path.suffix or path.name}")


# ──────────────────────────── ② 위치 해석기 ────────────────────────────

def _match_section(sections: list[SectionSpan], query: str) -> SectionSpan | None:
    if not sections or not query:
        return None
    q_norm = _norm_title(query)
    q_bare = _strip_heading_num(query)

    # 1) 정확 일치 (원문 / 번호 제거본 / 클래스.메서드 말미 일치)
    for sec in sections:
        t_norm = _norm_title(sec.title)
        t_bare = _strip_heading_num(sec.title)
        if q_norm == t_norm or (q_bare and q_bare == t_bare):
            return sec
        if "." in t_norm and t_norm.rsplit(".", 1)[-1] == q_norm:
            return sec

    # 2) 부분 문자열 포함
    for sec in sections:
        t_norm = _norm_title(sec.title)
        t_bare = _strip_heading_num(sec.title)
        if (len(q_bare) >= 2 and q_bare in t_bare) or (len(q_norm) >= 2 and q_norm in t_norm):
            return sec
        if len(t_bare) >= 3 and t_bare in q_bare:
            return sec

    # 3) 유사도 매칭
    best, best_score = None, 0.0
    for sec in sections:
        score = max(
            SequenceMatcher(None, q_norm, _norm_title(sec.title)).ratio(),
            SequenceMatcher(None, q_bare, _strip_heading_num(sec.title)).ratio() if q_bare else 0.0,
        )
        if score > best_score:
            best, best_score = sec, score
    return best if best_score >= 0.72 else None


def resolve_locator(doc: ParsedDocument, spec: LocatorSpec) -> LocatorResult:
    base_uri = document_open_uri(doc)
    if doc.is_web_page and spec.kind in ("line", "page"):
        return LocatorResult(status="unverifiable", primary_text=doc.full_text, window_text=doc.full_text,
                             resolved_label="웹 본문 전체 (페이지·줄 위치 미확인)", open_uri=base_uri,
                             note="HTML 본문에는 파일의 페이지·줄 위치를 적용할 수 없어 전체 본문에서 대조했습니다.")
    if doc.source_url and spec.kind == "section" and spec.raw.startswith("#"):
        from urllib.parse import unquote, urldefrag
        anchor = unquote(spec.raw[1:])
        title = doc.url_anchors.get(anchor)
        if not title:
            for section in doc.sections:
                slug = re.sub(r"[^\w\s-]", "", section.title.lower()).strip().replace(" ", "-")
                if slug == anchor.lower():
                    title = section.title
                    break
        if title:
            spec = LocatorSpec(kind="section", raw=spec.raw, label=title)
        else:
            return LocatorResult(status="unverifiable", primary_text=doc.full_text, window_text=doc.full_text,
                                 resolved_label="웹 원문 전체 (URL 앵커 미해석)",
                                 open_uri=urldefrag(doc.source_url)[0] + spec.raw,
                                 note="URL의 부분 앵커를 해석하지 못해 전체 원문에서 내용을 대조했습니다. 지정 위치 일치는 확인하지 못했습니다.")
    if doc.unverifiable_reason:
        return LocatorResult(
            status="unverifiable",
            primary_text="",
            window_text="",
            resolved_label=spec.raw or "(전체 문서)",
            open_uri=base_uri,
            note=doc.unverifiable_reason,
        )

    if spec.kind == "none":
        full = doc.full_text
        return LocatorResult(
            status="no_locator",
            primary_text=full,
            window_text=full,
            resolved_label=f"문서 전체 ({doc.doc_type.upper()})",
            open_uri=base_uri,
        )

    # 1) 페이지 위치 (PDF / DOCX / HWPX)
    if spec.kind == "page":
        if doc.doc_type in ("markdown", "code"):
            full = doc.full_text
            return LocatorResult(
                status="unverifiable",
                primary_text=full,
                window_text=full,
                resolved_label=spec.raw,
                open_uri=base_uri,
                note=f"{doc.doc_type} 파일에는 페이지 개념이 없어 문서 전체에서 확인합니다.",
            )
        if doc.doc_type == "pdf":
            return _resolve_pdf_page(doc, spec)
        return _resolve_office_page(doc, spec)

    # 2) 줄 번호 위치 (Markdown / Code / 일반 문서 대체)
    if spec.kind == "line":
        if doc.lines:
            total = len(doc.lines)
            start = spec.start or 1
            end = spec.end or start
            if start < 1 or start > total or end < start:
                return LocatorResult(
                    status="out_of_range",
                    primary_text="",
                    window_text="",
                    resolved_label=spec.raw or f"{start}행",
                    open_uri=base_uri,
                    note=f"총 {total}행 파일인데 {start}~{end}행을 가리킵니다.",
                )
            clamped_end = min(total, end)
            w_start = max(1, start - 10)
            w_end = min(total, clamped_end + 10)
            primary = "\n".join(f"{i}: {doc.lines[i - 1]}" for i in range(start, clamped_end + 1))
            window = "\n".join(f"{i}: {doc.lines[i - 1]}" for i in range(w_start, w_end + 1))
            note = f"끝 줄({end}행)이 문서 길이({total}행)를 넘어 {clamped_end}행까지 읽었습니다." if end > total else None
            lbl = f"{start}행 (전체 {total}행)" if start == clamped_end else f"{start}~{clamped_end}행 (전체 {total}행)"
            return LocatorResult(
                status="valid" if end <= total else "out_of_range",
                primary_text=primary if end <= total else "",
                window_text=window if end <= total else "",
                resolved_label=lbl,
                open_uri=document_open_uri(doc, line=start),
                note=note if end <= total else f"총 {total}행 파일인데 {start}~{end}행을 가리킵니다.",
            )
        full = doc.full_text
        return LocatorResult(
            status="unverifiable",
            primary_text=full,
            window_text=full,
            resolved_label=spec.raw,
            open_uri=base_uri,
            note=f"{doc.doc_type.upper()} 형식은 줄 번호가 고정되지 않아 문서 전체에서 확인합니다.",
        )

    # 3) 섹션 / 헤딩 / 함수·클래스 심볼 위치
    if spec.kind in ("section", "symbol"):
        query = spec.label or spec.raw
        matched = _match_section(doc.sections, query)
        if matched:
            if matched.unit == "line" and doc.lines:
                s, e = matched.start_idx, min(len(doc.lines), matched.end_idx)
                primary = "\n".join(f"{i}: {doc.lines[i - 1]}" for i in range(s, e + 1))
                return LocatorResult(
                    status="valid",
                    primary_text=primary,
                    window_text=primary,
                    resolved_label=f"'{matched.title}' ({s}~{e}행)",
                    open_uri=document_open_uri(doc, line=s),
                )
            s, e = matched.start_idx, min(len(doc.chunks) - 1, matched.end_idx)
            primary = "\n\n".join(c.text for c in doc.chunks[s : e + 1])
            page_hint = doc.chunks[s].page
            return LocatorResult(
                status="valid",
                primary_text=primary,
                window_text=primary,
                resolved_label=f"섹션 '{matched.title}'",
                open_uri=document_open_uri(doc, page=page_hint),
            )
        # 섹션 목록이 없는 평문 PDF 등에서는 본문 중 제목 문자열 직접 탐색
        for i, ch in enumerate(doc.chunks):
            if query and _norm_title(query) in _norm_title(ch.text):
                w_s, w_e = max(0, i - 1), min(len(doc.chunks) - 1, i + 2)
                window = "\n\n".join(c.text for c in doc.chunks[w_s : w_e + 1])
                return LocatorResult(
                    status="valid",
                    primary_text=ch.text,
                    window_text=window,
                    resolved_label=f"'{query}' 언급 구간 ({describe_chunk_loc(ch)})",
                    open_uri=document_open_uri(doc, page=ch.page, line=ch.line_start),
                )
        avail = ", ".join(f"'{s.title}'" for s in doc.sections[:8])
        hint = f" (문서 내 항목: {avail})" if avail else ""
        return LocatorResult(
            status="out_of_range",
            primary_text="",
            window_text="",
            resolved_label=spec.raw or query,
            open_uri=base_uri,
            note=f"문서에서 '{query}' 섹션/심볼을 찾지 못했습니다.{hint}",
        )

    # 4) 문단 / 표 번호 위치 (DOCX / HWPX 등)
    if spec.kind in ("paragraph", "table"):
        unit = "paragraph" if spec.kind == "paragraph" else "table"
        unit_kr = "문단" if unit == "paragraph" else "표"
        pool = [i for i, c in enumerate(doc.chunks) if c.unit_kind == unit]
        total = len(pool)
        start = spec.start or 1
        end = spec.end or start
        if total == 0 or start < 1 or start > total or end > total:
            return LocatorResult(
                status="out_of_range",
                primary_text="",
                window_text="",
                resolved_label=spec.raw or f"{unit_kr} {start}",
                open_uri=base_uri,
                note=f"총 {total}개 {unit_kr}이 있는 문서인데 {unit_kr} {start}~{end}을 가리킵니다.",
            )
        c_start, c_end = pool[start - 1], pool[end - 1]
        w_s, w_e = max(0, c_start - 2), min(len(doc.chunks) - 1, c_end + 2)
        primary = "\n\n".join(c.text for c in doc.chunks[c_start : c_end + 1])
        window = "\n\n".join(c.text for c in doc.chunks[w_s : w_e + 1])
        lbl = f"{unit_kr} {start} (전체 {total}개)" if start == end else f"{unit_kr} {start}~{end} (전체 {total}개)"
        return LocatorResult(
            status="valid",
            primary_text=primary,
            window_text=window,
            resolved_label=lbl,
            open_uri=document_open_uri(doc, page=doc.chunks[c_start].page),
        )

    full = doc.full_text
    return LocatorResult(status="no_locator", primary_text=full, window_text=full, resolved_label=spec.raw, open_uri=base_uri)


def _resolve_pdf_page(doc: ParsedDocument, spec: LocatorSpec) -> LocatorResult:
    total = doc.total_pages or len(doc.chunks)
    base_uri = document_open_uri(doc)
    matched_indices: list[int] = []  # 0-based page indices

    # 인쇄 쪽 번호 라벨(예: 'xii', '12') 매칭 확인
    target_labels: set[str] = set()
    if spec.label:
        target_labels.add(spec.label.strip().lower())
    if spec.start is not None:
        end_p = spec.end or spec.start
        for p in range(spec.start, end_p + 1):
            target_labels.add(str(p))

    label_hits = [
        i for i, ch in enumerate(doc.chunks) if ch.page_label and ch.page_label.strip().lower() in target_labels
    ]
    phys_hits: list[int] = []
    if spec.start is not None:
        end_p = spec.end or spec.start
        if 1 <= spec.start <= total and 1 <= end_p <= total and spec.start <= end_p:
            phys_hits = list(range(spec.start - 1, end_p))

    for idx in label_hits + phys_hits:
        if idx not in matched_indices:
            matched_indices.append(idx)

    if not matched_indices:
        req = spec.raw or (f"{spec.start}페이지" if spec.start else spec.label or "?")
        return LocatorResult(
            status="out_of_range",
            primary_text="",
            window_text="",
            resolved_label=req,
            open_uri=base_uri,
            note=f"총 {total}페이지 PDF인데 {req}를 가리킵니다.",
        )

    primary_parts: list[str] = []
    for idx in matched_indices:
        ch = doc.chunks[idx]
        tag = f"[{ch.page}페이지" + (f" · 인쇄 쪽 {ch.page_label}]" if ch.page_label and ch.page_label != str(ch.page) else "]")
        primary_parts.append(f"{tag}\n{ch.text}")

    win_set = sorted({w for idx in matched_indices for w in (idx - 1, idx, idx + 1) if 0 <= w < total})
    window_parts = [f"[{doc.chunks[w].page}페이지]\n{doc.chunks[w].text}" for w in win_set]

    first_phys = matched_indices[0] + 1
    if label_hits and phys_hits and label_hits != phys_hits:
        lbl_desc = f"인쇄 쪽 {spec.label or spec.start}(실제 {label_hits[0] + 1}페이지) 및 실제 {phys_hits[0] + 1}페이지 (전체 {total}쪽)"
    elif label_hits and not phys_hits:
        lbl_desc = f"인쇄 쪽 {spec.label or spec.start} → 실제 {first_phys}페이지 (전체 {total}쪽)"
    elif spec.start and spec.end and spec.end != spec.start:
        lbl_desc = f"{spec.start}~{spec.end}페이지 (전체 {total}쪽)"
    else:
        lbl_desc = f"{first_phys}페이지 (전체 {total}쪽)"

    primary_joined = "\n\n".join(primary_parts).strip()
    if all(not doc.chunks[idx].text.strip() for idx in matched_indices):
        return LocatorResult(
            status="unverifiable",
            primary_text="",
            window_text="\n\n".join(window_parts),
            resolved_label=lbl_desc,
            open_uri=document_open_uri(doc, page=first_phys),
            note="해당 PDF 페이지에 추출 가능한 텍스트가 없습니다(스캔 이미지 페이지 가능성).",
        )

    return LocatorResult(
        status="valid",
        primary_text=primary_joined,
        window_text="\n\n".join(window_parts),
        resolved_label=lbl_desc,
        open_uri=document_open_uri(doc, page=first_phys),
    )


def _resolve_office_page(doc: ParsedDocument, spec: LocatorSpec) -> LocatorResult:
    base_uri = document_open_uri(doc)
    start = spec.start or 1
    end = spec.end or start

    if not doc.has_reliable_pages:
        if start == 1 and end == 1:
            full = doc.full_text
            return LocatorResult(
                status="valid",
                primary_text=full,
                window_text=full,
                resolved_label=f"1페이지 ({doc.doc_type.upper()} 단일 구역)",
                open_uri=base_uri,
            )
        full = doc.full_text
        return LocatorResult(
            status="unverifiable",
            primary_text=full,
            window_text=full,
            resolved_label=spec.raw or f"{start}페이지",
            open_uri=base_uri,
            note=f"{doc.doc_type.upper()} 파일에 고정된 쪽 나눔 정보가 저장되어 있지 않아 페이지 위치를 확정할 수 없습니다. 문서 전체에서 내용을 대조합니다.",
        )

    total = doc.total_pages or 1
    if start < 1 or start > total or end > total or start > end:
        return LocatorResult(
            status="out_of_range",
            primary_text="",
            window_text="",
            resolved_label=spec.raw or f"{start}페이지",
            open_uri=base_uri,
            note=f"저장된 레이아웃 기준 총 {total}페이지 {doc.doc_type.upper()} 문서인데 {start}~{end}페이지를 가리킵니다.",
        )

    primary_chunks = [c for c in doc.chunks if c.page is not None and start <= c.page <= end]
    window_chunks = [c for c in doc.chunks if c.page is not None and max(1, start - 1) <= c.page <= min(total, end + 1)]
    lbl = f"{start}페이지 (전체 약 {total}쪽)" if start == end else f"{start}~{end}페이지 (전체 약 {total}쪽)"
    return LocatorResult(
        status="valid",
        primary_text="\n\n".join(c.text for c in primary_chunks),
        window_text="\n\n".join(c.text for c in window_chunks),
        resolved_label=lbl,
        open_uri=base_uri,
        note=f"{doc.doc_type.upper()} 페이지는 글꼴·환경에 따라 ±1쪽 차이가 날 수 있어 인접 페이지를 함께 참조합니다.",
    )


def describe_chunk_loc(ch: DocumentChunk) -> str:
    parts: list[str] = []
    if ch.page is not None:
        p = f"{ch.page}페이지"
        if ch.page_label and ch.page_label != str(ch.page):
            p += f"(인쇄 {ch.page_label}쪽)"
        parts.append(p)
    if ch.line_start is not None:
        parts.append(f"{ch.line_start}~{ch.line_end}행" if ch.line_end and ch.line_end != ch.line_start else f"{ch.line_start}행")
    if ch.unit_kind == "paragraph":
        parts.append(f"문단 {ch.index}")
    elif ch.unit_kind == "table":
        parts.append(f"표 {ch.index}")
    if ch.section:
        parts.append(f"'{ch.section}'")
    return " · ".join(parts) or f"구간 {ch.index}"


def format_document_with_markers(doc: ParsedDocument, max_chars: int = 30000) -> str:
    """Claude 등 MCP 클라이언트가 읽고 정확한 위치를 인용할 수 있도록 위치 표지를 붙여 반환한다."""
    if doc.unverifiable_reason:
        return f"[읽기 불가] {doc.unverifiable_reason}"
    out: list[str] = [f"# 파일: {doc.path.name} ({doc.doc_type.upper()})"]
    if doc.lines:
        for i, line in enumerate(doc.lines, 1):
            out.append(f"L{i}: {line}")
    else:
        for ch in doc.chunks:
            out.append(f"\n[{describe_chunk_loc(ch)}]\n{ch.text}")
    joined = "\n".join(out)
    if len(joined) > max_chars:
        return joined[:max_chars] + f"\n\n... (전체 {len(joined):,}자 중 앞 {max_chars:,}자까지 표시)"
    return joined
