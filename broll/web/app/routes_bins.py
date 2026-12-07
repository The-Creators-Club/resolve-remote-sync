"""Bins: /api/bins (app/bins.py is the ledger; this is the door).

Session-shaped like routes_client_folders.py: every WRITE needs the
`X-CCSync-User` stamp the dashboard's BrollGate mints from the session
(routes_batches.require_user; this app has no session code and must not grow
any). Reading the tree does not, exactly like /api/tree beside it: the
dashboard's login_gate already stands in front of every /broll/api/ request.
Any signed-in editor may change any bin: bins belong to the studio, like the
archive they organise.

ONE exception, `POST /api/bins/import`: it also accepts the ingest token
(`X-Ingest-Token`, the credential /api/ingest/* take), because its first
caller is a script mirroring a Resolve project's media pool, which has no
browser session. The dashboard's login_gate lets that exact path through on a
valid token (app.py, beside the /broll/api/ingest/ carve-out) and this route
re-checks the token itself, fail-closed. No other bin route takes the token:
a leaked indexer token must not be able to rename or delete an editor's bins.
"""
from __future__ import annotations

import hmac
import logging
import sqlite3

from fastapi import APIRouter, Depends, Header, HTTPException

from app import bins
from app import config
from app.db import get_db
from app.routes_batches import require_user
from app.schemas import (
    BinCreateIn,
    BinImportIn,
    BinItemsIn,
    BinItemsMoveIn,
    BinMoveIn,
    BinRenameIn,
)

log = logging.getLogger("broll.bins")

router = APIRouter(prefix="/api/bins")


def user_or_ingest_token(
    x_ccsync_user: str | None = Header(default=None),
    x_ingest_token: str | None = Header(default=None),
) -> str:
    """Who is importing: the signed-in editor, or "ingest-token" for a script.

    The identity stamp wins when present (BrollGate strips any inbound one, so
    it is always the session's). Without it the token must match
    BROLL_INGEST_TOKEN, compared in constant time and refused on non-ASCII
    rather than raising (routes_ingest.verify_ingest_token's rules, DASH-5).
    No token configured = no script door at all, never an open one.
    """
    user = (x_ccsync_user or "").strip()
    if user:
        return user
    expected = config.get_ingest_token()
    if expected and x_ingest_token:
        try:
            ok = hmac.compare_digest(x_ingest_token, expected)
        except TypeError:
            ok = False
        if ok:
            return "ingest-token"
    raise HTTPException(401, "not signed in (or missing or invalid X-Ingest-Token)")


def _fail(e: bins.BinError) -> HTTPException:
    if isinstance(e, bins.BinNotFound):
        return HTTPException(404, str(e))
    return HTTPException(422, str(e))


def _bin_out(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    return {"id": row["id"], "parent_id": row["parent_id"], "name": row["name"],
            "position": row["position"], "path": bins.bin_path(conn, row["id"])}


@router.get("")
@router.get("/")
def get_tree(
    conn: sqlite3.Connection = Depends(bins.get_bins_db),
    index: sqlite3.Connection = Depends(get_db),
) -> dict:
    """Every bin, nested, with counts that match what a click returns."""
    return bins.tree(conn, index)


@router.post("", status_code=201)
@router.post("/", status_code=201)
def create_bin(
    body: BinCreateIn,
    conn: sqlite3.Connection = Depends(bins.get_bins_db),
    user: str = Depends(require_user),
) -> dict:
    try:
        row = bins.create_bin(conn, body.name, body.parent_id, body.position)
    except bins.BinError as e:
        raise _fail(e) from e
    log.info("bin %s %r created by %s", row["id"], row["name"], user)
    return _bin_out(conn, row)


@router.post("/import")
def import_bins(
    body: BinImportIn,
    conn: sqlite3.Connection = Depends(bins.get_bins_db),
    index: sqlite3.Connection = Depends(get_db),
    who: str = Depends(user_or_ingest_token),
) -> dict:
    """Create a whole nested tree of bins in one transaction, its clips
    matched by (share, rel_path). Answers the new top bin's id and how many
    clips matched and did not (with a sample of the ones that did not)."""
    node = body.model_dump(exclude={"parent_id", "replace"})
    try:
        result = bins.import_tree(conn, index, node, body.parent_id, replace=body.replace)
    except bins.BinError as e:
        raise _fail(e) from e
    log.info("bin import %r by %s: %d bins, %d clips matched, %d unmatched",
             body.name, who, result["bins"], result["matched"], result["unmatched"])
    return result


@router.get("/{bin_id}")
def get_bin(bin_id: int, conn: sqlite3.Connection = Depends(bins.get_bins_db)) -> dict:
    row = bins.get_bin(conn, bin_id)
    if row is None:
        raise HTTPException(404, "no such bin")
    return _bin_out(conn, row)


@router.patch("/{bin_id}")
def rename_bin(
    bin_id: int,
    body: BinRenameIn,
    conn: sqlite3.Connection = Depends(bins.get_bins_db),
    _user: str = Depends(require_user),
) -> dict:
    try:
        return _bin_out(conn, bins.rename_bin(conn, bin_id, body.name))
    except bins.BinError as e:
        raise _fail(e) from e


@router.post("/{bin_id}/move")
def move_bin(
    bin_id: int,
    body: BinMoveIn,
    conn: sqlite3.Connection = Depends(bins.get_bins_db),
    _user: str = Depends(require_user),
) -> dict:
    try:
        return _bin_out(conn, bins.move_bin(conn, bin_id, body.parent_id, body.position))
    except bins.BinError as e:
        raise _fail(e) from e


@router.delete("/{bin_id}")
def delete_bin(
    bin_id: int,
    conn: sqlite3.Connection = Depends(bins.get_bins_db),
    user: str = Depends(require_user),
) -> dict:
    try:
        n = bins.delete_bin(conn, bin_id)
    except bins.BinError as e:
        raise _fail(e) from e
    log.info("bin %s deleted by %s (%d bins with its sub-bins)", bin_id, user, n)
    return {"deleted_bins": n}


@router.post("/{bin_id}/items")
def add_items(
    bin_id: int,
    body: BinItemsIn,
    conn: sqlite3.Connection = Depends(bins.get_bins_db),
    index: sqlite3.Connection = Depends(get_db),
    _user: str = Depends(require_user),
) -> dict:
    """Copy clips into a bin (they stay in any other bin they are in)."""
    try:
        return bins.add_items(conn, index, bin_id, body.video_ids, body.before)
    except bins.BinError as e:
        raise _fail(e) from e


@router.post("/{bin_id}/items/move")
def move_items(
    bin_id: int,
    body: BinItemsMoveIn,
    conn: sqlite3.Connection = Depends(bins.get_bins_db),
    index: sqlite3.Connection = Depends(get_db),
    _user: str = Depends(require_user),
) -> dict:
    """Move clips from `from_bin_id` into this bin, atomically."""
    try:
        return bins.move_items(conn, index, body.from_bin_id, bin_id, body.video_ids,
                               body.before)
    except bins.BinError as e:
        raise _fail(e) from e


@router.post("/{bin_id}/items/remove")
def remove_items(
    bin_id: int,
    body: BinItemsIn,
    conn: sqlite3.Connection = Depends(bins.get_bins_db),
    index: sqlite3.Connection = Depends(get_db),
    _user: str = Depends(require_user),
) -> dict:
    """Take clips out of a bin. The clips themselves are untouched."""
    try:
        return {"removed": bins.remove_items(conn, index, bin_id, body.video_ids)}
    except bins.BinError as e:
        raise _fail(e) from e


@router.post("/{bin_id}/items/reorder")
def reorder_items(
    bin_id: int,
    body: BinItemsIn,
    conn: sqlite3.Connection = Depends(bins.get_bins_db),
    index: sqlite3.Connection = Depends(get_db),
    _user: str = Depends(require_user),
) -> dict:
    """Move the listed clips to just before clip `before` (or to the end)."""
    try:
        bins.reorder_items(conn, index, bin_id, body.video_ids, body.before)
    except bins.BinError as e:
        raise _fail(e) from e
    return {"ok": True}
