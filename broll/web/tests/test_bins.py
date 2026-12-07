"""Bins: the editors' own folders of archive clips (app/bins.py, 2026-12-07).

What these pin:

  1. the ledger is its OWN file, bins.db, and a bin survives broll.db being
     replaced by an index publish, including one that renumbers videos.id;
  2. the tree is the editor's: create, rename, nest, reorder, and a bin can
     never go inside itself; deleting a bin takes its sub-bins and their item
     rows and never a clip;
  3. a move between bins is one transaction;
  4. counts match what a click returns (distinct, browsable, sub-bins in);
  5. the import matches by (share, rel_path) and reports what did not match;
  6. writes need the session stamp; only the import also takes the ingest
     token;
  7. /api/search?bin= scopes browse and all three modes, and browse keeps the
     bin's own order.
"""
from __future__ import annotations

import shutil
import sqlite3

import pytest

from app import bins
from app.db import ensure_schema, open_connection
from app.search import search_videos
from tests.conftest import INGEST_TOKEN
from tests.factories import insert_embedding, insert_segment, insert_video


@pytest.fixture()
def bconn(data_root):
    bins.ensure_schema()
    c = bins.open_connection()
    yield c
    c.close()


@pytest.fixture()
def clips(conn):
    ids = {}
    for name in ("harbor", "drone", "market", "night"):
        vid = insert_video(conn, share="ff3", rel_path=f"day1/{name}.mov",
                           hash=f"hash-{name}")
        insert_segment(conn, vid, description=f"{name} wide shot", objects=name)
        ids[name] = vid
    return ids


def _ids(tree_nodes, key="name"):
    return [n[key] for n in tree_nodes]


# --- 1. a separate file that survives an index publish ---------------------------

def test_the_ledger_is_its_own_file_beside_broll_db(data_root, bconn):
    assert bins.get_db_path() == data_root / "bins.db"
    assert (data_root / "bins.db").exists()
    tables = {r[0] for r in sqlite3.connect(data_root / "broll.db").execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert not {"bins", "bin_items"} & tables


def test_a_bin_survives_broll_db_replaced_with_new_ids(data_root, conn, bconn, clips):
    b = bins.create_bin(bconn, "Harbour")
    bins.add_items(bconn, conn, b["id"], [clips["harbor"], clips["night"]])
    conn.close()

    # publish_db.py swaps in a freshly built index: same files, new ids, and
    # the old numbers now belong to OTHER clips.
    (data_root / "broll.db").unlink()
    for suffix in ("-wal", "-shm"):
        (data_root / f"broll.db{suffix}").unlink(missing_ok=True)
    ensure_schema(data_root / "broll.db")
    fresh = open_connection(data_root / "broll.db")
    try:
        for i in range(10):
            insert_video(fresh, share="other", rel_path=f"filler/{i}.mov")
        new_night = insert_video(fresh, share="ff3", rel_path="day1/night.mov")
        new_harbor = insert_video(fresh, share="ff3", rel_path="day1/harbor.mov")
        # The old numbers now name filler clips: trusting them would be wrong.
        assert {clips["harbor"], clips["night"]} <= set(range(1, 11))

        assert bins.scope_video_ids(fresh, b["id"], bconn) == [new_harbor, new_night]
        # ...and the ids were healed so the next read is one lookup.
        stored = {r["video_id"] for r in bconn.execute("SELECT video_id FROM bin_items")}
        assert stored == {new_harbor, new_night}
        assert bins.tree(bconn, fresh)["bins"][0]["count"] == 2
    finally:
        fresh.close()


def test_a_stored_id_that_now_names_another_clip_is_not_trusted(conn, bconn, clips):
    b = bins.create_bin(bconn, "B")
    bins.add_items(bconn, conn, b["id"], [clips["harbor"]])
    # The item's stored number now belongs to a different file.
    conn.execute("UPDATE videos SET rel_path = 'elsewhere/x.mov', hash = 'other' WHERE id = ?",
                 (clips["harbor"],))
    conn.commit()
    assert bins.scope_video_ids(conn, b["id"], bconn) == []


def test_a_clip_moved_on_disk_is_found_by_its_hash(conn, bconn, clips):
    b = bins.create_bin(bconn, "B")
    bins.add_items(bconn, conn, b["id"], [clips["drone"]])
    conn.execute("UPDATE videos SET rel_path = 'sorted/aerial/drone.mov' WHERE id = ?",
                 (clips["drone"],))
    conn.commit()
    assert bins.scope_video_ids(conn, b["id"], bconn) == [clips["drone"]]
    row = bconn.execute("SELECT rel_path FROM bin_items").fetchone()
    assert row["rel_path"] == "sorted/aerial/drone.mov"


# --- 2. the tree ------------------------------------------------------------------

def test_create_rename_nest_and_reorder(conn, bconn):
    a = bins.create_bin(bconn, "  A  ")
    b = bins.create_bin(bconn, "B")
    c = bins.create_bin(bconn, "C", position=0)
    assert a["name"] == "A"
    assert _ids(bins.tree(bconn, conn)["bins"]) == ["C", "A", "B"]

    bins.rename_bin(bconn, b["id"], "Bee")
    bins.move_bin(bconn, c["id"], a["id"])          # nest C in A
    bins.move_bin(bconn, b["id"], None, 0)          # Bee to the top
    t = bins.tree(bconn, conn)["bins"]
    assert _ids(t) == ["Bee", "A"]
    assert _ids(t[1]["children"]) == ["C"]
    assert [r["position"] for r in bconn.execute(
        "SELECT position FROM bins WHERE parent_id IS NULL ORDER BY position")] == [0, 1]

    bins.move_bin(bconn, c["id"], None)             # un-nest: last at top level
    assert _ids(bins.tree(bconn, conn)["bins"]) == ["Bee", "A", "C"]


@pytest.mark.parametrize("bad", ["", "   ", "x" * (bins.MAX_NAME + 1)])
def test_a_bad_name_is_refused(bconn, bad):
    with pytest.raises(bins.BinError):
        bins.create_bin(bconn, bad)


def test_a_bin_cannot_go_inside_itself_or_its_descendants(conn, bconn):
    a = bins.create_bin(bconn, "A")
    b = bins.create_bin(bconn, "B", a["id"])
    c = bins.create_bin(bconn, "C", b["id"])
    for target in (a["id"], b["id"], c["id"]):
        with pytest.raises(bins.BinError):
            bins.move_bin(bconn, a["id"], target)
    # nothing moved
    assert bins.get_bin(bconn, a["id"])["parent_id"] is None
    assert bins.get_bin(bconn, c["id"])["parent_id"] == b["id"]


def test_delete_takes_sub_bins_and_items_but_never_clips(conn, bconn, clips):
    a = bins.create_bin(bconn, "A")
    b = bins.create_bin(bconn, "B", a["id"])
    keep = bins.create_bin(bconn, "Keep")
    bins.add_items(bconn, conn, a["id"], [clips["harbor"]])
    bins.add_items(bconn, conn, b["id"], [clips["drone"]])
    bins.add_items(bconn, conn, keep["id"], [clips["drone"]])
    assert bins.delete_bin(bconn, a["id"]) == 2
    assert bins.get_bin(bconn, b["id"]) is None
    assert bconn.execute("SELECT COUNT(*) FROM bin_items").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0] == 4
    assert bins.get_bin(bconn, keep["id"])["position"] == 0


# --- 3. items ---------------------------------------------------------------------

def test_add_is_a_copy_and_idempotent_and_skips_unknown_ids(conn, bconn, clips):
    a = bins.create_bin(bconn, "A")
    b = bins.create_bin(bconn, "B")
    r = bins.add_items(bconn, conn, a["id"], [clips["harbor"], 999999, clips["drone"]])
    assert r == {"added": [clips["harbor"], clips["drone"]], "already": [], "missing": [999999]}
    assert bins.add_items(bconn, conn, a["id"], [clips["harbor"]])["already"] == [clips["harbor"]]
    bins.add_items(bconn, conn, b["id"], [clips["harbor"]])
    assert bins.scope_video_ids(conn, a["id"], bconn) == [clips["harbor"], clips["drone"]]
    assert bins.scope_video_ids(conn, b["id"], bconn) == [clips["harbor"]]


def test_add_before_a_clip_and_reorder(conn, bconn, clips):
    a = bins.create_bin(bconn, "A")
    h, d, m, n = clips["harbor"], clips["drone"], clips["market"], clips["night"]
    bins.add_items(bconn, conn, a["id"], [h, d])
    bins.add_items(bconn, conn, a["id"], [m], before=d)
    assert bins.scope_video_ids(conn, a["id"], bconn) == [h, m, d]
    bins.add_items(bconn, conn, a["id"], [n])
    bins.reorder_items(bconn, conn, a["id"], [n, d], before=h)
    assert bins.scope_video_ids(conn, a["id"], bconn) == [n, d, h, m]
    bins.reorder_items(bconn, conn, a["id"], [n])
    assert bins.scope_video_ids(conn, a["id"], bconn) == [d, h, m, n]
    # dropped onto one of the dragged cards: lands where it was
    bins.reorder_items(bconn, conn, a["id"], [h, m], before=h)
    assert bins.scope_video_ids(conn, a["id"], bconn) == [d, h, m, n]
    # a stale id cannot remove anything
    bins.reorder_items(bconn, conn, a["id"], [424242])
    assert len(bins.scope_video_ids(conn, a["id"], bconn)) == 4


def test_move_between_bins_and_remove(conn, bconn, clips):
    a = bins.create_bin(bconn, "A")
    b = bins.create_bin(bconn, "B")
    h, d = clips["harbor"], clips["drone"]
    bins.add_items(bconn, conn, a["id"], [h, d])
    r = bins.move_items(bconn, conn, a["id"], b["id"], [h])
    assert r["added"] == [h] and r["removed"] == [h]
    assert bins.scope_video_ids(conn, a["id"], bconn) == [d]
    assert bins.scope_video_ids(conn, b["id"], bconn) == [h]
    assert bins.remove_items(bconn, conn, b["id"], [h]) == [h]
    assert bins.scope_video_ids(conn, b["id"], bconn) == []
    assert conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0] == 4


def test_a_move_that_fails_half_way_changes_nothing(conn, bconn, clips, monkeypatch):
    a = bins.create_bin(bconn, "A")
    b = bins.create_bin(bconn, "B")
    bins.add_items(bconn, conn, a["id"], [clips["harbor"]])

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(bins, "_remove", boom)
    with pytest.raises(sqlite3.OperationalError):
        bins.move_items(bconn, conn, a["id"], b["id"], [clips["harbor"]])
    assert bins.scope_video_ids(conn, a["id"], bconn) == [clips["harbor"]]
    assert bins.scope_video_ids(conn, b["id"], bconn) == []


def test_a_move_into_a_missing_bin_is_refused_whole(conn, bconn, clips):
    a = bins.create_bin(bconn, "A")
    bins.add_items(bconn, conn, a["id"], [clips["harbor"]])
    with pytest.raises(bins.BinNotFound):
        bins.move_items(bconn, conn, a["id"], 4242, [clips["harbor"]])
    assert bins.scope_video_ids(conn, a["id"], bconn) == [clips["harbor"]]


# --- 4. counts --------------------------------------------------------------------

def test_counts_are_distinct_browsable_and_include_sub_bins(conn, bconn, clips):
    a = bins.create_bin(bconn, "A")
    b = bins.create_bin(bconn, "B", a["id"])
    bins.add_items(bconn, conn, a["id"], [clips["harbor"], clips["drone"]])
    bins.add_items(bconn, conn, b["id"], [clips["drone"], clips["market"], clips["night"]])
    conn.execute("UPDATE videos SET status = 'skipped' WHERE id = ?", (clips["night"],))
    conn.commit()
    t = bins.tree(bconn, conn)
    top = t["bins"][0]
    assert top["count"] == 3            # harbor, drone, market: drone once, night hidden
    assert top["own_count"] == 2
    assert top["children"][0]["count"] == 2
    assert t["total"] == 3
    # ...and that is what clicking it returns
    _, total = search_videos(conn, q="", category=None, flags=None, limit=50, offset=0,
                             bin=a["id"])
    assert total == top["count"]


# --- 5. import --------------------------------------------------------------------

def test_import_builds_the_tree_and_matches_by_identity(conn, bconn, clips):
    parent = bins.create_bin(bconn, "Resolve")
    node = {
        "name": "FF5 E1",
        "items": [{"share": "ff3", "rel_path": "day1/harbor.mov"},
                  {"share": "ff3", "rel_path": "day1/nope.mov"}],
        "children": [
            {"name": "Interviews", "items": [
                {"share": "ff3", "rel_path": "day1/drone.mov"},
                {"share": "ff3", "rel_path": "day1/drone.mov"}], "children": [
                {"name": "Deep", "items": [{"share": "ff3", "rel_path": "/day1/market.mov"}]}]},
            {"name": "B-roll", "items": [{"share": "zz", "rel_path": "day1/night.mov"}]},
        ],
    }
    r = bins.import_tree(bconn, conn, node, parent["id"])
    assert (r["bins"], r["matched"], r["unmatched"], r["duplicates"]) == (4, 3, 2, 1)
    assert {"share": "ff3", "rel_path": "day1/nope.mov"} in r["unmatched_sample"]
    t = bins.tree(bconn, conn)["bins"][0]
    assert t["name"] == "Resolve" and t["count"] == 3
    e1 = t["children"][0]
    assert _ids(e1["children"]) == ["Interviews", "B-roll"]
    assert e1["children"][0]["children"][0]["name"] == "Deep"


def test_import_matches_the_other_unicode_form_and_follows_duplicates(conn, bconn):
    nfc = insert_video(conn, share="ff3", rel_path="Matej Šimalčík/a.mov")
    canon = insert_video(conn, share="ff3", rel_path="keep/b.mov")
    insert_video(conn, share="ff3", rel_path="dupe/b.mov", duplicate_of=canon)
    import unicodedata
    nfd_path = unicodedata.normalize("NFD", "Matej Šimalčík/a.mov")
    r = bins.import_tree(bconn, conn, {"name": "X", "items": [
        {"share": "ff3", "rel_path": nfd_path},
        {"share": "ff3", "rel_path": "dupe/b.mov"}]})
    assert r["matched"] == 2
    assert bins.scope_video_ids(conn, r["id"], bconn) == [nfc, canon]


def test_import_replace_swaps_a_same_named_sibling(conn, bconn, clips):
    first = bins.import_tree(bconn, conn, {"name": "Proj", "items": [
        {"share": "ff3", "rel_path": "day1/harbor.mov"}]})
    second = bins.import_tree(bconn, conn, {"name": "Proj", "items": [
        {"share": "ff3", "rel_path": "day1/drone.mov"}]}, replace=True)
    assert second["replaced"] == 1
    assert bins.get_bin(bconn, first["id"]) is None
    assert _ids(bins.tree(bconn, conn)["bins"]) == ["Proj"]


def test_import_is_all_or_nothing(conn, bconn, clips):
    with pytest.raises(bins.BinError):
        bins.import_tree(bconn, conn, {"name": "Ok", "children": [{"name": "  "}]})
    assert bconn.execute("SELECT COUNT(*) FROM bins").fetchone()[0] == 0


def test_import_of_thousands_is_one_quick_call(conn, bconn):
    import time
    rows = [("big", f"shoot/{i // 40}/clip_{i}.mov", "indexed") for i in range(4000)]
    conn.executemany("INSERT INTO videos (share, rel_path, status) VALUES (?, ?, ?)", rows)
    conn.commit()
    node = {"name": "Pool", "children": [
        {"name": f"bin {b}", "items": [{"share": "big", "rel_path": f"shoot/{b}/clip_{i}.mov"}
                                       for i in range(b * 40, b * 40 + 40)]}
        for b in range(100)]}
    start = time.perf_counter()
    r = bins.import_tree(bconn, conn, node)
    took = time.perf_counter() - start
    assert r["matched"] == 4000 and r["bins"] == 101
    assert took < 10, took
    start = time.perf_counter()
    assert bins.tree(bconn, conn)["total"] == 4000
    assert time.perf_counter() - start < 5


# --- 6. routes --------------------------------------------------------------------

def test_writes_need_the_session_stamp(client, clips):
    # `client` carries the ingest token on every request: it must not be
    # enough for anything but the import.
    assert client.post("api/bins", json={"name": "A"}).status_code == 401
    client.headers.update({"X-CCSync-User": "jsmith"})
    bid = client.post("api/bins", json={"name": "A"}).json()["id"]
    client.headers.pop("X-CCSync-User")
    for method, url, body in (
        ("patch", f"api/bins/{bid}", {"name": "B"}),
        ("post", f"api/bins/{bid}/move", {"parent_id": None}),
        ("post", f"api/bins/{bid}/items", {"video_ids": [clips["harbor"]]}),
        ("post", f"api/bins/{bid}/items/remove", {"video_ids": [clips["harbor"]]}),
        ("post", f"api/bins/{bid}/items/reorder", {"video_ids": [clips["harbor"]]}),
        ("post", f"api/bins/{bid}/items/move", {"video_ids": [clips["harbor"]],
                                                 "from_bin_id": bid}),
        ("delete", f"api/bins/{bid}", None),
    ):
        kwargs = {"json": body} if body is not None else {}
        assert getattr(client, method)(url, **kwargs).status_code == 401, url
    # reading the tree needs nothing beyond the dashboard's own gate
    assert client.get("api/bins").status_code == 200


def test_the_import_takes_the_ingest_token_or_a_session(client, clips):
    body = {"name": "Mirror", "items": [{"share": "ff3", "rel_path": "day1/harbor.mov"}]}
    r = client.post("api/bins/import", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["matched"] == 1
    bad = client.post("api/bins/import", json=body, headers={"X-Ingest-Token": "wrong"})
    assert bad.status_code == 401
    junk = client.post("api/bins/import", json=body,
                       headers={"X-Ingest-Token": "tökén".encode("latin-1")})
    assert junk.status_code == 401
    as_user = client.post("api/bins/import", json=body,
                          headers={"X-Ingest-Token": "", "X-CCSync-User": "jsmith"})
    assert as_user.status_code == 200


def test_no_configured_token_means_no_script_door(client, monkeypatch):
    monkeypatch.delenv("BROLL_INGEST_TOKEN")
    r = client.post("api/bins/import", json={"name": "X"},
                    headers={"X-Ingest-Token": INGEST_TOKEN})
    assert r.status_code == 401


def test_the_routes_end_to_end(as_editor, clips):
    c = as_editor
    a = c.post("api/bins", json={"name": "A"}).json()
    b = c.post("api/bins", json={"name": "B", "parent_id": a["id"]}).json()
    assert b["path"] == ["A", "B"]
    assert c.post(f"api/bins/{a['id']}/move", json={"parent_id": b["id"]}).status_code == 422
    assert c.post("api/bins/999/items", json={"video_ids": [1]}).status_code == 404
    c.post(f"api/bins/{a['id']}/items", json={"video_ids": [clips["harbor"], clips["drone"]]})
    c.post(f"api/bins/{b['id']}/items/move",
           json={"from_bin_id": a["id"], "video_ids": [clips["drone"]]})
    tree = c.get("api/bins").json()
    assert tree["bins"][0]["count"] == 2
    assert tree["bins"][0]["children"][0]["count"] == 1
    assert c.patch(f"api/bins/{b['id']}", json={"name": "Bee"}).json()["name"] == "Bee"
    c.post(f"api/bins/{a['id']}/items/remove", json={"video_ids": [clips["harbor"]]})
    assert c.get("api/bins").json()["bins"][0]["own_count"] == 0
    assert c.delete(f"api/bins/{a['id']}").json() == {"deleted_bins": 2}
    assert c.get("api/bins").json() == {"bins": [], "total": 0}


# --- 7. search scoping ------------------------------------------------------------

def _search(client, **params):
    r = client.get("api/search", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_browse_inside_a_bin_is_in_the_bins_order(as_editor, clips):
    c = as_editor
    a = c.post("api/bins", json={"name": "A"}).json()
    sub = c.post("api/bins", json={"name": "S", "parent_id": a["id"]}).json()
    order = [clips["night"], clips["harbor"]]
    c.post(f"api/bins/{a['id']}/items", json={"video_ids": order})
    c.post(f"api/bins/{sub['id']}/items", json={"video_ids": [clips["market"], clips["harbor"]]})
    data = _search(c, bin=a["id"])
    assert [r["video"]["id"] for r in data["results"]] == [*order, clips["market"]]
    assert data["total"] == 3
    page2 = _search(c, bin=a["id"], limit=2, offset=2)
    assert [r["video"]["id"] for r in page2["results"]] == [clips["market"]]
    assert _search(c, bin=sub["id"])["total"] == 2


@pytest.mark.parametrize("mode", ["hybrid", "keyword"])
def test_text_search_is_scoped_to_the_bin(as_editor, clips, mode):
    c = as_editor
    a = c.post("api/bins", json={"name": "A"}).json()
    c.post(f"api/bins/{a['id']}/items", json={"video_ids": [clips["harbor"]]})
    everywhere = _search(c, q="wide", mode=mode)
    assert everywhere["total"] == 4
    inside = _search(c, q="wide", mode=mode, bin=a["id"])
    assert [r["video"]["id"] for r in inside["results"]] == [clips["harbor"]]
    nothing = _search(c, q="drone", mode=mode, bin=a["id"], fuzzy="false")
    assert nothing["total"] == 0
    assert nothing["scope_total"] == 1


def test_semantic_search_is_scoped_to_the_bin(as_editor, conn, clips, monkeypatch):
    import numpy as np

    from app import semantic

    def unit(v):
        a = np.array(v, dtype=np.float32)
        return (a / np.linalg.norm(a)).tolist()

    vectors = {"harbor": [1.0, 0.0, 0.0, 0.0], "drone": [0.99, 0.1, 0.0, 0.0],
               "market": [0.98, 0.2, 0.0, 0.0], "night": [0.97, 0.25, 0.0, 0.0]}
    for name, vid in clips.items():
        seg = conn.execute("SELECT id FROM segments WHERE video_id = ?", (vid,)).fetchone()[0]
        insert_embedding(conn, source="segment", source_id=seg, video_id=vid,
                         vec=unit(vectors[name]))

    class FakeEncoder:
        def embed(self, docs):
            for _ in docs:
                yield np.array(unit([1.0, 0.0, 0.0, 0.0]), dtype=np.float32)

    monkeypatch.setattr(semantic, "_load_fastembed_encoder", lambda name: FakeEncoder())
    c = as_editor
    a = c.post("api/bins", json={"name": "A"}).json()
    c.post(f"api/bins/{a['id']}/items", json={"video_ids": [clips["drone"], clips["night"]]})
    everywhere = _search(c, q="aerial view", mode="semantic")
    assert clips["harbor"] in {r["video"]["id"] for r in everywhere["results"]}
    data = _search(c, q="aerial view", mode="semantic", bin=a["id"])
    got = {r["video"]["id"] for r in data["results"]}
    assert got == {clips["drone"], clips["night"]}


def test_an_unknown_or_empty_bin_matches_nothing_not_everything(as_editor, clips):
    c = as_editor
    assert _search(c, bin=4242)["total"] == 0
    empty = c.post("api/bins", json={"name": "Empty"}).json()
    assert _search(c, bin=empty["id"])["total"] == 0
    assert _search(c, q="wide", bin=empty["id"])["total"] == 0


def test_a_bin_on_an_unopenable_ledger_is_an_empty_scope(data_root, conn, clips, monkeypatch):
    def broken(*a, **k):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(bins, "open_connection", broken)
    assert bins.scope_video_ids(conn, 1) == []
