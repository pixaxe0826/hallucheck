"""① 파일 해석기: 허용된 폴더 안에서만 인용된 파일을 안전하게 찾는다."""
from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import unquote, urlparse

from .documents import SUPPORTED_EXTS
from .permissions import SKIP_DIRS, PermissionManager, is_cloud_only_file, is_sensitive_path

FILE_STATUSES = ("found", "ambiguous", "similar_only", "not_found", "denied", "cloud_only")


@dataclass
class FileResolution:
    status: str                         # found | ambiguous | similar_only | not_found | denied | cloud_only
    file_ref: str
    resolved_path: Path | None = None
    candidates: list[Path] = field(default_factory=list)
    modified_at: str | None = None
    note: str | None = None


def _norm_filename(name: str) -> str:
    s = unicodedata.normalize("NFC", name).strip().lower()
    return re.sub(r"[\s_\-]+", "", s)


def _strip_version_tokens(stem: str) -> str:
    s = unicodedata.normalize("NFC", stem).lower()
    s = re.sub(r"(?:[_\-\s]*(?:v\d+(?:\.\d+)?|최종|진짜최종|수정\d*|초안|final|rev\d*))+", "", s)
    return re.sub(r"[\s_\-]+", "", s)


def _clean_file_ref(raw_ref: str) -> str:
    s = unicodedata.normalize("NFC", raw_ref).strip().strip("`'\"<>")
    if s.lower().startswith("file://"):
        parsed = urlparse(s)
        path_part = unquote(parsed.path or "")
        if re.match(r"^/[A-Za-z]:/", path_part):
            path_part = path_part[1:]
        return path_part
    return s


def _mtime_iso(path: Path) -> str | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")
    except OSError:
        return None


class FileResolver:
    """허용된 루트 폴더들 내부의 파일 목록을 인덱싱하고 인용 파일명을 해석한다."""

    def __init__(self, permissions: PermissionManager, max_files: int = 30000):
        self.permissions = permissions
        self.max_files = max_files
        self._indexed_roots: tuple[Path, ...] = ()
        self._files: list[Path] = []

    def _ensure_index(self) -> list[Path]:
        roots = tuple(sorted(self.permissions.allowed_roots()))
        if roots == self._indexed_roots and self._files:
            return self._files
        files: list[Path] = []
        seen: set[Path] = set()
        for root in roots:
            if not root.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
                for fn in filenames:
                    if len(files) >= self.max_files:
                        break
                    p = Path(dirpath) / fn
                    try:
                        rp = p.resolve()
                    except OSError:
                        continue
                    if rp in seen:
                        continue
                    if not (rp == root or rp.is_relative_to(root)):
                        continue  # 심볼릭 링크 탈출 차단
                    if is_sensitive_path(rp):
                        continue
                    seen.add(rp)
                    files.append(rp)
        self._indexed_roots = roots
        self._files = files
        return files

    def list_supported_files(self) -> list[Path]:
        return [p for p in self._ensure_index() if p.suffix.lower() in SUPPORTED_EXTS]

    def resolve(self, raw_ref: str) -> FileResolution:
        cleaned = _clean_file_ref(raw_ref)
        if not cleaned:
            return FileResolution(status="not_found", file_ref=raw_ref, note="파일명이 비어 있습니다.")

        roots = self.permissions.allowed_roots()
        if not roots:
            return FileResolution(
                status="denied",
                file_ref=raw_ref,
                note="허용된 폴더가 없습니다. 폴더 접근 권한을 먼저 부여해 주세요.",
            )

        cand_path = Path(cleaned)

        # 1) 절대경로가 직접 주어진 경우: 허용 루트 밖이면 즉시 차단
        if cand_path.is_absolute():
            try:
                rp = cand_path.resolve()
            except OSError:
                rp = cand_path
            if not self.permissions.is_path_allowed(rp):
                return FileResolution(
                    status="denied",
                    file_ref=raw_ref,
                    note=f"보안 차단: 허용된 폴더 밖의 경로이거나 민감 파일입니다 ({cleaned}).",
                )
            if rp.is_file():
                if is_cloud_only_file(rp):
                    return FileResolution(
                        status="cloud_only",
                        file_ref=raw_ref,
                        resolved_path=rp,
                        note="OneDrive/클라우드 온라인 전용 파일입니다. 자동 다운로드를 방지하기 위해 읽기를 건너뛰었습니다.",
                    )
                return FileResolution(status="found", file_ref=raw_ref, resolved_path=rp, modified_at=_mtime_iso(rp))
            # 절대경로 파일이 없으면 파일명만으로 허용 폴더 내부 재탐색으로 이어감
            cleaned_name = cand_path.name
        else:
            cleaned_name = cand_path.name
            # 상대경로(하위 폴더 포함)가 주어진 경우 각 허용 루트 기준으로 먼저 확인
            if len(cand_path.parts) > 1:
                rel_hits: list[Path] = []
                for r in roots:
                    joined = r / cand_path
                    try:
                        rp = joined.resolve()
                    except OSError:
                        continue
                    if self.permissions.is_path_allowed(rp) and rp.is_file():
                        rel_hits.append(rp)
                if len(rel_hits) == 1:
                    hit = rel_hits[0]
                    if is_cloud_only_file(hit):
                        return FileResolution(
                            status="cloud_only",
                            file_ref=raw_ref,
                            resolved_path=hit,
                            note="클라우드 온라인 전용 파일입니다.",
                        )
                    return FileResolution(status="found", file_ref=raw_ref, resolved_path=hit, modified_at=_mtime_iso(hit))
                if len(rel_hits) > 1:
                    return self._make_ambiguous(raw_ref, rel_hits)

        all_files = self._ensure_index()
        target_nfc = unicodedata.normalize("NFC", cleaned_name)

        # 2) 파일명 정확 일치 (NFC 기준)
        exact = [p for p in all_files if unicodedata.normalize("NFC", p.name) == target_nfc]
        if len(exact) == 1:
            return self._finalize_hit(raw_ref, exact[0])
        if len(exact) > 1:
            return self._make_ambiguous(raw_ref, exact)

        # 3) 정규화 일치 (대소문자, 공백/_/- 무시, 확장자 생략 허용)
        q_norm = _norm_filename(target_nfc)
        q_has_ext = "." in target_nfc and Path(target_nfc).suffix.lower() in SUPPORTED_EXTS
        norm_hits: list[Path] = []
        for p in all_files:
            if q_has_ext:
                if _norm_filename(p.name) == q_norm:
                    norm_hits.append(p)
            else:
                if _norm_filename(p.name) == q_norm or _norm_filename(p.stem) == q_norm:
                    norm_hits.append(p)
        if len(norm_hits) == 1:
            return self._finalize_hit(raw_ref, norm_hits[0], note=f"표기 정규화로 매칭됨: {norm_hits[0].name}")
        if len(norm_hits) > 1:
            return self._make_ambiguous(raw_ref, norm_hits)

        # 4) 유사 이름 / 다른 버전 후보 탐색 (회의록_1120 vs 회의록_1121, _v1 vs _v2_최종)
        q_stem_norm = _norm_filename(Path(target_nfc).stem)
        q_ver_bare = _strip_version_tokens(Path(target_nfc).stem)
        scored: list[tuple[float, Path]] = []
        for p in all_files:
            p_stem_norm = _norm_filename(p.stem)
            sim = SequenceMatcher(None, q_stem_norm, p_stem_norm).ratio()
            if q_ver_bare and len(q_ver_bare) >= 2 and q_ver_bare == _strip_version_tokens(p.stem):
                sim = max(sim, 0.88)
            if q_has_ext and p.suffix.lower() == Path(target_nfc).suffix.lower():
                sim += 0.04
            if sim >= 0.68:
                scored.append((sim, p))
        scored.sort(key=lambda x: (-x[0], -(x[1].stat().st_mtime if x[1].exists() else 0)))
        if scored:
            cands = [p for _, p in scored[:5]]
            names = ", ".join(p.name for p in cands[:3])
            return FileResolution(
                status="similar_only",
                file_ref=raw_ref,
                candidates=cands,
                note=f"정확히 일치하는 파일은 없고 유사한 이름만 있습니다: {names}",
            )

        return FileResolution(
            status="not_found",
            file_ref=raw_ref,
            note=f"허용된 폴더 안에서 '{cleaned}' 파일을 찾지 못했습니다.",
        )

    def _finalize_hit(self, raw_ref: str, hit: Path, note: str | None = None) -> FileResolution:
        if is_cloud_only_file(hit):
            return FileResolution(
                status="cloud_only",
                file_ref=raw_ref,
                resolved_path=hit,
                note="OneDrive/클라우드 온라인 전용 파일입니다. 자동 다운로드를 방지하기 위해 읽기를 건너뛰었습니다.",
            )
        # 같은 문서의 다른 버전(_v2, _최종 등)이 같은 폴더에 있으면 참고 메모 추가
        base = _strip_version_tokens(hit.stem)
        siblings = [
            p for p in self._files
            if p != hit and p.parent == hit.parent and base and len(base) >= 2 and _strip_version_tokens(p.stem) == base
        ]
        ver_note = note
        if siblings:
            sib_names = ", ".join(s.name for s in siblings[:3])
            extra = f"같은 폴더에 다른 버전으로 보이는 파일이 있습니다: {sib_names}"
            ver_note = f"{note} · {extra}" if note else extra
        return FileResolution(
            status="found",
            file_ref=raw_ref,
            resolved_path=hit,
            candidates=siblings[:5],
            modified_at=_mtime_iso(hit),
            note=ver_note,
        )

    def _make_ambiguous(self, raw_ref: str, hits: list[Path]) -> FileResolution:
        sorted_hits = sorted(hits, key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
        newest = sorted_hits[0]
        locs = ", ".join(str(p) for p in sorted_hits[:3])
        return FileResolution(
            status="ambiguous",
            file_ref=raw_ref,
            resolved_path=newest,
            candidates=sorted_hits[:5],
            modified_at=_mtime_iso(newest),
            note=f"동일/유사 이름 파일이 {len(sorted_hits)}개 있어 최신 수정본({newest.name}) 기준으로 검사했습니다: {locs}",
        )
