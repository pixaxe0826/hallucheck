"""인용 파서: AI 답변에서 (주장, 인용 파일, 위치 표기, 직접 인용문) 쌍을 추출한다.

1단: 정규식 파서 (결정적·무료·즉시)
  - `(근거: 계약서.pdf, 3페이지)`, `[출처: spec.md 10~20행]`, `근거: app.py#L10-L20`
  - 괄호 내 다중 파일 병렬 인용: ``(`A.ko.md`, `B.ko.md`)`` → 각각 독립 인용으로 분리
  - Markdown file 링크 `[계약서](file:///C:/Docs/계약서.pdf#page=12)`
  - 인라인 경로+줄 `` `hallucheck/winutil.py:17-33` ``, `` `winutil.py`의 `parse_hotkey` 함수 ``
  - `` `보고서.hwpx`의 '2. 예산' 항목 ``, `(예산안.docx, 표 1)`
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import unquote, urlparse

from .documents import SUPPORTED_EXTS, LocatorSpec

EXT_PATTERN = "|".join(sorted((e.lstrip(".") for e in SUPPORTED_EXTS), key=len, reverse=True))
FILE_END_RE = r"\.(?:" + EXT_PATTERN + r")(?![A-Za-z0-9_/\\-]|\.[A-Za-z0-9_])"

# 평문용 파일 토큰: 공백 미포함(영어 문장 단어 삼킴 방지!), 다중 점 확장자(.ko.md 등) 지원
BARE_FILE_RE = (
    r"(?:(?:[A-Za-z]:[\\/]|/)[^\s`\"'<>|(),;*?]+?" + FILE_END_RE
    + r"|[A-Za-z0-9가-힣_.][A-Za-z0-9가-힣_\-./\\]*?" + FILE_END_RE + r")"
)

# 백틱/라벨 내부용 파일 토큰: 공백이 섞인 한글 문서명(예: `사업 계획서 최종.hwpx`)도 허용하되 최대 50자
SPACED_FILE_RE = (
    r"(?:(?:[A-Za-z]:[\\/]|/)[^\n\r`\"'<>|(),;*?]{1,4096}?" + FILE_END_RE
    + r"|[A-Za-z0-9가-힣_.][A-Za-z0-9가-힣_\- ./\\()]{0,50}?" + FILE_END_RE + r")"
)

ANCHOR_PART_RE = r"(?:#L\d+(?:-L?\d+)?|#page=\d+|:\d+(?:-\d+)?)"

# 1) Markdown 링크: [표시명](file:///path/doc.pdf#page=3) 또는 [doc.py](src/doc.py#L10-L20)
MD_LINK_RE = re.compile(
    r"\[([^\]]+)\]\(((?:file://[^\s)]+|[^)\s]+\.(?:" + EXT_PATTERN + r"))(?:#[^)\s]+)?)\)",
    re.I,
)

# 2) 괄호/대괄호형 근거 표기:
#   - 라벨이나 백틱이 있으면 공백 포함 파일명(`사업 계획서.hwpx`)도 허용
#   - 라벨/백틱 없는 일반 괄호 안에서는 공백 없는 파일명 토큰(BARE_FILE_RE)만 매칭하여 영어 구절 삼킴 방지!
BRACKET_CITE_RE = re.compile(
    r"(?P<open>[\(\[【])\s*(?P<body_all>"
    r"(?:(?:근거|출처|참고|참조|인용|source|ref|citation)\s*[:：]\s*`?" + SPACED_FILE_RE + r"(?:" + ANCHOR_PART_RE + r")?`?[^)\]】]{0,120}?)"
    r"|(?:`" + SPACED_FILE_RE + r"(?:" + ANCHOR_PART_RE + r")?`[^)\]】]{0,120}?)"
    r"|(?:" + BARE_FILE_RE + r"(?:" + ANCHOR_PART_RE + r")?[^)\]】]{0,80}?)"
    r")(?P<close>[\)\]】])",
    re.I,
)

# 괄호 내부에서 개별 (파일, 앵커) 항목들을 뽑아내기 위한 보조 패턴
_INNER_FILE_ITEM_RE = re.compile(
    r"`(?P<qfile>" + SPACED_FILE_RE + r")(?P<qanchor>" + ANCHOR_PART_RE + r")?`"
    r"|(?P<bfile>" + BARE_FILE_RE + r")(?P<banchor>" + ANCHOR_PART_RE + r")?",
    re.I,
)

# 3) 줄 끝/단독 라벨형: "— 근거: 보고서.hwpx, 2. 예산" / "근거: app.py 15~20줄"
LABEL_CITE_RE = re.compile(
    r"(?:^|[\s—\-–·•])(?:근거|출처|참고|참조|source|citation)\s*[:：]\s*"
    r"`?(?P<file>" + SPACED_FILE_RE + r")(?P<anchor>" + ANCHOR_PART_RE + r")?`?"
    r"(?:(?:\s*[,，·]\s*|\s+)(?P<loc>[^\n\r.;()\[\]]{1,55}))?",
    re.I | re.M,
)

# 4) 소유격/조사형 한국어 인용: "`winutil.py`의 `parse_hotkey` 함수", "보고서.hwpx의 '2. 예산' 항목"
POSSESSIVE_CITE_RE = re.compile(
    r"(?:`(?P<qfile>" + SPACED_FILE_RE + r")`?|(?P<bfile>" + BARE_FILE_RE + r"))"
    r"(?P<anchor>" + ANCHOR_PART_RE + r")?`?"
    r"\s*(?:의|내|중|에서)\s*"
    r"(?P<loc>(?:['\"`「『][^'\"`」』]{1,50}['\"`」』]\s*(?:섹션|항목|절|장|조항|함수|메서드|클래스|부분)?)"
    r"|(?:제?\s*\d+\s*(?:페이지|쪽|행|줄|문단|절|장|조|번\s*표)|표\s*\d+|[A-Za-z_][\w.]*\s*(?:함수|메서드|클래스)))",
    re.I,
)

# 5) 인라인 경로+앵커형: `src/app.py#L10-L20`, `hallucheck/report.py:40-59`
INLINE_ANCHOR_RE = re.compile(
    r"`?(?P<file>" + BARE_FILE_RE + r")(?P<anchor>" + ANCHOR_PART_RE + r")`?",
    re.I,
)

# 6) 단독 파일명 언급 (백틱 안은 공백 허용, 평문은 공백 비허용!)
STANDALONE_FILE_RE = re.compile(
    r"`(?P<qfile>" + SPACED_FILE_RE + r")`|(?<![A-Za-z0-9_/@.-])(?P<bfile>" + BARE_FILE_RE + r")",
    re.I,
)

QUOTE_RE = re.compile(r"[\"'“”「『]([^\"'“”」』\n]{5,240})[\"'“”」』]")
FACTUAL_HINT_RE = re.compile(
    r"(?:\d[\d,]*(?:\.\d+)?\s*(?:억|천만|백만|십만|만|천)?\s*(?:년|월|일|원|달러|%|퍼센트|명|개|건|배|회|시간|분|초|미터|킬로미터|m|km|kg|GB|MB|페이지|쪽)|제\s*\d+\s*조)"
)

WEB_URL_RE = re.compile(r"https?://[^\s<>\"`]+", re.I)
WEB_LINK_RE = re.compile(r"\[[^\]\n]+\]\((https?://[^\s<>]+?)\)", re.I)


def is_web_reference(ref: str) -> bool:
    return ref.lower().startswith(("https://", "http://"))


def _web_matches(text: str):
    used = []
    for m in WEB_LINK_RE.finditer(text):
        used.append(m.span())
        yield m.start(), m.end(), m.group(1), m.group(0)
    for m in WEB_URL_RE.finditer(text):
        if any(a <= m.start() < b for a, b in used):
            continue
        url = m.group(0).rstrip(".,;:!?。。，；'’")
        while url and ((url.endswith(")") and url.count(")") > url.count("(")) or url.endswith(("]", "}"))):
            url = url[:-1]
        if url:
            yield m.start(), m.start() + len(url), url, url


@dataclass
class ParsedCitation:
    claim: str                  # 뒷받침하려는 주장 문장
    span: str                   # 원문 하이라이트 구간
    file_ref: str               # 파일 표기
    locator: LocatorSpec = field(default_factory=LocatorSpec)
    quotes: list[str] = field(default_factory=list)
    is_uncited: bool = False    # 근거 표기 없는 단독 사실 주장 여부
    input_location: str | None = None


# ──────────────────────────── 위치 문자열 파서 ────────────────────────────

def parse_locator_text(raw_loc: str) -> LocatorSpec:
    """'3페이지', '#L10-L20', ':45-52', "'2. 예산' 항목", 'parse_hotkey 함수', '표 1' 등을 구조화한다."""
    s = unicodedata.normalize("NFC", raw_loc or "").strip().strip(",，.·` ")
    if not s:
        return LocatorSpec(kind="none", raw="")

    # 1) #page=12 / p.12 / pp. 12-14 / 12~14페이지 / 12쪽
    m = re.search(
        r"(?:#page=(\d+)|(?:\bpp?\.?\s*|page\s+)(\d+)(?:\s*[-~–]\s*(\d+))?|(\d+)(?:\s*[-~–]\s*(\d+))?\s*(?:페이지|쪽))",
        s,
        re.I,
    )
    if m:
        if m.group(1):
            p = int(m.group(1))
            return LocatorSpec(kind="page", raw=s, start=p, end=p, label=str(p))
        if m.group(2):
            p1, p2 = int(m.group(2)), int(m.group(3) or m.group(2))
            return LocatorSpec(kind="page", raw=s, start=p1, end=p2, label=str(p1))
        p1, p2 = int(m.group(4)), int(m.group(5) or m.group(4))
        return LocatorSpec(kind="page", raw=s, start=p1, end=p2, label=str(p1))

    # 로마자 인쇄 쪽 번호: p. xii
    m_rom = re.search(r"\bp\.?\s*([ivxlcdm]+)\b", s, re.I)
    if m_rom:
        return LocatorSpec(kind="page", raw=s, label=m_rom.group(1).lower())

    # 2) #L10-L20 / :45-52 / L10-20 / lines 10-20 / 10~20행 / 15번째 줄
    m_line = re.search(
        r"(?:#L(\d+)(?:-L?(\d+))?|^:(\d+)(?:-(\d+))?$|\bL(\d+)(?:-L?(\d+))?\b"
        r"|\blines?\s+(\d+)(?:\s*[-~–]\s*(\d+))?|(\d+)(?:\s*[-~–]\s*(\d+))?\s*(?:번째\s*)?(?:행|줄))",
        s,
        re.I,
    )
    if m_line:
        groups = m_line.groups()
        for idx in range(0, len(groups), 2):
            if groups[idx]:
                l1 = int(groups[idx])
                l2 = int(groups[idx + 1] or groups[idx])
                return LocatorSpec(kind="line", raw=s, start=l1, end=l2)

    # 3) 문단 번호: 문단 5 / 5~7문단 / 5번째 문단 / para 5
    m_para = re.search(
        r"(?:문단\s*(\d+)(?:\s*[-~–]\s*(\d+))?|(\d+)(?:\s*[-~–]\s*(\d+))?\s*(?:번째\s*)?문단|\bpara(?:graph)?s?\s*(\d+)(?:\s*[-~–]\s*(\d+))?)",
        s,
        re.I,
    )
    if m_para:
        g = m_para.groups()
        for idx in range(0, len(g), 2):
            if g[idx]:
                p1, p2 = int(g[idx]), int(g[idx + 1] or g[idx])
                return LocatorSpec(kind="paragraph", raw=s, start=p1, end=p2)

    # 4) 표 번호: 표 1 / 2번 표 / table 1
    m_tbl = re.search(r"(?:표\s*(\d+)|(\d+)\s*번?\s*표|\btable\s*(\d+))", s, re.I)
    if m_tbl:
        t = int(next(x for x in m_tbl.groups() if x))
        return LocatorSpec(kind="table", raw=s, start=t, end=t)

    # 5) 코드 심볼: parse_hotkey 함수 / class Settings / def run_check
    m_sym = re.search(
        r"(?:(?:함수|메서드|클래스|심볼|function|method|class|def)\s*[`'\"「]?([A-Za-z_가-힣][\w가-힣.]*)[`'\"」]?"
        r"|[`'\"「]?([A-Za-z_][\w.]*?)(?:\(\))?[`'\"」]?\s*(?:함수|메서드|클래스))",
        s,
        re.I,
    )
    if m_sym:
        sym = m_sym.group(1) or m_sym.group(2)
        return LocatorSpec(kind="symbol", raw=s, label=sym)

    # 6) 섹션 / 조항 / 제목: "'2. 예산' 항목", "제3조", "## 설치"
    m_quoted = re.search(r"['\"`「『]([^'\"`」』]{1,60})['\"`」』]", s)
    if m_quoted:
        return LocatorSpec(kind="section", raw=s, label=m_quoted.group(1).strip())

    cleaned_sec = re.sub(r"\s*(?:섹션|항목|부분|절|장|조항|챕터|section|heading)\s*$", "", s, flags=re.I).strip()
    if cleaned_sec and len(cleaned_sec) <= 50:
        return LocatorSpec(kind="section", raw=s, label=cleaned_sec)

    return LocatorSpec(kind="none", raw=s)


# ──────────────────────────── 문장/주장 추출 ────────────────────────────

def _split_blocks(text: str) -> list[tuple[int, int, str]]:
    blocks: list[tuple[int, int, str]] = []
    pos = 0
    for raw_line in text.splitlines(keepends=True):
        l_start = pos
        pos += len(raw_line)
        stripped = raw_line.strip()
        if not stripped:
            continue
        if re.match(r"^(?:`{3,}|~{3,}|---+|\*\*\*+)$", stripped):
            continue
        blocks.append((l_start, l_start + len(raw_line.rstrip("\r\n")), stripped))
    return blocks


def _strip_markdown_emphasis(s: str) -> str:
    """문장 앞 번호·불릿 및 짝이 깨진 마크다운 볼드(**) 기호를 깔끔하게 정리한다."""
    s = s.replace("**", "")
    s = re.sub(r"^[\s\-*•·\d.)]+", "", s)
    s = re.sub(r"\s*[—\-–]\s*$", "", s)
    return re.sub(r"\s{2,}", " ", s).strip()


def _clean_claim_text(line: str, cite_substr: str) -> str:
    return _strip_markdown_emphasis(line.replace(cite_substr, " "))


def _extract_quotes(claim_line: str, file_ref: str, loc_raw: str) -> list[str]:
    out: list[str] = []
    ignore = {file_ref.strip().lower(), (loc_raw or "").strip().strip("'\"`").lower()}
    for m in QUOTE_RE.finditer(claim_line):
        q = m.group(1).strip()
        if q.lower() in ignore:
            continue
        if re.fullmatch(SPACED_FILE_RE, q, re.I):
            continue
        if q not in out:
            out.append(q)
    return out


def _parse_bracket_items(body: str, has_label: bool = False) -> list[tuple[str, LocatorSpec]]:
    """괄호 안 본문에서 1개 이상의 (파일명, 위치) 쌍을 추출한다.
    예: "`A.ko.md`, `B.ko.md`" → [('A.ko.md', none), ('B.ko.md', none)]
    예: "계약서.pdf, 3페이지" → [('계약서.pdf', page 3)]
    예: "`continuity_native.go:58`" → [('continuity_native.go', line 58)]
    """
    if has_label and "`" not in body:
        m_sp = re.match(r"^(?P<file>" + SPACED_FILE_RE + r")(?P<anchor>" + ANCHOR_PART_RE + r")?(?P<rest>.*)$", body.strip(), re.I)
        if m_sp and len(_INNER_FILE_ITEM_RE.findall(m_sp.group("rest") or "")) == 0:
            tail = (m_sp.group("rest") or "").strip().strip(",，;/· ")
            loc_str = " ".join(x for x in (m_sp.group("anchor"), tail) if x).strip()
            return [(m_sp.group("file").strip(), parse_locator_text(loc_str))]

    hits = list(_INNER_FILE_ITEM_RE.finditer(body))
    if not hits:
        return []
    items: list[tuple[str, LocatorSpec]] = []
    for i, h in enumerate(hits):
        f_ref = (h.group("qfile") or h.group("bfile") or "").strip()
        anchor = (h.group("qanchor") or h.group("banchor") or "").strip()
        tail_end = hits[i + 1].start() if i + 1 < len(hits) else len(body)
        tail = body[h.end() : tail_end].strip().strip(",，;/· ")
        # 다음 파일 연결어('및', 'and', '외')만 남은 경우 제거
        tail = re.sub(r"^(?:및|그리고|또는|and|or)\s*$", "", tail, flags=re.I).strip()
        loc_str = " ".join(x for x in (anchor, tail) if x).strip()
        items.append((f_ref, parse_locator_text(loc_str)))
    return items


def parse_citations_regex(text: str, include_uncited: bool = True, include_web: bool = False) -> list[ParsedCitation]:
    """정규식으로 답변 속 모든 로컬 파일 인용과 문장을 연결한다."""
    text = unicodedata.normalize("NFC", text)
    blocks = _split_blocks(text)
    results: list[ParsedCitation] = []
    cited_block_indices: set[int] = set()

    for b_idx, (b_start, b_end, b_text) in enumerate(blocks):
        prev_claim = ""
        if b_idx > 0:
            prev_claim = _strip_markdown_emphasis(blocks[b_idx - 1][2])

        # 원소: (start, end, match_kind, list[(file_ref, locator)], raw_matched)
        raw_matches: list[tuple[int, int, str, list[tuple[str, LocatorSpec]], str]] = []
        web_matches = list(_web_matches(b_text))

        def overlaps(s: int, e: int) -> bool:
            return any(not (e <= us or s >= ue) for us, ue, *_ in raw_matches + web_matches)

        if include_web:
            for s, e, url, raw in web_matches:
                frag = urlparse(url).fragment
                loc = parse_locator_text("#" + frag) if frag else LocatorSpec()
                raw_matches.append((s, e, "trail", [(url, loc)], raw))

        # 패턴 A: Markdown 링크 [이름](file:///...#page=3)
        for m in MD_LINK_RE.finditer(b_text):
            s, e = m.span()
            if overlaps(s, e):
                continue
            target = m.group(2)
            frag = ""
            if "#" in target:
                target, frag = target.split("#", 1)
                frag = "#" + frag
            if target.lower().startswith("file://"):
                parsed = urlparse(target)
                f_path = unquote(parsed.path or "")
                if re.match(r"^/[A-Za-z]:/", f_path):
                    f_path = f_path[1:]
            else:
                f_path = target
            raw_matches.append((s, e, "trail", [(f_path.strip(), parse_locator_text(frag))], m.group(0)))

        # 패턴 B: 괄호형 (근거: 계약서.pdf, 3페이지) / (`A.ko.md`, `B.ko.md`) / (`continuity_native.go:58`)
        for m in BRACKET_CITE_RE.finditer(b_text):
            s, e = m.span()
            if overlaps(s, e):
                continue
            raw_body = m.group("body_all")
            m_lbl = re.match(r"^(?:근거|출처|참고|참조|인용|source|ref|citation)\s*[:：]\s*", raw_body, re.I)
            body_clean = raw_body[m_lbl.end() :] if m_lbl else raw_body
            parsed_items = _parse_bracket_items(body_clean, has_label=bool(m_lbl))
            if parsed_items:
                raw_matches.append((s, e, "trail", parsed_items, m.group(0)))

        # 패턴 C: 소유격 한국어 ("winutil.py의 parse_hotkey 함수는 ...")
        for m in POSSESSIVE_CITE_RE.finditer(b_text):
            s, e = m.span()
            if overlaps(s, e):
                continue
            f_ref = (m.group("qfile") or m.group("bfile") or "").strip()
            loc_str = " ".join(x for x in (m.group("anchor"), m.group("loc")) if x).strip()
            raw_matches.append((s, e, "lead", [(f_ref, parse_locator_text(loc_str))], m.group(0)))

        # 패턴 D: 라벨형 ("근거: 계약서.pdf, 3페이지")
        for m in LABEL_CITE_RE.finditer(b_text):
            s, e = m.span()
            if overlaps(s, e):
                continue
            f_ref = m.group("file").strip()
            loc_str = " ".join(x for x in (m.group("anchor"), m.group("loc")) if x).strip()
            raw_matches.append((s, e, "trail", [(f_ref, parse_locator_text(loc_str))], m.group(0)))

        # 패턴 E: 인라인 경로+앵커 (`src/app.py#L10-L20`, `report.py:40-59`)
        for m in INLINE_ANCHOR_RE.finditer(b_text):
            s, e = m.span()
            if overlaps(s, e):
                continue
            f_ref = m.group("file").strip()
            anchor = m.group("anchor") or ""
            kind = "lead" if s < 8 else "trail"
            raw_matches.append((s, e, kind, [(f_ref, parse_locator_text(anchor))], m.group(0)))

        # 패턴 F: 구체 파일명 단독 언급 (`계약서.hwpx`에 따르면 ..., in NMINUS1-P8-DESIGN-BOUNDARY.ko.md)
        if not raw_matches:
            local_text = list(b_text)
            for a, b, *_ in web_matches:
                local_text[a:b] = " " * (b - a)
            m_bare = STANDALONE_FILE_RE.search("".join(local_text))
            if m_bare:
                f_ref = (m_bare.group("qfile") or m_bare.group("bfile") or "").strip()
                after = b_text[m_bare.end() : m_bare.end() + 40]
                loc_hint = parse_locator_text(after)
                if loc_hint.kind == "section":
                    loc_hint = LocatorSpec(kind="none", raw="")
                raw_matches.append((m_bare.start(), m_bare.end(), "lead", [(f_ref, loc_hint)], m_bare.group(0)))

        if not raw_matches:
            continue

        raw_matches.sort(key=lambda x: x[0])
        cited_block_indices.add(b_idx)

        if len(raw_matches) == 1:
            s, e, kind, file_loc_list, matched_str = raw_matches[0]
            claim = _clean_claim_text(b_text, matched_str) if kind == "trail" else _strip_markdown_emphasis(b_text)
            if len(claim) < 4 and prev_claim:
                claim = prev_claim
                cited_block_indices.add(b_idx - 1)
            for f_ref, loc in file_loc_list:
                results.append(
                    ParsedCitation(
                        claim=claim or _strip_markdown_emphasis(b_text),
                        span=b_text,
                        file_ref=f_ref,
                        locator=loc,
                        quotes=_extract_quotes(claim or b_text, f_ref, loc.raw),
                    )
                )
        else:
            for idx_m, (s, e, kind, file_loc_list, matched_str) in enumerate(raw_matches):
                if kind == "trail":
                    seg_start = raw_matches[idx_m - 1][1] if idx_m > 0 else 0
                    seg = b_text[seg_start:e]
                    claim = _clean_claim_text(seg, matched_str).lstrip(",，;· ").strip()
                    if len(claim) < 4 and idx_m > 0 and results:
                        claim = results[-1].claim
                        seg = matched_str
                else:
                    seg_end = raw_matches[idx_m + 1][0] if idx_m + 1 < len(raw_matches) else len(b_text)
                    seg = b_text[s:seg_end].rstrip(",，; ").strip()
                    claim = _strip_markdown_emphasis(seg)
                span_str = seg.strip(",，; ") or matched_str
                for f_ref, loc in file_loc_list:
                    results.append(
                        ParsedCitation(
                            claim=claim or _strip_markdown_emphasis(b_text),
                            span=span_str,
                            file_ref=f_ref,
                            locator=loc,
                            quotes=_extract_quotes(claim or span_str, f_ref, loc.raw),
                        )
                    )

    if include_uncited and results:
        for b_idx, (_, _, b_text) in enumerate(blocks):
            if b_idx in cited_block_indices:
                continue
            if b_text.startswith("#") or len(b_text) < 15:
                continue
            if b_text.endswith("?") or any(k in b_text for k in ("요약하면", "다음과 같습니다", "살펴보겠습니다", "도움이 되셨")):
                continue
            if FACTUAL_HINT_RE.search(b_text):
                clean_c = _strip_markdown_emphasis(b_text)
                results.append(
                    ParsedCitation(
                        claim=clean_c,
                        span=b_text,
                        file_ref="",
                        locator=LocatorSpec(kind="none"),
                        is_uncited=True,
                    )
                )

    return results
