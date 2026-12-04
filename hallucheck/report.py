"""결과 출력: 콘솔 요약 + HTML 리포트(원문 하이라이트 + 근거 링크) + JSON."""
from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime
from html import escape
from pathlib import Path

from .feedback_prompt import build_web_feedback_prompt
from .models import ICON, LABEL, CheckReport

COLOR = {
    "supported": "#1f9d55",
    "partially_supported": "#d69e2e",
    "refuted": "#e53e3e",
    "insufficient": "#8a94a6",
    "error": "#805ad5",
}


def console_summary(report: CheckReport) -> str:
    c = report.counts()
    lines = [
        "",
        f"검증 완료 ({report.elapsed:.1f}초) — " + " / ".join(f"{ICON[k]} {LABEL[k]} {v}" for k, v in c.items() if v),
    ]
    for i, r in enumerate(report.results, 1):
        v = r.verdict
        lines.append(f"{i:>2}. {ICON[v.verdict]} [{LABEL[v.verdict]}] {r.claim.claim}")
        lines.append(f"      └ {v.explanation}")
        if v.routed_model:
            r_why = f" ({v.route_reason})" if v.route_reason else ""
            lines.append(f"      └ 🧭 판정 모델: {v.routed_model}{r_why}")
        if v.correction:
            lines.append(f"      └ 정정: {v.correction}")
        for n in v.used_sources[:2]:
            lines.append(f"      └ [{n}] {r.evidence.sources[n - 1].url}")
    if not report.results:
        lines.append("검증할 만한 사실 주장을 찾지 못했습니다.")
    return "\n".join(lines)


def _locate_spans(text: str, report: CheckReport) -> list[tuple[int, int, int]]:
    """원문에서 각 주장의 span 위치를 찾는다. 겹치면 앞의 것을 우선."""
    found = []
    for idx, r in enumerate(report.results):
        span = r.claim.span
        if not span:
            continue
        pos = text.find(span)
        if pos == -1 and len(span) > 20:  # 모델이 살짝 바꿔 복사했을 때 앞부분으로 재시도
            pos = text.find(span[:20])
            span = span[:20] if pos != -1 else span
        if pos != -1:
            found.append((pos, pos + len(span), idx))
    found.sort()
    out, last_end = [], -1
    for s, e, idx in found:
        if s >= last_end:
            out.append((s, e, idx))
            last_end = e
    return out


def _highlighted_text(report: CheckReport) -> str:
    text = report.text
    parts, cur = [], 0
    for s, e, idx in _locate_spans(text, report):
        r = report.results[idx]
        v = r.verdict.verdict
        parts.append(escape(text[cur:s]))
        parts.append(
            f'<a class="hl {v}" href="#c{idx + 1}" title="{escape(LABEL[v] + ": " + r.verdict.explanation)}">'
            f"{escape(text[s:e])}<sup>{idx + 1}</sup></a>"
        )
        cur = e
    parts.append(escape(text[cur:]))
    return "".join(parts)


def _claim_card(i: int, r) -> str:
    v = r.verdict
    srcs = []
    for n, s in enumerate(r.evidence.sources, 1):
        used = " used" if n in v.used_sources else ""
        quote = f'<div class="quote">{escape(s.quote)}</div>' if s.quote else ""
        srcs.append(
            f'<li class="src{used}"><span class="n">[{n}]</span> '
            f'<a href="{escape(s.url)}" target="_blank" rel="noopener">{escape(s.title)}</a>{quote}</li>'
        )
    sources_html = f'<ol class="sources">{"".join(srcs)}</ol>' if srcs else '<p class="muted">출처 없음</p>'
    correction = f'<p class="correction">✏️ 정정: {escape(v.correction)}</p>' if v.correction else ""
    summary = (
        f'<details><summary>리서처 메모 보기</summary><pre>{escape(r.evidence.summary)}</pre></details>'
        if r.evidence.summary
        else ""
    )
    model_info = f"🧭 {escape(v.routed_model)} · " if v.routed_model else ""
    return f"""
<section class="card {v.verdict}" id="c{i}">
  <div class="head"><span class="badge {v.verdict}">{ICON[v.verdict]} {LABEL[v.verdict]}</span>
  <span class="conf" title="{escape(v.route_reason or '')}">{model_info}확신도 {v.confidence:.0%}</span></div>
  <h3>{i}. {escape(r.claim.claim)}</h3>
  {f'<div class="input-location">입력 문서 위치: {escape(r.claim.input_location)}</div>' if r.claim.input_location else ''}
  <p>{escape(v.explanation)}</p>
  {correction}
  {sources_html}
  {summary}
</section>"""


def render_html(report: CheckReport) -> str:
    c = report.counts()
    chips = "".join(
        f'<span class="badge {k}">{ICON[k]} {LABEL[k]} {n}</span>' for k, n in c.items() if n
    ) or '<span class="muted">검증할 사실 주장 없음</span>'
    css_colors = "".join(
        f".badge.{k}{{background:{col}}} .hl.{k}{{border-bottom:3px solid {col};background:{col}22}} "
        f".card.{k}{{border-left:6px solid {col}}}"
        for k, col in COLOR.items()
    )
    cards = "".join(_claim_card(i, r) for i, r in enumerate(report.results, 1))
    fb_prompt = build_web_feedback_prompt(report)
    return f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<title>Hallucination Check · {escape(report.created_at)}</title>
<style>
body{{font-family:"Pretendard","Malgun Gothic",system-ui,sans-serif;max-width:920px;margin:32px auto;padding:0 16px;
     color:#1a202c;background:#f7f8fa;line-height:1.65}}
h1{{font-size:22px;margin:0 0 4px}} .meta{{color:#718096;font-size:13px;margin-bottom:16px}}
.badge{{display:inline-block;color:#fff;border-radius:999px;padding:2px 10px;font-size:13px;margin:0 6px 6px 0}}
.prompt-panel{{background:#ecfdf5;border:1px solid #a7f3d0;border-radius:12px;padding:12px 16px;margin:14px 0}}
.prompt-head{{display:flex;justify-content:space-between;align-items:center;gap:12px}}
.copy-btn{{background:#059669;color:#fff;border:0;border-radius:8px;padding:6px 14px;font-size:13px;font-weight:700;cursor:pointer}}
#hc-prompt{{width:100%;box-sizing:border-box;min-height:160px;margin-top:8px;padding:10px;border:1px solid #cbd5e1;border-radius:8px;font-family:Consolas,monospace;font-size:12px;background:#fff}}
.answer{{background:#fff;border-radius:12px;padding:20px;white-space:pre-wrap;box-shadow:0 1px 3px #0001;margin:16px 0 28px}}
.hl{{color:inherit;text-decoration:none;border-radius:3px;padding:0 1px}} .hl sup{{font-size:10px;margin-left:1px;opacity:.7}}
.card{{background:#fff;border-radius:12px;padding:16px 20px;margin:14px 0;box-shadow:0 1px 3px #0001}}
.card h3{{font-size:16px;margin:8px 0}} .head{{display:flex;justify-content:space-between;align-items:center}}
.conf,.muted{{color:#718096;font-size:13px}} .correction{{background:#fffbea;padding:8px 12px;border-radius:8px}}
.sources{{padding-left:0;list-style:none;margin:10px 0 0}} .src{{padding:6px 0;border-top:1px solid #edf2f7;font-size:14px}}
.src .n{{color:#a0aec0}} .src.used .n{{color:#2b6cb0;font-weight:700}} .src.used a{{font-weight:600}}
.quote{{color:#4a5568;font-size:13px;margin:2px 0 0 26px;border-left:3px solid #e2e8f0;padding-left:8px}}
details{{margin-top:8px;font-size:13px;color:#4a5568}} pre{{white-space:pre-wrap;background:#f7fafc;padding:10px;border-radius:8px}}
.note{{font-size:12px;color:#a0aec0;margin-top:28px}}
{css_colors}
</style>
<script>
function copyFeedbackPrompt(btn){{
  const el=document.getElementById('hc-prompt');
  const txt=el.value;
  const done=()=>{{btn.textContent='✅ 복사 완료! 대화창에 붙여넣으세요';setTimeout(()=>btn.textContent='📋 피드백 프롬프트 복사',2200);}};
  if(navigator.clipboard&&navigator.clipboard.writeText){{navigator.clipboard.writeText(txt).then(done);}}
  else{{el.parentElement.open=true;el.select();document.execCommand('copy');done();}}
}}
</script></head><body>
<h1>🔎 Hallucination Check</h1>
<div class="meta">{escape(report.created_at)} · {report.elapsed:.1f}초 · {escape(report.models)}</div>
<div>{chips}</div>
<section class="prompt-panel">
  <div class="prompt-head">
    <span>📝 <strong>재검토 지시용 피드백 프롬프트</strong> — 복사해서 원래 세션에 붙여넣으세요.</span>
    <button class="copy-btn" onclick="copyFeedbackPrompt(this)">📋 피드백 프롬프트 복사</button>
  </div>
  <details><summary>프롬프트 내용 펼쳐보기 / 편집</summary><textarea id="hc-prompt">{escape(fb_prompt)}</textarea></details>
</section>
<div class="answer">{_highlighted_text(report)}</div>
{cards}
<p class="note">⚠️ 검증기도 틀릴 수 있습니다. 판정보다 인용된 원문과 링크를 직접 확인하세요. "근거 부족"은 "거짓"이라는 뜻이 아닙니다.</p>
</body></html>"""


def save_report(report: CheckReport, report_dir: Path) -> Path:
    report_dir.mkdir(parents=True, exist_ok=True)
    base_stem = datetime.now().strftime("check_%Y%m%d_%H%M%S")
    stem = base_stem
    seq = 2
    while (report_dir / f"{stem}.json").exists():
        stem = f"{base_stem}_{seq}"
        seq += 1
    html_path = report_dir / f"{stem}.html"
    html_path.write_text(render_html(report), encoding="utf-8")
    (report_dir / f"{stem}.json").write_text(
        json.dumps(asdict(report), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (report_dir / f"{stem}_prompt.md").write_text(build_web_feedback_prompt(report), encoding="utf-8")
    return html_path
