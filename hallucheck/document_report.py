"""One persistent report for document input, citation checks and web research."""
from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime
from html import escape
from pathlib import Path

from .clipboard_watch import FEEDBACK_PROMPT_MARKER
from .document_verifier import DocumentCheckReport
from .feedback_prompt import build_local_feedback_prompt_from_dict, build_web_feedback_prompt_from_dict
from .local_report import LOCAL_COLOR, _item_card
from .local_verifier import LOCAL_ICON, LOCAL_LABEL
from .models import ICON, LABEL
from .report import COLOR, _claim_card

STATUS = {"completed": "완료", "partial": "일부 미확인", "not_run": "NOT RUN", "not_requested": "대상 없음/선택 제외", "error": "오류"}


def document_summary(data: dict) -> tuple[str, str]:
    local = (data.get("citation_report") or {}).get("items") or []
    web = (data.get("web_report") or {}).get("results") or []
    bad = any(i.get("verdict") in ("conflict", "file_not_found", "location_not_found") for i in local) or any(
        (r.get("verdict") or {}).get("verdict") == "refuted" for r in web)
    warning = bool(data.get("warnings")) or not (local or web) or data.get("web_status") in ("not_run", "partial", "error") or data.get("citation_status") == "error"
    warning |= any(i.get("verdict") not in ("matched",) for i in local) or any((r.get("verdict") or {}).get("verdict") not in ("supported",) for r in web)
    text = f"문서 인용 {len(local)}건 · 웹 주장 {len(web)}건 · 웹 {STATUS.get(data.get('web_status'), '미확인')}"
    return text, "error" if bad else ("warning" if warning else "success")


def build_document_feedback_prompt(data: dict) -> str:
    summary, _ = document_summary(data)
    parts = [FEEDBACK_PROMPT_MARKER, f"검증 대상 문서: {data.get('source_path', '')}", summary,
             "아래는 추출된 인용·사실 주장에 대한 결과입니다. 문서의 모든 문장이 검증됐다고 해석하지 마세요."]
    for warning in data.get("warnings") or []:
        parts.append("- 검증 제한: " + warning)
    local, web = data.get("citation_report") or {}, data.get("web_report") or {}
    if local.get("items"):
        parts.append("\n인용 대조 결과\n" + build_local_feedback_prompt_from_dict(local).replace(FEEDBACK_PROMPT_MARKER, ""))
    if web.get("results"):
        parts.append("\n웹 사실 검증 결과\n" + build_web_feedback_prompt_from_dict(web).replace(FEEDBACK_PROMPT_MARKER, ""))
    if not local.get("items") and not web.get("results"):
        parts.append("검증 결과가 없습니다. API 키·문서 인용·읽기 가능한 본문을 확인한 뒤 다시 검증하세요.")
    return "\n".join(parts)


def document_console_summary(report: DocumentCheckReport) -> str:
    data = asdict(report)
    summary, _ = document_summary(data)
    lines = [f"문서: {report.source_path}", f"본문 {report.extracted_characters:,}자 · 웹 분석 {report.analyzed_batches}/{report.total_batches}묶음", summary]
    if report.citation_report:
        for item in report.citation_report.items:
            lines.append(f"{LOCAL_ICON[item.verdict]} {LOCAL_LABEL[item.verdict]} · {item.citation.input_location}: {item.citation.claim}")
    if report.web_report:
        for result in report.web_report.results:
            lines.append(f"{ICON[result.verdict.verdict]} {LABEL[result.verdict.verdict]} · {result.claim.input_location}: {result.claim.claim}")
    lines.extend("⚠️ " + w for w in report.warnings)
    return "\n".join(lines)


def render_document_html(report: DocumentCheckReport) -> str:
    data = asdict(report)
    summary, tone = document_summary(data)
    cards = []
    if report.citation_report:
        cards += [_item_card(i, item) for i, item in enumerate(report.citation_report.items, 1)]
    if report.web_report:
        offset = len(cards)
        cards += [_claim_card(i, result) for i, result in enumerate(report.web_report.results, offset + 1)]
    palette = {**LOCAL_COLOR, **COLOR}
    colors = "".join(f".card.{key}{{border-left-color:{value}}}.badge.{key}{{background:{value};color:white}}" for key, value in palette.items())
    warnings = "".join(f"<li>{escape(w)}</li>" for w in report.warnings)
    prompt = build_document_feedback_prompt(data)
    return f'''<!doctype html><html lang="ko"><meta charset="utf-8"><title>문서 검증 · {escape(Path(report.source_path).name)}</title>
<style>body{{font:15px/1.65 system-ui,sans-serif;max-width:980px;margin:28px auto;padding:0 16px;color:#172033;background:#f1f5f9}}
.card,.panel{{background:white;border:1px solid #cbd5e1;border-radius:8px;padding:16px;margin:14px 0}}.card{{border-left-width:6px}}
.badge{{padding:3px 8px;border-radius:5px}}.conf,.muted,.input-location{{color:#64748b;font-size:13px}}.conf{{float:right}}
.excerpt,.quote,pre{{white-space:pre-wrap;overflow-wrap:anywhere;background:#f8fafc;padding:10px}}a{{color:#1d4ed8;overflow-wrap:anywhere}}
textarea{{width:100%;min-height:180px;box-sizing:border-box}}.warning{{background:#fffbeb}}.error{{background:#fef2f2}}{colors}</style>
<h1>문서 검증 · {escape(Path(report.source_path).name)}</h1><div>{escape(report.created_at)} · {report.elapsed:.2f}초</div>
<section class="panel {tone}"><strong>{escape(summary)}</strong><br>본문 {report.extracted_characters:,}자 · 원본 구간 {report.total_units}개 · 웹 분석 {report.analyzed_batches}/{report.total_batches}묶음 · 묶음당 주장 추출 최대 {report.claim_limit_per_batch}개
<br>인용 대조: {STATUS.get(report.citation_status, '미확인')}<br><a href="{escape(Path(report.source_path).as_uri())}">원본 문서 열기</a><ul>{warnings}</ul>
<p>읽은 본문에서 추출한 인용·사실 주장을 검사합니다. 선택되지 않은 주장과 이미지 속 텍스트의 정확성을 보장하지 않습니다.</p></section>
{''.join(cards) or '<section class="panel warning">검증 결과 없음</section>'}
<details class="panel"><summary>피드백 프롬프트</summary><textarea readonly>{escape(prompt)}</textarea></details>
<details class="panel"><summary>파싱한 문서 본문</summary><pre>{escape(report.text)}</pre></details></html>'''


def save_document_report(report: DocumentCheckReport, report_dir: Path) -> Path:
    report_dir.mkdir(parents=True, exist_ok=True)
    base = datetime.now().strftime("document_check_%Y%m%d_%H%M%S")
    stem, seq = base, 2
    while (report_dir / (stem + ".json")).exists():
        stem, seq = f"{base}_{seq}", seq + 1
    target = report_dir / (stem + ".html")
    target.write_text(render_document_html(report), encoding="utf-8")
    target.with_suffix(".json").write_text(json.dumps(asdict(report), ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (report_dir / (stem + "_prompt.md")).write_text(build_document_feedback_prompt(asdict(report)), encoding="utf-8")
    return target
