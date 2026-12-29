import logging
import math
import os
import io
import json
import base64
import hashlib
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, date
from urllib.parse import quote, urlsplit

import numpy as np
import pytz
import requests
import icalendar
import recurring_ical_events
from PIL import Image, ImageColor, ImageOps

from plugins.base_plugin.base_plugin import BasePlugin
from plugins.custom_calendar import calendar_renderer, departures
from utils.app_utils import resolve_path

_events_cache = {}  # {url: (fingerprint, events)}
_weather_cache = {}  # {fingerprint of the page without weather: weather shown}
_picture_cache = {}  # {page fingerprint: picture}, most recent last
_last_rows = {}  # {sprite sheet path: row last shown}, to avoid repeats
_sprite_cache = {}  # {filepath: [(col, row), ...]}
_last_good = {}  # {("weather", lat, lon) or ("calendar", url): (when, download)}
_preview_cache = {}  # {what: (when it was fetched, value)}
_draw_lock = threading.Lock()  # a preview and a refresh share the loaded fonts

PREVIEW_CACHE_SECONDS = 600
WEATHER_LASTS = timedelta(hours=6)  # after that it says more about the past
WORTH_NOTING = timedelta(hours=1)

logger = logging.getLogger(__name__)

OPEN_METEO_URL = (
    "https://api.open-meteo.com/v1/forecast"
    "?latitude={lat}&longitude={lon}"
    "&current=temperature_2m,apparent_temperature,weather_code,is_day,relative_humidity_2m"
    "&hourly=precipitation_probability,temperature_2m,weather_code,is_day"
    "&daily=weather_code,temperature_2m_max,temperature_2m_min"
    # without a timezone the hours come back in GMT
    "&temperature_unit=fahrenheit&forecast_days=5&timezone={timezone}"
)

WMO_DESCRIPTIONS = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Foggy", 48: "Icy fog",
    51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle",
    56: "Light freezing drizzle", 57: "Freezing drizzle",
    61: "Slight rain", 63: "Rain", 65: "Heavy rain",
    66: "Light freezing rain", 67: "Freezing rain",
    71: "Slight snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Slight showers", 81: "Showers", 82: "Violent showers",
    85: "Slight snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm w/ hail", 99: "Thunderstorm w/ heavy hail",
}


def describe_failure(error):
    """Summarise an error without its message, which can contain a private URL.

    The log can be downloaded by anyone on the network.
    """
    status = getattr(getattr(error, "response", None), "status_code", None)
    return f"{type(error).__name__} (HTTP {status})" if status else type(error).__name__


def site_name(url):
    try:
        return urlsplit(url).hostname or "unknown site"
    except ValueError:
        return "unknown site"


class PreviewUnavailable(Exception):
    """The settings can't be previewed. The message is shown to the user."""


HOUR_MARKERS = ("yellow", "line", "outline")

# What each weather layout shows. The rest is dropped, so that a change nobody
# can see doesn't redraw the screen. The first layout is the default.
WEATHER_LAYOUTS = {
    "classic": ("temp_f", "feels_like_f", "humidity", "condition_text", "icon_path", "rain_hours"),
    "classic_rain": ("temp_f", "feels_like_f", "condition_text", "icon_path", "rain_hours"),
    "sentence": ("temp_f", "feels_like_f", "high_f", "low_f", "summary", "icon_path"),
    "rain": ("temp_f", "feels_like_f", "condition_text", "icon_path", "rain_hours"),
    "compact": ("temp_f", "feels_like_f", "summary", "icon_path"),
    "hours": ("temp_f", "feels_like_f", "condition_text", "next_hours"),
    "beside": ("temp_f", "feels_like_f", "high_f", "low_f", "summary", "icon_path"),
    "range": ("temp_f", "high_f", "low_f", "summary", "icon_path"),
    "advice": ("temp_f", "feels_like_f", "summary", "icon_path", "advice"),
    "graph": ("temp_f", "feels_like_f", "summary", "graph_hours"),
}

# Smallest difference worth redrawing the screen for. Anything else counts at once.
WEATHER_STEPS = {
    "temp_f": 2, "feels_like_f": 4, "humidity": 15, "pct": 20, "high_f": 3, "low_f": 3, "hour_f": 3,
}


def precipitation(code):
    """What a weather code means is falling, or None when it's dry."""
    if code is None or code < 51:
        return None
    if code >= 95:
        return "Storms"
    return "Snow" if code in (71, 73, 75, 77, 85, 86) else "Rain"


def apply_theme(settings):
    """Dark mode takes priority over the colours picked under Style."""
    if settings.get("darkMode") != "true":
        return settings
    dark = {"backgroundOption": "color", "backgroundColor": "#000000", "textColor": "#ffffff"}
    return {**settings, **dark}


class CustomCalendar(BasePlugin):

    def generate_settings_template(self):
        template_params = super().generate_settings_template()
        template_params['style_settings'] = True
        return template_params

    def generate_image(self, settings, device_config):
        settings, dimensions, tz, now = self._setup(settings, device_config)

        started = time.monotonic()
        urls = [url for url, _ in self.get_calendars(settings)]
        # The downloads mostly wait on the network, so run them side by side.
        show_trains = departures.is_chosen(settings)
        with ThreadPoolExecutor(max_workers=4) as pool:
            trains_job = pool.submit(departures.fetch, settings, now) if show_trains else None
            weather_job = pool.submit(self.fetch_weather, settings, now)
            calendar_jobs = [pool.submit(self._download_nearby, url, now, tz) for url in urls]
            weather = weather_job.result()
            calendar_texts = [job.result() for job in calendar_jobs]
        downloaded = time.monotonic()

        template_params = self._page_data(settings, now, tz, weather, calendar_texts)
        if trains_job:
            template_params["trains"] = departures.steady(settings, trains_job.result(), now)
        template_params["weather"] = self.steady_weather(template_params)
        parsed = time.monotonic()

        image = self.draw(dimensions, template_params, settings)
        logger.info(
            "Calendar timings: downloads %.1fs, events %.1fs, drawing %.1fs",
            downloaded - started, parsed - downloaded, time.monotonic() - parsed,
        )
        return image

    def generate_preview(self, settings, device_config):
        """Draw the page for the settings form, without affecting the next refresh.

        Downloads and the picture are kept for a while, so that trying out
        options is quick. The album stays on the photo it last showed.
        """
        settings, dimensions, tz, now = self._setup(settings, device_config)
        if not calendar_renderer.supports(settings):
            raise PreviewUnavailable("Frames and background images can't be previewed.")

        for key in [k for k, (when, _) in _preview_cache.items()
                    if time.monotonic() - when > PREVIEW_CACHE_SECONDS]:
            _preview_cache.pop(key, None)

        def remember(key, fetch, *args):
            if key not in _preview_cache:
                value = fetch(*args)
                if value is None:  # failed, so try again next time
                    return None
                _preview_cache[key] = (time.monotonic(), value)
            return _preview_cache[key][1]

        place = settings.get("latitude"), settings.get("longitude")
        hour = now.strftime("%Y-%m-%d %H")
        urls = [url for url, _ in self.get_calendars(settings)]
        show_trains = departures.is_chosen(settings)
        trains_key = "trains", now.strftime("%H:%M"), *(settings.get(key) for key in departures.SETTINGS)
        with ThreadPoolExecutor(max_workers=4) as pool:
            trains_job = pool.submit(remember, trains_key, departures.fetch, settings, now) if show_trains else None
            weather_job = pool.submit(remember, ("weather", place, hour), self.fetch_weather, settings, now)
            jobs = [
                pool.submit(remember, ("calendar", url, hour), self._download_nearby, url, now, tz)
                for url in urls
            ]
            weather = weather_job.result()
            calendar_texts = [job.result() for job in jobs]

        data = self._page_data(settings, now, tz, weather, calendar_texts)
        if trains_job:
            data["trains"] = trains_job.result() or departures.unavailable(settings)
        choice = tuple(settings.get(key) for key in ("catMode", "catColor", "albumPath"))
        has_picture = settings.get("catMode", "sprite") not in ("none", "trains")
        picture = remember(("picture", choice), self.get_cat_image, settings, True) if has_picture else None
        return self._draw_directly(dimensions, data, settings, has_picture, lambda image: picture)

    def _setup(self, settings, device_config):
        dimensions = device_config.get_resolution()
        if device_config.get_config("orientation") == "vertical":
            dimensions = dimensions[::-1]
        tz = pytz.timezone(device_config.get_config("timezone", default="America/New_York"))
        return apply_theme(settings), dimensions, tz, datetime.now(tz)

    def _page_data(self, settings, now, tz, weather, calendar_texts):
        """Everything the page shows, except the picture."""
        calendars = self.get_calendars(settings)
        bold_events = settings.get("boldEvents") != "false"  # on unless switched off
        if bold_events:
            ink = settings.get("textColor") or "#000000"
            calendars = [(url, calendar_renderer.solid_color(color, ink)) for url, color in calendars]

        days = self.build_days(calendars, calendar_texts, now, tz)
        start_hour, end_hour = self.visible_hours(settings, now, days)
        self.layout_days(days, start_hour, end_hour)

        marker = settings.get("hourMarker")
        if marker not in HOUR_MARKERS:
            marker = HOUR_MARKERS[0]

        layout = settings.get("weatherLayout")
        if layout not in WEATHER_LAYOUTS:
            layout = next(iter(WEATHER_LAYOUTS))
        if weather:
            shown = WEATHER_LAYOUTS[layout]
            if settings.get("showForecast") == "true":
                shown += ("forecast",)
            weather = {key: weather[key] for key in shown}

        return {
            "day_name": now.strftime("%A"),
            "full_date": now.strftime("%B %-d, %Y"),
            "weather": weather,
            "weather_layout": layout,
            "dark": calendar_renderer.is_dark(calendar_renderer.page_background(settings)),
            "days": days,
            "start_hour": start_hour,
            "end_hour": end_hour,
            "total_hours": end_hour - start_hour,
            "now_hour": now.hour,
            # Only the line moves within the hour. The others don't need the exact
            # time, which would make the page count as changed every half hour.
            "now_time": now.hour + (now.minute // 30) / 2 if marker == "line" else now.hour,
            "hour_marker": marker,
            "bold_events": bold_events,
            "shortest_event": calendar_renderer.shortest_event(end_hour - start_hour),
            "notes": self._notes(settings, now),
            "today_iso": now.date().isoformat(),
            "plugin_settings": settings,
        }

    def draw(self, dimensions, template_params, settings):
        """Draw with Pillow, or with Chromium for the cases that can't handle."""
        if calendar_renderer.supports(settings):
            try:
                has_picture = settings.get("catMode", "sprite") != "none"
                return self._draw_directly(
                    dimensions, template_params, settings, has_picture,
                    lambda image: self.get_picture(settings, image.tobytes()),
                )
            except Exception:
                logger.exception("Direct drawing failed, falling back to Chromium")

        page = json.dumps(template_params, sort_keys=True, default=str).encode()
        if not template_params.get("trains"):
            template_params["cat_sprite"] = self._to_data_uri(self.get_picture(settings, page))
        image = self.render_image(dimensions, "custom_calendar.html", "custom_calendar.css", template_params)
        if not image:
            raise RuntimeError("Failed to render custom calendar.")
        return image

    def _draw_directly(self, dimensions, data, settings, has_picture, choose_picture):
        trains = data.get("trains")
        with _draw_lock:
            if trains:
                # the picture isn't chosen, so the album waits for its return
                image, box = calendar_renderer.render_page(dimensions, data, settings, True)
                calendar_renderer.draw_departures(image, trains, box, settings)
                return image
            image, box = calendar_renderer.render_page(dimensions, data, settings, has_picture)
            picture = choose_picture(image) if has_picture else None
            if picture:
                is_photo = settings.get("catMode") == "album"
                calendar_renderer.draw_picture(image, picture, box, 0.25 if is_photo else 0)
        return image

    def steady_weather(self, template_params):
        """Keep the weather already on screen unless it changed noticeably.

        Weather readings drift constantly, and any difference redraws the whole
        panel. If something else on the page changed, a redraw is due anyway, so
        the latest reading is used. A failed download also keeps what's shown.
        """
        weather = template_params["weather"]
        rest = {k: v for k, v in template_params.items() if k != "weather"}
        fingerprint = hashlib.sha256(json.dumps(rest, sort_keys=True, default=str).encode()).digest()
        shown = _weather_cache.pop(fingerprint, None)
        if shown and not (weather and self._weather_changed(shown, weather)):
            weather = shown
        _weather_cache[fingerprint] = weather
        self._trim(_weather_cache)
        return weather

    def _weather_changed(self, old, new, key=None):
        if isinstance(old, dict) and isinstance(new, dict):
            return old.keys() != new.keys() or any(
                self._weather_changed(value, new[name], name) for name, value in old.items()
            )
        if isinstance(old, list) and isinstance(new, list):
            return len(old) != len(new) or any(map(self._weather_changed, old, new))
        if key == "advice":
            # It follows from the summary and temperature, which are compared
            # themselves. Alone it could flip back and forth around a threshold.
            return False
        if key in WEATHER_STEPS and None not in (old, new):
            return abs(old - new) >= WEATHER_STEPS[key]
        return old != new

    def _trim(self, cache):
        while len(cache) > 4:  # enough for several calendars in a playlist
            del cache[next(iter(cache))]

    def get_picture(self, settings, page):
        """Return the picture to show with this page (its content, as bytes).

        The cats or album photo only change when something else on the page does.
        Otherwise the image comes out identical and InkyPi skips refreshing the
        screen.
        """
        choice = "|".join(str(settings.get(key)) for key in ("catMode", "catColor", "albumPath"))
        fingerprint = hashlib.sha256(page + choice.encode()).digest()
        picture = _picture_cache.pop(fingerprint, None) or self.get_cat_image(settings)
        _picture_cache[fingerprint] = picture
        self._trim(_picture_cache)
        return picture

    def _to_data_uri(self, image):
        if image is None:
            return None
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

    def fetch_weather(self, settings, now):
        lat = settings.get("latitude", "").strip()
        lon = settings.get("longitude", "").strip()
        if not lat or not lon:
            return None
        key = "weather", lat, lon
        try:
            resp = requests.get(OPEN_METEO_URL.format(
                lat=lat, lon=lon, timezone=quote(str(now.tzinfo), safe="/"),
            ), timeout=15)
            resp.raise_for_status()
            data = resp.json()
            weather = self._read_weather(data, now)
            _last_good[key] = now, data
            return weather
        except Exception as e:
            logger.error(f"OpenMeteo weather request failed: {describe_failure(e)}")
        when, data = _last_good.get(key, (None, None))
        # read again, so that hours and days gone by drop out
        return self._read_weather(data, now) if data and now - when < WEATHER_LASTS else None

    def _read_weather(self, data, now):
        current = data["current"]
        weather_code = current.get("weather_code", 0)
        is_day = current.get("is_day", 1)
        icon_name = self._weather_code_to_icon(weather_code, is_day)

        hours = self._upcoming_hours(data.get("hourly", {}), now)
        condition = WMO_DESCRIPTIONS.get(weather_code, "")
        forecast = self._daily_forecast(data.get("daily", {}), now.date())
        today = forecast[0] or {}

        return {
            "temp_f": round(current["temperature_2m"]),
            "feels_like_f": round(current.get("apparent_temperature", 0)),
            "humidity": round(current.get("relative_humidity_2m", 0)),
            "condition_text": condition,
            "icon_path": self._icon_path(icon_name),
            "rain_hours": [
                {"label": hour["label"], "pct": hour["pct"]} for hour in hours[:8]
            ],
            "summary": self._summarize(weather_code, hours[1:]) or condition,
            "advice": self._advise(
                [weather_code] + [hour["code"] for hour in hours[1:13]],
                current.get("apparent_temperature", 0),
            ),
            "graph_hours": [
                {"label": hour["label"], "pct": hour["pct"], "hour_f": hour["temp_f"]}
                for hour in hours[:8]
            ],
            "high_f": today.get("high_f"),
            "low_f": today.get("low_f"),
            # every other hour, starting with the next one
            "next_hours": [
                {
                    "label": hour["label"],
                    "hour_f": hour["temp_f"],
                    "icon_path": self._icon_path(self._simple_icon(hour["code"], hour["is_day"])),
                }
                for hour in hours[1:9:2]
            ],
            "forecast": forecast,
        }

    def _icon_path(self, name):
        return os.path.join(resolve_path("plugins"), "weather", "icons", f"{name}.png")

    def _upcoming_hours(self, hourly, now):
        """The hours from the current one on, leaving out any without a reading."""
        this_hour = now.replace(minute=0, second=0, microsecond=0, tzinfo=None)
        columns = ("time", "precipitation_probability", "temperature_2m", "weather_code", "is_day")
        hours = []
        for time_text, pct, temp, code, is_day in zip(*(hourly.get(name, []) for name in columns)):
            moment = datetime.fromisoformat(time_text)
            if moment >= this_hour and temp is not None and code is not None:
                hours.append({
                    "label": self._fmt_hour(moment.hour), "pct": pct or 0,
                    "temp_f": round(temp), "code": code, "is_day": is_day,
                })
        return hours

    def _daily_forecast(self, daily, today):
        """One entry per calendar column, None for a day without a forecast."""
        columns = ("time", "weather_code", "temperature_2m_max", "temperature_2m_min")
        by_date = {
            day: {"icon_path": self._icon_path(self._simple_icon(code, 1)),
                  "high_f": round(high), "low_f": round(low)}
            for day, code, high, low in zip(*(daily.get(name, []) for name in columns))
            if None not in (code, high, low)
        }
        return [by_date.get((today + timedelta(days=i)).isoformat()) for i in range(5)]

    def _summarize(self, code, later):
        """Say when rain or snow stops or starts. None if it stays dry for 12 hours."""
        falling = precipitation(code)
        if falling:
            for hour in later[:24]:
                if not precipitation(hour["code"]):
                    return f"{falling} until {hour['label']}"
            return f"{falling} all day"
        for hour in later[:12]:
            if precipitation(hour["code"]):
                return f"{precipitation(hour['code'])} from {hour['label']}"
        return None

    def _advise(self, codes, feels_like):
        """What to bring or wear for the next 12 hours."""
        falling = {precipitation(code) for code in codes}
        for kind, advice in (
            ("Storms", "Watch out for storms"),
            ("Snow", "Bundle up for snow"),
            ("Rain", "Bring an umbrella"),
        ):
            if kind in falling:
                return advice
        for limit, advice in ((35, "Wear a warm coat"), (52, "Take a jacket"), (65, "Take a light layer")):
            if feels_like < limit:
                return advice
        return "Enjoy the weather" if feels_like < 88 else "Stay cool, drink water"

    def _simple_icon(self, code, is_day):
        """An icon for a forecast, which would redraw the screen too often if it
        told light rain from rain."""
        falling = precipitation(code)
        if falling:
            return {"Rain": "53d", "Snow": "13d", "Storms": "11d"}[falling]
        if code in (45, 48):
            return "50d"
        return self._weather_code_to_icon(0 if code == 1 else code, is_day)

    def _fmt_hour(self, hour):
        if hour == 0:    return "12am"
        elif hour < 12:  return f"{hour}am"
        elif hour == 12: return "12pm"
        else:            return f"{hour - 12}pm"

    def _weather_code_to_icon(self, code, is_day):
        if code == 0:             icon = "01d"
        elif code == 1:           icon = "022d"
        elif code == 2:           icon = "02d"
        elif code == 3:           icon = "04d"
        elif code in (51,61,80):  icon = "51d"
        elif code in (53,63,81):  icon = "53d"
        elif code in (55,65,82):  icon = "09d"
        elif code == 45:          icon = "50d"
        elif code == 48:          icon = "48d"
        elif code in (56,66):     icon = "56d"
        elif code in (57,67):     icon = "57d"
        elif code in (71,85):     icon = "71d"
        elif code == 73:          icon = "73d"
        elif code in (75,86):     icon = "13d"
        elif code == 77:          icon = "77d"
        elif code in (95,96,99):  icon = "11d"
        else:                     icon = "01d"

        if is_day == 0:
            if icon == "01d":   icon = "01n"
            elif icon == "022d": icon = "022n"
            elif icon == "02d": icon = "02n"
        return icon

    def get_calendars(self, settings):
        """Return the configured calendars as (url, color) pairs."""
        calendar_urls = settings.get("calendarURLs[]") or []
        calendar_colors = settings.get("calendarColors[]") or []
        if isinstance(calendar_urls, str):
            calendar_urls = [calendar_urls]
        if isinstance(calendar_colors, str):
            calendar_colors = [calendar_colors]

        return [
            (url.strip(), color)
            for url, color in zip(calendar_urls, calendar_colors)
            if url.strip()
        ]

    def visible_hours(self, settings, now, days):
        """The first hour to show, and the hour to stop at."""
        if settings.get("timeMode") == "rolling":
            hours_display = max(4, min(24, int(settings.get("hoursDisplay") or 16)))
            start = min(max(0, now.hour - hours_display // 2), 24 - hours_display)
            return start, start + hours_display

        start = max(0, min(23, int(settings.get("startHour") or 6)))
        end = max(start + 1, min(24, int(settings.get("endHour") or 22)))
        # Stretch to keep the current time and every event on the page. The rest
        # of an event that runs past midnight doesn't count, or a trip of several
        # days would always show all 24 hours.
        start, end = min(start, now.hour), max(end, now.hour + 1)
        for event in (event for day in days for event in day["timed_events"]):
            if event["starts_here"]:
                first = int(event["start_frac"])
                last = math.ceil(event["end_frac"]) if event["ends_here"] else first + 1
                start, end = min(start, first), max(end, last)
        return start, end

    def layout_days(self, days, start_hour, end_hour):
        for day in days:
            # events out of view must not take up room
            visible = [
                event for event in day["timed_events"]
                if event["end_frac"] > start_hour and event["start_frac"] < end_hour
            ]
            day["timed_events"] = self.layout_lanes(visible, end_hour - start_hour)

    def build_days(self, urls_and_colors, calendar_texts, now, tz):
        today = now.date()
        start_dt = tz.localize(datetime(today.year, today.month, today.day))
        end_dt = start_dt + timedelta(days=5)

        all_events = self.parse_all_events(urls_and_colors, calendar_texts, tz, start_dt, end_dt)

        days = []
        for offset in range(5):
            day_date = today + timedelta(days=offset)
            day_start = tz.localize(datetime(day_date.year, day_date.month, day_date.day))
            day_end = day_start + timedelta(days=1)

            all_day_events = []
            timed_events = []

            for ev in all_events:
                if ev["all_day"]:
                    ev_start = date.fromisoformat(ev["start_date"])
                    ev_end = date.fromisoformat(ev["end_date"]) if ev["end_date"] else ev_start + timedelta(days=1)
                    if ev_start <= day_date < ev_end:
                        all_day_events.append(ev)
                else:
                    ev_start_dt = datetime.fromisoformat(ev["start_iso"])
                    ev_end_dt = (
                        datetime.fromisoformat(ev["end_iso"])
                        if ev["end_iso"]
                        else ev_start_dt + timedelta(hours=1)
                    )
                    if ev_start_dt < day_end and ev_end_dt > day_start:
                        clipped_start = max(ev_start_dt, day_start)
                        clipped_end = min(ev_end_dt, day_end)
                        if clipped_end <= clipped_start:
                            continue
                        start_frac = clipped_start.hour + clipped_start.minute / 60.0
                        # midnight ends this day, rather than being its hour 0
                        end_frac = (
                            24.0 if clipped_end == day_end
                            else clipped_end.hour + clipped_end.minute / 60.0
                        )
                        timed_events.append({
                            **ev,
                            "start_frac": start_frac,
                            "end_frac": end_frac,
                            "starts_here": ev_start_dt >= day_start,
                            "ends_here": ev_end_dt <= day_end,
                            "start_label": clipped_start.strftime("%-I:%M %p"),
                            "end_label": clipped_end.strftime("%-I:%M %p"),
                        })

            days.append({
                "date_iso": day_date.isoformat(),
                "is_today": day_date == today,
                "header": day_date.strftime("%a %-m/%-d"),
                "all_day_events": all_day_events,
                "timed_events": timed_events,
            })

        return days

    # Vertical room a title row needs, as a fraction of the visible day column.
    # Two events may share a lane (the later one drawn over the earlier one's
    # tail) only if their starts are at least this far apart, which keeps the
    # covered event's title row on screen.
    _STACK_GAP_FRAC = 0.055

    def layout_lanes(self, events, total_hours):
        """Lay out overlapping events without hiding any of their titles.

        Events whose starts are far enough apart share a lane and simply overlap,
        with the later one drawn on top — that keeps both at full width and only
        costs the earlier event the tail it was not using for its title. Events
        that start at nearly the same time cannot do that without burying a
        title, so they split the column into side-by-side lanes instead.

        Very short events are stretched to fit a title, which is done first so
        that the extra height counts as an overlap.
        """
        shortest = calendar_renderer.shortest_event(total_hours)
        for ev in events:
            ev["real_end_frac"] = ev["end_frac"]
            ev["end_frac"] = max(ev["end_frac"], ev["start_frac"] + shortest)
        events.sort(key=lambda e: (e["start_frac"], -e["end_frac"]))
        min_gap = self._STACK_GAP_FRAC * total_hours

        cluster, cluster_end = [], None
        for ev in events:
            if cluster and ev["start_frac"] >= cluster_end:
                self._place_cluster(cluster, min_gap)
                cluster, cluster_end = [], None
            cluster.append(ev)
            cluster_end = ev["end_frac"] if cluster_end is None else max(cluster_end, ev["end_frac"])
        if cluster:
            self._place_cluster(cluster, min_gap)

        return events

    def _can_share(self, a, b, min_gap):
        """True if two events can occupy the same horizontal space."""
        # No time overlap at all, so nothing to hide.
        if a["start_frac"] >= b["end_frac"] or b["start_frac"] >= a["end_frac"]:
            return True
        # They overlap, but far enough apart vertically that the one drawn on
        # top starts below the other's title row.
        return abs(a["start_frac"] - b["start_frac"]) >= min_gap

    def _place_cluster(self, cluster, min_gap):
        lanes = []  # lanes[i] holds the events placed in lane i
        for ev in cluster:
            for lane in lanes:
                if all(self._can_share(ev, other, min_gap) for other in lane):
                    lane.append(ev)
                    ev["lane"] = lanes.index(lane)
                    break
            else:
                ev["lane"] = len(lanes)
                lanes.append([ev])

        lane_count = len(lanes)
        lane_width = 100.0 / lane_count
        for ev in cluster:
            # widen rightward across lanes holding nothing this event would bury
            span = 1
            for i in range(ev["lane"] + 1, lane_count):
                if not all(self._can_share(ev, other, min_gap) for other in lanes[i]):
                    break
                span += 1

            width = span * lane_width
            ev["left_pct"] = round(ev["lane"] * lane_width, 2)
            ev["width_pct"] = round(width, 2)
            if width <= 35:
                ev["width_class"] = "cc-tiny"
            elif width <= 60:
                ev["width_class"] = "cc-narrow"
            else:
                ev["width_class"] = ""

            # How much of this event stays uncovered by whatever stacks on top
            # of it. If that band only has room for the title, drop the time row
            # rather than let it render half-buried.
            covering = [
                other["start_frac"]
                for other in lanes[ev["lane"]]
                if other is not ev and ev["start_frac"] < other["start_frac"] < ev["end_frac"]
            ]
            if covering and (min(covering) - ev["start_frac"]) < 2 * min_gap:
                ev["width_class"] = (ev["width_class"] + " cc-clipped").strip()

    def parse_all_events(self, urls_and_colors, calendar_texts, tz, start_dt, end_dt):
        events = []
        for (url, color), text in zip(urls_and_colors, calendar_texts):
            if text is None:
                continue
            try:
                text = self._drop_distant_events(text, start_dt, end_dt)
                # Feeds restamp every event on each download; ignore that when
                # checking whether anything really changed.
                content = self._STAMP_RE.sub("", text) + f"{start_dt}{end_dt}"
                fingerprint = hashlib.sha256(content.encode()).digest()
                cached = _events_cache.get(url)
                if not cached or cached[0] != fingerprint:
                    cached = (fingerprint, self._parse_calendar(text, tz, start_dt, end_dt))
                    _events_cache[url] = cached
                colors = {"color": color, "text_color": self.get_contrast_color(color)}
                events.extend({**event, **colors} for event in cached[1])
            except Exception as e:
                logger.error(f"Failed to parse calendar from {site_name(url)}: {describe_failure(e)}")
        return events

    def _parse_calendar(self, text, tz, start_dt, end_dt):
        cal = icalendar.Calendar.from_ical(text)
        parsed = (
            self.parse_event(ev, tz)
            for ev in recurring_ical_events.of(cal).between(start_dt, end_dt)
        )
        return [ev for ev in parsed if ev]

    def parse_event(self, event, tz):
        try:
            title = str(event.get("summary", "Untitled"))
            dtstart = event.decoded("dtstart")
            if isinstance(dtstart, datetime):
                dtstart_aware = dtstart.astimezone(tz)
                end_iso = None
                if "dtend" in event:
                    end_iso = event.decoded("dtend").astimezone(tz).isoformat()
                elif "duration" in event:
                    end_iso = (dtstart + event.decoded("duration")).astimezone(tz).isoformat()
                return {
                    "title": title,
                    "all_day": False,
                    "start_iso": dtstart_aware.isoformat(),
                    "end_iso": end_iso,
                    "start_date": None,
                    "end_date": None,
                }
            else:
                end_date = None
                if "dtend" in event:
                    dtend = event.decoded("dtend")
                    end_date = dtend.isoformat() if hasattr(dtend, "isoformat") else str(dtend)
                return {
                    "title": title,
                    "all_day": True,
                    "start_iso": None,
                    "end_iso": None,
                    "start_date": dtstart.isoformat(),
                    "end_date": end_date,
                }
        except Exception as e:
            logger.warning(f"Failed to parse event: {describe_failure(e)}")
            return None

    def download_calendar(self, url):
        """Return the calendar's ICS text, or None if it can't be downloaded."""
        if url.startswith("webcal://"):
            url = url.replace("webcal://", "https://")
        try:
            response = requests.get(url, timeout=30)
            response.raise_for_status()
            if "BEGIN:VCALENDAR" not in response.text:
                raise ValueError("not a calendar")  # such as a sign-in page
            return response.text
        except Exception as e:
            logger.error(f"Failed to fetch calendar from {site_name(url)}: {describe_failure(e)}")
            return None

    def _download_nearby(self, url, now, tz):
        """The calendar's ICS text around the visible days, or the last one
        downloaded if it can't be reached. The full text can be too large to keep."""
        key = "calendar", url
        text = self.download_calendar(url)
        if text is not None:
            today = tz.localize(datetime(now.year, now.month, now.day))
            # a week, so that it stays useful if the days move on during an outage
            _last_good[key] = now, self._drop_distant_events(text, today, today + timedelta(days=7))
        return _last_good.get(key, (None, None))[1]

    def _notes(self, settings, now):
        """Say so when what's shown is old because downloads keep failing."""
        place = (settings.get("latitude") or "").strip(), (settings.get("longitude") or "").strip()
        weather = [("weather", *place)]
        calendars = [("calendar", url) for url, _ in self.get_calendars(settings)]
        notes = []
        for name, keys in (("Weather", weather), ("Calendar", calendars)):
            oldest = min((_last_good[key][0] for key in keys if key in _last_good), default=now)
            age = now - oldest
            if age < WORTH_NOTING or (name == "Weather" and age >= WEATHER_LASTS):
                continue
            day = "" if oldest.date() == now.date() else oldest.strftime("%a ")
            notes.append(f"{name} as of {day}{self._fmt_hour(oldest.hour)}")
        return notes

    _EVENT_RE = re.compile(r"^BEGIN:VEVENT\r?\n.*?^END:VEVENT[ \t]*(?:\r?\n|\Z)", re.S | re.M)
    _UNUSUAL_RE = re.compile(r"^(?:RDATE|DURATION)[;:]|RANGE=", re.M)
    _RULE_RE = re.compile(r"^RRULE[;:]", re.M)
    _UNTIL_RE = re.compile(r"^RRULE[;:][^\r\n]*UNTIL=(\d{8})", re.M)
    _MOVED_RE = re.compile(r"^RECURRENCE-ID", re.M)
    _MOVED_FROM_RE = re.compile(r"^RECURRENCE-ID[^:\r\n]*:(\d{8})", re.M)
    _STAMP_RE = re.compile(r"^DTSTAMP[^\r\n]*\r?\n", re.M)
    _START_RE = re.compile(r"^DTSTART[^:\r\n]*:(\d{8})", re.M)
    _END_RE = re.compile(r"^DTEND[^:\r\n]*:(\d{8})", re.M)

    def _drop_distant_events(self, text, start_dt, end_dt):
        """Cut events nowhere near the visible days out of the ICS text.

        Calendar feeds carry years of history, and parsing it is slow on a Pi.
        Anything unusual is kept for the real parser to judge.
        """
        # two spare days on each side cover any timezone difference
        first = (start_dt - timedelta(days=2)).strftime("%Y%m%d")
        long_ago = (start_dt - timedelta(days=60)).strftime("%Y%m%d")
        last = (end_dt + timedelta(days=2)).strftime("%Y%m%d")

        def keep_or_drop(match):
            event = match.group(0)
            start = self._START_RE.search(event)
            if not start or self._UNUSUAL_RE.search(event):
                return event
            if start.group(1) > last and not self._MOVED_RE.search(event):
                return ""
            end = (self._END_RE.search(event) or start).group(1)
            if self._RULE_RE.search(event):
                # A series that has finished. Allow for its last event being long.
                until = self._UNTIL_RE.search(event)
                return "" if until and until.group(1) < long_ago and end < long_ago else event
            if self._MOVED_RE.search(event):
                # One changed event of a series. It also cancels the original
                # date, so both dates must be out of view.
                moved_from = self._MOVED_FROM_RE.search(event)
                if not moved_from:
                    return event
                away = start.group(1) > last or end < first
                return "" if away and not long_ago <= moved_from.group(1) <= last else event
            return "" if end < first else event

        return self._EVENT_RE.sub(keep_or_drop, text)

    # (x, y, type) — type is "furniture" or "floor"
    _POSITIONS = [
        (250, 215, "furniture"),  # in the bed
        (75,  215, "furniture"),  # on top of shelf
        (410, 225, "furniture"),  # on top of cat tree
        (210, 260, "floor"),
        (270, 275, "floor"),
        (195, 310, "floor"),
        (250, 328, "floor"),
        (315, 300, "floor"),
        (150, 345, "floor"),
        (345, 352, "floor"),
    ]

    _SLEEP_ROWS = {2, 6}
    _BOX_ROWS   = {9, 10, 11}
    _ANY_ROWS   = {0, 1, 3, 4, 5, 7, 8, 12, 14, 15, 16, 17}

    def _catalog_sprites(self, sheet_path):
        if sheet_path not in _sprite_cache:
            sheet = Image.open(sheet_path).convert("RGBA")
            cols = sheet.width // 32
            rows = sheet.height // 32
            pixels = np.asarray(sheet)
            drawn = (pixels[..., 3] > 30) & (pixels[..., :3] < 230).any(axis=2)
            valid_by_row = {}
            for row in range(rows):
                for col in range(cols):
                    tile = drawn[row*32:row*32+32, col*32:col*32+32]
                    if tile.sum() > 30:
                        valid_by_row.setdefault(row, []).append(col)
            _sprite_cache[sheet_path] = (sheet, valid_by_row)
        return _sprite_cache[sheet_path]

    def _pick_sprite(self, sheet_path, pos_type, allow_box=True):
        """Return a random (sprite, row), avoiding the row used last time."""
        sheet, valid_by_row = self._catalog_sprites(sheet_path)

        if pos_type == "furniture":
            allowed = self._SLEEP_ROWS | self._ANY_ROWS
        elif allow_box:
            allowed = self._BOX_ROWS | self._ANY_ROWS
        else:
            allowed = self._ANY_ROWS

        valid_rows = [r for r in valid_by_row if r in allowed]
        if not valid_rows:
            valid_rows = list(valid_by_row.keys())

        last_row = _last_rows.get(sheet_path)
        candidates = [r for r in valid_rows if r != last_row] or valid_rows
        chosen_row = random.choice(candidates)
        chosen_col = random.choice(valid_by_row[chosen_row])

        _last_rows[sheet_path] = chosen_row

        sprite = sheet.crop((chosen_col*32, chosen_row*32, chosen_col*32+32, chosen_row*32+32))
        if random.random() < 0.5:
            sprite = ImageOps.mirror(sprite)
        return sprite, chosen_row

    def _remove_background(self, img, tolerance=40):
        pixels = np.array(img)
        distance = np.abs(pixels[..., :3].astype(int) - pixels[0, 0, :3])
        similar = (distance <= tolerance).all(axis=2)
        # Clear only what's outside the room, reached from the left or right edge.
        # Windows and other pale spots inside it must not become holes.
        from_left = np.logical_and.accumulate(similar, axis=1)
        from_right = np.logical_and.accumulate(similar[:, ::-1], axis=1)[:, ::-1]
        pixels[from_left | from_right, 3] = 0
        return Image.fromarray(pixels)

    _IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp"}

    def _get_album_image(self, folder, stay=False):
        """The album's next photo, or with `stay` the one it showed last."""
        images = sorted(
            f for f in os.listdir(folder)
            if os.path.splitext(f)[1].lower() in self._IMAGE_EXTS
        )
        if not images:
            return None
        state_path = os.path.join(folder, ".album_state.json")
        index = 0
        if os.path.exists(state_path):
            try:
                with open(state_path) as f:
                    index = json.load(f).get("index", 0)
            except Exception:
                pass
        if stay:
            index -= os.path.exists(state_path)  # the file holds the next one
        index = index % len(images)
        if not stay:
            with open(state_path, "w") as f:
                json.dump({"index": (index + 1) % len(images)}, f)
        with Image.open(os.path.join(folder, images[index])) as img:
            # the panel is far smaller than a photo, so don't hold on to full size
            img.thumbnail((1000, 1000))
            # cameras store the sensor's view plus a note on how to turn it
            return ImageOps.exif_transpose(img).convert("RGBA")

    def get_cat_image(self, settings, stay=False):
        asset_dir = os.path.join(os.path.dirname(__file__), "assets")
        cat_mode  = settings.get("catMode", "sprite")
        room_path = os.path.join(asset_dir, "cat_room.png")

        try:
            if cat_mode == "album":
                folder = settings.get("albumPath", "").strip()
                if not folder or not os.path.isdir(folder):
                    return None
                return self._get_album_image(folder, stay)
            elif cat_mode == "room" and os.path.exists(room_path):
                room = Image.open(room_path).convert("RGBA")
                room = self._remove_background(room)
                cat_size = 48
                positions = random.sample(self._POSITIONS, min(3, len(self._POSITIONS)))
                box_used = False
                for (x, y, pos_type), color in zip(positions, ["white", "grey", "orange"]):
                    sheet_path = os.path.join(asset_dir, f"cat_{color}.png")
                    if not os.path.exists(sheet_path):
                        continue
                    sprite, chosen_row = self._pick_sprite(sheet_path, pos_type, allow_box=not box_used)
                    if chosen_row in self._BOX_ROWS:
                        box_used = True
                    sprite_scaled = sprite.resize((cat_size, cat_size), Image.NEAREST)
                    room.paste(sprite_scaled, (x - cat_size // 2, y - cat_size), sprite_scaled)
                render_w = 650
                render_h = int(room.height * render_w / room.width)
                return room.resize((render_w, render_h), Image.LANCZOS)
            else:
                color = settings.get("catColor", "none")
                if color == "none":
                    return None
                sheet_path = os.path.join(asset_dir, f"cat_{color}.png")
                if not os.path.exists(sheet_path):
                    return None
                sprite, _ = self._pick_sprite(sheet_path, "floor")
                return sprite.resize((64, 64), Image.NEAREST)
        except Exception as e:
            logger.warning(f"Failed to load cat sprite: {e}")
            return None

    def get_contrast_color(self, color):
        r, g, b = ImageColor.getrgb(color)
        yiq = (r * 299 + g * 587 + b * 114) / 1000
        return "#000000" if yiq >= 150 else "#ffffff"
