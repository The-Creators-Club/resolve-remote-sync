"""The Settings window -- everything the reduced tray menu no longer shows
(2026-08-27, the tray-menu-reduction pass; see tray.py's module docstring
and _build_menu's for what stayed).

Split into two layers on purpose, the same split popup.py's dialogs don't
need but this one does because it has to be UNIT TESTABLE without a display:

    build_settings_model(snap, app) -> list[Section]
        Pure. Turns a tray snapshot (tray._tray_snapshot's dict) into a list
        of Section objects -- headers, disabled Lines, and Buttons whose
        `on_click` is a bound, zero-arg callable. No tkinter import, no I/O
        beyond what `snap`/`app` already carry. Tests exercise this directly.

    show_settings(app) -> None
        Renders that model as a scrollable Tk window in the same "signature
        red CLI style" every dialog in this package uses (theme.py), and
        refreshes it from a fresh snapshot every ~2s. This half is what
        actually opens tkinter and is expected to be exercised only by a
        human or an end-to-end test with a real display.

Every button follows ONE rule, uniformly, because two Tk roots alive at once
is the sibling-Tk-root hazard AUDIT_2 CORE-M3/H8 describes (see
copy_diagnostics's docstring in app.py): a click closes THIS window,
releases its hold on `_popup_active_lock`, and only THEN spawns the actual
action on a worker thread via tray._spawn -- exactly the pattern
_confirm_remove_project already uses for a dialog opened from the tray menu.
This is deliberately uniform rather than case-by-case (a "Sync now" click
does not strictly need to close the window) because it is the one rule that
can never be wrong: every action here either opens no window at all (safe
either way) or opens one of the themed dialogs (unsafe with this window still
up), and treating all of them the same way is simpler than auditing each one
every time a new button is added here.
"""

from __future__ import annotations

import logging
import platform
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, TYPE_CHECKING

from . import braw_tools
from . import config as config_mod
from . import machine as machine_mod
from . import root_guard as root_guard_mod
from . import site as site_mod
from . import telemetry_policy
from . import tray as tray_mod
from . import ui_copy
from . import upgrade as upgrade_mod
from . import ytdl_cookies

if TYPE_CHECKING:
    from .app import CompanionApp

log = logging.getLogger("ccsync.settings")


@dataclass
class Line:
    """A disabled, informational row. `style` picks the colour in the Tk
    renderer: "normal" (TEXT), "muted" (MUTED), "warning" (RED)."""

    text: str
    style: str = "normal"


@dataclass
class Button:
    """A clickable row. `on_click` is already bound to `app` (and to
    whatever snapshot-derived arguments it needs) -- callers never pass
    `app` again at click time."""

    label: str
    on_click: Callable[[], None]


@dataclass
class Section:
    title: str
    items: list  # list[Line | Button]


# -- SYNC-118: an advisory has a RANK ---------------------------------------
#
# Every `_*_line` producer used to be appended with style="warning", in source
# order, so a machine having a bad week showed a dozen equally loud red lines
# with the one sentence that matters at the bottom, next to "Recoverable files
# in .ccsync-trash: 12 GB", which is not a problem at all. The severity here is
# a property of the PRODUCER, not of the text: only the producer knows whether
# its sentence means "nothing is syncing" or "here is a number".
BLOCKING = "blocking"
WARNING = "warning"
INFO = "info"
_SEVERITY_ORDER = (BLOCKING, WARNING, INFO)
# The three colours the renderer has. Red is reserved for the tier that means
# work is not reaching the server.
_SEVERITY_STYLE = {BLOCKING: "warning", WARNING: "normal", INFO: "muted"}
# How many advisories are drawn before the rest go behind [ SHOW ALL ].
_ADVISORY_CAP = 6

# Toggled by [ SHOW ALL ] / [ SHOW FEWER ]. Module level rather than an
# attribute of the window because build_settings_model is pure and the window
# rebuilds it from a fresh snapshot every two seconds -- a flag on the widget
# tree would be forgotten twice a second.
_show_all_advisories = {"on": False}


def advisories_shown_in_full() -> bool:
    return bool(_show_all_advisories["on"])


def action_show_all_advisories(app: "CompanionApp", show: bool) -> None:
    """[ SHOW ALL ] / [ SHOW FEWER ] (SYNC-118).

    Reopens the window: every button here closes it first (see the module
    docstring's one rule), and a toggle that left the editor looking at a
    closed window would be a button that appears to do nothing."""
    _show_all_advisories["on"] = bool(show)
    show_settings(app)


def collapse_advisories(entries: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Identical sentences become one with a count (SYNC-118).

    Two producers can legitimately say the same thing (the blocked summary
    repeats a lane line often enough that _BLOCKED_REASONS_WITH_THEIR_OWN_LINE
    exists), and the same sentence twice reads as two problems. The highest
    severity wins: a sentence that blocks sync does not become advisory
    because something quieter said it too."""
    order: list[str] = []
    seen: dict[str, list] = {}
    for severity, text in entries:
        if not text:
            continue
        if text not in seen:
            order.append(text)
            seen[text] = [severity, 0]
        seen[text][1] += 1
        if _SEVERITY_ORDER.index(severity) < _SEVERITY_ORDER.index(seen[text][0]):
            seen[text][0] = severity
    out: list[tuple[str, str]] = []
    for text in order:
        severity, count = seen[text]
        out.append((severity, text if count < 2 else f"{text} (x{count})"))
    return out


def rank_advisories(entries: list[tuple[str, str]], show_all: bool = False):
    """(lines, hidden) -- ranked, collapsed and capped (SYNC-118).

    Stable within a tier: the source order of the producers is itself an
    ordering somebody chose (the blocked summary is deliberately last), and
    re-sorting inside a tier would lose it."""
    collapsed = collapse_advisories(entries)
    ranked = [e for severity in _SEVERITY_ORDER for e in collapsed if e[0] == severity]
    hidden = 0
    if not show_all and len(ranked) > _ADVISORY_CAP:
        hidden = len(ranked) - _ADVISORY_CAP
        ranked = ranked[:_ADVISORY_CAP]
    return ([Line(text, style=_SEVERITY_STYLE.get(severity, "normal"))
             for severity, text in ranked], hidden)


def _lane_advisories(guard: dict, skip_blocked: bool = False) -> list[tuple[str, str]]:
    """Every `_*_line` producer, tagged (SYNC-118).

    BLOCKING is the strict test "nothing, or one whole lane, is reaching the
    server while this is true". A rejected credential is blocking because the
    machine is dark on the fleet grid; a clock skew is, because lane B
    transfers nothing; recoverable trash never is.

    `skip_blocked` drops the blocked SUMMARY when the caller has already
    rendered that same sentence with a button under it (APP-9's licence
    line) -- the same reason _BLOCKED_REASONS_WITH_THEIR_OWN_LINE exists."""
    producers = (
        (BLOCKING, tray_mod._halt_line),
        (BLOCKING, tray_mod._breaker_line),
        # comp-sync-1 (2026-09-11): BLOCKING, because the thing it warns
        # about is a latch that will be gone at the next start -- i.e. a
        # machine that quietly resumes doing what a safety latch stopped.
        (BLOCKING, tray_mod._persist_failed_line),
        (WARNING, tray_mod._skipped_exists_line),
        (WARNING, tray_mod._future_dated_line),
        (BLOCKING, tray_mod._unfiltered_line),
        (WARNING, tray_mod._conflicts_line),
        # comp-sync-4 (2026-09-11): beside the other lane C advisory, which
        # is where a shared folder and a renamed project folder belong.
        # WARNING, not BLOCKING: syncing continues in both cases, and what
        # the editor has lost is a shared library or a set of Resolve links.
        (WARNING, tray_mod._shared_folders_line),
        (WARNING, tray_mod._repath_line),
        (BLOCKING, tray_mod._reporter_line),
        (BLOCKING, tray_mod._clock_skew_line),
        (INFO, tray_mod._ignored_line),
        (WARNING, tray_mod._crashes_line),
        (WARNING, tray_mod._restarts_line),
        (WARNING, tray_mod._upgrade_line),
        (WARNING, tray_mod._reverted_line),
        (BLOCKING, tray_mod._stalled_line),
        (BLOCKING, tray_mod._disk_line),
        (BLOCKING, tray_mod._blocked_line),
        (INFO, tray_mod._trash_line),
    )
    out: list[tuple[str, str]] = []
    for severity, producer in producers:
        if skip_blocked and producer is tray_mod._blocked_line:
            continue
        try:
            text = producer(guard)
        except Exception:
            # One broken producer must not cost the editor the other fifteen.
            log.exception("settings: the %s advisory failed", getattr(
                producer, "__name__", producer))
            continue
        if text:
            if producer is tray_mod._blocked_line and _blocked_is_informational(guard):
                # ui-comp-windows-2 (2026-09-25): the producer's BLOCKING tier
                # is about the reasons that stop work. "No projects are
                # ticked" is a fact, not a fault (owner rule, 2026-09-11,
                # restated 2026-09-18: never an error or warning on any
                # surface) -- and tagged BLOCKING it was drawn red and pulled
                # HELP to the top of a brand-new computer's Settings. The
                # tray already treats it this way (live-5).
                severity = INFO
            out.append((severity, text))
    return out


def _blocked_is_informational(guard: dict) -> bool:
    blocked = (guard or {}).get("blocked") or {}
    if not isinstance(blocked, dict):
        return False
    reason = str(blocked.get("reason") or "").strip()
    return reason in getattr(tray_mod, "_BLOCKED_INFORMATIONAL", frozenset())


def _licence_advisory(guard: dict) -> str:
    """The licence-refused sentence with the wizard instruction removed
    (APP-9, sweep 2026-09-03).

    eula.acceptance_problem() ends all three of its sentences with "Re-run the
    CCSync setup wizard to read and accept it" -- the largest action available
    -- while this window can accept it in one click. The log keeps the
    original wording; the editor is given the button instead."""
    blocked = (guard or {}).get("blocked") or {}
    if not isinstance(blocked, dict) or blocked.get("reason") != "licence_pending":
        return ""
    detail = str(blocked.get("detail") or "").strip()
    if not detail:
        return ""
    # ui-comp-windows-7 (2026-09-25): the sentence is now "... Open Tray >
    # Settings > READ AND ACCEPT THE LICENCE." (comp-app-3), and this line is
    # drawn directly above that button, inside that window - so the route is
    # the part to drop. The "setup wizard" filter stays for a record written
    # by an older build's wording.
    kept = [s for s in detail.split(". ")
            if "setup wizard" not in s.lower()
            and not s.strip().startswith("Open ")]
    sentence = ". ".join(p.strip().rstrip(".") for p in kept if p.strip())
    return f"⚠ {sentence}. Nothing syncs until it is accepted." if sentence else ""


# The Settings row that clears a local stop (ui-comp-windows-6). The same
# words as tray.halt_release_label, in the window's capitals; ui_copy's route
# to it is checked against this file by test_tray_copy_names_real_menu_items.
CLEAR_SYNC_STOP_LABEL = "CLEAR THE SYNC STOP ON THIS COMPUTER"


# The jump strip's padding and the gap between its buttons (px), shared by the
# window and _flow_rows so the arithmetic is the layout's own.
_STRIP_PADX = 18
_STRIP_GAP = 8


def _flow_rows(widths: list, available: int, gap: int = _STRIP_GAP) -> list:
    """Row index per button for a left-to-right strip that wraps at
    `available` px (ui-comp-windows-4). A button wider than the whole strip
    still gets a row of its own rather than none."""
    rows: list = []
    row = 0
    used = 0
    for width in widths:
        need = int(width or 0) + gap
        if used and used + need > max(1, int(available)):
            row += 1
            used = 0
        rows.append(row)
        used += need
    return rows


def _line_wrap_px(canvas_width: int) -> int:
    """A Line's wraplength for a canvas this wide (ui-comp-windows-4): the
    body frame's padding on both sides plus a small margin. 660 until the
    canvas has a real width, which is what the 720 px default gives anyway."""
    try:
        width = int(canvas_width)
    except (TypeError, ValueError):
        width = 0
    if width <= 1:
        return 660
    return max(240, width - 2 * _STRIP_PADX - 7)


def _drive_owed_line(owed: str, root_state=None) -> str:
    """The CR-92 "work still owed" line, in the words the tray line, the
    balloon and the reminder use for the SAME drive state (ui-comp-windows-5,
    2026-09-25).

    `root_unfinished` is set whenever the tree is gone, and that covers a
    drive that is plugged in and not answering (SYNC-120) or mounted at the
    wrong place (SYNC-105), not only a pulled one. "Plug it back in" sent the
    editor to a cable that was fine, and on a misplaced mount it reproduces
    the fault."""
    drive = site_mod.drive_phrase(capitalised=True)
    state = str(root_state or "")
    if state == root_guard_mod.ROOT_NOT_ANSWERING:
        return (f"{drive} is not answering with {owed} still to go - reconnect "
                f"it or restart this computer to finish syncing")
    if state == root_guard_mod.ROOT_MISPLACED:
        return (f"{drive} is mounted at the wrong place with {owed} still to go "
                f"- eject it, delete the leftover empty folder, then plug it "
                f"back in")
    return (f"{drive} was disconnected with {owed} still to go - plug it back "
            f"in to finish syncing")


def action_accept_licence(app: "CompanionApp") -> None:
    """[ READ AND ACCEPT THE LICENCE ] (APP-9). app.open_licence_dialog is
    the newer entry point; the tray action is what shipped before it."""
    opener = getattr(app, "open_licence_dialog", None)
    if callable(opener):
        tray_mod._spawn(app, "Accept the licence agreement", opener)
        return
    tray_mod.action_accept_licence(app)


def _credential_refused(guard: dict) -> bool:
    """The dashboard is rejecting this computer's sign-in (APP-8).

    identity.valid() is a purely LOCAL check, so a token the server has
    revoked still reads as signed in and the window offered [ SIGN OUT ] and
    nothing else. The reporter's own last status is the only thing on this
    machine that knows better."""
    health = (guard or {}).get("reporter") or {}
    if not isinstance(health, dict):
        return False
    try:
        streak = int(health.get("consecutive_failures") or 0)
    except (TypeError, ValueError):
        return False
    if streak < tray_mod.REPORTER_FAILURE_STREAK:
        return False
    return str(health.get("last_status") or "") in ("HTTP 401", "HTTP 403")


def action_sign_in_again(app: "CompanionApp") -> None:
    """[ SIGN IN AGAIN ] (APP-8). app.sign_in_again() when the app carries it,
    otherwise the sign-in dialog, which already overwrites the identity."""
    again = getattr(app, "sign_in_again", None)
    if callable(again):
        tray_mod._spawn(app, "Sign in again", again)
        return
    tray_mod.action_sign_in(app)


def action_restart(app: "CompanionApp") -> None:
    """[ RESTART CCSYNC NOW ] (APP-13). The tray's own restart action when it
    exists, so the menu and this window are the same code path."""
    restart = getattr(tray_mod, "action_restart", None)
    if callable(restart):
        restart(app)
        return
    action_restart_now(app)


def _role_label(role: str) -> str:
    return "WIRED TO THE SERVER" if role == "base" else "REMOTE EDITOR"


def _mode_needs_restart(app: "CompanionApp") -> bool:
    """True once config.toml's `mode` on disk differs from the value THIS
    process started with -- the role switch writes the file but never
    mutates the live config (a live mutation would change `mode` while
    leaving every OTHER MODE_PROFILES-derived default, like
    lane_b_enabled, stale -- see config.py's MODE_PROFILES and
    app.py's __init__). A restart re-runs load_config() and picks up
    everything at once."""
    try:
        on_disk = config_mod.load_config(config_mod.CONFIG_PATH).get("mode", "editor")
        current = app.config.get("mode", "editor")
        return str(on_disk).strip().lower() != str(current).strip().lower()
    except Exception:
        log.exception("settings: could not check whether mode needs a restart")
        return False


def action_set_role(app: "CompanionApp", role: str) -> None:
    """Write config.toml's `mode` -- the COMPUTER's role since 2026-08-27
    (see app.effective_mode()'s docstring, MULTI_BASE_RIG_PLAN.md WP0/WP1).

    Switching TO "editor" (REMOTE EDITOR) is the dangerous direction on a
    machine whose local_root really is the live NAS share (the actual base
    rig): lane B would start a deleting `rclone sync` DOWNWARD onto it the
    moment a pass ran (AUDIT_2 CORE-C1) -- the one direction here that can
    destroy footage stored nowhere else. It is gated behind the same
    typed-word confirmation the project-removal gate uses (expected word
    "REMOTE"), which is why this function -- unlike every other Settings
    action -- takes the popup lock itself: it is called from a worker
    thread AFTER the Settings window has already closed and released its
    own hold on the lock (see the module docstring's "one rule").

    Switching TO "base" (WIRED TO THE SERVER) destroys nothing, but it is
    the one click in the companion that turns ALL syncing off for good on a
    machine that needs it, and it used to have no dialog at all (UX-2,
    resilience sweep 2026-08-28): an editor who clicked it out of curiosity
    because their desk is in the office got a toast saying the role changed
    and, from the next start, three dead lanes and a dashboard that could
    not tick a project for them. Plain yes/no rather than the typed-word
    gate: the consequence is "nothing syncs", not "footage is deleted".
    """
    role = "base" if str(role).strip().lower() == "base" else "editor"
    if role == "base":
        from . import popup

        lock = getattr(app, "_popup_active_lock", None)
        if lock is not None and not lock.acquire(blocking=False):
            tray_mod._notify(app, "Another CCSync window is already open. Close it first.")
            return
        try:
            body = (
                "Set this computer to WIRED TO THE SERVER? A wired computer "
                "works straight off the server share, so CCSync will sync "
                "NOTHING to it: no upload, no proxy download, no folder "
                "sync. Your admin will not be able to tick projects "
                "for it either. If this laptop keeps its own copy of the "
                "projects, this is not the setting you want."
            )
            confirmed = popup.confirm_dialog(
                site_mod.notify_title("switch to WIRED TO THE SERVER"), body,
                ok_label="WIRED TO THE SERVER",
            )
        finally:
            if lock is not None:
                lock.release()
        if not confirmed:
            return
    if role == "editor":
        lock = getattr(app, "_popup_active_lock", None)
        if lock is not None and not lock.acquire(blocking=False):
            tray_mod._notify(app, "Another CCSync window is already open. Close it first.")
            return
        try:
            body = (
                "Switch this computer to REMOTE EDITOR?\n\n"
                "A REMOTE EDITOR computer syncs projects DOWN to its own "
                "drive. If this computer's synced folder is actually the "
                "live server share, switching will start "
                "DELETING files from it the moment a proxy download runs, "
                "because proxy download syncs the server DOWN onto "
                "whatever this computer calls its own copy.\n\n"
                "If you are not sure this computer has its own separate "
                "copy of the project tree, do not do this.\n\n"
                'Type "REMOTE" to confirm:'
            )
            confirmed = tray_mod._ask_typed_confirmation_locked(
                app, site_mod.notify_title("switch to REMOTE EDITOR"), body, "REMOTE",
            )
        finally:
            if lock is not None:
                lock.release()
        if not confirmed:
            return
    try:
        # False, not an exception, when the line was written but load_config
        # cannot read it back (APP-11, 2026-08-28) -- the shape that made this
        # button silently do nothing forever on a config.toml with a
        # hand-added [table].
        saved = config_mod.set_value(config_mod.CONFIG_PATH, "mode", role)
    except Exception:
        log.exception("settings: could not write mode=%s to config.toml", role)
        tray_mod._notify(app, "Couldn't save that -- see the log.")
        return
    if not saved:
        tray_mod._notify(app, "Couldn't save that -- see the log.")
        return
    tray_mod._notify(
        app, f"This computer is now set to {_role_label(role)}. Takes effect "
             "the next time CCSync starts -- open Settings to restart now.")


def action_restart_now(app: "CompanionApp") -> None:
    """The same relaunch apply_upgrade uses after an install
    (upgrade.restart_self), without the download/swap -- the general
    "reload config.toml by starting over" path this app already has."""
    def _do() -> None:
        blocker = getattr(app, "_standing_down_would_kill_work", lambda: "")()
        if blocker:
            tray_mod._notify(
                app, "Can't restart while a CCSync window is open or media is "
                     "being copied in. Try again once it's done.")
            return
        try:
            upgrade_mod.restart_self(request_shutdown=app.shutdown)
        except Exception:
            log.exception("settings: restart_self failed")
    tray_mod._spawn(app, "Restart CCSync", _do)


def action_repair_p_mapping(app: "CompanionApp") -> None:
    """[ REPAIR P: NOW ] (UX-15, resilience sweep 2026-08-28).

    The broken-mapping toast has always described this repair and never
    offered it. app.repair_p_mapping keeps UX-6's ownership check, so a P:
    somebody else created is refused with what it points at, not replaced.
    """
    def _do() -> None:
        try:
            ok, message = app.repair_p_mapping()
        except Exception:
            log.exception("settings: repair of the media drive mapping failed")
            tray_mod._notify(app, "CCSync could not repair the drive mapping. "
                                  f"{ui_copy.DIAGNOSTICS}.")
            return
        tray_mod._notify(app, message)
        if ok:
            log.info("settings: media drive mapping repaired")
    tray_mod._spawn(app, "Repair drive mapping", _do)


def machine_id_unreadable() -> bool:
    """Is this computer's id file there and unreadable? (comp-app-8's owed
    half, hand-off wave 2026-09-11b.)

    Wrapped rather than called inline so the model builder cannot be given a
    raising accessor by a future change: this runs on the window's 2 s
    refresh timer, and one exception here costs the editor the whole
    Settings window."""
    try:
        return bool(machine_mod.machine_id_unreadable())
    except Exception:  # noqa: BLE001
        log.exception("settings: could not check this computer's id file")
        return False


def action_repair_machine_id(app: "CompanionApp") -> None:
    """[ GIVE THIS COMPUTER A NEW ID ] - the exit from comp-app-5's dead end.

    comp-app-5 stopped the companion re-minting over a machine.json it could
    not read, which was right (a second id reads as a second computer on the
    dashboard and the first is gone for good), and left no way back: the
    machine reported no id for ever and the loss only showed when somebody
    renamed that computer. comp-app-8 added the accessor, the repair and the
    one-per-process advisory; this is the place a HUMAN presses, deliberately
    - never the toast, because the id in the unreadable bytes may still be
    recoverable by hand and a one-click identity change is not a decision to
    take from a notification. machine.remint() keeps those bytes beside the
    new file and refuses a file it CAN read."""
    def _do() -> None:
        try:
            from . import popup as popup_mod

            ok = popup_mod.confirm_dialog(
                site_mod.notify_title("this computer's id"),
                "CCSync cannot read this computer's id file, so the server "
                "cannot recognise this computer again if you rename it.\n\n"
                "CCSync will save a new id and keep the unreadable file "
                "beside it, so nothing in it is lost. Your syncing and your "
                "sign-in are not affected.\n\n"
                "If your admin is still looking at the old file, wait for "
                "them before doing this.",
                ok_label="GIVE IT A NEW ID")
            if not ok:
                return
            minted = machine_mod.remint()
        except Exception:
            log.exception("settings: could not repair this computer's id file")
            tray_mod._notify(app, "CCSync could not repair this computer's id "
                                  f"file. {ui_copy.DIAGNOSTICS}.")
            return
        if minted:
            log.info("settings: this computer's id file was repaired by hand")
            tray_mod._notify(app, "This computer has a new id. It is reported "
                                  "from the next check in.")
        else:
            # Two ways to get here and both are "nothing changed": the file
            # became readable between the advisory and the click (remint
            # answers the id it already has), or the new one could not be
            # written. Neither is a failure the editor can act on beyond the
            # log, and neither may render as "done".
            tray_mod._notify(app, "CCSync did not change this computer's id. "
                                  f"{ui_copy.DIAGNOSTICS}.")
    tray_mod._spawn(app, "Repair this computer id", _do)


def _help_url(app: "CompanionApp", anchor: str = "") -> str:
    """Where HOW CC SYNC WORKS goes, or "" when nowhere.

    ui_copy.help_url is the one place the route is spelled (wave 4). The
    fallback exists because this window and that constant land in the same
    wave: a build whose ui_copy half is older still gets the button rather
    than losing the section."""
    url = ""
    builder = getattr(ui_copy, "help_url", None)
    if callable(builder):
        try:
            url = str(builder(getattr(app, "config", {}) or {}) or "")
        except Exception:
            log.exception("settings: could not build the help URL")
            url = ""
    if not url:
        base = str((getattr(app, "config", {}) or {}).get("dashboard_url", "")).strip()
        if not base:
            return ""
        url = base.rstrip("/") + str(getattr(ui_copy, "HELP_URL_PATH", "/help"))
    return url + anchor if url else ""


def action_open_help(app: "CompanionApp", anchor: str = "") -> None:
    """Open the help page in the default browser.

    Its own opener rather than tray's dashboard one: webbrowser.open()
    returns False with nothing logged when no browser could be launched
    (tray._open_dashboard's history), and the sentence an editor needs then
    names the help page, not the dashboard."""
    def _do() -> None:
        url = _help_url(app, anchor)
        if not url:
            tray_mod._notify(app, "This computer does not know where your "
                                  "dashboard is, so it cannot open the help page.")
            return
        log.info("settings: opening help at %s", url)
        launched = False
        try:
            import webbrowser

            launched = bool(webbrowser.open(url))
        except Exception:
            log.exception("settings: could not open %s", url)
        if not launched:
            log.warning("settings: no browser could be launched for %s", url)
            tray_mod._notify(app, f"Couldn't open a browser. The help page is at {url}")
    tray_mod._spawn(app, "Open the help page", _do)


def _rehearsal_mode() -> bool:
    """`fixer_dry_run` (RES-15). Read through fixer so the window and the
    thing it describes answer from the same cached value; never raises."""
    try:
        from . import fixer as fixer_mod

        return bool(fixer_mod.dry_run_default())
    except Exception:
        log.exception("settings: could not tell whether FIX ALL is rehearsing")
        return False


def action_turn_rehearsal_off(app: "CompanionApp") -> None:
    """[ TURN REHEARSAL OFF ] (RES-15). The key is cached once per process
    (fixer.dry_run_default), so the cache is dropped here as well as the
    line being written - otherwise the button would appear to do nothing
    until the next start, which is the shape APP-11 was."""
    def _do() -> None:
        try:
            saved = config_mod.set_value(config_mod.CONFIG_PATH, "fixer_dry_run", False)
        except Exception:
            log.exception("settings: could not turn fixer_dry_run off")
            tray_mod._notify(app, "Couldn't save that - see the log.")
            return
        if not saved:
            tray_mod._notify(app, "Couldn't save that - see the log.")
            return
        try:
            from . import fixer as fixer_mod

            fixer_mod.reset_dry_run_cache()
        except Exception:
            log.exception("settings: could not clear the rehearsal cache")
        tray_mod._notify(app, "FIX ALL will copy files in again.")
    tray_mod._spawn(app, "Turn rehearsal off", _do)


def _needs_p_repair(snap: dict, app: "CompanionApp", guard: dict) -> bool:
    """Whether to offer [ REPAIR P: NOW ] (UX-15).

    Two independent signals, because either alone misses a real case: the
    CACHED classification of the drive (the tray's own read, never a probe),
    and Resolve telling us it cannot resolve a canonical path this poll.
    """
    try:
        if not app.p_repair_available():
            return False
    except Exception:
        log.exception("settings: could not tell whether the drive can be repaired")
        return False
    if snap.get("p_mode") in ("other", "none"):
        return True
    try:
        return int(((guard or {}).get("resolve_health") or {}).get("bad_prefix") or 0) > 0
    except (TypeError, ValueError):
        return False


def action_put_project_back(app: "CompanionApp", subpath: str = "") -> None:
    """UX-3 (resilience sweep 2026-08-28): move a project folder the editor
    renamed or dragged back to where CCSync expects it.

    A click, never automatic: the folder in the wrong place is the one they
    have been working in. The move itself is `repath._move_dir`, which
    refuses when the target already exists and deletes nothing."""
    def _do() -> None:
        try:
            message = app.put_project_dir_back(subpath)
        except Exception:
            log.exception("settings: put_project_dir_back failed")
            message = "CCSync could not move that folder back. See the log."
        tray_mod._notify(app, message)
    tray_mod._spawn(app, "Put the project folder back", _do)


def action_remove_grading_frames(app: "CompanionApp") -> None:
    """[ REMOVE GRADING FRAMES ] (docs/GRADING_FRAMES.md 3.5, 2026-11-22): every hollow copy on
    this computer, through hollow.remove_hollow, so a copy whose three signs do not all agree is
    kept and the balloon says why. Hollow copies cost almost no disk and never expire by
    themselves (D6); this is how an editor puts the proxies back."""
    def _do() -> None:
        try:
            message = app.remove_grading_frames()
        except Exception:
            log.exception("settings: remove_grading_frames failed")
            message = "CCSync could not remove the grading frames. See the log."
        tray_mod._notify(app, message)
    tray_mod._spawn(app, "Remove grading frames", _do)


def _grading_frames_items(app: "CompanionApp") -> list:
    """`Grading frames: N clips`, and while there are any, the render sentence (doc section 4,
    "Render") and the remove button."""
    count_fn = getattr(app, "grading_frames_count", None)
    if count_fn is None:
        return []
    from . import grading_frames  # noqa: PLC0415

    count = int(count_fn() or 0)
    head, render = grading_frames.settings_lines(count)
    items: list = [Line(head)]
    if count:
        items.append(Line(f"  {render}", style="muted"))
        items.append(Button("REMOVE GRADING FRAMES", lambda: action_remove_grading_frames(app)))
    return items


def action_clear_ingest_staging(app: "CompanionApp") -> None:
    """MEDIA-3: delete every finished ingest staging folder now.

    The answer to a space refusal that names a dot-folder inside the archive
    the editor has no other way to see. Only FINISHED batches: a running
    batch's staging, and a drop that has been staged but not run, are never
    candidates."""
    def _do() -> None:
        try:
            message = app.clear_finished_ingest_staging()
        except Exception:
            log.exception("settings: clear_finished_ingest_staging failed")
            message = "CCSync could not clear the staging folders. See the log."
        tray_mod._notify(app, message)
    tray_mod._spawn(app, "Clear finished staging", _do)


def _epoch(value) -> float:
    """Seconds since the epoch from an epoch number or an ISO timestamp, or
    0.0 when the value is neither. Never raises: a timestamp CCSync cannot
    read must cost the phrase, not the section."""
    if value in (None, ""):
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        from datetime import datetime, timezone

        text = str(value).strip().replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except Exception:
        return 0.0


def age_phrase(value, now: float = 0.0) -> str:
    """"4 min ago" / "2 h ago" / "just now", or "" for a time we cannot
    read. Used for last_scan_at (RES-5) and a job's start (CMEDIA-2)."""
    stamp = _epoch(value)
    if not stamp:
        return ""
    seconds = max(0.0, (now or time.time()) - stamp)
    if seconds < 90:
        return "just now"
    if seconds < 5400:
        return f"{int(seconds // 60)} min ago"
    if seconds < 172800:
        return f"{int(seconds // 3600)} h ago"
    return f"{int(seconds // 86400)} days ago"


_LANE_WORDS = {
    "idle": "up to date",
    "syncing": "syncing now",
    "queued": "waiting its turn",
    "paused": "paused",
    "error": "there is a problem",
    "off": "not synced to this computer",
    "skipped": "not synced to this computer",
}
# One vocabulary (sweep 2026-09-03 section 4, built 2026-09-04): the three
# transports are "upload" / "proxy download" / "folder sync" everywhere an
# editor reads them, and the word "lane" is in no visible string. The words
# come from ui_copy.LANE_WORDS, which is what the dashboard's own API speaks.
_LANE_TITLES = (("A", ui_copy.lane_words("A")),
                ("B", ui_copy.lane_words("B")),
                ("C", ui_copy.lane_words("C")))
# The section header these three live under. A constant because the jump
# strip (APP-17), the tests and four comments all name it.
SYNCING_SECTION = "SYNCING"


def _lane_words(state) -> str:
    key = str(state or "").strip().lower()
    return _LANE_WORDS.get(key, key or "not known")


# -- SYNC-117: the reminder can be turned off, for this episode only --------
#
# The only way out of a balloon every 30 minutes was the drive coming back or
# drive_reminder_minutes in a TOML file a frozen-exe editor has no reason to
# know exists. Neither button is a persistent opt-out: the warning LINE
# stays, the record stays, and the drive coming back clears both.
_SNOOZE_MINUTES = 120


def _drive_reminder(app: "CompanionApp"):
    """The running DriveReminder, or None. Private attribute on the app
    (app.py builds it in __init__); the public name is tried first so a
    later rename costs nothing here."""
    return getattr(app, "drive_reminder", None) or getattr(app, "_drive_reminder", None)


def _drive_reminder_items(app: "CompanionApp") -> list:
    """[ REMIND ME LATER ] / [ STOP REMINDING ME ABOUT THIS DRIVE ], while an
    episode is open."""
    reminder = _drive_reminder(app)
    try:
        if reminder is None or not reminder.active:
            return []
        muted = bool(getattr(reminder, "reminders_muted", False))
    except Exception:
        log.exception("settings: could not read the drive reminder")
        return []
    if muted:
        return [Line("Reminders about this drive are off until it is plugged "
                     "back in.", style="muted")]
    if not hasattr(reminder, "mute_episode"):
        return []
    return [
        Button("REMIND ME LATER",
               lambda: action_mute_drive_reminder(app, _SNOOZE_MINUTES)),
        Button("STOP REMINDING ME ABOUT THIS DRIVE",
               lambda: action_mute_drive_reminder(app, 0)),
    ]


def action_mute_drive_reminder(app: "CompanionApp", minutes: float) -> None:
    """Silence the reminder balloons without touching what is owed."""
    def _do() -> None:
        reminder = _drive_reminder(app)
        try:
            muted = bool(reminder is not None and reminder.mute_episode(minutes))
        except Exception:
            log.exception("settings: could not mute the drive reminder")
            tray_mod._notify(app, f"CCSync could not do that. {ui_copy.DIAGNOSTICS}.")
            return
        if not muted:
            # Nothing to mute must not render as "muted": the drive came
            # back between the render and the click.
            tray_mod._notify(app, "There is nothing to remind you about now.")
            return
        if minutes:
            tray_mod._notify(
                app, f"CCSync will remind you about this drive again in "
                     f"{ui_copy.count(int(minutes), 'minute')}.")
        else:
            tray_mod._notify(
                app, "CCSync will stop reminding you about this drive. Your "
                     "unfinished syncing is still waiting for it, and Settings "
                     "still says so.")
    tray_mod._spawn(app, "Mute the drive reminder", _do)


def _projects_section(app: "CompanionApp") -> list:
    """PROJECTS ON THIS COMPUTER (SYNC-107, sweep 2026-09-03).

    The only enumeration of this machine's plan used to be the stack of
    REMOVE buttons in ADVANCED, which is also the sole place the words
    "upload only" appeared to an editor: inside the label of the button that
    deletes the project. Consumed through getattr because the sequencer
    grew project_status() in the same wave; an app without it renders no
    section at all rather than an empty one."""
    sequencer = getattr(app, "sequencer", None)
    reader = getattr(sequencer, "project_status", None)
    if not callable(reader):
        return []
    try:
        projects = list(reader() or [])
    except Exception:
        log.exception("settings: could not read this computer's project list")
        return []
    if not projects:
        return [Line("No projects are ticked for this computer yet: tick them on "
                     "the dashboard")]
    items: list = []
    for project in projects:
        if not isinstance(project, dict):
            continue
        slug = str(project.get("slug") or "").strip() or "a project"
        mode = "upload only (no proxy download)" \
            if str(project.get("mode") or "").strip().lower() == "upload_only" \
            else "full sync"
        state = str(project.get("state") or "").strip()
        head = f"{slug} - {mode}"
        if state:
            head += f": {_lane_words(state)}"
        items.append(Line(head))
        lanes = project.get("lanes") or {}
        if isinstance(lanes, dict):
            parts = [f"{title} {_lane_words(lanes[key])}"
                     for key, title in _LANE_TITLES if lanes.get(key)]
            if parts:
                items.append(Line("  " + ", ".join(parts), style="muted"))
        detail = str(project.get("detail") or "").strip()
        if detail:
            items.append(Line(f"  {detail}", style="muted"))
    return items


def _resolve_section(app: "CompanionApp", guard: dict) -> list:
    """RESOLVE (RES-5, sweep 2026-09-03).

    Every number here was already computed each poll and rendered only into a
    diagnostics bundle nobody opens unprompted: an editor with 40 dead links
    and 12 unattachable proxies had no number anywhere in the UI. `health`
    may be the older shape (counts only), so every key is optional and an
    absent one renders nothing."""
    reader = getattr(app, "resolve_health", None)
    health = None
    if callable(reader):
        try:
            health = reader()
        except Exception:
            log.exception("settings: could not read the Resolve health")
            health = None
    if not isinstance(health, dict):
        health = (guard or {}).get("resolve_health")
    if not isinstance(health, dict) or not health:
        return []

    items: list = []
    connected = health.get("connected")
    if connected is False:
        items.append(Line("Not connected to Resolve right now", style="warning"))
    elif connected is True:
        items.append(Line("Connected to Resolve"))
    try:
        wedged = float(health.get("wedged_seconds") or 0)
    except (TypeError, ValueError):
        wedged = 0.0
    if wedged > 20:
        call = str(health.get("wedged_call") or "a call")
        items.append(Line(
            f"Resolve has not answered {call} for {int(wedged)}s. Nothing is "
            "wrong with your sync; Resolve itself is busy", style="warning"))
    project = health.get("project_open") or health.get("open_project")
    if project:
        items.append(Line(f"Project open: {project}"))
    elif health.get("project_open") is False:
        items.append(Line("No project is open in Resolve"))

    scanned = age_phrase(health.get("last_scan_at"))
    # comp-ui-4 (2026-09-11): {n} is ui_copy.count's real plural ("1 clip" /
    # "4 clips"), so the verb has to agree too -- {is} carries it.
    counts = (
        ("out_of_tree", "{n} {is} stored outside your synced folder, so "
                        "nothing is backing them up"),
        ("missing", "{n} in this project {is} offline"),
        ("bad_prefix", "{n} {point} at a drive letter this computer does "
                       "not have"),
        ("non_canonical_refused", "{n} {was} left alone: their path is "
                                  "not one CCSync may rewrite"),
    )
    offered_scan = False
    for key, template in counts:
        try:
            count = int(health.get(key) or 0)
        except (TypeError, ValueError):
            continue
        # A zero with no scan behind it means "we have not looked", never
        # "nothing is wrong" (resolve_health's own docstring) -- so the
        # counts are shown only alongside a scan time.
        if not count or not scanned:
            continue
        items.append(Line(template.format(
            n=ui_copy.count(count, "clip"),
            **{"is": "is" if count == 1 else "are",
               "was": "was" if count == 1 else "were",
               "point": "points" if count == 1 else "point"}), style="warning"))
        if not offered_scan:
            items.append(Button("SCAN WHOLE PROJECT",
                                lambda: tray_mod.action_scan_whole_project(app)))
            offered_scan = True

    # CR-383 (2026-11-08): projects NOT open here whose clips exist only on
    # this computer. The open one is already counted above, by the watcher.
    unopened_reader = getattr(app, "unopened_out_of_tree", None)
    try:
        unopened = list(unopened_reader() or []) if callable(unopened_reader) else []
    except Exception:
        log.exception("settings: could not read the unopened-projects sweep")
        unopened = []
    for finding in unopened[:3]:
        count = int(getattr(finding, "count", 0) or 0)
        name = str(getattr(finding, "project", "") or "")
        if not count or not name:
            continue
        items.append(Line(
            f"{ui_copy.count(count, 'clip')} in '{name}' {'is' if count == 1 else 'are'} "
            "only on this computer. Open that project in Resolve and press FIX ALL",
            style="warning"))
    if len(unopened) > 3:
        items.append(Line(f"...and {ui_copy.count(len(unopened) - 3, 'more project')}",
                          style="warning"))

    attach = health.get("proxy_attach") or {}
    if isinstance(attach, dict) and (attach.get("attached") or attach.get("failed")
                                     or attach.get("refreshed")):
        line = (f"Proxies attached to clips: {int(attach.get('attached') or 0)}")
        failed = int(attach.get("failed") or 0)
        # CR-283W (comp-resolve-5): a pass that only re-read clips whose file
        # changed under them attached nothing, and this line was either absent
        # or a bare "0" about a pass that did work.
        try:
            refreshed = int(attach.get("refreshed") or 0)
        except (TypeError, ValueError):
            refreshed = 0
        if refreshed:
            line += (f", {ui_copy.count(refreshed, 'clip')} re-read after the "
                     "file changed")
        if failed:
            why = str(attach.get("why") or "").strip()
            line += f", {failed} could not be attached" + (f": {why}" if why else "")
        items.append(Line(line, style="warning" if failed else "normal"))
    # CR-283X (comp-broll-tiers-5): the editor is cutting on a 1080p preview
    # under the original's name and nothing they can see said so.
    owed = health.get("standins_owed") or {}
    if isinstance(owed, dict) and owed.get("count"):
        try:
            count = int(owed.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        if count:
            why = str(owed.get("why") or "").strip()
            items.append(Line(
                f"{ui_copy.count(count, 'clip')} still on the preview copy: the "
                "editing proxy did not arrive"
                + (f" ({why})" if why else "")
                + ". Send them to Resolve again to ask for it.",
                style="warning"))
    gaps = health.get("proxy_gaps") or {}
    if isinstance(gaps, dict):
        for key, phrase in (("low_space", "this disk is low on space"),
                            ("capped", "this computer's proxy limit was reached"),
                            ("truncated", "the list was too long to finish")):
            try:
                count = int(gaps.get(key) or 0)
            except (TypeError, ValueError):
                continue
            if count:
                items.append(Line(f"{count} proxies skipped: {phrase}", style="warning"))
    stills = health.get("stills") or {}
    if isinstance(stills, dict) and stills.get("instruction"):
        items.append(Line(str(stills["instruction"]),
                          style="normal" if stills.get("ok") else "warning"))
    if scanned:
        items.append(Line(f"Checked {scanned}", style="muted"))

    undo = getattr(app, "undo_last_fix_available", None)
    try:
        can_undo = bool(undo()) if callable(undo) else False
    except Exception:
        log.exception("settings: could not tell whether the last fix can be undone")
        can_undo = False
    if can_undo:
        items.append(Button("UNDO LAST FIX", lambda: action_undo_last_fix(app)))
    return items


def action_undo_last_fix(app: "CompanionApp") -> None:
    """[ UNDO LAST FIX ] (RES-5/RES-13). app.undo_last_fix() when the app
    carries it; the ADVANCED button's action is what shipped before it."""
    undo = getattr(app, "undo_last_fix", None)
    if callable(undo):
        tray_mod._spawn(app, "Undo the last fix", undo)
        return
    tray_mod.action_undo_last_relink(app)


def action_stop_current_job(app: "CompanionApp") -> None:
    """[ STOP THIS JOB ] (CMEDIA-2). The same should_stop path an admin's
    cancel uses: the child is killed and the result posted as cancelled, not
    retryable. False means there was nothing to stop, which must not render
    as "stopped"."""
    def _do() -> None:
        stopper = getattr(app, "stop_current_job", None)
        if not callable(stopper):
            tray_mod._notify(app, "This build cannot stop a fleet job.")
            return
        try:
            stopped = stopper()
        except Exception:
            log.exception("settings: could not stop the running fleet job")
            tray_mod._notify(app, f"CCSync could not stop that job. {ui_copy.DIAGNOSTICS}.")
            return
        tray_mod._notify(
            app, "Stopping the fleet job. It goes back to the queue for another "
                 "computer." if stopped else "There is no fleet job running now.")
    tray_mod._spawn(app, "Stop the fleet job", _do)


# -- SYS-8 / UX-11: the fleet-jobs settings are controls, not a TOML file ----
#
# Three per-computer keys (`jobs_enabled`, `jobs_kinds`,
# `jobs_volunteer_minutes`) whose only interface was "remote into that
# machine and edit ~/.ccsync/config.toml". They are written through
# config_mod.set_value, the same one-key line patch the role switch uses, and
# every one of them is read at construction (jobs_runner.JobsRunner.__init__,
# capabilities.snapshot), so every one of them needs a restart to apply -
# which the section says on the line, exactly as the role does.
#
# `cards_agent` is deliberately NOT here: exactly one computer in a fleet may
# run the Timeline Cards agent, and the server is the only party that can see
# all of them (SYS-8 (b)).
_VOLUNTEER_CHOICES = (15, 30, 60, 120)


def _config_on_disk() -> dict:
    """config.toml as it will be read at the next start. Never raises: an
    unreadable file costs the current values, not the window."""
    try:
        return dict(config_mod.load_config(config_mod.CONFIG_PATH) or {})
    except Exception:
        log.exception("settings: could not read config.toml")
        return {}


def _setting_changed(app: "CompanionApp", cfg: dict, key: str, default) -> bool:
    """Whether the value on disk differs from the one THIS process started
    with - the same test _mode_needs_restart makes, for the same reason: a
    write to config.toml never mutates the live config. `cfg` is the file
    read once by the caller: this runs on every render, twice a second."""
    try:
        on_disk = (cfg or {}).get(key, default)
        current = (getattr(app, "config", {}) or {}).get(key, default)
        return str(on_disk).strip().lower() != str(current).strip().lower()
    except Exception:
        log.exception("settings: could not compare %s with the running value", key)
        return False


def action_write_setting(app: "CompanionApp", key: str, value, sentence: str) -> None:
    """Write one config.toml key and say what it will take.

    Reopens the window afterwards (action_show_all_advisories' precedent):
    every button here closes it first, and a checkbox whose window vanishes
    reads as a click that went nowhere."""
    def _do() -> None:
        try:
            saved = config_mod.set_value(config_mod.CONFIG_PATH, key, value)
        except Exception:
            log.exception("settings: could not write %s=%r to config.toml", key, value)
            tray_mod._notify(app, "Couldn't save that - see the log.")
            return
        if not saved:
            # APP-11: a write that cannot be read back is not a save.
            tray_mod._notify(app, "Couldn't save that - see the log.")
            return
        tray_mod._notify(app, sentence)
        show_settings(app)
    tray_mod._spawn(app, f"Save {key}", _do)


# -- BRAW proxies with ffmpeg-braw (braw_tools.py, 2026-12-04) --------------

BRAW_SWITCH_LABEL = "Make BRAW proxies with ffmpeg-braw (experimental)"


def _braw_ffmpeg_items(app: "CompanionApp") -> list:
    """The switch, and one line saying what it does on this computer. Reads
    the generator's cached answer from its last scan rather than running the
    build: this model is redrawn twice a second."""
    cfg = getattr(app, "config", {}) or {}
    on = braw_tools.enabled(cfg)
    items: list = [Button(f"  [{'x' if on else ' '}] {BRAW_SWITCH_LABEL}…",
                          lambda: action_set_braw_ffmpeg(app, not on))]
    generator = getattr(app, "proxy_generator", None)
    if generator is None or not getattr(generator, "generation_enabled", False):
        note = ("This computer does not make proxies, so this changes nothing here."
                if on else
                "Off: BRAW clips go to the Blackmagic Proxy Generator.")
        items.append(Line("  " + note, style="muted"))
        return items
    if not on:
        items.append(Line("  Off: BRAW clips go to the Blackmagic Proxy Generator.",
                          style="muted"))
        return items
    state = generator.braw_state() if hasattr(generator, "braw_state") else {}
    if state.get("usable"):
        items.append(Line("  On: BRAW proxies are made on this computer.", style="muted"))
    elif state.get("why"):
        items.append(Line(f"  On, but it cannot run: {state['why']}. BRAW clips still "
                          "go to the Blackmagic Proxy Generator.", style="warning"))
    else:
        items.append(Line("  On: checked at the next proxy scan.", style="muted"))
    return items


def _apply_braw_switch(app: "CompanionApp", on: bool) -> bool:
    """Write the switch to config.toml AND the running config (the proxy
    generator reads the same dict), then rescan. False if it was not saved."""
    try:
        saved = config_mod.set_value(config_mod.CONFIG_PATH, braw_tools.CONFIG_ENABLED, bool(on))
    except Exception:
        log.exception("settings: could not write %s", braw_tools.CONFIG_ENABLED)
        saved = False
    if not saved:
        tray_mod._notify(app, "Couldn't save that - see the log.")
        return False
    try:
        live = getattr(app, "config", None)
        if isinstance(live, dict):
            live[braw_tools.CONFIG_ENABLED] = bool(on)
    except Exception:
        log.exception("settings: could not apply %s to the running config",
                      braw_tools.CONFIG_ENABLED)
    braw_tools.reset_cache()
    generator = getattr(app, "proxy_generator", None)
    if generator is not None and hasattr(generator, "rescan"):
        try:
            generator.rescan()
        except Exception:
            log.exception("settings: could not ask for a proxy rescan")
    return True


def action_set_braw_ffmpeg(app: "CompanionApp", on: bool) -> None:
    """Tick or untick the ffmpeg-braw switch.

    Ticking it on a computer with no usable build first ASKS whether to
    download and install the experimental build (the owner's brief,
    2026-12-04), and installs it before the switch is saved: a switch that
    is on with nothing to run is a line in red and no proxies. Unticking
    only saves; the installed build stays (a later tick needs no download)."""
    def _do() -> None:
        if not on:
            if _apply_braw_switch(app, False):
                tray_mod._notify(app, "BRAW proxies go back to the Blackmagic Proxy "
                                      "Generator.")
            show_settings(app)
            return
        cfg = getattr(app, "config", {}) or {}
        path = braw_tools.ffmpeg_path(cfg)
        ok, _why = braw_tools.check(path)
        if not ok:
            if str(cfg.get(braw_tools.CONFIG_PATH, "") or "").strip():
                # The editor's own build, named in config.toml: never replaced
                # behind their back by a download.
                tray_mod._notify(app, f"The ffmpeg-braw named in config.toml "
                                      f"cannot be used: {_why}.")
                show_settings(app)
                return
            from . import popup as popup_mod

            lock = getattr(app, "_popup_active_lock", None)
            if lock is not None and not lock.acquire(blocking=False):
                tray_mod._notify(app, "Another CCSync window is already open. "
                                      "Close it first.")
                return
            try:
                asked = popup_mod.confirm_dialog(
                    "INSTALL FFMPEG-BRAW?",
                    "BRAW proxies can be made on this computer with ffmpeg-braw, "
                    "the studio's own FFmpeg build that decodes Blackmagic RAW.\n\n"
                    "It is EXPERIMENTAL: only the cameras listed on its page have "
                    "been tested. Check the first proxies against the originals "
                    "in Resolve.\n\n"
                    f"Download it now (about 29 MB) from {braw_tools.RELEASE_PAGE} "
                    "and install it for CCSync? It needs an NVIDIA graphics card.",
                    ok_label="DOWNLOAD AND INSTALL",
                )
            finally:
                if lock is not None:
                    lock.release()
            if not asked:
                show_settings(app)
                return
            tray_mod._notify(app, "Downloading ffmpeg-braw...")
            ok, message = braw_tools.install()
            if not ok:
                tray_mod._notify(app, f"ffmpeg-braw was not installed. {message}")
                show_settings(app)
                return
        if _apply_braw_switch(app, True):
            tray_mod._notify(app, "BRAW proxies will now be made on this computer "
                                  "with ffmpeg-braw.")
        show_settings(app)
    tray_mod._spawn(app, "ffmpeg-braw", _do)


# -- PRIVACY (LG-1, docs/LEGAL_GAP_FEATURES_PLAN.md 4.1, 2026-09-25) --------
#
# The four reporting switches, in the words docs/legal/TELEMETRY.md uses. The
# wizard's privacy step (onboarding, G8) writes the same four keys.
REPORT_LABELS = {
    telemetry_policy.RESOLVE_PROJECT: "The name of the open Resolve project",
    telemetry_policy.LOCAL_MANIFEST: "The list of media files on this computer",
    telemetry_policy.MEDIA_TREE: "The Resolve bin structure",
    telemetry_policy.INPUT_IDLE: "How long since the keyboard or mouse was used",
}
SITE_OFF_NOTE = "Turned off for everyone by your administrator"
IMPLIED_OFF_NOTE = "Off while the project name is off"


def action_set_report_switch(app: "CompanionApp", name: str, on: bool) -> None:
    """Tick or untick one reporting switch.

    Unlike the jobs settings this takes effect AT ONCE: the running config
    dict is the reporter's own (app.py hands it the same object), so the next
    report is already built without it. config.toml is written as well, so
    it survives a restart. Written first: a switch the file does not hold
    would come back on at the next start, which is the one direction a
    privacy switch must never move by itself."""
    key = telemetry_policy.CONFIG_KEYS.get(name)
    if key is None:
        return
    label = REPORT_LABELS.get(name, name).lower()
    sentence = (f"This computer will report {label} again from its next report."
                if on else
                f"This computer will stop reporting {label}. The dashboard "
                "forgets what it held on the next report. Sync is not affected.")

    def _do() -> None:
        try:
            saved = config_mod.set_value(config_mod.CONFIG_PATH, key, bool(on))
        except Exception:
            log.exception("settings: could not write %s=%r to config.toml", key, on)
            saved = False
        if not saved:
            tray_mod._notify(app, "Couldn't save that - see the log.")
            return
        try:
            live = getattr(app, "config", None)
            if isinstance(live, dict):
                live[key] = bool(on)
        except Exception:
            log.exception("settings: could not apply %s to the running config", key)
        tray_mod._notify(app, sentence)
        show_settings(app)
    tray_mod._spawn(app, f"Save {key}", _do)


def _privacy_controls(app: "CompanionApp") -> list:
    """PRIVACY rows for THIS COMPUTER. Reads the RUNNING config, which the
    action above keeps in step with the file, and the cached site manifest.
    A category the site has switched off is a Line, not a Button: this
    computer cannot switch it back on (telemetry_policy.effective)."""
    cfg = getattr(app, "config", {}) or {}
    local = telemetry_policy.local_switches(cfg)
    try:
        site_off = set(telemetry_policy.site_withheld(site_mod.cached_site()))
    except Exception:
        log.exception("settings: could not read the site's reporting switches")
        site_off = set()
    items: list = [Line("PRIVACY: what this computer tells the dashboard. "
                        "Sync is not affected.", style="muted")]
    for name in telemetry_policy.CATEGORIES:
        label = REPORT_LABELS[name]
        if name in site_off:
            items.append(Line(f"  [ ] {label}  ({SITE_OFF_NOTE})", style="muted"))
            continue
        on = bool(local[name])
        if (name == telemetry_policy.MEDIA_TREE and on
                and (not local[telemetry_policy.RESOLVE_PROJECT]
                     or telemetry_policy.RESOLVE_PROJECT in site_off)):
            items.append(Line(f"  [ ] {label}  ({IMPLIED_OFF_NOTE})", style="muted"))
            continue
        items.append(Button(
            f"  [{'x' if on else ' '}] {label}",
            (lambda name=name, on=on: action_set_report_switch(app, name, not on))))
    return items


# -- the dashboard address (LG-4, plan 4.4) ----------------------------------
#
# transport.classify can do a DNS lookup for a name it does not recognise,
# and this model is rebuilt twice a second on the Tk thread, so the verdict is
# kept per address for a few minutes. G1a review round 1 (2026-09-25): even
# once per five minutes, a lookup on the Tk thread hangs the window for
# seconds on a machine with broken DNS, so the shape-only answer is shown at
# once and the lookup runs on a worker thread that replaces it when done.
_ADDRESS_VERDICT_SECONDS = 300.0
_address_verdicts: dict = {}
_address_pending: set = set()


def _address_lookup(url: str) -> None:
    try:
        verdict = config_mod.dashboard_url_problem(url)
    except Exception:
        log.exception("settings: could not classify the dashboard address")
        verdict = ("", "")
    _address_verdicts[url] = (time.monotonic(), verdict)
    _address_pending.discard(url)


def _address_verdict(url: str) -> tuple:
    now = time.monotonic()
    cached = _address_verdicts.get(url)
    if cached is not None and (now - cached[0]) < _ADDRESS_VERDICT_SECONDS:
        return cached[1]
    try:
        verdict = config_mod.dashboard_url_problem(url, lookup=False)
        needs_dns = config_mod._needs_dns(url)
    except Exception:
        log.exception("settings: could not classify the dashboard address")
        verdict, needs_dns = ("", ""), False
    if not needs_dns:
        _address_verdicts[url] = (now, verdict)
        return verdict
    if url not in _address_pending:
        _address_pending.add(url)
        try:
            import threading

            threading.Thread(target=_address_lookup, args=(url,),
                             name="settings-address-verdict", daemon=True).start()
        except Exception:
            _address_pending.discard(url)
            log.exception("settings: could not start the address lookup")
    return cached[1] if cached is not None else verdict


def _address_lines(app: "CompanionApp") -> list:
    url = str((getattr(app, "config", {}) or {}).get("dashboard_url", "") or "").strip()
    if not url:
        return []
    items: list = [Line(f"Dashboard address: {url}")]
    level, sentence = _address_verdict(url)
    if level == "error":
        items.append(Line(f"⚠ {sentence}", style="warning"))
    elif level == "warning":
        items.append(Line(f"  {sentence}", style="muted"))
    return items


# -- open-source licences (LG-12, plan section 5) ----------------------------
#
# G6 bundles the concatenated texts at assets/THIRD_PARTY_LICENSES.txt, the
# same datas layout eula.asset_path() reads EULA.md from.
LICENCES_ASSET_NAME = "THIRD_PARTY_LICENSES.txt"


def licences_path() -> Optional[Path]:
    """The bundled licence texts, or None when this build has not got them."""
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "ccsync_companion" / "assets" / LICENCES_ASSET_NAME)
    candidates.append(Path(__file__).resolve().parent / "assets" / LICENCES_ASSET_NAME)
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def action_open_licences(app: "CompanionApp") -> None:
    path = licences_path()
    tray_mod._open_path_or_say_why(
        app, str(path) if path is not None else "",
        "This copy of CCSync does not carry the open-source licence texts. "
        "Your admin can send them, or see Help, Legal on the dashboard.")


def _fleet_jobs_controls(app: "CompanionApp") -> list:
    """The three settings, as rows the existing renderer already draws.

    A checkbox is a Button whose label carries its own state ("[x] ..."):
    the model has Lines and Buttons and nothing else, and a new widget type
    would be a change to the Tk half for a control that reads perfectly well
    as text in a monospace window."""
    cfg = _config_on_disk()
    items: list = []
    enabled = bool(cfg.get("jobs_enabled", True))
    items.append(Button(
        f"[{'x' if enabled else ' '}] Let the fleet use this computer",
        lambda: action_write_setting(
            app, "jobs_enabled", not enabled,
            # ui-comp-windows-10 (2026-09-25): every jobs_* key is read at
            # start, so switching it back ON waits for a restart too; the
            # editor who ticked it expected work to start now.
            "This computer will take work for the fleet again. Takes effect "
            "the next time CCSync starts."
            if not enabled else
            "This computer will stop taking work for the fleet. Takes effect "
            "the next time CCSync starts.")))
    items.append(Line("  Fleet work runs only while you are away from this "
                      "computer.", style="muted"))

    from . import capabilities as capabilities_mod

    kinds = list(getattr(capabilities_mod, "KNOWN_KINDS", ()) or ())
    try:
        allowed = list(capabilities_mod.job_kinds(cfg))
    except Exception:
        log.exception("settings: could not read this computer's job kinds")
        allowed = []
    for kind in kinds:
        # An empty allow-list means EVERY kind (capabilities.job_kinds), so
        # an unticked box is only ever an explicit exclusion.
        on = (not allowed) or kind in allowed
        if on:
            remaining = [k for k in kinds if k != kind and ((not allowed) or k in allowed)]
        else:
            remaining = [k for k in kinds if k in allowed or k == kind]
        # All of them ticked is written as "", not as the full list: a build
        # that learns a new kind later must not find this computer excluded
        # from it by a list nobody knew they were writing.
        value = "" if len(remaining) == len(kinds) else ", ".join(remaining)
        items.append(Button(
            f"  [{'x' if on else ' '}] {_kind_label(kind)}",
            (lambda kind=kind, value=value, on=on, remaining=remaining:
             action_set_job_kind(app, kind, value, on, remaining))))

    minutes = _volunteer_minutes(cfg)
    nxt = _next_volunteer_choice(minutes)
    items.append(Button(
        f"LEND THIS COMPUTER FOR {ui_copy.count(minutes, 'minute')} AT A TIME "
        f"(click for {nxt})",
        lambda: action_write_setting(
            app, "jobs_volunteer_minutes", nxt,
            f"One click of 'Take fleet jobs now' will lend this computer for "
            f"{ui_copy.count(nxt, 'minute')}. Takes effect the next time "
            f"CCSync starts.")))
    changed = [k for k in ("jobs_enabled", "jobs_kinds", "jobs_volunteer_minutes")
               if _setting_changed(app, cfg, k, config_mod.DEFAULTS.get(k))]
    if changed:
        items.append(Line(
            "The settings above were changed and take effect when CCSync next "
            "starts.", style="warning"))
    return items


def _kind_label(kind: str) -> str:
    """The kinds in editor English. Unknown kinds keep their own name rather
    than being hidden: a build that grows one must still offer the box."""
    return {
        "whisper": "Transcribe audio (uses the graphics card)",
        "proxy-480p": "Make small preview copies of video",
        "audio-extract": "Pull the audio out of video",
        "peaks": "Draw audio waveforms",
    }.get(kind, kind)


def _volunteer_minutes(cfg: dict) -> int:
    try:
        value = int(float(cfg.get("jobs_volunteer_minutes", 30) or 30))
    except (TypeError, ValueError):
        value = 30
    return value if value > 0 else 30


def _next_volunteer_choice(minutes: int) -> int:
    """The next value the button offers, wrapping. A cycle rather than a
    text field: the window has no text entry, and four choices cover what
    "lend this computer" ever means."""
    if minutes in _VOLUNTEER_CHOICES:
        index = _VOLUNTEER_CHOICES.index(minutes)
        return _VOLUNTEER_CHOICES[(index + 1) % len(_VOLUNTEER_CHOICES)]
    return _VOLUNTEER_CHOICES[0]


def action_set_job_kind(app: "CompanionApp", kind: str, value: str,
                        was_on: bool, remaining: list) -> None:
    """Tick or untick ONE job kind (SYS-8).

    Unticking the last one is refused: `jobs_kinds = ""` means every kind
    (capabilities.job_kinds), so "none of them" cannot be written here at
    all, and a machine that silently took every kind when its editor had
    just unticked the last one would be the exact opposite of the click."""
    if was_on and not remaining:
        tray_mod._notify(
            app, "That is the last kind of work this computer takes. Untick "
                 "'Let the fleet use this computer' instead.")
        return
    action_write_setting(app, "jobs_kinds", value, _kind_change_sentence(kind, was_on))


def _kind_change_sentence(kind: str, was_on: bool) -> str:
    """ui-comp-windows-10 (2026-09-25): the kind is quoted as its own label,
    not folded into the sentence. The labels are imperative checkbox text
    ("Transcribe audio (uses the graphics card)"), and lower-cased after
    "take" they read "will no longer take transcribe audio (uses the
    graphics card) for the fleet"."""
    verb = "no longer do this" if was_on else "now do this"
    return (f"This computer will {verb} for the fleet: {_kind_label(kind)}. "
            "Takes effect the next time CCSync starts.")


def _jobs_section(app: "CompanionApp") -> list:
    """JOBS (CMEDIA-2, sweep 2026-09-03).

    The tray offered exactly one job control and no way to see, stop or
    review the work this machine does for everybody else."""
    reader = getattr(app, "jobs_status", None)
    if not callable(reader):
        return []
    try:
        status = reader()
    except Exception:
        log.exception("settings: could not read the fleet job status")
        return []
    if not isinstance(status, dict) or not status:
        return []

    items: list = []
    gate = status.get("gate") or {}
    if isinstance(gate, dict) and gate:
        if gate.get("taking_work"):
            items.append(Line("Taking fleet work"))
        else:
            reason = str(gate.get("reason") or "").strip()
            items.append(Line("Not taking work" + (f": {reason}" if reason else "")))

    current = status.get("current") or {}
    if isinstance(current, dict) and current.get("id"):
        kind = str(current.get("kind") or "a job")
        rel = str(current.get("rel_path") or "").strip()
        started = age_phrase(current.get("started_at"))
        line = f"Running a fleet job for the team: {kind}"
        if rel:
            line += f" on {rel}"
        if started:
            line += f" (started {started})"
        items.append(Line(line))
        forced = str(current.get("forced_reason") or "").strip()
        if forced:
            items.append(Line(f"  {forced}", style="muted"))
        items.append(Button("STOP THIS JOB", lambda: action_stop_current_job(app)))

    recent = status.get("recent") or []
    if isinstance(recent, list):
        for entry in [e for e in recent if isinstance(e, dict)][:10]:
            kind = str(entry.get("kind") or "job")
            rel = str(entry.get("rel_path") or "").strip()
            outcome = str(entry.get("outcome") or "").strip() or "finished"
            finished = age_phrase(entry.get("finished_at"))
            line = f"  {kind}" + (f" on {rel}" if rel else "") + f": {outcome}"
            if finished:
                line += f", {finished}"
            error = str(entry.get("error") or "").strip()
            if error:
                line += f" ({error})"
            items.append(Line(line, style="muted"))
    return items


def build_settings_model(snap: dict, app: "CompanionApp") -> list[Section]:
    """Pure: snapshot + app -> the sections the window renders. No tkinter."""
    sections: list[Section] = []

    # -- [ THIS COMPUTER ] ---------------------------------------------------
    current_role = app.effective_mode() if hasattr(app, "effective_mode") else "editor"
    computer_items: list = [
        Line(f"Computer name: {platform.node()}"),
        Line(f"Current role: {_role_label(current_role)}"),
        Button(
            "REMOTE EDITOR" + ("  (current)" if current_role != "base" else ""),
            lambda: action_set_role(app, "editor"),
        ),
        Line("  syncs projects to this computer's own drive", style="muted"),
        Button(
            "WIRED TO THE SERVER" + ("  (current)" if current_role == "base" else ""),
            lambda: action_set_role(app, "base"),
        ),
        Line("  works directly off the server share, so nothing is synced "
             "to it", style="muted"),
    ]
    if _mode_needs_restart(app):
        computer_items.append(Line(
            "The role above was changed and takes effect when CCSync next "
            "starts.", style="warning",
        ))
    computer_items.append(Line(str(snap.get("identity_label", ""))))
    if machine_id_unreadable():
        # comp-app-8's owed half (hand-off wave, 2026-09-11b). The tray says
        # it once per process and a balloon is gone in ten seconds; this is
        # where the fact stays readable and where the repair is offered.
        computer_items.append(Line(
            "⚠ CCSync cannot read this computer's id file, so the server "
            "cannot recognise this computer again if you rename it. Syncing "
            "is not affected.", style="warning"))
        computer_items.append(Button("GIVE THIS COMPUTER A NEW ID",
                                     lambda: action_repair_machine_id(app)))
        computer_items.append(Line(
            "  the unreadable file is kept beside the new one", style="muted"))
    guard = snap.get("sync_guard") or {}
    if _credential_refused(guard):
        # APP-8: identity.valid() is local, so a revoked token still reads as
        # signed in and this section offered SIGN OUT and nothing else. The
        # editor's correct move is to sign in again, and nothing said so.
        computer_items.append(Line(
            "⚠ The server rejected this computer's sign-in, so your admin "
            "cannot see whether you are syncing.", style="warning"))
        computer_items.append(Button("SIGN IN AGAIN…", lambda: action_sign_in_again(app)))
    if snap.get("signed_in"):
        computer_items.append(Button("SIGN OUT", lambda: tray_mod.action_sign_out(app)))
    else:
        computer_items.append(Button("SIGN IN…", lambda: tray_mod.action_sign_in(app)))
    # APP-13: unconditional. Three separate pieces of copy tell an editor to
    # restart the companion, and the button that does it used to appear only
    # after a role change nobody has made.
    computer_items.append(Button("RESTART CCSYNC NOW", lambda: action_restart(app)))
    try:
        computer_items.extend(_grading_frames_items(app))
    except Exception:
        log.exception("settings: could not draw the grading frames line")
    # LG-4 / LG-1 (docs/LEGAL_GAP_FEATURES_PLAN.md 4.4, 4.1): the address and
    # what this computer reports, each behind its own try so a fault costs
    # the rows, never the window.
    try:
        computer_items.extend(_address_lines(app))
    except Exception:
        log.exception("settings: could not draw the dashboard address")
    try:
        computer_items.extend(_privacy_controls(app))
    except Exception:
        log.exception("settings: could not draw the PRIVACY switches")
    sections.append(Section("THIS COMPUTER", computer_items))

    # -- [ SYNCING ] ---------------------------------------------------------
    lane_items: list = [
        Line(tray_mod._format_lane_line_from(
            s, paused=bool(snap.get("paused")), problems=bool(snap.get("problems")),
            root_absent=bool(snap.get("root_absent")),
            # SYNC-105 (sweep 2026-09-04): which way the drive is gone, so
            # these three lines say the same thing as the balloon and the
            # tray line rather than "disconnected" about a plugged-in drive.
            root_state=snap.get("root_state"),
        ))
        for s in snap.get("statuses", [])
    ]
    for text in (snap.get("sequencer_line"), snap.get("current_project_line")):
        if text:
            lane_items.append(Line(text))
    # APP-9: the licence refusal, with its own action, ABOVE the ranked
    # advisories -- one click here is what the sentence used to send the
    # editor back through an installer wizard for.
    licence_text = _licence_advisory(guard)
    if licence_text:
        lane_items.append(Line(licence_text, style="warning"))
        lane_items.append(Button("READ AND ACCEPT THE LICENCE",
                                 lambda: action_accept_licence(app)))
    # SYNC-118: ranked, collapsed and capped. The producers and their order
    # inside a tier are unchanged; what is new is that the halt is above the
    # size of the recoverable trash instead of beside it.
    advisories = _lane_advisories(guard, skip_blocked=bool(licence_text))
    show_all = advisories_shown_in_full()
    ranked, hidden = rank_advisories(advisories, show_all)
    lane_items.extend(ranked)
    if hidden:
        lane_items.append(Line(f"and {hidden} more", style="muted"))
        lane_items.append(Button("SHOW ALL",
                                 lambda: action_show_all_advisories(app, True)))
    elif show_all and len(advisories) > _ADVISORY_CAP:
        lane_items.append(Button("SHOW FEWER",
                                 lambda: action_show_all_advisories(app, False)))
    if snap.get("root_unfinished"):
        # CR-92: the drive went out with work owed. The balloon says it
        # every half hour; this is where it stays readable in between.
        lane_items.append(Line(
            _drive_owed_line(snap["root_unfinished"], snap.get("root_state")),
            style="warning"))
    lane_items.extend(_drive_reminder_items(app))
    if snap.get("ytdl_line"):
        lane_items.append(Line(snap["ytdl_line"]))

    if ((guard.get("lane_b_breaker") or {}).get("tripped")
            # The same button clears a free-space park (SYS-5 / SYNC-7).
            or (guard.get("disk_floor") or {}).get("parked")):
        lane_items.append(Button(
            "RESUME PROXY DOWNLOAD", lambda: tray_mod.action_resume_lane_b(app, snap)))
    # UX-3 (resilience sweep 2026-08-28): a project folder that was here last
    # pass and has gone. The button is offered only when the marker was
    # actually found somewhere on this machine -- an offer to move a folder we
    # cannot see would be a button that can only fail.
    moved = [m for m in (guard.get("moved_project_dirs") or []) if isinstance(m, dict)]
    for entry in moved[:5]:
        label = str(entry.get("subpath") or "").rstrip("/").split("/")[-1] \
            or str(entry.get("slug") or "a project")
        lane_items.append(Line(
            f"'{label}' is not where CCSync expects it - nothing in it is "
            "reaching the server", style="warning"))
        if entry.get("found"):
            lane_items.append(Line(f"  found at {entry['found']}", style="muted"))
            lane_items.append(Button(
                f"PUT '{label}' BACK WHERE CCSYNC EXPECTS IT",
                (lambda sub=str(entry.get("subpath") or ""):
                 action_put_project_back(app, sub))))
    strays = guard.get("stray_projects") or {}
    if strays.get("count"):
        # SYNC-10: reported, never deleted -- the same posture as the orphan
        # .partial scan. No button on purpose.
        lane_items.append(Line(
            f"{ui_copy.count(strays['count'], 'project folder')} on this "
            f"computer {'is' if int(strays['count']) == 1 else 'are'} in no "
            f"sync plan ({int(strays.get('bytes') or 0) / 1e9:.1f} GB). Nothing "
            "syncs them and CCSync will not delete them", style="warning"))
    staging = guard.get("ingest_staging") or {}
    if staging.get("bytes"):
        # MEDIA-3: staging lives in a dot-folder inside the archive, so
        # without this line the disk it fills is unattributable.
        lane_items.append(Line(
            f"Finished indexing staging is holding "
            f"{int(staging['bytes']) / 1e9:.1f} GB on this computer",
            style="warning"))
        lane_items.append(Button(
            "CLEAR FINISHED STAGING", lambda: action_clear_ingest_staging(app)))

    halt_active = bool((guard.get("halt") or {}).get("active"))
    halt_is_fleet = (guard.get("halt") or {}).get("scope") == "fleet"
    if halt_active and not halt_is_fleet:
        # ui-comp-windows-6 (2026-09-25): named for its CAUSE, as the tray
        # row has been since UX-19. "START SYNCING AGAIN" is false while a
        # pause is also set (the click leaves the computer not syncing), and
        # the STOP ALL SYNCING confirm tells the editor to look for this name.
        lane_items.append(Button(
            CLEAR_SYNC_STOP_LABEL, lambda: tray_mod.action_release_halt(app)))

    proxy_gap = snap.get("proxy_gap") or {}
    for text in tray_mod.proxy_advisory_lines(proxy_gap):
        lane_items.append(Line(text))
    proxy_missing = int(proxy_gap.get("missing") or 0)
    proxy_encoding = bool(proxy_gap.get("encoding"))
    if proxy_encoding:
        lane_items.append(Button(
            "STOP MAKING PROXIES", lambda: tray_mod.action_stop_proxies(app)))
        lane_items.append(Button(
            "SHOW PROXY PROGRESS", lambda: tray_mod.action_show_proxy_progress(app)))
    elif proxy_missing and proxy_gap.get("can_generate"):
        lane_items.append(Button(
            "MAKE PROXIES NOW (don't wait until I'm away)",
            lambda: tray_mod.action_make_proxies(app)))
    if proxy_gap.get("can_generate") or tray_mod._proxy_history(proxy_gap).get("last_at"):
        lane_items.append(Button(
            "PROXIES THIS COMPUTER HAS MADE…", lambda: tray_mod.action_proxy_history(app)))
    try:
        lane_items.extend(_braw_ffmpeg_items(app))
    except Exception:
        log.exception("settings: could not draw the ffmpeg-braw switch")

    broll = snap.get("broll_ingest") or {}
    for text in tray_mod._ingest_lines(broll):
        lane_items.append(Line(text))
    if broll.get("batch_uid"):
        if broll.get("paused"):
            lane_items.append(Button(
                "RESUME B-ROLL INDEXING", lambda: tray_mod.action_resume_broll_ingest(app)))
        else:
            if broll.get("gate") in ("user-active", "resolve-open"):
                lane_items.append(Button(
                    "INDEX B-ROLL NOW (don't wait until I'm away)",
                    lambda: tray_mod.action_index_broll_now(app)))
            lane_items.append(Button(
                "PAUSE B-ROLL INDEXING", lambda: tray_mod.action_pause_broll_ingest(app)))
        lane_items.append(Button(
            "SHOW B-ROLL INDEXING PROGRESS",
            lambda: tray_mod.action_show_ingest_progress(app)))
        lane_items.append(Button(
            "CANCEL THE B-ROLL BATCH…", lambda: tray_mod.action_cancel_broll_ingest(app)))

    music = snap.get("music_ingest") or {}
    for text in tray_mod._ingest_lines(music, "music", "track"):
        lane_items.append(Line(text))
    if music.get("batch_uid"):
        if music.get("paused"):
            lane_items.append(Button(
                "RESUME MUSIC INDEXING", lambda: tray_mod.action_resume_music_ingest(app)))
        else:
            if music.get("gate") in ("user-active", "resolve-open"):
                lane_items.append(Button(
                    "INDEX MUSIC NOW (don't wait until I'm away)",
                    lambda: tray_mod.action_index_music_now(app)))
            lane_items.append(Button(
                "PAUSE MUSIC INDEXING", lambda: tray_mod.action_pause_music_ingest(app)))
        lane_items.append(Button(
            "SHOW MUSIC INDEXING PROGRESS",
            lambda: tray_mod.action_show_music_ingest_progress(app)))
        lane_items.append(Button(
            "CANCEL THE MUSIC BATCH…", lambda: tray_mod.action_cancel_music_ingest(app)))

    sections.append(Section(SYNCING_SECTION, lane_items))

    # -- [ YOUTUBE ] ------------------------------------------------------
    if snap.get("ytdl_local_downloads") or snap.get("ytdl_youtube_signin"):
        yt_items: list = []
        # CYT-7 (usability sweep 2026-09-03): FIRST, because a downloader
        # that cannot update itself is the thing that will make the buttons
        # below stop working, and the editor is the only person on this
        # machine who can see it.
        ytdlp_line = tray_mod.ytdlp_warning_line(snap.get("ytdlp_status"))
        if ytdlp_line:
            yt_items.append(Line(ytdlp_line, style="warning"))
        # comp-ytdl-jobs-3 (2026-09-11): the ffmpeg sidecar, beside its
        # sibling. A separate sentence because the two are separate installs
        # and a machine can have lost both.
        sidecar_line = tray_mod.ytdlp_sidecar_line(snap.get("ytdlp_status"))
        if sidecar_line:
            yt_items.append(Line(sidecar_line, style="warning"))
        if snap.get("ytdl_local_downloads"):
            yt_items.append(Button(
                "Accept YouTube Terms ✓" if snap.get("ytdl_attested")
                else "Accept YouTube Terms…",
                lambda: tray_mod.action_youtube_terms(app),
            ))
        if snap.get("ytdl_youtube_signin"):
            yt_health = (snap.get("ytdl_cookies_health") or {}).get("status")
            yt_bad = yt_health in (ytdl_cookies.STATUS_STALE, ytdl_cookies.STATUS_EXPIRED)
            yt_signed_in = yt_health == ytdl_cookies.STATUS_OK
            if yt_bad:
                yt_items.append(Line(tray_mod._youtube_warning_line(snap), style="warning"))
                yt_label = "Sign in to YouTube again (session expired)…"
            elif yt_signed_in:
                yt_label = "YouTube: signed in ✓ (sign in again…)"
            else:
                yt_label = "Sign in to YouTube (for downloads)…"
            yt_items.append(Button(yt_label, lambda: tray_mod.action_youtube_sign_in(app)))
            yt_items.append(Button(
                "Use an exported cookies.txt…",
                lambda: tray_mod.action_youtube_cookies_file(app)))
        sections.append(Section("YOUTUBE", yt_items))

    # -- [ PROJECTS ] / [ RESOLVE ] / [ JOBS ] ------------------------------
    # Wave 3 of the 2026-09-03 sweep: the machine already knew every fact in
    # these three sections. Each renders only when its producer exists, so a
    # build whose app half is older simply does not draw it.
    project_items = _projects_section(app)
    if project_items:
        sections.append(Section("PROJECTS ON THIS COMPUTER", project_items))
    resolve_items = _resolve_section(app, guard)
    if resolve_items:
        sections.append(Section("RESOLVE", resolve_items))
    # SYS-8: the status half (CMEDIA-2) and the settings half under ONE
    # header. Two sections about the same subject, one of them named JOBS and
    # one FLEET JOBS, is the shape the vocabulary work exists to stop.
    job_items = _jobs_section(app) + _fleet_jobs_controls(app)
    if job_items:
        sections.append(Section("FLEET JOBS", job_items))

    # -- [ ADVANCED ] -------------------------------------------------------
    advanced_items: list = [
        Button("SCAN WHOLE PROJECT", lambda: tray_mod.action_scan_whole_project(app)),
        Button("BRING AN EXISTING PROJECT'S MEDIA INTO THE SYNCED FOLDER…",
               lambda: tray_mod.action_consolidate_project(app)),
        Button("UNDO THE LAST CLIP-PATH CHANGE CCSYNC MADE…",
               lambda: tray_mod.action_undo_last_relink(app)),
    ]
    # RES-15: FIX ALL copies nothing on this computer, and until now the only
    # sign of it was a batch that reported every clip as failed.
    if _rehearsal_mode():
        from . import popup as popup_mod

        advanced_items.append(Line(popup_mod.REHEARSAL_WARNING, style="warning"))
        advanced_items.append(Button("TURN REHEARSAL OFF",
                                     lambda: action_turn_rehearsal_off(app)))
    if _needs_p_repair(snap, app, guard):
        # UX-15: above the grade swap on purpose. This is the broken state
        # the toast fires about; the swap below is a thing the editor chose.
        letter = app.canonical_prefix_label()
        advanced_items.append(Line(
            f"Resolve is looking for your media on {letter} but {letter} is not "
            "pointing at your synced folder, so clips will show offline. Your "
            "uploads and downloads are still running.", style="warning"))
        advanced_items.append(Button(
            f"REPAIR {letter} NOW", lambda: action_repair_p_mapping(app)))
    # CR-356 (2026-09-30): the "Leaving clips in <folder> alone" lines and
    # their [ FORGET ] buttons went with the popup button that set them; the
    # persisted folder list is retired and nothing honours it any more.
    if snap.get("p_swap_available"):
        # SYNC-103 (sweep 2026-09-04): the letter is site data, and these
        # two labels are what ui_copy.finish_grading() quotes back at the
        # editor from the confirm dialog.
        swap_letter = tray_mod._canonical_letter(app)
        advanced_items.append(Button(
            f"FINISH GRADING: {swap_letter} BACK TO LOCAL PROXIES"
            if snap.get("p_mode") == "server"
            else f"GRADE FROM SERVER ORIGINALS (SWAP {swap_letter})…",
            lambda: tray_mod.action_grade_swap(app, snap),
        ))
    if not halt_active:
        advanced_items.append(Button(
            "STOP ALL SYNCING ON THIS COMPUTER…", lambda: tray_mod.action_halt_sync(app)))
    for proj in snap.get("removable", []):
        slug = proj.get("slug", "")
        rel = proj.get("rel", "")
        label = (
            "REMOVE '" + rel.split("/")[-1] + "'"
            + (" (upload only)" if proj.get("upload_only") else "")
            + " FROM THIS COMPUTER…"
        )
        advanced_items.append(Button(
            label, (lambda slug=slug, rel=rel: tray_mod.action_remove_project(app, slug, rel))))
    sections.append(Section("ADVANCED", advanced_items))

    # -- [ HELP ] -------------------------------------------------------
    help_items: list = [
        Button("COPY DIAGNOSTICS FOR YOUR ADMIN",
               lambda: tray_mod.action_copy_diagnostics(app)),
        Button("OPEN LOG", lambda: tray_mod.action_open_log(app)),
    ]
    # UX-3 / SYS-21 (a): until now the HELP section contained no help. Both
    # buttons open the ONE document, served by the dashboard; hidden when
    # this computer has no dashboard URL, because a button that can only
    # fail is worse than a section with two rows in it.
    if _help_url(app):
        help_items.append(Button("HOW CC SYNC WORKS",
                                 lambda: action_open_help(app)))
        help_items.append(Button("WHAT DO THESE MEAN?",
                                 lambda: action_open_help(app, "#glossary")))
    upgrade_info = snap.get("upgrade_info")
    if upgrade_info:
        help_items.append(Button(
            upgrade_mod.offer_label(upgrade_info["version"]),
            lambda: tray_mod.action_update_now(app)))
    # LG-12: the texts the notices promise travel with the binary.
    help_items.append(Button("OPEN-SOURCE LICENCES", lambda: action_open_licences(app)))
    # GL-34 / CR-374: the one place an editor is told where to send a problem.
    help_items.append(Line(f"Support: {site_mod.support_contact()}", style="muted"))
    help_items.append(Line(f"ccsync-companion v{config_mod.VERSION}", style="muted"))
    sections.append(Section("HELP", help_items))

    return _help_first(sections)


def _help_first(sections: list[Section]) -> list[Section]:
    """APP-17: HELP goes to the TOP whenever anything on this render is a
    warning.

    Eight of the advisory lines above instruct the reader to press [ COPY
    DIAGNOSTICS FOR YOUR ADMIN ], and on a computer with something wrong the
    SYNCING section alone is taller than the window, so that button was
    below two sections the reader had to scroll past to find it. On a healthy
    computer nothing moves: HELP stays where it has always been."""
    warned = any(isinstance(item, Line) and item.style == "warning"
                 for section in sections for item in section.items)
    if not warned:
        return sections
    ordered = [s for s in sections if s.title == "HELP"]
    if not ordered:
        return sections
    return ordered + [s for s in sections if s.title != "HELP"]


# -- the Tk shell -------------------------------------------------------

def _window_title() -> str:
    """UX-4: a function for the same reason drive_reminder.notify_title is."""
    return site_mod.notify_title("SETTINGS")
_REFRESH_MS = 2000


def show_settings(app: "CompanionApp") -> None:
    """Open the Settings window. Takes `_popup_active_lock` like every other
    tk.Tk() site in this process (see the module docstring)."""
    lock = getattr(app, "_popup_active_lock", None)
    if lock is not None and not lock.acquire(blocking=False):
        tray_mod._notify(app, "Another CCSync window is already open. Close it first.")
        return

    # comp-ui-6 (2026-09-11): the closer the builder installs once its root
    # exists, so a failure half way through widget construction destroys the
    # window instead of abandoning it. See _build_settings_window.
    closer: list = [None]
    # comp-ui-7 (2026-09-11b): whether show_settings may still release the
    # lock. `threading.Lock.locked()` has no owner, so the handler below used
    # to ask "is it held?" and release whatever it found -- and by then
    # _release_and_close had already released it, leaving the lock free for a
    # second Settings click or the watcher's popup to take in the gap. The
    # handler then released THEIR lock and a third tk.Tk root could be built
    # beside the second: the CR-93 shape. Once _build_and_show has been
    # entered, the lock's lifetime belongs to the window, never to us.
    mine = [True]

    def _build_and_show() -> None:
        mine[0] = False
        try:
            _build_settings_window(app, lock, closer)
        except Exception:
            close = closer[0]
            if close is not None:
                try:
                    close()
                except Exception:
                    log.debug("settings window: the half-built root would not "
                              "close", exc_info=True)
            elif lock is not None and lock.locked():
                lock.release()
            raise

    try:
        from . import ui_dispatch

        ui_dispatch.dispatch(_build_and_show)
    except Exception as exc:
        log.warning("settings window unavailable (%s)", exc)
        if mine[0] and lock is not None and lock.locked():
            lock.release()


def _build_settings_window(app: "CompanionApp", lock, closer: Optional[list] = None) -> None:
    """comp-ui-6 (2026-09-11): everything from `root.title()` below to
    run_dialog() builds widgets, and a TclError/OSError from any of it (a
    display that went away, an RDP session change, a refresh timer armed on a
    root Tk has torn down) used to propagate out through ui_dispatch into
    show_settings, which released the lock and destroyed NOTHING. The result
    was a mapped, unresponsive window with no mainloop that the editor cannot
    close, an interpreter reclaim_mine pins for the life of the process
    because winfo_exists() is still true (CR-93), and another one beside it
    on every later Settings click. PopupDialog's failed-build path has always
    done this; this one did not.

    `closer` is show_settings' one-slot holder: the local _release_and_close
    is put in it the moment the root exists, and show_settings calls it if
    anything below raises. A holder rather than a wrapper function, because
    the Tk root must be built in the function the dispatcher calls directly
    (tests/test_tk_interpreter_hygiene.py).
    """
    try:
        import tkinter as tk
        from tkinter import ttk

        from . import theme
    except Exception as exc:
        log.warning("settings window: tkinter unavailable (%s)", exc)
        if lock is not None and lock.locked():
            lock.release()
        return

    try:
        root = tk.Tk()
    except Exception as exc:
        log.warning("settings window failed to open (%s)", exc)
        if lock is not None and lock.locked():
            lock.release()
        return

    state = {"closed": False}

    def _release_and_close() -> None:
        if state["closed"]:
            return
        state["closed"] = True
        try:
            root.after_cancel(refresh_job[0]) if refresh_job[0] is not None else None
        except Exception:
            pass
        try:
            root.destroy()
        finally:
            if lock is not None and lock.locked():
                lock.release()

    # comp-ui-6: handed over the moment it exists, so a failure anywhere
    # below closes the window instead of abandoning it on screen.
    if closer is not None:
        closer[0] = _release_and_close

    def _run(label: str, fn: Callable[[], None]) -> Callable[[], None]:
        # ONE rule for every button: close this window, release the lock,
        # THEN run the action on its own thread. See the module docstring.
        def _handler() -> None:
            _release_and_close()
            tray_mod._spawn(app, label, fn)
        return _handler

    root.title(_window_title())
    theme.apply_window_icon(tk, root)
    root.configure(bg=theme.BG)
    root.geometry("720x640")
    root.minsize(560, 420)
    root.protocol("WM_DELETE_WINDOW", _release_and_close)
    root.bind("<Escape>", lambda _e: _release_and_close())

    # APP-17: the jump strip lives OUTSIDE the canvas, so it does not scroll
    # away from the reader who needs it. Packed before the canvas because
    # pack order is what puts it at the top.
    strip = tk.Frame(root, bg=theme.BG, padx=_STRIP_PADX, pady=6)
    strip.pack(side="top", fill="x")

    canvas = tk.Canvas(root, bg=theme.BG, highlightthickness=0)
    vbar = ttk.Scrollbar(root, orient="vertical", command=canvas.yview)
    body = tk.Frame(canvas, bg=theme.BG, padx=18, pady=14)
    body_window = canvas.create_window((0, 0), window=body, anchor="nw")
    canvas.configure(yscrollcommand=vbar.set)
    canvas.pack(side="left", fill="both", expand=True)
    vbar.pack(side="right", fill="y")

    def _on_body_configure(_e=None) -> None:
        canvas.configure(scrollregion=canvas.bbox("all"))

    # ui-comp-windows-4 (2026-09-25): every Line wraps to the canvas it is
    # drawn in. A fixed 660 was right for the 720 px default and cut the end
    # of each advisory (where the action is named) once the window was
    # narrowed toward its 560 px minsize.
    line_labels: list = []
    wrap_px: list = [_line_wrap_px(0)]

    def _on_canvas_configure(event) -> None:
        canvas.itemconfigure(body_window, width=event.width)
        wrap = _line_wrap_px(event.width)
        if wrap != wrap_px[0]:
            wrap_px[0] = wrap
            for label in line_labels:
                try:
                    label.configure(wraplength=wrap)
                except Exception:
                    pass  # destroyed by a render in between

    body.bind("<Configure>", _on_body_configure)
    canvas.bind("<Configure>", _on_canvas_configure)

    def _on_mousewheel(event) -> None:
        delta = -1 if event.delta > 0 else 1
        canvas.yview_scroll(delta, "units")

    canvas.bind_all("<MouseWheel>", _on_mousewheel)

    def _jump_to(header) -> None:
        """Scroll so `header` is at the top. Measured at CLICK time: the
        window rebuilds itself every two seconds and a y captured at render
        would point at whatever has since grown above it.

        Not subject to the module docstring's "every button closes the
        window" rule: this one opens nothing, spawns nothing and changes
        nothing, and closing the window to scroll it would be absurd."""
        try:
            body.update_idletasks()
            height = max(1, body.winfo_height())
            canvas.yview_moveto(max(0.0, min(1.0, header.winfo_y() / height)))
        except Exception:
            log.debug("settings window: could not jump to a section", exc_info=True)

    strip_width: list = [None]

    def _reflow_strip(_e=None) -> None:
        """ui-comp-windows-4: the jump buttons wrap onto as many rows as the
        window needs. One packed row was 841 px wide at the 720 px default,
        so ADVANCED was cut and HELP (the section APP-17 built the strip to
        reach) could not be seen or clicked."""
        try:
            width = strip.winfo_width()
            if _e is not None and width == strip_width[0]:
                return  # a height change from the reflow itself
            strip_width[0] = width
            buttons = list(strip.winfo_children())
            available = (width if width > 1 else 720) - 2 * _STRIP_PADX
            rows = _flow_rows([b.winfo_reqwidth() for b in buttons], available,
                              _STRIP_GAP)
            column = 0
            for i, (button, row) in enumerate(zip(buttons, rows)):
                column = 0 if i == 0 or row != rows[i - 1] else column + 1
                button.grid(row=row, column=column, sticky="w",
                            padx=(0, _STRIP_GAP), pady=(0, 4))
        except Exception:
            log.debug("settings window: could not lay out the jump strip",
                      exc_info=True)

    strip.bind("<Configure>", _reflow_strip)

    def _render(sections: list[Section]) -> None:
        for child in body.winfo_children():
            child.destroy()
        for child in strip.winfo_children():
            child.destroy()
        line_labels.clear()
        for section in sections:
            header = tk.Label(body, text=f"[ {section.title} ]", bg=theme.BG,
                              fg=theme.RED, font=theme.mono(11, bold=True),
                              justify="left", anchor="w")
            header.pack(anchor="w", pady=(14, 2))
            theme.neon_button(
                tk, strip, section.title,
                (lambda header=header: _jump_to(header)), primary=False,
            )
            tk.Label(body, text=theme.RULE, bg=theme.BG, fg=theme.RED_DIM,
                     font=theme.mono(9)).pack(anchor="w")
            for item in section.items:
                if isinstance(item, Line):
                    fg = {"muted": theme.MUTED, "warning": theme.RED}.get(item.style, theme.TEXT)
                    label = tk.Label(body, text=item.text, bg=theme.BG, fg=fg,
                                     font=theme.mono(10), justify="left", anchor="w",
                                     wraplength=wrap_px[0])
                    label.pack(anchor="w", pady=(2, 0))
                    line_labels.append(label)
                elif isinstance(item, Button):
                    theme.neon_button(
                        tk, body, item.label, _run(item.label, item.on_click),
                    ).pack(anchor="w", pady=(4, 0))
        _reflow_strip()

    refresh_job: list = [None]
    rendered: list = [None, 0.0]   # [signature, monotonic time of last render]

    def _signature(sections: list[Section]):
        """What the window LOOKS like, as a comparable value. Rebuilding
        every _REFRESH_MS destroyed and repacked every widget, and the bare
        frame between the two painted as a white flash on all the
        clickables, twice a second of every second (Alex, 2026-08-31)."""
        return tuple(
            (s.title,
             tuple((i.text, i.style) if isinstance(i, Line)
                   else ("btn", i.label) for i in s.items))
            for s in sections)

    def _refresh() -> None:
        if state["closed"]:
            return
        try:
            snap = tray_mod._tray_snapshot(app)
            sections = build_settings_model(snap, app)
            sig = _signature(sections)
            now = time.monotonic()
            # Skip the rebuild when nothing visible changed -- but never for
            # more than 30 s: a Button's on_click is bound to snapshot-derived
            # arguments at build time, and a handler must not act on a
            # snapshot older than that even when its label never moved.
            if sig != rendered[0] or now - rendered[1] > 30.0:
                keep = canvas.yview()[0] if rendered[0] is not None else None
                _render(sections)
                rendered[0], rendered[1] = sig, now
                if keep:
                    root.after_idle(lambda y=keep: canvas.yview_moveto(y))
        except Exception:
            log.exception("settings window: refresh failed")
        refresh_job[0] = root.after(_REFRESH_MS, _refresh)

    _refresh()
    try:
        from . import ui_dispatch

        ui_dispatch.run_dialog(root)
    finally:
        _release_and_close()
