"""Use Tk's portable renderer for coloured controls on macOS.

Aqua's classic buttons ignore background colours. Keep the existing Tk API at
call sites, but translate its visual options into per-widget clam styles.
"""
from __future__ import annotations

import itertools
import sys
from tkinter import ttk

_ids = itertools.count()


class _StyledControl:
    _kind = "TButton"
    _visual = {"bg", "background", "fg", "foreground", "font", "padx", "pady",
               "bd", "borderwidth", "relief", "activebackground", "activeforeground",
               "disabledforeground", "anchor"}

    def __init__(self, master=None, **kw):
        self._visual_options = {"bg": "#e2e8f0", "fg": "#0f172a", "padx": 8, "pady": 4}
        self._style_name = f"Hallucheck{next(_ids)}.{self._kind}"
        self._style = ttk.Style(master)
        self._take_visual(kw)
        kw.setdefault("width", 0)
        super().__init__(master, style=self._style_name, **kw)
        self._paint_style()

    def _take_visual(self, kw):
        for key in list(kw):
            if key in self._visual:
                alias = {"background": "bg", "foreground": "fg"}.get(key, key)
                self._visual_options[alias] = kw.pop(key)

    def _paint_style(self):
        v = self._visual_options
        bg, fg = v["bg"], v["fg"]
        options = dict(background=bg, foreground=fg, bordercolor=bg,
                       lightcolor=bg, darkcolor=bg, relief="flat", borderwidth=0,
                       padding=(v["padx"], v["pady"]), anchor=v.get("anchor", "center"))
        if "font" in v:
            options["font"] = v["font"]
        self._style.configure(self._style_name, **options)
        self._style.map(
            self._style_name,
            background=[("disabled", "#e2e8f0"), ("active", v.get("activebackground", bg))],
            foreground=[("disabled", "#64748b"), ("active", v.get("activeforeground", fg))],
            bordercolor=[("disabled", "#e2e8f0"), ("active", bg)],
            indicatorbackground=[("selected", "#2563eb"), ("!selected", "#ffffff")],
            indicatorforeground=[("selected", "#ffffff")],
        )
        if self._kind == "TMenubutton":
            # The label already contains the dropdown chevron.
            self._style.layout(self._style_name, [("Menubutton.border", {"sticky": "nswe", "children": [
                ("Menubutton.padding", {"sticky": "nswe", "children": [
                    ("Menubutton.label", {"sticky": "nswe"})]})]})])

    def configure(self, cnf=None, **kw):
        if cnf is not None and not isinstance(cnf, dict):
            return super().configure(cnf, **kw)
        if isinstance(cnf, dict):
            kw = {**cnf, **kw}
        if not kw:
            return super().configure()
        self._take_visual(kw)
        self._paint_style()
        return super().configure(**kw) if kw else None

    config = configure

    def cget(self, key):
        alias = {"background": "bg", "foreground": "fg"}.get(key, key)
        if alias in self._visual_options:
            return self._visual_options[alias]
        return super().cget(key)


class _Button(_StyledControl, ttk.Button):
    pass


class _Checkbutton(_StyledControl, ttk.Checkbutton):
    _kind = "TCheckbutton"


class _Menubutton(_StyledControl, ttk.Menubutton):
    _kind = "TMenubutton"


class _MacWidgets:
    Button = _Button
    Checkbutton = _Checkbutton
    Menubutton = _Menubutton

    def __init__(self, tk_module):
        self._tk = tk_module

    def __getattr__(self, name):
        return getattr(self._tk, name)


def compatible_widgets(tk_module, root):
    if sys.platform != "darwin":
        return tk_module
    ttk.Style(root).theme_use("clam")
    return _MacWidgets(tk_module)
