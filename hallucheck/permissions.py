"""온디맨드 로컬 폴더 접근 권한 관리자 ('그때 그때' 권한 부여 · 회수).

보안 원칙:
- 기본 허용 폴더는 0개다. 사용자가 명시적으로 승인한 폴더 하위만 읽는다.
- 모든 경로는 Path.resolve()로 심볼릭 링크·'..'를 해석한 뒤 허용 루트 내부인지 확인한다.
- 허용 폴더 내부라도 비밀키·환경변수 파일(.env, .ssh, *.pem 등)과 OneDrive 미다운로드 전용 파일은 차단한다.
- 권한 범위는 'once'(이번 검증 1회만 허용 후 자동 소멸)와 'session'(현재 프로세스/MCP 세션 동안만 유지)을 지원한다.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".ssh", ".gnupg",
    ".next", ".nuxt", ".turbo",
}
SENSITIVE_FILENAMES = {
    ".env", ".env.local", ".env.production", ".env.development",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "credentials.json", ".netrc", ".npmrc",
}
SENSITIVE_EXTS = {".pem", ".key", ".pfx", ".p12", ".kdbx", ".jks"}

# Windows 클라우드 동기화(OneDrive 등) 온라인 전용 파일 속성 비트
FILE_ATTRIBUTE_OFFLINE = 0x00001000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x00040000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x00400000

SUSPICIOUS_PARTS = {"windows", "system32", ".ssh", ".gnupg", "appdata"}


@dataclass
class FolderGrant:
    path: Path
    scope: str  # "once" | "session"


@dataclass
class PromptDecision:
    approved_folders: list[Path]
    scope: str  # "once" | "session" | "deny"


PromptCallback = Callable[[list[str], Path | None, str], PromptDecision]


def is_sensitive_path(path: Path) -> bool:
    name_low = path.name.lower()
    if name_low in SENSITIVE_FILENAMES and name_low != ".env.example":
        return True
    if name_low.startswith(".env.") and name_low != ".env.example":
        return True
    if path.suffix.lower() in SENSITIVE_EXTS:
        return True
    parts_low = {p.lower() for p in path.parts}
    if ".ssh" in parts_low or ".gnupg" in parts_low:
        return True
    return False


def is_cloud_only_file(path: Path) -> bool:
    """OneDrive 등의 '온라인 전용(클라우드 미다운로드)' 파일인지 확인한다."""
    try:
        st = path.stat()
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    mask = FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_OPEN | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
    return bool(attrs & mask)


def _looks_suspicious_dir(folder: Path) -> bool:
    parts = {p.lower() for p in folder.parts}
    return bool(parts & SUSPICIOUS_PARTS)


def windows_permission_dialog(
    file_refs: list[str],
    candidate_folder: Path | None = None,
    reason: str = "",
    timeout_sec: int = 120,
) -> PromptDecision:
    """항상 위(topmost)로 뜨는 Windows 폴더 권한 승인/선택 창."""
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from .ui_widgets import compatible_widgets

    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONQUESTION)
    except Exception:
        pass

    result = PromptDecision(approved_folders=[], scope="deny")
    selected_dirs: list[Path] = []
    if candidate_folder:
        try:
            cand = candidate_folder.expanduser().resolve()
            if cand.is_file():
                cand = cand.parent
            if cand.is_dir():
                selected_dirs.append(cand)
        except OSError:
            pass

    from .ui_scale import UIScale, clamp_window_pos, enable_high_dpi, get_work_area

    enable_high_dpi()
    root = tk.Tk()
    ui = UIScale.from_root(root)
    ui.apply_global_styles(root, ttk)
    tk = compatible_widgets(tk, root)
    root.title("🔒 hallucheck — 로컬 폴더 접근 권한 요청")
    root.attributes("-topmost", True)
    root.resizable(True, True)

    w, h = ui.px(580), ui.px(370)
    left, top, right, bottom = get_work_area()
    x, y = clamp_window_pos(left + ((right - left) - w) // 2, top + ((bottom - top) - h) // 3, w, h, (left, top, right, bottom))
    root.geometry(f"{w}x{h}+{x}+{y}")

    pad = {"padx": ui.px(16)}
    tk.Label(
        root,
        text="AI 답변의 로컬 파일 인용을 검증하기 위해 폴더 읽기 권한이 필요합니다.",
        font=ui.f_md_b,
        anchor="w",
        justify="left",
    ).pack(fill="x", pady=(ui.px(14), ui.px(4)), **pad)

    refs_preview = ", ".join(file_refs[:5]) + (f" 외 {len(file_refs) - 5}개" if len(file_refs) > 5 else "")
    info_text = reason or (f"확인 요청된 파일: {refs_preview}" if refs_preview else "검증할 문서가 들어 있는 폴더를 선택해 주세요.")
    tk.Label(root, text=info_text, fg="#4a5568", font=ui.f_sm, wraplength=w - ui.px(36), anchor="w", justify="left").pack(
        fill="x", pady=(0, ui.px(8)), **pad
    )

    btn_frame = tk.Frame(root)
    btn_frame.pack(fill="x", side="bottom", pady=ui.px(14), **pad)

    warn_label = tk.Label(root, text="", fg="#c53030", font=ui.f_xs_b, anchor="w")
    warn_label.pack(fill="x", side="bottom", pady=(ui.px(4), 0), **pad)

    list_frame = tk.Frame(root)
    list_frame.pack(fill="both", expand=True, **pad)
    listbox = tk.Listbox(list_frame, height=5, font=ui.f_mono)
    listbox.pack(side="left", fill="both", expand=True)

    def refresh_list() -> None:
        listbox.delete(0, tk.END)
        suspicious = False
        for d in selected_dirs:
            listbox.insert(tk.END, str(d))
            if _looks_suspicious_dir(d):
                suspicious = True
        warn_label.config(
            text="⚠️ 주의: 시스템/민감 경로(AppData, Windows, .ssh 등)가 포함되어 있습니다!" if suspicious else ""
        )

    def on_add_folder() -> None:
        init_dir = str(selected_dirs[-1]) if selected_dirs else str(Path.home())
        picked = filedialog.askdirectory(parent=root, initialdir=init_dir, title="검증할 문서가 있는 폴더 선택")
        if picked:
            p = Path(picked).resolve()
            if p not in selected_dirs:
                selected_dirs.append(p)
                refresh_list()

    def on_remove_selected() -> None:
        sel = list(listbox.curselection())
        for idx in reversed(sel):
            selected_dirs.pop(idx)
        refresh_list()

    side_btns = tk.Frame(list_frame)
    side_btns.pack(side="right", fill="y", padx=(ui.px(8), 0))
    tk.Button(side_btns, text="📂 폴더 추가...", font=ui.f_xs, width=13, command=on_add_folder).pack(pady=(0, ui.px(6)))
    tk.Button(side_btns, text="제거", font=ui.f_xs, width=13, command=on_remove_selected).pack()

    def finish(scope: str) -> None:
        if scope != "deny" and not selected_dirs:
            on_add_folder()
            if not selected_dirs:
                messagebox.showwarning("폴더 미선택", "허용할 폴더를 최소 1개 선택해 주세요.", parent=root)
                return
        result.approved_folders = list(selected_dirs)
        result.scope = scope
        root.destroy()

    tk.Button(
        btn_frame,
        text="✅ 이번 1회만 허용",
        bg="#2b6cb0",
        fg="white",
        font=ui.f_sm_b,
        padx=ui.px(12),
        pady=ui.px(6),
        command=lambda: finish("once"),
    ).pack(side="left", padx=(0, ui.px(8)))
    tk.Button(
        btn_frame,
        text="🔓 이번 세션 동안 허용",
        font=ui.f_sm,
        padx=ui.px(12),
        pady=ui.px(6),
        command=lambda: finish("session"),
    ).pack(side="left", padx=(0, ui.px(8)))
    tk.Button(btn_frame, text="거부", font=ui.f_sm, padx=ui.px(12), pady=ui.px(6), command=lambda: finish("deny")).pack(
        side="right"
    )

    refresh_list()
    root.protocol("WM_DELETE_WINDOW", lambda: finish("deny"))
    if timeout_sec > 0:
        root.after(timeout_sec * 1000, lambda: finish("deny"))

    root.lift()
    try:
        root.focus_force()
    except Exception:
        pass
    root.mainloop()
    return result


def folder_permission_dialog(
    file_refs: list[str], candidate_folder: Path | None = None, reason: str = "",
) -> PromptDecision:
    """Cocoa/Tk가 MCP 작업 스레드에서 생성되지 않도록 별도 프로세스로 실행."""
    if sys.platform != "darwin":
        return windows_permission_dialog(file_refs, candidate_folder, reason)
    from .config import is_frozen
    with tempfile.TemporaryDirectory(prefix="hallucheck-permission-") as tmp:
        request, response = Path(tmp) / "request.json", Path(tmp) / "response.json"
        request.write_text(json.dumps({
            "file_refs": file_refs, "candidate_folder": str(candidate_folder) if candidate_folder else None,
            "reason": reason,
        }), encoding="utf-8")
        command = [sys.executable]
        if not is_frozen():
            command.extend(["-m", "hallucheck"])
        subprocess.run(command + ["--permission-dialog", str(request), str(response)], check=True, timeout=150)
        result = json.loads(response.read_text(encoding="utf-8"))
        return PromptDecision([Path(p) for p in result["approved_folders"]], result["scope"])


def run_permission_dialog(request: Path, response: Path) -> int:
    data = json.loads(request.read_text(encoding="utf-8"))
    decision = windows_permission_dialog(
        data["file_refs"], Path(data["candidate_folder"]) if data["candidate_folder"] else None, data["reason"],
    )
    response.write_text(json.dumps({
        "approved_folders": [str(p) for p in decision.approved_folders], "scope": decision.scope,
    }), encoding="utf-8")
    return 0


def default_permissions_file(report_dir: Path) -> Path:
    return report_dir / ".allowed_folders.json"


class PermissionManager:
    """폴더 읽기 권한을 영속 세션('session') / 1회('once') 단위로 관리한다.
    state_file이 지정되면 'session' 권한은 다음 실행(run)에서도 자동으로 유지되며,
    사용자가 회수(revoke)할 때 파일에서도 즉시 제거된다.
    """

    def __init__(
        self,
        allow_prompt: bool = True,
        prompt_fn: PromptCallback | None = None,
        state_file: Path | None = None,
    ):
        self._lock = threading.RLock()
        self._grants: dict[Path, str] = {}  # resolved folder -> "once" | "session"
        self.allow_prompt = allow_prompt
        self.prompt_fn: PromptCallback = prompt_fn or folder_permission_dialog
        self._state_file = state_file
        self._last_loaded_mtime: float = 0.0
        if self._state_file is not None:
            self._sync_from_disk()

    def _sync_from_disk(self) -> None:
        if not self._state_file or not self._state_file.exists():
            return
        try:
            mt = self._state_file.stat().st_mtime
            if mt <= self._last_loaded_mtime:
                return
            self._last_loaded_mtime = mt
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
            folders = data.get("session_folders", []) if isinstance(data, dict) else []
            with self._lock:
                # 기존 1회용('once') 권한은 보존하고, 디스크의 'session' 목록으로 동기화
                once_dirs = {p: "once" for p, sc in self._grants.items() if sc == "once"}
                self._grants = dict(once_dirs)
                for raw in folders:
                    p = Path(str(raw)).expanduser()
                    try:
                        rp = p.resolve()
                        if rp.is_dir() and not is_sensitive_path(rp):
                            self._grants[rp] = "session"
                    except OSError:
                        continue
        except Exception:
            pass

    def _save_persisted_sessions(self) -> None:
        if not self._state_file:
            return
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            session_dirs = [str(p) for p, sc in sorted(self._grants.items(), key=lambda x: str(x[0])) if sc == "session"]
            payload = {"session_folders": session_dirs}
            self._state_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            self._last_loaded_mtime = self._state_file.stat().st_mtime
        except OSError:
            pass

    def grant(self, folder: Path | str, scope: str = "once") -> Path:
        if scope not in ("once", "session"):
            raise ValueError(f"지원하지 않는 권한 범위입니다: {scope!r}")
        resolved = Path(folder).expanduser().resolve()
        if resolved.is_file():
            resolved = resolved.parent
        if not resolved.is_dir():
            raise FileNotFoundError(f"폴더가 존재하지 않습니다: {resolved}")
        with self._lock:
            # 이미 session으로 허용된 폴더는 once로 낮추지 않음
            if self._grants.get(resolved) != "session":
                self._grants[resolved] = scope
            if scope == "session":
                self._save_persisted_sessions()
        return resolved

    def revoke(self, folder: Path | str) -> bool:
        resolved = Path(folder).expanduser().resolve()
        with self._lock:
            existed = self._grants.pop(resolved, None) is not None
            if existed:
                self._save_persisted_sessions()
            return existed

    def revoke_all(self) -> int:
        with self._lock:
            n = len(self._grants)
            self._grants.clear()
            self._save_persisted_sessions()
            return n

    def consume_once_grants(self) -> None:
        """1회용('once')으로 부여된 권한을 검증 종료 시 자동 회수한다."""
        with self._lock:
            to_remove = [p for p, sc in self._grants.items() if sc == "once"]
            for p in to_remove:
                del self._grants[p]

    def list_grants(self) -> list[FolderGrant]:
        self._sync_from_disk()
        with self._lock:
            return [FolderGrant(path=p, scope=sc) for p, sc in sorted(self._grants.items(), key=lambda x: str(x[0]))]

    def allowed_roots(self) -> list[Path]:
        self._sync_from_disk()
        with self._lock:
            return list(self._grants.keys())

    def is_path_allowed(self, target: Path | str) -> bool:
        self._sync_from_disk()
        try:
            resolved = Path(target).expanduser().resolve()
        except OSError:
            return False
        if is_sensitive_path(resolved):
            return False
        with self._lock:
            roots = list(self._grants.keys())
        return any(resolved == r or resolved.is_relative_to(r) for r in roots)

    def request_access(
        self,
        file_refs: list[str] | None = None,
        candidate_folder: Path | str | None = None,
        reason: str = "",
    ) -> PromptDecision:
        """사용자에게 Windows 팝업을 띄워 그때그때 폴더 접근 권한을 받는다."""
        if not self.allow_prompt:
            return PromptDecision(approved_folders=[], scope="deny")
        cand = Path(candidate_folder) if candidate_folder else None
        decision = self.prompt_fn(file_refs or [], cand, reason)
        if decision.scope in ("once", "session"):
            for folder in decision.approved_folders:
                try:
                    self.grant(folder, scope=decision.scope)
                except OSError:
                    continue
        return decision

    def ensure_roots_for_verification(
        self,
        file_refs: list[str],
        candidate_folder: Path | str | None = None,
    ) -> list[Path]:
        """검증 시작 전 허용된 폴더가 있는지 확인하고, 필요하면 사용자 승인을 요청한다."""
        if candidate_folder:
            cand_path = Path(candidate_folder).expanduser()
            try:
                cand_resolved = cand_path.resolve()
                if cand_resolved.is_file():
                    cand_resolved = cand_resolved.parent
            except OSError:
                cand_resolved = None
            if cand_resolved and not self.is_path_allowed(cand_resolved):
                self.request_access(file_refs, cand_resolved, f"요청된 폴더: {cand_resolved}")
                return self.allowed_roots()

        # 답변 속 절대경로가 아직 미허용 폴더를 가리키면 사용자에게 승인 여부 질의
        if not self.allowed_roots():
            inferred: Path | None = None
            for ref in file_refs:
                clean = ref.replace("file:///", "").replace("file://", "")
                p = Path(clean)
                if p.is_absolute():
                    try:
                        parent = p.resolve().parent
                        if parent.is_dir():
                            inferred = parent
                            break
                    except OSError:
                        continue
            self.request_access(file_refs, inferred)
        return self.allowed_roots()
