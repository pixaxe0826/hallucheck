"""① 파일 해석기: 허용된 폴더 및 모든 하위 폴더 전체에 대해 고속 파일명 색인을 구축하고,
절대경로를 모르거나 상위/가상 경로가 달라도 파일명·부분경로 색인으로 정확히 찾아낸다.
"""
from __future__ import annotations

import os
import re
import threading
import time
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import unquote, urlparse

from .documents import SUPPORTED_EXTS
from .permissions import SKIP_DIRS, PermissionManager, is_cloud_only_file, is_sensitive_path

FILE_STATUSES = ("found", "ambiguous", "similar_only", "not_found", "denied", "cloud_only")

# 바이너리/산출물 확장자 (색인에서 제외하여 대규모 레포 스캔 속도 보장)
BINARY_SKIP_EXTS = {
    ".exe", ".dll", ".so", ".dylib", ".pdb", ".obj", ".o", ".a", ".lib", ".pyc", ".pyo", ".pyd",
    ".class", ".jar", ".war", ".whl", ".egg", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg", ".mp3", ".mp4", ".wav", ".avi", ".mov",
    ".ttf", ".otf", ".woff", ".woff2", ".eot", ".db", ".sqlite", ".sqlite3", ".wal", ".shm", ".idx", ".pack",
}

_TRAILING_ANCHOR_RE = re.compile(r"(?:#L\d+(?:-L?\d+)?|#page=\d+|:\d+(?:-\d+)?)$", re.I)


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
        s = path_part
    # 혹시 끝에 ':58' 이나 '#L10-20' 앵커가 붙어 넘어온 경우 드라이브 문자('C:')만 보존하고 분리
    if not re.fullmatch(r"[A-Za-z]:", s):
        s = _TRAILING_ANCHOR_RE.sub("", s).strip()
    return s


def _mtime_iso(path: Path) -> str | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")
    except OSError:
        return None


def _rel_display(path: Path, roots: list[Path]) -> str:
    """허용 루트 기준 상대경로(예: 'internal/agent/continuity_native.go')를 반환한다."""
    for r in roots:
        try:
            if path.is_relative_to(r):
                return path.relative_to(r).as_posix()
        except Exception:
            continue
    return str(path)


@dataclass
class _SubfolderIndex:
    roots: tuple[Path, ...]
    built_at: float
    files: list[Path]
    by_exact: dict[str, list[Path]]
    by_lower: dict[str, list[Path]]
    by_norm: dict[str, list[Path]]
    by_stem: dict[str, list[Path]]


# 프로세스 내 공유 색인 캐시 (동일 폴더 반복 검증 시 즉시 응답 + 미스 시 자동 재스캔)
_INDEX_CACHE_LOCK = threading.Lock()
_INDEX_CACHE: dict[tuple[Path, ...], _SubfolderIndex] = {}


def _build_subfolder_index(
    roots: tuple[Path, ...],
    permissions: PermissionManager,
    max_files: int,
) -> _SubfolderIndex:
    files: list[Path] = []
    by_exact: dict[str, list[Path]] = defaultdict(list)
    by_lower: dict[str, list[Path]] = defaultdict(list)
    by_norm: dict[str, list[Path]] = defaultdict(list)
    by_stem: dict[str, list[Path]] = defaultdict(list)

    visited_dirs: set[Path] = set()
    stack: list[Path] = []
    for r in reversed(roots):
        if r.is_dir():
            try:
                visited_dirs.add(r.resolve())
            except OSError:
                pass
            stack.append(r)

    while stack and len(files) < max_files:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                subdirs: list[Path] = []
                for entry in it:
                    name = entry.name
                    try:
                        # follow_symlinks=True 로 Windows 정션(Junction)/심볼릭 링크 하위 폴더도 탐색하되,
                        # 허용 루트 밖 탈출과 순환 참조(visited_dirs)는 엄격히 차단!
                        is_dir = entry.is_dir(follow_symlinks=True)
                    except OSError:
                        continue

                    if is_dir:
                        # .claude, .agent, .github, .docs 등 숨김 폴더 내 설계 문서도 놓치지 않기 위해
                        # SKIP_DIRS에 명시된 폴더만 제외하고 나머지 하위 폴더는 전부 재귀 탐색한다.
                        if name.lower() in SKIP_DIRS or name in SKIP_DIRS:
                            continue
                        sub_p = Path(entry.path)
                        if entry.is_symlink():
                            try:
                                real_sub = sub_p.resolve()
                            except OSError:
                                continue
                            if not permissions.is_path_allowed(real_sub) or real_sub in visited_dirs:
                                continue
                            visited_dirs.add(real_sub)
                        subdirs.append(sub_p)
                        continue

                    try:
                        if not entry.is_file(follow_symlinks=True):
                            continue
                    except OSError:
                        continue

                    dot = name.rfind(".")
                    ext = name[dot:].lower() if dot != -1 else ""
                    if ext in BINARY_SKIP_EXTS:
                        continue
                    p = Path(entry.path)
                    if is_sensitive_path(p):
                        continue

                    files.append(p)
                    nfc_name = unicodedata.normalize("NFC", name)
                    by_exact[nfc_name].append(p)
                    by_lower[nfc_name.lower()].append(p)
                    by_norm[_norm_filename(nfc_name)].append(p)

                    # 다중 점 파일명(예: NMINUS1-P8-DESIGN.ko.md)의 경우 'NMINUS1-P8-DESIGN.ko'와 'NMINUS1-P8-DESIGN' 모두 등록
                    stem1 = Path(nfc_name).stem
                    by_stem[_norm_filename(stem1)].append(p)
                    if "." in stem1:
                        stem0 = stem1.split(".", 1)[0]
                        if len(stem0) >= 2:
                            by_stem[_norm_filename(stem0)].append(p)

                    if len(files) >= max_files:
                        break

                for sd in reversed(sorted(subdirs, key=lambda x: x.name.lower())):
                    stack.append(sd)
        except OSError:
            continue

    return _SubfolderIndex(
        roots=roots,
        built_at=time.monotonic(),
        files=files,
        by_exact=dict(by_exact),
        by_lower=dict(by_lower),
        by_norm=dict(by_norm),
        by_stem=dict(by_stem),
    )


class FileResolver:
    """허용된 폴더 및 모든 하위 디렉터리에 대해 파일명 색인 검색을 수행한다."""

    def __init__(self, permissions: PermissionManager, max_files: int = 300000):
        self.permissions = permissions
        self.max_files = max_files
        self._index: _SubfolderIndex | None = None

    def _get_index(self, force_refresh: bool = False) -> _SubfolderIndex:
        roots = tuple(sorted(self.permissions.allowed_roots()))
        if not force_refresh and self._index is not None and self._index.roots == roots:
            return self._index
        with _INDEX_CACHE_LOCK:
            cached = _INDEX_CACHE.get(roots)
            if not force_refresh and cached is not None and (time.monotonic() - cached.built_at) < 8.0:
                self._index = cached
                return cached
        built = _build_subfolder_index(roots, self.permissions, self.max_files)
        with _INDEX_CACHE_LOCK:
            _INDEX_CACHE[roots] = built
        self._index = built
        return built

    def _safe_resolve_allowed(self, candidates: list[Path]) -> list[Path]:
        out: list[Path] = []
        seen: set[Path] = set()
        for p in candidates:
            try:
                rp = p.resolve()
            except OSError:
                continue
            if rp in seen:
                continue
            if self.permissions.is_path_allowed(rp) and rp.is_file():
                seen.add(rp)
                out.append(rp)
        return out

    def _filter_by_subpath_suffix(self, hits: list[Path], raw_parts: tuple[str, ...]) -> list[Path]:
        """동명 파일이 여러 하위 폴더에 있을 때, 인용에 적힌 부분 경로(예: 'agent/continuity_native.go')로 좁힌다."""
        if len(hits) <= 1 or len(raw_parts) <= 1:
            return hits
        # 끝에서부터 2개, 3개... 경로 조각이 일치하는 후보 우선 선택
        clean_parts = [unicodedata.normalize("NFC", pt).lower() for pt in raw_parts if pt not in ("", ".", "..", "/", "\\") and not pt.endswith(":")]
        if len(clean_parts) <= 1:
            return hits
        for depth in range(len(clean_parts), 1, -1):
            suffix = "/" + "/".join(clean_parts[-depth:])
            matched = [p for p in hits if unicodedata.normalize("NFC", p.as_posix()).lower().endswith(suffix)]
            if matched:
                return matched
        return hits

    def list_supported_files(self) -> list[Path]:
        idx = self._get_index()
        return [p for p in idx.files if p.suffix.lower() in SUPPORTED_EXTS]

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

        norm_slashes = cleaned.replace("\\", "/")
        cand_path = Path(cleaned)
        is_explicit_outside_local = False

        # 민감 파일명(.env, id_rsa 등) 자체를 요청한 경우 즉시 거부
        if is_sensitive_path(cand_path):
            return FileResolution(
                status="denied",
                file_ref=raw_ref,
                note=f"보안 차단: 민감 파일({cand_path.name})은 읽을 수 없습니다.",
            )

        # 1) 절대경로가 허용 루트 안을 직접 가리키고 실제로 존재하는 경우 즉시 반환
        if cand_path.is_absolute() or norm_slashes.startswith("/"):
            if cand_path.is_absolute():
                try:
                    rp = cand_path.resolve()
                except OSError:
                    rp = cand_path
                if self.permissions.is_path_allowed(rp) and rp.is_file():
                    return self._finalize_hit(raw_ref, rp)
                # 실제로 로컬 디스크의 다른 위치에 존재하는 파일을 직접 찌른 경우 표시(보안 차단용)
                if rp.exists() and not self.permissions.is_path_allowed(rp):
                    is_explicit_outside_local = True
            # 주의: AI가 컨테이너 경로('/workspace/pkg/a.go')나 다른 워크트리 경로를 적어줬더라도
            # 차단하고 끝내지 않고, 허용된 폴더 내부의 하위 폴더 파일명 색인에서 이어서 검색한다!

        # 2) 상대경로(예: 'docs/spec.md')가 루트 바로 아래에 정확히 있는 경우 빠른 확인
        if not cand_path.is_absolute() and not norm_slashes.startswith("/") and len(cand_path.parts) > 1:
            direct_hits = self._safe_resolve_allowed([r / cand_path for r in roots])
            if len(direct_hits) == 1:
                return self._finalize_hit(raw_ref, direct_hits[0])
            if len(direct_hits) > 1:
                return self._make_ambiguous(raw_ref, direct_hits)

        # 3) 허용 폴더 + 모든 하위 폴더 전체에 대한 파일명 색인 검색 (캐시 미스 시 1회 강제 재색인!)
        raw_parts = tuple(p for p in norm_slashes.split("/") if p)
        target_name = unicodedata.normalize("NFC", raw_parts[-1] if raw_parts else cand_path.name)

        for attempt in range(2):
            idx = self._get_index(force_refresh=(attempt == 1))

            # 3-A) 정확한 파일명 색인 조회 (대소문자 구분 → 대소문자 무시 순)
            raw_exact = idx.by_exact.get(target_name) or idx.by_lower.get(target_name.lower()) or []
            exact = self._safe_resolve_allowed(self._filter_by_subpath_suffix(raw_exact, raw_parts))
            if len(exact) == 1:
                rel_note = None
                if len(raw_parts) > 1 and not unicodedata.normalize("NFC", exact[0].as_posix()).lower().endswith("/" + "/".join(raw_parts).lower()):
                    rel_note = f"하위 폴더 색인 검색으로 찾음: {_rel_display(exact[0], roots)}"
                return self._finalize_hit(raw_ref, exact[0], note=rel_note)
            if len(exact) > 1:
                return self._make_ambiguous(raw_ref, exact)

            # 3-B) 정규화 파일명 및 확장자 생략(stem) 색인 조회
            q_norm = _norm_filename(target_name)
            target_ext = Path(target_name).suffix.lower()
            q_has_ext = bool(target_ext) and len(target_ext) <= 10

            norm_Pool = idx.by_norm.get(q_norm, [])
            if not norm_Pool and not q_has_ext:
                norm_Pool = idx.by_stem.get(q_norm, [])

            norm_hits = self._safe_resolve_allowed(self._filter_by_subpath_suffix(norm_Pool, raw_parts))
            if len(norm_hits) == 1:
                return self._finalize_hit(
                    raw_ref,
                    norm_hits[0],
                    note=f"파일명 색인으로 매칭됨: {_rel_display(norm_hits[0], roots)}",
                )
            if len(norm_hits) > 1:
                return self._make_ambiguous(raw_ref, norm_hits)

            # 방금 생성된 파일이 아닐 때(이미 최신 색인이면) 중복 재스캔 생략
            if attempt == 0 and (time.monotonic() - idx.built_at) < 0.5:
                break

        # 4) 허용 폴더 밖의 실존 로컬 절대경로를 직접 찔렀고 허용 폴더 안에도 동명 파일이 없다면 보안 차단 반환
        if is_explicit_outside_local:
            return FileResolution(
                status="denied",
                file_ref=raw_ref,
                note=f"보안 차단: 허용된 폴더 밖의 경로입니다 ({cleaned}).",
            )

        # 5) 유사 파일명 후보 탐색 (하위 폴더 전체 대상, 상대경로 표시, 동일 확장자 우대)
        idx = self._get_index()
        q_stem_norm = _norm_filename(Path(target_name).stem)
        q_ver_bare = _strip_version_tokens(Path(target_name).stem)
        target_ext = Path(target_name).suffix.lower()
        q_has_ext = bool(target_ext)

        scored: list[tuple[float, Path]] = []
        for p in idx.files:
            p_stem_norm = _norm_filename(p.stem)
            sim = SequenceMatcher(None, q_stem_norm, p_stem_norm).ratio()
            if q_ver_bare and len(q_ver_bare) >= 2 and q_ver_bare == _strip_version_tokens(p.stem):
                sim = max(sim, 0.88)
            if q_has_ext:
                if p.suffix.lower() == target_ext:
                    sim += 0.08
                else:
                    sim -= 0.12
            if sim >= 0.70:
                scored.append((sim, p))
        scored.sort(key=lambda x: -x[0])
        cands = self._safe_resolve_allowed([p for _, p in scored[:8]])[:5]
        if cands:
            names = ", ".join(_rel_display(p, roots) for p in cands[:4])
            return FileResolution(
                status="similar_only",
                file_ref=raw_ref,
                candidates=cands,
                note=f"정확히 일치하는 파일은 없고 유사한 이름만 있습니다: {names}",
            )

        return FileResolution(
            status="not_found",
            file_ref=raw_ref,
            note=f"허용된 폴더(하위 폴더 포함 {len(idx.files):,}개 파일 색인) 안에서 '{target_name}' 파일을 찾지 못했습니다.",
        )

    def _finalize_hit(self, raw_ref: str, hit: Path, note: str | None = None) -> FileResolution:
        if is_cloud_only_file(hit):
            return FileResolution(
                status="cloud_only",
                file_ref=raw_ref,
                resolved_path=hit,
                note="OneDrive/클라우드 온라인 전용 파일입니다. 자동 다운로드를 방지하기 위해 읽기를 건너뛰었습니다.",
            )
        idx = self._get_index()
        base = _strip_version_tokens(hit.stem)
        siblings = [
            p for p in idx.by_stem.get(base, [])
            if p.parent == hit.parent and p.name != hit.name and base and len(base) >= 2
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
        roots = self.permissions.allowed_roots()
        sorted_hits = sorted(hits, key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
        newest = sorted_hits[0]
        locs = ", ".join(_rel_display(p, roots) for p in sorted_hits[:4])
        return FileResolution(
            status="ambiguous",
            file_ref=raw_ref,
            resolved_path=newest,
            candidates=sorted_hits[:5],
            modified_at=_mtime_iso(newest),
            note=f"하위 폴더 여러 곳에 동명 파일이 {len(sorted_hits)}개 있어 최신 수정본({_rel_display(newest, roots)}) 기준으로 검사했습니다: {locs}",
        )
