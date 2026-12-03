"""해상도(FHD / QHD / UWQHD / 4K / 5K) 및 Windows DPI 배율 감지 기반 UI 스케일링 유틸리티.

4K(3840x2160) 등 고해상도 모니터에서 글자와 사이드바 폭이 작아지는 현상을 방지하기 위해:
1. Per-Monitor DPI Awareness V2 활성화 후 실제 물리 해상도(screen_w, screen_h)와 DPI를 측정한다.
2. 해상도 비율과 OS DPI 배율 중 더 읽기 편한 기준을 택해 유효 픽셀 배율(scale)을 산출한다.
3. Tkinter 음수 폰트 크기(-px)로 모든 한글/코드 텍스트의 실제 픽셀 높이를 일관되게 보장한다.
4. 접힌 플로팅 알약(pill) 버튼의 사용자 드래그 위치 등 UI 상태를 `.ui_state.json`에 보존한다.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SPI_GETWORKAREA = 0x0030

UI_ZOOM_CHOICES: list[tuple[str, str]] = [
    ("auto", "자동 (해상도·DPI 맞춤 — 권장)"),
    ("0.9", "약간 작게 (90%)"),
    ("1.0", "기본 크기 (100%)"),
    ("1.15", "약간 크게 (115%)"),
    ("1.3", "크게 (130%)"),
    ("1.5", "매우 크게 (150%)"),
]


def enable_high_dpi() -> None:
    """Windows Per-Monitor DPI Awareness V2 활성화 (선명한 폰트 렌더링 보장)."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def get_work_area(root: Any = None) -> tuple[int, int, int, int]:
    """주 모니터의 작업표시줄을 제외한 영역 (left, top, right, bottom) 픽셀 좌표 반환."""
    if sys.platform == "darwin":
        try:
            from AppKit import NSScreen
            screen = NSScreen.screens()[0]  # Tk's primary screen, in logical points
            frame, visible = screen.frame(), screen.visibleFrame()
            left = round(visible.origin.x - frame.origin.x)
            top = round(frame.size.height - (visible.origin.y - frame.origin.y + visible.size.height))
            return left, top, left + round(visible.size.width), top + round(visible.size.height)
        except (ImportError, IndexError, AttributeError):
            pass
    if sys.platform != "win32":
        import tkinter as tk
        root = root if root is not None else tk._default_root
        if root is not None:
            return (0, 0, int(root.winfo_screenwidth()), int(root.winfo_screenheight()))
        return 0, 0, 1920, 1080
    rect = wt.RECT()
    try:
        if ctypes.windll.user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
            return rect.left, rect.top, rect.right, rect.bottom
    except Exception:
        pass
    return 0, 0, 1920, 1040


def parse_ui_zoom(raw: str | float | None) -> float:
    """사용자 추가 배율('auto' -> 1.0, '1.15' -> 1.15 등)을 안전하게 파싱한다."""
    if raw is None:
        return 1.0
    if isinstance(raw, (int, float)):
        return max(0.7, min(2.0, float(raw)))
    s = str(raw).strip().lower().rstrip("%")
    if not s or s == "auto":
        return 1.0
    try:
        val = float(s)
        if val > 10:  # 예: "115" 또는 "115%"로 입력된 경우
            val = val / 100.0
        return max(0.7, min(2.0, val))
    except ValueError:
        return 1.0


def compute_auto_scale(
    screen_w: int,
    screen_h: int,
    dpi: float = 96.0,
    ui_zoom: str | float = "auto",
) -> float:
    """모니터 물리 해상도와 OS DPI를 종합해 읽기 편한 유효 픽셀 스케일 배율을 계산한다.

    기준(1.0x): 1920x1080 @ 96 DPI (본문 약 14px, 제목 약 16~17px, 사이드바 폭 약 465px)
    - QHD (2560x1440 / 3440x1440): 최소 ~1.30x (본문 ~18px, 사이드바 ~605px)
    - 4K UHD (3840x2160, DPI 100~150%): 최소 ~1.88x (본문 ~26px, 사이드바 ~874px)
    - 4K UHD @ 200% DPI: 2.00x (본문 ~28px, 사이드바 ~930px)
    """
    dpi_scale = max(0.85, float(dpi) / 96.0)
    # 울트라와이드(3440x1440 등)에서 가로 폭만으로 과도하게 커지지 않도록 가로·세로 비율 중 작은 쪽 기준
    eff_res_ratio = min(max(1, screen_w) / 1920.0, max(1, screen_h) / 1080.0)
    if eff_res_ratio > 1.0:
        res_comfort = 1.0 + (eff_res_ratio - 1.0) * 0.88
    else:
        res_comfort = max(0.92, eff_res_ratio)

    base_scale = max(dpi_scale, res_comfort)
    zoom = parse_ui_zoom(ui_zoom)
    return round(max(0.85, min(3.2, base_scale * zoom)), 3)


@dataclass(frozen=True)
class UIScale:
    """Tkinter 위젯용 해상도 적응형 치수·폰트 계산기."""

    scale: float
    screen_w: int
    screen_h: int
    dpi: float

    @classmethod
    def from_root(cls, root: Any, ui_zoom: str | float = "auto") -> "UIScale":
        try:
            sw = int(root.winfo_screenwidth())
            sh = int(root.winfo_screenheight())
        except Exception:
            left, top, right, bottom = get_work_area()
            sw, sh = max(1280, right - left), max(720, bottom - top)
        try:
            dpi = float(root.winfo_fpixels("1i"))
        except Exception:
            dpi = 96.0
        # Aqua/Tk already uses logical points; Retina backing pixels must not
        # trigger Windows' physical-resolution comfort scaling a second time.
        s = parse_ui_zoom(ui_zoom) if sys.platform == "darwin" else compute_auto_scale(sw, sh, dpi=dpi, ui_zoom=ui_zoom)
        return cls(scale=s, screen_w=sw, screen_h=sh, dpi=dpi)

    def px(self, base_px: float) -> int:
        return max(1, int(round(base_px * self.scale)))

    def font(self, base_px: float, bold: bool = False, mono: bool = False) -> tuple[Any, ...]:
        """Tkinter 음수 폰트 크기(-픽셀)를 사용해 OS/Tk 내부 스케일 편차 없이 정확한 픽셀 높이로 렌더링."""
        if sys.platform == "darwin":
            family = "Menlo" if mono else "Apple SD Gothic Neo"
        elif sys.platform == "win32":
            family = "Consolas" if mono else "Malgun Gothic"
        else:
            family = "DejaVu Sans Mono" if mono else "Noto Sans CJK KR"
        px_h = -self.px(base_px)
        return (family, px_h, "bold") if bold else (family, px_h)

    @property
    def f_xs(self) -> tuple[Any, ...]:
        return self.font(12.5)

    @property
    def f_xs_b(self) -> tuple[Any, ...]:
        return self.font(12.5, bold=True)

    @property
    def f_sm(self) -> tuple[Any, ...]:
        return self.font(14.0)

    @property
    def f_sm_b(self) -> tuple[Any, ...]:
        return self.font(14.0, bold=True)

    @property
    def f_md(self) -> tuple[Any, ...]:
        return self.font(15.5)

    @property
    def f_md_b(self) -> tuple[Any, ...]:
        return self.font(15.5, bold=True)

    @property
    def f_lg_b(self) -> tuple[Any, ...]:
        return self.font(17.0, bold=True)

    @property
    def f_mono(self) -> tuple[Any, ...]:
        return self.font(13.0, mono=True)

    def sidebar_width(self, work_w: int) -> int:
        if sys.platform == "darwin":
            return min(self.px(440), max(1, work_w - self.px(12)))
        target = self.px(468)
        return max(390, min(target, int(work_w * 0.36)))

    def apply_global_styles(self, root: Any, ttk_mod: Any = None) -> None:
        """Combobox 드롭다운 팝업 리스트 폰트 및 고해상도 스크롤바 두께 보정."""
        try:
            root.option_add("*TCombobox*Listbox.font", self.f_sm)
        except Exception:
            pass
        if ttk_mod is not None:
            try:
                style = ttk_mod.Style(root)
                if sys.platform == "darwin":
                    style.theme_use("clam")
                    style.configure("TCombobox", fieldbackground="#ffffff", foreground="#0f172a", background="#e2e8f0")
                    style.map("TCombobox", fieldbackground=[("readonly", "#ffffff")], foreground=[("readonly", "#0f172a")])
                style.configure("Vertical.TScrollbar", arrowsize=self.px(14), width=self.px(14))
                style.configure("TCombobox", arrowsize=self.px(14), padding=self.px(3))
            except Exception:
                pass


def clamp_window_pos(
    x: int,
    y: int,
    w: int,
    h: int,
    work_area: tuple[int, int, int, int] | None = None,
) -> tuple[int, int]:
    """창이나 플로팅 버튼이 화면(작업 영역) 밖으로 벗어나지 않도록 좌표를 보정한다."""
    left, top, right, bottom = work_area or get_work_area()
    max_x = max(left, right - max(40, w))
    max_y = max(top, bottom - max(30, h))
    return max(left, min(int(x), max_x)), max(top, min(int(y), max_y))


def ui_state_file(report_dir: Path) -> Path:
    return report_dir / ".ui_state.json"


def load_ui_state(report_dir: Path) -> dict[str, Any]:
    fp = ui_state_file(report_dir)
    if not fp.exists():
        return {}
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_ui_state(report_dir: Path, **updates: Any) -> None:
    fp = ui_state_file(report_dir)
    state = load_ui_state(report_dir)
    state.update(updates)
    try:
        report_dir.mkdir(parents=True, exist_ok=True)
        fp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
