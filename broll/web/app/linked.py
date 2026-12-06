"""Clips searched in the archive but kept where they were shot (2026-12-06).

Alex, 2026-12-06: "for the base drone footage that was just labelled as well
as the ff5, I want it searchable in the b-roll platform on dashboard. The b
roll module might need updating so that it can access clips outside of the
standard b-roll directory." Then: "Make a marker or something which tells the
b-roll trawler that x or y folder is part of the archive".

So a folder of the projects tree can be marked as part of the archive (a
`.broll-archive` file in it; the publisher is MulticamPipeline's
`multicam_pipeline/broll/archive_link.py`, docs/BROLL-ARCHIVE-LINK.md there),
and its clips are published into this database WITHOUT being copied into
DATA_ROOT. Such a row is "linked":

- its share is one of LINKED_SHARES (`projects` for own footage,
  `projects-downloads` for downloaded clips filed inside a project);
- its `rel_path` is relative to the PROJECTS TREE ROOT
  (`2026/Base Drone/B-roll/Korea/A001_07151153_C192.braw`), the same root
  the companion's "projects" share already resolves on every editor machine
  (`<local_root>/Projects`, the YouTube downloader's share);
- its `archive_path` is NULL, because nothing of it lives in the archive
  tree. Posters and sprites DO live in DATA_ROOT (`posters/<id>.jpg`,
  `sprites/<id>.jpg`), written by the publisher like any indexed clip's.

The container mounts the projects tree read-write at `/projects`
(dashboard/deploy/compose.yaml); BROLL_PROJECTS_ROOT overrides that. A
deployment without the mount simply cannot play a linked clip (404), and
search, posters and sprites are unaffected.
"""
from __future__ import annotations

import os
import unicodedata
from pathlib import Path, PurePosixPath

# The share slug of a linked row's "Send to Resolve": the one the companion
# derives as <local_root>/Projects with no hand-written config.
PROJECTS_SHARE = "projects"

# The browser plays these directly. Everything else (.braw, .mxf, .r3d ...)
# needs its Proxy/ sibling or has no preview at all.
PLAYABLE = (".mp4", ".mov", ".m4v")
# Order of preference among a clip's Proxy/ siblings: an H.264 .mp4 (camera
# made, plays everywhere) before the .mov editing proxy (HEVC 10-bit, which
# the archive already serves for its own-footage shares).
_PREVIEW_ORDER = (".mp4", ".m4v", ".mov")


def get_linked_shares() -> set[str]:
    raw = os.environ.get("BROLL_LINKED_SHARES", "")
    shares = {s.strip() for s in raw.split(",") if s.strip()}
    return shares or {PROJECTS_SHARE, PROJECTS_SHARE + "-downloads"}


def get_projects_root() -> Path:
    return Path(os.environ.get("BROLL_PROJECTS_ROOT", "/projects")).resolve()


def is_linked(video: dict) -> bool:
    return (not video.get("archive_path")
            and str(video.get("share") or "") in get_linked_shares())


def _inside(root: Path, rel: str) -> Path | None:
    """`root / rel`, or None if the row's text points outside the root."""
    parts = [p for p in PurePosixPath(rel.replace("\\", "/")).parts if p not in ("", ".")]
    if not parts or ".." in parts or PurePosixPath(rel).is_absolute():
        return None
    candidate = (root / Path(*parts)).resolve()
    return candidate if candidate.is_relative_to(root) else None


def preview_path(video: dict) -> Path | None:
    """The file to play in the browser for a linked row, or None.

    The clip's own `Proxy/<stem>.*` sibling first (the projects tree keeps
    camera originals beside a Proxy/ folder; a .braw original cannot play),
    then the original itself when the browser can play it. Matched by stem,
    NFC on both sides, like routes_api's archive top slot (CR-90): a name
    off a Mac can be NFD on disk.
    """
    root = get_projects_root()
    original = _inside(root, str(video.get("rel_path") or ""))
    if original is None:
        return None
    want = unicodedata.normalize("NFC", original.stem).lower()
    proxy_dir = original.parent / "Proxy"
    try:
        entries = os.listdir(proxy_dir)
    except OSError:
        entries = []
    found: dict[str, Path] = {}
    for e in entries:
        stem, ext = os.path.splitext(e)
        if unicodedata.normalize("NFC", stem).lower() == want:
            found.setdefault(ext.lower(), proxy_dir / e)
    for ext in _PREVIEW_ORDER:
        if ext in found and found[ext].is_file():
            return found[ext]
    if original.suffix.lower() in PLAYABLE and original.is_file():
        return original
    return None


def insert_target(video: dict) -> dict:
    """routes_api.insert_target_detail's answer for a linked row.

    The original, in place, under the companion's "projects" share. No
    preview or editing-proxy tiers: Resolve attaches the adjacent Proxy/
    file on import by itself (HANDOFF.md section 4), and the archive's
    stand-in/upgrade machinery is about files that live in the ARCHIVE.
    """
    rel = str(video.get("rel_path") or "")
    return {"share": PROJECTS_SHARE, "rel_path": rel, "original_rel": rel,
            "preview_rel": None, "edit_proxy_rel": None, "known": True}
