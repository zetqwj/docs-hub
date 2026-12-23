"""Private wiki state, scoped to an approved set of source files."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from difflib import unified_diff
import hashlib
import json
import sqlite3

_SCHEMA = """
CREATE TABLE IF NOT EXISTS revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT, scope TEXT, digest TEXT,
    stamp TEXT, title TEXT, body TEXT, mode TEXT
);
CREATE INDEX IF NOT EXISTS wiki_recent ON revisions(key,id);
CREATE TABLE IF NOT EXISTS threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT, title TEXT, closed INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages (
    thread INTEGER, stamp TEXT, body TEXT
);
CREATE TABLE IF NOT EXISTS daily_views (
    key TEXT, day TEXT, views INTEGER, PRIMARY KEY(key,day)
);
CREATE TRIGGER IF NOT EXISTS clear_wiki_records AFTER DELETE ON pages BEGIN
    DELETE FROM messages WHERE thread IN (SELECT id FROM threads WHERE key=old.key);
    DELETE FROM threads WHERE key=old.key;
    DELETE FROM revisions WHERE key=old.key;
    DELETE FROM daily_views WHERE key=old.key;
END;
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def setup(db):
    db.executescript(_SCHEMA)


def remember(db, key, spec, sources, digest, body, mode):
    paths = sorted(s["rel_path"] for s in sources)
    scope = hashlib.sha256(json.dumps([spec["project"], paths]).encode()).hexdigest()
    with db:
        db.execute("BEGIN IMMEDIATE")
        last = db.execute("SELECT scope,digest FROM revisions WHERE key=? ORDER BY id DESC LIMIT 1", (key,)).fetchone()
        if last and last[0] != scope:
            db.execute("DELETE FROM pages WHERE key=?", (key,))
        elif last and last[1] == digest:
            return
        db.execute("INSERT INTO pages VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET "
                   "digest=excluded.digest,body=excluded.body", (key, digest, body))
        db.execute("INSERT INTO revisions(key,scope,digest,stamp,title,body,mode) VALUES (?,?,?,?,?,?,?)",
                   (key, scope, digest, now(), spec["title"], body, mode))
        db.execute("DELETE FROM revisions WHERE key=? AND id NOT IN "
                   "(SELECT id FROM revisions WHERE key=? ORDER BY id DESC LIMIT 20)", (key, key))


def annotate(db, pages):
    for key, page in pages.items():
        row = db.execute("SELECT max(id),max(stamp),count(*) FROM revisions WHERE key=?", (key,)).fetchone()
        page.update(order=row[0] or 0, updated_at=row[1] or "", history_count=row[2],
                    discussion_count=db.execute("SELECT count(*) FROM threads WHERE key=?", (key,)).fetchone()[0])


@contextmanager
def current(compiler, key, page, *, write=False):
    with closing(sqlite3.connect(compiler.path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        row = db.execute("SELECT digest FROM pages WHERE key=?", (key,)).fetchone()
        if not row or row[0] != page["digest"] or compiler.inputs(key)[1] != row[0]:
            raise PermissionError("Page unavailable")
        yield db


def history(db, key, version, clean):
    rows = db.execute("SELECT * FROM revisions WHERE key=? ORDER BY id DESC", (key,)).fetchall()
    if not version:
        return {"versions": [dict(id=r["id"], date=r["stamp"], mode=r["mode"],
                                  subject="최초 편찬" if i == len(rows)-1 else "다시 편찬")
                             for i, r in enumerate(rows)]}
    for i, row in enumerate(rows):
        if str(row["id"]) == version:
            def lines(record):
                return clean(record["title"] + "\n\n" + record["body"]).splitlines()
            previous = rows[i+1] if i+1 < len(rows) else None
            diff = unified_diff(lines(previous) if previous else [], lines(row),
                                fromfile=previous["stamp"] if previous else "빈 문서",
                                tofile=row["stamp"], lineterm="")
            return {"diff": "\n".join(diff) or "본문 변경 없음"}
    raise KeyError(version)


def access(db, key, enabled, *, count=False):
    if not enabled:
        return {"enabled": False, "entries": []}
    if count:
        db.execute("INSERT INTO daily_views VALUES (?,?,1) ON CONFLICT(key,day) "
                   "DO UPDATE SET views=views+1", (key, now()[:10]))
        db.execute("DELETE FROM daily_views WHERE day < date('now','-29 days')")
    rows = db.execute("SELECT day,views FROM daily_views WHERE key=? AND day >= date('now','-29 days') "
                      "ORDER BY day DESC", (key,))
    return {"enabled": True, "entries": [dict(r) for r in rows]}


def discussions(db, key, clean):
    result = {}
    for row in db.execute("SELECT t.id,t.title,t.closed,m.stamp,m.body FROM threads t "
                          "JOIN messages m ON t.id=m.thread WHERE t.key=? ORDER BY t.id DESC,m.rowid", (key,)):
        thread = result.setdefault(row["id"], dict(thread_id=row["id"], title=clean(row["title"]),
                                  status="resolved" if row["closed"] else "open", messages=[]))
        thread["messages"].append(dict(body=clean(row["body"]), created_at=row["stamp"]))
    return {"threads": list(result.values())}


def post(db, key, thread, data, clean):
    def field(name, limit):
        value = data.get(name)
        if not isinstance(value, str) or not 0 < len(value.strip()) <= limit:
            raise ValueError(name)
        return clean(value.strip())
    body = field("body", 8000)
    if thread:
        row = db.execute("SELECT closed FROM threads WHERE id=? AND key=?", (thread, key)).fetchone()
        if not row:
            raise KeyError(thread)
        if row[0]:
            raise FileExistsError("Closed")
        if data.get("resolve") is True:
            db.execute("UPDATE threads SET closed=1 WHERE id=? AND key=?", (thread, key))
    else:
        thread = db.execute("INSERT INTO threads(key,title) VALUES (?,?)", (key, field("title", 140))).lastrowid
    db.execute("INSERT INTO messages VALUES (?,?,?)", (thread, now(), body))
    return {"thread_id": int(thread)}
