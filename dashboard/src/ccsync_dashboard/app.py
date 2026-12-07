"""FastAPI app factory and uvicorn entry point.

The collector runs as an in-process daemon thread started by the lifespan
handler -- one container, one process, one worker (the SQLite concurrency
model depends on workers=1; see db.py). A watchdog thread beside it restarts
that collector when it dies and exits 75 when it is wedged, because a
container answering 200 with a dead collector is the failure nobody notices
(DASH-2 / ops-efficiency-6, 2026-08-21).

`secrets_boot.ensure_secrets()` runs on BOTH entry points: the no-argument
`create_app()` that deploy/run.sh's `uvicorn --factory` calls, and `run()`
below (dash-core-7, 2026-08-21 -- it used to build Settings.from_env() itself
and skip the bootstrap, so `ccsync-dashboard` on an appliance booted with no
session secret and login silently switched off).
"""
from __future__ import annotations

import logging
import os
import re
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from . import (
    VERSION,
    ai_providers, api, appliance_config, assignments, auth, broll, cards, cards_edit,
    cards_exec, cards_tunnel,
    cli_tools, crash_report,
    dashboard_update, db, gear_ai, internal_sftp, jobs, local_users, mount_status, music,
    notices,
    oidc, release_feed,
    secrets_boot, sessions, setup_api, setup_routes, site_store, sorter, ui, ytdl,
)
from .collector import Collector
from .settings import Settings

log = logging.getLogger("ccsync.dashboard.app")

STATIC_DIR = Path(__file__).resolve().parents[2] / "static"

# dash-core-1 (2026-09-18b mediums): the scope key that says "this request's
# failure has already been logged and recorded". Namespaced because the scope
# is shared with Starlette and with four mounted sub-apps.
_ERROR_RECORDED = "ccsync.error_recorded"

# Paths reachable without a session. Everything else redirects to /login
# (pages) or 401s (JSON). The companion's token-authed endpoints and the
# login/health endpoints stay open.
_OPEN_EXACT = {
    "/login", "/api/v1/login", "/api/v1/logout", "/api/v1/me",
    "/api/v1/health", "/api/v1/report", "/api/v1/verify", "/favicon.ico",
    # The diagnostics channel (v33, SYS-7, resilience sweep 2026-08-28): the
    # companion posts a bundle on the same token+identity pair /api/v1/report
    # authenticates with, and api.api_diagnostics repeats every one of those
    # checks. Open here means "no SESSION", never "no credential".
    "/api/v1/diagnostics",
    # The wizard offering the SSH public key it has just generated (OPS-2,
    # usability sweep 2026-09-04). Open here means "no SESSION", never "no
    # credential": api.api_submit_ssh_key demands a valid X-CCSync-Identity
    # matching the username in the body, and the key it accepts lands in a
    # queue that grants nothing until an admin approves it. It has to be
    # reachable without a session because the editor has just been given
    # their identity token and has no browser login of any kind.
    "/api/v1/ssh-key",
    # The site manifest, on the same terms as /api/v1/health: an installer,
    # the onboarding wizard and the companion all read it BEFORE anyone has
    # logged in, and it carries no secret (SYNOLOGY_PORT_PLAN.md WP0 step 3;
    # see api.api_site for what may never be added to it).
    "/api/v1/site",
    # The two legs of an OIDC sign-in (COMMERCIAL_READINESS.md item 12,
    # 2026-08-17). Necessarily open: nobody has a session yet, which is the
    # entire point. Both are inert unless DASH_AUTH_METHOD=oidc -- they answer
    # 503 with the break-glass URL otherwise -- and the callback authenticates
    # on the signed flow cookie plus a verified id_token, never on being
    # reachable.
    oidc.LOGIN_PATH, oidc.CALLBACK_PATH,
    # First-admin bootstrap (WP C, docs/ZERO_TOUCH_PLAN.md §3.3/§3.5, 2026-08-17):
    # necessarily open, same reasoning as the OIDC pair above -- nobody has a
    # session before the wizard creates the first one. setup_api.setup_admin
    # enforces its own "no users yet" gate INSIDE the handler, so being open
    # here only ever matters for the single-admin bootstrap window; every
    # later call is a 409. See setup_api.py.
    "/api/v1/setup/status", "/api/v1/setup/admin",
    # Android asset links (MOBILE_PLAN.md §4 M5, 2026-08-30). Chrome fetches
    # it with no cookie jar, from a phone that has never signed in, before it
    # decides whether the installed TWA gets a URL bar. Carries no secret: a
    # package name and a certificate digest are public by construction, and
    # publishing them IS the mechanism. See android.py.
    "/.well-known/assetlinks.json",
    # The wizard page (ZERO_TOUCH_PLAN.md WP D, 2026-08-17). Open at the
    # MIDDLEWARE level only -- ui.page_setup does its own admin-or-first-run
    # gating and redirects to /login when neither applies (see
    # setup_routes.require_setup_access for the same rule on the API side).
    # This is what lets an appliance with no admin account yet land on
    # Setup instead of a 401.
    "/setup",
    # The three PWA surfaces (MOBILE_PLAN.md 4 M4, 2026-08-30), open for the
    # same reason /favicon.ico is: the browser fetches all three off the LOGIN
    # page, before there is a session, and a manifest or a service worker that
    # 303s to /login installs nothing and says nothing about why. None of them
    # carries a secret or a session-specific value -- the manifest is a name, a
    # colour and five icons; sw.js is code with the version in it; /offline is
    # one sentence with no fleet state (ui.py's "installable app" block).
    "/manifest.webmanifest", "/sw.js", "/offline",
    # The Timeline Cards page's own two (2026-09-02). Its manifest is
    # document-relative (`/cards/manifest.webmanifest`, scope "."), and a
    # browser fetches a manifest WITHOUT the session cookie, so behind this
    # gate Chrome got a 303 to /login in place of the manifest, judged the
    # page not installable, and "Install" on the phone made a plain shortcut
    # that opens with the URL bar (Alex, 2026-09-02). The cards handler
    # already serves both before its own gate for the same reason; neither
    # names a path, a token or anything the login page does not.
    "/cards/manifest.webmanifest", "/cards/icon.svg",
    # And its service worker (Alex, 2026-09-04; the Cards repo's
    # docs/OFFLINE-PLAN.md section 7). A service worker's PERIODIC update
    # fetch is made by the browser on its own schedule, not by the page, and
    # once the session has expired it carries none of the page's session
    # semantics: behind this gate that fetch is a 303 to /login, which is a
    # valid 200 as far as the update check is concerned, so the worker either
    # never updates or installs the login page as its own script. Same terms
    # as the two above: GET only, no secret in it (code with a version in it,
    # exactly like the dashboard's own /sw.js), and the mount still serves
    # it. Opening it does not open anything else under /cards/.
    "/cards/sw.js",
}

# ...and the same three under ONE EPISODE's prefix (2026-09-14,
# docs/CARDS_TWO_PROJECTS.md phase 1b). The page moved to
# `/cards/p/<slug>/`, its manifest and worker registration are
# document-relative, and the reasoning above does not change one word under a
# deeper prefix: a manifest fetch carries no cookie, so behind the gate
# Chrome gets a 303 to /login, calls the page not installable, and the
# worker's periodic update fetch installs the login page as its own script.
# That is CR-100 and its 2026-09-04 sibling exactly. A PATTERN rather than
# three more literals, because there is one prefix per episode and they are
# not enumerable here. GET only, no secret in any of the three, and the slug
# shape is pinned so this can never widen to anything else under /cards/p/.
_OPEN_PATTERN = re.compile(
    r"^/cards/p/[a-z0-9][a-z0-9-]{0,47}/"
    r"(sw\.js|manifest\.webmanifest|icon\.svg)$")


# dash-core-4 = security-1 (2026-09-18): the members of `_OPEN_EXACT` that are
# STATIC ASSETS, plus `_OPEN_PATTERN`, are GET only - and until now that was an
# assertion three comments made and no line of code enforced, because
# `_open_path` took a path and `login_gate` never looked at the method. So any
# verb on those names skipped the session check, and under the cards mount
# `POST /cards/p/<slug>/sw.js` was dispatched into the checkout's `do_POST`,
# which reads and json.loads the whole body and runs `offline.resolve_spans`
# BEFORE any path match (its 404 is the last `else`). Not exploitable today -
# the dashboard's own routes at those names are GET-only and answer 405, and
# `csrf_gate` skips an unauthenticated request anyway - but the next handler
# registered at one of these names would inherit an unauthenticated write door
# with nothing in its diff to say so.
#
# NOT the whole set: `/login`, `/api/v1/login`, `/api/v1/report`,
# `/api/v1/diagnostics`, `/api/v1/ssh-key` and the setup pair are POST targets
# whose credential is not a session, and they stay exactly as they are.
_OPEN_GET_ONLY = frozenset({
    "/favicon.ico", "/manifest.webmanifest", "/sw.js", "/offline",
    "/cards/manifest.webmanifest", "/cards/icon.svg", "/cards/sw.js",
    "/.well-known/assetlinks.json",
})

_READ_METHODS = frozenset({"GET", "HEAD"})


def _open_path(path: str, method: str = "GET") -> bool:
    """Reachable with no session at the MIDDLEWARE level. One question, two
    shapes: the literal set above and the one pattern beside it.

    `method` defaults to GET so a caller that only asks about the path (a
    test, a future reader) gets the widest answer rather than an accidental
    refusal; `login_gate` always passes the real verb.
    """
    method = str(method or "GET").upper()
    if path in _OPEN_GET_ONLY or _OPEN_PATTERN.match(path) is not None:
        return method in _READ_METHODS
    return path in _OPEN_EXACT


# The setup API prefix (ZERO_TOUCH_PLAN.md WP D). A prefix, not exact paths,
# because /api/v1/setup/tasks/{id}/{action} is not enumerable here -- every
# route under it gates itself via setup_routes.require_setup_access, which
# fails closed exactly like every other route in this app when the
# anonymous first-run window is not active (see that function's docstring).
_SETUP_API_PREFIX = "/api/v1/setup/"

# State-changing requests exempt from the CSRF check (COMMERCIAL_READINESS.md
# item 15, 2026-08-17). Two classes only:
#
#  * routes whose credential is a BEARER TOKEN, not the session cookie -- a
#    browser cannot be tricked into attaching an X-CCSync-Token it does not
#    have, so there is nothing to forge. The check itself already skips any
#    request that arrives without our session cookie, so this list is really
#    about the small overlap (a companion running in a logged-in browser's
#    machine).
#  * the mounted SPAs, whose own fetch() calls do not send the token YET. They
#    are documented in dashboard/README.md as owing that change; SameSite=Lax
#    on the session cookie is what holds the line until they make it, and it
#    holds it for exactly the cross-site POST case CSRF is about.
#
# /login and /api/v1/login are exempt for a third reason: there is no session
# yet, so there is no token to have. /api/v1/logout is exempt because the worst
# a forged one achieves is signing the victim OUT, and it is the JSON twin the
# onboarding flow may call without a page to read a token from; the UI's own
# /logout is NOT exempt and carries a hidden field.
#
# /api/v1/setup/admin is exempt for the same reason as /login: the FIRST call
# has no session to carry a token, and it is the call that matters -- every
# later one is a 409 regardless of CSRF (setup_api.setup_admin's own "no
# users yet" gate). Exempting it means the wizard's second retry (or a
# double-click) after the first call already minted a cookie is a clean 409,
# not a confusing 403 that reads like the wrong failure.
_CSRF_EXEMPT_EXACT = {"/login", "/api/v1/login", "/api/v1/logout", "/api/v1/report",
                      "/api/v1/verify", "/api/v1/setup/admin",
                      # Same reasoning as /api/v1/report beside it: a companion
                      # is not a browser and holds no session cookie to forge
                      # (v33, SYS-7).
                      "/api/v1/diagnostics",
                      # ...and the locate call a lane B pass makes before it
                      # gives a file up for deleted (HAND_MOVES_ON_THE_SERVER
                      # phase 2). A POST because the question is a list, not
                      # because it writes anything: it reads nas_media and
                      # changes nothing here.
                      "/api/v1/files/locate",
                      # the website's gear page asking what a photo shows
                      # (gear_ai.py): a server with X-Gear-Token, no cookie.
                      "/api/v1/gear/identify"}
_CSRF_EXEMPT_PREFIXES = ("/api/v1/selection/", "/api/v1/admin/packages/",
                         "/broll/", "/music/", "/ytdl/")
# The fleet job claim/heartbeat/result (phase 0, 2026-08-29). Bearer-token
# routes with no session cookie behind them, which is the first of the two
# classes above -- and NOT a prefix: POST /api/v1/jobs (an admin submitting
# work) is a session route and keeps its CSRF token.
# ...and the Timeline Cards agent tunnel (phase 2, 2026-08-30): the same
# class again -- a companion holding a fleet token and no session cookie,
# pushing the timeline it has open. Per suffix: `/cards/` itself is the page
# (phase 3) and stays session-gated.
_CSRF_EXEMPT_RE = re.compile(
    r"^(/api/v1/jobs/(claim|\d+/(heartbeat|result))"
    r"|/cards/agent/(state|result)"
    # the companion's card reports and card-copy receipts (sorter.py)
    r"|/sorter/agent/cards|/sorter/agent/ingest/\d+/(receipt|progress)"
    # ...and the ledger browser's: volume reports, a drive scan's chunks, finish
    # and progress, and the copies a companion filed (sorter.py)
    r"|/sorter/agent/volumes|/sorter/agent/ledger/(scan/\d+/(chunk|finish|progress)|copies))$")
# The mounted Timeline Cards PAGE (phase 3). Its forty-odd POST routes are
# the sub-app's own fetches and carry no CSRF token, exactly like the three
# mounts in _CSRF_EXEMPT_PREFIXES above -- but this one drives a Resolve
# timeline (delete, trim, conform), so it is not simply exempted: the ORIGIN
# check still applies. A browser attaches `Origin` to every cross-site POST,
# so that alone stops the whole class, and a same-origin fetch from the page
# passes. When the page starts sending X-CSRF-Token this constant is deleted
# and `/cards/` becomes an ordinary session route.
_CSRF_ORIGIN_ONLY_PREFIXES = ("/cards/",)
_CSRF_METHODS = ("POST", "PUT", "PATCH", "DELETE")

# Hard ceiling on a companion report body, enforced from Content-Length BEFORE
# anything is parsed. Every field inside ReportIn is individually capped too;
# this is the belt to that pair of braces, and the one thing that stops a
# holder of the shared report token from OOMing the single-worker container
# with a multi-GB body (see the unbounded-report finding). A full report with
# the maximum permitted manifest is well under 8 MB.
MAX_REPORT_BODY_BYTES = 8 * 1024 * 1024
# One swept timeline from the Timeline Cards agent (phase 2). See _BODY_LIMITS.
MAX_CARDS_STATE_BODY_BYTES = 6 * 1024 * 1024
# ...and the answer to one edit, which is five short fields and a rename map.
MAX_CARDS_RESULT_BODY_BYTES = 1 * 1024 * 1024
# Companion builds are single-file PyInstaller exes; the current one is ~40 MB
# and this is a deliberately generous ceiling on top of it. Without a cap the
# publish route streamed an unbounded body straight to the /data dataset (an
# admin session, but a filled dataset takes the SQLite DB down with it).
# api_publish_package also counts the bytes it actually receives, because
# Content-Length is advisory for a chunked request.
MAX_PACKAGE_BODY_BYTES = 200 * 1024 * 1024
# The music UI's drag-and-drop ingest: a batch of cues an editor dropped on the
# page. Generous because a lossless drop is legitimately large, and it is a
# declared-length refusal only -- the bytes themselves are never buffered here.
MAX_UPLOAD_BODY_BYTES = 512 * 1024 * 1024
# Routes whose body is BUFFERED IN MEMORY downstream (FastAPI reads the whole
# thing before the route function runs), so the gate counts the bytes itself
# and stops at the ceiling. Content-Length is advisory: a chunked request
# carries none at all, which is what made the cap bypassable (KNOWN_BUGS B15).
# A diagnostics bundle is build_diagnostics()'s text and nothing else (v33,
# SYS-7). 256 KB is roughly eight times the largest bundle measured on a
# machine with every section failing; the route truncates the text field to the
# same figure, so a body that arrives inside this ceiling with one enormous
# field still cannot put a megabyte in a TEXT column.
MAX_DIAGNOSTICS_BODY_BYTES = 256 * 1024
# security-4 (2026-09-18): one locate question is a name and a size, and the
# route's own cap is MAX_LOCATE_FILES = 2000 of them. `LocateIn.files` has no
# `max_length`, so that cap ran INSIDE the handler - after pydantic had built
# every LocateFileIn in a body up to the 4 MB default ceiling, roughly 100k
# entries, on a single-worker container. A declared-length refusal before any
# buffering costs nothing and keeps the route's careful 413 sentence (which
# exists precisely so a caller does not read a truncated answer as "not on the
# server"); moving the check into validation would have replaced it with a
# pydantic 422 the companion has never seen. 2000 entries of ~120 bytes of
# JSON, with room to spare.
MAX_LOCATE_BODY_BYTES = 512 * 1024
_BODY_LIMITS = {"/api/v1/report": ("POST", MAX_REPORT_BODY_BYTES),
                "/api/v1/files/locate": ("POST", MAX_LOCATE_BODY_BYTES),
                "/api/v1/diagnostics": ("POST", MAX_DIAGNOSTICS_BODY_BYTES),
                # A swept timeline: ~900 cards with their transcript text on a
                # two-episode cut. Bigger than the 4 MB default because the
                # default would refuse a real state push, and smaller than the
                # report's 8 MB because nothing here streams.
                "/cards/agent/state": ("POST", MAX_CARDS_STATE_BODY_BYTES),
                "/cards/agent/result": ("POST", MAX_CARDS_RESULT_BODY_BYTES),
                # a companion's camera cards, each listed file by file (sorter.py)
                "/sorter/agent/cards": ("POST", sorter.MAX_CARDS_REPORT_BYTES),
                # ...its volume report and the copies it files (sorter.py)
                "/sorter/agent/volumes": ("POST", sorter.MAX_VOLUMES_REPORT_BYTES),
                "/sorter/agent/ledger/copies": ("POST", sorter.MAX_LEDGER_COPIES_BYTES)}
# A drive scan's chunk has the job id in its path, so it cannot be an _BODY_LIMITS key. It is
# gzip: this bounds the COMPRESSED body (buffered, counted, and credential-checked first, like
# the exact paths above); sorter.decode_chunk_body bounds the decompressed size.
_BODY_LIMIT_PATTERNS = ((re.compile(sorter.LEDGER_CHUNK_PATH_RE), "POST", sorter.MAX_LEDGER_CHUNK_BYTES),)
# Companion-authenticated POSTs: the token check runs BEFORE the body is read,
# so no unauthenticated caller can spend the single-worker container's memory
# on a body it will refuse anyway (B15).
_COMPANION_TOKEN_PATHS = ("/api/v1/report", "/api/v1/diagnostics",
                          # Same B15 reasoning for the tunnel: the credential
                          # is checked before a timeline-sized body is read.
                          "/cards/agent/state", "/cards/agent/result",
                          # ...and the Footage Sorter's card listing (sorter.py)
                          "/sorter/agent/cards", "/sorter/agent/volumes",
                          "/sorter/agent/ledger/copies")
# (path prefix, method, limit) -- the packages route has the platform and
# version in its path, so it can't be matched exactly. These are declaration
# checks ONLY: api_publish_package streams its body to disk and counts the
# bytes as it goes (api.py), so buffering it here would turn a 200 MB upload
# into 200 MB of resident memory -- exactly what this middleware exists to
# prevent.
_BODY_LIMIT_PREFIXES = (
    ("/api/v1/admin/packages/", "PUT", MAX_PACKAGE_BODY_BYTES),
    # musicweb's drag-and-drop ingest is a multipart audio upload that Starlette
    # spools past this middleware; buffering it here would turn a dropped album
    # into that many bytes of resident memory. Declaration check only, exactly
    # like the packages route above (DASH-3, 2026-08-11).
    ("/music/api/ingest", "POST", MAX_UPLOAD_BODY_BYTES),
)
# Everything else that writes: htmx form posts and small JSON documents. The
# gate used to cover exactly the two entries above, so every POST /partials/...
# and every pydantic-bodied /api/v1 route read an unbounded body into the
# single-worker container BEFORE any length check -- any editor with a valid
# session could OOM the fleet's sync-status view by posting a multi-GB body to
# a selection toggle (KNOWN_BUGS DASH-3, 2026-08-11). The largest legitimate
# body in this class is a b-roll /api/ingest/index document (a long clip's
# segments + transcript), well under a megabyte.
MAX_DEFAULT_BODY_BYTES = 4 * 1024 * 1024
_BODY_LIMIT_METHODS = ("POST", "PUT", "PATCH")


# ------------------------------------------------------- collector watchdog
# ops-efficiency-6, 2026-08-21. Docker's restart policies act on a process
# that EXITS; a collector THREAD that died leaves a container answering 200
# for ever (DASH-2) -- which is the case deploy/compose.yaml's healthcheck was
# added for and cannot itself recover, because plain Docker treats health as
# informational. So the recovery is in-process: restart the thread, and when
# that cannot be made to work, exit 75. deploy/run.sh's image-mode loop
# re-execs on 75 (tests/test_run_sh_restart_loop.py pins it), and in
# bind-mount mode the process simply exits, which `restart: unless-stopped`
# does act on. Either way something comes back.
WATCHDOG_INTERVAL_SECONDS = 30.0
# How many times a dead thread is restarted in place before the process gives
# up on itself. A thread that dies three times is dying for a reason this
# process cannot fix.
WATCHDOG_RESTART_LIMIT = 3
# A thread that is ALIVE but has not come round its loop in this long is
# wedged inside one call (a Syncthing that hangs rather than refuses), and no
# in-process trick can take it back -- only the process can be replaced.
# Deliberately far above the slowest legitimate cycle (an inventory walk of
# one project over the NAS mount): a watchdog that fires on a slow cycle is a
# restart loop on the page whose failure mode is "nobody can tell whether
# their footage is syncing".
WATCHDOG_WEDGED_SECONDS = 900.0
RESTART_EXIT_CODE = 75


def _watchdog_intervals(env=None) -> tuple[float, float]:
    """(check interval, wedged threshold) in seconds, from the environment.

    DASH_COLLECTOR_WATCHDOG_SECONDS=0 disables the watchdog entirely, which is
    the hatch for a host that would rather keep a container it can attach to
    than have one replace itself.
    """
    env = os.environ if env is None else env

    def number(key: str, default: float) -> float:
        raw = (env.get(key) or "").strip()
        if not raw:
            return default
        try:
            return max(0.0, float(raw))
        except ValueError:
            log.warning("%s=%r is not a number; using %s", key, raw, default)
            return default

    return (number("DASH_COLLECTOR_WATCHDOG_SECONDS", WATCHDOG_INTERVAL_SECONDS),
            number("DASH_COLLECTOR_WEDGED_SECONDS", WATCHDOG_WEDGED_SECONDS))


class CollectorWatchdog:
    """Watches ONE collector and acts when it stops running.

    `check()` is the whole policy and is deliberately callable on its own, so
    the decision can be tested without a thread and without a clock. `exit_fn`
    is the same hatch: the default really does end the process.
    """

    def __init__(self, collector, *, interval: float, wedged_after: float,
                 restart_limit: int = WATCHDOG_RESTART_LIMIT, exit_fn=None):
        self.collector = collector
        self.interval = interval
        self.wedged_after = wedged_after
        self.restart_limit = restart_limit
        self._exit_fn = exit_fn or _exit_for_restart
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.restarts = 0

    def start(self) -> None:
        if self.interval <= 0:
            log.info("collector watchdog disabled (DASH_COLLECTOR_WATCHDOG_SECONDS=0)")
            return
        self._thread = threading.Thread(target=self._loop, name="dash-watchdog",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.check()
            except Exception:  # noqa: BLE001 - a watchdog that dies is worse
                log.exception("collector watchdog check failed; continuing")

    def check(self) -> str:
        """One of "ok" / "restarted" / "exiting".

        Never raises for a collector that cannot answer: a state this cannot
        read is not evidence of a fault, and killing the container over it
        would be the worse mistake.
        """
        collector = self.collector
        try:
            died = bool(collector.thread_died())
            stalled = 0.0 if died else float(collector.seconds_since_heartbeat())
        except Exception:  # noqa: BLE001
            log.exception("could not read the collector's state; assuming it is fine")
            return "ok"
        if died:
            self.restarts += 1
            if self.restarts > self.restart_limit:
                log.error(
                    "the collector thread has died %d times; exiting %d so the "
                    "container is replaced (nothing else prunes the database or "
                    "polls Syncthing)", self.restarts, RESTART_EXIT_CODE)
                return self._exit()
            log.error("the collector thread is DEAD; restarting it (%d of %d)",
                      self.restarts, self.restart_limit)
            # UX-10 (2026-08-28): a background thread that keeps dying is a
            # fault, not a detail. Best effort and on its own connection: the
            # watchdog holds none, and a notice must never be able to stop a
            # restart.
            try:
                conn = db.connect(self.collector.settings.db_path)
                try:
                    db.notice(
                        conn, "collector_watchdog_restart", "warn", "collector",
                        body=(f"The background job thread stopped and had to be restarted "
                              f"({self.restarts} time(s) since this server last started). "
                              f"While it was down, nothing about the fleet was being "
                              f"updated."),
                        fix=("If this keeps happening, restart the dashboard and send the "
                             "server log to support."))
                    conn.commit()
                finally:
                    conn.close()
            except Exception:  # noqa: BLE001
                log.exception("could not record the collector restart notice")
            try:
                if not collector.restart():
                    raise RuntimeError("restart() refused")
            except Exception:  # noqa: BLE001
                log.exception("could not restart the collector thread; exiting %d",
                              RESTART_EXIT_CODE)
                return self._exit()
            return "restarted"
        if self.wedged_after > 0 and stalled >= self.wedged_after:
            # A live thread blocked inside one call cannot be taken back: a
            # second loop thread would double every write and the first would
            # still be holding the socket. The process is the unit of recovery.
            log.error(
                "the collector thread has not come round its loop for %.0fs "
                "(wedged inside one call); exiting %d so it is restarted",
                stalled, RESTART_EXIT_CODE)
            return self._exit()
        return "ok"

    def _exit(self) -> str:
        self._exit_fn(RESTART_EXIT_CODE)
        return "exiting"


def _exit_for_restart(code: int) -> None:
    """Leave the process with `code`, from a daemon thread.

    os._exit, not sys.exit: SystemExit raised in a watchdog thread only ends
    that thread, which would leave exactly the container this exists to
    replace. The streams are flushed by hand first because os._exit does not.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001
            pass
    os._exit(code)


def _log_shared_token_migration(conn, settings: Settings) -> None:
    """Say at every boot how much of the fleet is still on the SHARED token.

    Per-editor report tokens landed 2026-08-17 (COMMERCIAL_READINESS.md item
    15) and every companion in the field holds only the shared one, so
    `DASH_SHARED_REPORT_TOKEN_ENABLED` is on only where a site says so (a NEW
    site ships it off, CR-367 2026-10-07) and this is the number
    that says when it can be turned off. Without it the migration has no
    finish line an operator can see, and "one token for the whole fleet" stays
    forever. Best-effort: a database that cannot be read must never stop the
    dashboard starting.
    """
    try:
        usage = db.count_shared_token_machines(conn)
    except Exception:  # noqa: BLE001
        return
    if not settings.shared_report_token_enabled:
        log.info("shared fleet report token is DISABLED; %d machine(s) authenticate "
                 "with per-editor tokens", usage["editor"])
        if usage["shared"]:
            log.warning("...but %d machine(s) last reported with the shared token and "
                        "will now be refused until they are given a per-editor token: %s",
                        usage["shared"], ", ".join(usage["machines"]))
        return
    if usage["shared"]:
        log.warning(
            "%d machine(s) still authenticate with the SHARED fleet report token "
            "(%s); %d use per-editor tokens. The shared token cannot be revoked for "
            "one editor -- mint per-editor tokens on Admin > Users, then set "
            "DASH_SHARED_REPORT_TOKEN_ENABLED=0.",
            usage["shared"], ", ".join(usage["machines"]), usage["editor"])
    elif usage["editor"]:
        log.info("every reporting machine (%d) uses a per-editor token; the shared "
                 "fleet token is still ACCEPTED -- set "
                 "DASH_SHARED_REPORT_TOKEN_ENABLED=0 to retire it", usage["editor"])


# DCORE-3 (2026-09-04). What a secret that could not be written costs, per
# variable: the sentence the refusal prints. DASH_SESSION_SECRET is the one
# that makes this a refusal rather than a warning - it signs every companion's
# machine-identity token, which never expires (CR-86), so a value that lives
# only in this process 401s the whole fleet at once the next time the container
# restarts, and DASH_SESSION_SECRET_PREVIOUS cannot help because nobody knows
# the value that was lost.
_EPHEMERAL_SECRET_COSTS = {
    "DASH_SESSION_SECRET":
        "every computer and every browser would be signed out the next time "
        "this server restarts",
    "DASH_REPORT_TOKEN":
        "the computers in the fleet would stop being able to report the next "
        "time this server restarts",
    "BROLL_INGEST_TOKEN":
        "b-roll indexing would stop being accepted the next time this server "
        "restarts",
    "SYNCTHING_API_KEY":
        "this server would lose control of its own sync engine the next time "
        "it restarts",
    "CCSYNC_INTERNAL_TOKEN":
        "the file-transfer sidecar would stop trusting this server the next "
        "time it restarts",
}


def check_persisted_secrets(
    provenance: dict[str, str], env=None,
) -> list[str]:
    """Which freshly GENERATED secrets did not make it to disk.

    DCORE-3 (2026-09-04): `ensure_secrets` logs one warning and carries on with
    an in-memory value when `<data>/secrets` cannot be written - the case its
    own docstring names ("this process does not own it yet", routine on a
    restored dataset or a Synology volume). Everything then works, until a
    restart mints a different key. A dashboard that cannot keep its own
    identity has to say so while somebody is still watching the deploy, not on
    the morning the whole fleet 401s.

    Only "generated" is checked: "env" is the deployment's own value and needs
    no file, and "file"/"sidecar-file" were read from one. Reads the directory
    back rather than trusting the write, because that is the fact in question.

    dash-core-1 (2026-09-18): and it reads the CONTENT, not just the name. The
    write used to be `O_CREAT|O_TRUNC` in place, so a create that succeeded and
    a flush that did not (a full `/data`, a kill between `open` and `close`)
    left a ZERO-BYTE file - which satisfies `is_file()`, so this refusal found
    nothing lost and the dashboard served on a secret that existed only in
    memory. The next restart read `""` back, minted a different secret, and
    every browser session and every non-expiring identity token in the fleet
    401'd at once, with nobody ever having known the lost value. Comparing the
    bytes is what makes "it landed" a fact rather than a name in a directory.
    """
    out: list[str] = []
    directory = secrets_boot.secrets_dir(env)
    values = os.environ if env is None else env
    for name, source in sorted(provenance.items()):
        if source != "generated":
            continue
        try:
            landed = (directory / name.lower()).read_text(
                encoding="utf-8").strip()
        except (OSError, ValueError):
            out.append(name)
            continue
        # `_read_secret_file` strips, so that is the comparison form. An
        # expected value we somehow do not have is still a landed file if it
        # carries anything: this must never refuse a boot it cannot judge.
        wanted = str(values.get(name) or "").strip()
        if not landed or (wanted and landed != wanted):
            out.append(name)
    return out


def _refuse_ephemeral_secrets(provenance: dict[str, str], settings: Settings) -> None:
    """Refuse to serve on a generated secret that could not be persisted.

    Bypassable only by DASH_DEV_INSECURE=1, the same single hatch
    `check_boot_secrets` uses, and loud in the log when it is taken.
    """
    lost = check_persisted_secrets(provenance)
    if not lost:
        return
    directory = secrets_boot.secrets_dir()
    detail = "; ".join(
        f"{name} ({_EPHEMERAL_SECRET_COSTS.get(name, 'it would change on the next restart')})"
        for name in lost)
    message = (
        f"refusing to start: this server generated a secret it could not save "
        f"to {directory}, so it exists only in memory: {detail}. Fix who owns "
        f"that folder on the NAS (it must be writable by the user this "
        f"container runs as), or set the value in the container's environment, "
        f"then start the dashboard again.")
    if settings.dev_insecure:
        log.warning("DASH_DEV_INSECURE=1 bypassed a boot refusal: %s", message)
        return
    raise RuntimeError(message)


def create_app(settings: Settings | None = None) -> FastAPI:
    boot_provenance: dict[str, str] = {}
    if settings is None:
        # Fills in any of the five secrets this deployment's environment does
        # not already carry, from <data>/secrets/ or freshly generated
        # (ZERO_TOUCH_PLAN.md WP D / secrets_boot.py, 2026-08-17) -- BEFORE
        # Settings.from_env() reads them. Reached on the FACTORY path
        # (deploy/run.sh's `uvicorn --factory`); `run()` below does the same
        # thing for itself, because it builds its own Settings (dash-core-7,
        # 2026-08-21). Every test in this suite (and any caller with its own
        # provisioning story) passes `settings` explicitly and never touches a
        # filesystem here, which is what makes this a no-op for every
        # deployment that already sets all five in its compose env (every
        # deployment today) -- see secrets_boot.ensure_secrets' docstring.
        boot_provenance = secrets_boot.ensure_secrets()
        # CR-363 / GL-07 (2026-10-07): the values an appliance admin entered
        # in the wizard, for any variable the environment leaves blank.
        appliance_config.apply_overlay()
        settings = Settings.from_env()

    # Before the first thing that can refuse to start. Writes a JSON crash file
    # under /data for every unhandled exception -- the COLLECTOR THREAD above
    # all, which can die leaving a container that answers 200 forever (DASH-2).
    # Local and silent by default: the network sender needs DASH_SENTRY_DSN
    # *and* a sentry_sdk that deploy/requirements.txt does not install, and the
    # rotating json-lines file needs DASH_LOG_DIR. Never raises
    # (2026-08-17, COMMERCIAL_READINESS.md item 13).
    crash_report.install(settings)

    # Credentials are checked before anything is built, and a bad one refuses
    # to start (see the b-roll ingest token below for where this posture came
    # from). DASH_SESSION_SECRET and DASH_REPORT_TOKEN had no strength check at
    # all while that token had a 24-character floor -- and the shipped compose
    # sets both to "REPLACE_ME". A weak session secret is a forgeable ADMIN
    # cookie, which outranks everything else in this file. Same rule, same
    # function (broll.check_ingest_token), same answer.
    # COMMERCIAL_READINESS.md item 15, 2026-08-17.
    # DCORE-3 (2026-09-04): before the strength check, because a secret that
    # cannot survive a restart is a stronger objection than a weak one, and
    # both are things to hear while the deploy is still on screen.
    _refuse_ephemeral_secrets(boot_provenance, settings)

    boot_problems = auth.check_boot_secrets(settings)
    if boot_problems and not settings.dev_insecure:
        raise RuntimeError(
            "refusing to start: " + "; ".join(boot_problems)
            # CR-362 (2026-10-07): the auth-method problem is not a weak
            # secret; "generate secrets" would send a customer the wrong way.
            + (". Generate secrets with `openssl rand -hex 24` and redeploy. "
               if any("DASH_AUTH_METHOD" not in p for p in boot_problems)
               else ". Fix it and redeploy. ")
            + "(A lab may set DASH_DEV_INSECURE=1 to bypass this; never do that "
              "on a deployment.)"
        )
    if settings.dev_insecure:
        log.warning(
            "DASH_DEV_INSECURE=1: the secret-strength floor, the server-side session "
            "check and the CSRF token are all relaxed. This is a test/dev switch and "
            "must never be set on a deployment.%s",
            (" Problems bypassed: " + "; ".join(boot_problems)) if boot_problems else "",
        )
    log.info("%s", auth.describe_auth(settings))
    auth.warn_about_password_floor(settings)

    # Built here rather than in the lifespan so a test that calls create_app
    # without entering the lifespan still gets a working store (it creates its
    # own tables on first use).
    session_store = sessions.SessionStore(
        settings.db_path,
        idle_seconds=settings.session_idle_seconds,
        absolute_seconds=settings.session_absolute_seconds,
    )

    # The b-roll ingest routes are a WRITE path that no session protects (the
    # indexer is not a browser), so the token guarding them is a credential and
    # is validated before anything else happens. Refusing to start is the point:
    # a blank token used to fall through to the b-roll app's own dev mode, where
    # any logged-in editor -- or a stolen session cookie -- could repoint every
    # clip's archive path, and a placeholder token is a credential published in
    # this repo. Neither may be reachable by accident.
    broll_ingest_token = (settings.broll_ingest_token
                          or os.environ.get("BROLL_INGEST_TOKEN", "")).strip()
    if settings.broll_enabled:
        problem = broll.check_ingest_token(broll_ingest_token)
        if problem:
            raise RuntimeError(
                f"DASH_BROLL_ENABLED=1 but BROLL_INGEST_TOKEN {problem}. The b-roll "
                f"ingest endpoints are an unauthenticated write path for the indexer; "
                f"they are never served without a strong token. Set BROLL_INGEST_TOKEN "
                f"(e.g. `openssl rand -hex 24`) and redeploy, or set "
                f"DASH_BROLL_ENABLED=0 to run the dashboard without the b-roll UI."
            )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # CR-369 / GL-21 (2026-10-07): a startup that hangs before the boot
        # watchdog is armed is caught by this deadline (volume trees only).
        try:
            lifespan_deadline = dashboard_update.arm_lifespan_deadline(settings)
        except Exception:  # noqa: BLE001
            lifespan_deadline = None
        conn = db.connect(settings.db_path)
        db.migrate(conn)
        # A "report fields" record an OLDER build wrote is this build's to
        # re-earn (2026-09-11): the field it named is very likely the one
        # this deploy declared, and nothing else ever cleared the record.
        if db.forget_ignored_report_sections_of_older_build(conn, VERSION):
            log.info("forgot the ignored-report-sections record an older "
                     "dashboard build wrote; this build re-records anything "
                     "still undeclared on the next report")
        # Additive, idempotent DDL owned by the auth layer rather than a
        # numbered migration step (see sessions.SCHEMA): it carries no data any
        # other module reads, and a numbered step would have to be co-ordinated
        # with every other schema change in flight.
        session_store.ensure_schema(conn)
        _log_shared_token_migration(conn, settings)
        if str(settings.auth_method or "smb").strip().lower() == "local":
            # DASH_ADMIN_USERS names with no matching local account (break-
            # glass entries left over from an smb-mode deployment, or a typo)
            # -- one WARNING at boot rather than a silent no-op forever (see
            # local_users.warn_missing_admin_users).
            try:
                local_users.warn_missing_admin_users(conn, settings.admin_users)
            except Exception:  # noqa: BLE001 - a boot-time nicety, never fatal
                log.exception("could not check DASH_ADMIN_USERS against local accounts")
        # One-time DASH_SITE_* -> site_settings copy (ZERO_TOUCH_PLAN.md WP D,
        # 2026-08-17): a no-op after the first boot, and a no-op forever on a
        # deployment with no DASH_SITE_* set at all (see
        # site_store.seed_from_env_once's docstring for why that gate reads
        # os.environ rather than `settings`).
        try:
            site_store.seed_from_env_once(conn, settings)
        except Exception:  # noqa: BLE001 - never block boot over the manifest
            log.exception("site_settings seed-from-env failed")
        # GL-31 / CR-374 (2026-10-07): a studio site whose container lost
        # DASH_STUDIO_CLI_PROVIDERS (an OTA bundle or an app-manager image swap
        # keeps the OLD env) boots LOCKED with its CLI rows still stored.
        # Say so loudly; the stored rows are never rewritten by this build.
        try:
            from . import build_flavor

            if build_flavor.stranded_cli_rows(conn):
                log.warning(
                    "this dashboard is the LOCKED vendor build but this site has "
                    "features.ai_cli_providers=1 stored: the Claude Code/Codex "
                    "providers, CLI auto-update and the subscription path are OFF "
                    "until the container env carries %s=1. Redeploy with "
                    "server/install_dashboard_app.py after adding [studio] "
                    "allow_cli_providers = true to the site.toml "
                    "(docs/STUDIO_BUILD.md). Nothing stored was changed.",
                    build_flavor.ENV_VAR)
        except Exception:  # noqa: BLE001 - a boot nicety, never fatal
            log.exception("could not check for stranded CLI rows")
        # The look switch was retired on 2026-09-25 (the CC Terminal look is
        # the only look): a `ui_terminal_groups` / `ui_preview` row an earlier
        # build stored is read by nothing now, and is removed so an export or
        # a history diff never carries it.
        try:
            site_store.drop_retired_keys(conn)
        except Exception:  # noqa: BLE001 - never block boot over a stale row
            log.exception("could not remove retired site settings")
        # UX-10 (2026-08-28): configuration this server was STARTED with. A
        # quoted or space-padded secret is the failure that looks like a wrong
        # password on every machine at once, and nothing anywhere said so.
        # Checked here because this is when the values were read.
        try:
            notices.check_settings(conn, settings)
        except Exception:  # noqa: BLE001 - never block boot over a diagnosis
            log.exception("boot-time configuration check failed")
        # DASH-1 (resilience sweep 2026-08-28): a file move whose row was
        # committed and whose rename was cut off by this container going down
        # is finished (or quarantined) HERE, before anything else reads the
        # tree. The window it covers is exactly the one a restart opens, so
        # boot is where it has to be checked; the collector repeats it every
        # cycle for the crash that does not restart the process.
        try:
            api.reconcile_file_moves(settings, conn)
        except Exception:  # noqa: BLE001 - never block boot over a move
            log.exception("could not reconcile unfinished file moves")
        conn.close()
        session_store.prune()
        session_store.prune_attempts()
        # The collector runs even with no SYNCTHING_GUI_URL configured: it is
        # the only thing that ever calls db.prune, and eight tables grow
        # without bound on /data otherwise. run_cycle() skips every
        # Syncthing-backed kind in that configuration (see
        # collector.SYNCTHING_FREE_KINDS).
        # THE DASHBOARD'S OWN EXECUTOR for jobs the fleet gave up on (phase
        # 4, §4.4 rule 5, cards_exec.py). It exists only when /cards is
        # mounted -- the Timeline Cards engine IS the worker -- and when
        # there is none, a job whose retry budget runs out is abandoned
        # exactly as it was in phase 1. Started before the collector because
        # the collector's prune cycle asks it whether pinning is possible.
        # 2026-11-12: with the old page retired (`cards.old_page_retired`)
        # nothing fills the pool this executor borrows engines from, and a
        # job pinned into a queue nothing drains is the failure cards_exec's
        # docstring names. So it gets NO engine source: `available()` is
        # false, `jobs.can_pin` says no, and a spent media job is abandoned,
        # visibly, as on a dashboard with no Cards mount.
        retired = cards.old_page_retired(settings)
        if retired:
            executor = cards_exec.PinnedExecutor(settings, None, retired=True)
        else:
            executor = cards_exec.PinnedExecutor(
                settings, cards.engine_provider(app))
        app.state.pinned_executor = executor
        # res-fleet-1 (2026-09-18): asked of the MOUNT, never of `available()`.
        # The engine pool builds engines lazily on first entry to an episode,
        # so `available()` at boot is false on every container -- and this gate
        # then skipped both the release and the start for the life of the
        # process, while `jobs.can_pin` asked the same object an hour later,
        # got true, and pinned rows into a queue with no worker. `start()` is
        # already safe to call with no engine (its loop returns at once per
        # tick), which is what makes the un-gated call the right one.
        if not retired and (executor.available()
                            or bool(getattr(app.state, "cards_mounted", False))):
            conn = db.connect(settings.db_path)
            try:
                # A container that went down mid-encode left rows marked in
                # hand with nothing running. Released here, at boot, because
                # the window this covers is exactly the one a restart opens.
                released = db.release_pinned_jobs(conn)
                conn.commit()
                if released:
                    log.info("released %d pinned job(s) held by a previous "
                             "run of this container", released)
            except Exception:  # noqa: BLE001 - never block boot over a job
                log.exception("could not release this container's pinned jobs")
            finally:
                conn.close()
            executor.start()
        else:
            log.info("fleet jobs are never pinned here: %s", executor.why_not())
        # The new editor's child process (cards_edit.py). A thread that
        # supervises it; nothing here waits for it or can fail the boot.
        cards_edit.start(app)
        collector = Collector(
            settings, pin_fn=lambda: jobs.can_pin(app),
            # dash-core-5: the periodic sweep of `auth_sessions`, which had
            # none. Both of the store's own methods, on the store's own
            # connection and write lock.
            session_prune_fn=lambda: (session_store.prune(),
                                      session_store.prune_attempts()))
        collector.start()
        app.state.collector = collector
        # The server triage agent's `nudge_collector` action (2026-09-24): the
        # reply poller runs on its own thread with no request, so it cannot
        # reach app.state the way api._nudge_collector does.
        from . import triage_actions
        triage_actions.set_collector(collector)
        # ...and the thing that notices when it stops (ops-efficiency-6,
        # 2026-08-21). Started after the collector and stopped before it, so a
        # shutdown is never read as a death.
        interval, wedged_after = _watchdog_intervals()
        watchdog = CollectorWatchdog(collector, interval=interval,
                                     wedged_after=wedged_after)
        watchdog.start()
        app.state.collector_watchdog = watchdog
        # The vendor release feed's poller (ZERO_TOUCH_PLAN.md WP E,
        # 2026-08-17): gated on release_feed_url being set, so an
        # unconfigured feed adds no thread, no DNS lookup, no log line --
        # release_feed.py's own module docstring is the design writeup.
        feed_poller = None
        if settings.release_feed_url:
            feed_poller = release_feed.FeedPoller(settings, app.state)
            feed_poller.start()
        app.state.feed_poller = feed_poller
        # The over-the-air code update's boot watchdog (ZERO_TOUCH_PLAN.md WP
        # K, 2026-08-18): clears /data/code/boot_attempts.json once this
        # process has been up long enough to count as a healthy boot. Two
        # boots that never get here revert the installed tree at the NEXT
        # boot (deploy/select_code_root.py). Best-effort and never fatal --
        # a dashboard that cannot write that file still has a fleet to serve.
        try:
            dashboard_update.start_boot_watchdog(settings)
        except Exception:  # noqa: BLE001
            log.exception("could not arm the code-update boot watchdog")
        if lifespan_deadline is not None:
            lifespan_deadline.cancel()
        try:
            yield
        finally:
            # THE NEW EDITOR'S CHILD FIRST (audit lens-longrun-dashboard-1,
            # 2026-11-11). Its SIGTERM handler is what flushes every open cut
            # list (cards_edit), and it used to be the LAST thing stopped
            # here, behind joins of the watchdog (5 s), the collector (10 s)
            # and the executor (5 s). `docker stop` gives the container ten
            # seconds in all before SIGKILL, and uvicorn spends some of that
            # draining requests before this block even starts, so the step
            # that saves an editor's unsaved cuts was the one that got killed.
            # Nothing below depends on the child being alive, and the child
            # depends on nothing below: it writes its own files in the vault.
            try:
                await cards_edit.shutdown(app)
            except Exception:  # noqa: BLE001 - the rest of the shutdown still has to run
                log.exception("could not stop the new editor's child cleanly")
            # The watchdog next: stopping the collector is exactly what it
            # would otherwise report as a dead thread.
            watchdog.stop()
            if collector is not None:
                collector.stop()
                triage_actions.set_collector(None)
            # The Timeline Cards engine's threads (the library sweep, the
            # ffmpeg worker, the translation runs). They are daemons, so this
            # is not what ends the process -- it is what stops a sweep from
            # running against a database the next process is opening, and it
            # is the only shutdown hook a mounted app gets (cards.py).
            # The pinned executor BEFORE the engine it hands work to: the
            # other order would leave a job mid-ffmpeg against a stopped
            # worker.
            executor.stop()
            cards.stop_engine(app)
            sorter.stop_sorter(app)
            if feed_poller is not None:
                feed_poller.stop()
            # ...and the other half: an update that has finished staging asks
            # for this shutdown, and run.sh's loop reads exit 75 as
            # "re-select the code root and exec me again". The flag is
            # consumed (cleared) inside finish_restart before it exits, so a
            # later crash can never be mistaken for a requested restart.
            try:
                dashboard_update.finish_restart(settings)
            except Exception:  # noqa: BLE001
                log.exception("could not complete the requested code-update restart")

    # No interactive docs, matching both mounts (broll.BLOCKED_PATHS /
    # music.BLOCKED_PATHS 404 theirs). FastAPI's defaults published the whole
    # route inventory and every admin request schema to any logged-in editor --
    # authz still held at each route, so disclosure rather than bypass, but the
    # dashboard publishes no API explorer (KNOWN_BUGS DASH-4, 2026-08-11).
    # The PRODUCT's name, not a customer's: this is the ASGI app title, which
    # a second deployment must not inherit branded as the first one
    # (2026-08-17, COMMERCIAL_READINESS.md item 10). A site that says who it
    # is gets "<org> - <product> Dashboard".
    #
    # From the resolved manifest, not the environment snapshot (product-
    # surface-2 / CR-58, 2026-08-21): on an appliance compose sets no
    # DASH_SITE_* at all, so the admin's answers lived only in site_settings
    # and every other brand surface already reads them. `None` as the app
    # because there is no app yet to cache on -- manifest_for_app falls back
    # to the Settings-only shape rather than raising, so a database that is
    # not migrated yet (a first boot) still gets a title.
    app_manifest = site_store.manifest_for_app(None, settings)
    app_title = " - ".join(
        p for p in (app_manifest.get("org_name") or "",
                    f"{app_manifest.get('product_name') or 'CC Sync'} Dashboard") if p)
    app = FastAPI(title=app_title, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.session_store = session_store

    def _too_large(limit: int) -> JSONResponse:
        return JSONResponse(
            {"detail": f"request body too large (max {limit} bytes)"},
            status_code=413,
        )

    def _declared_too_large(request, limit: int) -> bool:
        """Content-Length says it is over the ceiling. A missing header is NOT
        a pass -- that is a chunked request, which _buffer_body handles. Only
        reading this header is what made the cap bypassable (B15)."""
        declared = request.headers.get("content-length")
        if declared is None:
            return False
        try:
            return int(declared) > limit
        except ValueError:
            return True   # unparseable length: refuse rather than guess

    def _companion_credential(request) -> tuple[str, str | None]:
        """(AUTH_*, editor) for this request's X-CCSync-Token, middleware-side.

        A per-editor token can only be checked against the database, and this
        runs before any route has a connection -- so one is opened HERE, and
        only for a token that already has the per-editor SHAPE. The shared
        token (every companion in the fleet today) still costs no database
        work at all, and an unauthenticated request costs a regex.
        """
        token = request.headers.get("x-ccsync-token", "")
        if not db.looks_like_editor_report_token(token):
            return api.resolve_companion_credential(settings, None, token)
        try:
            conn = db.connect(settings.db_path)
        except Exception:  # noqa: BLE001 - an unopenable DB is not an auth pass
            return api.AUTH_NONE, None
        try:
            return api.resolve_companion_credential(settings, conn, token)
        finally:
            conn.close()

    def _report_auth_denial(request) -> JSONResponse | None:
        """The /api/v1/report token check, run BEFORE the body is read.

        /api/v1/report is in _OPEN_EXACT (the companion authenticates with
        X-CCSync-Token, not a session), and its route signature is
        `payload: ReportIn` -- so FastAPI used to read and pydantic-validate
        the entire body before api_report ever looked at the token. Any host
        on the LAN/tailnet could therefore spend the container's memory and
        CPU with no credentials at all (KNOWN_BUGS B15). api_report repeats
        this check: this is the belt, that is the braces, and a direct-to-route
        unit test must still 401.
        """
        if _companion_credential(request)[0] != api.AUTH_NONE:
            return None
        token = request.headers.get("x-ccsync-token", "")
        if not settings.report_token and not db.looks_like_editor_report_token(token):
            if settings.report_token_optional:
                return None
            return JSONResponse(
                {"detail": "report token not configured on server (set DASH_REPORT_TOKEN)"},
                status_code=401,
            )
        return JSONResponse(
            {"detail": "bad or missing X-CCSync-Token"}, status_code=401)

    async def _buffer_body(request, limit: int) -> bool:
        """Read the body in chunks, stopping at `limit`, and re-arm the
        request so the route still sees it.

        Returns True when the ceiling was exceeded. Nothing downstream reads
        from the socket afterwards: the replayed receive channel hands over
        the bytes already buffered here, which is what bounds the memory a
        single request can cost regardless of what Content-Length claimed.
        """
        chunks: list[bytes] = []
        size = 0
        try:
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    return True
                chunks.append(chunk)
        except ClientDisconnect:
            return False
        body = b"".join(chunks)

        async def replay():
            return {"type": "http.request", "body": body, "more_body": False}

        request._body = body
        request._receive = replay
        return False

    def _origin_mismatch(request) -> bool:
        """True when the browser told us this request came from somewhere else.

        Browsers attach `Origin` to every cross-site POST, so this catches the
        whole class on its own -- including the forms a template might forget
        to give a token to. Same-origin requests either carry a matching Origin
        or none at all (some browsers omit it for same-origin form posts),
        which is why an ABSENT header is not a refusal."""
        origin = (request.headers.get("origin") or "").strip()
        # dash-core-4 (2026-09-11): `null` is an OPAQUE origin and means the
        # opposite of same-origin - it is what a sandboxed iframe, a
        # data:/blob: document or some cross-origin redirect chains send. It
        # used to fall into the absent-header branch and pass, which inverted
        # the meaning of the one value that is unambiguous. Absent still
        # passes (the documented carve-out for same-origin form posts); a
        # literal `null` is a refusal unless a Referer says otherwise.
        opaque = origin.lower() == "null"
        if not origin or opaque:
            origin = (request.headers.get("referer") or "").strip()
            if not origin:
                return opaque
        host = (request.headers.get("host") or "").strip().lower()
        if not host:
            return False
        from urllib.parse import urlsplit

        return (urlsplit(origin).netloc or "").lower() != host

    async def _csrf_from_form(request) -> str:
        """The hidden field, for the plain (non-htmx) forms -- today just the
        logout button. body_size_gate has already buffered and re-armed the
        body by the time this middleware runs, so this costs no second read."""
        content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        if content_type != "application/x-www-form-urlencoded":
            return ""
        from urllib.parse import parse_qs

        try:
            body = await request.body()
            parsed = parse_qs(body.decode("utf-8", "replace"), max_num_fields=64)
        except Exception:                                       # noqa: BLE001
            return ""
        values = parsed.get(auth.CSRF_FIELD) or []
        return values[0] if values else ""

    # Added FIRST on purpose, which makes it the INNERMOST middleware: it runs
    # after body_size_gate has buffered and re-armed the body, so reading the
    # hidden form field here costs nothing and cannot steal the stream from the
    # route. Reversing the two would leave every htmx POST bodyless.
    @app.middleware("http")
    async def csrf_gate(request, call_next):
        if request.method not in _CSRF_METHODS:
            return await call_next(request)
        path = request.url.path
        if (path in _CSRF_EXEMPT_EXACT or path.startswith(_CSRF_EXEMPT_PREFIXES)
                or _CSRF_EXEMPT_RE.match(path) is not None):
            return await call_next(request)
        if path.startswith(_CSRF_ORIGIN_ONLY_PREFIXES):
            if _origin_mismatch(request):
                log.warning("CSRF refusal (origin): %s %s from %s",
                            request.method, path, auth.client_ip(request))
                return JSONResponse(
                    {"error": "this request came from another site"},
                    status_code=403,
                )
            return await call_next(request)
        # Only sessions THIS server minted are checked -- see
        # auth._resolve_session. In a deployment that is every session there
        # is (an unknown session id does not authenticate at all), and in the
        # suite it is none of the hand-signed ones.
        if not auth.session_is_tracked(request):
            return await call_next(request)
        presented = request.headers.get(auth.CSRF_HEADER, "")
        if not presented:
            presented = await _csrf_from_form(request)
        if _origin_mismatch(request) or not auth.csrf_ok(request, presented):
            log.warning("CSRF refusal: %s %s from %s", request.method, path,
                        auth.client_ip(request))
            return JSONResponse(
                {"detail": "missing or bad CSRF token: reload the page and try again"},
                status_code=403,
            )
        return await call_next(request)

    # A page drawn before the look switch was retired (2026-09-25: the classic
    # look, or a 0.7.62 terminal page carrying its signed group set) keeps
    # polling after a deploy. Its htmx requests do not carry the one header
    # every page's body sends now (ui.LOOK_HEADER), so they are answered with
    # HX-Refresh and NOTHING ELSE, BEFORE the route runs: the page reloads
    # into the current look, and a tick or a dismiss from the old page is
    # never committed behind an answer the page then undoes on screen (UI
    # port review mechanism-1, whose 409 came after the write). The mounted
    # apps and the JSON API are not dashboard pages and are left alone.
    _stale_exempt = ("/api/", "/cards/", "/broll/", "/music/", "/ytdl/", "/static/")

    @app.middleware("http")
    async def stale_page_gate(request, call_next):
        if (request.headers.get("hx-request", "").lower() == "true"
                and not request.url.path.startswith(_stale_exempt)
                and request.headers.get(ui.LOOK_HEADER, "") != ui.LOOK_VALUE):
            return Response(b"", status_code=200, headers={"HX-Refresh": "true"})
        return await call_next(request)

    @app.middleware("http")
    async def body_size_gate(request, call_next):
        exact = _BODY_LIMITS.get(request.url.path)
        if exact is not None and request.method == exact[0]:
            limit = exact[1]
            if _declared_too_large(request, limit):
                return _too_large(limit)
            # Credentials first: never spend memory or a pydantic parse on an
            # unauthenticated body.
            if request.url.path in _COMPANION_TOKEN_PATHS:
                denial = _report_auth_denial(request)
                if denial is not None:
                    return denial
            if await _buffer_body(request, limit):
                return _too_large(limit)
            return await call_next(request)
        for pattern, method, limit in _BODY_LIMIT_PATTERNS:
            if request.method == method and pattern.match(request.url.path):
                if _declared_too_large(request, limit):
                    return _too_large(limit)
                denial = _report_auth_denial(request)
                if denial is not None:
                    return denial
                if await _buffer_body(request, limit):
                    return _too_large(limit)
                return await call_next(request)
        for prefix, method, value in _BODY_LIMIT_PREFIXES:
            if request.method == method and request.url.path.startswith(prefix):
                if _declared_too_large(request, value):
                    return _too_large(value)
                # Carved out of the default ceiling below ON PURPOSE: these
                # bodies are streamed/spooled downstream, so buffering them
                # here would BE the memory problem this middleware prevents.
                return await call_next(request)
        if request.method in _BODY_LIMIT_METHODS:
            if _declared_too_large(request, MAX_DEFAULT_BODY_BYTES):
                return _too_large(MAX_DEFAULT_BODY_BYTES)
            if await _buffer_body(request, MAX_DEFAULT_BODY_BYTES):
                return _too_large(MAX_DEFAULT_BODY_BYTES)
        return await call_next(request)

    def _broll_ingest_token_ok(request) -> bool:
        """The indexer writing to /broll/api/ingest/* is not a browser.

        This only decides whether the request may SKIP the login gate; the
        mounted sub-app is wrapped in broll.BrollGate, which re-checks the same
        token on every ingest request and fails closed. So a session alone never
        reaches ingest, and neither does a deployment that somehow got here with
        no token (create_app refuses to build one, and the token validated there
        is the token captured here -- the environment is not re-read per
        request, where it could have been mutated).
        """
        if not broll_ingest_token:
            return False
        return api.token_ok(broll_ingest_token, request.headers.get("x-ingest-token", ""))

    def _companion_token_ok(request) -> bool:
        # Either fleet credential: the shared DASH_REPORT_TOKEN, or a
        # per-editor token (COMMERCIAL_READINESS.md item 15, 2026-08-17). Both
        # are compared with hmac.compare_digest inside api.py -- `==` on a
        # secret leaks its length and matching prefix through timing.
        #
        # This decides only whether the request may SKIP the login gate; the
        # routes behind it re-check, and the selection routes additionally
        # demand that a per-editor token match the editor in the path.
        return _companion_credential(request)[0] != api.AUTH_NONE

    # The ytdl fleet routes (docs/YTDL_LOCAL_DOWNLOAD.md §4): claim, heartbeat,
    # manifest, per-clip status. Machine-to-machine, so they authenticate with
    # the fleet token and there is no session to gate on -- but ONLY these
    # four shapes. /ytdl/api/jobs/{id} itself (the SPA's 1.5 s poll), mode-lock,
    # cancel and the rest stay session-gated: the bypass is per-suffix, not
    # per-prefix, so a leaked token cannot read a browser's job view.
    _ytdl_fleet_re = re.compile(
        r"^/ytdl/api/jobs/\d+/(claim|heartbeat|download-manifest|clips/[^/]+/status)$"
    )

    # The b-roll ingest fleet routes (docs/BROLL_INGEST_PLAN.md §4.2,
    # 2026-08-18): claim, heartbeat, release and the three per-item posts. Same
    # posture as the ytdl block above and for the same reason -- these calls
    # happen while the editor is away from their desk and no browser is open,
    # so there is no session to gate on; they authenticate with the fleet token
    # and re-check it (plus a SIGNED identity) inside the sub-app.
    #
    # Per-suffix, never per-prefix. /broll/api/ingest-batches -- the SPA's own
    # panel, which decides whose batches you may cancel -- stays fully
    # session-gated, so a leaked fleet token cannot read or stop one.
    #
    # The 32-hex uid shape is pinned here on purpose: it is what
    # ingest_batches.new_uid mints, and a route that took an integer id would
    # be one an editor could enumerate.
    _broll_fleet_re = re.compile(
        r"^/broll/api/fleet/ingest/batches/[0-9a-f]{32}/"
        r"(claim|heartbeat|release|items/[0-9a-f]{32}/(status|result|uploaded))$"
    )
    # BROLL-8's DISCOVERY route (GET /broll/api/fleet/ingest/batches) had a
    # carve-out of its own here from 2026-09-04. The route was deleted on
    # 2026-09-11 (broll-3: nothing ever called it) and the carve-out outlived
    # it by one afternoon (security-2 / broll-4, 2026-09-11b). It is gone
    # because a carve-out that names a COLLECTION path with no route behind it
    # is a session-gate bypass waiting for whoever adds the next route there,
    # and nothing in that diff would say so. If discovery comes back, the
    # route and this line land in the SAME commit.

    # The MUSIC ingest fleet routes (docs/MUSIC_INGEST_PLAN.md step 2,
    # 2026-08-18). Identical posture and identical shape to the b-roll block
    # above -- an editor's companion embedding a dropped album with the CLAP
    # audio tower while nobody is at the browser -- so it gets its own regex
    # rather than a widened one: two mounts, two prefixes, and a pattern that
    # tried to cover both would be a pattern nobody can read a carve-out out of.
    #
    # Per-suffix, never per-prefix. /music/api/ingest-batches -- the SPA's own
    # panel, which decides whose batches you may cancel -- stays fully
    # session-gated, so a leaked fleet token cannot read or stop one.
    _music_fleet_re = re.compile(
        r"^/music/api/fleet/ingest/batches/[0-9a-f]{32}/"
        r"(claim|heartbeat|release|items/[0-9a-f]{32}/(status|result|uploaded))$"
    )

    # The FLEET JOB routes (docs/TIMELINE-CARDS-INTO-CCSYNC.md phase 0,
    # 2026-08-29): claim, heartbeat, result. The same posture as the three
    # blocks above and for the same reason -- a companion claims a job while
    # its editor is away and no browser is open, so there is no session to
    # gate on; the routes re-check the fleet token AND a signed identity
    # inside api.py.
    #
    # Per-suffix, never per-prefix, exactly as ytdl's is: GET /api/v1/jobs and
    # POST /api/v1/jobs (the admin's queue view and submit) stay fully
    # session-gated behind _require_admin, so a leaked fleet token can neither
    # read the queue nor put work on it.
    #
    # `machines` joined them on 2026-09-03 (cards-machine-picker): the list of
    # computers a job may be AIMED at, which the Timeline Cards server reads
    # to fill its target picker while nobody is signed in on that side either.
    # A GET, no secret in the answer, and the route itself still runs the full
    # fleet gate (token AND signed identity) or asks for an admin session.
    _jobs_fleet_re = re.compile(
        r"^/api/v1/jobs/(claim|machines|\d+/(heartbeat|result))$")

    # The TIMELINE CARDS agent tunnel (TIMELINE-CARDS-INTO-CCSYNC.md phase 2,
    # 2026-08-30). The fourth instance of the same posture, and the one with
    # the tightest latency budget: the companion that has Resolve open pushes
    # its swept timeline and long-polls for the next edit, while the browser
    # driving it is on a phone somewhere else entirely. No session, a fleet
    # token plus a SIGNED identity, and cards_tunnel re-checks both.
    #
    # Per suffix, never per prefix, and this one matters more than most:
    # `/cards/` is where phase 3 mounts the PAGE, which is a whole cut of a
    # documentary and stays fully session-gated. Widening this to the prefix
    # would publish it to anything holding a fleet token.
    _cards_fleet_re = re.compile(r"^/cards/agent/(state|pending|result)$")
    # the Footage Sorter's fleet routes: the card report, and a claimed card
    # copy's file list and receipt (sorter.py; each re-checks the claimant)
    _sorter_fleet_re = re.compile(sorter.AGENT_PATH_RE)
    # The mounted page's JSON and media, per episode: `/cards/p/<slug>/api/…`,
    # `…/audio`, `…/video`, `…/peaks`. A regex rather than four more literal
    # prefixes because the slug sits in the middle of each of them.
    _cards_json_re = re.compile(
        r"^/cards/p/[a-z0-9][a-z0-9-]{0,47}/(api/|audio|video|peaks)")

    # (Alex, 2026-10-14: "it should warn you while online if the login is
    # about to expire", for the whole dashboard and the Timeline Cards app
    # mounted under it.) Every response to a request that carried a valid
    # BROWSER session says when that session ends, as unix seconds, in
    # X-CCSync-Session-Expires. The mounted apps (/cards/ and its
    # /cards/p/<slug>/api/... JSON, /broll, /music, /ytdl) get it for free
    # because they sit behind this same stack, and that is the point: the
    # Cards page is another repo's JS and reads the header off its own
    # fetches, with no new request. Same-origin, so no
    # Access-Control-Expose-Headers. A companion's identity token is not a
    # browser session (auth.session_expiry_epoch is None for it) and never
    # gets the header.
    #
    # Defined BEFORE login_gate so it is INSIDE it: by the time call_next
    # returns, login_gate has resolved the session and cached the expiry on
    # request.state, so this costs nothing -- it never resolves a session
    # itself, which is why the open paths (static files, /login) carry no
    # header unless something on them already asked who the caller was.
    @app.middleware("http")
    async def session_expiry_header(request, call_next):
        response = await call_next(request)
        try:
            if getattr(request.state, "ccsync_session", None) is not None:
                end = auth.session_expiry_epoch(request)
                if end is not None:
                    response.headers[auth.SESSION_EXPIRES_HEADER] = str(int(end))
        except Exception:  # noqa: BLE001 - a header must never fail a response
            log.debug("could not stamp the session expiry header", exc_info=True)
        return response

    @app.middleware("http")
    async def login_gate(request, call_next):
        path = request.url.path
        if (
            _open_path(path, request.method)
            or path.startswith("/static/")
            # internal_sftp.py's own routes: no cookie jar on the other end (a
            # sidecar container), gated on a bearer token instead -- see
            # internal_sftp._require_internal_token. Never session-reachable
            # either way (it is a plain-text authorized_keys dump), so this
            # is not a login bypass for a browser, only for that one bearer.
            or path.startswith("/internal/sftp/")
            # companion reads its selection with the shared token (the route
            # itself additionally demands a matching X-CCSync-Identity)
            or (path.startswith("/api/v1/selection/") and _companion_token_ok(request))
            # companion downloads published upgrade packages the same way
            or (path.startswith("/api/v1/companion/package/") and _companion_token_ok(request))
            # READING the fleet halt with a fleet credential (dash-core-5 /
            # CR-55, 2026-08-21). api_fleet_halt has authenticated companions
            # through resolve_companion_credential since CR-55, but this
            # middleware 401s them before the route's own rule is ever
            # reached, so an operator scripting the check with a per-editor
            # token was told to log in. GET only and exact: POST /fleet/halt
            # is the admin's SET, and it stays session-gated (the route
            # additionally calls _require_admin, so this is belt and braces).
            or (path == "/api/v1/fleet/halt" and request.method == "GET"
                and _companion_token_ok(request))
            # the indexer pushing into the mounted b-roll app, token-gated
            or (path.startswith("/broll/api/ingest/") and _broll_ingest_token_ok(request))
            # ...and ONE bins route, the import a script mirrors a Resolve
            # project's media pool through (broll/web app/routes_bins.py,
            # 2026-12-07). Exact path, POST only, the same token: every other
            # /broll/api/bins route stays session-gated, so a leaked indexer
            # token cannot rename or delete an editor's bins. The route
            # re-checks the token itself, fail-closed.
            or (path == "/broll/api/bins/import" and request.method == "POST"
                and _broll_ingest_token_ok(request))
            # the website's gear page (thecreatorsclub.co/gear) asking the
            # Claude Code CLI here what a photo shows: exact path, POST only,
            # its own token (gear_ai.py), re-checked by the route
            or (path == gear_ai.PATH and request.method == "POST"
                and gear_ai.token_ok(settings, request.headers.get("x-gear-token", "")))
            # a CLIENT FOLDER's public viewer (docs/CLIENT_FOLDERS.md,
            # 2026-08-18): a prospective licensee opening the link an editor
            # sent them. No session by design -- the 128-bit token in the
            # path is the credential, checked on every request by the b-roll
            # app's routes_share (revoked/expired = 404), and nothing under
            # it writes or reveals a path. This is the ONE prefix an operator
            # publishes past the tailnet (Tailscale Funnel on its own port),
            # which is why it must stay exactly `/broll/share/` and why the
            # viewer's every asset URL is document-relative under it.
            or path.startswith("/broll/share/")
            # a FOLDER LINK from the Footage Sorter (footage-sorter
            # downloads.py, 2026-11-11): somebody outside the fleet opening
            # the link an admin sent them to download a folder of footage.
            # The same posture as the client folder above: the 128-bit token
            # in the path is the credential, re-checked by the sorter on
            # every request (unknown, switched off and run out are one 404),
            # nothing under it writes, and no file outside the linked folder
            # is reachable (real-path containment per request). Everything
            # the page loads is under this prefix, so it is the one sorter
            # prefix an operator may publish past the tailnet; /sorter/api/
            # and the page itself stay session-gated, and SorterGate stamps
            # no identity on a request that has no session.
            or path.startswith("/sorter/share/")
            # the ytdl local-download client config: unauthenticated-read BY
            # DESIGN (docs/YTDL_LOCAL_DOWNLOAD.md §4) -- the companion's
            # yt-dlp sidecar manager reads it before it holds anything to
            # claim, and nothing in it is secret (a version floor and a pause).
            or path == "/ytdl/api/config/ytdl-client"
            # the companion executing a local download for a claimed job --
            # same fleet-token posture as the selection route above
            or (_ytdl_fleet_re.match(path) is not None and _companion_token_ok(request))
            # the companion indexing a claimed b-roll ingest batch -- same
            # fleet-token posture again (docs/BROLL_INGEST_PLAN.md §4.2)
            or (_broll_fleet_re.match(path) is not None and _companion_token_ok(request))
            # and the same for a claimed MUSIC ingest batch
            # (docs/MUSIC_INGEST_PLAN.md step 2)
            or (_music_fleet_re.match(path) is not None and _companion_token_ok(request))
            # ...and a machine claiming, heartbeating or finishing a FLEET JOB
            # (TIMELINE-CARDS-INTO-CCSYNC.md §4.4 "offer, don't push")
            or (_jobs_fleet_re.match(path) is not None and _companion_token_ok(request))
            # ...and the machine with Resolve open serving the Timeline Cards
            # page (TIMELINE-CARDS-INTO-CCSYNC.md phase 2)
            or (_cards_fleet_re.match(path) is not None and _companion_token_ok(request))
            # ...and a companion reporting the camera cards in its readers to
            # the Footage Sorter (sorter.py). Exact path, POST only: /sorter/
            # itself is the page and stays session-gated. The two
            # /sorter/agent/ingest/<job> calls ride the same check.
            or (_sorter_fleet_re.match(path) is not None and _companion_token_ok(request))
            # ...and a lane B pass asking where the files it is about to
            # trash have gone (HAND_MOVES_ON_THE_SERVER.md phase 2). Same
            # posture as the fleet routes above: no session on the far end,
            # and api.api_locate_files runs the full fleet gate (token AND a
            # signed identity) itself. Exact, never a prefix.
            or (path == "/api/v1/files/locate" and _companion_token_ok(request))
            # the setup wizard's own API (ZERO_TOUCH_PLAN.md WP D). Open at
            # THIS layer only -- every route under it re-checks via
            # setup_routes.require_setup_access, which is the actual gate
            # (admin session, or the narrow anonymous first-run window).
            or path.startswith(_SETUP_API_PREFIX)
        ):
            return await call_next(request)
        if auth.get_session_user(request) is None:
            # /broll/api and /broll/media are fetched by JS and by <video>, which
            # cannot follow a 303 to an HTML login page -- the SPA would parse
            # the page as JSON and the player would fail opaquely. Answer them
            # the same way the dashboard's own API does. Same for /music/api,
            # which carries both the music SPA's fetches and its <audio> src
            # (musicweb serves audio from /api/audio/{id}, not a /media prefix).
            # /ytdl/api is the same story again, and worse if it is missed: the
            # downloader SPA POLLS api/jobs/{id} every 1.5s, so a session that
            # expired mid-pipeline would hand it a login page to JSON.parse
            # once per tick.
            # /cards/agent/ is the Timeline Cards agent tunnel (phase 2):
            # a companion with an expired or missing credential must be told
            # so in JSON, not handed a login DOCUMENT to json.loads -- its
            # pull loop would print "Expecting value: line 1 column 1" every
            # 25 s and never say what was actually wrong.
            # ...and the Timeline Cards page (phase 3): its fetches are
            # `api/...` relative to /cards/, and its lane's <audio> and
            # <video> srcs are `audio?mp=` and `video?mp=` -- a media element
            # handed a 303 to an HTML login page fails opaquely, which on
            # that page reads as "this clip has no audio".
            if path.startswith("/api/"):
                # DCORE-9 (usability sweep 2026-09-04): this is the dashboard's
                # OWN API, and the admin page JS that calls it renders `detail`
                # straight into a toast. "login required" reads as a
                # permissions bug -- the admin who came back to a tab that sat
                # in the background overnight saw `could not tick <project>:
                # login required` and had no reason to think their session had
                # simply expired. `login` is where a caller should send the
                # browser; the ?next= is the CALLER's to add, from the page
                # the person is looking at, because this path is an API URL
                # and landing somebody on /api/v1/selection/... after they
                # sign in is not a return. static/assignments.js does exactly
                # that instead of toasting.
                #
                # The mounted apps below keep the old wording deliberately:
                # their consumers are companions and SPAs of another repo, and
                # that string is theirs to change, not this finding's.
                return JSONResponse(
                    {"detail": "Your sign-in has expired. Sign in again.",
                     "login": "/login"},
                    status_code=401)
            if (path.startswith(("/broll/api/", "/broll/media/",
                                 "/music/api/", "/ytdl/api/", "/cards/agent/",
                                 # the sorter's fetches, <img> thumbnails and
                                 # <video> previews (sorter.py)
                                 "/sorter/api/",
                                 "/cards/api/", "/cards/audio", "/cards/video",
                                 "/cards/peaks",
                                 # the new editor's fetches and <audio>/<video>
                                 # srcs (cards_edit.py): same reason, same answer
                                 "/cards/edit/api/", "/cards/edit/media/"))
                    # ...and all four of the cards prefixes again under ONE
                    # EPISODE (2026-09-14). Same sentence, same reason: under
                    # `/cards/p/<slug>/` an expired session would hand an
                    # `<audio>` element a login DOCUMENT, which on that page
                    # reads as "this clip has no audio", and the poll would
                    # json.loads an HTML page every tick.
                    or _cards_json_re.match(path) is not None):
                return JSONResponse({"detail": "login required"}, status_code=401)
            # Preserve the destination through login (e.g. the companion's
            # /project-setup deep link) -- ui.py's _safe_next re-validates it.
            from urllib.parse import quote, urlsplit

            target = path + (f"?{request.url.query}" if request.url.query else "")
            # htmx polls every live fragment on every page (/partials/transfers
            # every 2s, the sidebar every 30s, ...) over XHR, which follows a
            # 303 TRANSPARENTLY: the poll got 200 + the whole login DOCUMENT
            # and swapped it inside <main> or the sidebar -- a garbled page,
            # nested <html>, a second topbar still naming the logged-out user,
            # still polling, and no navigation to /login ever. HX-Redirect is
            # the header htmx turns into a real browser navigation; plain
            # document GETs keep the 303 (DASH-4, 2026-08-14).
            if request.headers.get("hx-request", "").lower() == "true":
                # ...to the PAGE the fragment belongs to, not the fragment's
                # own URL -- ?next=/partials/transfers would land the editor on
                # a bare fragment after logging in.
                current = urlsplit(request.headers.get("hx-current-url", ""))
                page = current.path + (f"?{current.query}" if current.query else "")
                if page.startswith("/"):
                    target = page
                return Response(
                    status_code=401,
                    headers={"HX-Redirect": f"/login?next={quote(target, safe='')}"},
                )
            return RedirectResponse(f"/login?next={quote(target, safe='')}", status_code=303)
        return await call_next(request)

    # dash-api-2 = dash-db-3 = dash-core-2 (2026-09-18): how a 500 or a 503
    # records itself. `unhandled_error` is `async def`, so its body runs ON
    # the event loop of a --workers 1 container -- and the branch that gets
    # here most is the one whose precondition is "somebody has held the write
    # lock for longer than the busy timeout already". Opening a second
    # connection there and writing through it blocked the WHOLE loop for
    # another 5 s (measured 5.4 s against a held BEGIN IMMEDIATE) and then
    # raised `database is locked` itself, swallowed -- so under sustained
    # contention every companion report and every htmx poll stalled behind
    # the handler, and the `db_busy` notice the rework exists to write was
    # precisely the one that never got written.
    #
    # Two changes, both small: the write happens in the threadpool, and it
    # gives up after NOTICE_BUSY_MS instead of BUSY_TIMEOUT_MS. The 503
    # answer itself must never wait on the database.
    NOTICE_BUSY_MS = 250

    async def _record_off_the_loop(write, what: str) -> None:
        def record() -> None:
            conn = db.connect(settings.db_path, busy_ms=NOTICE_BUSY_MS)
            try:
                write(conn)
            finally:
                conn.close()

        try:
            await run_in_threadpool(record)
        except Exception:  # noqa: BLE001 - never fail a request over its own record
            # Including "database is locked" from the short timeout above:
            # losing one notice to contention is the point of the short
            # timeout, and it is logged rather than paid for in latency.
            log.exception("could not record %s", what)

    @app.exception_handler(Exception)
    async def unhandled_error(request, exc):  # noqa: ANN001
        """One generic body for every unhandled exception; the detail is logged.

        Starlette's default answers a plain-text "Internal Server Error", which
        leaks nothing -- but it is HTML-ish text handed to fetch() callers that
        parse JSON, and it leaves no record tying the failure to a request.
        This logs the traceback WITH the method and path (the thing an operator
        needs) and answers the same shape as every other error in this API
        (COMMERCIAL_READINESS.md §C L "error detail leaks", 2026-08-17).

        Nothing derived from the exception reaches the client: no message, no
        type name, no path -- a stack frame in a 500 body is how an editor
        learns the container's directory layout. Starlette's ServerErrorMiddleware
        still re-raises afterwards, so `TestClient(raise_server_exceptions=True)`
        and uvicorn's own error log are unchanged.
        """
        # dash-core-1 (2026-09-18b mediums): ONE record per failed request.
        # wire-2 put this same handler on every mounted sub-app, and
        # Starlette's ServerErrorMiddleware runs the sub-app's handler, sends
        # its response and then RE-RAISES, so the parent's copy catches the
        # same exception and runs the same handler again: two tracebacks in
        # the log and two connect-write-close cycles against the database
        # whose contention the `db_busy` notice exists to report (the write
        # that is loudest exactly when the server can least afford it). The
        # mount wrapper stamps the scope after the inner entry; the second
        # entry still has to RETURN a response - Starlette requires one even
        # though it discards it - but it records nothing.
        if request.scope.get(_ERROR_RECORDED):
            return JSONResponse({"detail": "internal error"}, status_code=500)
        log.exception("unhandled error serving %s %s", request.method,
                      request.url.path)
        # UX-10, widened 2026-08-28 ("make the server as self-diagnosing as
        # possible"): a 500 an editor met at 2 am is on the home page in the
        # morning. Deduped per (path, exception class), and NOTHING derived
        # from the exception's message is stored -- the same rule the response
        # body follows, for the same reason.
        # dash-collector-alerts-6 (2026-09-11): hand over the matched route's
        # PATH TEMPLATE when there is one, so the notice is deduped per route
        # rather than per concrete path - "/api/v1/jobs/{id}/why" is one row,
        # not one per job id. A Mount (the /broll, /music, /cards apps) has no
        # `.path` attribute worth using, and neither has an unmatched request:
        # both fall back to "", which is notices.redact_path's own behaviour
        # (first two segments) rather than something new.
        # dash-core-2 (2026-09-18b mediums): the route template a MOUNTED
        # sub-app matched is the INNER one (`/api/ingest`), because wire-2
        # moved the handler inside the sub-app - so the notice named a path
        # that does not exist on this dashboard, and `/broll` and `/music`,
        # which expose twelve identical inner templates (every
        # `/batches/{uid}/...` ingest route among them), collided on one
        # notice row with one count between them. The mount prefix is
        # `root_path`; it is NOT missing from `request.url.path` on this
        # Starlette, so prefixing THAT would double it. `redact_path`'s
        # two-segment fallback still covers an unmatched request.
        route_obj = request.scope.get("route")
        route_path = getattr(route_obj, "path", "") if route_obj is not None else ""
        if route_path:
            route_path = str(request.scope.get("root_path") or "") + str(route_path)
        if notices.is_db_busy(exc):
            # A busy timeout that ran out is contention, not a defect
            # (2026-09-17, notices.py "the lock"): a 503 the companion's next
            # cycle answers by itself, counted under its own warn notice --
            # never the error one, whose fix line says "send to support".
            await _record_off_the_loop(
                lambda conn: notices.record_db_busy(
                    conn, request.url.path, route=str(route_path or "")),
                "a database-busy notice")
            return JSONResponse({"detail": "the dashboard's database is busy; try again"},
                                status_code=503, headers={"Retry-After": "30"})
        await _record_off_the_loop(
            lambda conn: notices.record_server_error(
                conn, request.url.path, exc, route=str(route_path or "")),
            "a server-error notice")
        return JSONResponse({"detail": "internal error"}, status_code=500)

    app.include_router(api.router)
    app.include_router(setup_api.router)
    app.include_router(internal_sftp.router)
    # The SetupEngine's API (ZERO_TOUCH_PLAN.md WP D): wizard task state and
    # the site-manifest admin routes. Its own module, its own router, one
    # line here -- CLAUDE.md's "new logic in NEW modules" for shared files.
    app.include_router(setup_routes.router)
    # Android asset links + the Settings panel behind them (MOBILE_PLAN.md §4
    # M5, 2026-08-30). Its own module and its own include for the same reason
    # setup_routes has one, and because its route is at the ROOT
    # (/.well-known/), which no prefixed router above can carry. Imported
    # here rather than at the top of the file so this is one hunk.
    from . import android

    app.include_router(android.router)
    # Settings -> AI providers (2026-08-18): the key store, the CLI probes and
    # the chain the /ytdl app resolves through. Its own module and router for
    # the same reason setup_routes has one -- and because everything in it
    # touches a credential, which is easier to audit in one file.
    app.include_router(ai_providers.router)
    # The AI CLI setup wizard (2026-08-18): install the publisher's binary and
    # sign it in, from the page, because "no `claude` on this container's PATH,
    # install it on the dashboard host" is a sentence with a shell in it and
    # the customers this is packaged for do not have one. Its own module and
    # router beside the provider routes it extends -- everything in it either
    # writes an executable or touches a credential, which is easier to audit
    # in one file (cli_tools.py).
    app.include_router(cli_tools.router)
    # Gear identify (2026-10-11): the website's packing list asks the Claude
    # Code CLI on this host what a photo shows; one CLI kept hot for an hour.
    app.include_router(gear_ai.router)
    app.include_router(release_feed.router)
    # The dashboard's own code updates (ZERO_TOUCH_PLAN.md WP K): its own
    # module and its own router, beside the feed's, because it consumes the
    # same channel but writes nothing to companion_packages -- a dashboard
    # bundle is APPLIED, never PUBLISHED (release_feed.DASHBOARD_KIND).
    app.include_router(dashboard_update.router)
    # The personal /account page (account page 2026-09-25,
    # docs/ACCOUNT_PAGE_FEATURES.md): its JSON routes and its page/partials,
    # BEFORE ui.router so no catch-all there can shadow them. Every route in
    # both is session-gated (none is in _OPEN_EXACT; /api/v1/me is open by
    # EXACT match only) and none is CSRF-exempt.
    from . import account_api, account_ui

    app.include_router(account_api.router)
    app.include_router(account_ui.router)
    # LG-2/LG-3 data-subject routes (docs/LEGAL_GAP_FEATURES_PLAN.md,
    # 2026-09-25): export and erase-history, before ui.router for the same
    # reason as the two above; none is CSRF-exempt.
    from . import subject_data_api

    app.include_router(subject_data_api.router)
    app.include_router(ui.router)
    # The chrome's own routes (/partials/halt-line, /go/<panel>).
    from . import ui_chrome
    app.include_router(ui_chrome.router)
    # The terminal home and project pages' new-named routes (UI port phase 2).
    from . import ui_home
    app.include_router(ui_home.router)
    # The account page's person queue (UI port phase 3).
    from . import ui_everyday
    app.include_router(ui_everyday.router)
    # The terminal Health tabs' own routes (UI port phase 5).
    from . import ui_health
    app.include_router(ui_health.router)
    # The terminal Packages page's Jinja global (UI port phase 4, no route).
    from . import ui_packages  # noqa: F401
    # The admin project<->editor assignment matrix (2026-08-17): one page,
    # /admin/assignments, that writes nothing itself -- it calls the selection
    # routes api.router already registered above (see assignments.py).
    app.include_router(assignments.router)
    # Always mounted, never active unless DASH_AUTH_METHOD=oidc: both routes
    # start by re-checking the OIDC settings and answer 503 with the
    # break-glass URL when they are absent. Mounting it conditionally would
    # mean a misconfigured issuer produced a 404 -- indistinguishable from an
    # old build -- instead of a message naming the missing variable.
    app.include_router(oidc.router)
    # The Timeline Cards agent tunnel (phase 2, 2026-08-30). Always mounted,
    # inert without DASH_CARDS_SERVER_URL: the three routes then answer 503
    # naming the variable, which is a state an admin can act on -- a 404 reads
    # as an old dashboard and sends them to the release notes instead.
    #
    # Registered BEFORE any future `/cards` page mount so the agent protocol
    # can never be shadowed by it (phase 3 replaces the proxy with an
    # in-process call and leaves these three routes exactly where they are).
    app.include_router(cards_tunnel.router)
    # ...and the sorter's one fleet route, before the /sorter mount can shadow it
    app.include_router(sorter.agent_router)

    # Whatever a previous app in this process decided is not evidence about
    # this one (DDIAG-7): the registry is module-level on purpose, so a second
    # create_app -- a test, a reload -- starts it empty rather than inheriting
    # four stale verdicts.
    mount_status.reset()

    # Mounted AFTER the routers so a b-roll route can never shadow a dashboard
    # one, and behind a flag so the fleet dashboard never depends on the b-roll
    # code being present. mount_broll() reports mounted/absent/degraded; only a
    # fully working mount is advertised in the nav (ui.py), because a link to a
    # page that 500s on every request is worse than no link.
    # `settings` as well as the token since 2026-08-18: BrollGate mints the
    # ingest panel's identity (X-CCSync-User/X-CCSync-Admin) from the session
    # cookie with settings.session_secret, the way YtdlGate already does.
    #
    # (status, detail) since DDIAG-7 / BROLL-2 (2026-09-03): the reason a
    # mount did not take used to exist only as a log line inside the
    # container, so an editor asking where B-ROLL went had nothing to be
    # told. `_record_mount` puts every verdict on app.state AND in
    # `mount_status`, which the alert checks and the boot notices read.
    app.state.broll_status, app.state.broll_detail = (
        broll.mount_broll(app, broll_ingest_token, settings) if settings.broll_enabled
        else (broll.ABSENT, "the b-roll platform is switched off on this server "
                            "(DASH_BROLL_ENABLED)")
    )
    app.state.broll_mounted = app.state.broll_status == broll.MOUNTED
    _record_mount(app, "broll", app.state.broll_status, app.state.broll_detail,
                  broll.MOUNTED)

    # Same contract for the music platform, and mounted the same way: after the
    # routers, best-effort, tri-state, only advertised when it fully took. Still
    # no flag and no token, unlike b-roll -- the music FLEET routes fail closed
    # on their own and there is no "unconfigured = open" branch to re-check;
    # whether the music tree is shipped to the host IS the switch, and a host
    # without it simply reports ABSENT. `settings` since 2026-08-18: MusicGate
    # mints the ingest panel's identity from the session cookie the way
    # BrollGate does. See music.py.
    app.state.music_status, app.state.music_detail = music.mount_music(app, settings)
    app.state.music_mounted = app.state.music_status == music.MOUNTED
    _record_mount(app, "music", app.state.music_status, app.state.music_detail,
                  music.MOUNTED)

    # And the YouTube downloader, on the same terms as music -- shipping the
    # tree is the switch, no flag and no token. It gets `settings` rather than
    # nothing because its gate mints the identity the sub-app authorises on
    # (which projects a job may download into), and that identity is decoded
    # from the session cookie with settings.session_secret. See ytdl.py.
    app.state.ytdl_status, app.state.ytdl_detail = ytdl.mount_ytdl(app, settings)
    app.state.ytdl_mounted = app.state.ytdl_status == ytdl.MOUNTED
    _record_mount(app, "ytdl", app.state.ytdl_status, app.state.ytdl_detail,
                  ytdl.MOUNTED)

    # And Timeline Cards (phase 3, 2026-08-30), LAST of the four and after
    # cards_tunnel's router above -- so the three `/cards/agent/*` fleet
    # routes keep answering on their own credential and this mount can never
    # shadow them. Same contract as the other three: tri-state, never fatal,
    # and no nav link unless it fully took. It is the only one that carries
    # an ENGINE with background threads, which is why the lifespan stops it
    # (Starlette runs no lifespan for a mounted app).
    # The NEW editor at /cards/edit (2026-11-05, cards_edit.py), registered
    # BEFORE the /cards mount below because that mount is a catch-all under
    # the same prefix and Starlette matches in the order routes were added.
    # Off in the vendor build (DASH_CARDS_EDITOR); a missing Node or bundle is
    # an ABSENT editor with a page that says so, never a failed boot. The
    # child process itself is started by the lifespan, not here.
    app.state.cards_edit_status, app.state.cards_edit_detail = cards_edit.mount_editor(
        app, settings)
    if app.state.cards_edit_status != cards_edit.DISABLED:
        log.info("the new Timeline Cards editor is %s: %s",
                 app.state.cards_edit_status, app.state.cards_edit_detail)
    app.state.cards_status, app.state.cards_detail = cards.mount_cards(app, settings)
    app.state.cards_mounted = app.state.cards_status == cards.MOUNTED
    _record_mount(app, "cards", app.state.cards_status, app.state.cards_detail,
                  cards.MOUNTED)
    # And the Footage Sorter (2026-11-09, sorter.py; footage-sorter's
    # docs/DASHBOARD-MODULE-PLAN.md): the same contract again -- another repo's
    # checkout, in-process, tri-state, never fatal, no nav link unless it took.
    # Its engine LOADS in a thread (55 MB of clips and catalog), so boot does
    # not wait for it; the gate holds the first requests until it is ready.
    app.state.sorter_status, app.state.sorter_detail = sorter.mount_sorter(app, settings)
    app.state.sorter_mounted = app.state.sorter_status == sorter.MOUNTED
    _record_mount(app, "sorter", app.state.sorter_status, app.state.sorter_detail,
                  sorter.MOUNTED)
    # The load thread may already have FAILED and recorded `absent` before the
    # line above recorded `mounted` over it (a fast failure: a missing data
    # file). The thread sets holder.error before it records, so checking it
    # here, after our record, closes the window: either the thread's record
    # comes after ours, or its error is visible now.
    _holder = getattr(app.state, "sorter_holder", None)
    if _holder is not None and getattr(_holder, "error", None):
        app.state.sorter_mounted = False
        app.state.sorter_status, app.state.sorter_detail = sorter.ABSENT, _holder.error
        _record_mount(app, "sorter", sorter.ABSENT, _holder.error, sorter.MOUNTED)
    # wire-2 (2026-09-18): the SAME busy answer on every mounted sub-app.
    # `@app.exception_handler(Exception)` above is installed on the PARENT's
    # ServerErrorMiddleware, and `/broll`, `/music` and `/ytdl` are real ASGI
    # mounts with error middleware of their own - they answer their own plain
    # 500 and never reach the parent's handler. So the one contention answer
    # the 2026-09-17 rework exists to make survivable was still a 500 on the
    # busiest fleet route of the week: `broll/web` opens its connections at
    # sqlite3's default busy timeout, and the companion's ingest client treats
    # any non-200 from `/items/{uid}/result` as TERMINAL - it clears
    # `described`, fails the item, and minutes of local VLM work are thrown
    # away with nothing recording that the archive database was merely busy.
    # Measured before the fix: parent route 503, mounted route 500.
    #
    # The notice is written to the DASHBOARD's database, deliberately: the
    # sub-apps have no `settings.db_path`, and the PROBLEMS panel that has to
    # show this lives here. Done last, after every mount, and defensively -
    # a sub-app that is not an app with handlers is skipped, never fatal.
    _install_busy_handler_on_mounts(app, unhandled_error)

    if STATIC_DIR.is_dir():
        from .static_files import CachedStaticFiles
        app.mount("/static", CachedStaticFiles(directory=str(STATIC_DIR)), name="static")

    # Browsers request /favicon.ico unprompted (the path is already in
    # _OPEN_EXACT); serve the product mark instead of a 404. The
    # <link rel="icon"> in shell.html covers everything else.
    favicon_file = STATIC_DIR / "favicon.ico"
    if favicon_file.is_file():
        @app.get("/favicon.ico", include_in_schema=False)
        def favicon() -> FileResponse:
            return FileResponse(str(favicon_file), media_type="image/x-icon")

    return app


def _install_busy_handler_on_mounts(app: FastAPI, handler) -> None:
    """Give every mounted sub-app the parent's busy/error answer (wire-2).

    Walks the parent's routes rather than taking references at each mount
    site: the four mounts are built in four modules on four tri-state
    contracts, and a fifth added later must not have to remember this.

    `/cards` is skipped because its mount is a bare ASGI callable
    (`CardsDispatch`), not an app with an exception-handler registry - and its
    own database is the episode's, not this one's.
    """
    async def recorded_once(request, exc):  # noqa: ANN001
        """The parent's handler, with the scope stamped once it has run.

        dash-core-1 (2026-09-18b mediums). The sub-app's ServerErrorMiddleware
        re-raises after answering, so the parent handler is entered a second
        time for the same request; Starlette mutates the ONE scope dict when
        it enters a Mount, so a stamp set here is visible there. The stamp
        goes on AFTER the call, so the inner entry - the one whose response
        the client actually gets - is the one that logs and records.
        """
        try:
            return await handler(request, exc)
        finally:
            request.scope[_ERROR_RECORDED] = True

    for route in list(getattr(app, "routes", ())):
        sub = getattr(route, "app", None)
        add = getattr(sub, "add_exception_handler", None)
        if sub is None or not callable(add) or sub is app:
            continue
        try:
            add(Exception, recorded_once)
        except Exception:  # noqa: BLE001 - never fail a boot over this
            log.warning("could not install the busy handler on the %s mount",
                        getattr(route, "path", "?"), exc_info=True)


def _record_mount(app: FastAPI, name: str, status: str, detail: str,
                  mounted_value: str) -> None:
    """Publish one mount's verdict, and say so once in the log. Never raises.

    DDIAG-7 (2026-09-03). Nothing in the boot block may raise -- a dashboard
    that will not start because an optional feature could not describe itself
    is the exact failure the tri-state exists to prevent -- so every step here
    is wrapped, including the logging.
    """
    try:
        mount_status.record(name, status, detail)
        if status != mounted_value:
            log.info("the %s mount is %s: %s", name, status, detail)
    except Exception:  # noqa: BLE001 - a diagnostic never stops a boot
        pass


def run() -> None:
    """The `ccsync-dashboard` console script (pyproject) and
    `python -m ccsync_dashboard.app`.

    dash-core-7, 2026-08-21: the secrets bootstrap has to run BEFORE
    `Settings.from_env()` reads the variables it fills in. This entry point
    used to skip it -- `create_app` only calls `ensure_secrets` when it is
    handed no settings -- so an appliance-style start with no
    DASH_SESSION_SECRET in the environment got an EMPTY one, and
    auth.check_boot_secrets only validates a secret that is present: login
    switched itself off, /api/v1/report accepted identity-less reports, and
    the sidecar env files were never refreshed. Latent today only because the
    shipped container starts through deploy/run.sh's `uvicorn --factory`,
    which reaches the no-argument path instead.
    """
    import uvicorn

    provenance = secrets_boot.ensure_secrets()
    appliance_config.apply_overlay()       # CR-363 / GL-07, see create_app
    settings = Settings.from_env()
    # DCORE-3: the same refusal on the console-script path. create_app is
    # handed a Settings here, so its own check sees no provenance.
    _refuse_ephemeral_secrets(provenance, settings)
    uvicorn.run(create_app(settings), host="0.0.0.0", port=settings.port, workers=1)


if __name__ == "__main__":
    run()
