"""Native, own-window rendering checks used by the packaged macOS build test."""
from __future__ import annotations

import json
from pathlib import Path

from .ui_scale import get_work_area


def _capture(window, path: Path, check_blue: bool = False) -> tuple[int, int]:
    from AppKit import NSApplication, NSBitmapImageFileTypePNG, NSColorSpace
    window.update_idletasks()
    window.update()
    native = next(w for w in NSApplication.sharedApplication().windows()
                  if str(w.title()) == window.title() and w.isVisible())
    view = native.contentView()
    rep = view.bitmapImageRepForCachingDisplayInRect_(view.bounds())
    view.cacheDisplayInRect_toBitmapImageRep_(view.bounds(), rep)
    if check_blue:
        # Check painted pixels, since Aqua can accept bg/fg options while
        # silently ignoring them in its actual button rendering.
        blue_samples = 0
        stride = max(1, int(rep.pixelsWide()) // 80)
        for y in range(0, int(rep.pixelsHigh()), stride):
            for x in range(0, int(rep.pixelsWide()), stride):
                color = rep.colorAtX_y_(x, y).colorUsingColorSpace_(NSColorSpace.sRGBColorSpace())
                r, g, b = color.redComponent(), color.greenComponent(), color.blueComponent()
                blue_samples += b > 0.65 and b > r * 1.7 and b > g * 1.15
        assert blue_samples > 20, f"Missing painted blue button backgrounds: {blue_samples}"
    data = rep.representationUsingType_properties_(NSBitmapImageFileTypePNG, {})
    if not data or not data.writeToFile_atomically_(str(path), True):
        raise RuntimeError("macOS own-window rendering capture failed")
    return int(rep.pixelsWide()), int(rep.pixelsHigh())


def _bounds(widget):
    return [widget.winfo_rootx(), widget.winfo_rooty(), widget.winfo_width(), widget.winfo_height()]


def check_and_capture(app, output_dir: Path) -> dict:
    """Fail the build for clipped controls or a window outside the visible area."""
    from .settings_dialog import SettingsDialog
    output_dir.mkdir(parents=True, exist_ok=True)
    app.root.attributes("-alpha", 1.0)
    app.root.update()
    work = get_work_area(app.root)
    x, y, w, h = _bounds(app.root)
    assert x >= work[0] and y >= work[1] and x + w <= work[2] and y + h <= work[3], (work, (x, y, w, h))
    controls = {}
    for name in ("settings_btn", "opacity_btn", "local_btn", "document_btn", "history_btn", "open_rep_btn", "copy_prompt_btn", "view_prompt_btn"):
        widget = getattr(app, name)
        bx, by, bw, bh = _bounds(widget)
        assert widget.winfo_ismapped() and bw >= widget.winfo_reqwidth(), (name, bw, widget.winfo_reqwidth())
        assert bx >= x and by >= y and bx + bw <= x + w and by + bh <= y + h, (name, _bounds(widget))
        controls[name] = _bounds(widget)
    result = {"work_area": work, "window": [x, y, w, h], "scale": app.ui.scale,
              "controls": controls, "overlay_pixels": _capture(app.root, output_dir / "overlay.png", check_blue=True)}
    from AppKit import NSApplication, NSAppearance, NSAppearanceNameDarkAqua
    native_app = NSApplication.sharedApplication()
    previous_appearance = native_app.appearance()
    try:
        native_app.setAppearance_(NSAppearance.appearanceNamed_(NSAppearanceNameDarkAqua))
        _capture(app.root, output_dir / "overlay-dark.png", check_blue=True)
    finally:
        native_app.setAppearance_(previous_appearance)
    dialog = SettingsDialog(parent=app.root, env_path=output_dir / "snapshot.env")
    try:
        result["settings_pixels"] = _capture(dialog.win, output_dir / "settings.png")
        assert dialog.form_canvas.winfo_ismapped()
        result["settings_window"] = _bounds(dialog.win)
        dx, dy, dw, dh = result["settings_window"]
        assert dx >= work[0] and dy >= work[1] and dx + dw <= work[2] and dy + dh <= work[3], result["settings_window"]
        # Exercise scrolling to the last model/scale options as well.
        dialog.form_canvas.yview_moveto(1)
        _capture(dialog.win, output_dir / "settings-bottom.png")
    finally:
        dialog.close()
    (output_dir / "geometry.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result
