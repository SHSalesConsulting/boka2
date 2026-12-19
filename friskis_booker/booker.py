from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from friskis_booker.api import BRPClient

TZ = ZoneInfo("Europe/Stockholm")
UTC = ZoneInfo("UTC")
WEEKDAYS = ["Måndag", "Tisdag", "Onsdag", "Torsdag", "Fredag", "Lördag", "Söndag"]

LOCATIONS = ["Jönköping - City"]
# Pass vars namn innehåller något av dessa (skiftlägesokänsligt) visas och kan bokas.
# "hyrox" täcker alla Hyrox-pass, t.ex. HYROX HIT och HYROX Cirkel.
ALLOWED_ACTIVITIES = [
    "hyrox",
]

log = logging.getLogger(__name__)


def parse_dt(s: str) -> datetime:
    """Parse ISO datetime, handling .000Z that Python 3.9 can't."""
    s = s.replace("Z", "+00:00")
    return datetime.fromisoformat(s)


def load_schedule(path: str | None = None) -> list[dict]:
    if path is None:
        path = Path(__file__).resolve().parent.parent / "config" / "schedule.json"
    else:
        path = Path(path)
    with open(path) as f:
        return json.load(f)


MAX_TIME_DIFF_MIN = 15


def normalize_name(name: str) -> str:
    return " ".join(name.split()).casefold()


def minutes_from_entry(activity: dict, entry: dict) -> int:
    """Hur många minuter passets start skiljer sig från schemats tid (0 om ingen tid)."""
    if not entry.get("time"):
        return 0
    start = parse_dt(activity["duration"]["start"]).astimezone(TZ)
    expected_h, expected_m = map(int, entry["time"].split(":"))
    return abs((start.hour * 60 + start.minute) - (expected_h * 60 + expected_m))


def matches_entry(activity: dict, entry: dict, location: str | None = None) -> bool:
    # Exakt namn (skiftlägesokänsligt): "Skivstång" ska inte matcha "Skivstångintervall"
    if normalize_name(activity.get("name", "")) != normalize_name(entry["name"]):
        return False

    if entry.get("location") and location:
        if entry["location"].lower() != location.lower():
            return False

    start_str = activity.get("duration", {}).get("start", "")
    if not start_str:
        return False

    start = parse_dt(start_str).astimezone(TZ)
    if start.isoweekday() != entry["weekday"]:
        return False

    return minutes_from_entry(activity, entry) <= MAX_TIME_DIFF_MIN


def best_match(
    entry: dict, activities: list[tuple[dict, str]]
) -> tuple[dict, str] | None:
    """Det pass (och plats) som bäst matchar en schemarad, eller None.

    Varje schemarad bokar högst ett pass per vecka: det som ligger närmast i tid.
    """
    candidates = [(a, loc) for a, loc in activities if matches_entry(a, entry, loc)]
    if not candidates:
        return None
    return min(candidates, key=lambda c: minutes_from_entry(c[0], entry))


def is_bookable(activity: dict) -> tuple[bool, str]:
    now = datetime.now(TZ)

    cancelled = activity.get("cancelled", False)
    if cancelled:
        return False, "inställt"

    # Ingen slot-check — API:et ställer i kö automatiskt vid fullbokat

    earliest_str = activity.get("bookableEarliest", "")
    if earliest_str:
        earliest = parse_dt(earliest_str)
        if earliest.tzinfo is None:
            earliest = earliest.replace(tzinfo=TZ)
        if now < earliest:
            return False, f"öppnar {earliest.strftime('%Y-%m-%d %H:%M')}"

    latest_str = activity.get("bookableLatest", "")
    if latest_str:
        latest = parse_dt(latest_str)
        if latest.tzinfo is None:
            latest = latest.replace(tzinfo=TZ)
        if now > latest:
            return False, "bokning stängd"

    return True, "ok"


def get_booked_ids(client: BRPClient) -> set[str]:
    ids = set()
    for booking in client.get_bookings():
        activity = booking.get("groupActivity")
        activity_id = activity.get("id") if isinstance(activity, dict) else activity
        if activity_id is not None:
            ids.add(str(activity_id))
    return ids


def next_week_activities(client: BRPClient) -> tuple[list[tuple[dict, str]], str, str]:
    """Alla pass nästa vecka (måndag–söndag) på LOCATIONS, som (pass, plats)."""
    now = datetime.now(TZ)
    days_until_monday = (7 - now.weekday()) % 7 or 7
    next_monday = now + timedelta(days=days_until_monday)
    next_sunday = next_monday + timedelta(days=6)
    start = next_monday.strftime("%Y-%m-%d")
    end = next_sunday.strftime("%Y-%m-%d")

    activities = []
    for loc in LOCATIONS:
        bid = client.get_business_unit_id(loc)
        if bid is None:
            log.warning("Kunde inte hitta business unit för %s", loc)
            continue
        for a in client.get_group_activities(bid, start, end):
            s = a.get("duration", {}).get("start", "")
            if s:
                dt = parse_dt(s).astimezone(TZ)
                if next_monday.date() <= dt.date() <= next_sunday.date():
                    activities.append((a, loc))
    return activities, start, end


def run_booking(
    client: BRPClient,
    schedule: list[dict],
    dry_run: bool = False,
) -> list[dict]:
    activities, start, end = next_week_activities(client)
    log.info("Hämtade %d pass för nästa vecka (%s — %s)", len(activities), start, end)

    booked_ids = get_booked_ids(client)
    seen_ids = set()
    results = []

    for entry in schedule:
        match = best_match(entry, activities)
        for activity, loc in [match] if match else []:
            act_id = activity["id"]
            booking_key = str(act_id)
            if booking_key in seen_ids:
                continue
            seen_ids.add(booking_key)
            act_name = activity.get("name", "?")
            act_start = activity.get("duration", {}).get("start", "?")

            if booking_key in booked_ids:
                log.info("Redan bokad: %s %s", act_name, act_start)
                results.append({"activity": act_name, "time": act_start, "status": "redan bokad"})
                continue

            bookable, reason = is_bookable(activity)
            if not bookable:
                log.info("Ej bokningsbar: %s %s — %s", act_name, act_start, reason)
                results.append({"activity": act_name, "time": act_start, "status": reason})
                continue

            if dry_run:
                log.info("Dry run — skulle boka: %s %s", act_name, act_start)
                results.append({"activity": act_name, "time": act_start, "status": "dry run"})
                continue

            earliest_str = activity.get("bookableEarliest")
            lag_ms = None
            if earliest_str:
                earliest = parse_dt(earliest_str)
                if earliest.tzinfo is None:
                    earliest = earliest.replace(tzinfo=TZ)
                lag_ms = round(
                    (datetime.now(UTC) - earliest.astimezone(UTC)).total_seconds() * 1000
                )
            log.info("BRP booking POST activity_id=%s lag_from_open_ms=%s", act_id, lag_ms)
            try:
                resp = client.book_activity(act_id)
                if "waitingListBooking" in resp or resp.get("type") == "waitingListBooking":
                    log.info("Ställd i kö: %s %s", act_name, act_start)
                    results.append({"activity": act_name, "time": act_start, "status": "kö"})
                else:
                    log.info("Bokad: %s %s", act_name, act_start)
                    results.append({"activity": act_name, "time": act_start, "status": "bokad"})
            except Exception as e:
                err = str(e)
                if "ALREADY_ON_WAITING_LIST" in err:
                    log.info("Redan i kö: %s %s", act_name, act_start)
                    results.append({"activity": act_name, "time": act_start, "status": "redan i kö"})
                else:
                    log.error("Misslyckades boka %s %s: %s", act_name, act_start, e)
                    results.append({"activity": act_name, "time": act_start, "status": f"fel: {e}"})

    return results


def get_booking_windows(
    client: BRPClient,
    schedule: list[dict],
) -> list[dict]:
    """Return bookableEarliest times for all scheduled activities next week."""
    activities, _, _ = next_week_activities(client)

    booked_ids = get_booked_ids(client)
    windows = []
    for entry in schedule:
        match = best_match(entry, activities)
        for activity, loc in [match] if match else []:
            act_id = activity["id"]
            act_name = activity.get("name", "?")
            start_str = activity.get("duration", {}).get("start", "?")
            earliest_str = activity.get("bookableEarliest", "")
            act_start = parse_dt(start_str).astimezone(TZ) if start_str != "?" else None

            earliest = None
            if earliest_str:
                earliest = parse_dt(earliest_str)
                if earliest.tzinfo is None:
                    earliest = earliest.replace(tzinfo=TZ)
                earliest = earliest.astimezone(TZ)

            windows.append({
                "activity": act_name,
                "start": act_start,
                "bookableEarliest": earliest,
                "location": loc,
                "booked": str(act_id) in booked_ids,
            })

    return windows


def get_upcoming_open_times(
    client: BRPClient,
    schedule: list[dict],
    days: int = 14,
) -> set[datetime]:
    """Tider då ännu obokade schemalagda pass blir bokningsbara.

    Tittar `days` dagar framåt (inte bara nästa vecka), så att även fönster
    som öppnar efter nästa veckobyte är kända i förväg. Används av
    Cloudflare-workern för att trigga bokningen exakt när ett pass öppnar.
    """
    now = datetime.now(TZ)
    # API:et svarar 403 på för långa perioder (14 dagar), så hämta en vecka i taget
    chunks = [
        (
            (now + timedelta(days=offset)).strftime("%Y-%m-%d"),
            (now + timedelta(days=min(offset + 6, days - 1))).strftime("%Y-%m-%d"),
        )
        for offset in range(0, days, 7)
    ]

    booked_ids = get_booked_ids(client)

    times = set()
    for loc in LOCATIONS:
        bid = client.get_business_unit_id(loc)
        if bid is None:
            continue
        activities = [
            a for start, end in chunks for a in client.get_group_activities(bid, start, end)
        ]
        for a in activities:
            if str(a.get("id")) in booked_ids or a.get("cancelled", False):
                continue
            if not any(matches_entry(a, entry, loc) for entry in schedule):
                continue
            earliest_str = a.get("bookableEarliest", "")
            if not earliest_str:
                continue
            earliest = parse_dt(earliest_str)
            if earliest.tzinfo is None:
                earliest = earliest.replace(tzinfo=TZ)
            # Ta med fönster som nyss öppnat så workern hinner göra omförsök
            if earliest > now - timedelta(minutes=30):
                times.add(earliest.astimezone(UTC))

    return times
