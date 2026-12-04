"""Read an input document, verify its citations, and research uncited claims."""
from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from .citations import ParsedCitation, is_web_reference, parse_citations_regex
from .config import Settings, has_any_llm_api_key
from .documents import describe_chunk_loc, load_document
from .local_verifier import LocalCheckReport, run_local_check, run_mixed_check
from .models import CheckReport, Claim, ClaimResult, Evidence, Verdict
from .permissions import PermissionManager
from .pipeline import Backend, make_backend

DOCUMENT_EXTS = {".pdf", ".docx", ".hwpx"}
DOCUMENT_MODES = [("auto", "통합 (로컬·웹)"), ("local", "로컬 인용"), ("web", "웹 검증")]
BATCH_CHARS = 6000


@dataclass
class InputBlock:
    text: str
    location: str


@dataclass
class DocumentCheckReport:
    source_path: str
    source_type: str
    mode: str
    text: str
    created_at: str
    elapsed: float
    extracted_characters: int
    total_units: int
    total_batches: int
    analyzed_batches: int
    claim_limit_per_batch: int
    citation_report: LocalCheckReport | None
    web_report: CheckReport | None
    web_status: str
    citation_status: str
    warnings: list[str]


def _input_blocks(document) -> list[InputBlock]:
    blocks = []
    for chunk in document.chunks:
        if not chunk.text.strip():
            continue
        location = describe_chunk_loc(chunk)
        if document.doc_type in ("docx", "hwpx") and not document.has_reliable_pages:
            kind = "표" if chunk.unit_kind == "table" else "문단"
            location = f"본문 구간 {chunk.index} ({kind}, 페이지 미확정)"
            if chunk.section:
                location += f" · {chunk.section}"
        blocks.append(InputBlock(chunk.text.strip(), location))
    return blocks


def _batches(blocks: list[InputBlock], limit: int = BATCH_CHARS) -> list[list[InputBlock]]:
    batches, batch, size = [], [], 0
    for block in blocks:
        # Every character reaches a batch, including a single oversized paragraph.
        remaining = block.text
        while remaining:
            if len(remaining) > limit:
                cut = max(remaining.rfind("\n", 0, limit), remaining.rfind(". ", 0, limit), remaining.rfind(" ", 0, limit))
                cut = cut + 1 if cut > limit // 2 else limit
            else:
                cut = len(remaining)
            part, remaining = remaining[:cut], remaining[cut:]
            if batch and size + len(part) + 2 > limit:
                batches.append(batch)
                batch, size = [], 0
            batch.append(InputBlock(part, block.location))
            size += len(part) + 2
    if batch:
        batches.append(batch)
    return batches


def _location(span: str, blocks: list[InputBlock]) -> str:
    locations = list(dict.fromkeys(b.location for b in blocks if span in b.text))
    return " · ".join(locations) if locations else " · ".join(dict.fromkeys(b.location for b in blocks))


def _source_span(text: str, *candidates: str) -> str | None:
    for candidate in candidates:
        if candidate and candidate in text:
            return candidate
    # PDF line wrapping often becomes spaces in an extractor's quote. Accept
    # whitespace-only differences, retaining the actual source slice for proof.
    tokens = list(re.finditer(r"\s+|\S", text))
    flattened = "".join(" " if token.group().isspace() else token.group() for token in tokens)
    for candidate in candidates:
        needle = re.sub(r"\s+", " ", candidate or "").strip()
        start = flattened.find(needle) if needle else -1
        if start >= 0:
            return text[tokens[start].start():tokens[start + len(needle) - 1].end()]
    return None


def run_document_check(
    path: Path | str, settings: Settings, permissions: PermissionManager, mode: str = "auto",
    use_llm: bool = True, mock: bool = False, backend: Backend | None = None,
    progress: Callable[[str], None] = print,
) -> DocumentCheckReport:
    """The explicitly selected file is input, never an automatic folder grant.

    MCP callers must authorize/resolve this input before invoking this function.
    Local *reference* documents still pass through PermissionManager.
    """
    if mode not in dict(DOCUMENT_MODES):
        raise ValueError("문서 검증 방식은 auto, local, web 중 하나여야 합니다.")
    path = Path(path).expanduser().resolve()
    if path.suffix.lower() not in DOCUMENT_EXTS or not path.is_file():
        raise ValueError("읽을 수 있는 PDF·DOCX·HWPX 파일을 선택해 주세요.")
    started = time.monotonic()
    progress(f"문서 읽는 중: {path.name}")
    document = load_document(path)
    blocks = _input_blocks(document)
    if document.unverifiable_reason or not blocks:
        raise ValueError(document.unverifiable_reason or "문서에서 읽을 수 있는 본문을 찾지 못했습니다. 스캔 문서는 OCR이 필요합니다.")
    text = "\n\n".join(b.text for b in blocks)
    warnings = []
    if document.doc_type in ("docx", "hwpx") and not document.has_reliable_pages:
        warnings.append("문서에 확정된 페이지 정보가 없어 본문 구간·문단·표 기준으로 위치를 표시합니다.")
    if document.doc_type == "pdf":
        empty = [str(c.page or c.index) for c in document.chunks if not c.text.strip()]
        if empty:
            warnings.append(f"텍스트를 읽지 못한 PDF 페이지 {len(empty)}개: {', '.join(empty[:20])}. 해당 페이지는 검증하지 못했습니다.")
    citations = parse_citations_regex(text, include_uncited=(mode == "local"), include_web=(mode != "local"))
    if mode == "web":
        citations = [c for c in citations if is_web_reference(c.file_ref)]
    for citation in citations:
        citation.input_location = _location(citation.span, blocks)

    # Mask cited passages before general web research. In auto mode this also
    # keeps local-source claims out of public search queries.
    research_blocks = []
    normalize = lambda value: re.sub(r"\s+", " ", re.sub(r"[*`_#]", "", value)).strip(" -·•\n")
    cited_claims = {normalize(c.claim) for c in citations if not c.is_uncited}
    for block in blocks:
        uncited = "\n".join(line for line in block.text.splitlines() if normalize(line) not in cited_claims)
        for citation in citations:
            if not citation.is_uncited:
                uncited = uncited.replace(citation.span, " ").replace(citation.claim, " ")
        if normalize(block.text) in cited_claims:
            uncited = ""
        if uncited.strip():
            research_blocks.append(InputBlock(uncited.strip(), block.location))
    batches = _batches(research_blocks) if mode != "local" else []
    citation_report = None
    web_report = None
    web_status = "not_requested" if mode == "local" or not batches else "not_run"
    analyzed = 0
    citation_status = "not_requested"
    if mode == "local" and not citations:
        warnings.append("문서에서 로컬 파일 인용을 찾지 못해 로컬 대조는 NOT RUN입니다. 근거 파일·위치를 표기하거나 통합·웹 방식을 선택하세요.")

    def cited_work():
        checker = run_local_check if mode == "local" else run_mixed_check
        return checker(text, settings, permissions, use_llm=use_llm, include_uncited=(mode == "local"),
                       progress=progress, citations=citations)

    def web_work():
        nonlocal analyzed, web_status, backend
        if not batches:
            return None
        if not use_llm and not mock:
            warnings.append("결정적 전용 모드이므로 출처 없는 주장에 대한 웹 검색은 NOT RUN입니다.")
            return None
        if backend is None and not mock and not has_any_llm_api_key():
            warnings.append("API 키가 없어 출처 없는 주장에 대한 웹 검색은 NOT RUN입니다. 설정에서 키를 등록하세요.")
            return None
        try:
            backend = backend or make_backend(settings, mock=mock)
        except Exception as exc:
            warnings.append(f"웹 검증을 시작하지 못했습니다 ({type(exc).__name__}). API·모델 설정을 확인하세요.")
            web_status = "error"
            return None
        claims, seen = [], {}
        partial = False
        for number, batch in enumerate(batches, 1):
            batch_text = "\n\n".join(b.text for b in batch)
            progress(f"문서 주장 분석 {number}/{len(batches)} (묶음당 최대 {settings.max_claims}개 추출)")
            try:
                extracted = backend.extract_claims(batch_text)
                analyzed += 1
            except Exception as exc:
                warnings.append(f"본문 묶음 {number}의 주장 추출 실패 ({type(exc).__name__}). 이 범위는 웹 검증하지 못했습니다.")
                partial = True
                continue
            if len(extracted) >= settings.max_claims:
                warnings.append(f"본문 묶음 {number}이 추출 한도({settings.max_claims}개)에 도달했습니다. 일부 주장이 선택되지 않았을 수 있습니다.")
                partial = True
            for claim in extracted[:settings.max_claims]:
                span = _source_span(batch_text, claim.span, claim.claim)
                if not span:
                    warnings.append(f"본문 묶음 {number}에서 원문 위치를 확인할 수 없는 추출 주장을 제외했습니다.")
                    partial = True
                    continue
                key = re.sub(r"\s+", " ", claim.claim).strip().casefold()
                location = _location(span, batch)
                if key in seen:
                    previous = seen[key]
                    if location not in (previous.input_location or ""):
                        previous.input_location = (previous.input_location or "") + " · " + location
                    continue
                selected = Claim(claim.claim, span, input_location=location)
                seen[key] = selected
                claims.append(selected)

        def check_claim(claim):
            try:
                evidence = backend.search(claim.claim)
                verdict = backend.judge(claim.claim, evidence)
            except Exception as exc:
                evidence = Evidence("", [])
                verdict = Verdict("error", 0.0, f"웹 검색·판정 실패 ({type(exc).__name__}). 설정·연결을 확인하세요.", None, [])
            progress(f"문서 웹 검증: {claim.claim[:60]}")
            return ClaimResult(claim, evidence, verdict)
        with ThreadPoolExecutor(max_workers=max(1, settings.max_workers)) as pool:
            results = list(pool.map(check_claim, claims))
        web_status = "partial" if partial or any(r.verdict.verdict == "error" for r in results) else "completed"
        return CheckReport(text, results, datetime.now().isoformat(timespec="seconds"),
                           time.monotonic() - started, backend.describe())

    # Permission dialogs stay on the existing UI queue; web work is independent.
    with ThreadPoolExecutor(max_workers=2) as pool:
        web_future = pool.submit(web_work) if batches else None
        if citations:
            try:
                citation_report = cited_work()
                citation_status = "completed"
            except Exception as exc:
                warnings.append(f"인용 대조를 완료하지 못했습니다 ({type(exc).__name__}). 폴더 권한·문서 형식을 확인하세요.")
                citation_status = "error"
                permissions.consume_once_grants()
        else:
            # A caller's one-time input permission must expire even without refs.
            permissions.consume_once_grants()
        web_report = web_future.result() if web_future else None
    return DocumentCheckReport(str(path), document.doc_type, mode, text,
                               datetime.now().isoformat(timespec="seconds"), time.monotonic() - started,
                               len(text), len(document.chunks), len(batches), analyzed, settings.max_claims,
                               citation_report, web_report, web_status, citation_status, warnings)
