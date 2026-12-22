"""Who is on the site right now, read from nginx's access log: the editor's /live page (editor.py).

The log is followed as it grows, and each line that means something becomes an event of a visitor (an
address and a browser, shown under a made-up name; addresses never leave this module):
- the main page or a joke's page opened, and from where (the site that linked to it);
- a joke expanded on the main page: its full-size screenshot loads only then;
- a clip played, a GIF shown, the clip editor opened, a GIF or video made there;
- how far down the main page they are: the small screenshots load as they scroll;
- the joke editor opened, a joke edited or saved there: only it asks for a password, so its lines have a user.
Both editors work without requests, so their pages also ping every 30 s while someone is using them.
The log doesn't show what stays in the browser: searches, filters, and anything already in its cache.
Bots and vulnerability scanners are left out. The log holds every site of the server without its
name, so "/" counts only once the same visitor loads something of this site.

Usage, to try it on a log: python3 tools/live.py /var/log/nginx/access.log
"""
import calendar
import collections
import csv
import datetime
import functools
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import zoneinfo

PARIS = zoneinfo.ZoneInfo("Europe/Paris")
HOST = "domusquietusdomus.douady.paris"
LINE = re.compile(r'^(\S+) \S+ (\S+) \[(\d+)/(\w+)/(\d+):(\d+):(\d+):(\d+) [^\]]*\] "(\w+) (\S+)[^"]*" (\d+) \S+ "([^"]*)" "([^"]*)"')
MONTHS = {m: i + 1 for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split())}
CHATS = re.compile(r"whatsapp|discord|telegram|slack|signal|twitterbot|facebookexternalhit|skypeuripreview|linkedinbot", re.I)
BOTS = re.compile(r"bot|crawl|spider|slurp|scrap|curl|wget|python|java|go-http|okhttp|axios|fetch|headless|turnitin|"
                  r"read-aloud|http|scan|monitor|^-?$", re.I)
SCANS = re.compile(r"\.(env|php|git|aws|sql|bak|ya?ml|vite)\b|/wp-|/config\.json|asset-manifest|/cgi-bin|/admin|/\.", re.I)
ONLINE = 180           # seconds without a request before someone is considered gone
PAUSE, LEFT = 60, 1800  # the most a gap between two requests counts as active time, and a gap that starts a new visit
SHOWN_PER_KIND = 100   # events of each kind sent when the page opens, so that it can hide some kinds
KEPT_EVENTS = 20000
SHOWN_VISITORS = 60
MAX_BACKLOG = 2 * 1024 ** 3

FIRST = """Tele Cafe Turbo Pata Moustach Fromag Saucis Roman Papyr Pyramid Croco Scarab Sesterc Menhir Cata
Banquet Cervois Casqu Sandal Tromp Radis Poiss Biscot Camemb Bretz Cornich Rillett Baguett Tartin Chausset Parapl
Trottin Bidul Machin Chos Truc Zigzag Tohub Charab Galip""".split()
LAST = "ix rix tix mix dix fix lix nix pix vix bix clix trix drix flix".split()


@functools.lru_cache(20000)  # the same browsers come back on each of their lines
def kind_of(agent):
    """(the chat app's name when it fetches a link's preview, whether it's a robot)"""
    chat = CHATS.search(agent)
    return chat.group(0).lower() if chat else "", bool(BOTS.search(agent))


@functools.lru_cache(20000)
def visitor_id(ip, agent):
    return hashlib.sha1((ip + "|" + agent).encode()).hexdigest()[:12]


@functools.lru_cache(100)
def timestamp(year, month, day, hh, mm, ss):
    return calendar.timegm((int(year), MONTHS[month], int(day), int(hh), int(mm), int(ss)))


PREVIEW = re.compile(r"/images/(\d+(?:f\d+)?)_preview\.jpg")


def device(agent):
    system = next((name for key, name in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"),
                                          ("Mac OS X", "Mac"), ("CrOS", "Chromebook"), ("Linux", "Linux")) if key in agent), "?")
    browser = next((name for key, name in (("Instagram", "Instagram"), ("FBAN", "Facebook"), ("FBAV", "Facebook"), ("Edg", "Edge"),
                                           ("OPR/", "Opera"), ("SamsungBrowser", "Samsung"), ("Firefox", "Firefox"), ("FxiOS", "Firefox"),
                                           ("CriOS", "Chrome"), ("Chrome", "Chrome"), ("Safari", "Safari")) if key in agent), "")
    return system, browser


class Live:
    def __init__(self, log="/var/log/nginx/access.log", root="."):
        self.log, self.root = log, root
        self.changed = threading.Condition()
        self.visitors, self.events = {}, collections.deque(maxlen=KEPT_EVENTS)
        self.creations = []  # the day's GIF and video events, however many events there are
        self.minutes = collections.defaultdict(set)
        self.banned, self.misses = set(), collections.Counter()
        self.next_event, self.version, self.day, self.ready = 1, 0, None, False
        self.opened = {"editor": None, "studio": None}  # the last time each editor was opened
        self.jokes, self.images, self.order, self.jokes_mtime = {}, {}, {}, None
        self.started = False
        self.lines, self.on_day = 0, None  # called with each day that ends and its summary (tools/history.py)

    # ------------------------------------------------------------------ jokes

    def load_jokes(self):
        path = os.path.join(self.root, "data.csv")
        mtime = os.path.getmtime(path)
        if mtime == self.jokes_mtime:
            return
        jokes, images, order = {}, {}, {}
        with open(path, encoding="utf8") as f:
            for r in csv.DictReader(f):
                if not r["Timecode"]:
                    continue
                p = [int(x) for x in r["Timecode"].split(":")]
                second = p[0] * 3600 + p[1] * 60 + p[2]
                image = "%df%d" % (second, p[3]) if len(p) == 4 and p[3] else str(second)
                jokes[r["ID"]] = {"title": r["Titre/Citation"].strip().split("\n")[0].lstrip("- ")[:110], "image": image}
                images.setdefault(image, r["ID"])
                order[r["ID"]] = len(order)
        self.jokes, self.images, self.order, self.jokes_mtime = jokes, images, order, mtime

    # ------------------------------------------------------------------ log lines -> events

    def feed(self, line):
        """Handles one log line (called with the lock held)."""
        m = LINE.match(line)
        if not m:
            return
        ip, user, day, month, year, hh, mm, ss, method, target, status, referer, agent = m.groups()
        status = int(status)
        path = urllib.parse.unquote(target.split("?")[0])
        ours = ("//" + HOST) in referer
        if ip in self.banned or "/editeur" in referer and not path.startswith("/editeur"):
            return
        if status == 404:
            self.misses[ip] += 1
            if SCANS.search(path) or self.misses[ip] >= 12:
                return self.ban(ip)
            return
        if status >= 400:
            return
        at = timestamp(year, month, day, hh, mm, ss)
        if self.day is None or at // 86400 > self.day:
            self.new_day(at)
        self.lines += 1
        chat, robot = kind_of(agent)
        preview = PREVIEW.fullmatch(path) if ours and not chat and not robot else None
        if preview:  # nine lines out of ten, when many people scroll: handled first
            v = self.visitor(visitor_id(ip, agent), ip, agent, at, known=True)
            v["loaded"] = True
            joke = self.images.get(preview.group(1))
            if joke and "/quotes/" not in referer:
                v["seen"].add(joke)
                v["scroll"] = max(v["scroll"], self.order.get(joke, 0) + 1)
            return self.touch(v, at)
        quote = re.fullmatch(r"/quotes/(\w+)\.html", path)
        if chat:
            if quote and quote.group(1) in self.jokes:
                name = {"whatsapp": "WhatsApp", "discord": "Discord", "telegram": "Telegram", "slack": "Slack", "signal": "Signal"}.get(chat, "une messagerie")
                self.add({"kind": "shared", "joke": quote.group(1), "at": at, "from": name})
            return
        if robot:
            return
        vid = visitor_id(ip, agent)
        v = self.visitors.get(vid)
        if path.startswith("/editeur"):
            if user != "-":
                self.feed_editor(self.visitor(vid, ip, agent, at), path, method, target, at)
            return
        event = None
        own = ours or v is not None and v["known"]
        image = re.fullmatch(r"/images/(\d+(?:f\d+)?)\.jpg", path)
        clip = re.match(r"/extraits/([0-9A-Za-z]+)_[^/]*\.(mp4|gif)$", path) or re.match(r"/gif/([0-9A-Za-z]+)\.(gif)$", path)
        studio = re.match(r"/studio/src/([0-9A-Za-z]+)_[^/]*_h\.mp4$", path)
        made = re.fullmatch(r"/studio/out/([0-9a-f]+\.(?:gif|mp4))", path)
        if path == "/":
            v = self.visitor(vid, ip, agent, at)
            v["pending"] = {"kind": "home", "at": at, "from": self.source(referer)}
            if v["known"] and at - v["home_at"] > 5:
                self.flush(v)
            return
        if quote:
            event = {"kind": "page", "joke": quote.group(1), "from": self.source(referer)}
        elif image and ours:
            joke = self.images.get(image.group(1))
            if joke and "/quotes/" not in referer:  # on a joke's own page it loads by itself
                event = {"kind": "open", "joke": joke}
        elif clip and (v is None or not v["known"]):
            return  # robots fetch the clips alone, without ever loading a page
        elif clip:
            event = {"kind": "play" if clip.group(2) == "mp4" else "gif", "joke": clip.group(1)}
        elif studio:
            event = {"kind": "studio", "joke": studio.group(1)}
        elif path == "/api/clip/ping":
            if v is None or not v["known"]:
                return
            query = urllib.parse.parse_qs(target.partition("?")[2])
            joke = query.get("id", [""])[0]
            v["editing"] = None if "bye" in query or joke not in self.jokes else {"in": "studio", "joke": joke, "at": at}
            if v["editing"]:
                event = {"kind": "studio", "joke": joke}
        elif made and ours and v and v["studio"]:  # without our referer, it's someone opening a link they were sent
            return self.made(v, made.group(1), at)
        elif own and re.fullmatch(r"/(stats|personnages)/?(index\.html)?", path):
            event = {"kind": "stats" if "stats" in path else "characters"}
        if event is None:
            if ours or v is not None and v["known"]:
                v = self.visitor(vid, ip, agent, at, known=ours)
                v["loaded"] = v["loaded"] or ours
                self.touch(v, at)
            return
        v = self.visitor(vid, ip, agent, at, known=True)
        self.touch(v, at)
        if event["kind"] == "studio":
            v["studio"] = event["joke"]
        self.once(v, event, at)

    def once(self, v, event, at):
        """Adds a visitor's event, unless they just did the same thing."""
        # Videos load in several requests, and the same thing twice in a row is one action
        key = (event["kind"], event.get("joke"))
        if at - v["done"].get(key, 0) < (5 if event["kind"] == "save" else 600):
            return
        v["done"][key] = at
        if event["kind"] in self.opened:
            self.opened[event["kind"]] = at
        self.add(dict(event, at=at, vid=v["id"]))

    def made(self, v, file, at):
        """A GIF or video made in the clip editor. Its previews and next versions are the same creation,
        whose files are listed from first to last."""
        self.touch(v, at)
        event = v["made"]
        if event is None or event["joke"] != v["studio"] or at - event["until"] > 600:
            v["made"] = {"kind": "render", "joke": v["studio"], "at": at, "until": at, "vid": v["id"], "files": [file], "rev": 0}
            self.creations.append(v["made"])
            return self.add(v["made"])
        event["until"] = at
        if event["files"][-1] != file:
            event["files"] = [f for f in event["files"] if f != file] + [file]
            event["rev"] = self.version  # the page already has this event: it gets it again

    def feed_editor(self, v, path, method, target, at):
        """A request of the joke editor. This live page is part of it, but watching isn't editing."""
        v["you"] = True
        if path.startswith("/editeur/live"):
            return
        v["known"] = True
        v["pending"] = None
        self.touch(v, at)
        query = urllib.parse.parse_qs(target.partition("?")[2])
        if "bye" in query:
            v["editing"] = None
            return
        before = v["editing"] if v["editing"] and v["editing"]["in"] == "editor" else {}
        joke = query.get("id", [None])[0]
        joke = joke if joke in self.jokes else before.get("joke")
        v["editing"] = {"in": "editor", "joke": joke, "at": at}
        if path in ("/editeur/", "/editeur/relecture"):
            self.once(v, {"kind": "editor"}, at)
        elif path == "/editeur/api/ping" and joke:
            self.once(v, {"kind": "edit", "joke": joke}, at)
        elif method == "POST" and path.startswith("/editeur/api/"):
            self.once(v, {"kind": "save", "joke": joke}, at)

    def visitor(self, vid, ip, agent, at, known=False):
        v = self.visitors.get(vid)
        if v is None:
            n = int(vid[:8], 16)
            system, browser = device(agent)
            v = self.visitors[vid] = {"id": vid, "ip": ip, "name": re.sub(r"(.)\1\1", r"\1\1", FIRST[n % len(FIRST)] + LAST[n // 97 % len(LAST)]), "hue": n % 360,
                                      "device": system, "browser": browser, "first": at, "last": at, "known": False, "you": False,
                                      "seen": set(), "scroll": 0, "from": "", "studio": None, "editing": None, "made": None, "active": 0, "day": None, "spent": 0, "hours": set(), "loaded": False, "opened": False, "done": {}, "now": None,
                                      "counts": collections.Counter(), "pending": None, "home_at": 0, "version": 0}
        if known and not v["known"]:
            v["known"] = True
            if v["pending"]:
                self.flush(v)
        return v

    def flush(self, v):
        """The main page was this site's: its visit becomes an event."""
        event, v["pending"] = v["pending"], None
        if at_gap(event["at"], v["home_at"]) > 5:
            v["home_at"] = event["at"]
            self.touch(v, event["at"])
            self.add(dict(event, vid=v["id"]))

    def touch(self, v, at):
        gap = max(0, at - v["last"])
        spent = 0 if gap > LEFT else min(gap, PAUSE)
        v["active"] = v["active"] + spent if gap <= LEFT else 0
        v["spent"] += spent
        v["day"] = self.day
        v["hours"].add(at // 3600)
        v["last"] = max(v["last"], at)
        self.version += 1
        v["version"] = self.version
        if not v["you"]:
            self.minutes[at // 60].add(v["id"])

    def add(self, event):
        event["n"], self.next_event = self.next_event, self.next_event + 1
        self.events.append(event)
        self.version += 1
        v = self.visitors.get(event.get("vid"))
        if v:
            v["counts"][event["kind"]] += 1
            v["opened"] = v["opened"] or event["kind"] in ("home", "page", "stats", "characters", "open", "play")
            v["now"] = {"kind": event["kind"], "joke": event.get("joke"), "at": event["at"]}
            if event.get("from") and not v["from"]:
                v["from"] = event["from"]
            v["version"] = self.version

    def ban(self, ip):
        """A scanner: it and what it did disappear."""
        self.banned.add(ip)
        gone = {k for k, v in self.visitors.items() if v["ip"] == ip}
        for k in gone:
            del self.visitors[k]
        if gone:
            self.events = collections.deque((e for e in self.events if e.get("vid") not in gone), maxlen=KEPT_EVENTS)
            for who in self.minutes.values():
                who -= gone
        self.version += 1

    @staticmethod
    def real(v):
        """A person rather than a robot passing for a browser: those fetch a page's text without its styles
        and images, or the same image from hundreds of addresses without a page, or every joke's page."""
        return v["known"] and v["loaded"] and v["opened"] and (v["counts"]["page"] <= 15 or v["counts"]["open"] + v["counts"]["play"] > 0)

    def summary(self):
        """The day so far in numbers, without anything about anyone: what tools/history.py keeps."""
        people = [v for v in self.visitors.values() if self.real(v) and not v["you"] and v["day"] == self.day]
        counts, hours = collections.Counter(), [0] * 24
        for v in people:
            counts.update(v["counts"])
            for hour in {time_in_paris(h * 3600).hour for h in v["hours"]}:
                hours[hour] += 1
        made = [[e["joke"], e["files"][-1], e["at"]] for e in self.creations]
        return {"lines": self.lines, "visits": len(people), "seconds": sum(v["spent"] for v in people), "hours": hours,
                "counts": {k: counts[k] for k in ("home", "open", "play", "gif", "studio") if counts[k]}, "made": made,
                "sources": dict(collections.Counter(v["from"] or "" for v in people).most_common(30)),
                "devices": dict(collections.Counter(v["device"] for v in people))}

    def new_day(self, at):
        if self.on_day and self.day is not None:
            self.on_day(self.day, self.summary())
        self.day, self.lines, self.creations = at // 86400, 0, []
        gone = {k for k, v in self.visitors.items() if v["last"] < at - 3600}
        robots = {k for k in gone if not self.real(self.visitors[k])}
        for who in self.minutes.values():  # the last 24 hours are still shown
            who -= robots
        for k in gone:
            del self.visitors[k]
        for v in self.visitors.values():
            v["counts"].clear()
            v["spent"] = 0
            v["hours"].clear()
        for minute in [m for m in self.minutes if m < at // 60 - 1500]:
            del self.minutes[minute]
        self.misses.clear()
        self.banned.clear()  # an address changes hands

    @staticmethod
    def source(referer):
        """The site a visit comes from, "" when unknown or this one."""
        host = urllib.parse.urlparse(referer).hostname or "" if referer not in ("", "-") else ""
        return "" if host == HOST else re.sub(r"^(www|l|lm|m|out)\.", "", host)[:60]

    # ------------------------------------------------------------------ what the page gets

    def public_visitor(self, v):
        return {k: v[k] for k in ("id", "name", "hue", "device", "browser", "first", "last", "you", "scroll", "from", "now", "active", "editing")} | {
            "seen": len(v["seen"]), "counts": dict(v["counts"])}

    def totals(self):
        now = time.time()
        people = [v for v in self.visitors.values() if self.real(v) and not v["you"] and v["day"] == self.day]
        hidden = {v["id"] for v in self.visitors.values() if v["you"]}
        hour = [e for e in self.events if e["at"] > now - 3600 and e.get("vid") not in hidden]
        top = collections.Counter(e["joke"] for e in hour if e.get("joke") in self.jokes and e["kind"] in ("open", "play", "gif", "page"))
        today = collections.Counter()
        for v in people:
            today.update(v["counts"])
        today["render"] = sum(v["counts"]["render"] for v in self.visitors.values())  # yours too
        minute = int(now // 60)
        robots = {v["id"] for v in self.visitors.values() if not self.real(v)} | hidden
        half = minute // 30  # half-hours, the last one still running
        halves = [set().union(*(self.minutes.get(m, ()) for m in range(h * 30, h * 30 + 30))) for h in range(half - 47, half + 1)]
        return {"online": sum(now - v["last"] < ONLINE for v in people), "hour": sum(now - v["last"] < 3600 for v in people),
                "today": len(people), "counts": dict(today),
                "minutes": [len(self.minutes.get(m, set()) - robots) for m in range(minute - 59, minute + 1)],
                "halves": [len(who - robots) for who in halves], "since": half * 1800,
                "top": top.most_common(8), "opened": self.opened,
                "sources": collections.Counter(e["from"] for e in hour if e.get("from") and e["kind"] != "shared").most_common(6)}

    def snapshot(self, after=None):
        """Everything the page shows, or what changed after a version: {version, now, events, visitors, totals, jokes}."""
        events, kinds = [], collections.Counter()
        for e in reversed(self.events):
            if after is not None and e["n"] <= after[1]:
                break
            kinds[e["kind"]] += 1
            if kinds[e["kind"]] <= SHOWN_PER_KIND:
                events.append(e)
        events.reverse()
        changed = [e for e in self.creations if after and e["rev"] > after[0] and e["n"] <= after[1]]
        visitors = [v for v in self.visitors.values() if (v["you"] and v["known"] or self.real(v)) and (after is None or v["version"] > after[0])]
        visitors = sorted(visitors, key=lambda v: -v["last"])[:SHOWN_VISITORS]
        named = {v["id"] for v in visitors}  # and whoever did the events shown
        visitors += [self.visitors[i] for i in {e.get("vid") for e in events} - named if i in self.visitors]
        totals = self.totals()
        ids = {e.get("joke") for e in events} | {(v[k] or {}).get("joke") for v in visitors for k in ("now", "editing")} | {j for j, _ in totals["top"]}
        return {"now": time.time(), "events": events, "changed": changed, "visitors": [self.public_visitor(v) for v in visitors], "totals": totals,
                "count": len(self.jokes), "jokes": {i: self.jokes[i] for i in ids if i in self.jokes}}

    # ------------------------------------------------------------------ following the log

    def start(self):
        with self.changed:
            if not self.started:
                self.started = True
                threading.Thread(target=self.follow, daemon=True).start()

    def follow(self):
        first = True
        try:  # the day before, for the last 24 hours
            if time.time() - os.path.getmtime(self.log + ".1") < 86400:
                with open(self.log + ".1", encoding="utf8", errors="replace") as f:
                    while lines := f.readlines(1 << 20):
                        with self.changed:
                            self.load_jokes()
                            for line in lines:
                                self.feed(line)
        except OSError:
            pass
        while True:
            try:
                with open(self.log, encoding="utf8", errors="replace") as f:
                    inode, rest = os.fstat(f.fileno()).st_ino, ""
                    if first and os.path.getsize(self.log) > MAX_BACKLOG:
                        f.seek(os.path.getsize(self.log) - MAX_BACKLOG)
                    first = False
                    while True:
                        chunk = f.read(1 << 20)
                        if chunk:
                            lines = (rest + chunk).split("\n")
                            rest = lines.pop()
                            with self.changed:
                                self.load_jokes()
                                for line in lines:
                                    self.feed(line)
                                self.changed.notify_all()
                            continue
                        if not self.ready:
                            with self.changed:
                                self.ready = True
                                self.changed.notify_all()
                        time.sleep(0.4)
                        st = os.stat(self.log)
                        if st.st_ino != inode or st.st_size < f.tell():
                            break  # rotated
            except Exception as e:
                print("live:", type(e).__name__, e, file=sys.stderr, flush=True)
                time.sleep(3)

    def stream(self, write):
        """Sends server-sent events through write() until it fails: everything first, then each second
        what changed (and the totals every 5 s, as people leave without a log line)."""
        self.start()
        with self.changed:
            self.changed.wait_for(lambda: self.ready, timeout=20)
            seen, data = (self.version, self.next_event - 1), self.snapshot()
        write("event: all\ndata: %s\n\n" % json.dumps(data, ensure_ascii=False))
        quiet = 0
        while True:
            time.sleep(1)
            with self.changed:
                if self.version == seen[0] and quiet < 5:
                    quiet += 1
                    continue
                seen, data = (self.version, self.next_event - 1), self.snapshot(seen)
            quiet = 0
            write("event: more\ndata: %s\n\n" % json.dumps(data, ensure_ascii=False))


def time_in_paris(at):
    return datetime.datetime.fromtimestamp(at, PARIS)


def at_gap(a, b):
    return abs(a - b)


if __name__ == "__main__":
    live = Live(sys.argv[1])
    live.load_jokes()
    t0 = time.time()
    with open(sys.argv[1], encoding="utf8", errors="replace") as log:
        n = 0
        for n, text in enumerate(log, 1):
            live.feed(text)
    s = live.snapshot()
    print("%d lines in %.1f s, %d scanners left out" % (n, time.time() - t0, len(live.banned)))
    print(json.dumps(s["totals"], ensure_ascii=False))
    for e in s["events"][-12:]:
        who = live.visitors.get(e.get("vid"), {})
        print(time.strftime("%H:%M:%S", time.gmtime(e["at"])), who.get("name", "-"), who.get("device", ""), e["kind"], e.get("from", ""),
              s["jokes"].get(e.get("joke"), {}).get("title", "")[:50])
