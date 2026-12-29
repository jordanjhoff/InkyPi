"""Draws the custom calendar directly with Pillow.

Launching Chromium to screenshot an HTML page dominates refresh time on a small
Pi. This module reproduces render/custom_calendar.html + custom_calendar.css
without a browser. The numbers here mirror that stylesheet, so change both
together: the HTML version is still used as a fallback, and for the style
options listed in `supports()`.
"""
import colorsys
import logging
import os
import re

from PIL import Image, ImageColor, ImageDraw, ImageFont

from utils.app_utils import get_font

logger = logging.getLogger(__name__)

# The e-ink panel has six colours. Thin gray lines and pale tints vanish when the
# driver converts to them, so lines are as strong as the text, and highlights use
# the panel's own colours, which print solid instead of dithered.
NOW_RED = (205, 36, 37)
PANEL_GREEN = (29, 173, 35)
NOW_YELLOW = (231, 222, 35)
TODAY_BLUE = (30, 29, 174)
WHITE = (255, 255, 255)

GUTTER_W = 52

# How strongly to darken weather icons. The sun is already a strong colour.
ICON_GAMMA, SUN_GAMMA = 2.6, 1.2

# Jost's ascent / descent, as a fraction of the font size
ASCENT, DESCENT = 1.070, 0.375

# width class -> (font scale, vertical padding, horizontal padding, line height)
EVENT_STYLES = {
    "": (0.95, 3, 6, 1.3),
    "cc-narrow": (0.82, 2, 3, 1.15),
    "cc-tiny": (0.72, 1, 2, 1.1),
}

# Used for characters Jost has no glyph for
FALLBACK_FONTS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
]
# (path, the only bitmap size the font ships)
EMOJI_FONTS = [
    ("/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf", 109),
    ("/System/Library/Fonts/Apple Color Emoji.ttc", 160),
]
# Invisible characters that only modify the emoji before them
EMOJI_MODIFIERS = {"\u200d", "\ufe0e", "\ufe0f"}

_font_cache = {}
_glyph_cache = {}


def supports(settings):
    """Frames and background images are rare enough to leave to the HTML version."""
    return (
        settings.get("selectedFrame") in (None, "", "None")
        and settings.get("backgroundOption") != "image"
    )


def solid_color(color, ink):
    """Match a calendar's colour to the nearest one the panel prints solid.

    Goes by hue, so a pale blue still becomes blue. Grays become the ink colour.
    """
    red, green, blue = ImageColor.getrgb(color)[:3]
    hue, saturation, value = colorsys.rgb_to_hsv(red / 255, green / 255, blue / 255)
    degrees = hue * 360
    if saturation < 0.2 or value < 0.2:
        return ink
    if degrees < 35 or degrees >= 300:
        match = NOW_RED
    elif degrees < 75:
        match = NOW_YELLOW
    elif degrees < 170:
        match = PANEL_GREEN
    else:
        match = TODAY_BLUE
    return "#%02x%02x%02x" % match


def shortest_event(total_hours):
    """Hours an event must cover to have room for a title.

    Never more than half an hour, so back-to-back half-hour events don't collide.
    """
    return min(0.03 * total_hours, 0.5)


# ── Text ─────────────────────────────────────────────────────────────────────

def _load_font(path, size):
    key = (path, size)
    if key not in _font_cache:
        try:
            _font_cache[key] = ImageFont.truetype(path, size) if os.path.exists(path) else None
        except OSError as e:
            logger.warning(f"Could not load font {path}: {e}")
            _font_cache[key] = None
    return _font_cache[key]


def _has_glyph(font_key, font, char):
    """True if the font can draw char, judged by comparing with its missing-glyph box."""
    key = (font_key, char)
    if key not in _glyph_cache:
        missing, glyph = font.getmask("\uffff"), font.getmask(char)
        _glyph_cache[key] = char.isspace() or (
            glyph.size != missing.size or bytes(glyph) != bytes(missing)
        )
    return _glyph_cache[key]


class TextStyle:
    """A Jost size and weight, able to measure, wrap and draw text."""

    def __init__(self, size, bold=False, line_height=None):
        self.size = size
        self.weight = "bold" if bold else "normal"
        key = ("Jost", self.weight, size)
        if key not in _font_cache:
            _font_cache[key] = get_font("Jost", size, self.weight)
        self.font = _font_cache[key]

        ascent, descent = round(size * ASCENT), round(size * DESCENT)
        self.line_height = size * line_height if line_height else ascent + descent
        self.baseline = (self.line_height - ascent - descent) / 2 + ascent

    def _runs(self, text):
        """Split text into (kind, font, text) runs, dropping anything undrawable."""
        # Probe at a fixed size so results are shared between text styles.
        probe_key = ("Jost-probe", self.weight)
        if probe_key not in _font_cache:
            _font_cache[probe_key] = get_font("Jost", 32, self.weight)
        probe = _font_cache[probe_key]

        runs = []
        for char in text:
            if char in EMOJI_MODIFIERS or 0x1F3FB <= ord(char) <= 0x1F3FF:
                if runs and runs[-1][0] == "emoji":
                    runs[-1][2] += char
                continue
            if _has_glyph(self.weight, probe, char):
                kind, font = "text", self.font
            else:
                kind, font = self._fallback(char)
                if font is None:
                    continue
            if runs and runs[-1][1] is font:
                runs[-1][2] += char
            else:
                runs.append([kind, font, char])
        return runs

    def _fallback(self, char):
        if ord(char) < 0x1F000:
            for path in FALLBACK_FONTS:
                probe = _load_font(path, 32)
                if probe and _has_glyph(path, probe, char):
                    return "text", _load_font(path, self.size)
        for path, size in EMOJI_FONTS:
            font = _load_font(path, size)
            if font and font.getlength(char) > 0:
                return "emoji", font
        return None, None

    def _run_width(self, kind, font, text):
        width = font.getlength(text)
        return width * self.size / font.size if kind == "emoji" else width

    def width(self, text):
        return sum(self._run_width(*run) for run in self._runs(text))

    def draw(self, image, x, y, text, color):
        """Draw one line whose line box starts at (x, y). Returns the end x."""
        baseline = round(y + self.baseline)
        for kind, font, chunk in self._runs(text):
            width = self._run_width(kind, font, chunk)
            if kind == "emoji":
                self._draw_emoji(image, x, baseline, font, chunk, width)
            else:
                self._draw_run(image, x, baseline, font, chunk, color)
            x += width
        return x

    @staticmethod
    def _draw_run(image, x, baseline, font, text, color):
        x0, y0, x1, y1 = font.getbbox(text, anchor="ls")
        origin = (int(x + x0) - 1, int(baseline + y0) - 1)
        size = (int(x1 - x0) + 4, int(y1 - y0) + 4)
        mask = Image.new("L", size, 0)
        ImageDraw.Draw(mask).text(
            (x - origin[0], baseline - origin[1]), text,
            font=font, fill=255, anchor="ls",
        )
        image.paste(color, (*origin, origin[0] + size[0], origin[1] + size[1]), mask)

    def _draw_emoji(self, image, x, baseline, font, text, width):
        try:
            box = font.getbbox(text)
            tile = Image.new("RGBA", (max(1, int(box[2])), max(1, int(box[3]))), (0, 0, 0, 0))
            ImageDraw.Draw(tile).text((0, 0), text, font=font, embedded_color=True)
            tile = tile.crop((0, int(box[1]), tile.width, tile.height))
            height = max(1, round(tile.height * width / tile.width))
            tile = tile.resize((max(1, round(width)), height), Image.LANCZOS)
            top = round(baseline + self.size * 0.2 - height)
            image.paste(tile, (round(x), top), tile)
        except (OSError, ValueError) as e:
            logger.warning(f"Could not draw emoji: {e}")

    def wrap(self, text, max_width):
        """Break text into lines, splitting words only when they can't fit alone."""
        lines, line = [], ""
        # a hyphen is a break opportunity, but stays on the line it ends
        for word in re.findall(r"\s+|[^\s-]*-+|[^\s-]+", text.strip()):
            if word.isspace():
                if line:
                    line += " "
                continue
            if self.width(line + word) <= max_width:
                line += word
                continue
            if line.strip():
                lines.append(line.rstrip())
            line = word
            while len(line) > 1 and self.width(line) > max_width:
                cut = len(line) - 1
                while cut > 1 and self.width(line[:cut]) > max_width:
                    cut -= 1
                lines.append(line[:cut])
                line = line[cut:]
        if line.strip():
            lines.append(line.rstrip())
        return lines

    def ellipsize(self, text, max_width):
        text = " ".join(text.split())
        if self.width(text) <= max_width:
            return text
        while text and self.width(text + "…") > max_width:
            text = text[:-1]
        return text + "…"


# ── Shapes ───────────────────────────────────────────────────────────────────

def _fill(image, x0, y0, x1, y1, color):
    """Fill the pixels between two edges, given as fractional coordinates."""
    x0, y0, x1, y1 = round(x0), round(y0), round(x1), round(y1)
    if x1 > x0 and y1 > y0:
        image.paste(color, (x0, y0, x1, y1))


def _rounded_mask(size, radius):
    scale = 4
    mask = Image.new("L", (size[0] * scale, size[1] * scale), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, mask.width - 1, mask.height - 1), radius * scale, fill=255
    )
    return mask.resize(size, Image.BOX)


def _paste_box(image, box, color, radius, draw_content, border=None):
    """Draw a rounded box whose content is clipped to it.

    draw_content(tile, dx, dy) gets the offsets to subtract from page coordinates.
    """
    x0, y0, x1, y1 = (round(v) for v in box)
    size = (max(1, x1 - x0), max(1, y1 - y0))
    tile = Image.new("RGB", size, color)
    draw_content(tile, x0, y0)
    mask = _rounded_mask(size, radius)
    if border:
        inner = Image.new("L", size, 0)
        if size[0] > 2 and size[1] > 2:
            inner.paste(_rounded_mask((size[0] - 2, size[1] - 2), radius - 1), (1, 1))
        edge = Image.new("RGB", size, border)
        tile = Image.composite(tile, edge, inner)
    image.paste(tile, (x0, y0), mask)


# ── Page ─────────────────────────────────────────────────────────────────────

def _margin(settings, side):
    value = settings.get(f"{side}Margin") or settings.get("margin") or 5
    try:
        return float(value)
    except (TypeError, ValueError):
        return 5.0


def page_background(settings):
    if settings.get("backgroundOption") == "color" and settings.get("backgroundColor"):
        return ImageColor.getrgb(settings["backgroundColor"])[:3]
    return WHITE


def is_dark(color):
    red, green, blue = color
    return red * 299 + green * 587 + blue * 114 < 128000


def render_page(dimensions, data, settings, has_picture=False):
    """Draw everything except the picture in the bottom left.

    `data` holds the same values the HTML template receives. Returns the RGB
    image and the box to pass to draw_picture (None without a picture).
    """
    width, height = dimensions
    vw = width / 100

    background = page_background(settings)
    text_color = ImageColor.getrgb(settings.get("textColor") or "#000000")[:3]

    image = Image.new("RGB", (width, height), background)

    padding = 1.5 * vw
    left = _margin(settings, "left") + padding
    top = _margin(settings, "top") + padding
    right = width - _margin(settings, "right") - padding
    # The page is 100% tall plus its top margin, so the bottom margin has no effect.
    bottom = min(height, height + _margin(settings, "top") - padding)

    split = left + 0.42 * (right - left)
    picture_box = _draw_left(image, data, has_picture, (left, top, split, bottom), vw, text_color, is_dark(background))
    _draw_grid(image, data, (split + 10, top, right, bottom), vw, text_color, background)
    return image, picture_box


def _draw_left(image, data, has_picture, box, vw, color, dark):
    left, top, split, bottom = box
    _fill(image, split - 1, top, split, bottom, color)

    em = 1.6 * vw
    right = split - 1 - 18
    y = top + 8 + 4

    beside = data.get("weather") if data.get("weather_layout") == "beside" else None
    style = TextStyle(3.2 * em, bold=True, line_height=1.0)
    style.draw(image, left, y, data["day_name"], color)
    if beside:
        text = f"{beside['temp_f']}°"
        # "102°" needs to be smaller to fit next to "Wednesday"
        temp = TextStyle((3.75 if len(text) < 4 else 3.2) * em, bold=True, line_height=1.0)
        # share the day's baseline
        temp.draw(image, right - temp.width(text), y + style.baseline - temp.baseline, text, color)
    y += style.line_height + 2

    style = TextStyle(1.25 * em)
    style.draw(image, left, y, data["full_date"], color)
    if beside:
        feels = TextStyle(1.05 * em)
        text = f"Feels like {beside['feels_like_f']}°"
        feels.draw(image, right - feels.width(text), y + style.baseline - feels.baseline, text, color)
    y += style.line_height

    if data.get("weather"):
        draw = WEATHER_LAYOUTS.get(data.get("weather_layout"), _draw_weather)
        y = draw(image, data["weather"], left, right, y + 18, vw, em, color, dark)

    if not has_picture:
        return None
    y += 6
    _fill(image, left, y, right, y + 1, color)
    return left, y + 1 + 6 + 6, right, bottom - 8


def _draw_icon(image, path, x, y, size, dark):
    """Draw a weather icon, darkened on a light page.

    Most icons are pale, and the panel turns pale colours into sparse dots.
    """
    if not path or not os.path.exists(path):
        return
    with Image.open(path) as source:
        icon = source.convert("RGBA").resize((round(size), round(size)), Image.LANCZOS)
    if not dark:
        gamma = SUN_GAMMA if os.path.basename(path).startswith("01d") else ICON_GAMMA
        curve = [round(255 * (value / 255) ** gamma) for value in range(256)]
        icon = icon.point(curve * 3 + list(range(256)))
    image.paste(icon, (round(x), round(y)), icon)


def _draw_temp_and_icon(image, weather, left, right, y, vw, color, dark):
    """The temperature on the left and its icon on the right."""
    temp = TextStyle(12 * vw, bold=True, line_height=1.0)
    temp.draw(image, left, y, f"{weather['temp_f']}°", color)
    size = 10.5 * vw
    _draw_icon(image, weather["icon_path"], right - size, y + (temp.line_height - size) / 2, size, dark)
    return y + temp.line_height


def _draw_temp_and_text(image, weather, text, left, right, y, temp_size, em, vw, color):
    """The temperature, with a description and what it feels like beside it."""
    temp = TextStyle(temp_size, bold=True, line_height=1.0)
    x = temp.draw(image, left, y, f"{weather['temp_f']}°", color) + 1.5 * vw
    title = TextStyle(1.3 * em, bold=True, line_height=1.2)
    feels = TextStyle(1.05 * em)
    lines = title.wrap(text, right - x)
    text_h = len(lines) * title.line_height + feels.line_height
    height = max(temp.line_height, text_h)
    text_y = y + (height - text_h) / 2
    for line in lines:
        title.draw(image, x, text_y, line, color)
        text_y += title.line_height
    feels.draw(image, x, text_y, f"Feels like {weather['feels_like_f']}°", color)
    return y + height


def _draw_sentence(image, weather, left, right, y, vw, em, color, dark):
    y = _draw_temp_and_icon(image, weather, left, right, y, vw, color, dark) + 6
    style = TextStyle(1.5 * em, bold=True)
    style.draw(image, left, y, weather["summary"], color)
    y += style.line_height if weather["summary"] else 0
    style = TextStyle(1.05 * em)
    details = f"Feels like {weather['feels_like_f']}°"
    if weather["high_f"] is not None:
        details += f"  ·  High {weather['high_f']}°  ·  Low {weather['low_f']}°"
    style.draw(image, left, y, details, color)
    return y + style.line_height + 4


def _draw_rain_chart(image, weather, left, right, y, vw, em, color, dark):
    y = _draw_temp_and_icon(image, weather, left, right, y, vw, color, dark) + 6
    title, small = TextStyle(1.3 * em, bold=True), TextStyle(1.0 * em)
    title.draw(image, left, y, weather["condition_text"], color)
    feels = f"Feels like {weather['feels_like_f']}°"
    # share the title's baseline
    small.draw(image, right - small.width(feels), y + title.baseline - small.baseline, feels, color)
    y += title.line_height + 6

    return _draw_rain_bars(image, weather["rain_hours"], left, right, y, 5 * vw, em, color, dark)


def _draw_rain_bars(image, hours, left, right, y, height, em, color, dark):
    """The chance of rain for each hour, or a line of text if it stays dry."""
    if not any(hour["pct"] >= 10 for hour in hours):
        small = TextStyle(1.0 * em)
        small.draw(image, left, y, f"No rain in the next {len(hours)} hours" if hours else "", color)
        return y + small.line_height + 4
    label = TextStyle(0.8 * em)
    width = (right - left) / len(hours)
    base = y + height
    for i, hour in enumerate(hours):
        x = left + i * width
        # the panel's blue is too dark to see on a black page
        bar = color if dark else TODAY_BLUE
        _fill(image, x + 4, base - height * hour["pct"] / 100, x + width - 4, base, bar)
        label.draw(image, x + (width - label.width(hour["label"])) / 2, base + 1, hour["label"], color)
    _fill(image, left, base, right, base + 1, color)
    return base + 1 + label.line_height + 4


def _draw_classic_rain(image, weather, left, right, y, vw, em, color, dark):
    """The classic layout with a caption under each half, above a small rain chart."""
    temp = TextStyle(14 * vw, bold=True, line_height=1.0)
    unit = TextStyle(14 * vw * 0.3)
    x = temp.draw(image, left, y, str(weather["temp_f"]), color)
    x = unit.draw(image, x, y + temp.baseline - unit.baseline, "°F", color) + 0.5 * vw

    size = 11 * vw
    middle = (x + right) / 2
    _draw_icon(image, weather["icon_path"], middle - size / 2, y + (temp.line_height - size) / 2, size, dark)
    y += temp.line_height

    caption = TextStyle(1.15 * em, line_height=1.25)
    caption.draw(image, left, y, f"Feels like {weather['feels_like_f']}°", color)
    lines = caption.wrap(weather["condition_text"], right - x)
    for i, line in enumerate(lines):
        caption.draw(image, middle - caption.width(line) / 2, y + i * caption.line_height, line, color)
    y += max(len(lines), 1) * caption.line_height + 12
    return _draw_rain_bars(image, weather["rain_hours"], left, right, y, 3.5 * vw, em, color, dark)


def _draw_compact(image, weather, left, right, y, vw, em, color, dark):
    size = 7.5 * vw
    _draw_icon(image, weather["icon_path"], left, y, size, dark)
    return _draw_temp_and_text(
        image, weather, weather["summary"], left + size + vw, right, y, size, em, vw, color
    ) + 6


def _draw_next_hours(image, weather, left, right, y, vw, em, color, dark):
    y = _draw_temp_and_text(
        image, weather, weather["condition_text"], left, right, y, 9.5 * vw, em, vw, color
    ) + 8
    label, temp = TextStyle(0.95 * em), TextStyle(1.2 * em, bold=True)
    size = 5.25 * vw
    hours = weather["next_hours"]
    for i, hour in enumerate(hours):
        middle = left + (right - left) * (i + 0.5) / len(hours)
        text = f"{hour['hour_f']}°"
        label.draw(image, middle - label.width(hour["label"]) / 2, y, hour["label"], color)
        _draw_icon(image, hour["icon_path"], middle - size / 2, y + label.line_height, size, dark)
        temp.draw(image, middle - temp.width(text) / 2, y + label.line_height + size, text, color)
    return y + label.line_height + size + temp.line_height + 4


def _draw_beside_date(image, weather, left, right, y, vw, em, color, dark):
    """The row below the date. _draw_left puts the temperature next to the day."""
    _fill(image, left, y, right, y + 1, color)
    y += 9
    size = 6.8 * vw
    _draw_icon(image, weather["icon_path"], left, y, size, dark)
    x = left + size + 1.2 * vw
    title, small = TextStyle(1.45 * em, bold=True, line_height=1.2), TextStyle(1.05 * em)
    lines = title.wrap(weather["summary"], right - x)
    details = "" if weather["high_f"] is None else f"High {weather['high_f']}°  ·  Low {weather['low_f']}°"
    text_h = len(lines) * title.line_height + (small.line_height if details else 0)
    height = max(size, text_h)
    text_y = y + (height - text_h) / 2
    for line in lines:
        title.draw(image, x, text_y, line, color)
        text_y += title.line_height
    small.draw(image, x, text_y, details, color)
    return y + height + 4


def _draw_range(image, weather, left, right, y, vw, em, color, dark):
    y = _draw_temp_and_icon(image, weather, left, right, y, vw, color, dark) + 6
    title = TextStyle(1.3 * em, bold=True)
    title.draw(image, left, y, weather["summary"], color)
    y += title.line_height if weather["summary"] else 0
    low, high = weather["low_f"], weather["high_f"]
    if low is None:
        return y + 4

    ends = TextStyle(1.2 * em, bold=True)
    ends.draw(image, left, y, f"{low}°", color)
    ends.draw(image, right - ends.width(f"{high}°"), y, f"{high}°", color)
    x0 = left + ends.width(f"{low}°") + 1.5 * vw
    x1 = right - ends.width(f"{high}°") - 1.5 * vw
    middle = y + ends.line_height / 2
    bar_h, dot = round(0.8 * vw), round(1.8 * vw)
    _paste_shape(image, x0, middle - bar_h / 2, (x1 - x0, bar_h), color if dark else TODAY_BLUE)
    share = min(max((weather["temp_f"] - low) / (high - low), 0), 1) if high > low else 0.5
    # edged in the background colour, to stand out from the bar
    for size, paint in ((dot + 8, image.getpixel((0, 0))), (dot, NOW_RED)):
        _paste_shape(image, x0 + share * (x1 - x0) - size / 2, middle - size / 2, (size, size), paint)
    return y + ends.line_height + 6


def _paste_shape(image, x, y, size, color):
    """A bar with round ends, or a dot."""
    size = (max(1, round(size[0])), max(1, round(size[1])))
    image.paste(color, (round(x), round(y), round(x) + size[0], round(y) + size[1]), _rounded_mask(size, size[1] / 2))


def _draw_advice(image, weather, left, right, y, vw, em, color, dark):
    temp = TextStyle(9.5 * vw, bold=True, line_height=1.0)
    temp.draw(image, left, y, f"{weather['temp_f']}°", color)
    size = 9 * vw
    _draw_icon(image, weather["icon_path"], right - size, y + (temp.line_height - size) / 2, size, dark)
    y += temp.line_height + 10

    title = TextStyle(1.6 * em, bold=True, line_height=1.2)
    small = TextStyle(1.05 * em, bold=True, line_height=1.3)
    pad = 1.2 * vw
    details = [weather["summary"]] if weather["summary"] else []
    details.append(f"Feels like {weather['feels_like_f']}°")
    lines = [(title, line) for line in title.wrap(weather["advice"], right - left - 2 * pad)]
    lines += [(small, line) for line in small.wrap("  ·  ".join(details), right - left - 2 * pad)]
    height = sum(style.line_height for style, _ in lines) + 1.6 * vw

    def content(tile, dx, dy):
        line_y = y + 0.8 * vw
        for style, line in lines:
            style.draw(tile, left + pad - dx, line_y - dy, line, WHITE)
            line_y += style.line_height

    _paste_box(image, (left, y, right, y + height), TODAY_BLUE, 12, content)
    return y + height + 8


def _draw_graph(image, weather, left, right, y, vw, em, color, dark):
    """A temperature line over bars for the chance of rain."""
    y = _draw_temp_and_text(
        image, weather, weather["summary"], left, right, y, 9.5 * vw, em, vw, color
    ) + 8
    hours = weather["graph_hours"]
    if not hours:
        return y
    label, number = TextStyle(0.8 * em), TextStyle(0.9 * em, bold=True)
    width = (right - left) / len(hours)
    temps = [hour["hour_f"] for hour in hours]
    # at least 8 degrees tall, so that a steady day looks steady
    spread = max(max(temps) - min(temps), 8)
    line_h = 2.5 * vw
    line_top = y + number.line_height + 8
    # without rain there are no bars to leave room for
    bar_h = (4.5 if any(hour["pct"] >= 10 for hour in hours) else 0) * vw
    base = line_top + line_h + 12 + bar_h

    points = [
        (left + (i + 0.5) * width, line_top + (max(temps) - temp) / spread * line_h)
        for i, temp in enumerate(temps)
    ]
    ImageDraw.Draw(image).line(points, fill=NOW_RED, width=round(0.3 * vw), joint="curve")
    for (x, point_y), hour in zip(points, hours):
        dot = 0.75 * vw
        _paste_shape(image, x - dot / 2, point_y - dot / 2, (dot, dot), NOW_RED)
        text = f"{hour['hour_f']}°"
        number.draw(image, x - number.width(text) / 2, point_y - 8 - number.line_height, text, color)
        _fill(image, x - vw, base - bar_h * hour["pct"] / 100, x + vw, base, color if dark else TODAY_BLUE)
        label.draw(image, x - label.width(hour["label"]) / 2, base + 1, hour["label"], color)
    _fill(image, left, base, right, base + 1, color)
    return base + 1 + label.line_height + 4


# "classic" is _draw_weather
WEATHER_LAYOUTS = {
    "classic_rain": _draw_classic_rain,
    "sentence": _draw_sentence,
    "rain": _draw_rain_chart,
    "compact": _draw_compact,
    "hours": _draw_next_hours,
    "beside": _draw_beside_date,
    "range": _draw_range,
    "advice": _draw_advice,
    "graph": _draw_graph,
}


def _draw_weather(image, weather, left, right, y, vw, em, color, dark):
    temp = TextStyle(14 * vw, bold=True, line_height=1.0)
    x = temp.draw(image, left, y, str(weather["temp_f"]), color)
    unit = TextStyle(14 * vw * 0.3)
    # share the big number's baseline
    x = unit.draw(image, x, y + temp.baseline - unit.baseline, "°F", color)

    if weather.get("icon_path") and os.path.exists(weather["icon_path"]):
        size = round(11 * vw)
        with Image.open(weather["icon_path"]) as source:
            icon = source.convert("RGBA").resize((size, size), Image.LANCZOS)
        image.paste(icon, (round(x + 8), round(y + (temp.line_height - size) / 2)), icon)
    y += temp.line_height + 6

    style = TextStyle(1.1 * em)
    style.draw(image, left, y, weather["condition_text"], color)
    # an empty description takes up no line
    y += (style.line_height if weather["condition_text"] else 0) + 4

    style = TextStyle(0.95 * em)
    summary = f"Feels like {weather['feels_like_f']}°  ·  Humidity {weather['humidity']}%"
    style.draw(image, left, y, summary, color)
    y += style.line_height

    if weather.get("rain_hours"):
        y += 6
        label = TextStyle(0.82 * em, bold=True)
        value = TextStyle(0.82 * em)
        space = value.width(" ")
        x = left
        for hour in weather["rain_hours"]:
            percent = f"{hour['pct']}%"
            chip = label.width(hour["label"]) + space + value.width(percent)
            if x > left and x + chip > right:
                x = left
                y += value.line_height + 4
            end = label.draw(image, x, y, hour["label"], color)
            value.draw(image, end + space, y, percent, color)
            x += chip + 10
        y += value.line_height
    return y


def draw_picture(image, source, box, max_crop=0):
    """Fit the picture to the box, aligned to its bottom left corner.

    Up to max_crop of its width or height is trimmed to fill the box better.
    """
    left, top, right, bottom = box
    if max_crop and bottom > top:
        wanted = (right - left) / (bottom - top)
        ratio = source.width / source.height
        trim = min(max_crop, 1 - min(wanted / ratio, ratio / wanted))
        if ratio > wanted:
            edge = source.width * trim / 2
            source = source.crop((round(edge), 0, round(source.width - edge), source.height))
        else:
            # faces tend to be in the upper part, so take more off the bottom
            spare = source.height * trim
            source = source.crop((0, round(spare / 3), source.width, round(source.height - spare * 2 / 3)))
    scale = min((right - left) / source.width, (bottom - top) / source.height)
    size = (round(source.width * scale), round(source.height * scale))
    if size[0] < 1 or size[1] < 1:
        return
    # keep enlarged pixel art crisp
    picture = source.resize(size, Image.NEAREST if scale > 1 else Image.LANCZOS)
    mask = picture if picture.mode == "RGBA" else None
    image.paste(picture, (round(left), round(bottom) - size[1]), mask)


def draw_departures(image, trains, box, settings):
    """Upcoming departures and when to leave for them, in place of the picture."""
    left, top, right, bottom = box
    vw = image.width / 100
    em = 1.6 * vw
    color = ImageColor.getrgb(settings.get("textColor") or "#000000")[:3]
    ink = "#%02x%02x%02x" % color
    pad = 1 * vw

    def banner(y, texts, style, fill, text_color):
        height = len(texts) * style.line_height + 0.8 * vw

        def content(tile, dx, dy):
            for i, text in enumerate(texts):
                style.draw(tile, left + pad - dx, y + 0.4 * vw + i * style.line_height - dy, text, text_color)

        _paste_box(image, (left, y, right, y + height), fill, 8, content)
        return y + height + 0.6 * vw

    if trains.get("picture"):
        with Image.open(trains["picture"]) as source:
            size = (round(right - left), round(source.height * (right - left) / source.width))
            train = source.convert("RGBA").resize(size, Image.LANCZOS)
        image.paste(train, (round(left), round(top)), train)
        top += size[1] + 0.6 * vw

    room = right - left - 2 * pad
    fill = ImageColor.getrgb(solid_color(trains["color"], ink))[:3]
    style = TextStyle(1.3 * em, bold=True, line_height=1.25)
    name = "  ·  ".join(part for part in (trains["route"], trains["stop"]) if part)
    y = banner(top, [style.ellipsize(name, room)], style, fill, (0, 0, 0) if not is_dark(fill) else WHITE)

    if trains["alert"]:
        style = TextStyle(0.95 * em, bold=True, line_height=1.25)
        lines = style.wrap(trains["alert"], room)
        if len(lines) > 2:
            lines = [lines[0], style.ellipsize(" ".join(lines[1:]), room)]
        # yellow, as the banner above is often red
        y = banner(y, lines, style, NOW_YELLOW, (0, 0, 0))

    small = TextStyle(0.85 * em)
    footer = bottom
    if trains["as_of"]:
        footer -= small.line_height
        small.draw(image, left, footer, f"As of {trains['as_of']}", color)
    if trains["note"]:
        TextStyle(1.3 * em, bold=True).draw(image, left, y + 1 * vw, trains["note"], color)

    for i, row in enumerate(trains["rows"]):
        # the first one matters most
        leave = TextStyle((3.4 if i == 0 else 1.7) * em, bold=True, line_height=1.1)
        label = TextStyle(1.0 * em)
        detail = TextStyle((1.5 if i == 0 else 1.2) * em, bold=i == 0)
        height = leave.line_height + 0.6 * vw
        if y + height > footer:
            break
        if i:
            _fill(image, left, y, right, y + 1, color)
        text_y = y + 0.3 * vw
        x = label.draw(image, left, text_y + leave.baseline - label.baseline, "Leave by ", color)
        x = leave.draw(image, x, text_y, row["leave"], color) + 1.5 * vw
        baseline = text_y + leave.baseline
        # when they all go to the same place, only the first one says so
        destination = f"to {row['to']}" if row["to"] and (i == 0 or not trains.get("to")) else ""
        if i == 0 and destination:
            # the big one has room for two lines
            below = TextStyle(1.15 * em)
            text = below.ellipsize(destination, right - x)
            below.draw(image, right - below.width(text), baseline - below.baseline, text, color)
            baseline -= 1.35 * em
            destination = ""
        kind = "departs " if row["live"] else "planned "
        text = " ".join(filter(None, (row["depart"], destination)))
        for scale in (1.0, 0.9, 0.8):
            # smaller, before cutting anything off
            if label.width(kind) + detail.width(text) <= right - x:
                break
            label = detail = TextStyle(scale * em)
        text = detail.ellipsize(text, right - x - label.width(kind))
        x = right - detail.width(text)
        detail.draw(image, x, baseline - detail.baseline, text, color)
        label.draw(image, x - label.width(kind), baseline - label.baseline, kind, color)
        y += height


def _hour_label(hour):
    if hour % 24 == 0:
        return "12am"
    if hour < 12:
        return f"{hour}am"
    return "12pm" if hour == 12 else f"{hour - 12}pm"


def _forecast_height(vw):
    return 5.2 * vw + 1


def _draw_forecast(image, day, box, vw, em, color, dark):
    """One day's icon with its high above its low, centered in the box."""
    x0, y0, x1, y1 = box
    high, low = f"{day['high_f']}°", f"{day['low_f']}°"
    top_style = TextStyle(1.35 * em, bold=True, line_height=1.2)
    low_style = TextStyle(1.15 * em, line_height=1.2)
    size, gap = 4.4 * vw, 0.4 * vw
    x = x0 + (x1 - x0 - size - gap - max(top_style.width(high), low_style.width(low))) / 2
    _draw_icon(image, day["icon_path"], x, (y0 + y1 - size) / 2, size, dark)
    y = (y0 + y1 - top_style.line_height - low_style.line_height) / 2
    top_style.draw(image, x + size + gap, y, high, color)
    low_style.draw(image, x + size + gap, y + top_style.line_height, low, color)


def _draw_grid(image, data, box, vw, color, background):
    left, top, right, bottom = box
    em = 1.35 * vw
    bottom -= 0.85 * em + 2  # room for the end time below the last line
    days = data["days"]
    col_w = (right - left - GUTTER_W) / len(days)
    columns = [left + GUTTER_W + i * col_w for i in range(len(days))]

    header = TextStyle(em, bold=True)
    small = TextStyle(0.85 * em)
    chip = TextStyle(0.90 * em)

    header_bottom = top + 4 + header.line_height + 6 + 1
    most_all_day = max(len(day["all_day_events"]) for day in days)
    chip_h = chip.line_height + 4
    all_day_h = max(20, small.line_height + 1, 2 + most_all_day * (chip_h + 1) + 2 + 1)
    forecast = (data.get("weather") or {}).get("forecast")
    all_day_top = header_bottom + (_forecast_height(vw) if forecast else 0)
    grid_top = all_day_top + all_day_h

    # Row 1: headers
    _fill(image, left, header_bottom - 1, left + GUTTER_W, header_bottom, color)
    for x, day in zip(columns, days):
        if day["is_today"]:
            _fill(image, x, top, x + col_w, header_bottom, TODAY_BLUE)
        _fill(image, x, header_bottom - 1, x + col_w, header_bottom, color)
        _fill(image, x, top, x + 1, header_bottom, color)
        text_x = x + 1 + (col_w - 1 - header.width(day["header"])) / 2
        header.draw(image, text_x, top + 4, day["header"], WHITE if day["is_today"] else color)

    if forecast:
        _fill(image, left, all_day_top - 1, right, all_day_top, color)
        for x, day in zip(columns, forecast):
            _fill(image, x, header_bottom, x + 1, all_day_top, color)
            if day:
                box = (x + 1, header_bottom, x + col_w, all_day_top - 1)
                _draw_forecast(image, day, box, vw, em, color, is_dark(background))

    # Row 2: all-day events
    _fill(image, left, grid_top - 1, left + GUTTER_W, grid_top, color)
    label_x = left + GUTTER_W - 4 - small.width("all-day")
    small.draw(
        image, label_x, all_day_top + (all_day_h - 1 - small.line_height) / 2, "all-day", color
    )
    for x, day in zip(columns, days):
        _fill(image, x, grid_top - 1, x + col_w, grid_top, color)
        _fill(image, x, all_day_top, x + 1, grid_top, color)
        y = all_day_top + 2
        for event in day["all_day_events"]:
            _draw_all_day(image, event, (x + 4, y, x + col_w - 3, y + chip_h), chip)
            y += chip_h + 1

    # Row 3: hours
    total = data["total_hours"]
    marker = data["hour_marker"]
    row_h = (bottom - grid_top) / total
    hour_style = TextStyle(0.85 * em, line_height=1.0)
    for i in range(total):
        hour = data["start_hour"] + i
        y = grid_top + i * row_h
        if hour == data["now_hour"]:
            _draw_now_label(image, left, y, _hour_label(hour), 0.85 * em)
        else:
            hour_style.draw(image, left, y + 1, _hour_label(hour), color)

    # hours are labelled where they start, so the last one needs its end too
    hour_style.draw(image, left, bottom + 1, _hour_label(data["end_hour"]), color)

    if data.get("notes"):
        note = TextStyle(0.85 * em, bold=True, line_height=1.0)
        text = "  ·  ".join(data["notes"])
        note.draw(image, right - note.width(text), bottom + 1, text, color)

    now_visible = 0 <= data["now_hour"] - data["start_hour"] < total
    now_top = grid_top + (data["now_hour"] - data["start_hour"]) * row_h
    for x, day in zip(columns, days):
        if marker == "yellow" and now_visible:
            _fill(image, x + 1, now_top, x + col_w, now_top + row_h, NOW_YELLOW)
        for i in range(1, total + 1):
            line = round(grid_top + i * row_h)
            _fill(image, x + 1, line - 1, x + col_w, line, color)
        _fill(image, x, grid_top, x + 1, bottom, color)

    if marker == "outline" and now_visible:
        # under the events, so it never cuts through their text
        box = (round(columns[0]), round(now_top) - 1, round(right) - 1, round(now_top + row_h) - 1)
        ImageDraw.Draw(image).rectangle(box, outline=NOW_RED, width=4)

    column_h = bottom - grid_top
    for x, day in zip(columns, days):
        for event in day["timed_events"]:
            _draw_timed(image, event, data, (x + 1, grid_top, col_w - 1, column_h), em, color)

    if marker == "line" and now_visible:
        y = round(grid_top + (data["now_time"] - data["start_hour"]) * row_h)
        for x, day in zip(columns, days):
            if day["is_today"]:
                # edged in the background colour, or it would vanish on a red event
                for edge, paint in ((2, background), (0, NOW_RED)):
                    _fill(image, x + 1, y - 1 - edge, x + col_w, y + 2 + edge, paint)
                    size = 11 + 2 * edge
                    corner = (round(x) - size // 2, y - size // 2)
                    dot = Image.new("RGB", (size, size), paint)
                    image.paste(dot, corner, _rounded_mask((size, size), size / 2))


def _draw_now_label(image, left, y, label, size):
    """The current hour's label, as white text on a red pill."""
    style = TextStyle(size, bold=True, line_height=1.0)
    box = (left - 4, y, left + style.width(label) + 4, y + size + 8)
    _paste_box(image, box, NOW_RED, 4, lambda tile, dx, dy: style.draw(
        tile, left - dx, y + 4 - dy, label, WHITE
    ))


def _draw_all_day(image, event, box, style):
    x0, y0, x1, _ = box
    color = ImageColor.getrgb(event["color"])[:3]
    text_color = ImageColor.getrgb(event["text_color"])[:3]

    def content(tile, dx, dy):
        title = style.ellipsize(event["title"], x1 - x0 - 10)
        style.draw(tile, x0 + 5 - dx, y0 + 2 - dy, title, text_color)

    _paste_box(image, box, color, 3, content)


def _draw_timed(image, event, data, column, em, outline):
    col_x, col_y, col_w, col_h = column
    total = data["total_hours"]
    top = (event["start_frac"] - data["start_hour"]) / total
    end = (event["end_frac"] - data["start_hour"]) / total
    if event["real_end_frac"] <= data["start_hour"] or top >= 1:
        return
    shortest = shortest_event(total) / total
    top = min(max(top, 0), 1 - shortest)
    height = max(min(end, 1) - top, shortest)

    x0 = col_x + event["left_pct"] / 100 * col_w + 2
    x1 = x0 + event["width_pct"] / 100 * col_w - 4
    y0 = col_y + top * col_h
    y1 = y0 + height * col_h

    classes = event["width_class"].split()
    size_class = next((c for c in classes if c in EVENT_STYLES), "")
    scale, pad_y, pad_x, line_height = EVENT_STYLES[size_class]
    show_time = not classes

    color = ImageColor.getrgb(event["color"])[:3]
    text_color = ImageColor.getrgb(event["text_color"])[:3]
    title_style = TextStyle(scale * em, bold=True, line_height=line_height)

    def content(tile, dx, dy):
        x, y = x0 + 1 + pad_x, y0 + 1 + pad_y
        if y1 - y0 < title_style.line_height + 2 * (1 + pad_y):
            # only room for one line, so center it and skip the time
            title = title_style.ellipsize(event["title"], x1 - x0 - 2 * (1 + pad_x))
            y = (y0 + y1 - title_style.line_height) / 2
            title_style.draw(tile, x - dx, y - dy, title, text_color)
            return
        text_w = x1 - x0 - 2 * (1 + pad_x)
        lines = title_style.wrap(event["title"], text_w)
        room = max(1, int((y1 - y0) / title_style.line_height))
        if len(lines) > room:
            # end with "…" rather than cut a line in half
            lines[room - 1:] = [title_style.ellipsize(" ".join(lines[room - 1:]), text_w)]
        # give up the padding before giving up a line
        y = min(y, (y0 + y1 - len(lines) * title_style.line_height) / 2)
        for line in lines:
            title_style.draw(tile, x - dx, y - dy, line, text_color)
            y += title_style.line_height
        if show_time:
            time_style = TextStyle(scale * em * 0.88, bold=data["bold_events"], line_height=line_height)
            # leave the time out rather than cut it in half
            if y + 2 + time_style.line_height <= y1:
                time_style.draw(tile, x - dx, y + 2 - dy, event["start_label"], text_color)

    _paste_box(image, (x0, y0, x1, y1), color, 4, content, border=outline)
