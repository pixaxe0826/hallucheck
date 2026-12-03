"""Regression checks for Retina scaling, Aqua colours and narrow work areas."""
import tempfile
import sys
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from tkinter import ttk

from hallucheck.config import Settings
from hallucheck.overlay import OverlayApp
from hallucheck.ui_scale import UIScale, get_work_area
from hallucheck.ui_widgets import _MacWidgets


class MacUIRegressionTests(unittest.TestCase):
    def test_retina_uses_logical_points_and_user_zoom(self):
        root = SimpleNamespace(winfo_screenwidth=lambda: 3024, winfo_screenheight=lambda: 1964,
                               winfo_fpixels=lambda _: 144)
        with patch("sys.platform", "darwin"):
            self.assertEqual(UIScale.from_root(root).scale, 1.0)
            self.assertEqual(UIScale.from_root(root, "1.3").scale, 1.3)
            self.assertLessEqual(UIScale.from_root(root).sidebar_width(360), 348)

    def test_visible_frame_excludes_top_menu_and_bottom_dock(self):
        rect = lambda x, y, w, h: SimpleNamespace(origin=SimpleNamespace(x=x, y=y), size=SimpleNamespace(width=w, height=h))
        screen = SimpleNamespace(frame=lambda: rect(0, 0, 1440, 900), visibleFrame=lambda: rect(0, 70, 1440, 805))
        appkit = SimpleNamespace(NSScreen=SimpleNamespace(screens=lambda: [screen]))
        with patch("sys.platform", "darwin"), patch.dict("sys.modules", {"AppKit": appkit}):
            self.assertEqual(get_work_area(), (0, 25, 1440, 830))

    def test_coloured_controls_keep_callbacks_and_state(self):
        root = tk.Tk()
        try:
            ttk.Style(root).theme_use("clam")
            widgets = _MacWidgets(tk)
            clicked = []
            button = widgets.Button(root, text="검증", bg="#2563eb", fg="#ffffff", command=lambda: clicked.append(1))
            button.pack()
            root.update()
            button.invoke()
            self.assertEqual(clicked, [1])
            button.config(state="disabled", bg="#059669")
            button.invoke()
            self.assertEqual(clicked, [1])
            style = ttk.Style(root)
            self.assertEqual(style.lookup(button.cget("style"), "foreground", ("disabled",)), "#64748b")
            button.config(state="normal")
            self.assertEqual(style.lookup(button.cget("style"), "background"), "#059669")
            value = tk.BooleanVar(root)
            check = widgets.Checkbutton(root, variable=value, bg="#ffffff", anchor="w")
            check.invoke()
            self.assertTrue(value.get())
            menu = widgets.Menubutton(root, text="100% ▾", bg="#1e293b")
            menu.config(menu=tk.Menu(menu, tearoff=False))
        finally:
            root.destroy()

    @unittest.skipUnless(sys.platform == "darwin", "Mac logical-point layout requires native Aqua/Tk")
    def test_overlay_fits_macbook_work_area(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings.from_env(Path(tmp) / ".env")
            settings.report_dir = Path(tmp) / "reports"
            with patch("hallucheck.overlay.get_work_area", return_value=(0, 25, 1280, 750)):
                app = OverlayApp(settings, mock=True)
                try:
                    app.root.update()
                    self.assertLessEqual(app.root.winfo_y() + app.root.winfo_height(), 750)
                    for name in ("settings_btn", "opacity_btn", "local_btn", "history_btn"):
                        button = getattr(app, name)
                        self.assertTrue(button.winfo_ismapped())
                        self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth())
                finally:
                    app.close()


if __name__ == "__main__":
    unittest.main()
