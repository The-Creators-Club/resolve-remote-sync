"""FastAPI app entrypoint. `uvicorn app.main:app`."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import FileResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from app import bins, client_folders, config
from app.db import ensure_schema
from app.routes_api import router as api_router
from app.routes_batches import router as batches_router
from app.routes_bins import router as bins_router
from app.routes_client_folders import router as client_folders_router
from app.routes_fleet import router as fleet_router
from app.routes_ingest import router as ingest_router
from app.routes_media import router as media_router
from app.routes_share import router as share_router


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    for d in (
        config.get_data_root(),
        config.get_proxies_dir(),
        config.get_sprites_dir(),
        config.get_posters_dir(),
        config.get_sheets_dir(),
    ):
        d.mkdir(parents=True, exist_ok=True)
    ensure_schema(config.get_db_path())
    # Client folders live in their OWN file beside broll.db (see
    # app/client_folders.py for why an index publish must not be able to
    # take them with it). Mounted under the dashboard this lifespan never
    # runs -- ccsync_dashboard.broll._init_broll_storage does the same two
    # calls, and get_shares_db ensures it again on first use regardless.
    # broll-5 (2026-09-11b): best effort, like every other caller. A ledger
    # that cannot be opened for the seconds this runs (locked by a concurrent
    # write, or a data root that came back read-only) used to stop the app
    # booting at all - the archive's search page, the ingest panel and the
    # public share door with it, for a feature none of them need.
    client_folders.ensure_schema_best_effort()
    # Bins (app/bins.py, 2026-12-07): bins.db, a third file for the same
    # reason, best effort for the same reason.
    bins.ensure_schema_best_effort()
    yield


app = FastAPI(title="B-Roll Platform", lifespan=lifespan)

app.include_router(api_router)
app.include_router(media_router)
app.include_router(ingest_router)
# Dashboard b-roll ingest (docs/BROLL_INGEST_PLAN.md, 2026-08-18). Two doors on
# one ledger, deliberately in separate modules because they authenticate
# differently and must never learn each other's habits: routes_batches is the
# browser's (identity stamped by the dashboard's BrollGate from a session
# cookie), routes_fleet is the companion's (shared fleet token PLUS a signed
# identity, no session anywhere in sight).
app.include_router(batches_router)
app.include_router(fleet_router)
# Client folders (docs/CLIENT_FOLDERS.md, 2026-08-18): the editor's curation
# API (session-stamped identity, like routes_batches) and the PUBLIC viewer
# under /share/{token}/ -- the one part of this app answered with no session
# at all, on the token alone, read-only. The dashboard's login_gate opens
# `/broll/share/` for exactly that prefix.
app.include_router(client_folders_router)
# Bins (app/bins.py, 2026-12-07): the editors' own folders of clips, the
# sidebar's third root. Session-stamped writes like client folders; the one
# import route also takes the ingest token (see routes_bins.py).
app.include_router(bins_router)
# The viewer page's assets, reachable under the same public prefix so a
# Funnel/proxy that publishes only `/broll/share` carries the whole page.
# Declared BEFORE share_router so `/share/assets/...` is never read as a
# token (client_folders.TOKEN_RE would refuse "assets" anyway; this is the
# belt to that brace).
#
# Exactly the files share.html asks for, and no others (broll-3, 2026-08-21).
# The mount points at the WHOLE static tree, which is also where app.js,
# ingest.js, clientfolders.js and index.html live -- the editors' SPA, whose
# own header calls itself a thing to keep hidden. `/broll/share` is the one
# prefix an operator publishes past the tailnet with a Funnel, so serving the
# rest of the directory under it handed the internal API surface to anonymous
# clients. A list, not a directory split, so a file stays in one place and
# adding one to the viewer is a visible decision here.
SHARE_ASSETS = frozenset({
    "style.css", "share.css", "share.js", "sprite.js",
    "favicon.svg", "favicon.png", "brand_mark.png",
})


class ShareAssets(StaticFiles):
    """StaticFiles narrowed to SHARE_ASSETS. Anything else is the same 404
    StaticFiles gives a file that is not there, so the mount tells a caller
    nothing about what the directory holds."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        # `path` is already normalised by Starlette, so a nested or
        # traversal-shaped request cannot match a bare filename here.
        if path not in SHARE_ASSETS:
            raise StarletteHTTPException(status_code=404)
        response = await super().get_response(path, scope)
        # The viewer's scripts are a SET (audit 2026-11-10 web-broll-2: share.js
        # now leaves fetching the sprite sheet to sprite.js). Plain StaticFiles
        # sends Last-Modified and no Cache-Control, so a returning client could
        # hold an old sprite.js beside a new share.js for as long as its
        # browser guessed, and get no hover preview at all. no-cache keeps the
        # validators: an unchanged file still costs only a 304. The SCRIPTS
        # only: the viewer's sheet stays as it was (test_hud_common pins that
        # R16 left this mount's style.css alone).
        if path.endswith(".js"):
            response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/share/assets", ShareAssets(directory=config.STATIC_DIR), name="share-assets")
app.include_router(share_router)


# R16 (UI port phase 1, 2026-09-25): the dashboard's /partials/topbar is
# always fresh, and the terminal HUD it now serves is painted by THIS app's
# style.css. A heuristically cached old sheet (plain StaticFiles sends
# Last-Modified and no Cache-Control) would pair the new bar with an old
# sheet that cannot paint it. no-cache keeps the validators, so an unchanged
# file still costs only a 304.
NO_CACHE = {"Cache-Control": "no-cache"}


class RevalidatedStaticFiles(StaticFiles):
    """StaticFiles whose every answer must be revalidated before reuse."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers.update(NO_CACHE)
        return response


@app.get("/")
def index() -> FileResponse:
    return FileResponse(config.STATIC_DIR / "index.html", headers=NO_CACHE)


# Serve app.js/style.css/etc. Mounted last so API/media routes above take
# precedence over any same-named static path.
app.mount("/static", RevalidatedStaticFiles(directory=config.STATIC_DIR), name="static")
