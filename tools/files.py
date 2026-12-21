"""Changing the site's files while people are reading them (prepare.py writes into the folder nginx serves)."""
import gzip
import json
import os
import re
import sys
import time

GRACE = 86400  # seconds a file no page links to any more is kept, for the pages opened before


def write(path, content):
    """Writes a whole file (text or bytes) beside its place, then swaps it in: a reader gets the old one
    or the new one, never a part."""
    part = os.path.join(os.path.dirname(path), ".%s.%d.part" % (os.path.basename(path), os.getpid()))
    try:
        with open(part, "wb") as f:
            f.write(content if isinstance(content, bytes) else content.encode())
        os.replace(part, path)
    finally:
        if os.path.exists(part):
            os.remove(part)


def copy(source, target):
    """write() with a file's content; for shutil.copytree."""
    with open(source, "rb") as f:
        write(target, f.read())
    return target


def remove_later(folder, names):
    """Removes from the folder the files that have been in this list of unused ones for GRACE.
    A name that leaves the list, because it is used again, starts over."""
    path = os.path.join(folder, ".unused.json")
    try:
        with open(path, encoding="utf8") as f:
            since = json.load(f)
    except (OSError, ValueError):
        since = {}
    now = time.time()
    unused = {name: since.get(name, now) for name in names}
    for name in [n for n, t in unused.items() if now - t >= GRACE]:
        os.remove(os.path.join(folder, name))
        del unused[name]
    if unused != since:
        write(path, json.dumps(unused))


# The site's statistics (views.json, actions.json, daily.json, google.json) can't be computed again: nginx
# forgets its logs after two weeks. A dated copy of each is kept outside the repo.
COPIES = os.path.expanduser(os.environ.get("DOMUS_COPIES", "~/domus-sauvegardes"))
COPIES_DAYS = 60  # and the first copy of each month for ever


def copies(path):
    """The dated copies of a file, latest first."""
    name = os.path.splitext(os.path.basename(path))[0]
    found = os.listdir(COPIES) if os.path.isdir(COPIES) else []
    return [os.path.join(COPIES, f) for f in sorted(found, reverse=True) if re.fullmatch(name + r"-\d{4}-\d\d-\d\d\.json\.gz", f)]


def load_kept(path):
    """The statistics in a file, {} if there never were any. Lost or damaged, it is replaced by its latest copy:
    starting again from nothing would erase everything older than the logs."""
    try:
        with open(path, encoding="utf8") as f:
            return json.load(f)
    except FileNotFoundError:
        damaged = False
    except ValueError:
        damaged = True
    for copy_path in copies(path):
        try:
            with gzip.open(copy_path, "rt", encoding="utf8") as f:
                data = json.load(f)
        except (OSError, EOFError, ValueError):
            continue
        print("%s was %s: taken back from %s" % (path, "damaged" if damaged else "missing", copy_path), file=sys.stderr, flush=True)
        return data
    if damaged:
        raise ValueError("%s is damaged and has no copy: nothing was written over it" % path)
    return {}


def keep(path, data):
    """Writes statistics, and their copy of the day."""
    text = json.dumps(data, sort_keys=True, ensure_ascii=False)
    if not os.path.exists(path) or open(path, encoding="utf8").read() != text:
        write(path, text)
    os.makedirs(COPIES, exist_ok=True)
    name = os.path.splitext(os.path.basename(path))[0]
    write(os.path.join(COPIES, "%s-%s.json.gz" % (name, time.strftime("%Y-%m-%d", time.gmtime()))), gzip.compress(text.encode()))
    months = {}
    for copy_path in reversed(copies(path)):
        months.setdefault(copy_path[-18:-11], copy_path)
    limit = time.strftime("%Y-%m-%d", time.gmtime(time.time() - COPIES_DAYS * 86400))
    for copy_path in copies(path):
        if copy_path[-18:-8] < limit and copy_path not in months.values():
            os.remove(copy_path)
