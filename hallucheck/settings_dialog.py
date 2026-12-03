"""GUI 설정창: OpenAI · Gemini API 키 연결 테스트, 검증 모델(동적 라우팅/고정), 화면 배율 설정.

오버레이 상단 [⚙️ 설정] 버튼이나 CLI `python -m hallucheck --settings` 로 실행할 수 있으며,
4K/QHD/FHD 모니터 해상도와 DPI에 맞춰 글자·위젯 크기를 자동 조절하고,
저장 즉시 `.env` 파일과 현재 실행 중인 프로세스(오버레이 포함)에 반영된다.
"""
from __future__ import annotations

import queue
import sys
import threading
from pathlib import Path
from typing import Any, Callable
from .ui_widgets import compatible_widgets

from .config import (
    DEFAULT_ENV_PATH,
    Settings,
    get_gemini_api_key,
    get_openai_api_key,
    load_dotenv,
    save_env_values,
)
from .llm_client import (
    ALL_PRESET_MODELS,
    PRESET_GEMINI_MODELS,
    PRESET_OPENAI_MODELS,
    fetch_available_models,
)
from .ui_scale import (
    UI_ZOOM_CHOICES,
    UIScale,
    clamp_window_pos,
    enable_high_dpi,
    get_work_area,
)

EFFORT_CHOICES = ["none", "low", "medium", "high"]
SEARCH_PROVIDERS = [
    ("openai", "OpenAI Web Search (OPENAI_API_KEY)"),
    ("gemini", "Google 검색 그라운딩 (GEMINI_API_KEY)"),
]


def _zoom_label_for_code(code: str) -> str:
    c = (code or "auto").strip().lower()
    for k, lbl in UI_ZOOM_CHOICES:
        if k == c:
            return lbl
    return UI_ZOOM_CHOICES[0][1]


def _zoom_code_for_label(label: str) -> str:
    for k, lbl in UI_ZOOM_CHOICES:
        if lbl == label:
            return k
    return "auto"


class SettingsDialog:
    """OpenAI / Gemini API 키 입력·검증, 단계별 모델 구성 및 UI 배율 설정 창."""

    def __init__(
        self,
        parent: Any = None,
        env_path: Path = DEFAULT_ENV_PATH,
        on_saved: Callable[[Settings], None] | None = None,
    ):
        import tkinter as tk
        from tkinter import messagebox, ttk

        self.tk = tk
        self.ttk = ttk
        self.messagebox = messagebox
        self.env_path = env_path
        self.on_saved = on_saved
        self._owns_root = parent is None
        self._ui_queue: queue.Queue[Callable[[], None]] = queue.Queue()

        load_dotenv(env_path)
        cur = Settings.from_env(env_path)

        if self._owns_root:
            enable_high_dpi()
            self.win = tk.Tk()
        else:
            self.win = tk.Toplevel(parent)
            self.win.transient(parent)
            self.win.grab_set()

        self.ui = UIScale.from_root(self.win, ui_zoom=cur.ui_scale)
        self.ui.apply_global_styles(self.win, ttk)
        self.tk = compatible_widgets(tk, self.win)

        self.win.title("⚙️ hallucheck — API 키 · 검증 모델 · 화면 크기 설정")
        self.win.attributes("-topmost", True)
        self.win.configure(bg="#f8fafc")
        self.win.resizable(True, True)

        self._model_pool: list[str] = list(ALL_PRESET_MODELS)
        for m in (
            cur.luna_model,
            cur.terra_model,
            cur.sol_model,
            cur.judge_model,
            cur.extract_model,
            cur.search_model,
            cur.gemini_model,
        ):
            if m and m not in self._model_pool:
                self._model_pool.append(m)

        # 바인딩 변수
        self.openai_key_var = tk.StringVar(master=self.win, value=get_openai_api_key())
        self.gemini_key_var = tk.StringVar(master=self.win, value=get_gemini_api_key())
        self.dynamic_var = tk.BooleanVar(master=self.win, value=cur.dynamic_routing)
        self.luna_var = tk.StringVar(master=self.win, value=cur.luna_model)
        self.terra_var = tk.StringVar(master=self.win, value=cur.terra_model)
        self.sol_var = tk.StringVar(master=self.win, value=cur.sol_model)
        self.judge_var = tk.StringVar(master=self.win, value=cur.judge_model)
        self.search_prov_var = tk.StringVar(
            master=self.win,
            value=SEARCH_PROVIDERS[1][1] if cur.search_provider == "gemini" else SEARCH_PROVIDERS[0][1],
        )
        self.search_model_var = tk.StringVar(
            master=self.win,
            value=cur.gemini_model if cur.search_provider == "gemini" else cur.search_model,
        )
        self.effort_var = tk.StringVar(
            master=self.win,
            value=cur.reasoning_effort if cur.reasoning_effort in EFFORT_CHOICES else "low",
        )
        self.ui_zoom_var = tk.StringVar(master=self.win, value=_zoom_label_for_code(cur.ui_scale))

        self._combos: list[Any] = []
        self._closed = False
        self._build_ui()
        self._fit_and_center_window()
        self._after_id: str | None = self.win.after(120, self._poll_queue)
        self.win.protocol("WM_DELETE_WINDOW", self.close)

    def _fit_and_center_window(self) -> None:
        ui = self.ui
        self.win.update_idletasks()
        left, top, right, bottom = get_work_area()
        work_w = max(640, right - left)
        work_h = max(480, bottom - top)
        req_w = self.win.winfo_reqwidth() + ui.px(24)
        req_h = self.win.winfo_reqheight() + ui.px(16)
        w = min(max(ui.px(660), req_w), work_w - ui.px(32))
        # Mac geometry height is the content height; its native titlebar also
        # occupies the visible work area (unlike the frameless overlay).
        decoration_h = 32 if sys.platform == "darwin" else 0
        h = min(max(ui.px(650), req_h), work_h - ui.px(32) - decoration_h)
        x, y = clamp_window_pos(
            left + (work_w - w) // 2,
            top + (work_h - h - decoration_h) // 3,
            w,
            h + decoration_h,
            (left, top, right, bottom),
        )
        self.win.minsize(min(w, ui.px(560)), min(h, ui.px(520)))
        self.win.geometry(f"{w}x{h}+{x}+{y}")

    def _build_ui(self) -> None:
        tk = self.tk
        ttk = self.ttk
        ui = self.ui

        # 상단 타이틀 헤더
        head = tk.Frame(self.win, bg="#0f172a", padx=ui.px(16), pady=ui.px(11))
        head.pack(fill="x", side="top")
        tk.Label(
            head,
            text="⚙️ API 키 · 검증 모델 · 화면 크기 설정",
            bg="#0f172a",
            fg="#f8fafc",
            font=ui.f_lg_b,
        ).pack(side="left")
        tk.Label(
            head,
            text=f"해상도 {ui.screen_w}×{ui.screen_h} ({ui.scale:.2f}x)",
            bg="#0f172a",
            fg="#94a3b8",
            font=ui.f_xs,
        ).pack(side="bottom" if sys.platform == "darwin" else "right")

        # 하단 저장 / 닫기 / Claude 연동 버튼 (먼저 pack하여 작은 해상도에서도 항상 노출 보장)
        foot = tk.Frame(self.win, bg="#f8fafc", padx=ui.px(16), pady=ui.px(10))
        foot.pack(fill="x", side="bottom")

        tk.Button(
            foot,
            text="🤖 Claude 앱 연동",
            bd=0,
            bg="#ede9fe",
            fg="#5b21b6",
            font=ui.f_xs_b,
            padx=ui.px(10),
            pady=ui.px(6),
            cursor="hand2",
            command=self._install_claude_from_gui,
        ).pack(side="left", padx=(0, ui.px(8)))

        self.save_status_lbl = tk.Label(
            foot,
            text="저장 시 재시작 없이 즉시 적용됩니다",
            bg="#f8fafc",
            fg="#64748b",
            font=ui.f_xs,
        )
        self.save_status_lbl.pack(side="left")

        tk.Button(
            foot,
            text="취소",
            bd=0,
            bg="#e2e8f0",
            fg="#334155",
            font=ui.f_sm,
            padx=ui.px(14),
            pady=ui.px(6),
            cursor="hand2",
            command=self.close,
        ).pack(side="right")
        tk.Button(
            foot,
            text="💾 저장 및 즉시 적용",
            bd=0,
            bg="#2563eb",
            fg="#ffffff",
            font=ui.f_sm_b,
            padx=ui.px(16),
            pady=ui.px(6),
            cursor="hand2",
            command=self.save_and_close,
        ).pack(side="right", padx=(0, ui.px(8)))

        # 본문 영역
        body = tk.Frame(self.win, bg="#f8fafc", padx=ui.px(16), pady=ui.px(10))
        if sys.platform == "darwin":
            # Keep Save/Cancel visible while the form scrolls on MacBook screens.
            viewport = tk.Frame(self.win, bg="#f8fafc")
            viewport.pack(fill="both", expand=True)
            canvas = tk.Canvas(viewport, bg="#f8fafc", highlightthickness=0)
            scroll = ttk.Scrollbar(viewport, orient="vertical", command=canvas.yview)
            scroll.pack(side="right", fill="y")
            canvas.pack(side="left", fill="both", expand=True)
            body.destroy()
            body = tk.Frame(canvas, bg="#f8fafc", padx=ui.px(16), pady=ui.px(10))
            window = canvas.create_window((0, 0), window=body, anchor="nw")
            canvas.configure(yscrollcommand=scroll.set)
            body.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
            canvas.bind("<Configure>", lambda e: canvas.itemconfigure(window, width=e.width))
            def scroll_form(event):
                canvas.yview_scroll(-int(event.delta), "units")
            # Toplevel binding also receives events from its form descendants.
            self.win.bind("<MouseWheel>", scroll_form, add="+")
            self.form_canvas = canvas
        else:
            body.pack(fill="both", expand=True)

        # ── 섹션 1: API 키 설정 ──
        key_card = tk.LabelFrame(
            body,
            text=" 🔑 API 키 연결 (OpenAI / Google Gemini — 하나만 넣어도 동작, 둘 다 넣으면 혼합 가능) ",
            bg="#ffffff",
            fg="#1e293b",
            font=ui.f_sm_b,
            padx=ui.px(12),
            pady=ui.px(10),
        )
        key_card.pack(fill="x", pady=(0, ui.px(10)))

        self.openai_status_lbl = self._build_key_row(
            parent=key_card,
            label_text="OpenAI API Key:",
            var=self.openai_key_var,
            provider="openai",
        )
        self.gemini_status_lbl = self._build_key_row(
            parent=key_card,
            label_text="Gemini API Key:",
            var=self.gemini_key_var,
            provider="gemini",
        )

        # ── 섹션 2: 원클릭 추천 프리셋 ──
        preset_card = tk.LabelFrame(
            body,
            text=" ⚡ 원클릭 추천 프리셋 ",
            bg="#ffffff",
            fg="#1e293b",
            font=ui.f_sm_b,
            padx=ui.px(12),
            pady=ui.px(8),
        )
        preset_card.pack(fill="x", pady=(0, ui.px(10)))

        p_row = tk.Frame(preset_card, bg="#ffffff")
        p_row.pack(fill="x")
        pbtn = {"bd": 0, "padx": ui.px(10), "pady": ui.px(6), "font": ui.f_xs_b, "cursor": "hand2"}
        preset_pack = {"fill": "x", "pady": (0, ui.px(5))} if sys.platform == "darwin" else {"side": "left", "padx": (0, ui.px(6))}
        tk.Button(
            p_row,
            text="🤖 OpenAI GPT-6 믹스 (Luna·Terra·Sol)",
            bg="#dbeafe",
            fg="#1e40af",
            command=self.apply_preset_openai,
            **pbtn,
        ).pack(**preset_pack)
        tk.Button(
            p_row,
            text="✨ Gemini 단독 믹스 (Flash·Pro)",
            bg="#fae8ff",
            fg="#6b21a8",
            command=self.apply_preset_gemini,
            **pbtn,
        ).pack(**preset_pack)
        tk.Button(
            p_row,
            text="🔀 하이브리드 (Gemini 검색 + GPT-6 판정)",
            bg="#dcfce7",
            fg="#166534",
            command=self.apply_preset_hybrid,
            **pbtn,
        ).pack(**preset_pack)

        # ── 섹션 3: 단계별 모델 세부 설정 & 화면 글자 크기 배율 ──
        model_card = tk.LabelFrame(
            body,
            text=" 🧭 단계별 검증 모델 및 화면 표시 설정 ",
            bg="#ffffff",
            fg="#1e293b",
            font=ui.f_sm_b,
            padx=ui.px(12),
            pady=ui.px(10),
        )
        model_card.pack(fill="x", pady=(0, ui.px(6)))

        tk.Checkbutton(
            model_card,
            text="난이도에 따라 경량·표준·고난도 모델 자동 선택" if sys.platform == "darwin" else "동적 모델 라우팅 사용 (표준/라우터 모델이 난이도를 보고 경량·표준·고난도 모델을 자동 선택)",
            variable=self.dynamic_var,
            command=self._sync_dynamic_state,
            bg="#ffffff",
            fg="#0f172a",
            font=ui.f_xs_b,
            anchor="w",
        ).pack(fill="x", pady=(0, ui.px(8)))

        grid = tk.Frame(model_card, bg="#ffffff")
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)

        self.luna_combo = self._add_model_row(grid, 0, "경량 · 주장 분해 티어 (Luna/Lite):", self.luna_var)
        self.terra_combo = self._add_model_row(grid, 1, "표준 문서 · 라우터 티어 (Terra/Flash):", self.terra_var)
        self.sol_combo = self._add_model_row(grid, 2, "고난도 코드·대용량 문서 (Sol/Pro):", self.sol_var)
        self.judge_combo = self._add_model_row(grid, 3, "고정 판정 모델 (라우팅 꺼짐 시):", self.judge_var)

        tk.Label(grid, text="웹 검색 제공자:", bg="#ffffff", fg="#334155", font=ui.f_sm, anchor="w").grid(
            row=4, column=0, sticky="w", pady=ui.px(4), padx=(0, ui.px(10))
        )
        prov_combo = ttk.Combobox(
            grid,
            textvariable=self.search_prov_var,
            values=[lbl for _, lbl in SEARCH_PROVIDERS],
            state="readonly",
            font=ui.f_sm,
        )
        prov_combo.grid(row=4, column=1, sticky="ew", pady=ui.px(4))
        prov_combo.bind("<<ComboboxSelected>>", self._on_search_provider_changed)

        self.search_combo = self._add_model_row(grid, 5, "웹 검색용 모델:", self.search_model_var)

        tk.Label(grid, text="추론 강도 (OpenAI Reasoning):", bg="#ffffff", fg="#334155", font=ui.f_sm, anchor="w").grid(
            row=6, column=0, sticky="w", pady=ui.px(4), padx=(0, ui.px(10))
        )
        effort_combo = ttk.Combobox(
            grid,
            textvariable=self.effort_var,
            values=EFFORT_CHOICES,
            state="readonly",
            font=ui.f_sm,
        )
        effort_combo.grid(row=6, column=1, sticky="ew", pady=ui.px(4))

        tk.Label(grid, text="🖥️ 화면 글자·창 크기 배율:", bg="#ffffff", fg="#0f172a", font=ui.f_sm_b, anchor="w").grid(
            row=7, column=0, sticky="w", pady=ui.px(4), padx=(0, ui.px(10))
        )
        zoom_combo = ttk.Combobox(
            grid,
            textvariable=self.ui_zoom_var,
            values=[lbl for _, lbl in UI_ZOOM_CHOICES],
            state="readonly",
            font=ui.f_sm,
        )
        zoom_combo.grid(row=7, column=1, sticky="ew", pady=ui.px(4))

        self._sync_dynamic_state()

    def _build_key_row(self, parent: Any, label_text: str, var: Any, provider: str) -> Any:
        tk = self.tk
        ui = self.ui
        wrap = tk.Frame(parent, bg="#ffffff")
        wrap.pack(fill="x", pady=(0, ui.px(6)))

        top = tk.Frame(wrap, bg="#ffffff")
        top.pack(fill="x")
        tk.Label(top, text=label_text, width=15, anchor="w", bg="#ffffff", fg="#0f172a", font=ui.f_sm_b).pack(
            side="left"
        )
        entry = tk.Entry(top, textvariable=var, show="•", font=ui.f_mono, bg="#f8fafc", relief="solid", bd=1)
        entry.pack(side="left", fill="x", expand=True, padx=(0, ui.px(6)), ipady=ui.px(3))

        shown = [False]

        def toggle_show() -> None:
            shown[0] = not shown[0]
            entry.config(show="" if shown[0] else "•")
            show_btn.config(text="숨김" if shown[0] else "보기")

        show_btn = tk.Button(
            top,
            text="보기",
            bd=0,
            bg="#f1f5f9",
            fg="#334155",
            padx=ui.px(8),
            pady=ui.px(3),
            font=ui.f_xs,
            cursor="hand2",
            command=toggle_show,
        )
        show_btn.pack(side="left", padx=(0, ui.px(4)))

        test_btn = tk.Button(
            top,
            text="🔌 연결 확인 & 모델 불러오기",
            bd=0,
            bg="#eff6ff",
            fg="#1d4ed8",
            padx=ui.px(9),
            pady=ui.px(3),
            font=ui.f_xs_b,
            cursor="hand2",
            command=lambda: self._test_and_fetch_models(provider, var.get(), status_lbl, test_btn),
        )
        test_btn.pack(side="left")

        init_txt = "현재 키 입력됨" if var.get().strip() else "미설정"
        init_fg = "#166534" if var.get().strip() else "#94a3b8"
        status_lbl = tk.Label(wrap, text=init_txt, bg="#ffffff", fg=init_fg, font=ui.f_xs, anchor="w")
        status_lbl.pack(fill="x", padx=(ui.px(120), 0), pady=(ui.px(2), 0))
        return status_lbl

    def _add_model_row(self, grid: Any, row_idx: int, label_text: str, var: Any) -> Any:
        ui = self.ui
        self.tk.Label(grid, text=label_text, bg="#ffffff", fg="#334155", font=ui.f_sm, anchor="w").grid(
            row=row_idx, column=0, sticky="w", pady=ui.px(4), padx=(0, ui.px(10))
        )
        combo = self.ttk.Combobox(grid, textvariable=var, values=self._model_pool, font=ui.f_mono)
        combo.grid(row=row_idx, column=1, sticky="ew", pady=ui.px(4))
        self._combos.append(combo)
        return combo

    def _refresh_combo_values(self) -> None:
        for cb in self._combos:
            cb.configure(values=self._model_pool)

    def _sync_dynamic_state(self) -> None:
        if self.dynamic_var.get():
            self.terra_combo.configure(state="normal")
            self.sol_combo.configure(state="normal")
            self.judge_combo.configure(state="disabled")
        else:
            self.terra_combo.configure(state="disabled")
            self.sol_combo.configure(state="disabled")
            self.judge_combo.configure(state="normal")

    def _selected_search_provider_code(self) -> str:
        cur = self.search_prov_var.get()
        return "gemini" if "gemini" in cur.lower() or "google" in cur.lower() else "openai"

    def _on_search_provider_changed(self, _event: Any = None) -> None:
        prov = self._selected_search_provider_code()
        cur_m = self.search_model_var.get().strip().lower()
        if prov == "gemini" and not cur_m.startswith("gemini"):
            self.search_model_var.set("gemini-2.5-flash")
        elif prov == "openai" and cur_m.startswith("gemini"):
            self.search_model_var.set("gpt-6-luna")

    # ──────────────────────────── 프리셋 적용 ────────────────────────────

    def apply_preset_openai(self) -> None:
        self.dynamic_var.set(True)
        self.luna_var.set("gpt-6-luna")
        self.terra_var.set("gpt-6.1-terra")
        self.sol_var.set("gpt-6.1-sol")
        self.judge_var.set("gpt-6.1-terra")
        self.search_prov_var.set(SEARCH_PROVIDERS[0][1])
        self.search_model_var.set("gpt-6-luna")
        self._sync_dynamic_state()

    def apply_preset_gemini(self) -> None:
        self.dynamic_var.set(True)
        self.luna_var.set("gemini-2.5-flash-lite")
        self.terra_var.set("gemini-2.5-flash")
        self.sol_var.set("gemini-2.5-pro")
        self.judge_var.set("gemini-2.5-flash")
        self.search_prov_var.set(SEARCH_PROVIDERS[1][1])
        self.search_model_var.set("gemini-2.5-flash")
        self._sync_dynamic_state()

    def apply_preset_hybrid(self) -> None:
        self.dynamic_var.set(True)
        self.luna_var.set("gpt-6-luna")
        self.terra_var.set("gpt-6.1-terra")
        self.sol_var.set("gpt-6.1-sol")
        self.judge_var.set("gpt-6.1-terra")
        self.search_prov_var.set(SEARCH_PROVIDERS[1][1])
        self.search_model_var.set("gemini-2.5-flash")
        self._sync_dynamic_state()

    # ──────────────────────────── API 연결 확인 · 모델 목록 조회 ────────────────────────────

    def _test_and_fetch_models(self, provider: str, key: str, status_lbl: Any, btn: Any) -> None:
        clean_key = key.strip()
        if not clean_key:
            status_lbl.config(text="⚠️ 먼저 API 키를 입력해 주세요.", fg="#dc2626")
            return
        btn.config(state="disabled")
        status_lbl.config(text="⏳ 서버에 연결하여 모델 목록을 조회하는 중...", fg="#2563eb")

        def worker() -> None:
            try:
                models = fetch_available_models(provider, clean_key)

                def on_ok() -> None:
                    btn.config(state="normal")
                    merged = list(PRESET_OPENAI_MODELS + PRESET_GEMINI_MODELS)
                    for m in models:
                        if m not in merged:
                            merged.append(m)
                    self._model_pool = merged
                    self._refresh_combo_values()
                    preview = ", ".join(models[:3]) + ("..." if len(models) > 3 else "")
                    status_lbl.config(text=f"✅ 연결 성공! 사용 가능 모델 {len(models)}개 확인됨 ({preview})", fg="#15803d")

                self._ui_queue.put(on_ok)
            except Exception as e:
                err_msg = str(e)

                def on_err() -> None:
                    btn.config(state="normal")
                    status_lbl.config(text=f"❌ 연결 실패: {err_msg[:85]}", fg="#dc2626")

                self._ui_queue.put(on_err)

        threading.Thread(target=worker, daemon=True).start()

    def _poll_queue(self) -> None:
        while True:
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:
                pass
        if not self._closed:
            self._after_id = self.win.after(120, self._poll_queue)

    # ──────────────────────────── 저장 및 종료 ────────────────────────────

    def save_settings(self) -> Settings:
        prov = self._selected_search_provider_code()
        luna = self.luna_var.get().strip() or "gpt-6-luna"
        terra = self.terra_var.get().strip() or "gpt-6.1-terra"
        sol = self.sol_var.get().strip() or "gpt-6.1-sol"
        judge = self.judge_var.get().strip() or terra
        s_model = self.search_model_var.get().strip() or ("gemini-2.5-flash" if prov == "gemini" else luna)
        ui_zoom_code = _zoom_code_for_label(self.ui_zoom_var.get())

        updates = {
            "OPENAI_API_KEY": self.openai_key_var.get().strip(),
            "GEMINI_API_KEY": self.gemini_key_var.get().strip(),
            "HC_DYNAMIC_ROUTING": "true" if self.dynamic_var.get() else "false",
            "HC_LUNA_MODEL": luna,
            "HC_TERRA_MODEL": terra,
            "HC_SOL_MODEL": sol,
            "HC_EXTRACT_MODEL": luna,
            "HC_JUDGE_MODEL": judge,
            "HC_SEARCH_PROVIDER": prov,
            "HC_REASONING_EFFORT": self.effort_var.get().strip() or "low",
            "HC_UI_SCALE": ui_zoom_code,
        }
        if prov == "gemini":
            updates["HC_GEMINI_MODEL"] = s_model
        else:
            updates["HC_SEARCH_MODEL"] = s_model

        save_env_values(updates, self.env_path)
        new_settings = Settings.from_env(self.env_path)
        if self.on_saved:
            self.on_saved(new_settings)
        return new_settings

    def _install_claude_from_gui(self) -> None:
        from .claude_setup import install_claude_desktop_config

        try:
            updated = install_claude_desktop_config()
            self.save_status_lbl.config(
                text=f"✅ Claude 설정 {len(updated)}곳 등록 완료! (Claude 재시작 시 적용)",
                fg="#15803d",
            )
        except Exception as e:
            self.save_status_lbl.config(text=f"❌ Claude 등록 실패: {str(e)[:50]}", fg="#dc2626")

    def save_and_close(self) -> None:
        self.save_settings()
        self.close()

    def close(self) -> None:
        self._closed = True
        if self._after_id is not None:
            try:
                self.win.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None
        for attr in (
            "openai_key_var",
            "gemini_key_var",
            "dynamic_var",
            "luna_var",
            "terra_var",
            "sol_var",
            "judge_var",
            "search_prov_var",
            "search_model_var",
            "effort_var",
            "ui_zoom_var",
        ):
            if hasattr(self, attr):
                delattr(self, attr)
        self.win.destroy()

    def run(self) -> None:
        if self._owns_root:
            self.win.mainloop()
