"""항상 위(Always-on-top) 오버레이 사이드바 UI.

기능:
- 4K / QHD / FHD 모니터 해상도 및 Windows DPI 자동 감지 스케일링(UIScale) 적용
- 화면 오른쪽 가장자리 도킹 슬림 오버레이 창 + 드래그로 자유롭게 위치 이동 가능한 '» 접기' 플로팅 알약(pill) 버튼
- 상단 [⚙️ 설정] 버튼으로 OpenAI / Gemini API 키, 검증 모델(동적 라우팅), 화면 글자 크기 배율 즉시 변경
- 클립보드 복사(📋) 감시(기본 꺼짐), 이전 검증 기록 서랍, 온디맨드/영속 폴더 권한 바, 피드백 프롬프트 원클릭 복사
- MCP 서버/CLI 실행 결과도 실시간 동기화(.latest_event.json)하여 오버레이에 즉시 표시
"""
from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
import webbrowser
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .clipboard_watch import ClipboardTracker, classify_clipboard_text, text_digest
from .config import Settings, has_any_llm_api_key
from .app_runtime import APP_WM_CLASS
from .feedback_prompt import (
    build_local_feedback_prompt,
    build_local_feedback_prompt_from_dict,
    build_web_feedback_prompt,
    build_web_feedback_prompt_from_dict,
)
from .history import HistoryEntry, delete_history_entry, list_history, load_history_payload
from .icons import line_icon
from .document_verifier import DOCUMENT_MODES, run_document_check
from .document_report import build_document_feedback_prompt, document_summary, save_document_report
from .ui_widgets import compatible_widgets
from .local_report import save_local_report
from .local_verifier import LOCAL_ICON, LOCAL_LABEL, LocalCheckReport, run_local_check, run_mixed_check
from .models import ICON as WEB_ICON, LABEL as WEB_LABEL, CheckReport
from .permissions import PermissionManager, PromptDecision, _looks_suspicious_dir, default_permissions_file
from .pipeline import make_backend, run_check
from .report import save_report
from .ui_scale import (
    UIScale,
    clamp_window_pos,
    enable_high_dpi,
    get_work_area,
    load_ui_state,
    save_ui_state,
)
from .desktop import get_clipboard_text, set_clipboard_text, open_path

CARD_COLORS = {
    # 로컬 인용 판정 색상
    "matched": "#1f9d55",
    "partial": "#d69e2e",
    "wrong_location": "#dd6b20",
    "unsupported_in_doc": "#64748b",
    "conflict": "#e53e3e",
    "location_not_found": "#c53030",
    "file_not_found": "#9b2c2c",
    "file_uncertain": "#805ad5",
    "source_unavailable": "#805ad5",
    "uncited": "#94a3b8",
    # 웹 검증 판정 색상
    "supported": "#1f9d55",
    "partially_supported": "#d69e2e",
    "refuted": "#e53e3e",
    "insufficient": "#64748b",
    "error": "#805ad5",
}

MODE_CHOICES = [
    ("mixed_auto", "인용 자동 (로컬 파일 + 웹 URL 원문)"),
    ("local_auto", "인용 자동 (추천: 로컬 인용 시 즉시)"),
    ("local_det_only", "로컬 결정적 전용 (API 비용 0원)"),
    ("all_auto", "모든 답변 자동 (로컬 + 웹 팩트체크)"),
]

OPACITY_CHOICES = (100, 96, 90, 80, 70, 60)


def event_file_path(report_dir: Path) -> Path:
    return report_dir / ".latest_event.json"


def heartbeat_file_path(report_dir: Path) -> Path:
    return report_dir / ".overlay_alive"


def publish_report_event(report_dir: Path, kind: str, html_path: Path) -> None:
    """MCP 서버나 CLI에서 리포트 저장 시 오버레이가 즉시 감지할 수 있도록 이벤트 기록."""
    try:
        report_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "kind": kind,  # "local" | "web"
            "html_path": str(html_path),
            "json_path": str(html_path.with_suffix(".json")),
            "ts": time.time(),
        }
        event_file_path(report_dir).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def is_overlay_alive(report_dir: Path, max_age_sec: float = 6.0) -> bool:
    hb = heartbeat_file_path(report_dir)
    try:
        return hb.exists() and (time.time() - hb.stat().st_mtime) <= max_age_sec
    except OSError:
        return False


def _open_uri_or_path(uri_or_path: str) -> None:
    if not uri_or_path:
        return
    try:
        if uri_or_path.startswith(("http://", "https://", "file://", "vscode://")):
            webbrowser.open(uri_or_path)
        else:
            open_path(uri_or_path)
    except Exception:
        pass


def _reveal_in_explorer(file_path: str) -> None:
    p = Path(file_path)
    if p.exists():
        open_path(str(p), reveal=True)


class OverlayApp:
    """우측 도킹/플로팅 오버레이 사이드바 애플리케이션."""

    def __init__(self, settings: Settings, mock: bool = False):
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk

        self.tk = tk
        self.ttk = ttk
        self.filedialog = filedialog
        self.messagebox = messagebox
        self.settings = settings
        self.mock = mock

        enable_high_dpi()
        self.root = tk.Tk(className=APP_WM_CLASS)
        self.root.title("hallucheck 오버레이")
        if not sys.platform.startswith("linux"):
            self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        ui_state = load_ui_state(self.settings.report_dir)
        self._opacity_pct = ui_state.get("opacity_pct", 96)
        if self._opacity_pct not in OPACITY_CHOICES:
            self._opacity_pct = 96
        self.root.attributes("-alpha", self._opacity_pct / 100)
        self.root.configure(bg="#0f172a")

        # 해상도 및 DPI 기반 스케일 산출
        self.ui = UIScale.from_root(self.root, ui_zoom=self.settings.ui_scale)
        self.ui.apply_global_styles(self.root, ttk)
        self.tk = compatible_widgets(tk, self.root)

        self._ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._busy = threading.Lock()
        self._collapsed = False
        self._pill_badge_text = "🔎 대기 중"
        self._last_html_path: Path | None = None
        self._last_report_kind: str | None = None
        self._latest_feedback_prompt: str = ""
        self._last_copied_text: str = ""
        self._history_entries: list[HistoryEntry] = []
        self._history_open: bool = False
        self._last_event_ts: float = self._read_initial_event_ts()
        self._last_hb_write: float = 0.0

        # 접힌 플로팅 버튼(pill) 드래그 상태 및 이전 저장 좌표 복원
        if "pill_x" in ui_state and "pill_y" in ui_state:
            try:
                self._pill_pos: tuple[int, int] | None = (int(ui_state["pill_x"]), int(ui_state["pill_y"]))
            except (TypeError, ValueError):
                self._pill_pos = None
        else:
            self._pill_pos = None
        self._pill_press_root = (0, 0)
        self._pill_win_origin = (0, 0)
        self._pill_dragged = False

        # 메인 Tk 스레드 모달로 연결된 안전한 권한 매니저 (이전 실행에서 허용한 세션 폴더 자동 복원)
        self.permissions = PermissionManager(
            allow_prompt=True,
            prompt_fn=self._threadsafe_permission_prompt,
            state_file=default_permissions_file(self.settings.report_dir),
        )
        self.tracker = ClipboardTracker(debounce_sec=0.18)

        # 상태 변수 (복사 자동 감시는 기본값 꺼짐)
        self.watch_var = tk.BooleanVar(master=self.root, value=self.settings.auto_watch)
        self.auto_expand_var = tk.BooleanVar(master=self.root, value=True)
        self.mode_var = tk.StringVar(master=self.root, value=MODE_CHOICES[0][1])
        self.opacity_var = tk.IntVar(master=self.root, value=self._opacity_pct)
        self.document_mode_var = tk.StringVar(master=self.root, value=DOCUMENT_MODES[0][1])

        self._drag_offset = (0, 0)
        left, _, right, _ = get_work_area()
        self._expanded_width = self.ui.sidebar_width(right - left)
        self._build_ui()
        self._refresh_perm_label()
        self.refresh_history()
        self.dock_right()
        # X11은 창이 매핑되기 전에 지정한 alpha를 초기화할 수 있다.
        self.root.update_idletasks()
        if sys.platform == "win32":
            from .winapp import configure_taskbar
            configure_taskbar(self.root)
        self.root.attributes("-alpha", self._opacity_pct / 100)

        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self._write_heartbeat()
        self._closed = False
        self._after_id: str | None = self.root.after(150, self._tick)

    def _read_initial_event_ts(self) -> float:
        ep = event_file_path(self.settings.report_dir)
        try:
            if ep.exists():
                return float(json.loads(ep.read_text(encoding="utf-8")).get("ts", 0.0))
        except Exception:
            pass
        return time.time()

    def _current_mode_code(self) -> str:
        cur = self.mode_var.get()
        for code, label in MODE_CHOICES:
            if label == cur:
                return code
        return "local_auto"

    # ──────────────────────────── 레이아웃 구성 ────────────────────────────

    def _build_ui(self) -> None:
        tk = self.tk
        ttk = self.ttk
        ui = self.ui
        sidebar_wrap = self._expanded_width - ui.px(30)
        self._button_icons = {
            "settings": line_icon(self.root, "sliders", ui.px(16)),
            "local": line_icon(self.root, "document-check", ui.px(19)),
        }

        # 1) 접힌 상태의 미니 플로팅 알약(pill) 프레임 — 드래그 이동 및 클릭 펼침 모두 지원!
        self.pill_frame = tk.Frame(
            self.root,
            bg="#1e293b",
            highlightbackground="#475569",
            highlightthickness=max(1, ui.px(1.5)),
        )
        self.pill_btn = tk.Label(
            self.pill_frame,
            text=f"⠿ {self._pill_badge_text}  «",
            bg="#1e293b",
            fg="#f8fafc",
            font=ui.f_md_b,
            cursor="hand2",
            padx=ui.px(15),
            pady=ui.px(8),
        )
        self.pill_btn.pack(fill="both", expand=True)
        for pw in (self.pill_frame, self.pill_btn):
            pw.bind("<ButtonPress-1>", self._on_pill_press)
            pw.bind("<B1-Motion>", self._on_pill_drag)
            pw.bind("<ButtonRelease-1>", self._on_pill_release)
        self.pill_btn.bind("<Enter>", lambda _: self.pill_btn.config(bg="#334155"))
        self.pill_btn.bind("<Leave>", lambda _: self.pill_btn.config(bg="#1e293b"))

        # 2) 펼쳐진 상태의 전체 사이드바 프레임
        self.main_frame = tk.Frame(
            self.root,
            bg="#f1f5f9",
            highlightbackground="#334155",
            highlightthickness=max(1, ui.px(1)),
        )
        self.main_frame.pack(fill="both", expand=True)

        # 상단 헤더 바 (드래그 이동 + 설정 + 우측 도킹 + 투명도 + 접기 + 닫기)
        header = tk.Frame(self.main_frame, bg="#0f172a", padx=ui.px(10), pady=ui.px(8))
        header.pack(fill="x")
        title_row = header
        tools_row = header
        if sys.platform == "darwin":
            title_row = tk.Frame(header, bg="#0f172a")
            title_row.pack(fill="x")
            tools_row = tk.Frame(header, bg="#0f172a")
            tools_row.pack(fill="x", pady=(ui.px(7), 0))
        title_lbl = tk.Label(
            title_row,
            text="🔎 hallucheck",
            bg="#0f172a",
            fg="#f8fafc",
            font=ui.f_lg_b,
            cursor="fleur",
        )
        title_lbl.pack(side="left")
        for w in (header, title_lbl):
            w.bind("<ButtonPress-1>", self._on_drag_start)
            w.bind("<B1-Motion>", self._on_drag_move)
            w.bind("<Double-Button-1>", lambda _: self.dock_right())

        btn_style = {
            "bg": "#1e293b",
            "fg": "#e2e8f0",
            "bd": 0,
            "padx": ui.px(7),
            "pady": ui.px(3),
            "font": ui.f_xs,
            "cursor": "hand2",
        }
        tk.Button(title_row, text="✕", command=self.close, **btn_style).pack(side="right", padx=(ui.px(4), 0))
        tk.Button(title_row, text="» 접기", command=self.collapse, **btn_style).pack(side="right", padx=(ui.px(4), 0))
        self.opacity_btn = tk.Menubutton(tools_row, text=f"{self._opacity_pct}% ▾", **btn_style)
        self.opacity_menu = tk.Menu(self.opacity_btn, tearoff=False, font=ui.f_sm)
        for percent in OPACITY_CHOICES:
            label = f"{percent}%"
            if percent == 100:
                label += " · 불투명"
            elif percent == 96:
                label += " · 기본"
            self.opacity_menu.add_radiobutton(
                label=label, value=percent, variable=self.opacity_var,
                command=lambda value=percent: self._set_opacity(value),
            )
        self.opacity_btn.config(menu=self.opacity_menu)
        self.opacity_btn.pack(side="right", padx=(ui.px(4), 0))
        tk.Button(tools_row, text="⇥ 고정", command=self.dock_right, **btn_style).pack(side="right", padx=(ui.px(4), 0))
        self.settings_btn = tk.Button(
            tools_row,
            text=" 설정",
            image=self._button_icons["settings"],
            compound="left",
            bg="#1d4ed8",
            fg="#ffffff",
            bd=0,
            padx=ui.px(8),
            pady=ui.px(3),
            font=ui.f_xs_b,
            cursor="hand2",
            command=self.open_settings,
        )
        self.settings_btn.pack(side="left" if sys.platform == "darwin" else "right")

        # 복사 감시 및 검증 실행 바
        ctrl = tk.Frame(self.main_frame, bg="#ffffff", padx=ui.px(10), pady=ui.px(8))
        ctrl.pack(fill="x", pady=(0, max(1, ui.px(1))))

        row1 = tk.Frame(ctrl, bg="#ffffff")
        row1.pack(fill="x")
        tk.Checkbutton(
            row1,
            text="복사(📋) 자동 감시",
            variable=self.watch_var,
            command=self._on_watch_toggled,
            bg="#ffffff",
            font=ui.f_sm_b,
            anchor="w",
        ).pack(side="left")
        tk.Checkbutton(
            row1,
            text="검증 시 자동 펼침",
            variable=self.auto_expand_var,
            bg="#ffffff",
            font=ui.f_xs,
            fg="#475569",
        ).pack(side="right")

        mode_combo = ttk.Combobox(
            ctrl,
            textvariable=self.mode_var,
            values=[lbl for _, lbl in MODE_CHOICES],
            state="readonly",
            font=ui.f_sm,
        )
        mode_combo.pack(fill="x", pady=(ui.px(5), ui.px(6)))

        act_row = tk.Frame(ctrl, bg="#ffffff")
        act_row.pack(fill="x")
        self.open_rep_btn = tk.Button(
            act_row,
            text="📄 전체창",
            bg="#e2e8f0",
            fg="#1e293b",
            bd=0,
            padx=ui.px(8),
            pady=ui.px(5),
            font=ui.f_xs,
            state="normal" if (self._last_html_path and self._last_html_path.exists()) else "disabled",
            cursor="hand2",
            command=self._open_full_report,
        )
        self.open_rep_btn.pack(side="right")
        self.local_btn = tk.Button(
            act_row,
            text=" 통합 검증",
            image=self._button_icons["local"],
            compound="left",
            bg="#2563eb",
            fg="#ffffff",
            bd=0,
            padx=ui.px(9),
            pady=ui.px(5),
            font=ui.f_sm_b,
            cursor="hand2",
            command=lambda: self.trigger_manual("mixed"),
        )
        self.local_btn.pack(side="left", padx=(0, ui.px(5)))
        tk.Button(
            act_row,
            text="🌐 웹 검색",
            bg="#e2e8f0",
            fg="#1e293b",
            bd=0,
            padx=ui.px(8),
            pady=ui.px(5),
            font=ui.f_sm,
            cursor="hand2",
            command=lambda: self.trigger_manual("web"),
        ).pack(side="left", padx=(0, ui.px(5)))
        self.history_btn = tk.Button(
            act_row,
            text=f"🕘 기록 ({len(self._history_entries)})",
            bg="#e0e7ff",
            fg="#3730a3",
            bd=0,
            padx=ui.px(8),
            pady=ui.px(5),
            font=ui.f_xs_b,
            cursor="hand2",
            command=self.toggle_history_drawer,
        )
        self.history_btn.pack(side="left")

        document_row = tk.Frame(ctrl, bg="#ffffff")
        document_row.pack(fill="x", pady=(ui.px(8), 0))
        self.document_btn = tk.Button(document_row, text="문서 열어 검증", bg="#dbeafe", fg="#1e40af",
                                      bd=0, padx=ui.px(10), pady=ui.px(5), font=ui.f_sm_b,
                                      cursor="hand2", command=self.choose_document)
        self.document_btn.pack(side="left", padx=(0, ui.px(7)))
        self.document_mode_combo = ttk.Combobox(document_row, textvariable=self.document_mode_var,
                                               values=[label for _, label in DOCUMENT_MODES],
                                               state="readonly", width=18, font=ui.f_sm)
        self.document_mode_combo.pack(side="left", fill="x", expand=True)
        tk.Label(ctrl, text="PDF · DOCX · HWPX / 의미·웹 검증은 설정된 API 사용", bg="#ffffff", fg="#64748b",
                 font=ui.f_xs, wraplength=sidebar_wrap, anchor="w").pack(fill="x", pady=(ui.px(4), 0))

        # 폴더 권한 관리 바
        perm_bar = tk.Frame(self.main_frame, bg="#f8fafc", padx=ui.px(10), pady=ui.px(7))
        perm_bar.pack(fill="x", pady=(max(1, ui.px(1)), max(1, ui.px(1))))
        perm_top = tk.Frame(perm_bar, bg="#f8fafc")
        perm_top.pack(fill="x")
        tk.Label(perm_top, text="🔒 폴더 권한", bg="#f8fafc", fg="#334155", font=ui.f_sm_b).pack(side="left")
        pbtn = {"bd": 0, "padx": ui.px(7), "pady": ui.px(2), "font": ui.f_xs_b, "cursor": "hand2"}
        tk.Button(perm_top, text="회수", bg="#fee2e2", fg="#991b1b", command=self._revoke_all_folders, **pbtn).pack(
            side="right"
        )
        tk.Button(
            perm_top, text="+ 1회", bg="#dbeafe", fg="#1e40af", command=lambda: self._pick_and_grant("once"), **pbtn
        ).pack(side="right", padx=(0, ui.px(4)))
        tk.Button(
            perm_top, text="+ 세션", bg="#dcfce7", fg="#166534", command=lambda: self._pick_and_grant("session"), **pbtn
        ).pack(side="right", padx=(0, ui.px(4)))

        self.perm_status_lbl = tk.Label(
            perm_bar,
            text="허용된 폴더 없음 (검증 시 승인 창이 뜹니다)",
            bg="#f8fafc",
            fg="#64748b",
            font=ui.f_xs,
            anchor="w",
            justify="left",
            wraplength=sidebar_wrap,
        )
        self.perm_status_lbl.pack(fill="x", pady=(ui.px(3), 0))

        # 접이식 이전 검증 기록(History) 서랍 패널 (기본 숨김, [🕘 기록] 클릭 시 status_lbl 바로 위에 삽입·제거됨)
        self.history_drawer = tk.Frame(
            self.main_frame,
            bg="#ffffff",
            padx=ui.px(10),
            pady=ui.px(7),
            highlightbackground="#cbd5e1",
            highlightthickness=max(1, ui.px(1)),
        )
        h_head = tk.Frame(self.history_drawer, bg="#ffffff")
        h_head.pack(fill="x", pady=(0, ui.px(4)))
        tk.Label(h_head, text="🕘 이전 검증 기록 (클릭 시 열람)", bg="#ffffff", fg="#1e293b", font=ui.f_sm_b).pack(
            side="left"
        )
        hbtn = {"bd": 0, "padx": ui.px(7), "pady": ui.px(2), "font": ui.f_xs, "cursor": "hand2"}
        tk.Button(h_head, text="닫기 ▴", bg="#f1f5f9", fg="#475569", command=self.toggle_history_drawer, **hbtn).pack(
            side="right"
        )
        tk.Button(h_head, text="🗑️ 삭제", bg="#fee2e2", fg="#991b1b", command=self._delete_selected_history, **hbtn).pack(
            side="right", padx=(0, ui.px(4))
        )
        tk.Button(h_head, text="🔄", bg="#f1f5f9", fg="#334155", command=self.refresh_history, **hbtn).pack(
            side="right", padx=(0, ui.px(4))
        )

        h_list_wrap = tk.Frame(self.history_drawer, bg="#ffffff")
        h_list_wrap.pack(fill="x")
        h_scroll = ttk.Scrollbar(h_list_wrap, orient="vertical")
        self.history_listbox = tk.Listbox(
            h_list_wrap,
            height=6,
            font=ui.f_xs,
            bg="#f8fafc",
            fg="#0f172a",
            selectbackground="#2563eb",
            selectforeground="#ffffff",
            activestyle="none",
            bd=1,
            relief="solid",
            yscrollcommand=h_scroll.set,
        )
        h_scroll.config(command=self.history_listbox.yview)
        self.history_listbox.pack(side="left", fill="x", expand=True)
        h_scroll.pack(side="right", fill="y")
        self.history_listbox.bind("<<ListboxSelect>>", self._on_history_selected)
        self.history_listbox.bind("<Return>", self._on_history_selected)

        # 실시간 상태 / 요약 배너 (첫 실행 시 API 키 미설정 안내 포함)
        if not self.mock and not has_any_llm_api_key():
            init_msg = (
                "👋 상단 [⚙️ 설정]을 눌러 OpenAI 또는 Gemini API 키를 등록해 주세요 "
                "(키 없이도 '로컬 결정적 전용' 검증은 바로 사용 가능)."
            )
            init_bg, init_fg = "#fffbeb", "#92400e"
        elif self.watch_var.get():
            init_msg = "🟢 복사(📋) 자동 감시 켜짐 — 새로 복사하는 답변을 자동 검증합니다."
            init_bg, init_fg = "#eff6ff", "#1e3a8a"
        else:
            init_msg = "⏸️ 자동 감시 꺼짐 — 답변 복사 후 [📎 통합 검증]을 누르세요 (자동 검사는 위 체크박스 켜기)."
            init_bg, init_fg = "#f8fafc", "#475569"
        self.status_lbl = tk.Label(
            self.main_frame,
            text=init_msg,
            bg=init_bg,
            fg=init_fg,
            font=ui.f_sm,
            padx=ui.px(10),
            pady=ui.px(7),
            anchor="w",
            justify="left",
            wraplength=sidebar_wrap,
        )
        self.status_lbl.pack(fill="x")

        # 구현 세션 전달용 피드백 프롬프트 복사 바 (오른쪽 버튼을 먼저 pack하여 긴 텍스트에도 잘리지 않게 함)
        prompt_bar = tk.Frame(self.main_frame, bg="#ecfdf5", padx=ui.px(10), pady=ui.px(6))
        prompt_bar.pack(fill="x", pady=(max(1, ui.px(1)), 0))
        has_prompt = bool(self._latest_feedback_prompt)
        self.view_prompt_btn = tk.Button(
            prompt_bar,
            text="🔍 보기/편집",
            bg="#d1fae5",
            fg="#065f46",
            bd=0,
            padx=ui.px(9),
            pady=ui.px(6),
            font=ui.f_xs_b,
            state="normal" if has_prompt else "disabled",
            cursor="hand2",
            command=self.open_prompt_modal,
        )
        self.view_prompt_btn.pack(side="right")
        self.copy_prompt_btn = tk.Button(
            prompt_bar,
            text=self._feedback_button_text(),
            bg="#059669" if has_prompt else "#94a3b8",
            fg="#ffffff",
            disabledforeground="#f1f5f9",
            bd=0,
            padx=ui.px(10),
            pady=ui.px(6),
            font=ui.f_sm_b,
            state="normal" if has_prompt else "disabled",
            cursor="hand2",
            command=self.copy_feedback_prompt,
        )
        self.copy_prompt_btn.pack(side="left", fill="x", expand=True, padx=(0, ui.px(6)))

        # 스크롤 가능한 결과 카드 영역
        body = tk.Frame(self.main_frame, bg="#f1f5f9")
        body.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(body, bg="#f1f5f9", highlightthickness=0)
        scrollbar = ttk.Scrollbar(body, orient="vertical", command=self.canvas.yview)
        self.cards_frame = tk.Frame(self.canvas, bg="#f1f5f9", padx=ui.px(8), pady=ui.px(8))

        self.cards_window = self.canvas.create_window((0, 0), window=self.cards_frame, anchor="nw")
        self.canvas.configure(yscrollcommand=scrollbar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        self.cards_frame.bind("<Configure>", lambda _: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self.cards_window, width=e.width))
        self.root.bind_all("<MouseWheel>", self._on_mousewheel)
        self.root.bind_all("<Button-4>", self._on_mousewheel)
        self.root.bind_all("<Button-5>", self._on_mousewheel)

    # ──────────────────────────── 설정창 연동 및 실시간 스케일 재적용 ────────────────────────────

    def open_settings(self) -> Any:
        from .settings_dialog import SettingsDialog

        return SettingsDialog(parent=self.root, on_saved=self._on_settings_saved)

    def _on_settings_saved(self, new_settings: Settings) -> None:
        old_zoom = self.settings.ui_scale
        self.settings = new_settings
        if old_zoom != new_settings.ui_scale:
            self._rebuild_for_ui_scale()
        active_desc = (
            f"동적 라우팅 ({new_settings.luna_model} / {new_settings.terra_model} / {new_settings.sol_model})"
            if new_settings.dynamic_routing
            else f"고정 모델 ({new_settings.judge_model})"
        )
        self.status_lbl.config(
            text=f"✅ 설정이 즉시 적용되었습니다 — {active_desc}",
            bg="#ecfdf5",
            fg="#065f46",
        )

    def _rebuild_for_ui_scale(self) -> None:
        """사용자가 설정창에서 화면 글자·창 배율을 변경한 경우 재시작 없이 즉시 전체 위젯을 재구성한다."""
        was_collapsed = self._collapsed
        was_history_open = self._history_open
        last_html = self._last_html_path
        last_kind = self._last_report_kind

        self.pill_frame.destroy()
        self.main_frame.destroy()
        self._collapsed = False
        self._history_open = False

        self.ui = UIScale.from_root(self.root, ui_zoom=self.settings.ui_scale)
        self.ui.apply_global_styles(self.root, self.ttk)
        left, _, right, _ = get_work_area()
        self._expanded_width = self.ui.sidebar_width(max(800, right - left))

        self._build_ui()
        self._refresh_perm_label()
        self.refresh_history()
        if was_history_open:
            self.toggle_history_drawer()

        # 직전 리포트 카드가 있었다면 디스크 JSON에서 즉시 복원
        if last_html is not None:
            jpath = last_html.with_suffix(".json")
            if jpath.exists():
                try:
                    raw = json.loads(jpath.read_text(encoding="utf-8"))
                    if last_kind == "document":
                        self._render_document_json(raw, last_html)
                    elif last_kind == "web":
                        self._render_web_json(raw, last_html, source_prefix="[배율 재적용]")
                    else:
                        self._render_local_json(raw, last_html, source_prefix="[배율 재적용]")
                except Exception:
                    pass

        if was_collapsed:
            self.collapse()
        else:
            self.dock_right()

    # ──────────────────────────── 창 위치 · 접힌 알약(pill) 드래그 이동 · 투명도 ────────────────────────────

    def dock_right(self) -> None:
        ui = self.ui
        left, top, right, bottom = get_work_area()
        self._expanded_width = ui.sidebar_width(right - left)
        work_h = max(1, bottom - top - ui.px(16))
        w = self._expanded_width
        x = right - w - ui.px(6)
        y = top + ui.px(8)
        if self._collapsed:
            self.expand()
            return
        self.root.geometry(f"{w}x{work_h}+{x}+{y}")

    def _position_pill(self) -> None:
        """접힌 플로팅 버튼의 크기를 글자 길이에 맞추고, 사용자가 옮겨둔 위치(또는 기본 우상단)에 배치한다."""
        ui = self.ui
        self.pill_btn.config(text=f"⠿ {self._pill_badge_text}  «")
        self.pill_frame.update_idletasks()
        pw = max(ui.px(188), self.pill_frame.winfo_reqwidth())
        ph = max(ui.px(44), self.pill_frame.winfo_reqheight())
        work = get_work_area()
        _, top, right, _ = work
        if self._pill_pos is not None:
            px, py = clamp_window_pos(self._pill_pos[0], self._pill_pos[1], pw, ph, work)
            self._pill_pos = (px, py)
        else:
            px, py = clamp_window_pos(right - pw - ui.px(12), top + ui.px(76), pw, ph, work)
        self.root.geometry(f"{pw}x{ph}+{px}+{py}")

    def move_pill_to(self, x: int, y: int, persist: bool = True) -> tuple[int, int]:
        """접힌 상태의 플로팅 알약 버튼 좌표를 지정 위치로 옮기고 저장한다."""
        self.pill_frame.update_idletasks()
        pw = max(self.ui.px(188), self.pill_frame.winfo_reqwidth())
        ph = max(self.ui.px(44), self.pill_frame.winfo_reqheight())
        nx, ny = clamp_window_pos(x, y, pw, ph)
        self._pill_pos = (nx, ny)
        if self._collapsed:
            self.root.geometry(f"{pw}x{ph}+{nx}+{ny}")
        if persist:
            save_ui_state(self.settings.report_dir, pill_x=nx, pill_y=ny)
        return nx, ny

    def collapse(self) -> None:
        if self._collapsed:
            return
        self._collapsed = True
        self.main_frame.pack_forget()
        self.pill_frame.pack(fill="both", expand=True)
        self._position_pill()

    def expand(self) -> None:
        if not self._collapsed:
            return
        self._collapsed = False
        self.pill_frame.pack_forget()
        self.main_frame.pack(fill="both", expand=True)
        self.dock_right()

    def _on_pill_press(self, event: Any) -> None:
        self._pill_press_root = (int(event.x_root), int(event.y_root))
        self._pill_win_origin = (int(self.root.winfo_x()), int(self.root.winfo_y()))
        self._pill_dragged = False

    def _on_pill_drag(self, event: Any) -> None:
        dx = int(event.x_root) - self._pill_press_root[0]
        dy = int(event.y_root) - self._pill_press_root[1]
        thresh = max(4, self.ui.px(5))
        if not self._pill_dragged and (abs(dx) >= thresh or abs(dy) >= thresh):
            self._pill_dragged = True
            self.pill_btn.config(cursor="fleur")
        if self._pill_dragged:
            w = max(1, self.root.winfo_width())
            h = max(1, self.root.winfo_height())
            nx, ny = clamp_window_pos(self._pill_win_origin[0] + dx, self._pill_win_origin[1] + dy, w, h)
            self._pill_pos = (nx, ny)
            self.root.geometry(f"+{nx}+{ny}")

    def _on_pill_release(self, _event: Any) -> None:
        self.pill_btn.config(cursor="hand2")
        if self._pill_dragged:
            if self._pill_pos is not None:
                save_ui_state(self.settings.report_dir, pill_x=self._pill_pos[0], pill_y=self._pill_pos[1])
            self._pill_dragged = False
            return
        self.expand()

    def _set_opacity(self, percent: int) -> None:
        if percent not in OPACITY_CHOICES:
            return
        self._opacity_pct = percent
        self.opacity_var.set(percent)
        self.root.attributes("-alpha", percent / 100)
        self.opacity_btn.config(text=f"{percent}% ▾")
        save_ui_state(self.settings.report_dir, opacity_pct=percent)

    def _on_drag_start(self, event: Any) -> None:
        self._drag_offset = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _on_drag_move(self, event: Any) -> None:
        nx = event.x_root - self._drag_offset[0]
        ny = event.y_root - self._drag_offset[1]
        self.root.geometry(f"+{nx}+{ny}")

    def _on_mousewheel(self, event: Any) -> None:
        if not self._collapsed:
            if getattr(event, "num", None) in (4, 5):
                units = -1 if event.num == 4 else 1
            elif sys.platform == "darwin":
                units = -int(event.delta)
            else:
                units = int(-event.delta / 120)
            self.canvas.yview_scroll(units, "units")

    def _on_watch_toggled(self) -> None:
        if self.watch_var.get():
            self.tracker.reset_baseline()
            self.status_lbl.config(
                text="🟢 복사(📋) 자동 감시 켜짐 — 지금부터 새로 복사하는 답변을 자동 검증합니다.",
                bg="#eff6ff",
                fg="#1e3a8a",
            )
        else:
            self.status_lbl.config(
                text="⏸️ 자동 감시 꺼짐 — 답변 복사 후 [📎 통합 검증] 또는 [🌐 웹 검색]을 누르세요.",
                bg="#f8fafc",
                fg="#475569",
            )

    # ──────────────────────────── 이전 체크 기록(History) UI ────────────────────────────

    def refresh_history(self) -> None:
        self._history_entries = list_history(self.settings.report_dir, limit=80)
        self.history_btn.config(text=f"🕘 기록 ({len(self._history_entries)})")
        self.history_listbox.delete(0, self.tk.END)
        for entry in self._history_entries:
            self.history_listbox.insert(self.tk.END, entry.label_line())

    def toggle_history_drawer(self) -> None:
        if self._history_open:
            self.history_drawer.pack_forget()
            self._history_open = False
            self.main_frame.update_idletasks()
        else:
            self.refresh_history()
            self.history_drawer.pack(fill="x", pady=(0, self.ui.px(2)), before=self.status_lbl)
            self._history_open = True
            self.main_frame.update_idletasks()

    def load_history_at(self, index: int) -> bool:
        if index < 0 or index >= len(self._history_entries):
            return False
        entry = self._history_entries[index]
        try:
            raw = load_history_payload(entry)
        except Exception as e:
            self.status_lbl.config(text=f"❌ 기록 읽기 실패: {e}", bg="#fef2f2", fg="#991b1b")
            return False
        prefix = f"🕘 기록 열람 ({entry.created_at})"
        if entry.kind == "document":
            self._render_document_json(raw, entry.html_path)
        elif entry.kind in ("local", "mixed"):
            self._render_local_json(raw, entry.html_path, source_prefix=prefix)
        else:
            self._render_web_json(raw, entry.html_path, source_prefix=prefix)
        return True

    def _on_history_selected(self, _event: Any = None) -> None:
        sel = self.history_listbox.curselection()
        if sel:
            self.load_history_at(int(sel[0]))

    def _delete_selected_history(self) -> None:
        sel = self.history_listbox.curselection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(self._history_entries):
            delete_history_entry(self._history_entries[idx])
            self.refresh_history()

    # ──────────────────────────── 폴더 권한 UI ────────────────────────────

    def _refresh_perm_label(self) -> None:
        grants = self.permissions.list_grants()
        if not grants:
            self.perm_status_lbl.config(text="허용된 폴더 없음 (검증 시 승인 창이 뜹니다)", fg="#64748b")
            return
        parts = [f"[{'세션' if g.scope == 'session' else '1회'}] {g.path.name} ({g.path})" for g in grants[:3]]
        more = f" 외 {len(grants) - 3}개" if len(grants) > 3 else ""
        self.perm_status_lbl.config(text=" · ".join(parts) + more, fg="#166534")

    def _pick_and_grant(self, scope: str) -> None:
        picked = self.filedialog.askdirectory(parent=self.root, title="허용할 로컬 문서 폴더 선택")
        if picked:
            self.permissions.grant(picked, scope=scope)
            self._refresh_perm_label()

    def _revoke_all_folders(self) -> None:
        self.permissions.revoke_all()
        self._refresh_perm_label()

    def _threadsafe_permission_prompt(
        self,
        file_refs: list[str],
        candidate_folder: Path | None,
        reason: str,
    ) -> PromptDecision:
        """백그라운드 검증 스레드에서 호출되어도 안전하게 메인 Tk 스레드 모달로 폴더 권한을 묻는다."""
        done = threading.Event()
        holder: list[PromptDecision] = []

        def show_modal() -> None:
            tk = self.tk
            ui = self.ui
            if self._collapsed:
                self.expand()
            dlg = tk.Toplevel(self.root)
            dlg.title("🔒 로컬 폴더 접근 승인")
            dlg.attributes("-topmost", True)
            dlg.configure(bg="#ffffff")
            dlg.resizable(True, True)
            dlg.transient(self.root)
            dlg.grab_set()

            mw, mh = ui.px(520), ui.px(330)
            left, top, right, bottom = get_work_area()
            mx, my = clamp_window_pos(
                right - self._expanded_width - mw - ui.px(24),
                top + ui.px(140),
                mw,
                mh,
                (left, top, right, bottom),
            )
            dlg.geometry(f"{mw}x{mh}+{mx}+{my}")

            refs_preview = ", ".join(file_refs[:4]) + (f" 외 {len(file_refs) - 4}개" if len(file_refs) > 4 else "")
            msg = reason or (
                f"인용된 파일 확인을 위해 폴더를 선택해 주세요:\n{refs_preview}" if refs_preview else "문서 폴더를 선택해 주세요."
            )
            tk.Label(
                dlg,
                text=msg,
                bg="#ffffff",
                fg="#1e293b",
                font=ui.f_sm_b,
                justify="left",
                wraplength=mw - ui.px(36),
            ).pack(fill="x", padx=ui.px(16), pady=(ui.px(14), ui.px(8)))

            chosen: list[Path] = []
            if candidate_folder and candidate_folder.is_dir():
                chosen.append(candidate_folder.resolve())

            lb = tk.Listbox(dlg, height=4, font=ui.f_mono)
            lb.pack(fill="x", padx=ui.px(16))
            warn = tk.Label(dlg, text="", bg="#ffffff", fg="#dc2626", font=ui.f_xs_b)
            warn.pack(fill="x", padx=ui.px(16), pady=(ui.px(4), 0))

            def sync_lb() -> None:
                lb.delete(0, tk.END)
                susp = False
                for p in chosen:
                    lb.insert(tk.END, str(p))
                    if _looks_suspicious_dir(p):
                        susp = True
                warn.config(text="⚠️ 시스템/민감 경로가 포함되어 있습니다!" if susp else "")

            def browse() -> None:
                picked = self.filedialog.askdirectory(parent=dlg, title="검증할 문서 폴더 선택")
                if picked:
                    rp = Path(picked).resolve()
                    if rp not in chosen:
                        chosen.append(rp)
                        sync_lb()

            tk.Button(
                dlg, text="📂 폴더 선택 / 추가...", font=ui.f_xs, command=browse, padx=ui.px(10), pady=ui.px(4)
            ).pack(anchor="w", padx=ui.px(16), pady=(ui.px(6), ui.px(8)))

            def finish(scope: str) -> None:
                if scope != "deny" and not chosen:
                    browse()
                    if not chosen:
                        return
                holder.append(PromptDecision(approved_folders=list(chosen), scope=scope))
                dlg.destroy()
                done.set()

            bf = tk.Frame(dlg, bg="#ffffff")
            bf.pack(fill="x", padx=ui.px(16), pady=(ui.px(4), ui.px(12)))
            tk.Button(
                bf,
                text="✅ 이번 1회만 허용",
                bg="#2563eb",
                fg="#fff",
                font=ui.f_sm_b,
                bd=0,
                padx=ui.px(12),
                pady=ui.px(6),
                command=lambda: finish("once"),
            ).pack(side="left", padx=(0, ui.px(6)))
            tk.Button(
                bf,
                text="🔓 이번 세션 허용",
                bg="#dcfce7",
                fg="#166534",
                font=ui.f_sm_b,
                bd=0,
                padx=ui.px(12),
                pady=ui.px(6),
                command=lambda: finish("session"),
            ).pack(side="left")
            tk.Button(
                bf, text="거부", font=ui.f_sm, bd=0, padx=ui.px(12), pady=ui.px(6), command=lambda: finish("deny")
            ).pack(side="right")

            sync_lb()
            dlg.protocol("WM_DELETE_WINDOW", lambda: finish("deny"))

        self._ui_queue.put(("modal", show_modal))
        done.wait(timeout=120)
        return holder[0] if holder else PromptDecision([], "deny")

    # ──────────────────────────── 주기적 감시 루프 (방식 ② + MCP 동기화) ────────────────────────────

    def _write_heartbeat(self) -> None:
        now = time.time()
        if now - self._last_hb_write >= 2.5:
            self._last_hb_write = now
            try:
                self.settings.report_dir.mkdir(parents=True, exist_ok=True)
                heartbeat_file_path(self.settings.report_dir).write_text(str(now), encoding="utf-8")
            except OSError:
                pass

    def _tick(self) -> None:
        self._write_heartbeat()

        # 1) 백그라운드 스레드 UI 이벤트 처리
        while True:
            try:
                kind, payload = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "modal":
                payload()
            elif kind == "status":
                text, bg, fg = payload
                self.status_lbl.config(text=text, bg=bg, fg=fg)
            elif kind == "local_done":
                report, html_path = payload
                self._refresh_perm_label()
                self.refresh_history()
                self._render_local_report(report, html_path)
            elif kind == "web_done":
                report, html_path = payload
                self.refresh_history()
                self._render_web_report(report, html_path)
            elif kind == "document_done":
                report, html_path = payload
                self._last_event_ts = time.time() + 1.0
                self._refresh_perm_label()
                self.refresh_history()
                self._render_document_json(asdict(report), html_path)

        # 2) 방식 ②: 클립보드 변화 감지 (복사 버튼 클릭 자동 검증)
        if self.watch_var.get():
            copied = self.tracker.poll()
            if copied:
                self._last_copied_text = copied
                mode = self._current_mode_code()
                cand = classify_clipboard_text(copied, auto_mode=mode)
                if cand.recommended_action in ("run_local", "run_mixed"):
                    if self._collapsed and self.auto_expand_var.get():
                        self.expand()
                    self._start_verification(copied, run_kind="mixed" if mode in ("mixed_auto", "all_auto") else "local")
                elif cand.recommended_action == "run_web":
                    if self._collapsed and self.auto_expand_var.get():
                        self.expand()
                    self._start_verification(copied, run_kind="web")
                elif cand.recommended_action == "prompt_manual":
                    self.status_lbl.config(
                        text=f"📋 복사 감지 ({len(copied):,}자, 로컬 인용 표기 없음) — 검증하려면 [🌐 웹 검증]을 누르세요.",
                        bg="#fefce8",
                        fg="#854d0e",
                    )

        # 3) 외부(Claude MCP 서버 또는 CLI)에서 생성된 최신 리포트 이벤트 자동 수신
        self._check_external_event()

        if not self._closed:
            self._after_id = self.root.after(150, self._tick)

    def _check_external_event(self) -> None:
        ep = event_file_path(self.settings.report_dir)
        try:
            if not ep.exists():
                return
            data = json.loads(ep.read_text(encoding="utf-8"))
            ts = float(data.get("ts", 0.0))
            if ts <= self._last_event_ts:
                return
            self._last_event_ts = ts
            jpath = Path(data["json_path"])
            hpath = Path(data["html_path"])
            if not jpath.exists():
                return
            raw = json.loads(jpath.read_text(encoding="utf-8"))
            if self._collapsed and self.auto_expand_var.get():
                self.expand()
            self._refresh_perm_label()
            self.refresh_history()
            if data.get("kind") == "document":
                self._render_document_json(raw, hpath)
            elif data.get("kind") in ("local", "mixed"):
                self._render_local_json(raw, hpath)
            else:
                self._render_web_json(raw, hpath)
        except Exception:
            pass

    # ──────────────────────────── 검증 실행 및 카드 렌더링 ────────────────────────────

    def choose_document(self) -> None:
        if self._busy.locked():
            self.status_lbl.config(text="⏳ 이전 검증이 진행 중입니다.", bg="#fffbeb", fg="#92400e")
            return
        selected = self.filedialog.askopenfilename(parent=self.root, title="검증할 문서 선택",
                    filetypes=[("문서 (PDF·DOCX·HWPX)", "*.pdf *.docx *.hwpx"), ("PDF", "*.pdf"),
                               ("Word 문서", "*.docx"), ("한글 문서", "*.hwpx")])
        if not selected:
            return
        mode = next((key for key, label in DOCUMENT_MODES if label == self.document_mode_var.get()), "auto")
        self._start_document_verification(Path(selected), mode)

    def _start_document_verification(self, path: Path, mode: str) -> None:
        if not self._busy.acquire(blocking=False):
            return
        use_llm = self._current_mode_code() != "local_det_only" and not self.mock
        # Keep Tk widgets/interpreters out of worker closures. Closing a window
        # must release those objects on the Tk thread, even during a long job.
        settings, permissions, mock = self.settings, self.permissions, self.mock
        ui_queue, busy = self._ui_queue, self._busy
        def progress(message):
            ui_queue.put(("status", (f"⏳ {message}", "#eff6ff", "#1d4ed8")))
        def worker():
            try:
                report = run_document_check(path, settings, permissions, mode=mode,
                                             use_llm=use_llm, mock=mock, progress=progress)
                html_path = save_document_report(report, settings.report_dir)
                publish_report_event(settings.report_dir, "document", html_path)
                ui_queue.put(("document_done", (report, html_path)))
            except Exception as exc:
                ui_queue.put(("status", (f"❌ 문서 검증 실패: {exc}", "#fef2f2", "#991b1b")))
            finally:
                busy.release()
        threading.Thread(target=worker, daemon=True).start()

    def trigger_manual(self, run_kind: str) -> None:
        try:
            txt = get_clipboard_text().strip()
        except Exception:
            txt = ""
        if not txt:
            txt = self._last_copied_text
        if len(txt) < 5:
            self.status_lbl.config(text="⚠️ 클립보드가 비어 있습니다. 답변을 먼저 복사(📋)하세요.", bg="#fef2f2", fg="#991b1b")
            return
        self.tracker.mark_processed(classify_clipboard_text(txt).digest)
        self._start_verification(txt, run_kind=run_kind)

    def _start_verification(self, text: str, run_kind: str) -> None:
        if not self._busy.acquire(blocking=False):
            self.status_lbl.config(text="⏳ 이전 검증이 아직 진행 중입니다...", bg="#fffbeb", fg="#92400e")
            return

        mode_code = self._current_mode_code()
        det_only = self.mock or (mode_code == "local_det_only")

        def progress(msg: str) -> None:
            self._ui_queue.put(("status", (f"⏳ {msg}", "#eff6ff", "#1d4ed8")))

        def worker() -> None:
            try:
                if run_kind in ("local", "mixed"):
                    rep = (run_mixed_check if run_kind == "mixed" else run_local_check)(
                        text,
                        self.settings,
                        permissions=self.permissions,
                        use_llm=not det_only,
                        progress=progress,
                    )
                    hpath = save_local_report(rep, self.settings.report_dir)
                    self._last_event_ts = time.time() + 1.0
                    publish_report_event(self.settings.report_dir, rep.source_mode, hpath)
                    self._ui_queue.put(("local_done", (rep, hpath)))
                else:
                    backend = make_backend(self.settings, mock=self.mock)
                    rep_w = run_check(text, self.settings, backend=backend, progress=progress)
                    hpath = save_report(rep_w, self.settings.report_dir)
                    self._last_event_ts = time.time() + 1.0
                    publish_report_event(self.settings.report_dir, "web", hpath)
                    self._ui_queue.put(("web_done", (rep_w, hpath)))
            except Exception as e:
                self._ui_queue.put(("status", (f"❌ 검증 오류: {e}", "#fef2f2", "#991b1b")))
            finally:
                self._busy.release()

        threading.Thread(target=worker, daemon=True).start()

    def _clear_cards(self) -> None:
        for child in self.cards_frame.winfo_children():
            child.destroy()
        self.canvas.yview_moveto(0.0)

    def _set_report_path(self, html_path: Path, kind: str) -> None:
        self._last_html_path = html_path
        self._last_report_kind = kind
        self.open_rep_btn.config(state="normal")

    def _set_feedback_prompt(self, prompt_text: str) -> None:
        self._latest_feedback_prompt = prompt_text
        self.copy_prompt_btn.config(
            state="normal",
            bg="#059669",
            text=self._feedback_button_text(),
        )
        self.view_prompt_btn.config(state="normal")

    def copy_feedback_prompt(self, custom_text: str | None = None) -> bool:
        """검증 결과를 정리한 피드백 프롬프트를 클립보드에 복사한다 (자기 복사 재검증 루프 차단 포함)."""
        prompt = (custom_text if custom_text is not None else self._latest_feedback_prompt).strip()
        if not prompt:
            return False
        self.tracker.mark_processed(text_digest(prompt))
        try:
            set_clipboard_text(prompt)
        except Exception:
            self.root.clipboard_clear()
            self.root.clipboard_append(prompt)
            self.root.update_idletasks()
        self.tracker.reset_baseline()

        self.copy_prompt_btn.config(text="✓ 복사됨 · ⌘V로 붙여넣기" if sys.platform == "darwin" else "✅ 복사됨! 구현 세션에 붙여넣기(Ctrl+V)", bg="#15803d")
        self.root.after(
            2400,
            lambda: self.copy_prompt_btn.config(text=self._feedback_button_text(), bg="#059669")
            if self._latest_feedback_prompt
            else None,
        )
        return True

    @staticmethod
    def _feedback_button_text() -> str:
        return "피드백 프롬프트 복사" if sys.platform == "darwin" else "📋 구현 세션용 피드백 프롬프트 복사"

    def open_prompt_modal(self) -> None:
        """생성된 피드백 프롬프트를 눈으로 확인하거나 다듬은 뒤 복사할 수 있는 모달 창."""
        if not self._latest_feedback_prompt:
            return
        tk = self.tk
        ui = self.ui
        dlg = tk.Toplevel(self.root)
        dlg.title("📝 구현 세션 전달용 피드백 프롬프트")
        dlg.attributes("-topmost", True)
        dlg.configure(bg="#ffffff")

        left, top, right, bottom = get_work_area()
        mw = min(ui.px(680), max(480, (right - left) - ui.px(60)))
        mh = min(ui.px(560), max(380, (bottom - top) - ui.px(60)))
        mx, my = clamp_window_pos(
            right - self._expanded_width - mw - ui.px(24),
            top + ui.px(90),
            mw,
            mh,
            (left, top, right, bottom),
        )
        dlg.geometry(f"{mw}x{mh}+{mx}+{my}")

        tk.Label(
            dlg,
            text="아래 프롬프트를 그대로 복사해 Claude / 구현 세션에 붙여넣으면 환각·불일치 항목을 바로 수정하게 할 수 있습니다.",
            bg="#ffffff",
            fg="#334155",
            font=ui.f_sm,
            anchor="w",
            justify="left",
            wraplength=mw - ui.px(36),
        ).pack(fill="x", padx=ui.px(14), pady=(ui.px(12), ui.px(6)))

        btn_row = tk.Frame(dlg, bg="#ffffff")
        btn_row.pack(fill="x", side="bottom", padx=ui.px(14), pady=(0, ui.px(12)))

        txt_frame = tk.Frame(dlg, bg="#f8fafc", highlightbackground="#cbd5e1", highlightthickness=max(1, ui.px(1)))
        txt_frame.pack(fill="both", expand=True, padx=ui.px(14), pady=(0, ui.px(10)))
        scroll = self.ttk.Scrollbar(txt_frame, orient="vertical")
        editor = tk.Text(
            txt_frame,
            font=ui.f_mono,
            bg="#f8fafc",
            fg="#0f172a",
            wrap="word",
            bd=0,
            padx=ui.px(10),
            pady=ui.px(10),
            yscrollcommand=scroll.set,
        )
        scroll.config(command=editor.yview)
        editor.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        editor.insert("1.0", self._latest_feedback_prompt)

        def copy_and_close() -> None:
            edited = editor.get("1.0", "end-1c")
            self._latest_feedback_prompt = edited
            self.copy_feedback_prompt(edited)
            dlg.destroy()

        tk.Button(
            btn_row,
            text="📋 이 내용 복사 후 닫기",
            bg="#059669",
            fg="#ffffff",
            bd=0,
            padx=ui.px(14),
            pady=ui.px(6),
            font=ui.f_sm_b,
            cursor="hand2",
            command=copy_and_close,
        ).pack(side="left")
        tk.Button(btn_row, text="닫기", font=ui.f_sm, bd=0, padx=ui.px(12), pady=ui.px(6), command=dlg.destroy).pack(
            side="right"
        )

    def _open_full_report(self) -> None:
        if self._last_html_path and self._last_html_path.exists():
            webbrowser.open(self._last_html_path.as_uri())

    def _render_local_report(self, report: LocalCheckReport, html_path: Path) -> None:
        self._set_report_path(html_path, report.source_mode)
        self._set_feedback_prompt(build_local_feedback_prompt(report))
        counts = report.counts()
        summary = "  ".join(f"{LOCAL_ICON[k]} {LOCAL_LABEL[k]} {v}" for k, v in counts.items() if v) or "인용 없음"
        bad = counts["conflict"] + counts["location_not_found"] + counts["file_not_found"]
        ok = counts["matched"]
        self._pill_badge_text = f"✅{ok} ❌{bad}" if (ok or bad) else "🔎 완료"
        if self._collapsed:
            self._position_pill()

        uncertain = counts["source_unavailable"] + counts["file_uncertain"]
        bg = "#fef2f2" if bad > 0 else ("#fffbeb" if uncertain else "#f0fdf4")
        fg = "#991b1b" if bad > 0 else ("#92400e" if uncertain else "#166534")
        self.status_lbl.config(text=f"{summary}  ({report.elapsed:.2f}초)", bg=bg, fg=fg)

        self._clear_cards()
        for i, it in enumerate(report.items, 1):
            cit = it.citation
            loc_str = f" · {it.loc_res.resolved_label}" if it.loc_res else (f" ({cit.locator.raw})" if cit.locator.raw else "")
            f_path = str(it.file_res.resolved_path) if (it.file_res and it.file_res.resolved_path) else ""
            open_uri = it.actual_open_uri or (it.loc_res.open_uri if it.loc_res else "") or it.source_url or ""
            m_tag = f"{it.routed_model} · {it.confidence:.0%}" if it.routed_model else f"{it.confidence:.0%}"
            self._add_card(
                idx=i,
                verdict_key=it.verdict,
                badge_text=f"{LOCAL_ICON[it.verdict]} {LOCAL_LABEL[it.verdict]}",
                conf_text=m_tag,
                claim=cit.claim,
                file_header=f"{'🌐' if it.source_url else '📄'} {cit.file_ref}{loc_str}" if cit.file_ref else "⬜ 근거 미표기",
                explanation=it.explanation,
                diff_note=it.diff_note,
                reloc_note=f"📍 실제 위치: {it.actual_location}" if it.actual_location else None,
                excerpt=it.excerpt,
                open_uri=open_uri,
                file_path=f_path,
            )

    def _render_local_json(self, data: dict, html_path: Path, source_prefix: str = "[MCP 수신]") -> None:
        self._set_report_path(html_path, data.get("source_mode", "local"))
        self._set_feedback_prompt(build_local_feedback_prompt_from_dict(data))
        items = data.get("items", [])
        counts: dict[str, int] = {}
        for it in items:
            v = it.get("verdict", "uncited")
            counts[v] = counts.get(v, 0) + 1
        summary = "  ".join(f"{LOCAL_ICON.get(k, '?')} {LOCAL_LABEL.get(k, k)} {v}" for k, v in counts.items() if v) or "인용 없음"
        bad = counts.get("conflict", 0) + counts.get("location_not_found", 0) + counts.get("file_not_found", 0)
        self.status_lbl.config(
            text=f"{source_prefix} {summary}",
            bg="#fef2f2" if bad else ("#fffbeb" if counts.get("source_unavailable", 0) or counts.get("file_uncertain", 0) else "#f0fdf4"),
            fg="#991b1b" if bad else "#475569",
        )
        self._clear_cards()
        for i, it in enumerate(items, 1):
            v = it.get("verdict", "uncited")
            cit = it.get("citation", {})
            f_res = it.get("file_res") or {}
            l_res = it.get("loc_res") or {}
            rm = it.get("routed_model")
            c_txt = f"{rm} · {float(it.get('confidence', 0)):.0%}" if rm else f"{float(it.get('confidence', 0)):.0%}"
            self._add_card(
                idx=i,
                verdict_key=v,
                badge_text=f"{LOCAL_ICON.get(v, '?')} {LOCAL_LABEL.get(v, v)}",
                conf_text=c_txt,
                claim=cit.get("claim", ""),
                file_header=(f"📍 {cit.get('input_location')} · " if cit.get('input_location') else "") + f"{'🌐' if it.get('source_url') else '📄'} {cit.get('file_ref', '')} · {l_res.get('resolved_label', '')}".strip(" ·"),
                explanation=it.get("explanation", ""),
                diff_note=it.get("diff_note"),
                reloc_note=f"📍 실제 위치: {it['actual_location']}" if it.get("actual_location") else None,
                excerpt=it.get("excerpt", ""),
                open_uri=it.get("actual_open_uri") or l_res.get("open_uri") or it.get("source_url", ""),
                file_path=f_res.get("resolved_path", ""),
            )

    def _render_web_report(self, report: CheckReport, html_path: Path) -> None:
        self._set_report_path(html_path, "web")
        self._set_feedback_prompt(build_web_feedback_prompt(report))
        counts = report.counts()
        summary = "  ".join(f"{WEB_ICON[k]} {WEB_LABEL[k]} {v}" for k, v in counts.items() if v) or "주장 없음"
        bad = counts["refuted"]
        ok = counts["supported"]
        self._pill_badge_text = f"✅{ok} ❌{bad}" if (ok or bad) else "🔎 완료"
        if self._collapsed:
            self._position_pill()
        self.status_lbl.config(
            text=f"[웹 검증] {summary}  ({report.elapsed:.1f}초)",
            bg="#fef2f2" if bad else "#f0fdf4",
            fg="#991b1b" if bad else "#166534",
        )
        self._clear_cards()
        for i, r in enumerate(report.results, 1):
            v = r.verdict
            first_url = r.evidence.sources[v.used_sources[0] - 1].url if (v.used_sources and r.evidence.sources) else (
                r.evidence.sources[0].url if r.evidence.sources else ""
            )
            src_header = f"🔗 출처 {len(r.evidence.sources)}건"
            m_tag = f"{v.routed_model} · {v.confidence:.0%}" if v.routed_model else f"{v.confidence:.0%}"
            self._add_card(
                idx=i,
                verdict_key=v.verdict,
                badge_text=f"{WEB_ICON[v.verdict]} {WEB_LABEL[v.verdict]}",
                conf_text=m_tag,
                claim=r.claim.claim,
                file_header=src_header,
                explanation=v.explanation,
                diff_note=f"정정: {v.correction}" if v.correction else None,
                reloc_note=None,
                excerpt="\n".join(f"[{n}] {s.title}: {s.quote}" for n, s in enumerate(r.evidence.sources[:3], 1)),
                open_uri=first_url,
                file_path="",
            )

    def _render_web_json(self, data: dict, html_path: Path, source_prefix: str = "[MCP 웹 검증 수신]", append: bool = False) -> None:
        self._set_report_path(html_path, "web")
        self._set_feedback_prompt(build_web_feedback_prompt_from_dict(data))
        results = data.get("results", [])
        self.status_lbl.config(text=f"{source_prefix} 주장 {len(results)}건 검증 완료", bg="#f0fdf4", fg="#166534")
        if not append:
            self._clear_cards()
        offset = len(self.cards_frame.winfo_children())
        for i, r in enumerate(results, offset + 1):
            v = r.get("verdict", {})
            vk = v.get("verdict", "insufficient")
            srcs = r.get("evidence", {}).get("sources", [])
            rm = v.get("routed_model")
            c_txt = f"{rm} · {float(v.get('confidence', 0)):.0%}" if rm else f"{float(v.get('confidence', 0)):.0%}"
            self._add_card(
                idx=i,
                verdict_key=vk,
                badge_text=f"{WEB_ICON.get(vk, '?')} {WEB_LABEL.get(vk, vk)}",
                conf_text=c_txt,
                claim=r.get("claim", {}).get("claim", ""),
                file_header=(f"📍 {r.get('claim', {}).get('input_location')} · " if r.get('claim', {}).get('input_location') else "") + f"🔗 출처 {len(srcs)}건",
                explanation=v.get("explanation", ""),
                diff_note=f"정정: {v['correction']}" if v.get("correction") else None,
                reloc_note=None,
                excerpt="\n".join(f"[{n}] {s.get('title', '')}: {s.get('quote', '')}" for n, s in enumerate(srcs[:3], 1)),
                open_uri=srcs[0]["url"] if srcs else "",
                file_path="",
            )

    def _render_document_json(self, data: dict, html_path: Path) -> None:
        self._clear_cards()
        local, web = data.get("citation_report") or {}, data.get("web_report") or {}
        if local.get("items"):
            self._render_local_json(local, html_path, source_prefix="[문서 인용]")
        if web.get("results"):
            self._render_web_json(web, html_path, source_prefix="[문서 웹 검증]", append=bool(local.get("items")))
        self._set_report_path(html_path, "document")
        self._set_feedback_prompt(build_document_feedback_prompt(data))
        summary, tone = document_summary(data)
        bg, fg = {"error": ("#fef2f2", "#991b1b"), "warning": ("#fffbeb", "#92400e"),
                  "success": ("#f0fdf4", "#166534")}[tone]
        warnings = data.get("warnings") or []
        note = "\n" + warnings[0] if warnings else ""
        coverage = f"본문 {int(data.get('extracted_characters', 0)):,}자 · 웹 분석 {data.get('analyzed_batches', 0)}/{data.get('total_batches', 0)}묶음"
        self.status_lbl.config(text=f"📄 {Path(data.get('source_path', '')).name}\n{summary}\n{coverage}{note}", bg=bg, fg=fg)
        self._pill_badge_text = "⚠️ 문서 확인 필요" if tone != "success" else "📄 문서 검증 완료"
        if self._collapsed:
            self._position_pill()

    def _add_card(
        self,
        idx: int,
        verdict_key: str,
        badge_text: str,
        conf_text: str,
        claim: str,
        file_header: str,
        explanation: str,
        diff_note: str | None,
        reloc_note: str | None,
        excerpt: str,
        open_uri: str,
        file_path: str,
    ) -> None:
        tk = self.tk
        ui = self.ui
        color = CARD_COLORS.get(verdict_key, "#64748b")
        card_wrap = max(240, self._expanded_width - ui.px(64))
        box_wrap = max(220, self._expanded_width - ui.px(82))

        outer = tk.Frame(self.cards_frame, bg="#ffffff", highlightbackground="#e2e8f0", highlightthickness=max(1, ui.px(1)))
        outer.pack(fill="x", pady=(0, ui.px(8)))

        stripe = tk.Frame(outer, bg=color, width=max(4, ui.px(5)))
        stripe.pack(side="left", fill="y")

        inner = tk.Frame(outer, bg="#ffffff", padx=ui.px(11), pady=ui.px(9))
        inner.pack(side="left", fill="both", expand=True)

        top = tk.Frame(inner, bg="#ffffff")
        top.pack(fill="x")
        tk.Label(
            top, text=badge_text, bg=color, fg="#ffffff", font=ui.f_xs_b, padx=ui.px(8), pady=ui.px(2)
        ).pack(side="left")
        tk.Label(top, text=f"확신도 {conf_text}", bg="#ffffff", fg="#64748b", font=ui.f_xs).pack(side="right")

        tk.Label(
            inner,
            text=f"{idx}. {claim}",
            bg="#ffffff",
            fg="#0f172a",
            font=ui.f_md_b,
            anchor="w",
            justify="left",
            wraplength=card_wrap,
        ).pack(fill="x", pady=(ui.px(6), ui.px(3)))

        if file_header:
            tk.Label(
                inner,
                text=file_header,
                bg="#ffffff",
                fg="#2563eb",
                font=ui.f_xs_b,
                anchor="w",
                justify="left",
                wraplength=card_wrap,
            ).pack(fill="x")

        tk.Label(
            inner,
            text=explanation,
            bg="#ffffff",
            fg="#334155",
            font=ui.f_sm,
            anchor="w",
            justify="left",
            wraplength=card_wrap,
        ).pack(fill="x", pady=(ui.px(4), ui.px(3)))

        if diff_note:
            tk.Label(
                inner,
                text=f"⚖️ {diff_note}",
                bg="#fef2f2",
                fg="#991b1b",
                font=ui.f_sm_b,
                padx=ui.px(8),
                pady=ui.px(5),
                anchor="w",
                justify="left",
                wraplength=box_wrap,
            ).pack(fill="x", pady=(ui.px(3), ui.px(3)))

        if reloc_note:
            tk.Label(
                inner,
                text=reloc_note,
                bg="#fffbeb",
                fg="#9a3412",
                font=ui.f_sm_b,
                padx=ui.px(8),
                pady=ui.px(4),
                anchor="w",
                justify="left",
                wraplength=box_wrap,
            ).pack(fill="x", pady=(ui.px(2), ui.px(3)))

        # 열기 / 원문 토글 버튼 행
        btn_row = tk.Frame(inner, bg="#ffffff")
        btn_row.pack(fill="x", pady=(ui.px(5), 0))
        b_cfg = {"bd": 0, "padx": ui.px(8), "pady": ui.px(3), "font": ui.f_xs_b, "cursor": "hand2"}

        if open_uri:
            tk.Button(
                btn_row,
                text="📄 해당 위치 열기",
                bg="#eff6ff",
                fg="#1d4ed8",
                command=lambda u=open_uri: _open_uri_or_path(u),
                **b_cfg,
            ).pack(side="left", padx=(0, ui.px(5)))

        if file_path and Path(file_path).exists():
            tk.Button(
                btn_row,
                text="📂 폴더에서 보기",
                bg="#f1f5f9",
                fg="#334155",
                command=lambda p=file_path: _reveal_in_explorer(p),
                **b_cfg,
            ).pack(side="left", padx=(0, ui.px(5)))

        if excerpt.strip():
            ex_frame = tk.Frame(
                inner,
                bg="#f8fafc",
                padx=ui.px(8),
                pady=ui.px(6),
                highlightbackground="#e2e8f0",
                highlightthickness=max(1, ui.px(1)),
            )
            ex_lbl = tk.Label(
                ex_frame,
                text=excerpt.strip()[:450],
                bg="#f8fafc",
                fg="#475569",
                font=ui.f_mono,
                anchor="w",
                justify="left",
                wraplength=box_wrap,
            )
            ex_lbl.pack(fill="x")
            shown = [False]

            def toggle_ex() -> None:
                if shown[0]:
                    ex_frame.pack_forget()
                    tbtn.config(text="원문 발췌 ▾")
                    shown[0] = False
                else:
                    ex_frame.pack(fill="x", pady=(ui.px(6), 0))
                    tbtn.config(text="원문 닫기 ▴")
                    shown[0] = True

            tbtn = tk.Button(btn_row, text="원문 발췌 ▾", bg="#f1f5f9", fg="#475569", command=toggle_ex, **b_cfg)
            tbtn.pack(side="right")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None
        try:
            hb = heartbeat_file_path(self.settings.report_dir)
            if hb.exists():
                hb.unlink()
        except OSError:
            pass
        for attr in ("watch_var", "auto_expand_var", "mode_var", "opacity_var", "document_mode_var"):
            if hasattr(self, attr):
                delattr(self, attr)
        # Release PhotoImages on the Tk thread. A bound permission callback
        # otherwise keeps the closed app in a cycle until a worker triggers GC.
        self._button_icons.clear()
        self.permissions.prompt_fn = lambda *_: PromptDecision(approved_folders=[], scope="deny")
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def run_overlay(settings: Settings, mock: bool = False) -> None:
    app = OverlayApp(settings=settings, mock=mock)
    app.run()
