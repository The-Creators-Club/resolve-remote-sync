"""Clips published in place from the projects tree (app/linked.py, 2026-12-06).

Base Drone and FF5 footage is searched in the archive but stays where it was
shot: the row's share is `projects` (or `projects-downloads`), its rel_path is
relative to the projects tree, and nothing of it is in DATA_ROOT except the
poster and sprite.
"""

from __future__ import annotations

import pytest

from tests.factories import insert_video


@pytest.fixture()
def projects(tmp_path_factory, monkeypatch):
    root = tmp_path_factory.mktemp("projects")
    monkeypatch.setenv("BROLL_PROJECTS_ROOT", str(root))
    return root


def _clip(projects, rel, proxies=()):
    original = projects / rel
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_bytes(b"original")
    for name in proxies:
        (original.parent / "Proxy").mkdir(exist_ok=True)
        (original.parent / "Proxy" / name).write_bytes(name.encode())
    return original


def test_a_braw_clip_plays_its_proxy_sibling(client, conn, projects):
    rel = "2026/Base Drone/B-roll/Korea/A001_C192.braw"
    _clip(projects, rel, proxies=("A001_C192.mov", "A001_C192.mp4", "A001_C192.sidecar"))
    vid = insert_video(conn, share="projects", rel_path=rel)
    r = client.get(f"/media/proxy/{vid}.mp4")
    assert r.status_code == 200
    # The camera-made H.264 .mp4 is preferred over the HEVC editing proxy.
    assert r.content == b"A001_C192.mp4"


def test_proxy_match_ignores_case(client, conn, projects):
    rel = "2026/FF5/Animals/B-roll/Zoo/20260730_FF0826.MP4"
    _clip(projects, rel, proxies=("20260730_ff0826.mov",))
    vid = insert_video(conn, share="projects", rel_path=rel)
    assert client.get(f"/media/proxy/{vid}.mp4").content == b"20260730_ff0826.mov"


def test_a_playable_original_with_no_proxy_plays_itself(client, conn, projects):
    rel = "2026/FF5/Civil Defence/B-roll/clip.mp4"
    _clip(projects, rel)
    vid = insert_video(conn, share="projects-downloads", rel_path=rel)
    r = client.get(f"/media/proxy/{vid}.mp4")
    assert r.status_code == 200 and r.content == b"original"


def test_a_braw_with_no_proxy_has_no_preview(client, conn, projects):
    rel = "2026/Base Drone/B-roll/x.braw"
    _clip(projects, rel)
    vid = insert_video(conn, share="projects", rel_path=rel)
    assert client.get(f"/media/proxy/{vid}.mp4").status_code == 404


def test_a_row_cannot_climb_out_of_the_projects_tree(client, conn, projects):
    secret = projects.parent / "secret.mp4"
    secret.write_bytes(b"no")
    vid = insert_video(conn, share="projects", rel_path="../secret.mp4")
    assert client.get(f"/media/proxy/{vid}.mp4").status_code == 404


def test_an_ordinary_share_is_not_linked(client, conn, projects, data_root):
    """`projects` in the folder name of another share's rel_path changes
    nothing: only the share decides."""
    rel = "2026/FF5/clip.mp4"
    _clip(projects, rel)
    vid = insert_video(conn, share="ff4", rel_path=rel)
    assert client.get(f"/media/proxy/{vid}.mp4").status_code == 404


def test_send_to_resolve_names_the_original_under_projects(client, conn, projects):
    rel = "2026/Base Drone/B-roll/Korea/A001_C192.braw"
    _clip(projects, rel, proxies=("A001_C192.mov",))
    vid = insert_video(conn, share="projects", rel_path=rel)
    video = client.get(f"/api/videos/{vid}").json()["video"]
    assert video["insert_share"] == "projects"
    assert video["insert_rel_path"] == rel
    assert video["insert"]["original_rel"] == rel
    assert video["insert"]["preview_rel"] is None
    assert video["insert"]["known"] is True


def test_shares_push_can_say_own_footage(client, conn):
    """A projects share archives ORIGINALS, so the derived rule would file it
    under Downloads; the push says the collection outright."""
    r = client.post("/api/ingest/shares", json=[
        {"share": "projects", "root": "P:/Projects", "source": "originals",
         "collection": "owned"},
        {"share": "projects-downloads", "root": "P:/Projects", "source": "originals",
         "collection": "downloads"},
        {"share": "ff9", "root": "Z:/x"},
    ])
    assert r.status_code == 200
    rows = {r["share"]: r["collection"] for r in conn.execute(
        "SELECT share, collection FROM share_roots")}
    assert rows == {"projects": "owned", "projects-downloads": "downloads", "ff9": None}

    from app.search import creators_shares
    assert "projects" in creators_shares(conn)
    assert "projects-downloads" not in creators_shares(conn)


def test_a_push_without_collection_keeps_the_stored_one(client, conn):
    client.post("/api/ingest/shares", json=[
        {"share": "projects", "root": "P:/Projects", "collection": "owned"}])
    client.post("/api/ingest/shares", json=[{"share": "projects", "root": "P:/Projects"}])
    row = conn.execute("SELECT collection FROM share_roots WHERE share='projects'").fetchone()
    assert row["collection"] == "owned"
