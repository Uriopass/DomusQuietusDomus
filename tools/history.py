"""How much the site is used, day by day: the "Stats générales" tab of the editor's /live page.

nginx keeps two weeks of logs, so `prepare.py --stats` (every 10 minutes) adds each day's numbers to
daily.json (not in git): visits, time spent, what people did, where they came from. They are counted
by tools/live.py, with the same rules as the live page. Only totals are kept, nothing about anyone:
so a visit is one person on one day, and someone coming back the next day is another visit.
google.json (not in git) goes back 16 months: {"2026-12-19": [clicks, times shown]} in Google's results,
copied by hand from Search Console (Performance, by date, pages containing the site's address).
Jokes come from views.json and actions.json (prepare.py), which go further back for the joke pages.

Usage: python3 tools/history.py [2026-12 | 2026]   (from the repo root: updates, then prints a report)
"""
import calendar
import collections
import datetime
import glob
import gzip
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import files  # noqa: E402
import live  # noqa: E402

DAILY = "daily.json"
TOP = 12


def load(path):
    try:
        with open(path, encoding="utf8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def date_of(day):
    return datetime.datetime.fromtimestamp(day * 86400, datetime.timezone.utc).strftime("%Y-%m-%d")


def copied():
    """When the latest copy of the statistics was made."""
    return max((os.path.getmtime(c) for c in files.copies(DAILY)[:1]), default=None)


def marked(name):
    """When a backup outside the server last worked: .drive-ok (Google Drive, tools/backup_stats.sh) or
    .archive-ok (the "archive" server, which fetches everything each night)."""
    mark = os.path.join(files.COPIES, name)
    return os.path.getmtime(mark) if os.path.exists(mark) else None


def update(path=DAILY, logs=None):
    """Counts again the last days kept, and the ones since."""
    days = files.load_kept(path)
    since = calendar.timegm(datetime.date.fromisoformat(max(days)).timetuple()) if days else 0
    logs = [f for f in glob.glob(logs or os.environ.get("NGINX_LOGS", "/var/log/nginx/access.log*")) if os.path.getmtime(f) >= since]
    if not logs:
        return days
    reader = live.Live()
    reader.load_jokes()

    def keep(day, summary):
        # The oldest log can start mid-day: never replace a fuller count
        if summary["lines"] >= days.get(date_of(day), {}).get("lines", 0):
            days[date_of(day)] = summary
    reader.on_day = keep
    for name in sorted(logs, key=os.path.getmtime):
        try:
            with (gzip.open if name.endswith(".gz") else open)(name, "rt", encoding="utf8", errors="replace") as f:
                for line in f:
                    reader.feed(line)
        except (OSError, EOFError):  # rotated or being compressed right now: the next run has it
            continue
    if reader.day is not None:
        keep(reader.day, reader.summary())
    files.keep(path, days)
    google = files.load_kept("google.json")
    if google:
        files.keep("google.json", google)
    return days


def report(period="", root="."):
    """The numbers of a month ("2026-12", a bar a day) or a year ("2026", a bar a month); this month by default."""
    daily, views, actions, google = (load(os.path.join(root, f)) for f in (DAILY, "views.json", "actions.json", "google.json"))
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    if not re.fullmatch(r"20\d\d(-(0[1-9]|1[0-2]))?", period):
        period = today[:7]
    if len(period) == 7:
        year, month = map(int, period.split("-"))
        keys = ["%s-%02d" % (period, d) for d in range(1, calendar.monthrange(year, month)[1] + 1)]
    else:
        keys = ["%s-%02d" % (period, m) for m in range(1, 13)]

    def numbers(prefix):
        """Sums of the days starting with this; a number nobody was counting yet is None, not 0."""
        seen = [d for k, d in daily.items() if k.startswith(prefix)]
        read = [d for k, d in views.items() if k.startswith(prefix)]
        out = dict.fromkeys(("visits", "seconds", "open", "play", "gif", "made"))
        if seen:
            out = {"visits": sum(d["visits"] for d in seen), "seconds": sum(d["seconds"] for d in seen), "made": sum(len(d["made"]) for d in seen)}
            out.update({k: sum(d["counts"].get(k, 0) for d in seen) for k in ("open", "play", "gif")})
        out["pages"] = sum(v[0] for d in read for v in d.values()) if read else None
        found = [d for k, d in google.items() if k.startswith(prefix)]
        out["google"], out["shown"] = (sum(c) for c in zip(*found)) if found else (None, None)
        out["days"] = len(seen)
        return out

    seen = [d for k, d in sorted(daily.items()) if k.startswith(period)]
    tops = {k: collections.Counter() for k in ("open", "play", "gif", "pages")}
    for day, jokes in actions.items():
        if day.startswith(period):
            for joke, counts in jokes.items():
                for kind in ("open", "play", "gif"):
                    tops[kind][joke] += counts.get(kind, 0)
    for day, jokes in views.items():
        if day.startswith(period):
            for joke, (read, _) in jokes.items():
                tops["pages"][joke] += read
    sources, devices, hours = collections.Counter(), collections.Counter(), [0] * 24
    for d in seen:
        sources.update(d["sources"])
        devices.update(d["devices"])
        hours = [a + b for a, b in zip(hours, d["hours"])]
    direct = sources.pop("", 0)
    top = {k: [(j, n) for j, n in c.most_common(TOP) if n] for k, c in tops.items()}
    made = [m for d in seen for m in d["made"]][::-1]
    reader = live.Live(root=root)
    reader.load_jokes()
    ids = {j for c in top.values() for j, _ in c} | {m[0] for m in made}
    return {"period": period, "today": today, "copied": copied(), "sent": marked(".drive-ok"), "archived": marked(".archive-ok"), "first": min([*daily, *views, *google, today]), "last_google": max(google, default=None), "first_visits": min((k for k in daily if k >= "2026"), default=None),
            "bars": [dict(numbers(k), key=k) for k in keys], "total": numbers(period), "top": top, "made": made[:100],
            "sources": sources.most_common(TOP), "direct": direct, "devices": devices.most_common(), "hours": hours,
            "jokes": {i: reader.jokes[i] for i in ids if i in reader.jokes}}


if __name__ == "__main__":
    update()
    print(json.dumps(report(sys.argv[1] if len(sys.argv) > 1 else ""), ensure_ascii=False, indent=1))
