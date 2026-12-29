"""Upcoming MBTA departures, as a choice for the bottom panel."""
import logging
import os
from datetime import datetime, timedelta

import requests

logger = logging.getLogger(__name__)

API = "https://api-v3.mbta.com"
ROWS = 6
# The screen takes a while to redraw, and nobody leaves the second they look at it
NOTICE = timedelta(minutes=2)
# Alerts that affect a trip, unlike parking notices or a broken escalator
SERIOUS = {
    "CANCELLATION", "DELAY", "DETOUR", "NO_SERVICE", "SERVICE_CHANGE", "SHUTTLE",
    "SNOW_ROUTE", "STATION_CLOSURE", "STOP_CLOSURE", "SUSPENSION",
}

SETTINGS = (
    "trainRoute", "trainStop", "trainDirection", "trainWalk", "trainRouteName", "trainStopName", "trainColor",
)

_shown = {}  # {(route, stop, direction): departures on screen}


def is_chosen(settings):
    return settings.get("catMode") == "trains"


def is_set_up(settings):
    return all(_place(settings))


def _place(settings):
    return tuple(settings.get(key) or "" for key in ("trainRoute", "trainStop", "trainDirection"))


def _walk(settings):
    try:
        return timedelta(minutes=max(0, min(120, int(settings.get("trainWalk") or 0))))
    except ValueError:
        return timedelta()


def _get(path, **params):
    response = requests.get(f"{API}/{path}", params=params, timeout=10)
    response.raise_for_status()
    return response.json()


def _rows(reply, now, walk, live, skip=()):
    headsigns = {
        item["id"]: item["attributes"].get("headsign")
        for item in reply.get("included", []) if item["type"] == "trip"
    }
    rows = []
    for item in reply["data"]:
        details = item["attributes"]
        trip = ((item["relationships"].get("trip") or {}).get("data") or {}).get("id")
        # no departure time means it ends here
        if (not details.get("departure_time") or trip in skip or details.get("pickup_type") == 1
                or details.get("schedule_relationship") in ("CANCELLED", "SKIPPED", "NO_DATA")):
            continue
        depart = datetime.fromisoformat(details["departure_time"]).astimezone(now.tzinfo)
        leave = depart - walk
        if leave >= now + NOTICE:
            rows.append({
                "leave_at": leave.isoformat(), "leave": leave.strftime("%-I:%M"),
                "depart": depart.strftime("%-I:%M"), "to": headsigns.get(trip) or "", "live": live,
            })
    return rows


def _alert(settings):
    """The most serious current problem on this route, at this stop."""
    route, stop, direction = _place(settings)
    reply = _get("alerts", **{"filter[route]": route, "filter[datetime]": "NOW"})

    def applies(entity):
        return (
            entity.get("route") == route
            and entity.get("stop") in (None, stop)
            and str(entity.get("direction_id")) in ("None", direction)
        )

    alerts = [
        item["attributes"] for item in reply["data"]
        if item["attributes"]["effect"] in SERIOUS
        and any(applies(entity) for entity in item["attributes"].get("informed_entity", []))
    ]
    worst = max(alerts, key=lambda alert: alert.get("severity") or 0, default=None)
    return worst and (worst.get("short_header") or worst["header"])


def fetch(settings, now):
    """The departures still possible to catch on foot. None if the MBTA can't be reached."""
    if not is_set_up(settings):
        return {**_labels(settings), "rows": [], "alert": None, "as_of": "", "note": "Choose a line and a stop"}
    route, stop, direction = _place(settings)
    walk = _walk(settings)
    where = {"filter[route]": route, "filter[stop]": stop, "filter[direction_id]": direction,
             "sort": "departure_time", "include": "trip"}
    try:
        live = _get("predictions", **where)
    except Exception as error:
        logger.error(f"MBTA request failed: {type(error).__name__}")
        return None
    rows = _rows(live, now, walk, True)

    if len(rows) < ROWS:
        try:
            predicted = {((item["relationships"].get("trip") or {}).get("data") or {}).get("id") for item in live["data"]}
            planned = _get("schedules", **where, **{
                "filter[date]": now.date().isoformat(),
                "filter[min_time]": (now + walk).strftime("%H:%M"), "page[limit]": 12,
            })
            rows += _rows(planned, now, walk, False, predicted)
        except Exception as error:
            logger.warning(f"MBTA timetable request failed: {type(error).__name__}")
    try:
        alert = _alert(settings)
    except Exception as error:
        logger.warning(f"MBTA alerts request failed: {type(error).__name__}")
        alert = None

    rows = sorted(rows, key=lambda row: row["leave_at"])[:ROWS]
    destinations = {row["to"] for row in rows}
    return {**_labels(settings), "rows": rows,
            # when they all go to the same place, it only needs saying once
            "to": destinations.pop() if len(destinations) == 1 else "", "alert": alert, "as_of": now.strftime("%-I:%M"),
            "note": "" if rows else "No departures soon"}


def _picture(route):
    """A picture of the line's train, such as assets/green-line.png for Green-B to Green-E."""
    line = route.split("-")[0].lower()
    path = os.path.join(os.path.dirname(__file__), "assets", f"{line}-line.png")
    return path if line.isalpha() and os.path.exists(path) else None


def _labels(settings):
    return {
        "picture": _picture(settings.get("trainRoute") or ""),
        "route": settings.get("trainRouteName") or settings.get("trainRoute") or "MBTA",
        "stop": settings.get("trainStopName") or "",
        "color": "#" + (settings.get("trainColor") or "000000").lstrip("#"),
    }


def unavailable(settings):
    return {**_labels(settings), "rows": [], "alert": None, "as_of": "", "note": "Can't reach the MBTA right now"}


def steady(settings, new, now):
    """Keep what's on screen while times move by less than two minutes.

    When the MBTA can't be reached, the departures shown last are used until they pass.
    """
    place = _place(settings)
    old = _shown.get(place)
    if old:
        old = {**old, **_labels(settings)}
        still = [row for row in old["rows"] if datetime.fromisoformat(row["leave_at"]) >= now]
        if new is None and still:
            new = {**old, "rows": still}
        elif new and new["rows"] and _alike(old, new):
            new = old
    new = new or unavailable(settings)
    _shown.clear()
    _shown[place] = new
    return new


def _alike(old, new):
    def minutes_apart(a, b):
        return abs(datetime.fromisoformat(a["leave_at"]) - datetime.fromisoformat(b["leave_at"])) / timedelta(minutes=1)

    return (
        old["alert"] == new["alert"]
        and len(old["rows"]) == len(new["rows"])
        and all(
            a["to"] == b["to"] and a["live"] == b["live"] and minutes_apart(a, b) < 2
            for a, b in zip(old["rows"], new["rows"])
        )
    )
