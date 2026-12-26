import colorsys

PRESETS = {"Purple": (270, 0.92), "Teal": (165, 0.85), "Amber": (35, 0.90), "Red": (348, 0.85),
           "Blue": (198, 0.72), "Green": (105, 0.92), "Orange": (18, 0.95)}


def _hsv(hue, sat, value):
    return "#" + "".join(f"{round(c * 255):02x}" for c in colorsys.hsv_to_rgb(hue / 360 % 1, min(1, sat), min(1, value)))


def _light(color):
    parts = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    parts = [p / 12.92 if p <= 0.04 else ((p + 0.055) / 1.055) ** 2.4 for p in parts]
    return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2]


def palette(hue, sat):
    accent = _hsv(hue, 0.25 + 0.5 * sat, 1.0)
    return {
        "bg": _hsv(hue, 0.12, 0.075), "side": _hsv(hue, 0.13, 0.055), "panel": _hsv(hue, 0.12, 0.115),
        "field": _hsv(hue, 0.12, 0.07), "line": _hsv(hue, 0.14, 0.23), "raised": _hsv(hue, 0.13, 0.185),
        "raised_hover": _hsv(hue, 0.14, 0.25), "text": "#f4f2f3", "dim": "#a9a3a6",
        "accent": accent, "accent_hover": _hsv(hue, 0.25 + 0.5 * sat, 0.86),
        "on_accent": "#ffffff" if _light(accent) < 0.18 else "#14090d",
        "green": "#4ade80", "amber": "#fbbf24", "red": "#ff8080",
    }
