"""로컬 인용 검증 결과 출력: 콘솔/마크다운 요약 + HTML 리포트(하이라이트·파일 딥링크·수치 대조) + JSON."""
from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime
from html import escape
from pathlib import Path

from .feedback_prompt import build_local_feedback_prompt
from .local_verifier import LOCAL_ICON, LOCAL_LABEL, CitationCheckItem, LocalCheckReport

LOCAL_COLOR = {
    "source_unavailable": "#805ad5",
    "matched": "#1f9d55",
    "partial": "#d69e2e",
    "wrong_location": "#dd6b20",
    "unsupported_in_doc": "#718096",
    "conflict": "#e53e3e",
    "location_not_found": "#c53030",
    "file_not_found": "#9b2c2c",
    "file_uncertain": "#805ad5",
    "uncited": "#a0aec0",
}


def local_console_summary(report: LocalCheckReport) -> str:
    c = report.counts()
    chips = " / ".join(f"{LOCAL_ICON[k]} {LOCAL_LABEL[k]} {v}" for k, v in c.items() if v) or "인용 없음"
    roots_str = ", ".join(report.allowed_roots) if report.allowed_roots else "(허용된 폴더 없음)"
    lines = [
        "",
        f"📎 {'로컬·웹 통합' if report.source_mode == 'mixed' else '로컬 인용'} 검증 완료 ({report.elapsed:.2f}초) — {chips}",
        f"🔒 검사 폴더: {roots_str}",
    ]
    for i, it in enumerate(report.items, 1):
        cit = it.citation
        v = it.verdict
        loc_tag = f" ({cit.locator.raw})" if cit.locator.raw else ""
        ref_tag = f"[{cit.file_ref}{loc_tag}] " if cit.file_ref else "[근거 미표기] "
        lines.append(f"{i:>2}. {LOCAL_ICON[v]} [{LOCAL_LABEL[v]}] {ref_tag}{cit.claim}")
        lines.append(f"      └ {it.explanation}")
        if it.routed_model:
            r_why = f" ({it.route_reason})" if it.route_reason else ""
            lines.append(f"      └ 🧭 판정 모델: {it.routed_model}{r_why}")
        if it.diff_note:
            lines.append(f"      └ ⚖️ 차이: {it.diff_note}")
        if it.actual_location:
            lines.append(f"      └ 📍 실제 위치: {it.actual_location}")
        if it.matched_quote:
            q_preview = it.matched_quote.replace("\n", " ")[:110]
            lines.append(f"      └ 📄 원문 확인: \"{q_preview}\"")
    if not report.items:
        lines.append("답변에서 로컬 파일 인용 표기(예: '근거: 파일명, 위치')를 찾지 못했습니다.")
    return "\n".join(lines)


def _locate_local_spans(text: str, report: LocalCheckReport) -> list[tuple[int, int, int]]:
    found: list[tuple[int, int, int]] = []
    search_from = 0
    for idx, it in enumerate(report.items):
        span = it.citation.span
        if not span:
            continue
        pos = text.find(span, search_from)
        if pos == -1:
            pos = text.find(span)
        if pos == -1 and len(span) > 20:
            pos = text.find(span[:20])
            span = span[:20] if pos != -1 else span
        if pos != -1:
            found.append((pos, pos + len(span), idx))
            search_from = pos + len(span)
    found.sort()
    out: list[tuple[int, int, int]] = []
    last_end = -1
    for s, e, idx in found:
        if s >= last_end:
            out.append((s, e, idx))
            last_end = e
    return out


def _highlight_answer(report: LocalCheckReport) -> str:
    text = report.text
    parts: list[str] = []
    cur = 0
    for s, e, idx in _locate_local_spans(text, report):
        it = report.items[idx]
        v = it.verdict
        tip = f"{LOCAL_LABEL[v]}: {it.explanation}"
        parts.append(escape(text[cur:s]))
        parts.append(
            f'<a class="hl {v}" href="#c{idx + 1}" title="{escape(tip)}">'
            f"{escape(text[s:e])}<sup>{idx + 1}</sup></a>"
        )
        cur = e
    parts.append(escape(text[cur:]))
    return "".join(parts)


def _highlight_excerpt(excerpt: str, matched_quote: str) -> str:
    if not excerpt:
        return ""
    esc_ex = escape(excerpt)
    if matched_quote:
        esc_q = escape(matched_quote.strip())
        if esc_q and esc_q in esc_ex:
            esc_ex = esc_ex.replace(esc_q, f"<mark>{esc_q}</mark>", 1)
    return f'<pre class="excerpt">{esc_ex}</pre>'


def _item_card(i: int, it: CitationCheckItem) -> str:
    cit = it.citation
    v = it.verdict
    links: list[str] = []
    if it.source_url:
        open_uri = it.loc_res.open_uri if it.loc_res else it.source_url
        links.append(f'<div class="fileline">🌐 <a href="{escape(open_uri)}" target="_blank" rel="noopener">{escape(cit.file_ref)}</a>'
                     f'<div class="muted">가져온 URL: {escape(it.source_url)} · 수집: {escape(it.fetched_at or "확인 불가")}</div></div>')
    elif it.file_res and it.file_res.resolved_path:
        rp = it.file_res.resolved_path
        open_uri = it.loc_res.open_uri if it.loc_res else rp.resolve().as_uri()
        loc_desc = f" · {it.loc_res.resolved_label}" if it.loc_res else ""
        mtime_desc = f" (수정: {it.file_res.modified_at})" if it.file_res.modified_at else ""
        links.append(
            f'<div class="fileline">📄 <a href="{escape(open_uri)}" target="_blank" rel="noopener">'
            f"{escape(rp.name)}</a><span class=\"muted\">{escape(loc_desc)}{escape(mtime_desc)}<br>{escape(str(rp))}</span></div>"
        )
    elif cit.file_ref:
        links.append(f'<div class="fileline">📄 <code>{escape(cit.file_ref)}</code> <span class="muted">{escape(cit.locator.raw)}</span></div>')

    if it.actual_location:
        act_link = (
            f'<a href="{escape(it.actual_open_uri)}" target="_blank" rel="noopener">{escape(it.actual_location)}</a>'
            if it.actual_open_uri
            else escape(it.actual_location)
        )
        links.append(f'<div class="reloc">📍 실제 발견 위치: {act_link}</div>')

    if it.file_res and it.file_res.candidates:
        cand_names = ", ".join(escape(str(p)) for p in it.file_res.candidates[:4])
        links.append(f'<div class="muted">🔎 유사/동명 후보 파일: {cand_names}</div>')

    diff_html = f'<p class="diff">⚖️ {escape(it.diff_note)}</p>' if it.diff_note else ""
    excerpt_html = _highlight_excerpt(it.excerpt, it.matched_quote)
    if it.verdict == "source_unavailable":
        method_tag = "웹 원문 확인 불가"
    elif it.routed_model:
        why = f" ({it.route_reason})" if it.route_reason else ""
        method_tag = escape(f"🧭 {it.routed_model}{why}")
    elif it.method == "llm_verified":
        method_tag = "LLM+결정적 검증"
    else:
        method_tag = "웹 원문 결정적 검증" if it.source_url else "로컬 결정적 검증"

    return f"""
<section class="card {v}" id="c{i}">
  <div class="head">
    <span class="badge {v}">{LOCAL_ICON[v]} {LOCAL_LABEL[v]}</span>
    <span class="conf">{method_tag} · 확신도 {it.confidence:.0%}</span>
  </div>
  <h3>{i}. {escape(cit.claim)}</h3>
  {f'<div class="input-location">입력 문서 위치: {escape(cit.input_location)}</div>' if cit.input_location else ''}
  <p>{escape(it.explanation)}</p>
  {diff_html}
  {"".join(links)}
  {excerpt_html}
</section>"""


def render_local_html(report: LocalCheckReport) -> str:
    title = "로컬·웹 인용 통합 검증 리포트" if report.source_mode == "mixed" else "로컬 파일 인용 검증 리포트"
    c = report.counts()
    chips = "".join(
        f'<span class="badge {k}">{LOCAL_ICON[k]} {LOCAL_LABEL[k]} {n}</span>' for k, n in c.items() if n
    ) or '<span class="muted">인용 항목 없음</span>'
    css_colors = "".join(
        f".badge.{k}{{background:{col}}} .hl.{k}{{border-bottom:3px solid {col};background:{col}22}} "
        f".card.{k}{{border-left:6px solid {col}}}"
        for k, col in LOCAL_COLOR.items()
    )
    roots_html = (
        " · ".join(f"<code>{escape(r)}</code>" for r in report.allowed_roots)
        if report.allowed_roots
        else "<em>허용된 폴더 없음</em>"
    )
    cards = "".join(_item_card(i, it) for i, it in enumerate(report.items, 1))
    fb_prompt = build_local_feedback_prompt(report)
    return f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<title>{title} · {escape(report.created_at)}</title>
<style>
body{{font-family:"Pretendard","Malgun Gothic",system-ui,sans-serif;max-width:940px;margin:32px auto;padding:0 16px;
     color:#1a202c;background:#f7f8fa;line-height:1.65}}
h1{{font-size:22px;margin:0 0 4px}} .meta{{color:#718096;font-size:13px;margin-bottom:8px}}
.roots{{font-size:12px;color:#4a5568;background:#edf2f7;padding:6px 12px;border-radius:8px;margin-bottom:14px}}
.badge{{display:inline-block;color:#fff;border-radius:999px;padding:2px 10px;font-size:13px;margin:0 6px 6px 0}}
.prompt-panel{{background:#ecfdf5;border:1px solid #a7f3d0;border-radius:12px;padding:12px 16px;margin:14px 0}}
.prompt-head{{display:flex;justify-content:space-between;align-items:center;gap:12px}}
.copy-btn{{background:#059669;color:#fff;border:0;border-radius:8px;padding:6px 14px;font-size:13px;font-weight:700;cursor:pointer}}
.copy-btn:hover{{background:#047857}}
#hc-prompt{{width:100%;box-sizing:border-box;min-height:180px;margin-top:8px;padding:10px;border:1px solid #cbd5e1;border-radius:8px;font-family:Consolas,monospace;font-size:12px;background:#fff}}
.answer{{background:#fff;border-radius:12px;padding:20px;white-space:pre-wrap;box-shadow:0 1px 3px #0001;margin:16px 0 28px}}
.hl{{color:inherit;text-decoration:none;border-radius:3px;padding:0 2px}} .hl sup{{font-size:10px;margin-left:1px;opacity:.75}}
.card{{background:#fff;border-radius:12px;padding:16px 20px;margin:14px 0;box-shadow:0 1px 3px #0001}}
.card h3{{font-size:16px;margin:8px 0}} .head{{display:flex;justify-content:space-between;align-items:center}}
.conf,.muted{{color:#718096;font-size:13px}}
.diff{{background:#fff5f5;border:1px solid #feb2b2;color:#9b2c2c;padding:8px 12px;border-radius:8px;font-weight:600}}
.reloc{{background:#fffaf0;border:1px solid #fbd38d;color:#9c4221;padding:6px 10px;border-radius:8px;margin:6px 0;font-size:14px}}
.fileline{{margin-top:8px;font-size:14px}} .fileline a{{font-weight:600;color:#2b6cb0}}
.excerpt{{white-space:pre-wrap;background:#f7fafc;border:1px solid #e2e8f0;padding:10px 12px;border-radius:8px;font-size:13px;margin-top:10px}}
mark{{background:#fefcbf;padding:1px 3px;border-radius:3px}}
.note{{font-size:12px;color:#a0aec0;margin-top:28px}}
{css_colors}
</style>
<script>
function copyFeedbackPrompt(btn){{
  const el=document.getElementById('hc-prompt');
  const txt=el.value;
  const done=()=>{{btn.textContent='✅ 복사 완료! 구현 세션에 붙여넣으세요';setTimeout(()=>btn.textContent='📋 구현 세션용 피드백 프롬프트 복사',2200);}};
  if(navigator.clipboard&&navigator.clipboard.writeText){{navigator.clipboard.writeText(txt).then(done);}}
  else{{el.parentElement.open=true;el.select();document.execCommand('copy');done();}}
}}
</script></head><body>
<h1>📎 {title}</h1>
<div class="meta">{escape(report.created_at)} · {report.elapsed:.2f}초 · {escape(report.mode_desc)}</div>
<div class="roots">🔒 허용된 폴더: {roots_html}</div>
<div>{chips}</div>
<section class="prompt-panel">
  <div class="prompt-head">
    <span>📝 <strong>구현 세션 전달용 피드백 프롬프트</strong> — 복사해서 원래 대화/구현 세션에 붙여넣으세요.</span>
    <button class="copy-btn" onclick="copyFeedbackPrompt(this)">📋 구현 세션용 피드백 프롬프트 복사</button>
  </div>
  <details><summary>프롬프트 내용 펼쳐보기 / 직접 편집</summary><textarea id="hc-prompt">{escape(fb_prompt)}</textarea></details>
</section>
<div class="answer">{_highlight_answer(report)}</div>
{cards}
<p class="note">⚠️ DOCX·HWPX의 페이지 번호는 프로그램·글꼴 설정에 따라 ±1쪽 차이가 날 수 있습니다. 발췌된 원문과 파일 링크를 직접 확인하세요.</p>
</body></html>"""


def save_local_report(report: LocalCheckReport, report_dir: Path) -> Path:
    report_dir.mkdir(parents=True, exist_ok=True)
    base_stem = datetime.now().strftime("local_check_%Y%m%d_%H%M%S")
    stem = base_stem
    seq = 2
    while (report_dir / f"{stem}.json").exists():
        stem = f"{base_stem}_{seq}"
        seq += 1
    html_path = report_dir / f"{stem}.html"
    html_path.write_text(render_local_html(report), encoding="utf-8")
    (report_dir / f"{stem}.json").write_text(
        json.dumps(asdict(report), ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    (report_dir / f"{stem}_prompt.md").write_text(build_local_feedback_prompt(report), encoding="utf-8")
    return html_path
