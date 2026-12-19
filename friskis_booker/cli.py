import json
import logging
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import click
import requests
from dotenv import load_dotenv

from friskis_booker.api import BRPClient
from friskis_booker.booker import (
    ALLOWED_ACTIVITIES,
    LOCATIONS,
    WEEKDAYS,
    TZ,
    load_schedule,
    parse_dt,
    run_booking,
    get_booking_windows,
    get_upcoming_open_times,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
SCHEDULE_FILE = "schedule.json"
# Adressen till din Cloudflare-worker, t.ex. https://friskis-schedule.<ditt-konto>.workers.dev
WORKER_URL = os.environ.get("WORKER_URL", "").strip().rstrip("/")
WORKER_PIN = os.environ.get("WORKER_PIN", "").strip()


def get_credentials() -> tuple[str, str]:
    # strip(): ett extra mellanslag eller radbrytt i en GitHub-secret ger annars 401
    username = os.environ.get("FRISKIS_USERNAME", "").strip()
    password = os.environ.get("FRISKIS_PASSWORD", "").strip()
    if not username or not password:
        click.echo("Sätt FRISKIS_USERNAME och FRISKIS_PASSWORD som miljövariabler eller i .env")
        sys.exit(1)
    return username, password


def worker_get(path, params=None):
    """GET from worker API."""
    if not WORKER_PIN or not WORKER_URL:
        return None
    try:
        resp = requests.get(f"{WORKER_URL}{path}", params=params,
                            headers={"X-Pin": WORKER_PIN}, timeout=10)
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return None


def worker_put(path, data, params=None):
    """PUT to worker API."""
    if not WORKER_PIN or not WORKER_URL:
        return None
    try:
        resp = requests.put(f"{WORKER_URL}{path}", json=data, params=params,
                            headers={"X-Pin": WORKER_PIN, "Content-Type": "application/json"},
                            timeout=10)
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return None


def load_my_schedule(schedule_path=None, *, required=False):
    """Load schedule: try worker API first, fall back to local file."""
    if schedule_path:
        return load_schedule(schedule_path)
    data = worker_get("/schedule")
    if isinstance(data, dict) and isinstance(data.get("schedule"), list):
        log.info("Schema hämtat från KV (%d poster)", len(data["schedule"]))
        return data["schedule"]
    local_path = CONFIG_DIR / SCHEDULE_FILE
    if local_path.exists():
        log.info("Fallback: läser schema från lokal fil")
        return load_schedule(str(local_path))
    if required:
        raise click.ClickException("Kunde inte hämta schemat från workern.")
    return []


def get_schedule_path() -> Path:
    return CONFIG_DIR / SCHEDULE_FILE


@click.group()
def cli():
    """Friskis & Svettis auto-booker."""


@cli.command()
@click.option("--schedule", "schedule_path", default=None, help="Sökväg till schedule.json")
@click.option("--dry-run", is_flag=True, help="Visa vad som skulle bokas utan att boka")
def book(schedule_path, dry_run):
    """Boka schemalagda pass."""
    username, password = get_credentials()
    schedule = load_my_schedule(
        schedule_path, required=bool(WORKER_PIN) or os.getenv("GITHUB_ACTIONS") == "true"
    )

    if not schedule:
        click.echo("Inget schema.")
        return

    client = BRPClient()
    client.login(username, password)
    click.echo("Inloggad")

    results = run_booking(client, schedule, dry_run=dry_run)

    if not results:
        click.echo("Inga matchande pass hittades.")
    for r in results:
        click.echo(f"  {r['activity']} {r['time']} — {r['status']}")
    errors = sum(r["status"].startswith("fel: ") for r in results)
    if errors:
        raise click.ClickException(f"{errors} bokningsförsök misslyckades.")


@cli.command("list")
@click.option("--schedule", "schedule_path", default=None, help="Sökväg till schedule.json")
def list_schedule(schedule_path):
    """Visa konfigurerat schema."""
    schedule = load_my_schedule(schedule_path)
    click.echo("Konfigurerat schema:")
    for entry in schedule:
        day = WEEKDAYS[entry["weekday"] - 1]
        time = entry.get("time", "—")
        click.echo(f"  {day} {time} — {entry['name']}")


@cli.command()
@click.option("--schedule", "schedule_path", default=None, help="Sökväg till schedule.json")
def check(schedule_path):
    """Visa tillgängliga pass utan att boka."""
    username, password = get_credentials()
    schedule = load_my_schedule(schedule_path)

    client = BRPClient()
    client.login(username, password)
    click.echo(f"Inloggad som {username}")

    results = run_booking(client, schedule, dry_run=True)

    if not results:
        click.echo("Inga matchande pass hittades.")
    for r in results:
        click.echo(f"  {r['activity']} {r['time']} — {r['status']}")


def save_schedule(schedule, sync=True):
    """Save schedule locally and sync to KV."""
    schedule_path = get_schedule_path()
    schedule_path.parent.mkdir(parents=True, exist_ok=True)
    with open(schedule_path, "w") as f:
        json.dump(schedule, f, indent=2, ensure_ascii=False)
    click.echo(f"\nSparat lokalt till {schedule_path}")
    if sync:
        result = worker_put("/schedule", {"schedule": schedule})
        if result and result.get("ok"):
            click.echo("Synkat till KV!")
        else:
            click.echo("Varning: kunde inte synka till KV.")


def fetch_available_activities(client):
    now = datetime.now(TZ)
    start = now.strftime("%Y-%m-%d")
    end = (now + timedelta(days=7)).strftime("%Y-%m-%d")

    all_activities = []
    for loc in LOCATIONS:
        bid = client.get_business_unit_id(loc)
        if bid is None:
            continue
        for a in client.get_group_activities(bid, start, end):
            all_activities.append((a, loc))

    by_day = {}
    for a, loc_name in all_activities:
        if a.get("cancelled"):
            continue
        name = a.get("name", "")
        if not any(allowed in name.lower() for allowed in ALLOWED_ACTIVITIES):
            continue
        start_str = a.get("duration", {}).get("start", "")
        if not start_str:
            continue
        dt = parse_dt(start_str).astimezone(TZ)
        day_key = dt.isoweekday()
        by_day.setdefault(day_key, []).append((dt, a, loc_name))

    choices = []
    seen = set()
    for day in sorted(by_day.keys()):
        for dt, a, loc_name in sorted(by_day[day], key=lambda x: x[0]):
            name = a.get("name", "?")
            time_str = dt.strftime("%H:%M")
            key = (day, name, time_str, loc_name)
            if key in seen:
                continue
            seen.add(key)
            choices.append({"weekday": day, "name": name, "time": time_str, "location": loc_name})
    return choices


def entry_key(e):
    return (e["weekday"], e["name"].lower(), e.get("time", ""), e.get("location", "").lower())


def print_schedule(schedule, header="Nuvarande schema"):
    if not schedule:
        click.echo(f"\n{header}: (tomt)")
        return
    click.echo(f"\n{header}:")
    for e in sorted(schedule, key=lambda e: (e["weekday"], e.get("time", ""))):
        day = WEEKDAYS[e["weekday"] - 1]
        click.echo(f"  {day} {e.get('time', '—')} — {e['name']} ({e.get('location', '?')})")


@cli.command()
@click.option("--sync/--no-sync", default=True, help="Synka till KV")
def add(sync):
    """Lägg till pass i schemat."""
    username, password = get_credentials()
    client = BRPClient()
    client.login(username, password)

    current = load_my_schedule()
    current_set = {entry_key(e) for e in current}

    print_schedule(current)

    click.echo("\nHämtar tillgängliga pass...")
    all_choices = fetch_available_activities(client)

    available = [c for c in all_choices if entry_key(c) not in current_set]

    if not available:
        click.echo("Alla tillgängliga pass finns redan i schemat.")
        return

    click.echo("\nLägg till pass:\n")
    for i, c in enumerate(available, 1):
        day = WEEKDAYS[c["weekday"] - 1]
        click.echo(f"  {i:2d}. {day:8s} {c['time']}  {c['name']:25s} ({c['location']})")

    click.echo("\nVälj pass att lägga till (kommaseparerade nummer, Enter för att avbryta):")
    raw = input("> ").strip()

    if not raw:
        click.echo("Avbryter.")
        return

    to_add = []
    for part in raw.split(","):
        part = part.strip()
        if not part.isdigit():
            click.echo(f"Ogiltigt: {part}")
            return
        idx = int(part)
        if idx < 1 or idx > len(available):
            click.echo(f"Utanför intervall: {idx}")
            return
        c = available[idx - 1]
        to_add.append({"weekday": c["weekday"], "name": c["name"], "time": c["time"], "location": c["location"]})

    updated = current + to_add
    print_schedule(updated, "Uppdaterat schema")
    save_schedule(updated, sync)


@cli.command()
@click.option("--sync/--no-sync", default=True, help="Synka till KV")
def remove(sync):
    """Ta bort pass från schemat."""
    current = load_my_schedule()

    if not current:
        click.echo("Schemat är tomt.")
        return

    click.echo("\nNuvarande schema:\n")
    sorted_schedule = sorted(current, key=lambda e: (e["weekday"], e.get("time", "")))
    for i, e in enumerate(sorted_schedule, 1):
        day = WEEKDAYS[e["weekday"] - 1]
        click.echo(f"  {i:2d}. {day:8s} {e.get('time', '—')}  {e['name']:25s} ({e.get('location', '?')})")

    click.echo("\nVälj pass att ta bort (kommaseparerade nummer, Enter för att avbryta):")
    raw = input("> ").strip()

    if not raw:
        click.echo("Avbryter.")
        return

    to_remove = set()
    for part in raw.split(","):
        part = part.strip()
        if not part.isdigit():
            click.echo(f"Ogiltigt: {part}")
            return
        idx = int(part)
        if idx < 1 or idx > len(sorted_schedule):
            click.echo(f"Utanför intervall: {idx}")
            return
        to_remove.add(idx - 1)

    updated = [e for i, e in enumerate(sorted_schedule) if i not in to_remove]
    print_schedule(updated, "Uppdaterat schema")
    save_schedule(updated, sync)


@cli.command("booking-windows")
@click.option("--sync/--no-sync", default=True,
              help="Skicka kommande öppningstider till workern (KV)")
def booking_windows(sync):
    """Visa när bokning öppnar för dina schemalagda pass."""
    username, password = get_credentials()
    schedule = load_my_schedule(required=sync)

    all_windows = []
    open_times = set()
    if schedule:
        client = BRPClient()
        client.login(username, password)
        all_windows = get_booking_windows(client, schedule)
        open_times = get_upcoming_open_times(client, schedule)
    else:
        log.info("Inget schema")

    if sync:
        iso_times = sorted(t.strftime("%Y-%m-%dT%H:%M:%SZ") for t in open_times)
        result = worker_put("/windows", {"windows": iso_times})
        if result and result.get("ok"):
            click.echo(f"Synkade {len(iso_times)} kommande öppningstider till KV")
        else:
            raise click.ClickException("Kunde inte synka öppningstider till KV.")

    if not all_windows:
        click.echo("Inga matchande pass hittades.")
        return

    # Sort by bookableEarliest
    all_windows.sort(key=lambda w: w["bookableEarliest"] or datetime.max.replace(tzinfo=TZ))

    click.echo("\nBokningsfönster för nästa vecka:\n")
    click.echo(f"  {'PASS':<25} {'PASSSTART':<18} {'BOKNING ÖPPNAR':<18} {'STATUS'}")
    click.echo(f"  {'-'*25} {'-'*18} {'-'*18} {'-'*10}")
    for w in all_windows:
        name = w["activity"]
        start = w["start"].strftime("%a %H:%M") if w["start"] else "?"
        earliest = w["bookableEarliest"].strftime("%a %d/%m %H:%M") if w["bookableEarliest"] else "okänt"
        status = "✅ bokad" if w.get("booked") else "⏳ ej bokad"
        click.echo(f"  {name:<25} {start:<18} {earliest:<18} {status}")

    # Calculate optimal cron windows
    click.echo("\n--- Optimala körtider (CET) ---\n")
    hours_with_openings = set()
    for w in all_windows:
        if w["bookableEarliest"]:
            h = w["bookableEarliest"].hour
            hours_with_openings.add(h)

    if hours_with_openings:
        sorted_hours = sorted(hours_with_openings)
        click.echo(f"  Pass öppnar vid dessa timmar (CET): {', '.join(f'{h:02d}:00' for h in sorted_hours)}")

        now = datetime.now(TZ)
        utc_offset = now.utcoffset().total_seconds() / 3600
        click.echo(f"  (nuvarande offset CET→UTC: -{int(utc_offset)}h)\n")

        # Dense hours: run every 15 min during booking opening hours
        dense_utc = set()
        for h in sorted_hours:
            utc_h = int(h - utc_offset) % 24
            dense_utc.add(utc_h)
            dense_utc.add((utc_h - 1) % 24)

        all_run_hours = set(range(7, 19))
        all_run_utc = {int(h - utc_offset) % 24 for h in all_run_hours}
        sparse_utc = all_run_utc - dense_utc

        if dense_utc:
            dense_str = ",".join(str(h) for h in sorted(dense_utc))
            click.echo(f"  Tätt (var 15:e min):  */15 {dense_str} * * *")
        if sparse_utc:
            sparse_str = ",".join(str(h) for h in sorted(sparse_utc))
            click.echo(f"  Glest (varje timme):  0 {sparse_str} * * *")


@cli.command("dump-activities")
@click.option("--sync/--no-sync", default=True, help="Synka till KV")
def dump_activities(sync):
    """Hämta tillgängliga pass och synka till KV."""
    username, password = get_credentials()
    client = BRPClient()
    client.login(username, password)

    click.echo("Hämtar tillgängliga pass...")
    activities = fetch_available_activities(client)

    activities_path = CONFIG_DIR / "activities.json"
    with open(activities_path, "w") as f:
        json.dump(activities, f, indent=2, ensure_ascii=False)
    click.echo(f"Sparade {len(activities)} pass lokalt")

    if sync:
        result = worker_put("/activities", {"activities": activities})
        if result and result.get("ok"):
            click.echo("Synkat till KV!")
        else:
            raise click.ClickException("Kunde inte synka aktiviteter till KV.")


@cli.command("dump-bookings")
@click.option("--sync/--no-sync", default=True, help="Synka till KV")
def dump_bookings(sync):
    """Hämta bokade pass och synka till KV."""
    username, password = get_credentials()
    client = BRPClient()
    client.login(username, password)

    click.echo("Hämtar bokade pass...")
    raw_bookings = client.get_bookings()

    bookings = []
    for b in raw_bookings:
        ga = b.get("groupActivity")
        if not ga or not isinstance(ga, dict):
            continue
        start_str = b.get("duration", {}).get("start", "")
        if not start_str:
            continue
        dt = parse_dt(start_str).astimezone(TZ)
        name = ga.get("name", "?")
        location = b.get("businessUnit", {}).get("name", "")
        booking_type = b.get("type", "")
        waiting_pos = None
        if booking_type == "waitingListBooking":
            waiting_pos = b.get("waitingListBooking", {}).get("waitingListPosition")
        bookings.append({
            "name": name,
            "date": dt.strftime("%Y-%m-%d"),
            "weekday": dt.isoweekday(),
            "time": dt.strftime("%H:%M"),
            "location": location,
            "waitingList": waiting_pos,
        })

    bookings.sort(key=lambda b: (b["date"], b["time"]))

    bookings_path = CONFIG_DIR / "bookings.json"
    with open(bookings_path, "w") as f:
        json.dump(bookings, f, indent=2, ensure_ascii=False)
    click.echo(f"Sparade {len(bookings)} bokningar lokalt")

    if sync:
        result = worker_put("/bookings", {"bookings": bookings})
        if result and result.get("ok"):
            click.echo("Synkat till KV!")
        else:
            raise click.ClickException("Kunde inte synka bokningar till KV.")
