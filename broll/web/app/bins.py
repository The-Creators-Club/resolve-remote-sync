"""Bins: the editors' own folders of archive clips, like bins in Resolve.

2026-12-07, the owner: "the folders and things, their order, their name,
should be controllable in the UI. I should be able to select clips, drag them
around, move them around, rename, etc freely, like bins in resolve, regardless
of their placement on disk." The sidebar's other two roots (Downloads by
subject, Our Footage by share and folder) are DERIVED from the index and
nobody can rearrange them; bins are the third root, and nothing in them is
derived from anything.

**A SEPARATE DATABASE, `bins.db`, BESIDE broll.db -- NOT NEW TABLES IN
broll.db.** The same reasoning as client_folders.py, which this copies:
broll.db is the search INDEX, which the base rig rebuilds and pushes over the
live copy with server/publish_db.py, and a publish must never be able to take
an editor's hand-made bins with it. Same data root, so the same snapshot
schedule and restore runbook cover it.

**A clip is referenced by `videos.id` AND by its (share, rel_path) identity**
(and, like client folders since broll-1 2026-09-03, by its content hash as a
third, last-resort identity: the sorter's /api/ingest/moved rewrites
rel_path, and a bin should keep a clip the sorter filed). An id is only as
stable as the next index build; `resolve` re-finds each item by name when its
stored id no longer names the clip it was binned as, and heals the stored id
so the next read is one lookup again. An item none of the three finds is left
in the ledger (the next publish may bring the clip back) but is not shown or
counted.

A clip may sit in several bins (a copy); a MOVE is remove-from-source plus
add-to-target in ONE transaction, so a failure half way never leaves the clip
in neither bin or in both.

Nothing here knows about HTTP: routes_bins.py is the door, and search.py asks
`scope_video_ids` what a bin holds when a search is scoped to one.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app import config

log = logging.getLogger("broll.bins")

SCHEMA_VERSION = 1

# What an editor may type for a bin name. Refused (422) rather than cut: a
# name shortened behind the editor's back is a bin they cannot find.
MAX_NAME = 200
# One import call (a Resolve project's whole media pool, mirrored by a
# script). Sized well past the measured need (~4,000 clips, a few hundred
# bins) and well under the dashboard's 4 MB body ceiling.
MAX_IMPORT_BINS = 5000
MAX_IMPORT_ITEMS = 50000
MAX_IMPORT_DEPTH = 64
# How many unmatched (share, rel_path) pairs an import echoes back. The count
# is always exact; the sample is what a script prints so somebody can see WHY.
UNMATCHED_SAMPLE = 200

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bins (
    -- AUTOINCREMENT: a deleted bin's number is never handed to a new one, so
    -- a page or URL still holding it (`#bin=12`) finds nothing rather than
    -- somebody else's bin.
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    -- NULL = a top-level bin, directly under the Bins root.
    parent_id   INTEGER REFERENCES bins(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    -- Order among siblings, 0-based and kept dense by every write here.
    position    INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bins_parent ON bins(parent_id, position);

CREATE TABLE IF NOT EXISTS bin_items (
    id          INTEGER PRIMARY KEY,
    bin_id      INTEGER NOT NULL REFERENCES bins(id) ON DELETE CASCADE,
    -- broll.db's videos.id when the item was last resolved. Healed on read.
    video_id    INTEGER NOT NULL,
    -- The clip's identity in broll.db, carried so a rebuilt index (new ids,
    -- same files) re-finds it by name.
    share       TEXT NOT NULL,
    rel_path    TEXT NOT NULL,
    -- videos.hash at the time it was binned: the third identity, for a clip
    -- that was moved on disk since. Blank never matches.
    hash        TEXT NOT NULL DEFAULT '',
    -- Order inside the bin, 0-based and kept dense.
    position    INTEGER NOT NULL,
    added_at    TEXT NOT NULL,
    UNIQUE (bin_id, share, rel_path)
);
CREATE INDEX IF NOT EXISTS idx_bin_items_bin ON bin_items(bin_id, position);
CREATE INDEX IF NOT EXISTS idx_bin_items_video ON bin_items(video_id);
"""


class BinError(ValueError):
    """Well-formed but not doable (a cycle, an empty name ...). 422."""


class BinNotFound(BinError):
    """No such bin. 404."""


# --- schema / connections ------------------------------------------------------

def get_db_path() -> Path:
    return config.get_data_root() / "bins.db"


def _schema_statements(script: str) -> list[str]:
    """`_SCHEMA` split into statements so the create runs inside ONE
    transaction (client_folders broll-3: `executescript` commits first, and a
    process killed half way left tables at user_version 0 for ever)."""
    out: list[str] = []
    buffer = ""
    for line in script.splitlines(True):
        buffer += line
        if buffer.strip() and sqlite3.complete_statement(buffer):
            out.append(buffer)
            buffer = ""
    if buffer.strip():
        out.append(buffer)
    return out


def ensure_schema(db_path: Path | None = None) -> None:
    """Create bins.db if it is missing. Idempotent. A file newer than this
    code is refused, like broll.db's and client_shares.db's."""
    path = db_path or get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            conn.execute("BEGIN IMMEDIATE")
            try:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    for statement in _schema_statements(_SCHEMA):
                        conn.execute(statement)
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                    version = SCHEMA_VERSION
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"FATAL: {path} has user_version={version}, newer than this app "
                f"supports (max {SCHEMA_VERSION}). Upgrade the web app before "
                "pointing it at this data root.")
    finally:
        conn.close()


def ensure_schema_best_effort(db_path: Path | None = None) -> bool:
    """`ensure_schema`, logged and swallowed (client_folders broll-5): bins
    are one feature of this app and do not get to stop it booting. The
    "newer user_version" RuntimeError stays fatal on purpose."""
    try:
        ensure_schema(db_path)
    except (sqlite3.Error, OSError):
        log.exception("bins.db: ensure_schema failed, carrying on")
        return False
    return True


def open_connection(db_path: Path | None = None) -> sqlite3.Connection:
    """Autocommit connection; every write here opens its own explicit
    transaction through `_tx`, so a multi-statement change is all or nothing
    by construction rather than by remembering to commit."""
    conn = sqlite3.connect(db_path or get_db_path(), check_same_thread=False,
                           isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def get_bins_db() -> Iterator[sqlite3.Connection]:
    """FastAPI dependency: a per-request connection to bins.db, schema ensured
    on the way in (one PRAGMA when the file exists)."""
    ensure_schema_best_effort()
    conn = open_connection()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def _tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """One IMMEDIATE transaction: the write lock is taken up front, so a
    read-then-write (a cycle check, then the move) cannot be raced by another
    request in between."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def clean_name(value: str | None) -> str:
    name = " ".join((value or "").split())
    if not name:
        raise BinError("a bin needs a name")
    if len(name) > MAX_NAME:
        raise BinError(f"a bin name is at most {MAX_NAME} characters")
    return name


# --- bins ------------------------------------------------------------------------

def get_bin(conn: sqlite3.Connection, bin_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM bins WHERE id = ?", (bin_id,)).fetchone()


def _bin_or_raise(conn: sqlite3.Connection, bin_id: int) -> sqlite3.Row:
    row = get_bin(conn, bin_id)
    if row is None:
        raise BinNotFound("no such bin")
    return row


def _sibling_ids(conn: sqlite3.Connection, parent_id: int | None,
                 exclude: int | None = None) -> list[int]:
    rows = conn.execute(
        "SELECT id FROM bins WHERE parent_id IS ? ORDER BY position, id",
        (parent_id,)).fetchall()
    return [r["id"] for r in rows if r["id"] != exclude]


def _write_sibling_order(conn: sqlite3.Connection, ids: list[int]) -> None:
    conn.executemany("UPDATE bins SET position = ? WHERE id = ?",
                     [(i, bid) for i, bid in enumerate(ids)])


def _clamp(position: int | None, length: int) -> int:
    if position is None or position > length:
        return length
    return max(0, int(position))


def create_bin(conn: sqlite3.Connection, name: str, parent_id: int | None = None,
               position: int | None = None) -> sqlite3.Row:
    """A new bin under `parent_id` (None = top level), at sibling index
    `position` (None or past the end = last)."""
    clean = clean_name(name)
    with _tx(conn):
        if parent_id is not None:
            _bin_or_raise(conn, parent_id)
        now = now_iso()
        cur = conn.execute(
            "INSERT INTO bins (parent_id, name, position, created_at, updated_at) "
            "VALUES (?, ?, 0, ?, ?)", (parent_id, clean, now, now))
        new_id = cur.lastrowid
        order = _sibling_ids(conn, parent_id, exclude=new_id)
        order.insert(_clamp(position, len(order)), new_id)
        _write_sibling_order(conn, order)
    return _bin_or_raise(conn, new_id)


def rename_bin(conn: sqlite3.Connection, bin_id: int, name: str) -> sqlite3.Row:
    clean = clean_name(name)
    with _tx(conn):
        _bin_or_raise(conn, bin_id)
        conn.execute("UPDATE bins SET name = ?, updated_at = ? WHERE id = ?",
                     (clean, now_iso(), bin_id))
    return _bin_or_raise(conn, bin_id)


def _ancestors(conn: sqlite3.Connection, bin_id: int | None) -> list[int]:
    """`bin_id` and every bin above it. Bounded by the bin count, so a ledger
    that somehow already holds a cycle cannot hang the request."""
    out: list[int] = []
    seen: set[int] = set()
    current = bin_id
    while current is not None and current not in seen:
        seen.add(current)
        out.append(current)
        row = conn.execute("SELECT parent_id FROM bins WHERE id = ?", (current,)).fetchone()
        current = row["parent_id"] if row is not None else None
    return out


def move_bin(conn: sqlite3.Connection, bin_id: int, parent_id: int | None,
             position: int | None = None) -> sqlite3.Row:
    """Re-parent and/or reorder a bin. `position` is the index among the NEW
    siblings with this bin taken out (None = last). A bin cannot go inside
    itself or any of its own sub-bins."""
    with _tx(conn):
        row = _bin_or_raise(conn, bin_id)
        if parent_id is not None:
            _bin_or_raise(conn, parent_id)
            if bin_id in _ancestors(conn, parent_id):
                raise BinError("a bin cannot go inside itself or one of its own sub-bins")
        old_parent = row["parent_id"]
        conn.execute("UPDATE bins SET parent_id = ?, updated_at = ? WHERE id = ?",
                     (parent_id, now_iso(), bin_id))
        if old_parent != parent_id:
            _write_sibling_order(conn, _sibling_ids(conn, old_parent, exclude=bin_id))
        order = _sibling_ids(conn, parent_id, exclude=bin_id)
        order.insert(_clamp(position, len(order)), bin_id)
        _write_sibling_order(conn, order)
    return _bin_or_raise(conn, bin_id)


def subtree_ids(conn: sqlite3.Connection, bin_id: int) -> list[int]:
    """`bin_id` and every bin under it, depth first in sibling order: the
    order a scoped browse lists them in."""
    rows = conn.execute("SELECT id, parent_id FROM bins ORDER BY position, id").fetchall()
    children: dict[int | None, list[int]] = {}
    for r in rows:
        children.setdefault(r["parent_id"], []).append(r["id"])
    out: list[int] = []
    seen: set[int] = set()
    stack = [bin_id]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        out.append(current)
        stack.extend(reversed(children.get(current, [])))
    return out


def delete_bin(conn: sqlite3.Connection, bin_id: int) -> int:
    """Delete a bin, its sub-bins and their item rows. The clips themselves
    are untouched: an item row is a reference, never the footage. Answers how
    many bins went."""
    with _tx(conn):
        row = _bin_or_raise(conn, bin_id)
        doomed = subtree_ids(conn, bin_id)
        # ON DELETE CASCADE does this too; spelled out so a connection opened
        # without `PRAGMA foreign_keys` (a hand-run sqlite3 shell, an older
        # helper) cannot leave orphan items that count towards nothing.
        conn.executemany("DELETE FROM bin_items WHERE bin_id = ?", [(b,) for b in doomed])
        for b in reversed(doomed):
            conn.execute("DELETE FROM bins WHERE id = ?", (b,))
        _write_sibling_order(conn, _sibling_ids(conn, row["parent_id"]))
    return len(doomed)


# --- resolving items against the index ------------------------------------------

def _visible_ids(index_conn: sqlite3.Connection, ids: list[int]) -> set[int]:
    """Which of `ids` browse can show. search.BROWSE_PREDICATE, not a copy of
    it, so a bin's count is what clicking it returns (BROLL-10's rule)."""
    if not ids:
        return set()
    from app.search import BROWSE_PREDICATE  # search imports this module
    rows = index_conn.execute(
        f"SELECT v.id FROM videos v WHERE v.id IN (SELECT value FROM json_each(?)) "
        f"AND {BROWSE_PREDICATE}", (json.dumps(sorted(set(ids))),)).fetchall()
    return {r[0] for r in rows}


def resolve(conn: sqlite3.Connection, index_conn: sqlite3.Connection,
            items: list[sqlite3.Row], heal: bool = True) -> dict[int, int | None]:
    """{item row id: the CURRENT videos.id it is, or None}.

    By stored id when that row still has the item's (share, rel_path); else by
    (share, rel_path); else by a hash that names exactly one clip in the share
    (client_folders._resolve_item's rule, batched: a mirrored Resolve project
    is thousands of items, and after an index rebuild every one of them takes
    the slow road once). Healing writes the found id (and, for a hash find,
    the clip's new path) back, best effort: this runs on the search path,
    which must never 500 because bins.db was busy.
    """
    out: dict[int, int | None] = {}
    if not items:
        return out
    stored_ids = sorted({it["video_id"] for it in items})
    by_id = {r["id"]: (r["share"], r["rel_path"]) for r in index_conn.execute(
        "SELECT id, share, rel_path FROM videos WHERE id IN (SELECT value FROM json_each(?))",
        (json.dumps(stored_ids),))}
    heal_ids: list[tuple[int, int]] = []
    heal_paths: list[tuple[int, str, int]] = []
    for it in items:
        if by_id.get(it["video_id"]) == (it["share"], it["rel_path"]):
            out[it["id"]] = it["video_id"]
            continue
        found = index_conn.execute(
            "SELECT id FROM videos WHERE share = ? AND rel_path = ?",
            (it["share"], it["rel_path"])).fetchone()
        if found is not None:
            out[it["id"]] = found[0]
            heal_ids.append((found[0], it["id"]))
            continue
        video_hash = it["hash"] or ""
        if video_hash:
            rows = index_conn.execute(
                "SELECT id, rel_path FROM videos WHERE share = ? AND hash = ?",
                (it["share"], video_hash)).fetchall()
            if len(rows) == 1:
                out[it["id"]] = rows[0]["id"]
                heal_paths.append((rows[0]["id"], rows[0]["rel_path"], it["id"]))
                continue
        out[it["id"]] = None
    if heal and (heal_ids or heal_paths):
        try:
            with _tx(conn):
                conn.executemany("UPDATE bin_items SET video_id = ? WHERE id = ?", heal_ids)
                # OR IGNORE: the bin may already hold the clip under its new
                # path (binned again after the move); the old row then simply
                # keeps its stale path and resolves by hash again next time.
                conn.executemany(
                    "UPDATE OR IGNORE bin_items SET video_id = ?, rel_path = ? WHERE id = ?",
                    heal_paths)
        except sqlite3.Error:
            log.warning("bins.db: could not store re-resolved clip ids (busy?)", exc_info=True)
    return out


def _items_of(conn: sqlite3.Connection, bin_ids: list[int] | None = None) -> list[sqlite3.Row]:
    if bin_ids is None:
        return conn.execute(
            "SELECT * FROM bin_items ORDER BY bin_id, position, id").fetchall()
    return conn.execute(
        "SELECT * FROM bin_items WHERE bin_id IN (SELECT value FROM json_each(?)) "
        "ORDER BY bin_id, position, id", (json.dumps(bin_ids),)).fetchall()


def scope_video_ids(index_conn: sqlite3.Connection, bin_id: int,
                    conn: sqlite3.Connection | None = None) -> list[int]:
    """The current, browsable clip ids a search scoped to `bin_id` may
    return: the bin's own items in their order, then each sub-bin's (depth
    first), each clip once. An unknown bin is an empty scope, not an error:
    a stale URL or a bin deleted in another tab must show "no clips", never
    the whole archive.

    Opens bins.db itself when not handed a connection, because search.py
    is called with the index connection only. A bins.db that cannot be opened
    is an empty scope too, logged.
    """
    own = conn is None
    try:
        if own:
            ensure_schema_best_effort()
            conn = open_connection()
        if get_bin(conn, bin_id) is None:
            return []
        ids = subtree_ids(conn, bin_id)
        items = _items_of(conn, ids)
        resolved = resolve(conn, index_conn, items)
    except sqlite3.Error:
        log.exception("bins.db: could not read bin %s for a scoped search", bin_id)
        return []
    finally:
        if own and conn is not None:
            conn.close()
    rank = {b: i for i, b in enumerate(ids)}
    ordered = sorted(items, key=lambda it: (rank[it["bin_id"]], it["position"], it["id"]))
    candidates = [resolved[it["id"]] for it in ordered if resolved.get(it["id"]) is not None]
    visible = _visible_ids(index_conn, candidates)
    out: list[int] = []
    seen: set[int] = set()
    for vid in candidates:
        if vid in visible and vid not in seen:
            seen.add(vid)
            out.append(vid)
    return out


def tree(conn: sqlite3.Connection, index_conn: sqlite3.Connection) -> dict[str, Any]:
    """Every bin, nested, with counts.

    `count` is the number of DISTINCT browsable clips in the bin and all its
    sub-bins, i.e. exactly what a click returns (a clip copied into a bin and
    its sub-bin is one clip, not two). `own_count` is the bin's own items
    only. `total` is the distinct count across every bin, for the root.
    """
    bins = conn.execute("SELECT * FROM bins ORDER BY position, id").fetchall()
    items = _items_of(conn)
    resolved = resolve(conn, index_conn, items)
    visible = _visible_ids(index_conn, [v for v in resolved.values() if v is not None])
    own: dict[int, set[int]] = {}
    for it in items:
        vid = resolved.get(it["id"])
        if vid is not None and vid in visible:
            own.setdefault(it["bin_id"], set()).add(vid)
    children: dict[int | None, list[sqlite3.Row]] = {}
    for b in bins:
        children.setdefault(b["parent_id"], []).append(b)

    seen: set[int] = set()

    def build(row: sqlite3.Row) -> tuple[dict, set[int]]:
        seen.add(row["id"])
        clips = set(own.get(row["id"], ()))
        kids = []
        for child in children.get(row["id"], []):
            if child["id"] in seen:
                continue
            node, child_clips = build(child)
            kids.append(node)
            clips |= child_clips
        return ({"id": row["id"], "parent_id": row["parent_id"], "name": row["name"],
                 "position": row["position"], "count": len(clips),
                 "own_count": len(own.get(row["id"], ())), "children": kids}, clips)

    roots, everything = [], set()
    for row in children.get(None, []):
        node, clips = build(row)
        roots.append(node)
        everything |= clips
    return {"bins": roots, "total": len(everything)}


def bin_path(conn: sqlite3.Connection, bin_id: int) -> list[str]:
    """The names from the top bin down to this one (for "bin: A / B")."""
    names = []
    for b in reversed(_ancestors(conn, bin_id)):
        row = get_bin(conn, b)
        if row is not None:
            names.append(row["name"])
    return names


# --- items -----------------------------------------------------------------------

def _identities(index_conn: sqlite3.Connection,
                video_ids: list[int]) -> dict[int, tuple[str, str, str]]:
    rows = index_conn.execute(
        "SELECT id, share, rel_path, hash FROM videos "
        "WHERE id IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(set(int(v) for v in video_ids))),)).fetchall()
    return {r["id"]: (r["share"], r["rel_path"], r["hash"] or "") for r in rows}


def _ordered_items(conn: sqlite3.Connection, bin_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM bin_items WHERE bin_id = ? ORDER BY position, id", (bin_id,)).fetchall()


def _write_item_order(conn: sqlite3.Connection, item_ids: list[int]) -> None:
    conn.executemany("UPDATE bin_items SET position = ? WHERE id = ?",
                     [(i, iid) for i, iid in enumerate(item_ids)])


def _insert_index(conn: sqlite3.Connection, index_conn: sqlite3.Connection,
                  rows: list[sqlite3.Row], before: int | None) -> int:
    """Where in `rows` (a bin's items, in order) the item that IS clip
    `before` sits; the end when `before` is None or not in the bin."""
    if before is None:
        return len(rows)
    resolved = resolve(conn, index_conn, rows, heal=False)
    for i, row in enumerate(rows):
        if resolved.get(row["id"]) == int(before):
            return i
    return len(rows)


def _add(conn: sqlite3.Connection, index_conn: sqlite3.Connection, bin_id: int,
         video_ids: list[int], before: int | None) -> dict[str, list[int]]:
    """The body of add_items, inside the caller's transaction."""
    _bin_or_raise(conn, bin_id)
    idents = _identities(index_conn, video_ids)
    existing = _ordered_items(conn, bin_id)
    present = {(r["share"], r["rel_path"]) for r in existing}
    at = _insert_index(conn, index_conn, existing, before)
    added, already, missing = [], [], []
    new_rows: list[int] = []
    now = now_iso()
    for vid in dict.fromkeys(int(v) for v in video_ids):
        ident = idents.get(vid)
        if ident is None:
            missing.append(vid)
            continue
        share, rel_path, video_hash = ident
        if (share, rel_path) in present:
            already.append(vid)
            continue
        cur = conn.execute(
            "INSERT INTO bin_items (bin_id, video_id, share, rel_path, hash, position, added_at) "
            "VALUES (?, ?, ?, ?, ?, 0, ?)", (bin_id, vid, share, rel_path, video_hash, now))
        new_rows.append(cur.lastrowid)
        present.add((share, rel_path))
        added.append(vid)
    order = [r["id"] for r in existing]
    order[at:at] = new_rows
    _write_item_order(conn, order)
    conn.execute("UPDATE bins SET updated_at = ? WHERE id = ?", (now, bin_id))
    return {"added": added, "already": already, "missing": missing}


def _remove(conn: sqlite3.Connection, index_conn: sqlite3.Connection, bin_id: int,
            video_ids: list[int]) -> list[int]:
    """The body of remove_items, inside the caller's transaction. Matches each
    item by what it RESOLVES to now, so the id the page sends (a current one)
    finds the row even when the stored id is from before a rebuild; an id the
    index no longer has matches items stored under it that resolve to
    nothing (pulling out a clip that has gone)."""
    _bin_or_raise(conn, bin_id)
    wanted = {int(v) for v in video_ids}
    rows = _ordered_items(conn, bin_id)
    resolved = resolve(conn, index_conn, rows, heal=False)
    doomed = [r["id"] for r in rows
              if resolved.get(r["id"]) in wanted
              or (resolved.get(r["id"]) is None and r["video_id"] in wanted)]
    removed = sorted({resolved.get(r["id"]) or r["video_id"]
                      for r in rows if r["id"] in set(doomed)})
    conn.executemany("DELETE FROM bin_items WHERE id = ?", [(d,) for d in doomed])
    _write_item_order(conn, [r["id"] for r in rows if r["id"] not in set(doomed)])
    conn.execute("UPDATE bins SET updated_at = ? WHERE id = ?", (now_iso(), bin_id))
    return removed


def add_items(conn: sqlite3.Connection, index_conn: sqlite3.Connection, bin_id: int,
              video_ids: list[int], before: int | None = None) -> dict[str, list[int]]:
    """Put clips in a bin (a copy: they stay wherever else they are), in the
    order given, before the clip `before` (None = at the end). Idempotent: a
    clip already in the bin is reported `already` and not moved; an id the
    index does not know is reported `missing` and skipped, so one stale card
    in a dragged selection does not refuse the other forty."""
    with _tx(conn):
        return _add(conn, index_conn, bin_id, video_ids, before)


def remove_items(conn: sqlite3.Connection, index_conn: sqlite3.Connection, bin_id: int,
                 video_ids: list[int]) -> list[int]:
    """Take clips out of a bin. The clips themselves are untouched."""
    with _tx(conn):
        return _remove(conn, index_conn, bin_id, video_ids)


def move_items(conn: sqlite3.Connection, index_conn: sqlite3.Connection, from_bin: int,
               to_bin: int, video_ids: list[int],
               before: int | None = None) -> dict[str, list[int]]:
    """Move clips from one bin to another in ONE transaction: either both
    halves happen or neither does. Moving within one bin is a reorder."""
    if from_bin == to_bin:
        reorder_items(conn, index_conn, to_bin, video_ids, before)
        return {"added": [], "already": [int(v) for v in video_ids], "missing": [],
                "removed": []}
    with _tx(conn):
        _bin_or_raise(conn, from_bin)
        result: dict[str, list[int]] = dict(_add(conn, index_conn, to_bin, video_ids, before))
        result["removed"] = _remove(conn, index_conn, from_bin, video_ids)
    return result


def reorder_items(conn: sqlite3.Connection, index_conn: sqlite3.Connection, bin_id: int,
                  video_ids: list[int], before: int | None = None) -> None:
    """Move the listed clips (in the order listed) to just before clip
    `before`, or to the end. Ids not in the bin are ignored, so a stale page
    cannot remove anything by reordering."""
    with _tx(conn):
        _bin_or_raise(conn, bin_id)
        rows = _ordered_items(conn, bin_id)
        resolved = resolve(conn, index_conn, rows, heal=False)
        by_vid: dict[int, int] = {}
        for r in rows:
            vid = resolved.get(r["id"])
            if vid is not None and vid not in by_vid:
                by_vid[vid] = r["id"]
        moving = [by_vid[v] for v in dict.fromkeys(int(v) for v in video_ids) if v in by_vid]
        moving_set = set(moving)
        rest = [r["id"] for r in rows if r["id"] not in moving_set]
        at = len(rest)
        if before is not None and int(before) in by_vid:
            target = by_vid[int(before)]
            if target in moving_set:
                # Dropped onto one of the dragged cards: land where the
                # first item after it that is not moving sits.
                idx = [r["id"] for r in rows].index(target)
                after = [r["id"] for r in rows[idx:] if r["id"] not in moving_set]
                at = rest.index(after[0]) if after else len(rest)
            else:
                at = rest.index(target)
        rest[at:at] = moving
        _write_item_order(conn, rest)
        conn.execute("UPDATE bins SET updated_at = ? WHERE id = ?", (now_iso(), bin_id))


# --- import (a Resolve media pool, mirrored by a script) -------------------------

def _count_tree(node: dict, depth: int = 0) -> tuple[int, int]:
    if depth > MAX_IMPORT_DEPTH:
        raise BinError(f"the bin tree is nested more than {MAX_IMPORT_DEPTH} deep")
    n_bins, n_items = 1, len(node.get("items") or [])
    for child in node.get("children") or []:
        b, i = _count_tree(child, depth + 1)
        n_bins += b
        n_items += i
    return n_bins, n_items


def _match(index_conn: sqlite3.Connection, share: str, rel_path: str,
           cache: dict[tuple[str, str], tuple[int, str, str, str] | None]
           ) -> tuple[int, str, str, str] | None:
    """The videos row a (share, rel_path) names: exact first, then the other
    Unicode normal form (CR-90: a path a Mac reported is NFD, the index is
    NFC, and the two spellings are different bytes). A matched DUPLICATE
    resolves to its canonical copy, the one browse shows."""
    key = (share, rel_path)
    if key in cache:
        return cache[key]
    found = None
    for candidate in dict.fromkeys((rel_path, unicodedata.normalize("NFC", rel_path),
                                    unicodedata.normalize("NFD", rel_path))):
        row = index_conn.execute(
            "SELECT id, share, rel_path, hash, duplicate_of FROM videos "
            "WHERE share = ? AND rel_path = ?", (share, candidate)).fetchone()
        if row is not None:
            if row["duplicate_of"] is not None:
                canon = index_conn.execute(
                    "SELECT id, share, rel_path, hash FROM videos WHERE id = ?",
                    (row["duplicate_of"],)).fetchone()
                if canon is not None:
                    row = canon
            found = (row["id"], row["share"], row["rel_path"], row["hash"] or "")
            break
    cache[key] = found
    return found


def import_tree(conn: sqlite3.Connection, index_conn: sqlite3.Connection, node: dict,
                parent_id: int | None = None, replace: bool = False) -> dict[str, Any]:
    """Create `node` ({name, children: [...], items: [{share, rel_path}]})
    and everything under it as bins below `parent_id`, in one transaction.

    Items are matched to clips by (share, rel_path); one that matches no clip
    is counted and sampled in the answer, not stored (an item row needs a clip
    to point at). `replace=True` first deletes a sibling bin of the same name
    under the parent, so a script can re-mirror a project without stacking up
    copies of it.
    """
    n_bins, n_items = _count_tree(node)
    if n_bins > MAX_IMPORT_BINS:
        raise BinError(f"an import may create at most {MAX_IMPORT_BINS} bins ({n_bins} sent)")
    if n_items > MAX_IMPORT_ITEMS:
        raise BinError(f"an import may carry at most {MAX_IMPORT_ITEMS} clips ({n_items} sent)")
    cache: dict[tuple[str, str], tuple[int, str, str, str] | None] = {}
    stats = {"bins": 0, "matched": 0, "unmatched": 0, "duplicates": 0}
    unmatched: list[dict[str, str]] = []
    now = now_iso()

    def make(spec: dict, parent: int | None, position: int) -> int:
        cur = conn.execute(
            "INSERT INTO bins (parent_id, name, position, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)", (parent, clean_name(spec.get("name")), position, now, now))
        bin_id = cur.lastrowid
        stats["bins"] += 1
        rows = []
        present: set[tuple[str, str]] = set()
        for item in spec.get("items") or []:
            share = str(item.get("share") or "")
            rel_path = str(item.get("rel_path") or "").replace("\\", "/").lstrip("/")
            hit = _match(index_conn, share, rel_path, cache) if share and rel_path else None
            if hit is None:
                stats["unmatched"] += 1
                if len(unmatched) < UNMATCHED_SAMPLE:
                    unmatched.append({"share": share, "rel_path": rel_path})
                continue
            vid, vshare, vrel, vhash = hit
            if (vshare, vrel) in present:
                stats["duplicates"] += 1
                continue
            present.add((vshare, vrel))
            rows.append((bin_id, vid, vshare, vrel, vhash, len(rows), now))
            stats["matched"] += 1
        conn.executemany(
            "INSERT INTO bin_items (bin_id, video_id, share, rel_path, hash, position, added_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        for i, child in enumerate(spec.get("children") or []):
            make(child, bin_id, i)
        return bin_id

    with _tx(conn):
        if parent_id is not None:
            _bin_or_raise(conn, parent_id)
        name = clean_name(node.get("name"))
        replaced = 0
        if replace:
            for row in conn.execute("SELECT id FROM bins WHERE parent_id IS ? AND name = ?",
                                    (parent_id, name)).fetchall():
                doomed = subtree_ids(conn, row["id"])
                conn.executemany("DELETE FROM bin_items WHERE bin_id = ?",
                                 [(b,) for b in doomed])
                for b in reversed(doomed):
                    conn.execute("DELETE FROM bins WHERE id = ?", (b,))
                replaced += 1
        siblings = _sibling_ids(conn, parent_id)
        root_id = make(node, parent_id, len(siblings))
        _write_sibling_order(conn, [*siblings, root_id])
    return {"id": root_id, "replaced": replaced, **stats, "unmatched_sample": unmatched}
