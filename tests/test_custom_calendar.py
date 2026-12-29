import sys
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path

import numpy as np
import pytest
import pytz
import requests
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from plugins.custom_calendar import calendar_renderer, custom_calendar, departures
from plugins.custom_calendar.custom_calendar import CustomCalendar, apply_theme

TZ = pytz.timezone("America/New_York")
NOW = TZ.localize(datetime(2026, 12, 28, 17, 0))


@pytest.fixture
def plugin():
    return CustomCalendar({"id": "custom_calendar"})


def ics(*events):
    body = "".join(f"BEGIN:VEVENT\r\nUID:{i}\r\n{e}\r\nEND:VEVENT\r\n" for i, e in enumerate(events))
    return f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:test\r\n{body}END:VCALENDAR\r\n"


def build(plugin, calendars, texts):
    days = plugin.build_days(calendars, texts, NOW, TZ)
    plugin.layout_days(days, 6, 22)
    return days


def titles(plugin, text):
    days = build(plugin, [("url", "#b51a00")], [text])
    return [[e["title"] for e in d["all_day_events"] + d["timed_events"]] for d in days]


def page(days, **weather):
    return {
        "day_name": "Monday", "full_date": "December 28, 2026", "weather": weather or None,
        "days": days, "start_hour": 6, "end_hour": 22, "total_hours": 16, "now_hour": 17, "now_time": 17,
        "hour_marker": "yellow", "bold_events": True,
    }


def test_relevant_events_survive_and_distant_ones_are_cut(plugin):
    text = ics(
        "SUMMARY:Today\r\nDTSTART:20261228T140000Z\r\nDTEND:20261228T150000Z",
        "SUMMARY:Ancient\r\nDTSTART:20190101T140000Z\r\nDTEND:20190101T150000Z",
        "SUMMARY:Far off\r\nDTSTART:20270601T140000Z\r\nDTEND:20270601T150000Z",
        "SUMMARY:Weekly\r\nDTSTART:20190107T140000Z\r\nDTEND:20190107T150000Z\r\nRRULE:FREQ=WEEKLY",
        "SUMMARY:Long trip\r\nDTSTART;VALUE=DATE:20261201\r\nDTEND;VALUE=DATE:20270115",
    )
    trimmed = plugin._drop_distant_events(text, NOW, NOW + timedelta(days=5))
    assert "Ancient" not in trimmed and "Far off" not in trimmed
    assert trimmed.endswith("END:VCALENDAR\r\n")

    result = titles(plugin, text)
    assert sorted(result[0]) == ["Long trip", "Today", "Weekly"]
    assert all(day == ["Long trip"] for day in result[1:])


def test_repeating_events_are_only_cut_when_out_of_view(plugin):
    text = ics(
        "SUMMARY:Finished\r\nDTSTART:20200106T140000Z\r\nDTEND:20200106T150000Z\r\nRRULE:FREQ=WEEKLY;UNTIL=20210101T000000Z",
        "SUMMARY:Ongoing\r\nDTSTART:20200106T140000Z\r\nDTEND:20200106T150000Z\r\nRRULE:FREQ=WEEKLY;UNTIL=20280101T000000Z",
    )
    # Monday's event was moved to a far-off date, so it must not show on Monday
    text = text.replace("END:VCALENDAR", (
        "BEGIN:VEVENT\r\nUID:1\r\nSUMMARY:Moved\r\nRECURRENCE-ID:20261228T140000Z\r\n"
        "DTSTART:20270315T140000Z\r\nDTEND:20270315T150000Z\r\nEND:VEVENT\r\nEND:VCALENDAR"
    ))
    trimmed = plugin._drop_distant_events(text, NOW, NOW + timedelta(days=5))
    assert "Finished" not in trimmed and "Ongoing" in trimmed and "Moved" in trimmed
    assert titles(plugin, text) == [[], [], [], [], []]


def test_unchanged_calendar_is_not_parsed_again(plugin, monkeypatch):
    event = "SUMMARY:{}\r\nDTSTAMP:{}\r\nDTSTART:20261228T140000Z\r\nDTEND:20261228T150000Z"
    parses = []
    parse = plugin._parse_calendar
    monkeypatch.setattr(plugin, "_parse_calendar", lambda *a: parses.append(1) or parse(*a))
    for title, stamp in [("Cache A", "20261228T100000Z"), ("Cache A", "20261228T103000Z"), ("Cache B", "20261228T103000Z")]:
        assert titles(plugin, ics(event.format(title, stamp)))[0] == [title]
    assert len(parses) == 2


def test_failed_download_does_not_hide_other_calendars(plugin):
    text = ics("SUMMARY:Today\r\nDTSTART:20261228T140000Z\r\nDTEND:20261228T150000Z")
    days = build(plugin, [("a", "#ff0000"), ("b", "#0000ff")], [None, text])
    assert [e["title"] for e in days[0]["timed_events"]] == ["Today"]


@pytest.mark.parametrize("size", [(1600, 1200), (1200, 1600), (800, 480), (480, 800), (600, 448)])
@pytest.mark.parametrize("title", [
    "", "   ", "Party 🎉 👨‍👩‍👧", "日本語のとても長い予定のタイトル", "x" * 200, "one\ntwo", "a-b-" * 30, "--",
])
def test_draws_any_title_at_any_size(plugin, size, title):
    text = ics(
        f"SUMMARY:{title.replace(chr(10), chr(92) + 'n')}\r\nDTSTART:20261228T140000Z\r\nDTEND:20261228T150000Z",
        f"SUMMARY:{title.replace(chr(10), chr(92) + 'n')}\r\nDTSTART;VALUE=DATE:20261228",
    )
    days = build(plugin, [("url", "#b51a00")], [text])
    image, _ = calendar_renderer.render_page(size, page(days), {})
    assert image.size == size and image.mode == "RGB"


def test_wrapped_lines_fit_and_keep_all_text():
    style = calendar_renderer.TextStyle(20, bold=True)
    text = "Supercalifragilisticexpialidocious follow-up with everyone"
    lines = style.wrap(text, 120)
    assert all(style.width(line) <= 120 for line in lines)
    assert "".join(lines).replace(" ", "") == text.replace(" ", "")


@pytest.mark.parametrize("settings,direct", [
    ({}, True),
    ({"selectedFrame": "None", "backgroundOption": "color"}, True),
    ({"selectedFrame": "Corner"}, False),
    ({"backgroundOption": "image"}, False),
])
def test_unsupported_styles_use_chromium(settings, direct):
    assert calendar_renderer.supports(settings) is direct


def test_drawing_error_falls_back_to_chromium(plugin, monkeypatch):
    def broken(*args):
        raise ValueError("boom")

    monkeypatch.setattr(calendar_renderer, "render_page", broken)
    monkeypatch.setattr(plugin, "render_image", lambda *args: "from chromium")
    assert plugin.draw((800, 480), {}, {"catMode": "none"}) == "from chromium"


def test_cats_only_move_when_the_rest_of_the_page_changes(plugin, monkeypatch):
    drawn = []

    def new_cats(settings):
        drawn.append(1)
        return Image.new("RGBA", (50, 50), (len(drawn) * 20, 0, 0, 255))

    monkeypatch.setattr(plugin, "get_cat_image", new_cats)

    def refresh(**changes):
        days = build(plugin, [], [])
        data = {**page(days, temp_f=49, feels_like_f=39, humidity=96, condition_text="Rain"), **changes}
        return plugin.draw((1600, 1200), data, {"catMode": "room"}).tobytes()

    first = refresh()
    assert refresh() == first and len(drawn) == 1
    next_hour = refresh(now_hour=18)
    assert next_hour != first and len(drawn) == 2
    warmer = {"temp_f": 50, "feels_like_f": 39, "humidity": 96, "condition_text": "Rain"}
    refresh(now_hour=18, weather=warmer)
    assert len(drawn) == 3


def test_current_hour_is_highlighted_across_all_days(plugin):
    def yellow_columns(hour):
        data = {**page(build(plugin, [], [])), "now_hour": hour}
        image, _ = calendar_renderer.render_page((1600, 1200), data, {})
        pixels = np.array(image)
        return np.flatnonzero((pixels == calendar_renderer.NOW_YELLOW).all(axis=2).any(axis=0))

    columns = yellow_columns(17)
    assert columns.min() < 745 and columns.max() > 1565
    assert not len(yellow_columns(3))  # outside the visible hours


def test_small_weather_changes_keep_the_page_as_it_is(plugin):
    base = {
        "temp_f": 49, "feels_like_f": 39, "humidity": 80, "condition_text": "Rain",
        "icon_path": "53d.png", "rain_hours": [{"label": "5pm", "pct": 60}],
    }

    def shown(rest="same", weather=base):
        return plugin.steady_weather({"weather": weather, "days": rest, "test": "weather"})

    assert shown() == base
    assert shown(weather={**base, "temp_f": 50, "humidity": 85}) == base
    assert shown(weather=None) == base  # a failed download
    # slow drift is measured from what's on screen, so it can't go unnoticed
    warmer = {**base, "temp_f": 51}
    assert shown(weather=warmer) == warmer
    for change in ({"condition_text": "Overcast"}, {"rain_hours": [{"label": "5pm", "pct": 90}]}):
        assert shown(weather={**warmer, **change}) == {**warmer, **change}
    # a redraw for another reason brings the exact reading
    exact = {**base, "humidity": 81}
    assert shown("new event", exact) == exact


def test_grid_and_highlights_survive_on_the_panel(plugin):
    """Lines must stay solid once reduced to the Inky Spectra 6 colours."""
    palette = Image.new("P", (1, 1))
    palette.putpalette([0, 0, 0, 208, 209, 210, 231, 222, 35, 205, 36, 37, 30, 29, 174, 29, 173, 35])
    days = build(plugin, [], [])
    image, _ = calendar_renderer.render_page((1600, 1200), page(days), {})
    panel = np.array(image.quantize(6, palette=palette, dither=Image.Dither.FLOYDSTEINBERG))
    grid = panel[120:1170, 740:1570]
    assert ((grid == 0).mean(axis=1) > 0.95).sum() >= 15  # hour lines
    assert ((grid == 0).mean(axis=0) > 0.95).sum() >= 4  # day lines
    assert ((grid == 2).mean(axis=1) > 0.9).sum() > 50  # yellow hour
    assert (panel[32:68, 742:760] == 4).mean() > 0.95  # today's header


@pytest.mark.parametrize("orientation,red_corner", [(1, (5, 5)), (3, (-6, -6)), (6, (-6, 5)), (8, (5, -6))])
def test_album_photos_are_shown_the_right_way_up(plugin, tmp_path, orientation, red_corner):
    photo = Image.new("RGB", (400, 200), "blue")
    photo.paste("red", (0, 0, 100, 100))
    exif = Image.Exif()
    exif[274] = orientation
    photo.save(tmp_path / "photo.jpg", exif=exif)

    shown = plugin.get_cat_image({"catMode": "album", "albumPath": str(tmp_path)})
    assert shown.size == ((400, 200) if orientation in (1, 3) else (200, 400))
    x, y = (c % size for c, size in zip(red_corner, shown.size))
    red, _, blue, _ = shown.getpixel((x, y))
    assert red > 200 and blue < 60


def test_album_moves_on_only_when_the_page_changes(plugin, tmp_path):
    for name, color in (("a", "red"), ("b", "lime"), ("c", "blue")):
        Image.new("RGB", (300, 200), color).save(tmp_path / f"{name}.png")
    settings = {"catMode": "album", "albumPath": str(tmp_path)}

    def photo(page):
        return plugin.get_picture(settings, page).getpixel((5, 5))[:3]

    assert photo(b"5pm") == photo(b"5pm") == (255, 0, 0)
    assert photo(b"6pm") == photo(b"6pm") == (0, 255, 0)
    assert photo(b"7pm") == (0, 0, 255)


@pytest.mark.parametrize("size,filled", [((300, 200), True), ((200, 300), False), ((300, 300), True), ((900, 100), False)])
def test_photos_are_trimmed_by_a_quarter_at_most(size, filled):
    page_image = Image.new("RGB", (400, 400), "white")
    calendar_renderer.draw_picture(page_image, Image.new("RGB", size, "red"), (0, 0, 300, 240), 0.25)
    red = (np.array(page_image) == (255, 0, 0)).all(axis=2)
    width, height = red.any(axis=0).sum(), red.any(axis=1).sum()
    assert width <= 300 and height <= 240
    assert bool(width >= 298 and height >= 238) is filled
    if not filled:
        kept = (width / height) / (size[0] / size[1])
        assert min(kept, 1 / kept) == pytest.approx(0.75, abs=0.02)


def test_private_links_stay_out_of_the_log(plugin, monkeypatch, caplog):
    class Response:
        status_code = 404
        text = "not a calendar"

        def raise_for_status(self):
            raise requests.HTTPError("404 for url: https://cal.example.com/SECRET.ics", response=self)

    monkeypatch.setattr(requests, "get", lambda *a, **k: Response())
    url = "webcal://cal.example.com/SECRET.ics?key=SECRET"
    assert plugin.download_calendar(url) is None
    assert plugin.fetch_weather({"latitude": "12.3456", "longitude": "65.4321"}, NOW) is None
    build(plugin, [(url, "#ff0000")], ["BEGIN:VCALENDAR\r\nSECRET"])
    assert "cal.example.com" in caplog.text and "HTTP 404" in caplog.text
    assert "SECRET" not in caplog.text and "12.3456" not in caplog.text


def test_short_events_are_tall_enough_to_read(plugin):
    text = ics(
        "SUMMARY:Pill\r\nDTSTART:20261228T140000Z\r\nDTEND:20261228T140500Z",
        "SUMMARY:Half\r\nDTSTART:20261228T150000Z\r\nDTEND:20261228T153000Z",
        "SUMMARY:Next half\r\nDTSTART:20261228T153000Z\r\nDTEND:20261228T160000Z",
        "SUMMARY:Too early\r\nDTSTART:20261228T105500Z\r\nDTEND:20261228T110000Z",
    )
    days = build(plugin, [("url", "#b51a00")], [text])
    events = {e["title"]: e for e in days[0]["timed_events"]}
    assert events["Half"]["width_pct"] == events["Next half"]["width_pct"] == 100

    image, _ = calendar_renderer.render_page((1600, 1200), page(days), {})
    column = (np.array(image)[:, 760] == (0xB5, 0x1A, 0x00)).all(axis=1)
    rows = np.flatnonzero(column)
    pill = rows[rows < 370]
    assert pill.min() > 290  # 9am, so nothing from before 6am is shown
    assert pill.max() - pill.min() >= 28


class Device:
    def get_resolution(self):
        return (1600, 1200)

    def get_config(self, key, default=None):
        return {"orientation": "horizontal", "timezone": "America/New_York"}.get(key, default)


@pytest.mark.parametrize("chosen,used", [
    ("yellow", "yellow"), ("line", "line"), ("outline", "outline"), (None, "yellow"), ("nonsense", "yellow"),
])
@pytest.mark.parametrize("dark", [None, "true"])
def test_every_marker_works_in_both_themes(plugin, monkeypatch, chosen, used, dark):
    seen = {}
    original = plugin.draw

    def spy(dimensions, data, settings):
        data.update(now_hour=17, now_time=17.5 if data["hour_marker"] == "line" else 17)
        seen.update(data)
        return original(dimensions, data, settings)

    monkeypatch.setattr(plugin, "draw", spy)
    settings = {"catMode": "none", "hourMarker": chosen, "darkMode": dark, "textColor": "#000000"}
    pixels = np.array(plugin.generate_image(settings, Device()))
    assert seen["hour_marker"] == used

    paper, ink = ((0, 0, 0), (255, 255, 255)) if dark else ((255, 255, 255), (0, 0, 0))
    assert tuple(pixels[2, 2]) == paper
    assert (pixels[99:1170, 905] == ink).all(axis=1).mean() > 0.85  # a day line

    red = (pixels[120:1170, 745:1565] == calendar_renderer.NOW_RED).all(axis=2)
    yellow = (pixels[120:1170, 745:1565] == calendar_renderer.NOW_YELLOW).all(axis=2)
    assert yellow.any() == (used == "yellow")
    assert red.any() == (used != "yellow")
    if used == "line":
        assert red.any(axis=0)[:150].all() and not red.any(axis=0)[200:].any()  # today only
    if used == "outline":
        assert red.any(axis=0).all()


def test_light_mode_keeps_custom_colors():
    settings = {"backgroundColor": "#fff7e0", "textColor": "#003366"}
    assert apply_theme(settings) == settings
    assert apply_theme({**settings, "darkMode": "true"})["textColor"] == "#ffffff"


def test_room_has_no_holes(plugin):
    room = np.array(plugin.get_cat_image({"catMode": "room"}))[..., 3]
    for row in room[::25]:
        solid = np.flatnonzero(row > 250)
        if len(solid):
            assert (row[solid[0]:solid[-1]] > 200).all()


@pytest.mark.parametrize("color,solid", [
    ("#2563eb", "#1e1dae"), ("#93c5fd", "#1e1dae"), ("#7c3aed", "#1e1dae"),
    ("#b51a00", "#cd2425"), ("#ec4899", "#cd2425"), ("#f97316", "#cd2425"),
    ("#16a34a", "#1dad23"), ("#fde047", "#e7de23"), ("#888888", "#ffffff"), ("#000000", "#ffffff"),
])
def test_event_colors_become_solid_panel_colors(color, solid):
    assert calendar_renderer.solid_color(color, ink="#ffffff") == solid


@pytest.mark.parametrize("value,bold", [(None, True), ("true", True), ("false", False)])
def test_bold_events_can_be_switched_off(plugin, monkeypatch, value, bold):
    seen = {}
    monkeypatch.setattr(plugin, "download_calendar", lambda url: ics(
        "SUMMARY:Daily\r\nDTSTART:20200101T170000Z\r\nDTEND:20200101T190000Z\r\nRRULE:FREQ=DAILY"
    ))
    monkeypatch.setattr(plugin, "draw", lambda dimensions, data, settings: seen.update(data))
    settings = {"calendarURLs[]": ["https://example.com/bold.ics"], "calendarColors[]": ["#2563eb"], "boldEvents": value}
    plugin.generate_image({k: v for k, v in settings.items() if v is not None}, Device())
    assert seen["bold_events"] is bold
    assert seen["days"][1]["timed_events"][0]["color"] == ("#1e1dae" if bold else "#2563eb")


@pytest.mark.parametrize("minute,line_at", [(0, 17), (29, 17), (30, 17.5), (59, 17.5)])
def test_line_moves_every_half_hour(plugin, monkeypatch, minute, line_at):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return tz.localize(datetime(2026, 12, 28, 17, minute))

    seen = {}
    monkeypatch.setattr("plugins.custom_calendar.custom_calendar.datetime", Clock)
    monkeypatch.setattr(plugin, "draw", lambda dimensions, data, settings: seen.update(data))
    plugin.generate_image({"hourMarker": "line"}, Device())
    assert seen["now_time"] == line_at


@pytest.mark.parametrize("marker", ["yellow", "line", "outline"])
def test_every_marker_highlights_the_hour_label(plugin, marker):
    data = {**page(build(plugin, [], [])), "hour_marker": marker}
    image, _ = calendar_renderer.render_page((1600, 1200), data, {})
    gutter = np.array(image)[830:880, 684:726]
    assert (gutter == calendar_renderer.NOW_RED).all(axis=2).sum() > 300


def test_line_stays_visible_on_a_red_event(plugin):
    text = ics("SUMMARY:Dinner\r\nDTSTART:20261228T213000Z\r\nDTEND:20261228T233000Z")
    days = build(plugin, [("url", "#cd2425")], [text])
    data = {**page(days), "hour_marker": "line", "now_time": 17.5}
    image, _ = calendar_renderer.render_page((1600, 1200), data, {})
    column = np.array(image)[:, 890]
    white = np.flatnonzero((column == 255).all(axis=1))
    line = [y for y in white if 850 < y < 880]
    assert len(line) == 4 and line[2] - line[1] == 4  # two edges around a 3 pixel line


def forecast_reply(current=61, hourly=lambda hour: 61, pct=60):
    """An Open-Meteo reply starting at midnight on NOW's date."""
    midnight = NOW.replace(hour=0, tzinfo=None)
    hours = range(120)
    return {
        "current": {"temperature_2m": 49.4, "apparent_temperature": 39, "weather_code": current,
                    "is_day": 0, "relative_humidity_2m": 80},
        "hourly": {
            "time": [(midnight + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M") for h in hours],
            "precipitation_probability": [pct] * 120, "temperature_2m": [float(h) for h in hours],
            "weather_code": [hourly(h) for h in hours], "is_day": [1] * 120,
        },
        "daily": {
            "time": [(midnight + timedelta(days=d)).strftime("%Y-%m-%d") for d in range(5)],
            "weather_code": [61, 3, 0, 75, None], "temperature_2m_max": [52, 48, 45, 34, None],
            "temperature_2m_min": [41, 36, 33, 27, None],
        },
    }


def serve_weather(monkeypatch, reply):
    asked = []

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return reply

    monkeypatch.setattr(requests, "get", lambda url, **k: asked.append(url) or Response())
    return asked


PLACE = {"latitude": "40", "longitude": "-100"}


def test_weather_uses_local_hours_and_days(plugin, monkeypatch):
    asked = serve_weather(monkeypatch, forecast_reply())
    weather = plugin.fetch_weather(PLACE, NOW)
    assert "timezone=America/New_York" in asked[0]
    assert [h["label"] for h in weather["rain_hours"]] == ["5pm", "6pm", "7pm", "8pm", "9pm", "10pm", "11pm", "12am"]
    assert [(h["label"], h["hour_f"]) for h in weather["next_hours"]] == [("6pm", 18), ("8pm", 20), ("10pm", 22), ("12am", 24)]
    assert [day and day["high_f"] for day in weather["forecast"]] == [52, 48, 45, 34, None]
    assert (weather["high_f"], weather["low_f"]) == (52, 41)
    for icon in [weather["icon_path"]] + [d["icon_path"] for d in weather["forecast"] if d]:
        assert Path(icon).exists()


@pytest.mark.parametrize("current,hourly,text", [
    (61, lambda h: 61 if h < 22 else 3, "Rain until 10pm"),
    (75, lambda h: 73, "Snow all day"),
    (3, lambda h: 95 if h >= 20 else 3, "Storms from 8pm"),
    (3, lambda h: 61 if h >= 40 else 3, "Overcast"),  # too far off to mention
    (0, lambda h: 61 if h < 17 else 0, "Clear sky"),  # already over
])
def test_sentence_says_when_rain_starts_or_stops(plugin, monkeypatch, current, hourly, text):
    serve_weather(monkeypatch, forecast_reply(current, hourly))
    assert plugin.fetch_weather(PLACE, NOW)["summary"] == text


@pytest.mark.parametrize("layout", ["classic", "classic_rain", "sentence", "rain", "compact", "hours", "beside", "range", "advice", "graph", "nonsense", None])
@pytest.mark.parametrize("dark", [None, "true"])
@pytest.mark.parametrize("pct,current", [(60, 61), (0, 99)])
def test_every_weather_layout_draws(plugin, monkeypatch, layout, dark, pct, current):
    serve_weather(monkeypatch, forecast_reply(current, pct=pct))
    monkeypatch.setattr(plugin, "render_image", lambda *a, **k: pytest.fail("fell back to Chromium"))
    settings = {**PLACE, "catMode": "none", "weatherLayout": layout, "darkMode": dark}

    def draw(**extra):
        return np.array(plugin.generate_image({**settings, **extra}, Device()))

    plain, forecast = draw(), draw(showForecast="true")
    paper = plain[2, 2]
    assert (plain[190:300, 30:650] != paper).any()  # weather is there
    assert (plain[:, 659:673] == paper).all()  # and stays clear of the dividing line
    # the forecast changes only the calendar, and the last hour still fits
    assert (plain[:, :674] == forecast[:, :674]).all()
    assert (plain[:, 674:] != forecast[:, 674:]).any()
    assert (forecast[1155:1165, 750:1560] != paper).all(axis=(1, 2)).any()


@pytest.mark.parametrize("codes,feels,advice", [
    ([3, 61, 95], 70, "Watch out for storms"),
    ([3, 61], 20, "Bring an umbrella"),
    ([73, 61], 20, "Bundle up for snow"),
    ([3, 0], 20, "Wear a warm coat"),
    ([0], 75, "Enjoy the weather"),
    ([0], 95, "Stay cool, drink water"),
])
def test_advice_fits_the_weather(plugin, codes, feels, advice):
    assert plugin._advise(codes, feels) == advice


def test_long_day_and_temperature_do_not_touch():
    weather = {"temp_f": 102, "feels_like_f": 110, "low_f": 80, "high_f": 104, "summary": "Clear sky", "icon_path": None}
    data = {**page([]), "day_name": "Wednesday", "weather": weather, "weather_layout": "beside"}
    image = Image.new("RGB", (1600, 1200), "white")
    calendar_renderer._draw_left(image, data, False, (29, 29, 677, 1181), 16, (0, 0, 0), False)
    empty = (np.array(image)[45:100, 350:560] == 255).all(axis=(0, 2))
    widest = max(len(run) for run in "".join("x" if e else " " for e in empty).split())
    assert widest >= 20


def test_range_dot_stays_on_the_bar():
    def dot(temp, low=40, high=60):
        weather = {"temp_f": temp, "low_f": low, "high_f": high, "summary": "Rain", "icon_path": None}
        data = {**page([]), "weather": weather, "weather_layout": "range"}
        image = Image.new("RGB", (1600, 1200), "white")
        calendar_renderer._draw_left(image, data, False, (29, 29, 677, 1181), 16, (0, 0, 0), False)
        red = (np.array(image) == calendar_renderer.NOW_RED).all(axis=2)
        return np.flatnonzero(red.any(axis=0)).mean()

    assert dot(40) < dot(50) < dot(60)
    assert dot(30) == dot(40) and dot(70) == dot(60)  # past today's range
    assert dot(50, 50, 50) == pytest.approx(dot(50), abs=2)


def test_only_visible_weather_changes_redraw(plugin, monkeypatch):
    seen = []
    monkeypatch.setattr(plugin, "draw", lambda size, data, settings: seen.append(data["weather"]))

    def refresh(layout, forecast, reply):
        serve_weather(monkeypatch, reply)
        plugin.generate_image({**PLACE, "weatherLayout": layout, "showForecast": forecast}, Device())
        return seen[-1]

    before, humid, colder = forecast_reply(), forecast_reply(), forecast_reply()
    humid["current"]["relative_humidity_2m"] = 20
    colder["daily"]["temperature_2m_max"][3] = 25
    slightly = forecast_reply()
    slightly["daily"]["temperature_2m_max"][3] = 35

    shown = refresh("compact", None, before)
    assert refresh("compact", None, humid) == refresh("compact", None, colder) == shown
    assert refresh("classic", None, before) != refresh("classic", None, humid)
    shown = refresh("compact", "true", before)
    assert refresh("compact", "true", slightly) == shown
    assert refresh("compact", "true", colder) != shown


def event(title, start, end):
    """An event in local time, given as day of the month and time."""
    return (
        f"SUMMARY:{title}\r\nDTSTART;TZID=America/New_York:202612{start}00"
        f"\r\nDTEND;TZID=America/New_York:202612{end}00"
    )


@pytest.mark.parametrize("hour,events,settings,expected", [
    (17, [], {}, (6, 22)),
    (22, [], {}, (6, 23)),
    (23, [], {}, (6, 24)),
    (2, [], {}, (2, 22)),
    (17, [("29T0430", "29T0700")], {}, (4, 22)),
    (17, [("30T2200", "30T2230")], {}, (6, 23)),
    (17, [("30T2000", "31T0000")], {}, (6, 24)),
    (17, [("29T0900", "31T1500")], {}, (6, 22)),  # a trip doesn't show every night
    (17, [("29T2300", "30T0200")], {}, (6, 24)),
    (17, [], {"startHour": "0", "endHour": "24"}, (0, 24)),
    (20, [], {"startHour": "20", "endHour": "8"}, (20, 21)),
    (22, [("29T0430", "29T0700")], {"timeMode": "rolling", "hoursDisplay": "8"}, (16, 24)),
    (12, [], {"timeMode": "rolling", "hoursDisplay": "8"}, (8, 16)),
    (2, [], {"timeMode": "rolling", "hoursDisplay": "8"}, (0, 8)),
])
def test_range_stretches_to_what_matters(plugin, hour, events, settings, expected):
    text = ics(*(event("Event", *times) for times in events))
    days = plugin.build_days([("url", "#ff0000")], [text], NOW, TZ)
    now = NOW.replace(hour=hour)
    assert plugin.visible_hours({"startHour": "6", "endHour": "22", **settings}, now, days) == expected


def test_events_up_to_midnight_are_shown(plugin):
    text = ics(event("Party", "28T2000", "29T0000"), event("Overnight", "29T2100", "30T0200"))
    days = build(plugin, [("url", "#ff0000")], [text])
    assert [e["title"] for e in days[0]["timed_events"]] == ["Party"]
    assert days[1]["timed_events"][0]["end_frac"] == 24
    image, _ = calendar_renderer.render_page((1600, 1200), page(days), {})
    assert (np.array(image)[1000:1150, 760:900] == (255, 0, 0)).all(axis=2).any()


def test_hidden_events_take_up_no_room(plugin):
    text = ics(event("Hidden", "28T0500", "28T0530"), event("Visible", "28T0500", "28T0700"))
    shown = build(plugin, [("url", "#ff0000")], [text])[0]["timed_events"]
    assert [(e["title"], e["width_pct"]) for e in shown] == [("Visible", 100)]


@pytest.mark.parametrize("end,label", [(22, "10pm"), (24, "12am")])
def test_end_time_is_labelled(plugin, monkeypatch, end, label):
    drawn = []
    original = calendar_renderer.TextStyle.draw
    monkeypatch.setattr(calendar_renderer.TextStyle, "draw",
                        lambda self, image, x, y, text, color: drawn.append((text, y)) or original(self, image, x, y, text, color))
    data = {**page(build(plugin, [], [])), "end_hour": end, "total_hours": end - 6}
    calendar_renderer.render_page((1600, 1200), data, {})
    text, y = drawn[-1] if drawn[-1][0] == label else [d for d in drawn if d[0] == label][-1]
    assert text == label and 1150 < y < 1182


def test_preview_leaves_the_real_page_alone(plugin, tmp_path, monkeypatch):
    for name, color in (("a.png", "red"), ("b.png", "lime"), ("c.png", "blue")):
        Image.new("RGB", (400, 300), color).save(tmp_path / name)
    downloads = []
    monkeypatch.setattr(plugin, "download_calendar", lambda url: downloads.append(url) or ics())
    monkeypatch.setattr(plugin, "render_image", lambda *a, **k: pytest.fail("used Chromium"))
    settings = {"catMode": "album", "albumPath": str(tmp_path), "calendarURLs[]": ["webcal://a/b.ics"],
                "calendarColors[]": ["#ff0000"]}

    def photo(image):
        return image.getpixel((200, 1000))

    first = plugin.generate_image(settings, Device())
    state = (tmp_path / ".album_state.json").read_text()
    downloads.clear()
    caches = [dict(cache) for cache in (custom_calendar._weather_cache, custom_calendar._picture_cache)]

    dark = plugin.generate_preview({**settings, "darkMode": "true"}, Device())
    other = plugin.generate_preview({**settings, "hourMarker": "outline"}, Device())
    assert photo(dark) == photo(other) == photo(first)
    assert dark.getpixel((2, 2)) == (0, 0, 0)
    assert len(downloads) == 1  # reused by the second preview
    assert (tmp_path / ".album_state.json").read_text() == state
    assert caches == [custom_calendar._weather_cache, custom_calendar._picture_cache]

    with pytest.raises(custom_calendar.PreviewUnavailable):
        plugin.generate_preview({**settings, "selectedFrame": "Corner"}, Device())


def test_preview_retries_failed_downloads(plugin, monkeypatch):
    replies = [None, ics()]
    monkeypatch.setattr(plugin, "download_calendar", lambda url: replies.pop(0))
    settings = {"catMode": "none", "calendarURLs[]": ["webcal://fails/once.ics"], "calendarColors[]": ["#ff0000"]}
    plugin.generate_preview(settings, Device())
    plugin.generate_preview(settings, Device())
    assert replies == []


def test_changing_a_color_applies_without_parsing_again(plugin, monkeypatch):
    text = ics(event("Lunch", "28T1200", "28T1300"))
    first = build(plugin, [("url-color", "#cd2425")], [text])
    monkeypatch.setattr(plugin, "_parse_calendar", lambda *a: pytest.fail("parsed again"))
    second = build(plugin, [("url-color", "#e7de23")], [text])
    assert [d[0]["timed_events"][0][k] for d in (first, second) for k in ("color", "text_color")] == [
        "#cd2425", "#ffffff", "#e7de23", "#000000"]


def test_preview_route():
    flask = pytest.importorskip("flask")
    from blueprints import plugin as routes
    from plugins.plugin_registry import PLUGIN_CLASSES

    class Config(Device):
        def get_plugin(self, plugin_id):
            return {"id": plugin_id} if plugin_id in PLUGIN_CLASSES else None

        def get_config(self, key, default=None):
            return {"image_settings": {"contrast": 1.5}}.get(key) or super().get_config(key, default)

    app = flask.Flask(__name__)
    app.register_blueprint(routes.plugin_bp)
    app.config["DEVICE_CONFIG"] = Config()
    PLUGIN_CLASSES.update(custom_calendar=CustomCalendar({"id": "custom_calendar"}), other=object())
    client = app.test_client()
    form = {"plugin_id": "custom_calendar", "catMode": "none"}

    normal = client.post("/preview/custom_calendar", data=form)
    assert normal.status_code == 200 and normal.mimetype == "image/jpeg"
    screen = client.post("/preview/custom_calendar", data={**form, "previewColors": "screen"})
    image = Image.open(BytesIO(screen.data))
    assert image.size == (1600, 1200) and len(image.convert("RGB").getcolors()) <= 6
    framed = client.post("/preview/custom_calendar", data={**form, "selectedFrame": "Corner"})
    assert framed.status_code == 400 and "previewed" in framed.json["error"]
    assert client.post("/preview/other").status_code == client.post("/preview/missing").status_code == 404


@pytest.mark.parametrize("title,expected", [
    ("Check plants and aquarium", ["Check plants", "and aquarium"]),
    ("Check plants and aquarium and the garden", ["Check plants", "and aquarium…"]),
])
def test_titles_are_never_cut_in_half(plugin, monkeypatch, title, expected):
    """Even with the shorter rows of a stretched range."""
    drawn = []
    original = calendar_renderer.TextStyle.draw

    def spy(self, image, x, y, text, color):
        if image.size[0] < 200:  # an event's own box
            drawn.append((text, y >= 0 and y + self.line_height <= image.height + 1))
        return original(self, image, x, y, text, color)

    monkeypatch.setattr(calendar_renderer.TextStyle, "draw", spy)
    days = build(plugin, [("url", "#cd2425")], [ics(event(title, "28T0900", "28T1000"))])
    forecast = [{"icon_path": None, "high_f": 50, "low_f": 40}] * 5
    data = {**page(days), "end_hour": 24, "total_hours": 18, "hour_marker": "yellow",
            "weather": {"temp_f": 49, "feels_like_f": 39, "condition_text": "Rain", "icon_path": None,
                        "rain_hours": [], "forecast": forecast}, "weather_layout": "rain"}
    calendar_renderer.render_page((1600, 1200), data, {})
    titles = [d for d in drawn if d[0] != "5pm"]
    assert [text for text, _ in titles] == expected and all(fits for _, fits in titles)


TRAINS = {
    "catMode": "trains", "trainRoute": "Red", "trainStop": "place-pktrm", "trainDirection": "0", "trainWalk": "7",
    "trainRouteName": "Red Line", "trainStopName": "Park Street", "trainColor": "DA291C",
}
MORNING = TZ.localize(datetime(2026, 12, 28, 8, 0, 30))


def serve_mbta(monkeypatch, live=(), planned=(), alerts=(), down=False):
    """Each departure is (time, trip) or (time, trip, extra attributes)."""
    def reply(items):
        return {
            "data": [{"attributes": {"departure_time": time and f"2026-12-28T{time}:00-05:00", **(extra[0] if extra else {})},
                      "relationships": {"trip": {"data": {"id": trip}}}} for time, trip, *extra in items],
            "included": [{"type": "trip", "id": trip, "attributes": {"headsign": "Ashmont"}} for _, trip, *_ in items],
        }

    replies = {
        "predictions": reply(live), "schedules": reply(planned),
        "alerts": {"data": [{"attributes": a} for a in alerts]},
    }

    def get(path, **params):
        if down:
            raise requests.ConnectionError("SECRET")
        return replies[path]

    monkeypatch.setattr(departures, "_get", get)


def test_only_departures_you_can_reach_are_listed(monkeypatch):
    serve_mbta(monkeypatch, live=[
        ("08:05", "too-soon"), ("08:08", "barely"), ("08:20", "a"), (None, "ends-here"),
        ("08:22", "gone", {"schedule_relationship": "CANCELLED"}),
    ], planned=[("08:19", "a"), ("08:22", "gone"), ("08:30", "b"), ("08:40", "c", {"pickup_type": 1})])
    found = departures.fetch(TRAINS, MORNING)
    assert [(r["leave"], r["depart"], r["live"]) for r in found["rows"]] == [("8:13", "8:20", True), ("8:23", "8:30", False)]
    assert found["rows"][0]["to"] == "Ashmont" and found["as_of"] == "8:00"


def test_only_alerts_that_matter_are_shown(monkeypatch):
    def alert(header, effect, severity=5, **entity):
        return {"header": header, "effect": effect, "severity": severity, "informed_entity": [{"route": "Red", **entity}]}

    serve_mbta(monkeypatch, alerts=[
        alert("Parking", "PARKING_ISSUE", 9), alert("Elsewhere", "STATION_CLOSURE", 9, stop="place-alfcl"),
        alert("Other way", "DELAY", 9, direction_id=1), alert("Small", "DELAY", 3),
        alert("Big", "DELAY", 7, stop="place-pktrm", direction_id=0),
    ])
    assert departures.fetch(TRAINS, MORNING)["alert"] == "Big"


def test_departures_hold_steady_and_outlast_an_outage(monkeypatch, caplog):
    departures._shown.clear()

    def shown(now=MORNING, **mbta):
        serve_mbta(monkeypatch, **mbta)
        return departures.steady(TRAINS, departures.fetch(TRAINS, now), now)

    first = shown(live=[("08:20", "a"), ("08:30", "b")])
    later = MORNING + timedelta(minutes=5)
    assert shown(later, live=[("08:21", "a"), ("08:30", "b")]) == first
    assert shown(later, live=[("08:24", "a"), ("08:30", "b")])["rows"][0]["depart"] == "8:24"
    # the first has gone by the time of the outage
    out = shown(MORNING + timedelta(minutes=18), down=True)
    assert [r["depart"] for r in out["rows"]] == ["8:30"] and out["as_of"] == "8:05"
    out = shown(MORNING + timedelta(minutes=30), down=True)
    assert out["rows"] == [] and "MBTA" in out["note"]
    assert "SECRET" not in caplog.text


@pytest.mark.parametrize("dark", [None, "true"])
def test_departures_fill_the_bottom_panel(plugin, tmp_path, monkeypatch, dark):
    departures._shown.clear()
    Image.new("RGB", (400, 300), "lime").save(tmp_path / "a.png")
    serve_mbta(monkeypatch, live=[("08:20", "a"), ("08:30", "b")], alerts=[
        {"header": "Delays of about 15 minutes " * 6, "effect": "DELAY", "severity": 5, "informed_entity": [{"route": "Red"}]}])
    monkeypatch.setattr(plugin, "render_image", lambda *a, **k: pytest.fail("used Chromium"))
    settings = {**TRAINS, "albumPath": str(tmp_path), "darkMode": dark}
    setup = plugin._setup
    monkeypatch.setattr(plugin, "_setup", lambda *a: (*setup(*a)[:3], MORNING))

    def draw(method="generate_image", **extra):
        return np.array(getattr(plugin, method)({**settings, **extra}, Device()))[:, :674]

    def has(image, color):
        return (np.abs(image.astype(int) - color).max(axis=2) < 12).sum() > 2000

    for image in (draw(), draw("generate_preview")):
        assert has(image, calendar_renderer.NOW_RED) and has(image, calendar_renderer.NOW_YELLOW)
        assert not has(image, (0, 255, 0))
    assert not (tmp_path / ".album_state.json").exists()  # the album keeps its place
    assert has(draw(catMode="album"), (0, 255, 0))
    draw(trainStop="")  # nothing chosen yet


def test_departures_fill_in_the_browser_version(plugin, monkeypatch):
    departures._shown.clear()
    serve_mbta(monkeypatch, live=[("08:20", "a")])
    pages = []
    monkeypatch.setattr(plugin, "render_image", lambda size, html, css, data: pages.append(
        plugin.env.get_template(html).render({**data, "font_faces": [], "style_sheets": []})) or Image.new("RGB", size))
    setup = plugin._setup
    monkeypatch.setattr(plugin, "_setup", lambda *a: (*setup(*a)[:3], MORNING))
    plugin.generate_image({**TRAINS, "selectedFrame": "Corner"}, Device())
    assert "Leave by <b>8:13</b>" in pages[0] and "departs 8:20 to Ashmont" in pages[0]


@pytest.mark.parametrize("route,shown", [("Green-B", True), ("Green-E", True), ("Red", False), ("66", False), ("../x", False), ("", False)])
def test_green_line_shows_its_train_above_the_times(monkeypatch, route, shown):
    serve_mbta(monkeypatch, live=[("08:20", "a")])
    found = departures.fetch({**TRAINS, "trainRoute": route, "trainColor": "00843D"}, MORNING)
    assert bool(found["picture"]) == shown
    image = Image.new("RGB", (1600, 1200), "white")
    calendar_renderer.draw_departures(image, found, (29, 588, 658, 1173), {})
    banner = (np.array(image)[:, 40] == calendar_renderer.PANEL_GREEN).all(axis=1)
    assert (np.flatnonzero(banner).min() > 730) == shown
    # the picture has no background of its own
    assert (np.array(image)[588:600, 170:330] == 255).all() == shown


@pytest.fixture
def outage(plugin, monkeypatch):
    """Draw the page at a given time, with or without a connection."""
    custom_calendar._last_good.clear()
    seen = []
    monkeypatch.setattr(plugin, "draw", lambda size, data, settings: seen.append(data))
    real_setup, clock = plugin._setup, [NOW]
    monkeypatch.setattr(plugin, "_setup", lambda *a: (*real_setup(*a)[:3], clock[0]))
    text = ics(event("Dinner", "28T1900", "28T2000"), event("Later", "02T1200", "02T1300").replace("202612", "202701"))

    def get(url, **kwargs):
        if isinstance(clock[1], Exception):
            raise clock[1]

        class Reply:
            text = clock[1] or ""
            raise_for_status = staticmethod(lambda: None)
            json = staticmethod(forecast_reply)

        Reply.text = clock[1] if clock[1] is not None else calendar
        return Reply

    calendar = text
    clock.append(None)
    monkeypatch.setattr(requests, "get", get)

    def refresh(now, reply=None):
        clock[:] = [now, reply]
        plugin.generate_image({**PLACE, "calendarURLs[]": ["https://outage/a.ics"], "calendarColors[]": ["#ff0000"],
                               "weatherLayout": "rain"}, Device())
        data = seen[-1]
        titles = [e["title"] for d in data["days"] for e in d["timed_events"]]
        return titles, data["weather"], data["notes"]

    return refresh


DOWN = requests.Timeout("SECRET")


def test_last_good_weather_and_events_outlast_an_outage(outage, caplog):
    titles, weather, notes = outage(NOW)
    assert titles == ["Dinner"] and weather and notes == []

    # the hour changes during the outage, which used to lose the weather
    titles, weather, notes = outage(NOW + timedelta(minutes=59), DOWN)
    assert titles == ["Dinner"] and weather["temp_f"] == 49 and notes == []
    titles, weather, notes = outage(NOW + timedelta(hours=2), DOWN)
    assert titles == ["Dinner"] and notes == ["Weather as of 5pm", "Calendar as of 5pm"]
    assert weather["rain_hours"][0]["label"] == "7pm"  # no hours gone by

    # the next day: old weather is dropped, and a day further on is shown
    titles, weather, notes = outage(NOW + timedelta(days=1), DOWN)
    assert titles == ["Later"] and weather is None and notes == ["Calendar as of Mon 5pm"]
    # back again
    titles, weather, notes = outage(NOW + timedelta(days=1, hours=1))
    assert titles == ["Later"] and weather and notes == []
    assert "SECRET" not in caplog.text


def test_a_page_that_is_not_a_calendar_does_not_wipe_the_events(outage):
    outage(NOW)
    assert outage(NOW, "<html>Please sign in</html>")[0] == ["Dinner"]
    # but an empty calendar is a real answer
    assert outage(NOW, ics())[0] == []


def test_notes_are_drawn_below_the_calendar(plugin):
    def drawn(notes):
        data = {**page(build(plugin, [], [])), "end_hour": 22, "notes": notes}
        return np.array(calendar_renderer.render_page((1600, 1200), data, {})[0])

    changed = np.argwhere((drawn([]) != drawn(["Weather as of 5pm", "Calendar as of Mon 5pm"])).any(axis=2))
    assert changed[:, 0].min() > 1160 and changed[:, 1].min() > 1000 and changed[:, 1].max() < 1572


def test_incomplete_weather_counts_as_a_failure(plugin, monkeypatch):
    custom_calendar._last_good.clear()
    serve_weather(monkeypatch, forecast_reply())
    good = plugin.fetch_weather(PLACE, NOW)
    serve_weather(monkeypatch, {"error": "busy"})
    assert plugin.fetch_weather(PLACE, NOW) == good


@pytest.mark.parametrize("second,times_named", [("Union Square", 1), ("Government Center", 2)])
def test_a_shared_destination_is_named_once(monkeypatch, second, times_named):
    serve_mbta(monkeypatch, live=[("10:23", "a")], planned=[("10:45", "b")])
    get = departures._get

    def named(path, **params):
        reply = get(path, **params)
        for item in reply.get("included", []):
            item["attributes"]["headsign"] = "Union Square" if item["id"] == "a" else second
        return reply

    monkeypatch.setattr(departures, "_get", named)
    found = departures.fetch({**TRAINS, "trainRoute": "Green-D"}, MORNING.replace(hour=10))
    drawn = []
    original = calendar_renderer.TextStyle.draw
    monkeypatch.setattr(calendar_renderer.TextStyle, "draw", lambda self, image, x, y, text, color: (
        drawn.append(text), original(self, image, x, y, text, color))[1])
    calendar_renderer.draw_departures(Image.new("RGB", (1600, 1200), "white"), found, (29, 588, 658, 1173), {})
    assert drawn[0] == "Red Line · Park Street"
    assert sum("to " in text for text in drawn) == times_named and "to Union Square" in drawn
    assert not any("…" in text for text in drawn) and "planned " in drawn
