"""Serve the b-roll search UI from inside the dashboard, at /broll.

The b-roll app lives in this repo at broll/web (folded in from the standalone
broll-platform repo on 2026-08-10). Nothing about the deployment changed with
it: install_dashboard_app.py still ships that tree to <host-root>/broll-web,
the container still mounts it read-only at /broll-app, run.sh still puts it on
PYTHONPATH, and it is still imported as top-level `app`.

Editors get one URL and one login instead of a second service to find and sign
in to. Both apps are FastAPI, so this is a real in-process mount rather than a
proxy tier -- which matters more than it sounds: the b-roll media routes serve
video with HTTP Range requests, and putting a reverse proxy in front of them
reintroduces exactly the "make sure it passes Range headers through unmodified"
problem that broll's own DEPLOY.md warns about. Mounted in-process, uvicorn
serves those 206 responses directly.

The mount also inherits the dashboard's `login_gate` middleware for free, since
Starlette middleware wraps the whole ASGI app including mounts. The b-roll app
therefore needs no auth code of its own -- see app.py's login_gate for the two
adjustments that makes necessary.

EVERYTHING ABOUT THE IMPORT IS BEST-EFFORT. A missing or broken b-roll checkout
must leave the fleet dashboard completely functional: it is what tells everyone
whether their footage is syncing, and it cannot be taken down by an optional
feature. What is NOT best-effort is the ingest credential: mount_broll refuses
to run without one (app.py checks it before we get here) and every request to
the sub-app's write routes is re-checked here, so the upstream "no token
configured = dev mode, ingest is open" branch can never be reached in this
deployment even for a logged-in editor.

AND SINCE 2026-08-18, NOR IS WHO THE CALLER IS. The b-roll ingest panel
(docs/BROLL_INGEST_PLAN.md §4.3) makes per-user decisions with real
consequences -- whose batches these are, and who may cancel another machine's
work -- and the sub-app learns the answer from headers this gate mints from the
session cookie. BrollGate therefore STRIPS every inbound `X-CCSync-User` and
`X-CCSync-Admin` before appending its own, exactly as YtdlGate does: the
headers must only ever be server-minted, or any logged-in editor could cancel
the whole fleet's ingests by adding one line to a fetch().
"""

from __future__ import annotations

import hmac
import json
import logging
import sys
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI

from . import auth, mount_status
from .settings import Settings

log = logging.getLogger(__name__)

MOUNT_PATH = "/broll"

# mount_broll's tri-state. "absent" and "degraded" are both "do not advertise
# it in the nav" (ui.py), but they are different operator problems: absent =
# the code is not there, degraded = the code is there and its data root is not
# usable, so every request would 500 with "unable to open database file".
MOUNTED = "mounted"
ABSENT = "absent"
DEGRADED = "degraded"

# Paths INSIDE the mounted sub-app. Starlette has changed how it hands a mount
# its path more than once (it used to rewrite scope["path"] to the remainder;
# current versions leave the full path and set root_path to the mount prefix),
# so the gate below matches on BOTH forms rather than pinning a version. Getting
# this wrong silently unguards the ingest routes, which is exactly the class of
# bug this module exists to prevent.
INGEST_PREFIX = "/api/ingest/"
# The ingest PANEL's own routes (docs/BROLL_INGEST_PLAN.md §4.3). Note the
# absence of a trailing slash: the collection routes are `/api/ingest-batches`
# and `/api/ingest-batches/`, and a prefix with a slash on the end would miss
# the first of them -- so the create and list calls would reach the sub-app
# with no identity and be answered 401 for every editor.
#
# It does NOT overlap INGEST_PREFIX above ("/api/ingest/" vs
# "/api/ingest-batches"), which is deliberate and slightly fragile: these
# routes are session-authorised, and demanding the indexer's X-Ingest-Token on
# them would lock every editor out of their own drops. Renaming either prefix
# means re-reading both constants.
BATCHES_PREFIX = "/api/ingest-batches"
# The two headers the sub-app trusts, lowercase bytes because that is how they
# appear in an ASGI scope.
IDENTITY_HEADER = b"x-ccsync-user"
ADMIN_HEADER = b"x-ccsync-admin"
# What the FLEET routes trust about `X-CCSync-Token` (CR-55, 2026-08-21). The
# b-roll tree cannot verify a per-editor `cce1.<id>.<secret>` token -- that
# needs this database, which it never sees -- so the mount resolves the
# credential and says so in one header the sub-app believes only when a mount
# installed the trust. Values: `shared`, or `editor:<name>`.
TOKEN_HEADER = b"x-ccsync-token"
FLEET_AUTH_HEADER = b"x-ccsync-fleet-auth"
# Mounting a second FastAPI() brings its default interactive docs along, and
# they would be reachable by every editor with a session. The dashboard does
# not publish an API explorer; neither does its mount.
BLOCKED_PATHS = frozenset({"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"})

# --- ingest-token policy ------------------------------------------------------
# The ingest routes are an unauthenticated-by-design write path for the indexer
# (it is not a browser and has no session). That makes this token the only
# thing between the public internet-facing-ish tailnet and "repoint every clip's
# archive path". It gets treated like a credential, not like a setting.
MIN_INGEST_TOKEN_CHARS = 24
_PLACEHOLDER_TOKENS = frozenset({
    "replace_me", "replaceme", "replace-me", "change_me", "changeme", "change-me",
    "changethis", "todo", "tbd", "secret", "password", "token", "test", "example",
    "your-token-here", "xxx", "none", "null",
})


def check_ingest_token(token: str) -> str | None:
    """None if `token` is fit to guard the ingest write path, else the reason.

    Deliberately strict, and deliberately NOT "empty means open": an empty
    BROLL_INGEST_TOKEN used to mean the b-roll app's own guard fell back to
    dev mode, which made ingest reachable with nothing but a session cookie.
    Callers refuse to start rather than mount with a token that fails here.
    """
    token = (token or "").strip()
    if not token:
        return "is not set"
    if token.lower() in _PLACEHOLDER_TOKENS:
        return f"is the placeholder {token!r} (a value that is in the public repo)"
    if len(token) < MIN_INGEST_TOKEN_CHARS:
        return (f"is only {len(token)} characters; at least {MIN_INGEST_TOKEN_CHARS} "
                f"are required")
    if len(set(token)) < 8:
        return "has too little variety to be a random secret"
    return None


def _account_bar(settings, editor: str) -> str | None:
    """Why this editor's machines may not be stamped right now, or None.

    security-1 (fix pass 2026-09-11b). The predicate is `api.account_bar_reason`
    and lives there on purpose, so "suspended" means the same thing at every
    door; the only thing each mount owns is the short-lived connection, which
    it opens exactly as it opens one to resolve the token itself. FAILS OPEN
    on an unopenable database, like the predicate: a read that cannot answer
    must never lock the fleet out of its own archive.

    Imported inside the call for the reason `_fleet_stamp` gives: auth.py
    imports this module, so a module-level `from . import api` closes the loop
    at boot.
    """
    from . import api, db

    try:
        conn = db.connect(settings.db_path)
    except Exception:                                                  # noqa: BLE001
        return None
    try:
        return api.account_bar_reason(settings, conn, editor)
    except Exception:                                                  # noqa: BLE001
        log.warning("could not read the account state for %r", editor, exc_info=True)
        return None
    finally:
        conn.close()


class BrollGate:
    """ASGI wrapper around the b-roll sub-app. Four jobs, all fail-closed.

    1. `/api/ingest/*` demands a matching X-Ingest-Token, ALWAYS. The b-roll
       app's own verify_ingest_token opens ingest to everyone when no token is
       configured (a dev convenience in its own repo); mounted here that would
       be an unauthenticated write path on the origin the whole fleet trusts,
       and even WITH a token configured upstream, a logged-in editor sails past
       the dashboard's login_gate and would meet nothing else. This check is
       ours, it does not consult the environment, and it does not depend on any
       upstream behaviour.
    2. The sub-app's default interactive docs are 404'd.
    3. `/api/ingest-batches*` is re-stamped with the session's identity: any
       inbound `X-CCSync-User`/`X-CCSync-Admin` is REMOVED, and the real pair
       -- decoded from the ccsync_session cookie with the dashboard's own
       secret -- is appended when, and only when, that cookie is valid
       (2026-08-18, docs/BROLL_INGEST_PLAN.md §4.3). A request with no valid
       session reaches the sub-app carrying NO identity at all, so it answers
       its own 401 even in the impossible case that something let it past
       login_gate.

       Strip-then-append rather than "append if absent", for YtdlGate's reason:
       an editor who is genuinely logged in sails through login_gate, and
       without the strip their own `fetch(url, {headers: {'X-CCSync-Admin':
       '1'}})` would be the whole authorisation story for "may I see and cancel
       every other machine's ingest".

       The strip runs on EVERY request, not only the batch ones. Scoping it to
       the paths that read the headers today would mean a route added upstream
       tomorrow inherits a forgeable identity, and the cost is two list
       comprehensions over ~8 headers.
    4. The MACHINE credential is resolved here and stamped into
       `X-CCSync-Fleet-Auth` (CR-55, 2026-08-21), stripped inbound first for
       the reason above. The sub-app cannot check a per-editor `cce1.` token
       itself -- the hash is in this database, which it never sees -- so before
       this it 403'd every claim/heartbeat/result/uploaded from an editor whose
       admin had minted them one, while login_gate's fleet carve-out waved the
       same request through. See `_fleet_stamp`.

    A plain ASGI wrapper rather than BaseHTTPMiddleware or add_middleware:
    nothing is re-wrapped or buffered on the way through, so the media routes'
    Range/206 streaming responses are untouched, and no upstream global is
    mutated by importing us.
    """

    def __init__(self, app: Any, token: str, settings: Settings | None = None) -> None:
        self.app = app
        self._token = token or ""
        # Optional so an older caller (or a merge that has not caught up) gets
        # a mount with no identity stamping rather than a TypeError at boot --
        # the b-roll mount fails ABSENT, never fatal, and the ingest panel
        # 401ing is a smaller failure than the dashboard not starting.
        self._settings = settings
        self._secret = getattr(settings, "session_secret", "") or ""

    def _session_user(self, scope: dict, headers: list) -> str | None:
        """Who `login_gate` decided this browser is, or None.

        bug-dash-cards-jobs-4 (2026-09-25): this re-decoded the cookie with
        the CURRENT session secret only, while `login_gate` accepts one signed
        with any DASH_SESSION_SECRET_PREVIOUS key (DASH-2: a rotation must not
        sign everybody out mid-incident). So for the whole drain window after
        a rotation every signed-in editor reached this mount with NO identity
        header, and the ingest panels and client folders answered 401 "not
        signed in" on a page that showed them signed in. The answer
        `login_gate` already resolved is in the request state (the rule
        `CardsDispatch._note` follows), and it also honours a server-side
        revocation the signature alone cannot see. When nothing resolved one
        (a gate driven without the dashboard in front of it), the cookie is
        read on the same terms `login_gate` reads it: every accepted secret.
        """
        state = scope.get("state")
        if isinstance(state, dict) and "ccsync_session" in state:
            try:
                session = state.get("ccsync_session")
                return (session[0] if session else None) or None
            except Exception:  # noqa: BLE001 - fail closed: no header at all
                return None
        # bug-dash-ops-2 / bug-dash-ops-3 (2026-09-25, owed from d-ops): no
        # verdict in the state yet, but the dashboard is in the scope. Ask
        # login_gate's own resolver (and cache it, as it would), so the
        # server-side revocation check applies here too and this gate agrees
        # with ytdl.YtdlGate._session_user. Only a gate with no dashboard app
        # around it falls through to reading the cookie itself.
        app = scope.get("app")
        if getattr(getattr(app, "state", None), "settings", None) is not None:
            try:
                from starlette.requests import Request
                return auth.get_session_user(Request(scope)) or None
            except Exception:  # noqa: BLE001 - fail closed: no header at all
                return None
        if not self._secret:
            return None
        return auth.read_session_cookie(
            self._secret, _session_cookie(headers),
            previous=auth.previous_session_secrets(self._settings))

    def _identified_scope(self, scope: dict) -> dict:
        """A copy of `scope` whose headers carry our identity pair and no other.

        The original is left alone: it belongs to the server, and a mounted app
        is not the only thing that ever reads it.
        """
        headers = [(k, v) for k, v in scope.get("headers", ())
                   if k.lower() not in (IDENTITY_HEADER, ADMIN_HEADER,
                                        FLEET_AUTH_HEADER)]
        # CR-367 / GL-15 (2026-10-07): see api.strip_barred_identity.
        from . import api as _api  # deferred: auth imports this module
        headers = _api.strip_barred_identity(self._settings, headers, "b-roll")
        stamp = self._fleet_stamp(headers)
        if stamp is not None:
            headers.append((FLEET_AUTH_HEADER, stamp))
        username = self._session_user(scope, headers)
        if username:
            encoded = _header_value(username)
            if encoded is None:
                # Fail closed: no header at all, so the sub-app answers its own
                # 401 rather than authorising a name that is not this editor's.
                log.warning("b-roll identity header not minted for %r: the name "
                            "cannot survive a latin-1 header round trip", username)
            else:
                headers.append((IDENTITY_HEADER, encoded))
                if self._settings is not None and auth.is_admin(self._settings, username):
                    headers.append((ADMIN_HEADER, b"1"))
        new_scope = dict(scope)
        new_scope["headers"] = headers
        return new_scope

    def _fleet_stamp(self, headers: list[tuple[bytes, bytes]]) -> bytes | None:
        """Our verdict on this request's `X-CCSync-Token`, or None.

        CR-55, 2026-08-21, the exact mirror of MusicGate._fleet_stamp and
        YtdlGate's. `app/fleet_auth.py` compared that header against the shared
        DASH_REPORT_TOKEN and nothing else, so the moment an admin minted an
        editor a per-editor `cce1.` token -- which the companion PREFERS over
        the shared one (identity.preferred_report_token, 2026-08-17) -- every
        claim, heartbeat, result and uploaded from that editor's machine was
        answered 403 one layer below a gate that had just waved it through, and
        their dropped clips never reached the archive. Only this side can tell:
        the per-editor token is verified against this database.

        Costs nothing on a browser request (no such header) and one regex on a
        shared-token one; a connection is opened only for a token that already
        has the per-editor SHAPE, exactly as app.py's pre-body gate does. Any
        failure here is "no stamp", never "stamped anyway" -- the sub-app then
        falls back to its own fail-closed shared-secret compare.
        """
        if self._settings is None:
            return None
        raw = ""
        for key, value in headers:
            if key.lower() == TOKEN_HEADER:
                raw = value.decode("latin-1", "replace").strip()
                break
        if not raw:
            return None
        # Imported here, not at module scope: auth.py imports THIS module for
        # check_ingest_token, and api imports auth, so a module-level
        # `from . import api` would close that loop at boot.
        from . import api, db
        try:
            if db.looks_like_editor_report_token(raw):
                conn = db.connect(self._settings.db_path)
                try:
                    kind, editor = api.resolve_companion_credential(
                        self._settings, conn, raw)
                finally:
                    conn.close()
            else:
                kind, editor = api.resolve_companion_credential(
                    self._settings, None, raw)
        except Exception as e:  # noqa: BLE001 - an unopenable DB is not an auth pass
            log.warning("b-roll fleet credential not resolved (%s: %s); the sub-app "
                        "falls back to its own shared-token comparison",
                        type(e).__name__, e)
            return None
        if kind == api.AUTH_SHARED:
            return b"shared"
        if kind == api.AUTH_EDITOR and editor:
            # security-1 (fix pass 2026-09-11b): SUSPENDED is a word this
            # mount had no notion of. DCORE-4 revokes no `cce1.` token when an
            # admin suspends an account, so the one door suspension closed was
            # /report - a suspended freelancer's laptop could still claim an
            # ingest batch and push clips into the shared archive through this
            # one. The stamp IS the authorisation, so withholding it is the
            # refusal: the sub-app falls back to its own shared-secret
            # compare, which a per-editor token never matches.
            barred = _account_bar(self._settings, editor)
            if barred:
                log.warning("b-roll fleet stamp withheld for %r: %s", editor, barred)
                return None
            encoded = _header_value(f"editor:{editor}")
            if encoded is None:
                # Same fail-closed rule as the identity header: a name that
                # cannot survive a latin-1 round trip is withheld, not mangled.
                log.warning("b-roll fleet stamp not minted for %r: the name cannot "
                            "survive a latin-1 header round trip", editor)
            return encoded
        return None

    def _token_ok(self, scope: dict) -> bool:
        if not self._token:
            return False
        # Compared as raw header BYTES, never as a decoded str:
        # hmac.compare_digest raises TypeError on a str with any character
        # above U+007F, so one non-ASCII byte in X-Ingest-Token answered a
        # refusal with a 500 and a traceback (KNOWN_BUGS DASH-5, 2026-08-11).
        supplied = b""
        for key, value in scope.get("headers", ()):
            # .lower() like every other header read in this file and in
            # music.py (bug-hunt-2026-09-03 dash-mounts-ui-4). h11 hands us
            # lowercased names, so a raw compare is inert today; a scope built
            # by hand or by another server would read the header as ABSENT,
            # and absent here is a 401 on every ingest POST.
            if key.lower() == b"x-ingest-token":
                supplied = value
                break
        return hmac.compare_digest(self._token.encode("utf-8", "surrogateescape"), supplied)

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") == "http":
            paths = sub_paths(scope)
            if any(p in BLOCKED_PATHS for p in paths):
                await _json_response(send, 404, {"detail": "Not Found"})
                return
            if any(p.startswith(INGEST_PREFIX) for p in paths) and not self._token_ok(scope):
                log.warning("b-roll ingest refused (%s): missing or invalid X-Ingest-Token",
                            scope.get("path", ""))
                await _json_response(
                    send, 401, {"detail": "missing or invalid X-Ingest-Token"})
                return
            scope = self._identified_scope(scope)
        await self.app(scope, receive, send)


def _header_value(username: str) -> bytes | None:
    """The identity header's bytes, or None if this name cannot be carried.

    LATIN-1, not UTF-8 (YTDL-29, 2026-08-11, and the same rule ytdl.py's copy
    of this function carries). Starlette decodes header bytes as latin-1, so a
    UTF-8-encoded `josé` reached the sub-app as `josÃ©` -- deterministically,
    so that editor's own batches matched nothing. Encoding the way the reader
    decodes covers every name up to U+00FF; beyond that (a CJK username) there
    is no lossless answer and a lossy one could collide two editors into one
    identity, so the header is withheld and the sub-app 401s -- broken, but
    loudly and for one person, rather than quietly authorising the wrong name.
    """
    try:
        return username.encode("latin-1")
    except UnicodeEncodeError:
        return None


def _session_cookie(headers: list[tuple[bytes, bytes]]) -> str | None:
    """The ccsync_session value out of raw ASGI headers, or None.

    Hand-parsed rather than via Starlette's Request: building one here would
    mean constructing a request object (and its receive channel) for every
    media byte-range and every poll. Split on the FIRST "=" only -- the token
    is `v2.session.<b64url>.<expires>.<hmac>` and base64url padding is
    stripped, but a cookie parser that loses everything after a second "=" is a
    bug waiting for the day that changes.

    The LAST match wins (bug-dash-ops-3, 2026-09-25), as in Starlette's
    cookie_parser, which is what login_gate reads through request.cookies: a
    browser holding two ccsync_session cookies (a narrower Path, or one
    planted from another port on the same host) must not be one person to
    the gate and another to the sub-app. music.py imports this helper.
    """
    found: str | None = None
    for key, value in headers:
        if key.lower() != b"cookie":
            continue
        for part in value.decode("latin-1").split(";"):
            name, sep, raw = part.strip().partition("=")
            if sep and name == auth.COOKIE_NAME:
                found = raw.strip()
    return found


def sub_paths(scope: dict) -> tuple[str, ...]:
    """Every plausible reading of "the path within the b-roll app".

    Both are checked and the strictest answer wins, because the alternative is
    a version-dependent hole: under a Starlette that strips the mount prefix
    the raw path is already the sub-path, and under one that does not, it still
    carries /broll. Cheap; two string comparisons per request.
    """
    path = scope.get("path", "")
    candidates = [path]
    root = scope.get("root_path", "")
    if root and path.startswith(root):
        candidates.append(path[len(root):] or "/")
    if path.startswith(MOUNT_PATH):
        candidates.append(path[len(MOUNT_PATH):] or "/")
    return tuple(dict.fromkeys(candidates))


async def _json_response(send: Callable, status: int, body: dict) -> None:
    payload = json.dumps(body).encode()
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode())],
    })
    await send({"type": "http.response.body", "body": payload})


def _add_in_repo_broll_web() -> bool:
    """Put this repo's broll/web on sys.path so `import app` can find it.

    Dev convenience ONLY, for running the dashboard straight out of a checkout
    where nothing has set PYTHONPATH. In the container this file lives under
    /app/src/ccsync_dashboard/, so parents[3] is /, the candidate does not
    exist, and this is inert -- the deployed import goes on coming off the
    PYTHONPATH run.sh sets, which is why the entry is APPENDED: an explicitly
    configured path must keep winning over a guess made from __file__.
    """
    candidate = Path(__file__).resolve().parents[3] / "broll" / "web"
    if not (candidate / "app" / "main.py").is_file():
        return False
    entry = str(candidate)
    if entry not in sys.path:
        sys.path.append(entry)
    log.info("importing the b-roll app from the in-repo checkout at %s "
             "(nothing put it on PYTHONPATH)", entry)
    return True


def _schema_too_new(exc: BaseException) -> bool:
    """Is this the "the database was written by a newer app" refusal?

    MUSIC-10's shape, and b-roll's `db.ensure_schema` carries the same guard
    (`FATAL: database at ... has user_version=N, newer than this app
    supports`). Matched on the text because it is a plain RuntimeError in both
    trees and neither is ours to give an exception class to; a miss costs the
    generic detail sentence, never a wrong mount state.
    """
    text = f"{exc}"
    return "user_version" in text and "newer than this app supports" in text


def mount_broll(app: FastAPI, ingest_token: str,
                settings: Settings | None = None) -> tuple[str, str]:
    """Mount the b-roll app at /broll. -> (status, detail).

    (status, detail) since BROLL-2 (2026-09-03), exactly as `mount_cards`
    has always answered: every non-mounted branch used to end in a
    `log.error`/`log.warning` inside the container and a nav link that
    silently disappeared, so no page could say WHY. The detail is a sentence
    an owner can act on and it is what `mount_status`, the health route and
    the self-diagnosis notice all carry.

    `settings` is what BrollGate mints the ingest panel's identity from (the
    session secret, and whether that editor is an admin). It defaults to None
    so a caller that has not been updated still gets a working search UI with
    the ingest panel 401ing, rather than a dashboard that will not boot -- the
    b-roll mount fails absent, never fatal.

    The import is guarded and the failure is logged rather than raised, so a
    deployment whose /broll-app volume is missing, stale or mid-upgrade starts
    normally with the feature simply absent.

    Tri-state on purpose: a mount whose data root could not be prepared answers
    every request with a 500, and reporting that as success is how the nav ends
    up advertising a link to a broken page (the operator sees a green
    healthcheck and a feature that does not work).
    """
    if check_ingest_token(ingest_token) is not None:
        # app.py refuses to build the app at all in this case; this is the
        # belt to that brace, so no other caller can mount without a token.
        log.error("b-roll UI NOT mounted: no usable BROLL_INGEST_TOKEN")
        return ABSENT, ("no usable BROLL_INGEST_TOKEN is configured, so the "
                        "b-roll ingest write path cannot be guarded")
    try:
        # The b-roll package is imported as top-level `app` -- a generic name it
        # kept when broll/web was folded into this repo. Safe here only because
        # the container puts /broll-app on PYTHONPATH explicitly and nothing
        # else exports `app`. Renaming it to `broll_web` would be tidier;
        # noted, not done.
        try:
            from app.main import app as broll_app  # type: ignore[import-not-found]
        except ImportError:
            # An `app` already in sys.modules is somebody's deliberate choice
            # (the tests' fake, most of all) and its failure is theirs to own.
            if "app" in sys.modules or not _add_in_repo_broll_web():
                raise
            from app.main import app as broll_app  # type: ignore[import-not-found]
    except Exception as e:  # noqa: BLE001 - see module docstring
        log.warning("b-roll UI not mounted (%s: %s); dashboard continues without it",
                    type(e).__name__, e)
        return ABSENT, (f"the b-roll checkout did not import "
                        f"({type(e).__name__}: {e})")

    gated = BrollGate(broll_app, ingest_token, settings)
    _install_fleet_stamp_trust()

    try:
        _init_broll_storage()
    except Exception as e:  # noqa: BLE001
        # Mounted, but NOT advertised: /broll is reachable for anyone who types
        # it (and logs the real error) while the nav stays quiet. Overwhelmingly
        # this is the bind mount's ownership -- the container is uid 3000 and
        # the archive root was created by something else.
        log.error("b-roll data root could not be prepared (%s: %s); mounting it "
                  "DEGRADED -- every /broll request will fail until the data root "
                  "is writable by this container's uid, and the nav link is hidden",
                  type(e).__name__, e)
        app.mount(MOUNT_PATH, gated)
        if _schema_too_new(e):
            # MUSIC-10's second half, b-roll's copy: a broll.db published from
            # a base rig running a newer web app. DEGRADED with the reason at
            # BOOT beats MOUNTED plus a 500 on every request, which is what
            # the nav would otherwise keep advertising.
            return DEGRADED, ("the b-roll database was written by a newer "
                              "version of the b-roll app than this server "
                              f"runs, so no /broll page can open it ({e})")
        return DEGRADED, ("the b-roll data root could not be prepared "
                          f"({type(e).__name__}: {e}); every /broll request "
                          "will fail until it is writable by this container's "
                          "uid")

    app.mount(MOUNT_PATH, gated)
    log.info("b-roll UI mounted at %s", MOUNT_PATH)
    return MOUNTED, "serving /broll"


def _install_fleet_stamp_trust() -> bool:
    """Tell the sub-app it may believe X-CCSync-Fleet-Auth. -> whether it took.

    CR-55 (2026-08-21), the same shape ytdl's mount uses: a module-level switch,
    because what reads it is a request handler with no app object in hand, and
    best-effort, because an older b-roll tree that does not know the header must
    keep mounting -- it goes on comparing the shared DASH_REPORT_TOKEN, which
    every companion still sends alongside its own.
    """
    try:
        from app import fleet_auth  # type: ignore[import-not-found]

        fleet_auth.trust_gate_stamp(True)
        return True
    except Exception as e:  # noqa: BLE001 - see the module docstring
        log.info("this b-roll tree does not take a fleet-auth stamp (%s: %s); its "
                 "fleet ingest routes will accept the shared DASH_REPORT_TOKEN "
                 "only, so an editor holding a per-editor cce1 token cannot run "
                 "a drop until it is redeployed", type(e).__name__, e)
        return False


def _init_broll_storage() -> None:
    """Run what the b-roll app's own lifespan would have run.

    Starlette does NOT run a mounted sub-app's lifespan -- only the outermost
    app's. Without this the data directories are never created and the SQLite
    schema is never applied, so the first request fails against a database that
    does not exist. This is the single most surprising part of mounting, and
    the reason it is a named function rather than an inline call.
    """
    from app import config as broll_config  # type: ignore[import-not-found]
    from app.db import ensure_schema  # type: ignore[import-not-found]

    # res-fleet-2 (2026-09-11): the path the collector re-probes every cycle.
    # Recorded before the mkdir, so a root that later disappears is still the
    # one this mount was serving.
    #
    # A MOUNTPOINT IS NEVER EVIDENCE ABOUT WHAT IS MOUNTED ON IT
    # (dash-mounts-ui-b-1, 2026-09-11). This used to record the data root, and
    # on every shipped deployment that root is a bind-mount TARGET
    # (BROLL_DATA_ROOT=/broll-data). A bind mount whose backing export goes
    # away leaves its mount point behind inside the container - the same thing
    # alerts._check_nas_tree says in so many words, which is why IT probes for
    # an entry rather than for the directory - so `os.path.isdir` answered True
    # in every failure the re-probe was written for, and the flapping NAS the
    # docstring describes went on being advertised as MOUNTED. The recorded
    # path is now the `proxies` directory the loop below creates INSIDE the
    # root: it is still a directory (the probe is `os.path.isdir`), it is
    # created on whatever is really mounted there, and it goes away with it.
    # dash-mounts-ui-6 (2026-09-18): ROOT and WITNESS, like music and ytdl.
    # The hand-off wave added the `witness` parameter and updated those two,
    # and left b-roll on the older single-argument shape - so the recorded
    # "root" was the proxies subdirectory, and `recheck`'s degraded sentence
    # ("the folder it serves is not there any more (<root>)") named
    # `/broll-data/proxies` when it was `/broll-data` that was unmounted,
    # sending the admin at the NAS to look for a subdirectory. The probe was
    # always right; only the sentence was wrong.
    mount_status.record_root("broll", str(broll_config.get_data_root()),
                             witness=str(broll_config.get_proxies_dir()))
    for d in (
        broll_config.get_data_root(),
        broll_config.get_proxies_dir(),
        broll_config.get_sprites_dir(),
        broll_config.get_posters_dir(),
        broll_config.get_sheets_dir(),
    ):
        d.mkdir(parents=True, exist_ok=True)
    ensure_schema(broll_config.get_db_path())
    # Bins (broll/web app/bins.py, 2026-12-07): bins.db, a third ledger in the
    # data root, best effort for the client-folder reason further down. A checkout
    # older than the feature has no module and mounts exactly as before; the
    # first request creates the file anyway (bins.get_bins_db).
    try:
        from app import bins as broll_bins  # type: ignore[import-not-found]
    except ImportError:
        broll_bins = None
    if broll_bins is not None:
        broll_bins.ensure_schema_best_effort()
    # Client folders (docs/CLIENT_FOLDERS.md, 2026-08-18) keep their own
    # database beside broll.db. Best-effort import: a b-roll tree from before
    # the feature has no such module and must still mount exactly as before.
    try:
        from app import client_folders  # type: ignore[import-not-found]
    except ImportError:
        return
    # BEST EFFORT (broll-5's hand-off, 2026-09-11b). This is a BOOT path, and
    # the caller marks the whole /broll mount DEGRADED on an exception - nav
    # link hidden, home page saying every request will fail - which since
    # broll-2's request-path guard is simply false: the archive serves every
    # search fine without a client-folder ledger. A ledger locked for the
    # seconds the container starts is a real possibility now that the
    # migration takes BEGIN IMMEDIATE. `getattr` because BROLL_WEB_SRC can
    # point at a checkout older than that change; the fallback is what the
    # mount did before.
    getattr(client_folders, "ensure_schema_best_effort",
            client_folders.ensure_schema)()
