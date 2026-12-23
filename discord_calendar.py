#!/usr/bin/env python3
"""Posts today's Pirate Storm forum-calendar events to a Discord webhook.

Source: https://board-en.piratestorm.com/bp-calendar/
Needs only the Python standard library.

Environment variables:
  DISCORD_WEBHOOK_URL  (required, except with --dry-run) webhook address
  CALENDAR_TZ          optional, default "Europe/Paris"; decides what "today" is
  INCLUDE_WEEK         optional, "1" adds the next 6 days; on Mondays it is added automatically

Usage:
  python discord_calendar.py            # post to Discord
  python discord_calendar.py --dry-run  # only print what would be posted
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from html import unescape
from zoneinfo import ZoneInfo

BASE = "https://board-en.piratestorm.com/bp-calendar/"
TZ = ZoneInfo(os.environ.get("CALENDAR_TZ", "Europe/Paris"))
UA = "Mozilla/5.0 (compatible; WCB-calendar-bot)"


# ---------- Fetch & parse ----------

def fetch_month(year, month):
    url = f"{BASE}?year={year}&month={month}"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", errors="replace")


def clean_lines(fragment):
    t = re.sub(r"<br\s*/?>|</div>|</p>|</li>|</a>", "\n", fragment, flags=re.I)
    t = re.sub(r"<[^>]+>", "", t)
    t = unescape(t).replace("\xa0", " ")
    return [x.strip() for x in t.split("\n") if x.strip()]


def parse_month(html, year, month):
    """Returns {date: [event, ...]}. Every <td>: first line is the day number."""
    cells = []
    for cell in re.split(r"<td\b", html, flags=re.I)[1:]:
        gt = cell.find(">")
        if gt < 0:
            continue
        body = re.split(r"</td>", cell[gt + 1:], flags=re.I)[0]
        lines = clean_lines(body)
        if not lines:
            continue
        m = re.match(r"^(\d{1,2})\s*(.*)$", lines[0])
        if not m:
            continue
        rest = m.group(2)
        events = ([rest] if rest else []) + lines[1:]
        cells.append((int(m.group(1)), events))

    # The grid may show days of neighbouring months: keep only the run 1, 2, 3, ...
    start = next((i for i, (d, _) in enumerate(cells) if d == 1), None)
    if start is None:
        return {}
    days, expected = {}, 1
    for d, events in cells[start:]:
        if d != expected:
            break
        try:
            days[date(year, month, d)] = events
        except ValueError:
            break
        expected += 1
    return days


def load_days(start, count):
    """Events for `count` days beginning at `start`."""
    needed = {(start + timedelta(days=i)).replace(day=1) for i in range(count)}
    data = {}
    for first in sorted(needed):
        data.update(parse_month(fetch_month(first.year, first.month), first.year, first.month))
    return data


# ---------- Message ----------

def build_payload(today, data, include_week):
    todays = data.get(today)
    if todays is None:
        raise RuntimeError(
            f"{today} was not found in the calendar. The page layout may have changed."
        )

    description = "\n".join(f"• {e}" for e in todays) if todays else "_No events listed today._"
    embed = {
        "title": f"⚓ Pirate Storm — {today:%A, %d %B %Y}",
        "description": description[:4000],
        "url": BASE,
        "color": 0xF5C44D,
        "footer": {"text": "Source: Pirate Storm forum calendar"},
    }

    if include_week:
        lines = []
        for i in range(1, 7):
            d = today + timedelta(days=i)
            if d in data:
                ev = ", ".join(data[d]) if data[d] else "—"
                lines.append(f"**{d:%a %d %b}** — {ev}")
        if lines:
            embed["fields"] = [{"name": "Coming up", "value": "\n".join(lines)[:1000]}]

    return {
        "username": "Pirate Storm Calendar",
        "embeds": [embed],
        "allowed_mentions": {"parse": []},  # never ping anyone
    }


def post(webhook, payload):
    req = urllib.request.Request(
        webhook,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": UA},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status


def main():
    dry = "--dry-run" in sys.argv
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not dry and not webhook:
        sys.exit("DISCORD_WEBHOOK_URL is not set.")

    today = datetime.now(TZ).date()
    include_week = today.weekday() == 0 or os.environ.get("INCLUDE_WEEK") == "1"

    try:
        data = load_days(today, 7 if include_week else 1)
        payload = build_payload(today, data, include_week)
    except (urllib.error.URLError, RuntimeError) as e:
        sys.exit(f"Could not read the calendar: {e}")

    if dry:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    try:
        status = post(webhook, payload)
    except urllib.error.HTTPError as e:
        sys.exit(f"Discord rejected the message: HTTP {e.code}")
    print(f"Posted (HTTP {status}).")


if __name__ == "__main__":
    main()
