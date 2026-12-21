"""Changing the site's files while people are reading them (prepare.py writes into the folder nginx serves)."""
import json
import os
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
