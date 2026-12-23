#!/usr/bin/env python3
"""Posts Pirate Storm forum-calendar events to a Discord webhook, with the WCB logo.

Source: https://board-en.piratestorm.com/bp-calendar/
Needs Python 3.9+ and (for the banner image) Pillow. Without Pillow it posts a text-only message.
Put the logo file `wcb.png` next to this script.

Modes (env MODE, or --mode):
  morning  (default)  today's events, running events with start/end dates, what starts soon
  remind              evening heads-up: WATCH events that start tomorrow or end tomorrow;
                      posts nothing if there is nothing to announce

Environment variables:
  DISCORD_WEBHOOK_URL  (required, except with --dry-run) webhook address
  CALENDAR_TZ          optional, default "Europe/Paris"; decides what "today" is
  INCLUDE_WEEK         optional, "1" shows the next 7 days instead of 3 (Mondays: automatic)

Usage:
  python discord_calendar.py [--mode remind] [--dry-run]
"""
import io
import json
import os
import re
import sys
import urllib.error
import urllib.request
import uuid
from datetime import date, datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = "https://board-en.piratestorm.com/bp-calendar/"
TZ = ZoneInfo(os.environ.get("CALENDAR_TZ", "Europe/Paris"))
UA = "Mozilla/5.0 (compatible; WCB-calendar-bot)"
LOGO = Path(__file__).with_name("wcb.png")
ORANGE = (255, 143, 31)
ORANGE_INT = 0xFF8F1F
ONE = timedelta(days=1)

# Evening reminder: only events whose name contains one of these (lower case) are announced.
WATCH = [
    "double xp", "monster hunt", "full moon", "pirate fest", "storm day",
    "sunken treasure", "frostwolves", "battlefield week", "skull",
]

# Decorative only. First keyword found in the event name wins. Edit freely.
EMOJI = [
    ("double xp", "✨"), ("monster hunt", "🐙"), ("auction", "🔨"),
    ("smuggler", "💰"), ("battlefield", "⚔️"), ("fully loaded", "📦"),
    ("overboard", "🏷️"), ("sunken treasure", "💎"), ("frostwolves", "🐺"),
    ("full moon", "🌕"), ("pirate fest", "🎉"), ("storm day", "⛈️"),
    ("skull", "☠️"), ("bargain", "🧭"),
]
DEFAULT_EMOJI = "🏴‍☠️"


def emoji(name):
    low = name.lower()
    return next((e for key, e in EMOJI if key in low), DEFAULT_EMOJI)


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


def month_start(d, offset):
    y, m = d.year, d.month + offset
    while m < 1:
        m, y = m + 12, y - 1
    while m > 12:
        m, y = m - 12, y + 1
    return date(y, m, 1)


def load_data(today):
    """Previous, current and next month, so multi-day events can be measured."""
    data = {}
    for off in (0, -1, 1):
        first = month_start(today, off)
        try:
            data.update(parse_month(fetch_month(first.year, first.month), first.year, first.month))
        except urllib.error.URLError:
            if off == 0:  # the current month is required, the others are optional
                raise
    return data


# ---------- Event logic ----------

def run_of(name, day, data):
    """First and last day of one event. A single missing day in the middle is
    bridged, because the calendar sometimes skips a day inside a multi-day event."""
    def has(d):
        return name in data.get(d, [])

    start = end = day
    while has(start - ONE) or (has(start - 2 * ONE) and (start - ONE) in data):
        start -= ONE if has(start - ONE) else 2 * ONE
    while has(end + ONE) or (has(end + 2 * ONE) and (end + ONE) in data):
        end += ONE if has(end + ONE) else 2 * ONE
    return start, end


def describe(name, day, data, horizon):
    start, end = run_of(name, day, data)
    return {
        "name": name, "start": start, "end": end,
        "length": (end - start).days + 1,
        "nth": (day - start).days + 1,
        "open_end": end >= horizon,  # runs beyond what the calendar shows
    }


def collect_today(today, data):
    horizon = max(data)
    ongoing, single = [], []
    for name in data[today]:
        info = describe(name, today, data, horizon)
        (ongoing if info["length"] > 1 else single).append(info)
    return ongoing, single


def collect_soon(today, data, days_ahead):
    """Multi-day events that start within the next `days_ahead` days."""
    horizon, out = max(data), []
    for i in range(1, days_ahead + 1):
        d = today + timedelta(days=i)
        for name in data.get(d, []):
            info = describe(name, d, data, horizon)
            if info["start"] == d and info["length"] > 1:
                info["in_days"] = i
                out.append(info)
    return out


def next_days(today, data, days_ahead):
    lines = []
    for i in range(1, days_ahead + 1):
        d = today + timedelta(days=i)
        if d in data:
            ev = " · ".join(f"{emoji(e)} {e}" for e in data[d]) or "—"
            lines.append(f"**{d:%a %d %b}**\n{ev}")
    return lines


def plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def progress_bar(nth, length, segments=8):
    filled = min(segments, max(1, round(segments * nth / length)))
    return "🟧" * filled + "⬛" * (segments - filled)


def format_ongoing(info, today):
    head = f"{emoji(info['name'])} **{info['name']}**"
    if info["open_end"]:
        return f"{head}\n📅 since {info['start']:%a %d %b} · Day {info['nth']} · continues"
    left = (info["end"] - today).days
    tail = "⚠️ **last day today!**" if left == 0 else f"{plural(left, 'day')} left"
    return (
        f"{head}\n{progress_bar(info['nth'], info['length'])}  Day {info['nth']} of {info['length']}\n"
        f"📅 {info['start']:%a %d %b} → {info['end']:%a %d %b} · {tail}"
    )


def format_soon(info):
    when = "starts tomorrow" if info["in_days"] == 1 else f"starts in {info['in_days']} days"
    head = f"{emoji(info['name'])} **{info['name']}**"
    if info["open_end"]:
        return f"{head}\n📅 from {info['start']:%a %d %b} · {when}"
    return (
        f"{head}\n📅 {info['start']:%a %d %b} → {info['end']:%a %d %b} · "
        f"{info['length']} days · {when}"
    )


# ---------- Banner image (Pillow) ----------

_FONT_BOLD = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
]


def get_font(size):
    from PIL import ImageFont
    for p in _FONT_BOLD:
        try:
            return ImageFont.truetype(p, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def fit_font(draw, text, max_w, size):
    while size > 12:
        f = get_font(size)
        if draw.textlength(text, font=f) <= max_w:
            return f
        size -= 2
    return get_font(12)


def render_banner(day, label):
    """1200x340 banner: WCB logo on the left, label + weekday + date on the right.
    Returns PNG bytes, or None if Pillow is missing or anything goes wrong."""
    try:
        from PIL import Image, ImageDraw, ImageFilter

        SS, W, H = 2, 1200, 340
        w, h = W * SS, H * SS

        bg = Image.new("RGB", (w, h))
        d = ImageDraw.Draw(bg)
        top, bot = (31, 35, 44), (12, 14, 18)
        for y in range(h):
            t = y / (h - 1)
            d.line([(0, y), (w, y)], fill=tuple(int(top[i] + (bot[i] - top[i]) * t) for i in range(3)))
        img = bg.convert("RGBA")

        glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        ImageDraw.Draw(glow).polygon(
            [(int(w * .50), h), (int(w * .62), 0), (int(w * .67), 0), (int(w * .55), h)],
            fill=ORANGE + (80,))
        img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(40 * SS)))

        d = ImageDraw.Draw(img)
        d.polygon([(620 * SS, 46 * SS), (636 * SS, 46 * SS), (602 * SS, 294 * SS), (586 * SS, 294 * SS)], fill=ORANGE)
        d.rectangle([0, h - 6 * SS, w, h], fill=ORANGE)

        if LOGO.exists():
            logo = Image.open(LOGO).convert("RGBA")
            lh = 230 * SS
            logo = logo.resize((round(logo.width * lh / logo.height), lh), Image.LANCZOS)
            img.alpha_composite(logo, (40 * SS, (h - lh) // 2))
        else:
            d.text((60 * SS, h // 2), "WCB", font=get_font(150 * SS), fill=(240, 240, 240), anchor="lm")

        right, max_w = (W - 48) * SS, 480 * SS
        d.text((right, 58 * SS), label.upper(), font=fit_font(d, label.upper(), max_w, 28 * SS), fill=ORANGE, anchor="ra")
        wd = f"{day:%A}"
        d.text((right, 98 * SS), wd, font=fit_font(d, wd, max_w, 92 * SS), fill=(245, 246, 248), anchor="ra")
        ds = f"{day:%d %B %Y}"
        d.text((right, 214 * SS), ds, font=fit_font(d, ds, max_w, 42 * SS), fill=(160, 166, 177), anchor="ra")

        out = io.BytesIO()
        img.convert("RGB").resize((W, H), Image.LANCZOS).save(out, "PNG", optimize=True)
        return out.getvalue()
    except Exception as e:  # never let the picture stop the message
        print(f"Banner skipped: {e}", file=sys.stderr)
        return None


# ---------- Messages ----------

def finish(embed, banner, alt):
    """Attach the banner (if any) and wrap the embed into a webhook payload."""
    payload = {
        "username": "WCB Events",
        "embeds": [embed],
        "allowed_mentions": {"parse": []},  # never ping anyone
    }
    files = []
    if banner:
        embed["image"] = {"url": "attachment://banner.png"}
        payload["attachments"] = [{"id": 0, "filename": "banner.png", "description": alt[:1000]}]
        files.append(("banner.png", banner, "image/png"))
    return payload, files


def base_embed():
    return {
        "color": ORANGE_INT,
        "url": BASE,
        "footer": {"text": "WCB · Pirate Storm forum calendar"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def build_morning(today, data, include_week):
    if today not in data:
        raise RuntimeError(f"{today} was not found in the calendar. The page layout may have changed.")

    ongoing, single = collect_today(today, data)
    total = len(data[today])
    parts = [f"**{plural(total, 'event')} today**" if total else "_No events listed today._"]
    if ongoing:
        parts.append("**🔥 ONGOING**\n" + "\n\n".join(format_ongoing(i, today) for i in ongoing))
    if single:
        title = "**📌 TODAY ONLY**\n" if ongoing else ""
        parts.append(title + "\n".join(f"{emoji(i['name'])} **{i['name']}**" for i in single))

    embed = base_embed()
    embed["description"] = "\n\n".join(parts)[:4000]
    embed["fields"] = []

    soon = collect_soon(today, data, 7)
    if soon:
        embed["fields"].append({"name": "🆕 STARTING SOON", "value": "\n\n".join(format_soon(i) for i in soon[:4])[:1000]})
    days_ahead = 7 if include_week else 3
    ahead = next_days(today, data, days_ahead)
    if ahead:
        embed["fields"].append({
            "name": "📅 THIS WEEK" if include_week else "📅 NEXT 3 DAYS",
            "value": "\n".join(ahead)[:1000],
        })
    if not embed["fields"]:
        del embed["fields"]

    alt = f"Pirate Storm events for {today:%A %d %B %Y}: " + ", ".join(data[today])
    banner = render_banner(today, "Pirate Storm · Events")
    if banner is None:  # text-only fallback keeps a title
        embed["title"] = f"⚓ Pirate Storm — {today:%A, %d %B}"
    return finish(embed, banner, alt)


def build_remind(today, data):
    """Evening heads-up for WATCH events starting or ending tomorrow. None if nothing to say."""
    tomorrow = today + ONE
    if tomorrow not in data:
        return None
    horizon = max(data)
    starting, ending = [], []
    for name in data[tomorrow]:
        if not any(k in name.lower() for k in WATCH):
            continue
        info = describe(name, tomorrow, data, horizon)
        if info["start"] == tomorrow:
            starting.append(info)
        elif info["end"] == tomorrow and not info["open_end"]:
            ending.append(info)
    if not starting and not ending:
        return None

    parts = []
    if starting:
        lines = []
        for i in starting:
            head = f"{emoji(i['name'])} **{i['name']}**"
            if i["length"] == 1:
                lines.append(f"{head}\n📅 tomorrow only")
            elif i["open_end"]:
                lines.append(f"{head}\n📅 from {i['start']:%a %d %b} · continues")
            else:
                lines.append(f"{head}\n📅 {i['start']:%a %d %b} → {i['end']:%a %d %b} · {i['length']} days")
        parts.append("**🆕 STARTS TOMORROW**\n" + "\n\n".join(lines))
    if ending:
        lines = [
            f"{emoji(i['name'])} **{i['name']}**\n⏳ last day tomorrow ({i['start']:%a %d %b} → {i['end']:%a %d %b})"
            for i in ending
        ]
        parts.append("**⚠️ ENDS TOMORROW**\n" + "\n\n".join(lines))

    embed = base_embed()
    embed["description"] = "\n\n".join(parts)[:4000]
    names = [i["name"] for i in starting + ending]
    alt = f"Pirate Storm tomorrow, {tomorrow:%A %d %B %Y}: " + ", ".join(names)
    banner = render_banner(tomorrow, "Tomorrow")
    if banner is None:
        embed["title"] = f"⏰ Tomorrow — {tomorrow:%A, %d %B}"
    return finish(embed, banner, alt)


# ---------- Posting ----------

def post(webhook, payload, files):
    if files:
        boundary = "----wcb" + uuid.uuid4().hex
        body = bytearray()
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="payload_json"\r\n'
                 f'Content-Type: application/json\r\n\r\n').encode()
        body += json.dumps(payload).encode("utf-8") + b"\r\n"
        for i, (fname, data, ctype) in enumerate(files):
            body += (f'--{boundary}\r\nContent-Disposition: form-data; name="files[{i}]"; '
                     f'filename="{fname}"\r\nContent-Type: {ctype}\r\n\r\n').encode()
            body += data + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        data, ctype = bytes(body), f"multipart/form-data; boundary={boundary}"
    else:
        data, ctype = json.dumps(payload).encode("utf-8"), "application/json"

    req = urllib.request.Request(webhook, data=data, headers={"Content-Type": ctype, "User-Agent": UA}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.status


def main():
    dry = "--dry-run" in sys.argv
    mode = os.environ.get("MODE", "morning")
    if "--mode" in sys.argv:
        mode = sys.argv[sys.argv.index("--mode") + 1]
    if mode not in ("morning", "remind"):
        sys.exit(f"Unknown mode: {mode}")

    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not dry and not webhook:
        sys.exit("DISCORD_WEBHOOK_URL is not set.")

    today = datetime.now(TZ).date()
    include_week = today.weekday() == 0 or os.environ.get("INCLUDE_WEEK") == "1"

    try:
        data = load_data(today)
        result = build_morning(today, data, include_week) if mode == "morning" else build_remind(today, data)
    except (urllib.error.URLError, RuntimeError) as e:
        sys.exit(f"Could not read the calendar: {e}")

    if result is None:
        print("Nothing to announce tomorrow, no message sent.")
        return
    payload, files = result

    if dry:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        for fname, blob, _ in files:
            Path(f"preview_{fname}").write_bytes(blob)
            print(f"(saved preview_{fname})")
        return

    try:
        status = post(webhook, payload, files)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:300]
        sys.exit(f"Discord rejected the message: HTTP {e.code} {detail}")
    print(f"Posted (HTTP {status}).")


if __name__ == "__main__":
    main()
