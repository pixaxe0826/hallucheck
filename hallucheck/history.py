"""이전 검증 기록(History) 조회 · 열람 · 삭제 관리자.

`reports/` 폴더에 저장된 로컬 인용 검증(`local_check_*.json`)과
웹 팩트체크(`check_*.json`) 이력을 최신순으로 읽어 오버레이 및 CLI에 제공한다.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .local_verifier import LOCAL_ICON
from .models import ICON as WEB_ICON


@dataclass
class HistoryEntry:
    kind: str               # "local" | "web"
    created_at: str         # 표시용 시각 (예: "2026-12-02 15:06:12")
    short_time: str         # 짧은 시각 (예: "12-02 15:06")
    summary_badges: str     # 예: "✅3 ❌1"
    preview: str            # 검증한 원문 첫 줄 요약
    item_count: int
    elapsed: float
    json_path: Path
    html_path: Path
    mtime: float

    def label_line(self) -> str:
        kind_tag = "📄문서" if self.kind == "document" else ("📎통합" if self.kind == "mixed" else ("📎로컬" if self.kind == "local" else "🌐웹"))
        return f"[{self.short_time}] {kind_tag} {self.summary_badges} — {self.preview}"


def _clean_preview(text: str, max_len: int = 44) -> str:
    collapsed = re.sub(r"\s+", " ", (text or "").strip())
    if len(collapsed) <= max_len:
        return collapsed or "(내용 없음)"
    return collapsed[:max_len].rstrip() + "…"


def _format_timestamps(raw_iso: str, fallback_mtime: float) -> tuple[str, str]:
    s = (raw_iso or "").replace("T", " ").strip()
    if len(s) >= 16:
        return s[:19], s[5:16]
    from datetime import datetime
    dt = datetime.fromtimestamp(fallback_mtime)
    return dt.strftime("%Y-%m-%d %H:%M:%S"), dt.strftime("%m-%d %H:%M")


def _summarize_local(data: dict) -> tuple[str, int]:
    items = data.get("items") or []
    counts: dict[str, int] = {}
    for it in items:
        v = it.get("verdict", "uncited")
        counts[v] = counts.get(v, 0) + 1
    parts = [f"{LOCAL_ICON.get(k, '?')}{n}" for k, n in counts.items() if n]
    return (" ".join(parts) or "인용없음"), len(items)


def _summarize_web(data: dict) -> tuple[str, int]:
    results = data.get("results") or []
    counts: dict[str, int] = {}
    for r in results:
        v = (r.get("verdict") or {}).get("verdict", "insufficient")
        counts[v] = counts.get(v, 0) + 1
    parts = [f"{WEB_ICON.get(k, '?')}{n}" for k, n in counts.items() if n]
    return (" ".join(parts) or "주장없음"), len(results)


def list_history(report_dir: Path, limit: int = 80) -> list[HistoryEntry]:
    """저장된 검증 기록을 최신순으로 반환한다."""
    if not report_dir.is_dir():
        return []

    candidates: list[tuple[float, str, Path]] = []
    for p in report_dir.glob("*.json"):
        if p.name.startswith("."):
            continue
        if p.name.startswith("local_check_"):
            kind = "local"
        elif p.name.startswith("document_check_"):
            kind = "document"
        elif p.name.startswith("check_"):
            kind = "web"
        else:
            continue
        try:
            mt = p.stat().st_mtime
        except OSError:
            continue
        candidates.append((mt, kind, p))

    candidates.sort(key=lambda x: (x[0], x[2].name), reverse=True)
    entries: list[HistoryEntry] = []

    for mt, kind, jpath in candidates[:limit]:
        try:
            data = json.loads(jpath.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        full_ts, short_ts = _format_timestamps(str(data.get("created_at", "")), mt)
        if kind == "document":
            local_badges, local_count = _summarize_local(data.get("citation_report") or {})
            web_badges, web_count = _summarize_web(data.get("web_report") or {})
            cnt = local_count + web_count
            badges = " · ".join(label for label, count in [(local_badges, local_count), (web_badges, web_count)] if count) or "⚠️검증 결과 없음"
            if data.get("warnings") or data.get("web_status") in ("not_run", "partial", "error"):
                badges += " ⚠️"
        elif kind == "local":
            badges, cnt = _summarize_local(data)
            if data.get("source_mode") == "mixed":
                kind = "mixed"
        else:
            badges, cnt = _summarize_web(data)
        entries.append(
            HistoryEntry(
                kind=kind,
                created_at=full_ts,
                short_time=short_ts,
                summary_badges=badges,
                preview=_clean_preview(Path(str(data.get("source_path", "문서"))).name if kind == "document" else str(data.get("text", ""))),
                item_count=cnt,
                elapsed=float(data.get("elapsed", 0.0) or 0.0),
                json_path=jpath,
                html_path=jpath.with_suffix(".html"),
                mtime=mt,
            )
        )
    return entries


def load_history_payload(entry: HistoryEntry) -> dict:
    return json.loads(entry.json_path.read_text(encoding="utf-8"))


def delete_history_entry(entry: HistoryEntry) -> bool:
    removed = False
    prompt_md = entry.json_path.with_name(entry.json_path.stem + "_prompt.md")
    for target in (entry.json_path, entry.html_path, prompt_md):
        try:
            if target.exists():
                target.unlink()
                removed = True
        except OSError:
            continue
    return removed
