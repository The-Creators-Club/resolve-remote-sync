"""Companion config file handling.

Config lives at ~/.ccsync/config.toml (TOML, read with stdlib tomllib — see
SPEC.md's Companion App section). tomllib is read-only, so on first run we
write out DEFAULT_TOML_TEXT verbatim (a hand-maintained, commented template)
rather than round-tripping through a serializer. After that, users edit the
file directly; load_config() only ever reads.

DEFAULTS below is the single source of truth for keys + fallback values —
DEFAULT_TOML_TEXT should be kept in sync with it (see test_config.py, which
asserts the two agree on keys).
"""

from __future__ import annotations

import logging
import os
import re
import threading
import shutil
import sys

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - project targets 3.12
    import tomli as tomllib  # type: ignore[no-redef]

from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("ccsync.config")

# 0.7.0: the 2026-08-11 fix pass -- all 82 KNOWN_BUGS findings (both popup
# wedges, lane B stopped in managed mode, credentials off argv via
# WNetAddConnection2W, own-proxy audio -map, 8899 hardening, BPG gating) plus
# the ignoreDelete delete-protection retrofit, the /music/send endpoints
# reaching editors for the first time, and the parallel proxy generator
# (maxed-out while idle, demoted to one worker while Resolve runs;
# `proxy_gen_workers` overrides). See docs/bug-hunt-2026-08-11.md.
# 0.7.1: POST /ytdl/reveal on the 8899 loopback server -- clicking a row in
# the YouTube downloader page's download history opens that clip's folder in
# the editor's own file manager (Explorer/Finder), from a rel_path under the
# Projects root that the NAS-served page can send without knowing where this
# machine's tree is. Editors on an older build simply 404 on it.
# 0.7.2: every companion window (popups, tray dialogs) wears the NEW Creators
# Club mark in brand red instead of April's pre-composed icon.png -- the same
# white-on-transparent asset the tray already tints per status, so the taskbar,
# the title bar and the tray finally show one logo.
# 0.7.7: the recurring "Resolve is running but isn't accepting scripting
# connections" dialog (every resolve_scripting_warning_interval, default
# 300s) -- the only repeating warning here, for the only broken state the
# editor cannot see. Plus the R12 path-canon work reaching the fleet with a
# warning attached to it: 0.7.6 shipped the classification, this ships the
# thing that TELLS someone when the bridge those fixes depend on is dead.
# 0.7.10: the proxy ledger (proxy_history.py) -- a durable record of every
# proxy this machine has made, surviving restarts and upgrades that the
# in-process counters never did, plus per-clip percent/ETA parsed from
# ffmpeg -progress. Carries the 0.7.9 work too (requester-first ytdl, the
# pinned ffmpeg/deno sidecars, signed-in downloads), which was bumped but
# never built: the fleet goes 0.7.8 -> 0.7.10 and skips 0.7.9 entirely.
# 0.7.11: site-manifest support (site.py) -- the companion fetches
# GET /api/v1/site once per start and takes the SMB UNC (server_p_unc), the
# NAS Syncthing device ID and the rclone SFTP tuning (chunk size, concurrency,
# shell_type) from the server instead of built-in tenant literals; every
# compiled-in address/remote-name default is gone (dashboard_url and remote
# are blank until the installer sets them); derive_server_unc() learned the
# Synology /volumeN share convention. Same code now serves a TrueNAS or a
# Synology site (docs/SYNOLOGY_PORT_PLAN.md, 2026-08-17).
# 0.8.0: the commercial-readiness pass (docs/COMMERCIAL_READINESS.md,
# KNOWN_BUGS.md CR-1..CR-21, 2026-08-17). Behaviour an editor can see:
# pystray is gone -- the tray is our own tray_native.py (LGPL, CR-3); the
# 8899 loopback is origin-allow-listed and token-gated (CR-7 -- a companion
# whose dashboard_url is not the URL editors browse 403s Send-to-Resolve);
# the upgrade channel verifies an ed25519 signature before downloading and
# keeps a monotonic min_version floor (CR-6); lane B has a persisted circuit
# breaker, .ccsync-trash ages out, "Remove from this machine" is gated and a
# real halt exists (CR-11); every Resolve relink takes a save point + undo
# journal (CR-12); proxy gen has a free-space floor (CR-13); the wizard
# takes EULA acceptance and the companion gates its lanes on it (CR-5);
# YouTube features are dormant unless the site manifest enables them (CR-2);
# per-editor report tokens are preferred when present (CR-18); brand strings
# come from the site manifest (CR-16); crash reports are written locally
# (CR-19). Minor bump, not patch: the loopback contract and the signed
# channel are visible interface changes for the dashboard and the SPAs.
# 0.9.0: ingest -- an editor drags clips onto the b-roll page or tracks onto
# the music page and THIS machine does the work (docs/BROLL_INGEST_PLAN.md,
# docs/MUSIC_INGEST_PLAN.md, 2026-08-18). Sixteen new loopback routes
# (`/broll/ingest/*` and `/music/ingest/*`, eight each), the first PUT this
# listener has ever answered (octet-stream, per-file cap, streamed to
# staging), two orchestrators over one kind strategy (broll_ingest.py,
# music_ingest.py, ingest_kinds.py), the vendored local Qwen3-VL sidecar and
# the vendored CLAP audio tower as an ONNX artefact fetched once per machine,
# and a WorkProgressWindow the proxy generator now shares. Indexing takes
# precedence over proxy generation while a batch runs. New frozen
# dependencies: numpy, onnxruntime, xxhash (+35 MB). Also the Creators Club
# mark as the product default and a taskbar identity of our own (KNOWN_BUGS
# CR-25, CR-24). Minor bump, not patch: a whole new contract with both SPAs,
# and an editor on an older build 404s every route of it.
# 0.9.42: a site can have MORE THAN ONE machine wired to the NAS
# (docs/MULTI_BASE_RIG_PLAN.md WP0, 2026-08-19). `effective_mode()` answers
# "base" when EITHER the sign-in role or this machine's own config.toml says
# so; it used to be the role alone, and that role comes from the dashboard's
# admin list, i.e. from the PERSON. An office desktop working straight off
# the share, owned by someone who is not an admin, therefore reported
# "editor" while its lanes were correctly down -- and `machine_state.mode` is
# what the dashboard's queue exclusion reads, so it sat in [ QUEUED ] under a
# GETTING READY chip that could never clear. The tray icon is green on such a
# machine too: "sync is off" is its correct permanent state, not a warning.
# 0.9.51: the companion enumerates clips by reading Resolve's PROJECT
# LIBRARY (PostgreSQL on the NAS, or a disk library's SQLite Project.db)
# instead of walking them through the scripting API (docs/LIBRARY_WALK_PLAN.md,
# KNOWN_BUGS CR-81, 2026-08-26). The API walk of a 904-item multicam timeline
# took 11-14 s and Resolve serves scripting calls one at a time, so every
# other client on the machine queued behind it -- Timeline Cards' card click
# went 0.3 s -> 7 s. It was also blind: a multicam answers "" to
# GetClipProperty("File Path") and exposes nothing about its angles, so that
# timeline yielded 0-3 usable paths out of 904 where the library yields all
# 44. Now: library.py (pg8000 + zstandard, read-only, 5 s timeouts, every
# failure raising LibraryUnavailable), library-first walks in resolve_bridge
# with the API walk unchanged behind them, item dicts that carry
# media_pool_uid and no object so every native call site re-finds its clip on
# demand, and the one-argument GetClipProperty (0.1 ms against 12.5 ms) for
# the machines that will always fall back. New config: library_walk (false
# restores the old behaviour) and library_db_host/port/name/user/password for
# when Resolve's own answer is missing or wrong. New frozen dependencies:
# pg8000, zstandard. An editor sees nothing except a faster machine and,
# where a multicam hid them, offline clips the popup could not report before.
# 0.9.52: YouTube downloads on an editor's machine run ANONYMOUSLY first and
# pin no player client (KNOWN_BUGS CR-83, docs/YTDL_RESILIENCE_PLAN.md WP2/
# WP3/WP4/WP6, 2026-08-26). CR-80 flagged the signed-in Google account the NAS
# downloads as; the fleet half of it was worse, because every combination an
# editor's machine could be in was dead: `web_safari` (pinned by CR-39) returns
# no usable formats at all now, with or without cookies, and the jar the
# executor attached to EVERY argv hits the same account flag. Now: the pin is
# gone (DEFAULT_PLAYER_CLIENT = "", yt-dlp's own default set, with
# `ytdl_player_client` kept as an override); a clip is tried anonymously and
# the editor's cookies.txt is spent only on the one failure it answers, a bot
# check, with the preference sticky per job and the whole thing reversed on a
# flagged session; `cookies_used` follows the path that actually ran, so the
# tray warning can no longer be lit by an anonymous failure; "the page needs to
# be reloaded" joins ytdl_cookies.STALE_SIGNATURES with a tray line that says
# the session is being refused and downloads continue without it, NOT "sign in
# again"; and N identical clip failures in a row (`ytdl_max_identical_failures`,
# default 3, 0 disables) end this machine's turn and hand the rest of the job
# back to the server through the existing lease expiry, poking the yt-dlp
# sidecar once when the signature says the binary rather than the video. The
# other half of CR-83 is the dashboard's, 0.7.11: the fleet's yt-dlp floor was
# 2026.07.04, which is a version that cannot download at all.
# 0.9.61: fleet work can be asked for rather than waited for
# (docs/TIMELINE-CARDS-INTO-CCSYNC.md section 10, 2026-08-30). The person AT a
# machine can lend it for 30 minutes from the tray (`jobs_volunteer_minutes`,
# reported as `capabilities.volunteer_until`), an admin can mark a job forced
# and this loop claims it BY ID through a closed idle gate, and a whisper pass
# finally reports progress -- its stdout is read on a drain thread instead of
# being buffered until exit, so the fleet chip moves while the GPU works.
# 0.9.86 (2026-10-07): the prelaunch-review wave CR-362..CR-377 (companion
# halves of CR-366, CR-367, CR-370, CR-372, CR-373, CR-374, CR-375).
# 0.9.87 (2026-10-31): originals on request (docs/SELECTIVE_ORIGINALS.md
# section 12): the `lane_b_originals_down` lane, the Resolve menu scripts and
# their request inbox. Needs dashboard 0.7.77 for the `originals` key and the
# PUT route; against an older one it brings nothing down.
# 0.9.88 (2026-11-08): CR-383, the unopened-projects sweep (unopened_scan.py):
# every project in this machine's Resolve libraries is read for clips that
# exist only here, outside the tree, with a tray reminder every 30 minutes and
# `sync_guard.resolve_health.unopened_out_of_tree` on the report. Needs
# dashboard 0.7.78 to store and alert on it; deploy the dashboard first.
# 0.10.1 (2026-12-06): Send to Resolve for b-roll clips published in place
# from the projects tree (broll_server.insert_mounts: the "projects" share).
# Needs dashboard 0.7.82 to list such clips; older dashboards never send it.
VERSION = "0.10.1"

# The dashboard version this build needs to be talked to by (REL-4 / SYS-13,
# resilience sweep 2026-08-28). `tools/release.ps1` / `sign_release.py` copy
# it into the SIGNED release record as `requires_dashboard`, and a dashboard
# older than this never advertises this build to anyone and refuses to make it
# current -- which is "deploy the dashboard before the companions" enforced by
# the machinery instead of by a human remembering a rule that has caused
# CR-22, CR-27a, CR-49, CR-55, CR-83, CR-85 and CR-87.
#
# RAISE IT whenever this build reads something only a newer dashboard sends or
# stores; leave it alone otherwise. It is the dashboard version that must
# already be deployed, not the newest one that exists.
# 0.7.23 (force/volunteer, section 10, 2026-08-30): this build reads
# `commands.jobs.forced`, claims with `ids`, and reports
# `capabilities.volunteer_until` -- three fields an older dashboard neither
# sends nor stores. On an older one the tray's volunteer item would be a
# switch that changes nothing at all, which is worse than not offering it.
REQUIRES_DASHBOARD = "0.7.23"

CONFIG_DIR = Path.home() / ".ccsync"
CONFIG_PATH = CONFIG_DIR / "config.toml"

# The rclone remote name to use when nothing else supplies one -- NOT a
# tenant's name. The installers prefer the site manifest's `rclone_remote`
# (site.py) and only fall back to this, so a customer whose dashboard names
# the remote gets theirs and everybody else gets one neutral, predictable
# name instead of the studio's (2026-08-17).
NEUTRAL_REMOTE_NAME = "ccsync_sftp"

# Keys marked "addition" in the docstring/README are small, clearly-scoped
# extensions beyond SPEC.md's literal config list — see README.md's "SPEC
# deviations" section for the why on each.
DEFAULTS: dict[str, Any] = {
    "editor_name": "",
    "local_root": "",
    "canonical_prefix": "P:\\",
    # Must match the remote name the bootstrap installers write into
    # rclone.conf ($RemoteName / $REMOTE_NAME). It used to default to "nas",
    # which silently gave every fresh install a non-existent rclone remote,
    # and then to one customer's literal remote name -- a compiled-in tenant
    # identity (2026-08-17, docs/SYNOLOGY_PORT_PLAN.md WP0). BLANK now: the
    # installer/wizard writes it from the site manifest's `rclone_remote`,
    # falling back to NEUTRAL_REMOTE_NAME when the dashboard has none, and
    # validate_config() below refuses a blank one loudly.
    "remote": "",
    # ABSOLUTE path on the NAS. An SFTP session lands in the editor's home
    # directory, so a relative value resolves under ~/ (e.g.
    # /var/services/homes/<editor>/<tree> on a Synology) and silently
    # misses the real project tree. Left blank so a fresh install trips
    # validate_config() instead of quietly syncing into the wrong place.
    "remote_root": "",
    # OPTIONAL second rclone remote that lane B (and every other path that
    # only COPIES the tree down to this machine) reads from instead of
    # `remote` -- the 2026-09-25 trial of a read-only WebDAV tunnel for one
    # remote editor (docs/TRANSFER_SPEED.md 6b, docs/CONFIG.md). Blank is
    # today's behaviour exactly. Anything that writes or deletes on the
    # server keeps `remote`. See sync/rclone_lane.py: down_route.
    "remote_down": "",
    # The tree's path ON `remote_down`. Blank means "same as remote_root";
    # a tunnel that serves the tree as its root needs "/".
    "remote_down_root": "",
    "projects": [],
    # The project new editor media gets filed into (popup destinations are
    # prefixed with this) — rel path under local_root, e.g. "Projects/2025/FF4/Nuclear".
    "active_project": "",
    "poll_interval": 3,
    # SPEC.md lists a single `scan_interval` but gives Lane A and Lane B
    # different defaults (300s / 120s) — split into two keys (addition).
    "scan_interval_up": 300,
    "scan_interval_down": 120,
    # Lane B skips proxies whose mtime is newer than this, so a proxy the
    # Blackmagic Proxy Generator is still writing on the NAS is not shipped
    # truncated (see sync/rclone_lane.py: LANE_B_MIN_AGE_SECONDS). 0 = off.
    "lane_b_min_age_seconds": 120,
    # -- lane B circuit breaker + trash retention -------------------------
    # COMMERCIAL_READINESS.md item 9 (2026-08-17). rclone's own
    # --max-delete 100 / --max-delete-size 20G bounds ONE pass; these bound
    # the SEQUENCE, and stop lane B outright until an operator resumes it
    # from the tray. Documented commented-out in both templates for the same
    # reason the transport tuning is: writing them into every first-run file
    # pins them, so a later re-tune would reach nobody.
    # See sync/lane_guard.py for what each one measures.
    "lane_b_max_deletes_per_pass": 50,
    "lane_b_max_delete_fraction": 0.25,
    "lane_b_remote_shrink_fraction": 0.5,
    # Lane B stands down (PAUSED, never error) while the sync drive has less
    # than this much free (SYS-5 / SYNC-7, resilience sweep 2026-08-28). It
    # starts again on its own at twice the floor, or when someone uses the
    # tray's "Resume proxy download". 0 disables the floor entirely.
    "lane_b_min_free_bytes": 20 * 1024**3,
    # The `.ccsync-trash` window. Its own reversal of an older decision (the
    # trash used to be kept forever); the breaker is what makes a bounded
    # window safe -- and prune_trash refuses to run at all while it is
    # tripped. 0 disables the age rule / the size cap respectively.
    "trash_max_age_days": 14,
    "trash_max_bytes": 50 * 1024**3,
    "trash_prune_interval_seconds": 6 * 3600,
    # Debounce window for the Lane A watchdog file events (addition; SPEC.md
    # says "10s debounce" for lane A but doesn't name a config key for it).
    "watch_debounce_seconds": 10,
    "transfers": 4,
    # -- transport tuning (see sync/rclone_lane.py: RcloneTuning) ----------
    # Every one of these disables its flag when set to "" (strings) or 0
    # (ints), so any single knob can be reverted from config.toml without a
    # code change. Defaults are the measured-good values from the round-2
    # performance work, not rclone's own defaults.
    #
    # rclone's SFTP backend has NO multi-thread upload, so one 40 GB BRAW
    # rides a single SSH stream whose in-flight window is
    # sftp_chunk_size x sftp_concurrency. At rclone's 32Ki x 64 that window
    # is 2 MiB, i.e. a hard per-file ceiling of window/RTT -- ~14 MB/s at
    # 150 ms, which is the ~60 mb/s class ceiling this project exists to
    # beat. 255Ki x 64 is a 16.3 MiB window (AUDIT_2 P1).
    #
    # THE SITE CAN OVERRIDE THIS, and on some NAS platforms it must
    # (_SITE_CONFIG_KEYS): a chunk above 64Ki needs the limits@openssh.com
    # extension, which DSM 7.2's OpenSSH 8.2p1 does not have -- 255Ki there
    # truncates every download at 539,000,832 bytes rather than failing
    # (Synology spike 6, 2026-08-17). An explicit value in config.toml still
    # wins over the site's.
    "sftp_chunk_size": "255Ki",
    "sftp_concurrency": 64,
    "sftp_connections": 16,
    "checkers": 16,
    # The same two for a lane A run that only RE-CHECKS a project nobody has
    # written to since its last clean run (2026-11-05). 0 = the normal value.
    "sftp_connections_verify": 4,
    "checkers_verify": 4,
    # rclone verifies size AND hash after every transfer when a common hash
    # exists; with shell_type=unix it gets MD5 by running `md5sum <path>` on
    # the NAS, so the NAS RE-READS every file it just received or sent
    # (AUDIT_2 P2). Set false to restore post-transfer hash verification.
    "rclone_ignore_checksum": True,
    # Upload newest first (an editor wants today's card ingest to land);
    # download smallest first (many small proxies beat one huge one for
    # perceived progress). "" disables ordering.
    "order_by_up": "modtime,descending",
    "order_by_down": "size,ascending",
    # Lanes A and B are opposite directions and the link is full duplex, so
    # serializing them left one direction idle for the whole of the other's
    # run (AUDIT_2 P7). Set false to go back to strictly-serial passes.
    "concurrent_lanes": True,
    # clone_directory_tree is fully redundant once the structure exists;
    # running it every pass was three full destination traversals per
    # project per pass (AUDIT_2 P10). 0 disables the periodic re-clone.
    "structure_clone_every_n_passes": 10,
    # "none" = leave every selected Syncthing folder unpaused (lane C then
    # runs continuously alongside A/B); "rotate" = the original
    # pause-all-but-current scheme, which cost N(N-1) config commits and a
    # full rescan per unpause, and could leave a project's small files
    # unsent for ~50 minutes (AUDIT_2 P4).
    "lane_c_pause_scheme": "none",
    "lane_c_max_folder_concurrency": 2,
    # Killed uploads leave <name>.partial on the NAS and lane A never
    # deletes, so they accumulate forever (AUDIT_2 P8). This only REPORTS
    # them. 0 disables the scan.
    "orphan_scan_every_n_passes": 20,
    # Express lane A: a watchdog event uploads just that file immediately
    # instead of waiting for the sequencer to rotate round to its project,
    # which took minutes at best and a whole pass at worst (AUDIT_2 P9/C-2).
    # Upload-only (copy --ignore-existing with an explicit file list), so it
    # runs alongside the periodic pass without a delete verb between them.
    "express_upload_enabled": True,
    # Window over which watchdog events are batched. Falls back to
    # watch_debounce_seconds, which managed mode otherwise ignored entirely.
    "express_debounce_seconds": 10.0,
    # Paths per window; a bigger burst (a card ingest) is left to the
    # periodic pass rather than shipped as one enormous express run.
    "express_max_batch": 200,
    # A lane A turn that runs out of project_rotation_seconds with files
    # still uploading lets them finish in the background and moves on, so
    # one big original on a thin uplink no longer holds every other upload
    # and download behind it (2026-09-26, sync/rclone_lane.py "the
    # hand-off"). false = the rotation waits for them, as before.
    "lane_a_handoff_enabled": True,
    "syncthing_url": "http://127.0.0.1:8384",
    "syncthing_api_key": "",
    # Restart a dead local Syncthing (SYNC-17, 2026-08-18). Nothing else on
    # an editor machine does: the Windows Run key fires at LOGON and never
    # again, and a session that ends takes the daemon with it -- one editor
    # spent eighteen hours with lane C carrying nothing and the dashboard
    # green. false leaves the engine alone; lane C still reports the error.
    # See sync/syncthing_supervisor.py.
    "supervise_syncthing": True,
    # Relaunch the companion after a death nobody asked for -- a native abort
    # (CR-93's Tcl_Panic), an access violation -- by way of a second copy of
    # the exe that waits on this one's process handle (supervisor.py). A Quit,
    # a Stop-Process, a self-upgrade and a crash-looping build all read as
    # deliberate and are never fought. Windows frozen builds only.
    "supervise": True,
    # The server tree's SMB path for the tray's "Grade from server
    # originals" P: swap (drive_swap.py). Empty = take it from the cached
    # site manifest's smb_unc (_apply_site_manifest), else derive it from
    # dashboard_url + remote_root (app._server_p_unc), so the feature is on
    # fleet-wide by default; set a UNC to override both, "off" to disable.
    "server_p_unc": "",
    # Expected Syncthing folder ID per entry in `projects` (addition; needed
    # to fulfil "verify the expected folder ID ... is configured + shared").
    # Leave empty to skip the folder-id check for a project.
    "syncthing_folder_ids": [],
    "rclone_path": "rclone",
    "log_path": "~/.ccsync/companion.log",
    "log_level": "INFO",
    # Crash reports (addition; COMMERCIAL_READINESS.md item 13, 2026-08-17).
    # crash_report.py ALWAYS writes ~/.ccsync/crashes/<ts>.json locally -- no
    # switch, no network, that is just a better log tail. These two keys govern
    # only the OPT-IN network sender, and both are required: `true` with no DSN
    # sends nowhere, because there is no vendor endpoint compiled in. The
    # sender also needs `sentry_sdk`, which the frozen build does not ship.
    "crash_reporting": False,
    "crash_dsn": "",
    # Dashboard reporter (addition; not in SPEC.md's config list) -- posts
    # lane statuses to a server-side dashboard so an admin can see editor
    # health without remoting in. It used to default to ONE deployment's
    # tailnet address, which meant a companion nobody had configured tried to
    # phone that home (2026-08-17, docs/SYNOLOGY_PORT_PLAN.md WP0). BLANK now:
    # a companion with no dashboard_url talks to nothing at all, and the
    # installer/wizard writes the site's own URL here. "" also stays the
    # documented way to disable reporting entirely (the reporter thread isn't
    # even started) -- see validate_config, which says so out loud when
    # require_login is on.
    "dashboard_url": "",
    "dashboard_token": "",
    # The PER-EDITOR fleet token, if this machine has been handed one
    # (COMMERCIAL_READINESS.md item 15, 2026-08-17). Blank = fall back to the
    # shared `dashboard_token` above. Wherever both exist this one wins --
    # identity.preferred_report_token owns the precedence, and the tray's
    # sign-in never overwrites it.
    "report_token": "",
    # Login gate (addition; see identity.py): when true, the companion will
    # not start sync lanes/the sequencer, nor report under an identity,
    # until the editor signs in (tray "Sign in...") with their TrueNAS
    # username+password and the dashboard verifies it. The watcher, popup
    # fixer, and tray itself still run pre-sign-in so the editor can sign
    # in in the first place. Set false to fall back to the old
    # trust-editor_name-blindly behavior.
    "require_login": True,
    "dashboard_report_interval": 60,
    # Faster report cadence used while any sync lane is actively syncing, so
    # the dashboard's live transfer progress feels responsive (addition;
    # see reporter.py's _select_interval). The heavier local_manifest/
    # media_tree payload sections still only go out at most every
    # dashboard_report_interval seconds even on these fast ticks.
    "dashboard_report_interval_active": 5,
    # How often manifest.ManifestCache rescans local_root for the local
    # disk media manifest (addition; see manifest.py). Runs on its own
    # background thread -- never scanned inline on a report tick.
    "manifest_refresh_interval": 300,
    # How often app.CompanionApp rescans the Resolve media pool for the BIN
    # tree reported as "media_tree" (addition; see app.py:get_media_tree).
    # Runs on its own background thread -- never scanned inline on a report
    # tick.
    "media_tree_refresh_interval": 120,
    # Managed mode (addition; active only when dashboard_url is set): the
    # dashboard decides WHICH projects this editor has and in what order,
    # and the sequencer (sync/sequencer.py) syncs them one at a time rather
    # than the whole tree continuously. selection_poll_interval controls
    # how often the sequencer re-fetches that ordered list; how long it
    # waits for a project's Lane C (Syncthing) sync to settle before moving
    # on regardless; and how long it idles between full passes once every
    # selected project is caught up.
    "selection_poll_interval": 60,
    "project_rotation_seconds": 600,
    "sequencer_idle_seconds": 60,
    # CR-319 (2026-09-24): a project whose proxy download (lane B) ran out of
    # its project_rotation_seconds budget with files left gets another turn
    # at once, instead of waiting a whole round, while every OTHER ticked
    # project's last turn (started within this many seconds) found nothing
    # to fetch or upload. A quiet project's next turn then starts at most this
    # long plus two of the busy project's turns after its last one (at the
    # defaults: the busy project goes twice per round). 0 = off.
    "lane_b_idle_recheck_seconds": 600,
    # Lane A's clean-project skip (2026-11-05): a project with no local
    # change since a lane A run that checked everything and found nothing is
    # not re-listed on the NAS every pass, only re-checked at least this
    # often (seconds). 0 = run lane A on every turn, as before.
    "lane_a_verify_seconds": 7200,
    # How long selection.SelectionClient may serve the last dashboard
    # response from memory before going back to the network, and the longer
    # TTL for the sticky project_roots destination mapping. Both were read
    # via cfg.get(..., 30/300) with no entry here, in the template, or in
    # validate_config -- undiscoverable, and a hand-edited string raised
    # inside SelectionClient.__init__ i.e. inside CompanionApp construction,
    # which on the windowed exe means no tray and no log line (the same
    # class as S-10/CORE-M4).
    "selection_fetch_ttl": 30,
    "project_roots_ttl": 300,
    # False on the base rig (direct LAN access to the NAS): it reads proxies
    # straight off the share, so mirroring them locally is pure waste.
    "lane_b_enabled": True,
    # False = never repoint a clip's proxy attachment at the synced copy in
    # the tree. On by default: a project built elsewhere carries absolute
    # proxy paths (G:\Temp Transfer, F:\Resolve Renders in Place, the base
    # rig's legacy T:) that exist on no editor's machine, and an explicit
    # stale path beats SPEC.md:40's adjacent-Proxy auto-link -- so the clip
    # goes Media Offline next to a perfectly good proxy. See proxy_relink.py.
    "proxy_relink_enabled": True,
    # -- missing-proxy notifier + ffmpeg proxy generator -------------------
    # False = never mention proxy gaps. On by default, on every machine: lane
    # B is the only path that carries video DOWN to the rest of the fleet and
    # it only carries **/Proxy/**, so an original with no sibling
    # <dir>/Proxy/<stem>.mov|.mp4 is invisible to everyone but the machine it
    # sits on -- and until this existed, nothing told anyone. Telling costs
    # nothing and never touches a byte.
    "proxy_notify_enabled": True,
    # TRI-STATE, and None is the interesting value: absent/None derives
    # `not lane_b_enabled` (on where the result lands on the NAS, off where
    # lane B would sweep it away), true/false is obeyed verbatim. See
    # proxy_generation_enabled() for the whole reason.
    "proxy_gen_enabled": None,
    # Never bundled with the companion (80-120 MB on every upgrade). Since
    # 2026-08-16 the sidecar (sidecar_tools) installs a pinned static
    # ffmpeg+ffprobe into the tools dir when local YouTube downloads are on,
    # and the bare default name falls back to it behind PATH -- so "ffmpeg"
    # resolves on a fresh editor machine too. An explicit path is the
    # editor's own install and is never touched. Absent everywhere just
    # means notifier-only.
    "ffmpeg_path": "ffmpeg",
    # A SECOND full tree walk on top of manifest.ManifestCache's, hence a lazy
    # cadence; the tray's "make them now" forces one immediately.
    "proxy_scan_interval": 900,
    # Seconds away from keyboard/mouse before encoding may start. Encoding
    # stops the instant the user returns -- the scan and the notification are
    # not gated on this at all.
    "proxy_gen_idle_seconds": 300,
    # Settle window: a file still being copied off a card has a fresh mtime.
    # Same idea and the same number as lane_b_min_age_seconds above.
    "proxy_gen_min_age_seconds": 120,
    # Ceiling, not a target -- a 720p original is never upscaled.
    "proxy_gen_max_height": 1080,
    # Matches the FF4-era Resolve-generated proxies the fleet already carries,
    # so a generated proxy and an inherited one look the same in a timeline.
    # Validated by coerce_bitrate(); garbage is logged and ignored.
    "proxy_gen_bitrate": "7M",
    # Attempts on one file before it is skipped for the rest of the session.
    # Deliberately in-process only: a blacklist persisted to disk turns a
    # transient GPU failure into a permanent one.
    "proxy_gen_max_failures": 3,
    # -- item 9's data-safety gates (COMMERCIAL_READINESS.md, 2026-08-17) ---
    # Free space the generator keeps clear on the volume it writes to,
    # whichever of the two is LARGER. Proxies land next to their originals,
    # i.e. on the volume every sync lane and Resolve's own cache share, so
    # filling it stalls far more than proxy generation. 0 disables the gate.
    "proxy_gen_free_space_floor_gb": 20,
    "proxy_gen_free_space_floor_pct": 5,
    # Gap between the two (size, mtime) samples that decide a source has
    # stopped growing. The scan's own sample usually supplies the first one,
    # so this is only waited out for a clip encoded outside a scan. 0 = one
    # sample (the pre-2026-08-17 behaviour; not recommended).
    "proxy_gen_stability_seconds": 5,
    # Rehearsal switches. Both report what WOULD be done and change nothing:
    # `proxy_dry_run` for the generator, `fixer_dry_run` for FIX ALL's copy +
    # relink -- the two largest destructive actions the companion takes, and
    # until 2026-08-17 the only ones with no way to be rehearsed.
    "proxy_dry_run": False,
    "fixer_dry_run": False,
    # How long before the same "clips have no proxy" toast may appear again.
    # A day, so restarts don't re-nag about a gap already decided about.
    "proxy_notify_cooldown_seconds": 86400,
    # Off by default: the idle gate already covers a Resolve the user is
    # sitting in front of. On for a machine that leaves UNATTENDED renders
    # going, which idleness cannot see (it looks exactly like being away).
    "proxy_gen_skip_while_resolve_running": False,
    # -- b-roll ingest (docs/BROLL_INGEST_PLAN.md, 2026-08-18) -------------
    # Drag clips onto the dashboard's b-roll page and THIS machine indexes
    # them: ffmpeg, then a local Qwen3-VL, then rclone to the NAS. On by
    # default and still inert on every machine nobody drops anything on --
    # the orchestrator claims nothing until a batch is handed to it.
    "broll_ingest_enabled": True,
    # Seconds away from keyboard/mouse before a batch in "only when idle"
    # mode may crunch. Defaults to the proxy generator's number because it is
    # the same judgement about the same machine; a batch run in FOREGROUND
    # mode ignores this gate entirely (owner review (b)).
    "broll_ingest_idle_seconds": 300,
    # Stand down while Resolve is open. TRUE here where the proxy
    # generator's equivalent is false: this feature wants 4-12 GB of VRAM for
    # llama-server, which is exactly what a Resolve timeline is using.
    # Idle-mode batches only -- foreground means the editor asked for it now.
    "broll_ingest_skip_while_resolve": True,
    # Free space kept clear where clips are staged. Same floor and the same
    # reasoning as proxy_gen_free_space_floor_gb: staging is inside the tree.
    "broll_ingest_free_space_floor_gb": 20,
    # How many ffmpeg children one batch may run at once. Two, not four: the
    # describe stage owns the GPU and a wide encode beside it just makes both
    # slower.
    "broll_ingest_max_concurrent_ffmpeg": 2,
    # Override for where clips are staged. Blank = inside the archive
    # (<local_root>/Assets/B-roll Archive/.ingest). The BASE RIG needs this:
    # its local_root IS the NAS share, so staging there pushes every original
    # over SMB twice.
    "broll_ingest_staging_dir": "",
    # How long a FINISHED batch's staging directory is kept before the ingest
    # tick deletes it (MEDIA-3, resilience sweep 2026-08-28). Seven days is
    # what docs/BROLL_INGEST_PLAN.md has promised since the feature shipped,
    # and nothing implemented it: every batch left its originals, proxies,
    # posters and frame sheets inside the archive for ever until the drive's
    # own free-space floor refused the next drop. The music kind reads
    # `music_ingest_staging_retention_days` and falls back to this number.
    "broll_ingest_staging_retention_days": 7,
    # Hand the BRAW/R3D/CRM gap to the Blackmagic Proxy Generator once the
    # ffmpeg queue is empty (see bpg.py). Tri-state like proxy_gen_enabled:
    # None derives "wherever this machine generates proxies AND has BPG
    # installed", which is the base rig and nowhere else.
    "bpg_enabled": None,
    # Make BRAW proxies HERE with ffmpeg-braw, the studio's own FFmpeg fork
    # with a BRAW decoder (braw_tools.py, 2026-12-04), instead of leaving them
    # to BPG. Off by default because the decoder is experimental; switched on
    # from Settings, which offers to download the pinned build. Only ever
    # takes effect where this machine generates proxies at all, and only for
    # .braw (R3D/CRM still go to BPG). A machine where the build cannot run
    # (not installed, no NVENC) keeps handing BRAW to BPG exactly as before.
    "braw_proxies_ffmpeg": False,
    # "" = the managed copy in the tools dir (<tools>/ffmpeg-braw/). A path
    # here is the editor's own ffmpeg-braw build, used as given.
    "braw_ffmpeg_path": "",
    # "" = auto: decode and scale on the GPU (Vulkan) where the build has
    # that path, the CPU as the retry. Measured 2026-12-05, a 33 s PYXIS 6K
    # clip to a 1080p proxy: 3.4 s on the GPU (half-size decode), 28-39 s on
    # the CPU at full size. "vulkan" = GPU only, "cpu" = never the GPU.
    # NVENC is the encoder either way.
    "braw_ffmpeg_hwaccel": "",
    # "" = find it at Resolve's install path. BPG is not a separate binary;
    # this is Resolve.exe, launched with -pg.
    "bpg_path": "",
    # Add the folders holding unproxied BRAW/R3D/CRM to BPG's own watch list
    # before starting it. On by default because the alternative is what the
    # base rig did for months: start a watcher whose list was empty, three
    # times a day, and never close the gap (bpg.py fact 3, 2026-08-13).
    # Additive only -- an entry the editor added is never removed or rewritten,
    # and the file is backed up once before the first change.
    "bpg_manage_watch_folders": True,
    # Press Start in BPG's window once it is up. Its queue does NOT start
    # itself and there is no flag for it (fact 4), so a False here means an
    # editor has to click Start by hand for anything to encode.
    "bpg_autostart": True,
    # "" = %APPDATA%\Blackmagic Design\... . An override for a machine whose
    # BPG keeps its settings somewhere else; nothing in the fleet needs it yet.
    "bpg_settings_path": "",
    # -- YouTube auto-import (youtube_import.py) ---------------------------
    # False = never import downloaded YouTube clips into Resolve. On by
    # default: the dashboard's YouTube page downloads into
    # <project>/Youtube/<term>/, sync delivers it, and without this the editor
    # has to find the folder and drag it in -- which is the whole point of
    # having asked for the clips from inside the system. Reads the tree and
    # the media pool; never moves, renames or deletes a file.
    "youtube_import_enabled": True,
    # How often (seconds) the open project's Youtube folder is re-listed. A
    # one-level listdir per term folder, not a tree walk, so this can be
    # eager compared with proxy_scan_interval -- clips arrive while the editor
    # is sitting there waiting for them.
    "youtube_import_scan_interval": 60,
    # Settle window: same idea and the same number as
    # proxy_gen_min_age_seconds. A file rclone/Syncthing is still writing has
    # a fresh mtime, and importing half a video makes an offline clip.
    "youtube_import_min_age_seconds": 120,
    # Files handed to Resolve in one call, per term folder, per cycle. This is
    # what bounds how long the import holds _API_LOCK -- the watcher polls
    # every 3 s behind it -- so a 300-clip drop arrives over several cycles
    # instead of freezing the tray for one long one.
    "youtube_import_batch_limit": 20,
    # Attempts on one file before it is left alone for the rest of the
    # session. In-process only, exactly like proxy_gen_max_failures: a refusal
    # remembered on disk turns one bad evening into a file that never imports
    # again. Resolve being closed or the project having changed is a STATE,
    # not a failure, and never counts against this.
    "youtube_import_max_failures": 3,
    # -- local YouTube downloads (ytdlp_manager.py) ------------------------
    # False = this machine never downloads YouTube clips itself; the dashboard's
    # server-side worker does it, exactly as it always has. On by default (plan
    # §13 Q3: absent means opted in) -- the requester's own residential IP is
    # what YouTube is least hostile to, and clips born on the requester's
    # machine reach them with no NAS round trip. The key exists for an editor on
    # a metered or tethered link. With it false the sidecar manager below does
    # NOTHING: no binary is downloaded, nothing is checked, no thread starts.
    "ytdl_local_downloads": True,
    # "" = the companion manages its own yt-dlp under
    # %LOCALAPPDATA%\ccsync\tools (macOS: ~/Library/Application Support/ccsync/
    # tools), installing it once and letting `yt-dlp --update-to nightly`
    # keep it current (daily, from the nightly channel since CR-361) --
    # yt-dlp needs updating every few weeks (YouTube breaks it deliberately)
    # and the companion's own release cadence is months for some machines, so
    # the downloader must not be bundled with it. Set this to a yt-dlp you
    # manage yourself (a brew install, a nightly) and the companion only ever
    # READS its version: it never installs over it and never runs -U against it.
    "ytdlp_path": "",
    # How old this machine's managed yt-dlp may get before the companion
    # updates it on its OWN initiative, whatever the dashboard's floor says
    # (YT-1, resilience sweep 2026-08-28). yt-dlp versions are release dates,
    # so the age is measurable locally -- which matters because the floor is a
    # constant in a dashboard release, and CR-80/CR-83 were both "the whole
    # fleet cannot download and every companion logs `current` nightly". 0 or
    # negative switches the rule off. Never applies to `ytdlp_path`: a yt-dlp
    # an editor manages is theirs. Since CR-361 (2026-10-05) the binary asks
    # the yt-dlp NIGHTLY channel for an update every day whatever its age;
    # this number only decides when a check that fails is reported as stale,
    # and 0 still turns every self-initiated update off.
    "ytdlp_max_age_days": 21,
    # A Netscape cookies.txt exported from a signed-in YouTube session, or "".
    # Set = the local downloader sends it (yt-dlp --cookies), which is what
    # lets an editor's machine pass the bot check and download age-gated
    # clips instead of falling back to the server (2026-08-16). Deliberately
    # a FILE, never --cookies-from-browser: Chrome's app-bound encryption
    # defeats live-browser extraction on Windows, and reading a browser
    # profile the editor is using rotates the session out from under them.
    # Export it from a private window and DON'T use YouTube in that session
    # afterwards (docs/YTDL_LOCAL_DOWNLOAD.md). Absent = anonymous local
    # downloads, exactly as before -- fine for public clips, and age-gated
    # ones fall back to the server (which has its own signed-in cookies).
    "ytdl_cookies_file": "",
    # How many HLS/DASH fragments a local YouTube download fetches at once
    # (yt-dlp -N; CR-74's server fix, applied to the companion 2026-08-25).
    # web_safari serves HLS, and one fragment at a time runs at the pace
    # YouTube gives one connection -- 3-4 MiB/s on a long clip against 53
    # MiB/s with six in flight, measured. Bounded 1..16 by the executor; 1
    # is the old behaviour.
    "ytdl_fragment_jobs": 6,
    # False = leave Resolve's LUT directory alone. On by default: syncing the
    # shared LUT library to <local_root>/Assets/Luts accomplishes nothing on
    # its own, because Resolve reads LUTs from its own fixed directory and
    # from nowhere else. The companion turns that directory into a link to
    # the library (merging anything only this machine had into it first, and
    # keeping the original renamed aside). See luts.py.
    "lut_sync_enabled": True,
    # Where Resolve's OWN LUT directory is -- the one "Open LUT Folder"
    # drops a LUT into, and so where strays collect. Blank = the platform
    # default (%PROGRAMDATA%\Blackmagic Design\DaVinci Resolve\Support\LUT on
    # Windows, /Library/Application Support/... on macOS). Only needed for a
    # non-standard Resolve install.
    "resolve_lut_dir": "",
    # logic-resolve-3 (2026-09-25): extra top-level folder or file names in
    # Resolve's LUT directory to treat as FACTORY content, comma-separated
    # and case-insensitive, on top of luts.RESOLVE_FACTORY_LUT_NAMES. A
    # factory folder is never offered by Share LUTs; a Resolve build that
    # ships a vendor folder the list does not know would otherwise be offered
    # to every editor, forever. Blank = the built-in list only.
    "resolve_factory_luts_extra": "",
    # The exact string written into Resolve's LUT Locations list. Blank =
    # the canonical P:\Assets\Luts on Windows (identical on every editor's
    # machine, which is what keeps a LUT reference portable) and the real
    # local path on macOS, which has no P:.
    "lut_location_override": "",
    # False = never re-scan Resolve's LUT list behind the editor's back.
    # On by default: Resolve reads its LUT locations ONCE at startup, so an
    # editor who opens it before P: has finished mapping loses the shared
    # library for that whole session while the preference still reads
    # correctly -- the symptom is "LUTs missing" plus a per-frame "Failed to
    # read Shaper LUT" in Resolve's log. See luts.stale_lut_index().
    "lut_index_repair_enabled": True,
    # Resolve's own log, which is where that startup miss is visible. Blank =
    # the platform default. Only needed for a non-standard install.
    "resolve_log_override": "",
    # False = leave Resolve's gallery where it is. On by default: Resolve
    # derives the gallery directory from a media storage entry, which is a
    # different disk on every machine, and machines sharing a project
    # database are expected to agree -- that disagreement is the "stills
    # location is not the same" complaint at launch. See stills.py.
    "stills_sync_enabled": True,
    # How often the LUT link is re-checked, seconds. Not once-at-startup: a
    # Resolve UPGRADE deletes the link and writes a fresh factory LUT
    # directory in its place, silently detaching that machine from the shared
    # library until someone noticed. Steady state is one lstat.
    "lut_check_interval": 900,
    # False = shut down silently even mid-upload. On by default: Windows'
    # own "this app is preventing you from shutting down" screen carries the
    # warning, and the editor keeps a "Shut down anyway" button. Nothing is
    # lost either way -- but rclone cannot resume an SFTP upload, so the
    # file in flight restarts from zero. See shutdown_guard.py.
    "shutdown_warning_enabled": True,
    # False = let the machine idle into sleep mid-upload. On by default:
    # sleep sends no WM_QUERYENDSESSION, so the shutdown warning above never
    # sees it, and an overnight upload is likelier to die this way than to
    # be switched off deliberately. Holds the SYSTEM idle timer only -- the
    # screen still blanks -- and cannot stop a deliberate Start -> Sleep or
    # a closing lid. See shutdown_guard.py.
    "keep_awake_while_syncing": True,
    # The liveness bound BOTH power guards above apply before a lane counts
    # as a reason to stay on (shutdown_guard.PendingTracker). A lane reports
    # "syncing" from a NEED COUNT, not from bytes arriving, so without these
    # a NAS that went away overnight held the idle timer forever and put
    # "still syncing" on every shutdown screen with nothing in flight.
    #
    # keep_awake_stale_seconds: how long a lane may report the SAME backlog
    # -- no change in state/queued/bytes/last_sync -- before it is treated as
    # stalled rather than transferring. Too low and a slow single-file
    # transfer whose counters tick rarely reads as stalled; too high and a
    # dead link keeps the machine awake for that long after every drop.
    "keep_awake_stale_seconds": 180.0,
    # keep_awake_max_hold_seconds: the backstop staleness cannot see -- a
    # lane whose numbers churn but never finish (rclone wedged in SFTP
    # retries). After this much CONTINUOUS blocking both guards stand down
    # until the lanes actually settle. Raise it on a machine that genuinely
    # uploads for longer than this in one unbroken run.
    "keep_awake_max_hold_seconds": 8 * 3600.0,
    # How often to remind an editor whose external sync drive was unplugged
    # with work still to go (CR-92, drive_reminder.py). The first warning
    # at the moment the drive goes is unconditional; this is the cadence of
    # the "still disconnected, plug it back in to finish syncing" balloons
    # after it, for as long as the drive stays out. 0 = first warning only.
    "drive_reminder_minutes": 30.0,
    # How often to read EVERY project in this machine's Resolve project
    # libraries for clips that are only on this computer (CR-383,
    # unopened_scan.py). The out-of-tree popup sees only the project open in
    # Resolve here, so a project nobody opens kept 45 Desktop music clips
    # offline on every other machine for over a week with nobody told. While
    # one is found the tray reminds every 30 minutes. 0 = off.
    "unopened_scan_minutes": 30.0,
    # Warn when the open Resolve timeline uses VP9 source media, which Resolve
    # Studio cannot render at full resolution (CR-380, 2026-11-01,
    # vp9_guard.py). ON by default; false stops the checks and the popup.
    "vp9_guard": True,
    # False = no sync lanes at all: the machine works directly off the NAS
    # share (base rig). The companion still runs the timeline watcher, popup
    # fixer, and dashboard reporter; lanes report idle with a "disabled"
    # detail instead of running.
    "sync_enabled": True,
    # False = never show the media-outside-tree popup (base rig: all raw
    # media legitimately lives outside/next to the tree, so the popup is
    # noise there). Out-of-tree clips are still logged.
    "popup_enabled": True,
    # False = never warn that Resolve is running with its scripting server
    # dead. On by default, and it REPEATS (every
    # resolve_scripting_warning_interval seconds) unlike everything else
    # here: the editor cannot see this state -- Resolve is on screen looking
    # normal while every companion feature that needs it is silently gone --
    # and it never heals on its own (Resolve does not retry a script server
    # that failed at launch). Cost an editor a full session, 2026-08-12.
    "resolve_scripting_warning": True,
    # Seconds between those warnings, and also how long the state must have
    # held before the FIRST one -- Resolve's script server takes a moment to
    # come up, and a dialog three seconds into every Resolve launch teaches
    # editors to dismiss the one warning that matters. 0 or less switches it
    # off, same as the flag above.
    "resolve_scripting_warning_interval": 300,
    # False = don't restart the companion when the Resolve it was connected
    # to exits. On by default (added with the 2026-08-12 fixes): fusionscript
    # keeps process-global IPC state, and a stale client can wedge the NEXT
    # Resolve session's scripting server for every client on the machine --
    # the state the warning above exists to report. The safe moment to shed
    # it is while Resolve is down. See app._maybe_recover_stale_bridge.
    "bridge_auto_restart": True,
    # False = don't serve the b-roll web UI's "Send to Resolve" button. On by
    # default: that button is what the b-roll library is FOR from an editor's
    # seat, and it used to require a SECOND tray app (the standalone
    # broll-companion, absorbed here and retired 2026-08-10) that nobody kept
    # upgraded. Failing to take the port is never fatal to anything else --
    # see broll_server.start().
    "broll_server_enabled": True,
    # The port the b-roll web page's JS calls. Pinned on the page's side too
    # (broll/web/static/app.js's COMPANION_URL), so moving it here alone just
    # switches the feature off.
    "broll_server_port": 8899,
    # How long (seconds) a dismissed-without-acting out-of-tree clip is
    # snoozed before the passive watcher will pop it again (addition; see
    # app.py's _popup_snooze). Was previously read via cfg.get(..., 300)
    # with no entry here/in the template/validate_config, so it was
    # undiscoverable and a bad hand-edited value raised inside __init__
    # before logging existed (see S-10).
    "popup_snooze_seconds": 300,
    # Machine role: "editor" (default -- full sync lanes) or "base" (the
    # central machine with direct NAS access: implies sync_enabled false
    # unless the file sets it explicitly; the out-of-tree popup stays ON so
    # stray media still gets fixed into the tree).
    "mode": "editor",
    # Resolve project names (case-insensitive) the companion pretends not to
    # see: not reported to the dashboard, never trigger the new-project
    # prompt, and their clips never raise the out-of-tree popup. For scratch
    # and utility projects -- Resolve's default "Untitled Project", and
    # whatever project the Blackmagic Proxy Generator's Resolve process has
    # open (a BPG rig otherwise nags about its own helper project; seen live
    # 2026-07-25 as recurring "New Doc" popups on the base rig).
    # Each entry matches its own numbered duplicates too ("New Doc 1",
    # "New Doc 2", "Untitled Project (3)") -- see is_ignored_project().
    "ignored_resolve_projects": ["Untitled Project", "New Doc"],
    # -- the project-library walk (docs/LIBRARY_WALK_PLAN.md, 2026-08-26) --
    # False = enumerate timeline and pool clips through Resolve's scripting
    # API, the way this companion did until now. On by default because that
    # walk holds fusionscript -- and therefore EVERY other scripting client
    # on the machine -- for 11-14 s per pass on a 900-item timeline, while
    # reading the same clips out of the project library takes single-digit
    # milliseconds and costs Resolve nothing. The library also sees inside
    # multicams, which the API cannot. Any library failure falls back to the
    # API walk automatically, so this is a switch for forcing the old
    # behaviour, not a switch anything depends on.
    "library_walk": True,
    # Overrides for WHICH library to read, used only when Resolve's own
    # answer is absent or wrong: Resolve 21.0.1 returns None from
    # GetCurrentDatabase() and GetDatabaseList(), so the locator normally
    # has to mine Resolve's log for the library's name and host -- and a
    # machine whose log has rotated away has nothing to mine. Blank means
    # "work it out"; a host alone is enough to go on.
    "library_db_host": "",
    "library_db_port": 5432,
    "library_db_name": "",
    "library_db_user": "",
    # A SECRET, like report_token: config.toml is owner-only from the moment
    # it exists (ensure_config_exists -> secretfile.harden). Blank means
    # Resolve's own default password, which is what every library in the
    # fleet uses.
    "library_db_password": "",
    # ---------------------------------------------------------------- FLEET JOBS
    # docs/TIMELINE-CARDS-INTO-CCSYNC.md phase 0 (2026-08-29). This machine
    # doing work the dashboard queued -- today, one kind: `whisper`.
    #
    # FLAT KEYS, not a [timeline_cards] table, because every other feature
    # here is flat (broll_ingest_*, proxy_gen_*, music_ingest_*) and one TOML
    # table would be the only place in this file where a key's name depends
    # on where it sits.
    #
    # The two PATH keys are what actually turn the capability on: with either
    # absent this machine reports `whisper: false` and the dashboard never
    # offers it a transcription. Absent is the default everywhere, including
    # on creator-1 until somebody sets them -- an unset path must read as "no
    # capability", never as "try and fail".
    "jobs_enabled": True,
    # The whisper venv's python (faster-whisper installed into it), e.g.
    # C:\Users\<you>\tools\whisper\.venv\Scripts\python.exe
    "jobs_whisper_python": "",
    # The MulticamPipeline checkout whose pipeline.py does the work.
    "jobs_mulcam_pipeline": "",
    # The two roots that are NOT the project tree. A job's inputs are
    # (root name, relative path) pairs, so a root this machine cannot place
    # is a job it never claims -- see job_paths.py.
    "jobs_vault_root": "",
    "jobs_media_root": "",
    # The footage dataset (W:\ on creator-1; `/pool` in the dashboard): where
    # the Footage Sorter's card ingest lands footage. Blank = no pool here, and
    # the `pool` root is not reported as a mount.
    "jobs_pool_root": "",
    # Report the camera cards in this computer's readers to the Footage Sorter
    # (POST {dashboard_url}/sorter/agent/cards) and take its `card-ingest` and
    # `drive-copy` jobs. A dashboard with no sorter answers 404/503 and this
    # backs off quietly. Set false to opt the machine out of both.
    "sorter_cards_enabled": True,
    # The ledger browser (footage-sorter docs/LEDGER-BROWSER-DESIGN.md): report every drive
    # in this computer (POST {dashboard_url}/sorter/agent/volumes), take the dashboard's
    # `ledger-scan` jobs (a read-only walk of a drive's folders), and send the copies it
    # made to the ledger (the outbox). A dashboard with no sorter answers 404/503 and this
    # backs off quietly. Set false to opt the machine out of all of it.
    "sorter_ledger_enabled": True,
    # How often the loop looks at the drives (seconds). A report goes out on a change and
    # every five minutes regardless; free space alone, at most once a minute.
    "sorter_ledger_volume_seconds": 10,
    # Where the unsent-copies file and the offline ledger mirror live; blank = ~/.ccsync.
    "ledger_outbox_path": "",
    "ledger_mirror_path": "",
    # The field backup page (field_server.py): http://127.0.0.1:<port>/field, opened from the tray's
    # "Field backup...". Copies a card to every ticked drive, laptop folder and the NAS pool at once,
    # and works with no network. `field_dest_folders` are laptop folders offered as destinations (the
    # page can add more); `field_pool_folder` is the folder made under the pool and on a drive.
    "field_server_enabled": True,
    "field_server_port": 8898,
    "field_dest_folders": [],
    "field_pool_folder": "FieldBackup",
    # Where the page keeps its last choices and the copies made here that the ledger mirror cannot
    # know yet; blank = ~/.ccsync.
    "field_state_path": "",
    "field_copies_path": "",
    # Which copier writes card footage to the NAS. "auto" = TeraCopy on a
    # Windows PC that has it with verify on (Options.ini [Transfer]
    # TestAlways=1), the built-in Python copier otherwise; "python" = never
    # TeraCopy. `teracopy_path` overrides the Program Files search;
    # `teracopy_allow_unverified` lets TeraCopy copy with verify off (the
    # copies are then reported unverified).
    "card_copier": "auto",
    "teracopy_path": "",
    "teracopy_allow_unverified": False,
    # Seconds of no keyboard or mouse before this machine will CLAIM a job.
    # proxy_gen's own default, deliberately: an editor should not have to
    # learn two meanings of "away".
    "jobs_idle_seconds": 300,
    # Do not claim while Resolve is open. True here where proxy_gen's
    # equivalent defaults false: a whisper pass wants the whole GPU, which is
    # exactly what a Resolve render is using.
    "jobs_skip_while_resolve_running": True,
    # How often the runner looks at what it was offered. The offers themselves
    # ride the report reply, so this is only the tick that acts on them.
    "jobs_poll_seconds": 20,
    # How long one click of the tray's "Take fleet jobs now" lasts (section
    # 10, 2026-08-30). A TIMER and not a toggle: somebody who lends their
    # machine to the fleet and then walks away gets it back without having to
    # remember they lent it.
    "jobs_volunteer_minutes": 30,

    # -- THE TIMELINE CARDS AGENT (phase 2, 2026-08-30) -------------------
    #
    # OFF by default and off on every machine in the fleet: switching it on
    # is switching on a second thing that drives Resolve, and only the one
    # machine an editor stages cuts from wants it (creator-1 today). Flat
    # keys, like `jobs_*` above and for the same reason.
    #
    # The role refuses to start if a standalone `reorder_web.py --agent` is
    # already running here -- ONE Resolve client per machine, and it does not
    # kill what a human started (docs/TIMELINE-CARDS-INTO-CCSYNC.md §3.1).
    # The engine itself is imported from `jobs_mulcam_pipeline`, which the
    # whisper runner already names.
    "cards_agent": False,
    # The vault the page reads. Defaults to `jobs_vault_root`; its own key
    # exists so a machine can transcode for the fleet out of one root and
    # serve cards out of another.
    "cards_vault_root": "",

    # -- WHAT THIS COMPUTER REPORTS (LG-1, 2026-09-25) --------------------
    #
    # docs/LEGAL_GAP_FEATURES_PLAN.md 4.1; docs/legal/TELEMETRY.md, "What can
    # be turned off". True = reported, today's behaviour. Switching one off
    # withholds that kind of data from the report; it never stops a pass from
    # running (the media-pool walk is what recovers a stale Resolve bridge),
    # and never stops sync. The site can switch each off for everyone
    # (/api/v1/site `telemetry`), and a computer cannot switch back on what
    # the site switched off: telemetry_policy.effective() is local AND site.
    #
    # NEVER REMOTE-CONTROLLED (safety audit L2): these four keys must never be
    # added to machine_settings.ACCEPTS or to the dashboard's
    # MACHINE_SETTING_KEYS. An admin can switch a category off for the whole
    # site; nobody but the person at this computer can switch this
    # computer's own switch back on. tests/test_telemetry_policy.py pins it.
    "report_resolve_project": True,
    "report_local_manifest": True,
    "report_media_tree": True,
    "report_input_idle": True,
}

# Profile defaults applied by load_config when mode is set and the file does
# not override the key explicitly. Note base keeps the popup ON: a careless
# base editor can still cut in media from outside the tree on T:, and those
# clips won't reach remote editors until fixed into the project directory.
MODE_PROFILES: dict[str, dict[str, Any]] = {
    "editor": {},
    # lane_b_enabled=False is not redundant with sync_enabled=False, even
    # though no lane starts on a base rig either way: proxy_generation_enabled
    # derives itself from lane_b_enabled ALONE, and the shipped default for
    # that key is True. Without this line the base rig -- the one machine the
    # generator exists for, whose local_root IS the NAS tree -- derives
    # generation OFF, queues every missing proxy, encodes none of them, and
    # toasts "Ask your admin to generate proxies for them" at the admin.
    # Observed on the base rig 2026-08-10 with 1046 clips queued.
    "base": {"sync_enabled": False, "lane_b_enabled": False},
}

DEFAULT_TOML_TEXT = """\
# ccsync-companion config
# See companion/README.md for the full reference. Restart the companion
# after editing this file.

# Your name/handle, used to build the "B-roll/Editor Added/<editor_name>"
# destination suggested by the popup fixer.
editor_name = ""

# Absolute path to this machine's local copy of the project tree, e.g.
# "C:\\\\Creators_Club" (Windows), "/Volumes/<SSD>/Creators_Club" (macOS on an
# external drive -- the usual macOS setup) or "/Users/you/Creators_Club".
local_root = ""

# The canonical shared-drive prefix used in Resolve's stored clip paths
# (Windows: the "P:" virtual drive letter from SPEC.md's Path canon). Used
# to detect BAD_PREFIX (mapping-health) situations. KEEP "P:\\" ON macOS TOO:
# it is the string every Resolve project in the fleet actually stores, and a
# Mac reaches it through Resolve's own Mapped Mount preference (which the
# installer sets) rather than through a drive letter. Changing it here makes
# this machine's projects unopenable everywhere else.
canonical_prefix = "P:\\\\"

# OPTIONAL override for the tray's "Grade from server originals" P: swap.
# WINDOWS ONLY -- macOS has no drive namespace to remap, so this key does
# nothing there and the tray item does not appear.
# By default the server tree's SMB path comes from the dashboard's site
# manifest (GET /api/v1/site -> smb_unc), and failing that is derived from
# dashboard_url's host + remote_root's path -- so the feature just works on
# every install. Set an explicit UNC here to override both, or "off" to hide
# the feature on this machine.
# server_p_unc = ""

# Name of the rclone remote pointing at the NAS. Must match the stanza the
# bootstrap installer wrote into rclone.conf. ccsync-companion does not
# configure rclone remotes for you. The installer takes this name from the
# dashboard's site manifest (GET /api/v1/site -> rclone_remote) and falls
# back to "ccsync_sftp" when the dashboard doesn't publish one; blank here
# means nothing syncs and the companion says so at startup.
remote = ""

# ABSOLUTE path on the NAS under which project trees live, e.g.
# "/mnt/<pool>/<share>/<tree>" (TrueNAS) or "/volume1/<share>/<tree>"
# (Synology). It must be absolute: the SFTP session starts in your home
# directory on the NAS, so a relative value resolves under ~/ and will not
# find the project tree.
remote_root = ""

# OPTIONAL, admin-set, per computer: a second rclone remote that PROXY
# DOWNLOADS (lane B, the b-roll fetch, the folder-structure copy) read the
# tree from instead of `remote`. Everything that writes to the server
# (uploads, consolidate, file moves, b-roll/music uploads) always uses
# `remote`. Blank = downloads use `remote`, exactly as before.
# It must name a stanza in rclone.conf (url must be https off the studio
# network: plain http to a public host is refused and `remote` is used).
# remote_down_root is the tree's path ON that remote; blank means "the same
# as remote_root", and a tunnel that serves the tree as its root needs "/".
# See docs/CONFIG.md for an example rclone.conf stanza.
# remote_down = ""
# remote_down_root = ""

# WHICH PROJECTS SYNC is decided on the dashboard, by your ticks -- not
# here. The sequencer works through the ticked projects ONE AT A TIME; the
# tree is not replicated as a whole. These two keys are leftovers from the
# pre-dashboard mode: `projects` only pairs positionally with
# syncthing_folder_ids below, and `active_project` only supplies the folder
# the popup fixer suggests for media you add yourself.
projects = []
active_project = ""

# Resolve timeline poll interval, in seconds.
poll_interval = 3

# Lane A (video originals, up) periodic full-pass interval, in seconds.
scan_interval_up = 300

# Lane B (proxies, down) periodic full-pass interval, in seconds.
scan_interval_down = 120

# Lane B stability gate: don't download a proxy whose mtime is newer than
# this. The Blackmagic Proxy Generator writes each proxy at its FINAL name
# and grows it in place for minutes, so without this lane B ships truncated
# proxies once per pass and sweeps each superseded partial into
# .ccsync-trash. 0 disables the gate.
lane_b_min_age_seconds = 120

# -- lane B circuit breaker + .ccsync-trash retention (item 9, 2026-08-17) --
# rclone's --max-delete 100 / --max-delete-size 20G bounds ONE lane B pass.
# These bound the SEQUENCE: past any of them lane B STOPS on this machine
# (lanes A and C keep running) until someone uses the tray's "Resume proxy
# download". Nothing is ever deleted -- removals become moves into
# .ccsync-trash -- so a trip costs visibility, never footage.
#   lane_b_max_deletes_per_pass     how many files one pass may trash
#   lane_b_max_delete_fraction      ...or this share of the local proxy set,
#                                   whichever is smaller (small projects)
#   lane_b_remote_shrink_fraction   trip when the NAS listing shrinks past
#                                   this share of what it held last pass
#   lane_b_min_free_bytes           free space below which lane B stands down
#                                   rather than fill the drive; it starts
#                                   again by itself at twice this
# lane_b_max_deletes_per_pass = 50
# lane_b_max_delete_fraction = 0.25
# lane_b_remote_shrink_fraction = 0.5
# lane_b_min_free_bytes = 21474836480
#
# How long recovery copies are kept in <local_root>/.ccsync-trash, and how
# big that directory may get before the OLDEST batches are dropped. The
# newest batch is never pruned by the size rule, and NOTHING is pruned while
# the breaker above is tripped. 0 disables the age rule / the size cap.
# trash_max_age_days = 14
# trash_max_bytes = 53687091200
# trash_prune_interval_seconds = 21600

# Lane A watchdog file-stability debounce, in seconds.
watch_debounce_seconds = 10

# rclone --transfers (parallel stream count).
transfers = 4

# --- transport tuning ------------------------------------------------------
# All commented out: the values below ARE the defaults. Uncomment to
# override. Set a string to "" or an int to 0 to drop that rclone flag
# entirely.
#
# In-flight SFTP window = chunk_size x concurrency. rclone's SFTP backend
# has no multi-thread upload, so this is the hard per-file speed ceiling
# (window / round-trip time) for a single large original.
# sftp_chunk_size = "255Ki"
# sftp_concurrency = 64
# Parallel SSH connections rclone may open to the NAS.
# sftp_connections = 16
# Parallel same-or-different checks while comparing the two sides.
# checkers = 16
# The same two for an upload run that only re-checks a project nothing has
# been written to since its last clean check. 0 = use the values above.
# sftp_connections_verify = 4
# checkers_verify = 4
# true skips rclone's post-transfer hash check, which otherwise makes the
# NAS re-read (md5sum) every file it just received or sent.
# rclone_ignore_checksum = true
# Transfer order. Uploads newest-first, downloads smallest-first. "" = none.
# order_by_up = "modtime,descending"
# order_by_down = "size,ascending"
# Run lane A (up) and lane B (down) at the same time -- they are opposite
# directions on a full-duplex link, so serializing them leaves one idle.
# concurrent_lanes = true
# Re-clone the server's empty directory structure only every Nth pass; it
# is redundant once the structure exists. 0 = never re-clone.
# structure_clone_every_n_passes = 10
# "none" leaves every selected Syncthing folder unpaused; "rotate" pauses
# all but the current project (many more config commits + a rescan per
# unpause, and small files can wait a full rotation).
# lane_c_pause_scheme = "none"
# lane_c_max_folder_concurrency = 2
# Report (never delete) orphaned <name>.partial files left on the NAS by
# killed uploads, every Nth pass. 0 = never scan.
# orphan_scan_every_n_passes = 20
# Upload a newly-added clip as soon as it settles, instead of waiting for
# the sequencer to reach its project. Upload-only, runs alongside the
# periodic pass. express_debounce_seconds defaults to watch_debounce_seconds;
# a burst larger than express_max_batch is left to the periodic pass.
# express_upload_enabled = true
# express_debounce_seconds = 10.0
# express_max_batch = 200
# When a project's upload turn ends with a big file still going, let it
# finish in the background so the next files and projects can start.
# lane_a_handoff_enabled = true

# Local Syncthing REST API base URL and API key. Leave syncthing_api_key
# empty to read it from Syncthing's own config.xml (the installer-managed
# ccsync\\syncthing-config home first, else the stock per-OS path).
syncthing_url = "http://127.0.0.1:8384"
syncthing_api_key = ""

# Expected Syncthing folder ID per project (same order/length as `projects`
# above). Leave as [] to skip the folder-id verification.
syncthing_folder_ids = []

# Restart the sync engine when it dies. Nothing else on this machine does:
# the autostart entry runs at logon and never again, so a session that ends
# (a sign-out, a forced restart) leaves Syncthing dead until the next logon
# while everything else comes back. Commented out because the shipped value
# IS the default -- set it to false only to take the engine's lifetime into
# your own hands. Lane C reports the error either way; nothing is restarted
# while syncing is halted or paused. See docs/SYNC_SAFETY.md.
# supervise_syncthing = true

# Bring the companion back after a crash (CR-93, 2026-08-30): a second copy of
# the exe waits on this one and relaunches it when it dies WITHOUT having
# started a shutdown -- at most three times an hour, never after a Quit, a
# Stop-Process or a self-upgrade. Commented out because the shipped value IS
# the default; set it to false to take that into your own hands.
# supervise = true

# Path to the rclone binary. Defaults to "rclone" (must be on PATH).
rclone_path = "rclone"

# Log file (rotating). Console logging is always on in addition to this.
log_path = "~/.ccsync/companion.log"
log_level = "INFO"

# Crash reports. A JSON file per unhandled exception is ALWAYS written to
# ~/.ccsync/crashes/ -- locally, and sent nowhere. These two only switch on the
# optional network sender, and BOTH are needed: there is no vendor endpoint
# compiled in, so `true` with an empty crash_dsn still sends nothing.
crash_reporting = false
crash_dsn = ""

# Dashboard reporter: periodically POSTs lane statuses to a server-side
# dashboard so an admin can see editor health without remoting in. Your
# admin's dashboard URL (the installer writes it here; remote editors use
# the tailnet address, a machine on the same LAN can use the LAN one). Left
# blank it disables reporting, managed sync and the tray's "Open dashboard"
# link entirely -- the reporter thread isn't even started. dashboard_token
# is sent as the X-CCSync-Token header; ask the admin for the value.
dashboard_url = ""
# WHO MAY DRIVE THE LOOPBACK API on 127.0.0.1:8899 -- the "Send to Resolve"
# and "Download here" buttons on the b-roll, music and YouTube pages
# (2026-08-17). Only the dashboard's own origin may, and dashboard_url above
# IS that origin, so neither of these is normally needed. Escape hatches, with
# no default; the companion names the first one when it refuses a page.
#   loopback_extra_origins  additional EXACT origins (scheme + host + port),
#                           for editors who browse the dashboard at a name
#                           dashboard_url does not use.
#   loopback_dev_origins    also accept http(s)://127.0.0.1|localhost:*.
# loopback_extra_origins = ["https://nas.example.ts.net"]
# loopback_dev_origins = false
dashboard_token = ""
# Your OWN fleet token, if your admin has minted one for you (dashboard ->
# Admin -> Users -> "report tokens"). It looks like "cce1.<id>.<secret>", it
# identifies YOUR machines rather than the whole fleet, and it can be revoked
# for you alone. Leave blank to use the shared dashboard_token above.
report_token = ""
# Login gate: when true, the companion will not start sync lanes/the
# sequencer, nor report under an identity, until the editor signs in via the
# tray ("Sign in...") with their TrueNAS username+password and the dashboard
# verifies it. The watcher, popup fixer, and tray still run pre-sign-in so
# there's a way to sign in. Set false to trust editor_name above instead.
require_login = true
dashboard_report_interval = 60
# Faster report cadence used while any sync lane is actively syncing, so the
# dashboard's live transfer progress feels responsive. The heavier
# local_manifest/media_tree payload sections still only go out at most every
# dashboard_report_interval seconds even on these fast ticks.
dashboard_report_interval_active = 5
# How often the local disk media manifest (originals/proxies rollup, per
# clip counts+bytes) is rescanned, on its own background thread.
manifest_refresh_interval = 300
# How often the Resolve media-pool BIN tree is rescanned for dashboard
# reporting, on its own background thread.
media_tree_refresh_interval = 120

# Managed mode (active only when dashboard_url above is set, which is the
# default): the dashboard decides WHICH projects this editor has and in what
# order, and a sequencer syncs them ONE AT A TIME. Only ticked projects sync
# -- lanes A and B are not whole-tree mirrors. How often the sequencer
# re-fetches the ordered selection:
selection_poll_interval = 60
# How long (seconds) the sequencer waits for a project's Lane C
# (Syncthing) sync to settle before moving on to the next project anyway:
project_rotation_seconds = 600
# How long (seconds) the sequencer idles between full passes once every
# selected project is caught up (small edits still trickle during this
# window -- every selected folder is unpaused while idle):
sequencer_idle_seconds = 60
# A project whose proxy download ran out of its turn with files left gets
# another turn straight away while every other ticked project found nothing
# in its last turn (within this many seconds). 0 = plain rotation.
# lane_b_idle_recheck_seconds = 600
# A project with no local file change since an upload check that found
# nothing is not re-checked on the server every pass, only this often
# (seconds). "Sync now" always checks. 0 = check every pass.
# lane_a_verify_seconds = 7200
# How long (seconds) the last selection response is served from memory
# before the companion asks the dashboard again, and the longer TTL for the
# sticky per-project destination mapping (project_roots) inside it:
selection_fetch_ttl = 30
project_roots_ttl = 300

# Set false on the base rig (direct LAN access to the NAS): it reads proxies
# straight off the share, so lane B's local proxy mirror is pure waste.
# COMMENTED OUT on purpose (S-7): mode = "base" supplies false through
# MODE_PROFILES, and a value written live into every first-run file would
# override the profile and make it dead -- which is how the base rig ended up
# deriving proxy generation OFF (2026-08-10). The default is true; uncomment
# only to pin it against the profile.
# lane_b_enabled = true

# Repoint a clip's PROXY at the copy in the tree when the project's stored
# proxy path is stale (built on another machine, e.g. a temp transfer drive) or
# was never linked. Only ever repoints -- never copies, moves or deletes.
# Set false to leave every proxy attachment exactly as the project stores it.
proxy_relink_enabled = true

# Say when clips in your projects have no proxy. Lane B is the only path that
# carries video DOWN to the other machines, and it only carries Proxy folders
# -- so an original with no Proxy/<name>.mov or .mp4 beside it is invisible to
# every editor but you, and nothing used to say so. Reporting only; no file is
# read, written or moved by this.
proxy_notify_enabled = true

# Make the missing proxies here, with ffmpeg, while you are away from the
# machine. THREE-STATE, and left commented out on purpose: absent means
# "decide from lane_b_enabled" -- on where lane B is off (the base rig, whose
# local_root IS the NAS tree, so a proxy made there fans out to everyone), off
# where lane B is on (every editor). That is not a taste call. Lane B is
# `rclone sync`, the one verb that DELETES local files: a proxy generated here
# for a project that syncs does not exist on the NAS, so the next lane-B pass
# files it into .ccsync-trash and the encode was for nothing. Uncomment to
# generate anyway -- proxies for projects lane B never touches do survive --
# and note the notifier above runs either way.
# proxy_gen_enabled = true

# The ffmpeg binary. The companion does not ship it (it would double the size
# of every upgrade), but with local YouTube downloads on it installs a pinned
# static ffmpeg+ffprobe beside yt-dlp on first run and the default name below
# finds that copy when nothing on PATH answers. Give an absolute path to use
# your own install instead; the companion never touches that one.
ffmpeg_path = "ffmpeg"

# How often (seconds) the tree is walked looking for originals with no proxy.
# This is a SECOND full walk on top of the media manifest's, hence a quarter
# hour rather than anything eager -- the tray's "make them now" forces one.
proxy_scan_interval = 900

# How long (seconds) the keyboard and mouse must have been still before
# encoding starts. It stops the instant you come back, mid-clip, and leaves no
# part-file behind. ONLY encoding waits for this -- the scan and the notice
# never do. A machine that cannot tell whether you are idle encodes nothing at
# all: a missing proxy beats ffmpeg running under your hands.
proxy_gen_idle_seconds = 300

# Skip a file whose mtime is newer than this (seconds) -- it is still being
# copied off a card or written by a render. Same settle window, for the same
# reason, as lane_b_min_age_seconds above.
proxy_gen_min_age_seconds = 120

# The rest of the generator's knobs. The values shown ARE the defaults and are
# commented out for the same reason as the transport tuning above: an explicit
# value in every first-run file pins it, so a later re-tune would reach nobody.
# Height ceiling, never an upscale -- a 720p original stays 720p.
# proxy_gen_max_height = 1080
# Bitrate for the HEVC 10-bit proxies, chosen to match the Resolve-generated
# proxies the fleet already carries. Anything that isn't a number optionally
# followed by K or M is logged and ignored.
# proxy_gen_bitrate = "7M"
# Attempts on one file before it is left alone for the rest of the session.
# Never remembered across restarts -- a blacklist on disk would turn a
# transient GPU failure into a permanent one.
# proxy_gen_max_failures = 3
# Free space kept clear on the volume the proxies are written to, whichever of
# the two is larger. Proxies land next to their originals -- the same volume
# every sync lane and Resolve's own cache share -- so filling it stalls far
# more than proxy generation. 0 disables the check.
# proxy_gen_free_space_floor_gb = 20
# proxy_gen_free_space_floor_pct = 5
# Seconds between the two (size, mtime) samples that decide a source has
# stopped growing. rclone and every card copier set the mtime when they CREATE
# a file, so a transfer in flight can look settled while its size is still
# climbing -- and ffmpeg would then make a proxy of half an interview. The
# scan's own sample usually supplies the first one, so this is rarely waited
# out. 0 = one sample (the pre-2026-08-17 behaviour; not recommended).
# proxy_gen_stability_seconds = 5
# Rehearsal: report every clip that WOULD be encoded and encode nothing.
# proxy_dry_run = false
# Rehearsal for FIX ALL: report what would be copied and where each clip would
# be relinked, and copy/relink nothing. Read once at startup.
# fixer_dry_run = false
# How long (seconds) before the same "clips have no proxy" notice may appear
# again. A day, so a restart doesn't re-nag about a gap you already know about.
# proxy_notify_cooldown_seconds = 86400
# Stand down completely while Resolve is running. Off by default: the idle
# gate already covers a Resolve you are sitting in front of. Turn it on if you
# leave UNATTENDED renders going, which idleness cannot see.
# proxy_gen_skip_while_resolve_running = false

# -- b-roll ingest ----------------------------------------------------------
# Drag clips onto the dashboard's b-roll page and THIS machine indexes them:
# ffmpeg makes the proxy, sprite, poster and the frames, a local Qwen3-VL
# describes them, and rclone puts the results in the archive on the NAS. It
# claims nothing until somebody drops something, so leaving it on costs a
# machine that never ingests exactly nothing.
# broll_ingest_enabled = true
# Seconds away from the keyboard before an "only when idle" batch may crunch.
# A batch run in FOREGROUND mode ignores this and the Resolve gate below.
# broll_ingest_idle_seconds = 300
# Stand down while Resolve is open. ON here, unlike the proxy generator's
# equivalent: indexing wants 4-12 GB of VRAM for the local model, which is
# what the timeline you left open is using.
# broll_ingest_skip_while_resolve = true
# Free space kept clear where clips are staged (staging is inside the tree).
# broll_ingest_free_space_floor_gb = 20
# ffmpeg children one batch may run at once. The describe stage owns the GPU;
# a wider encode beside it just makes both slower.
# broll_ingest_max_concurrent_ffmpeg = 2
# Where clips are staged. "" = inside the archive
# (<local_root>/Assets/B-roll Archive/.ingest). THE BASE RIG NEEDS THIS SET:
# its local_root is the NAS share, so staging there sends every original over
# SMB twice.
# broll_ingest_staging_dir = ''
# How long a finished batch's staging folder is kept before it is deleted.
# 0 = as soon as the batch ends. The music ingest reads the same key with a
# music_ prefix and falls back to this one's default.
# broll_ingest_staging_retention_days = 7

# Let the Blackmagic Proxy Generator make the proxies ffmpeg cannot: BRAW, R3D
# and CRM are counted and reported but never queued here, because ffmpeg cannot
# decode them at any quality. BPG is started only once the ffmpeg queue is
# EMPTY (one GPU, one encoder at a time) and only while you are away, and is
# never stopped by us -- it is left to finish whatever it began.
# Commented out because the default is derived, exactly like proxy_gen_enabled:
# on wherever this machine already generates proxies and BPG is installed.
# bpg_enabled = true
# bpg_path = 'C:\\Program Files\\Blackmagic Design\\DaVinci Resolve\\Resolve.exe'
# BRAW proxies made here with ffmpeg-braw (experimental), instead of by BPG.
# Ticking it in Settings offers to download the build. Needs NVENC.
braw_proxies_ffmpeg = false
braw_ffmpeg_path = ''           # "" = the downloaded copy in the tools folder
braw_ffmpeg_hwaccel = ''        # "" = GPU, CPU if that fails; "vulkan"; "cpu"
# BPG watches FOLDERS -- it takes no file list -- and it does not start its own
# queue. Both of these are on by default, because with either one off a
# generator can be up with your BRAW sitting there and nothing encoding, which
# is exactly what the base rig did for months. The watch list is only ever
# ADDED to (your own entries are never removed or rewritten, and the file is
# backed up once before the first change), and Start is only ever pressed when
# the button says "Start" -- never Stop.
bpg_manage_watch_folders = true
bpg_autostart = true
# "" = %APPDATA%\\Blackmagic Design\\... . Only for a BPG that keeps its
# settings somewhere else.
# bpg_settings_path = ''

# Import clips downloaded by the dashboard's YouTube page into the project you
# have open, under Master > Youtube > <search term>. They arrive on this
# machine in <project>\\Youtube\\<term>\\ like any other synced media; this just
# saves you finding the folder and dragging it in. Only ever ADDS media pool
# items -- nothing on disk is moved, renamed or deleted, and a clip already in
# the pool (in any bin, even one you moved it to) is never imported twice.
youtube_import_enabled = true
# How often (seconds) that folder is re-listed while the project is open.
youtube_import_scan_interval = 60
# Skip a file whose mtime is newer than this (seconds), and one whose size is
# still changing: it is still arriving, and half a video imports as an offline
# clip. Same settle window as proxy_gen_min_age_seconds above.
youtube_import_min_age_seconds = 120
# The rest of the importer's knobs, commented out for the same reason as the
# generator's above -- the values shown ARE the defaults.
# How many files are handed to Resolve in one go, per term folder, per cycle.
# The rest follow on the next one; this is what keeps a big drop from freezing
# the tray while Resolve chews through it.
# youtube_import_batch_limit = 20
# Attempts on one file before it is left alone for the rest of the session.
# Never remembered across restarts. Resolve being closed, or you having
# switched project, is not an attempt.
# youtube_import_max_failures = 3

# Download the YouTube clips YOU asked for on THIS machine, instead of the
# server downloading them and syncing them to you. Your own connection is the
# one YouTube is least suspicious of, and the clips land in your tree with no
# round trip through the NAS. Set false to always leave the downloading to the
# server (an editor on a metered or tethered link); nothing else changes -- the
# search, review and history pages are the same either way.
ytdl_local_downloads = true
# "" = the companion looks after its own copy of yt-dlp, under
# %LOCALAPPDATA%\\ccsync\\tools (macOS: ~/Library/Application Support/ccsync/
# tools), and keeps it current on its own -- yt-dlp has to be updated every few
# weeks because YouTube deliberately breaks it, which is exactly why it is not
# built into this app. Point this at a yt-dlp you install and update YOURSELF
# and the companion will only read its version: it never installs over your
# binary and never runs an update against it.
ytdlp_path = ""
# The copy of yt-dlp this app looks after comes from yt-dlp's NIGHTLY builds
# and checks for a newer one once a day, because YouTube changes land faster
# than yt-dlp's stable releases. This number is how many days old it may get
# before a failed daily check is reported as "out of date" (yt-dlp's version
# numbers are dates). Set 0 to stop it updating itself at all. Ignored if you
# set ytdlp_path above: a yt-dlp you installed is yours.
ytdlp_max_age_days = 21

# A cookies.txt exported from a signed-in YouTube session (Netscape format).
# Set this and YOUR downloads use it: it is what passes YouTube's bot check
# and unlocks age-restricted clips on this machine, instead of handing those
# jobs back to the server. Leave it "" for anonymous downloads (public clips
# work fine; age-gated ones fall back to the server). Export it from a
# Firefox/Chrome "cookies.txt" extension in a PRIVATE window, signed in to
# the account you want to use, and don't browse YouTube in that window
# afterwards or the session rotates and the file goes stale. The tray's
# "Sign in to YouTube (for downloads)…" writes this for you.
ytdl_cookies_file = ""

# How many pieces of a YouTube clip to fetch at once when THIS machine does the
# download (yt-dlp -N). 6 is several times faster than 1 on a long clip; 1 is
# the old one-at-a-time fetch. The companion keeps it between 1 and 16.
ytdl_fragment_jobs = 6

# The shared LUT library. LUTs sync to <local_root>/Assets/Luts like any other
# asset, but Resolve only reads the LUT directories it has been told about, so
# the companion adds the library to Resolve's own supported list (Preferences >
# System > General > LUT Locations). Nothing on disk is moved, renamed or
# linked, and Resolve's factory LUTs are untouched. Only writable while Resolve
# is QUIT -- it rewrites its own preferences on exit.
lut_sync_enabled = true
# Resolve's OWN LUT folder, where the tray looks for LUTs this machine has and
# the library does not. Blank = the standard location for this platform.
resolve_lut_dir = ""
# Extra names in that folder that are Resolve's own factory LUTs (comma-
# separated), so Share LUTs never offers them. Blank = the built-in list.
resolve_factory_luts_extra = ""
# Blank = the canonical P:\\Assets\\Luts on Windows, the real local path on Mac.
lut_location_override = ""
lut_check_interval = 900
# Resolve reads its LUT locations ONCE at startup. Open it before P: has
# finished mapping and the shared library is missing for that entire session,
# with the preference still reading correctly -- "LUTs missing", and a
# "Failed to read Shaper LUT" per rendered frame. The companion spots that in
# Resolve's log and re-scans the list in place, no restart. False to disable.
lut_index_repair_enabled = true
# Resolve's own log file. Blank = the standard location for this platform.
resolve_log_override = ""

# Point Resolve's gallery (stills + PowerGrades) at the shared, synced folder
# so every machine agrees on where stills live -- the disagreement is what
# Resolve complains about at launch when machines share a project database.
# Also only writable while Resolve is QUIT.
stills_sync_enabled = true

# Warn on the Windows shutdown/restart/log-off screen while a sync is still
# in flight, naming how much is left. The editor always keeps a "Shut down
# anyway" button. Set false to switch off silently mid-upload.
shutdown_warning_enabled = true

# Keep the machine from idling into sleep while a sync is still running.
# The screen still blanks; only the system idle timer is held, and only for
# as long as something is actually transferring. Cannot stop a deliberate
# Start -> Sleep or a closing lid. Set false to let it sleep regardless.
keep_awake_while_syncing = true

# What "actually transferring" means for BOTH guards above: a lane that has
# reported the same backlog for keep_awake_stale_seconds, or that has been
# blocking continuously for keep_awake_max_hold_seconds, is treated as
# stalled and stops holding the machine. The values below ARE the defaults;
# uncomment only to tune a specific machine (an editor on a link so slow that
# a single file's counters tick less often than that, say). Left commented
# out for the same reason as the transport tuning above -- an explicit value
# in every first-run file pins it, so a later re-tune would never reach an
# existing install.
# keep_awake_stale_seconds = 180.0
# keep_awake_max_hold_seconds = 28800.0

# If the sync drive is an external SSD and it is unplugged while something
# was still uploading or downloading, the companion warns at once and then
# reminds you this often (minutes) until it is plugged back in. 0 keeps the
# first warning and drops the reminders. The default is the shipped value.
# drive_reminder_minutes = 30

# How often (minutes) CCSync reads every project in your Resolve project
# libraries for clips that exist only on this computer, outside the synced
# folder, in projects you do not have open. While it finds any it reminds you
# every 30 minutes; opening that project and pressing FIX ALL clears it.
# 0 turns the check off. The default is the shipped value.
# unopened_scan_minutes = 30

# Set false when this machine works entirely off the NAS share and should
# never sync anything locally (base rig). Timeline watcher, popup fixer and
# dashboard reporting keep working; all sync lanes stay off. Left commented
# out here on purpose: mode="base" below already sets this to false via its
# profile (MODE_PROFILES in config.py) -- pinning an explicit value in every
# first-run file would make that profile dead. Uncomment to override it.
# sync_enabled = true

# Set false to never show the media-outside-tree popup (base rig: raw media
# legitimately lives outside the tree there). Still logged either way.
popup_enabled = true

# How long (seconds) a dismissed-without-acting out-of-tree clip is snoozed
# before the passive watcher will pop it again.
popup_snooze_seconds = 300

# The recurring "Resolve is running but isn't accepting scripting
# connections" warning. It repeats every interval (and waits one full
# interval before the first one) because that state is invisible from
# Resolve's side and never heals itself. Set the flag false, or the interval
# to 0, to switch it off. The dialog's STOP WARNING ME button silences it
# until the link recovers.
resolve_scripting_warning = true
resolve_scripting_warning_interval = 300

# Warn when the open Resolve timeline uses VP9 source media (typically a
# YouTube download). Resolve Studio cannot render a VP9 original at full
# resolution, and the H.264 proxies hide the problem until render time. The
# popup lists the clips and offers to stop warning for that timeline. Set
# false to switch the check off.
vp9_guard = true

# Restart the companion when the Resolve it was connected to exits, so its
# scripting link starts clean against the next one. Leave this on unless you
# are debugging: a stale fusionscript client can wedge the new Resolve's
# scripting server for every client on the machine.
bridge_auto_restart = true

# "Send to Resolve" in the b-roll web UI. This companion listens on
# 127.0.0.1:8899 for that button; the standalone BRoll Companion that used to
# do it is retired and must not be left running (it would hold the port).
# Which share maps to which local folder still lives in
# ~/.broll-companion.json -- except the "broll" share itself, which defaults
# to <local_root>/Assets/B-roll Archive.
broll_server_enabled = true
broll_server_port = 8899

# Machine role: "editor" (default -- full sync lanes) or "base" (the central
# machine working directly off the NAS: implies sync_enabled false unless set
# explicitly above; the out-of-tree popup stays on so stray media still gets
# fixed into the tree).
mode = "editor"

# Resolve project names (case-insensitive) the companion pretends not to
# see: never reported, never prompt "set this up on the server", and their
# clips never raise the out-of-tree popup. Scratch/utility projects only.
# Each name also covers Resolve's numbered duplicates of it -- "New Doc"
# here silences "New Doc 1", "New Doc 2", "New Doc (3)" as well. A longer
# real name that merely starts the same ("New Doc Final") is NOT ignored.
ignored_resolve_projects = ["Untitled Project", "New Doc"]

# The companion reads the open project's clips out of Resolve's PROJECT
# LIBRARY (PostgreSQL, or the SQLite Project.db of a disk library) instead of
# walking them through the scripting API. That walk used to hold Resolve --
# and every other scripting client on the machine -- for 11-14 s at a time.
# Any library failure falls back to the API walk on its own; set this to
# false only to force the old behaviour.
# library_walk = true

# Which library, when Resolve will not say. Resolve 21.0.1 answers None to
# GetCurrentDatabase() AND GetDatabaseList(), so the library is normally
# identified from Resolve's own log; fill these in on a machine whose log has
# rotated away or whose library moved. Blank = work it out.
# library_db_host = ""
# library_db_port = 5432
# library_db_name = ""
# library_db_user = ""
# library_db_password = ""

# ------------------------------------------------------------- FLEET JOBS
# Work the dashboard queued that THIS machine may do while you are away
# (docs/TIMELINE-CARDS-INTO-CCSYNC.md). One kind today: `whisper`, which runs
# MulticamPipeline's transcription over a folder in the vault.
#
# Nothing happens until the two paths below are set: with either blank this
# machine reports "no whisper here" and is never offered a transcription. It
# claims only while you are away from the keyboard (jobs_idle_seconds) and
# with Resolve closed, it does one job at a time, and a fleet halt stops it
# like everything else.
# jobs_enabled = true
# jobs_whisper_python = "C:\\\\Users\\\\you\\\\tools\\\\whisper\\\\.venv\\\\Scripts\\\\python.exe"
# jobs_mulcam_pipeline = "E:\\\\Projects\\\\Editing\\\\Resolve\\\\MulticamPipeline"
# jobs_vault_root = "X:\\\\"
# jobs_media_root = ""
# The footage dataset the Footage Sorter's card ingest writes into.
# jobs_pool_root = "W:\\\\"
# Report camera cards in this computer's readers to the Footage Sorter, and
# take its card-ingest / drive-copy jobs. On by default.
# sorter_cards_enabled = true
# The ledger browser: report this computer's drives to the Footage Sorter, take its
# drive scans, and send the copies made here. On by default.
# sorter_ledger_enabled = true
# sorter_ledger_volume_seconds = 10
# ledger_outbox_path = ""
# ledger_mirror_path = ""
# The field backup page: copy a card to field drives, laptop folders and the NAS at once, offline.
# field_server_enabled = true
# field_server_port = 8898
# field_dest_folders = ["D:\\\\FieldBackup"]
# field_pool_folder = "FieldBackup"
# field_state_path = ""
# field_copies_path = ""
# Card copier: "auto" (TeraCopy on Windows when installed with verify on,
# else the built-in Python copier) or "python".
# card_copier = "auto"
# teracopy_path = "C:\\\\Program Files\\\\TeraCopy\\\\TeraCopy.exe"
# teracopy_allow_unverified = false
# jobs_idle_seconds = 300
# jobs_skip_while_resolve_running = true
# jobs_poll_seconds = 20
# How long the tray's "Take fleet jobs now" item lends this machine to the
# fleet for -- it takes work while you are AT the keyboard until the timer
# runs out, or until you click the item again.
# jobs_volunteer_minutes = 30

# --------------------------------------------------- THE TIMELINE CARDS PAGE
# Serve the Timeline Cards page from THIS machine's Resolve (phase 2). Off
# everywhere by default. Turn it on only on the computer you stage cuts from,
# and stop the standalone agent first -- one Resolve client per machine, or
# scripting dies for all of them (docs/GOTCHAS.md section 15).
# cards_agent = false
# cards_vault_root = ""

# ------------------------------------------------- WHAT THIS COMPUTER REPORTS
# Four kinds of reporting you can switch off for this computer (Settings,
# THIS COMPUTER, PRIVACY does the same). Sync is not affected. Your admin can
# also switch them off for everyone; this file cannot switch back on what the
# site has switched off. See docs/legal/TELEMETRY.md, "What can be turned off".
report_resolve_project = true   # the open Resolve project's name
report_local_manifest = true    # the list of media files on this disk
report_media_tree = true        # the Resolve bin structure
report_input_idle = true        # time since the last keyboard or mouse input
"""


def ensure_config_exists(path: Path = CONFIG_PATH) -> None:
    """Write DEFAULT_TOML_TEXT to `path` if it doesn't exist yet.

    Owner-only from the moment it exists: this file carries a fleet report
    token, and it used to be created at the process default umask -- 0644 on
    POSIX, and on Windows whatever the profile directory happened to inherit
    (COMMERCIAL_READINESS.md item 15, 2026-08-17). See secretfile.harden.
    """
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(DEFAULT_TOML_TEXT, encoding="utf-8")
        # Imported here, not at module scope: config.py is imported by almost
        # everything in this package and secretfile pulls in subprocess.
        from . import secretfile

        secretfile.harden(path)
        return
    if path == CONFIG_PATH:
        # An install that predates the rule above still has a world-readable
        # config.toml, and it will never be rewritten -- config.toml is written
        # by the installer, not by the running companion. Tightened once per
        # process, and ONLY for the real path: a tests' tmp_path config must
        # never spawn icacls.
        global _CONFIG_HARDENED
        if not _CONFIG_HARDENED:
            _CONFIG_HARDENED = True
            from . import secretfile

            secretfile.harden(path)


# Set by ensure_config_exists; see its "install that predates the rule" branch.
_CONFIG_HARDENED = False


# account page, 2026-09-25 (group E review): two threads now write this file
# (the tray's Settings window on its Tk thread, and machine_settings applying
# a dashboard ask on the reporter thread), both through the one fixed
# `config.toml.tmp`. Unlocked, the loser's write is lost or its os.replace
# fails. Held for the whole read-patch-write-verify, so each write sees the
# other's result. Reentrant because ensure_config_exists may be reached from
# inside a caller that already holds it.
_SET_VALUE_LOCK = threading.RLock()


def set_value(path: Path, key: str, value: Any) -> bool:
    """Rewrite ONE key in config.toml in place; see _set_value_unlocked.
    Serialised process-wide by _SET_VALUE_LOCK."""
    with _SET_VALUE_LOCK:
        return _set_value_unlocked(path, key, value)


def _set_value_unlocked(path: Path, key: str, value: Any) -> bool:
    """Rewrite ONE key in config.toml in place, preserving every other line
    (comments included) -- added 2026-08-27 for the Settings window's role
    switch (MULTI_BASE_RIG_PLAN.md WP0/WP1).

    No TOML-writer dependency exists in this tree (docs/RELEASE.md's
    lockfile discipline keeps the dependency list small, and
    tools/check_licenses.py would have to clear a new one), and nothing here
    has ever needed more than flipping a handful of simple scalars by hand --
    so this is a line-level patch, not a round-trip parse/serialise. It is
    NOT a general TOML writer: it only ever touches ONE top-level `key =
    value` line, matched the same way a human reads the file (a line
    starting with the key name, ignoring leading whitespace), and everything
    else in the file -- comments, blank lines, every other key -- passes
    through byte-for-byte.

    Calls ensure_config_exists first, so a machine with no config.toml yet
    gets the same DEFAULT_TOML_TEXT + owner-only hardening every other path
    to this file goes through (secretfile.harden) before this ever touches
    it.

    Returns True only when the value is READABLE BACK through load_config.
    APP-11 (resilience sweep 2026-08-28): the old version matched a
    `key =` line anywhere in the file and, when the key was absent,
    appended at EOF. On a config.toml somebody had hand-extended with a
    `[proxy]`/`[experimental]` table, EOF is INSIDE that table, so
    `mode = "base"` parsed as `proxy.mode`, top-level `mode` stayed absent,
    and the Settings window's role button appeared to do nothing at all,
    every time, with nothing logged. So: only the top-level block (above
    the first `[table]` header) is searched and written, and the file is
    then re-parsed to prove the write took.

    APP-4 (same sweep): written tmp + harden + os.replace, the ordering
    identity.save_identity uses -- config.toml carries a fleet report token,
    and the old in-place `write_text` left it truncated-and-empty if the
    process died mid-write, which on the next start is load_config falling
    back to ALL DEFAULTS: no local_root, no remote, and no dashboard_url, so
    the machine stops reporting and vanishes from the fleet grid with its
    credentials gone.
    """
    ensure_config_exists(path)
    if isinstance(value, bool):
        literal = "true" if value else "false"
    elif isinstance(value, (int, float)):
        literal = str(value)
    else:
        # TOML basic string: escape backslash and double-quote. Every value
        # this function has ever been asked to write ("mode": "base" /
        # "editor") is one bare word, so a single-line literal is enough --
        # this is not a general serialiser for arbitrary multiline text.
        escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
        literal = f'"{escaped}"'
    new_line = f"{key} = {literal}"

    # utf-8-sig for the same reason load_config() reads that way: Windows
    # tooling can prepend a BOM even when overwriting a BOM-less file.
    text = path.read_text(encoding="utf-8-sig")
    lines = text.splitlines()
    pattern = re.compile(r"^\s*" + re.escape(key) + r"\s*=")
    # Everything from the first table header down belongs to a table, so a
    # `key =` line there is a DIFFERENT key (`proxy.mode`, not `mode`) and
    # an append past it writes into that table -- see the docstring.
    table_header = re.compile(r"^\s*\[")
    first_table = next(
        (i for i, existing in enumerate(lines) if table_header.match(existing)),
        len(lines),
    )
    for i in range(first_table):
        if pattern.match(lines[i]):
            lines[i] = new_line
            break
    else:
        if first_table >= len(lines):
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(new_line)
        else:
            # Back up over the blank line(s) that separate the top-level
            # block from the header, so the new key joins the block it
            # belongs to rather than being wedged against `[table]`.
            insert_at = first_table
            while insert_at > 0 and not lines[insert_at - 1].strip():
                insert_at -= 1
            lines.insert(insert_at, new_line)

    tmp_path = path.with_name(path.name + ".tmp")
    try:
        tmp_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        # Hardened BEFORE the rename, so the token this file carries is
        # never world-readable even for the instant between the two calls
        # (identity.save_identity's ordering).
        from . import secretfile

        secretfile.harden(tmp_path)
        os.replace(tmp_path, path)
    except OSError:
        log.exception("config: could not write %s = %r to %s", key, value, path)
        try:
            tmp_path.unlink()
        except OSError:
            pass
        return False

    reloaded = load_config(path)
    if not _value_took(reloaded.get(key), value):
        log.error(
            "config: wrote `%s` to %s but load_config still reads %s=%r -- the "
            "setting did NOT take. A [table] header in the file, or a second "
            "definition of the same key, is the usual cause; fix the file by "
            "hand.",
            new_line, path, key, reloaded.get(key),
        )
        return False
    return True


def _value_took(loaded: Any, wanted: Any) -> bool:
    """Did the value set_value wrote survive a load_config round trip?

    Deliberately tolerant about TYPE: load_config coerces list fields,
    applies MODE_PROFILES and lets the site manifest override some keys, so
    an exact `==` would report a failure for a value that is on disk and
    correct. What this has to catch is the APP-11 shape -- the key landing
    somewhere load_config cannot see it at all."""
    if isinstance(wanted, bool) or isinstance(loaded, bool):
        return bool(loaded) == bool(wanted)
    return str(loaded).strip() == str(wanted).strip()


# The last config.toml that PARSED, kept beside the live one. APP-4
# (resilience sweep 2026-08-28): "the settings you had yesterday" beats "no
# settings at all", and the difference between the two is a machine that is
# still on the fleet grid and one that has vanished from it.
BACKUP_SUFFIX = ".bak"


def backup_path(path: Path) -> Path:
    return Path(path).with_name(Path(path).name + BACKUP_SUFFIX)


def _refresh_backup(path: Path, text: str) -> None:
    """Remember `text` as the last good config.toml. Never raises.

    Only rewrites when the content actually changed: load_config runs on
    every start AND every ~2 s while the Settings window is open, and
    secretfile.harden spawns icacls on Windows."""
    try:
        target = backup_path(path)
        try:
            if target.read_text(encoding="utf-8") == text:
                return
        except OSError:
            pass
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        # The backup carries the same report token the live file does.
        from . import secretfile

        secretfile.harden(tmp)
        os.replace(tmp, target)
    except Exception:
        log.debug("config: could not refresh %s", backup_path(path), exc_info=True)


def _read_backup(path: Path) -> Optional[dict[str, Any]]:
    """The last good config.toml, parsed -- or None when there isn't one.

    A backup that no longer parses either is None, not a second failure:
    the caller's job is to fall back further, not to raise."""
    try:
        text = backup_path(path).read_text(encoding="utf-8-sig")
        data = tomllib.loads(text)
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return None
    return data if isinstance(data, dict) else None


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    """Load config, creating it with defaults on first run.

    Malformed TOML falls back to defaults rather than crashing the app —
    matches the never-raise ethos used throughout this package. Unlike a
    silent fallback, though, a parse failure is LOUD: logged here (the root
    logger buffers records emitted before setup_logging() configures
    handlers, so this is never lost even this early in startup) and
    recorded on the returned dict under "_config_load_error" so
    validate_config()/app.py's config_problems make an otherwise
    indistinguishable-from-blank-first-run failure visible.

    Reads with encoding="utf-8-sig" + tomllib.loads() rather than a binary
    "rb" + tomllib.load(): PowerShell's Set-Content (windows_bootstrap.ps1,
    windows_upgrade.ps1) prepends a UTF-8 BOM even when overwriting a
    BOM-less file, and a binary tomllib.load() raises TOMLDecodeError on
    that BOM -- see identity.py's load_identity(), which already reads
    identity.json the same way for the same reason.
    """
    ensure_config_exists(path)
    data: Any = {}
    load_error: Optional[str] = None
    from_backup = False
    try:
        text = path.read_text(encoding="utf-8-sig")
        data = tomllib.loads(text)
    except OSError as exc:
        load_error = f"could not read {path}: {exc}"
        log.error("config: %s -- falling back to defaults", load_error)
        data = {}
    except tomllib.TOMLDecodeError as exc:
        # APP-4 (resilience sweep 2026-08-28): before the backup existed this
        # went straight to ALL DEFAULTS -- blank local_root, blank remote AND
        # a blank dashboard_url, which is what stops DashboardReporter being
        # created at all. A machine with a truncated config.toml therefore
        # went dark on the fleet grid at the same moment its settings were
        # lost, and the only route back was a reinstall.
        rescued = _read_backup(path)
        if rescued is not None:
            data = rescued
            from_backup = True
            load_error = (
                f"{path} is not valid TOML ({exc}) -- CCSync is running on the "
                f"last good copy of your settings ({backup_path(path).name})"
            )
            log.error(
                "config: %s. Nothing you changed since that copy was saved is "
                "in effect. Fix or replace config.toml.", load_error,
            )
        else:
            load_error = f"{path} is not valid TOML: {exc}"
            log.error(
                "config: %s -- falling back to ALL DEFAULTS; the file on disk "
                "looks fine to a human but every setting below is now a "
                "default, not what's actually in the file",
                load_error,
            )
            data = {}
    else:
        _refresh_backup(path, text)

    merged = dict(DEFAULTS)
    if isinstance(data, dict):
        merged.update(data)
    # None when the file parsed cleanly -- see validate_config().
    merged["_config_load_error"] = load_error
    # True when the values above came from config.toml.bak rather than
    # config.toml: they are real settings, just possibly stale, so
    # validate_config() must not call them "a DEFAULT".
    merged["_config_from_backup"] = from_backup

    # Role profile: mode="base" flips the sync/popup defaults, but an
    # explicit key in the file always wins.
    profile = MODE_PROFILES.get(str(merged.get("mode", "editor")).strip().lower(), {})
    for key, value in profile.items():
        if not isinstance(data, dict) or key not in data:
            merged[key] = value

    # Defensive type coercion for list fields — a hand-edited TOML file can
    # easily get these wrong (e.g. a bare string instead of a one-item list).
    if not isinstance(merged.get("projects"), list):
        merged["projects"] = []
    if not isinstance(merged.get("syncthing_folder_ids"), list):
        merged["syncthing_folder_ids"] = []
    if not isinstance(merged.get("ignored_resolve_projects"), list):
        merged["ignored_resolve_projects"] = list(DEFAULTS["ignored_resolve_projects"])

    _apply_site_manifest(merged, data)

    return merged


# What the SERVER is allowed to fill in, and under what name it publishes it:
#   config key -> (manifest key, "how do we know the file didn't set it")
#
# "absent"  -- the key is not in config.toml at all. Used where a blank/zero
#              value in the file is itself a MEANINGFUL setting: the transport
#              knobs disable their rclone flag when set to "" or 0 (see
#              DEFAULTS above), so "" from a user is not the same as "unset".
# "blank"   -- the key is absent OR blank. Used for server_p_unc, where ""
#              already means "work it out for me" and "off" is the kill
#              switch that must survive.
_SITE_CONFIG_KEYS: dict[str, tuple[str, str]] = {
    # The grade swap's SMB target. It was derived from dashboard_url's host
    # plus remote_root's tail (drive_swap.derive_server_unc) -- a derivation
    # that only holds where the NAS shares a dataset under its own name, i.e.
    # TrueNAS. A Synology serves /volume1/<share>/<tree> as
    # \\host\<share>\<tree>, and a NAS whose SMB name differs from its SFTP
    # path cannot be derived at all (WP0 step 3, 2026-08-17).
    "server_p_unc": ("smb_unc", "blank"),
    # NOT a preference -- a property of the NAS's sshd, which no client can
    # discover. DSM 7.2's OpenSSH 8.2p1 has no limits@openssh.com, and the
    # fleet's measured-good 255Ki silently TRUNCATES every download at
    # 539,000,832 bytes against it; 64Ki is that box's ceiling, 255Ki stays
    # right for TrueNAS (Synology spike 6, 2026-08-17).
    "sftp_chunk_size": ("sftp_chunk_size", "absent"),
    "sftp_concurrency": ("sftp_concurrency", "absent"),
}


def _apply_site_manifest(merged: dict[str, Any], data: Any) -> None:
    """Fill in what only the SERVER knows, from the cached site manifest.

    Precedence, deliberately: an explicit value in config.toml wins over the
    manifest, the manifest wins over the built-in default, and the built-in
    default still applies when neither exists -- so a TrueNAS install that
    has never seen a manifest behaves exactly as it did before this existed.

    The CACHE is read, never the network: this runs at startup, on the path
    that must work offline. site.py's fetch is the installers' job.
    """
    try:
        from . import site as site_mod

        file_keys = data if isinstance(data, dict) else {}
        wanted = {}
        for key, (site_key, rule) in _SITE_CONFIG_KEYS.items():
            if key in file_keys and (rule == "absent" or str(file_keys[key]).strip()):
                continue
            wanted[key] = site_key
        if not wanted:
            return

        site = site_mod.cached_site()
        if not site:
            return
        for key, site_key in wanted.items():
            value = site.get(site_key)
            # "" / 0 from the manifest means "the server didn't say", never
            # "switch this off" -- the server has no business disabling an
            # editor's transport tuning.
            if value in ("", 0, None):
                continue
            merged[key] = value
    except Exception:
        # Never fatal: every key here has a working built-in fallback, and
        # nothing about a missing manifest may stop a config load.
        log.debug("site manifest not applied to config", exc_info=True)


def _needs_dns(url: str) -> bool:
    """True when transport.classify would have to ask DNS about `url`: plain
    http to a dotted name that is not an IP literal, not an intranet suffix
    and not a reserved name. Everything else it answers from the shape."""
    import ipaddress
    import urllib.parse

    from . import transport as transport_mod

    try:
        parsed = urllib.parse.urlparse(url)
        if (parsed.scheme or "").lower() != "http":
            return False
        host = (parsed.hostname or "").strip().rstrip(".").lower()
        if not host or "." not in host:
            return False
        try:
            ipaddress.ip_address(host)
            return False
        except ValueError:
            pass
        if host.endswith(transport_mod.LOCAL_SUFFIXES + transport_mod.RESERVED_SUFFIXES):
            return False
        if any(host == d or host.endswith("." + d) for d in transport_mod.RESERVED_DOMAINS):
            return False
        return True
    except Exception:
        return False


def dashboard_url_problem(url: Any, lookup: bool = True) -> tuple[str, str]:
    """("error" | "warning" | "", sentence) for a dashboard address (LG-4,
    docs/LEGAL_GAP_FEATURES_PLAN.md 4.4, 2026-09-25).

    Plain http on the public internet is an error: transport.CleartextGuard
    refuses to send anything there, sign-in passwords included. Plain http on
    the studio network or a tailnet is a note, and never more: the live fleet
    runs on one. `transport.classify` is the one rule; an address it cannot
    judge (a name that does not resolve) is never an error.

    `lookup=False` (G1a review round 1, 2026-09-25): a name only DNS could
    judge is answered as the studio-network note WITHOUT the lookup.
    getaddrinfo on a machine with broken DNS blocks for seconds, and this is
    asked at startup (CompanionApp.__init__) and by the settings window; the
    transport guard still does the lookup before anything is sent, so the
    refusal itself never depends on this answer."""
    from . import transport as transport_mod

    text = str(url or "").strip()
    if not text:
        return "", ""
    if not lookup and _needs_dns(text):
        return "warning", DASHBOARD_URL_LOCAL_HTTP
    kind = transport_mod.classify(text)
    if kind == transport_mod.HTTP_PUBLIC:
        return "error", DASHBOARD_URL_PUBLIC_HTTP
    if kind == transport_mod.HTTP_LOCAL:
        return "warning", DASHBOARD_URL_LOCAL_HTTP
    return "", ""


# Editor-visible (the settings window shows them): no em dashes.
DASHBOARD_URL_PUBLIC_HTTP = (
    "The dashboard address is plain http on the internet, so CCSync will not "
    "send anything to it. Ask your admin for its https address.")
DASHBOARD_URL_LOCAL_HTTP = (
    "This address is not https. It is fine on your studio network or tailnet.")


def validate_config(cfg: dict[str, Any], for_save: bool = False) -> tuple[list[str], list[str]]:
    """Return (errors, warnings) describing problems with `cfg`.

    `for_save` (LG-4, 2026-09-25): a SAVE of a public plain-http
    `dashboard_url` is an error that refuses the save; at START the same
    address is only a warning, because an error here stops the lanes (DEL-3)
    and nothing in the legal-gap work may stop sync. The transport guard
    refuses the sends either way.

    Exists because the failure mode these catch is silence: a blank
    `remote_root`, or a `remote` naming a nonexistent rclone stanza, doesn't
    crash anything -- it just means nothing ever syncs and no lane reports
    why. Callers log these at startup rather than raising; the never-raise
    ethos used throughout this package still applies.

    The split matters. **errors** stop syncing outright -- since 0.4.5 they
    genuinely do: app._start_lanes() refuses to start the lanes or the
    sequencer while any is present (AUDIT_2 DEL-3). **warnings** degrade one
    specific feature and are genuinely optional otherwise -- notably
    `projects` / `active_project`, which do NOT scope the rclone lanes.

    What DOES scope them, in managed mode (i.e. whenever `dashboard_url` is
    set -- the default): the dashboard's per-editor selection. Only the
    projects an editor has TICKED sync, and the sequencer syncs them ONE AT
    A TIME. The old claim that "lanes A and B sync local_root <-> remote_root
    as whole trees, so the entire structure replicates verbatim" is legacy
    non-managed behaviour and was materially misleading (AUDIT_2 UX-21).
    `active_project` only supplies the destination the popup fixer suggests
    for editor-added media, and `projects` only pairs with
    `syncthing_folder_ids` for lane C's folder-ID check.
    """
    errors: list[str] = []
    warnings: list[str] = []

    load_error = cfg.get("_config_load_error")
    if load_error and cfg.get("_config_from_backup"):
        # APP-4 (2026-08-28): still an ERROR, so it reaches config_problems
        # and stops the lanes until a human looks -- but the old wording
        # ("every setting below is a DEFAULT") would be a lie here.
        errors.append(
            f"config.toml could not be read, so CCSync loaded the last good "
            f"copy of your settings instead -- {load_error}"
        )
    elif load_error:
        errors.append(
            f"config.toml failed to load and every setting below is a DEFAULT, "
            f"not what's in the file -- {load_error}"
        )

    raw_local_root = cfg.get("local_root", "")
    if not isinstance(raw_local_root, str):
        # PRESENT AND WRONG-TYPED, the same failure class the log_path check
        # below exists for: `local_root = 5` is valid TOML, and str()-ing it
        # here reported "local_root does not exist: 5" while the real fault
        # was Path(5)'s TypeError inside resolved_local_root -- which used to
        # kill the windowed exe on the _start_lut_link() call, before the tray
        # icon existed (COMP-CORE-4, 2026-08-14).
        errors.append(
            f"local_root must be a path string, got {raw_local_root!r} -- "
            f"nothing syncs until it names this machine's sync root"
        )
    elif not raw_local_root.strip():
        errors.append(
            "local_root is blank -- the timeline watcher and both rclone lanes "
            "have no tree to work against; set it to this machine's sync root"
        )
    elif not Path(raw_local_root.strip()).expanduser().exists():
        errors.append(f"local_root does not exist: {raw_local_root.strip()}")

    if not str(cfg.get("remote", "")).strip():
        errors.append("remote is blank -- set it to the rclone remote name from rclone.conf")

    remote_root = str(cfg.get("remote_root", "")).strip()
    if not remote_root:
        errors.append(
            "remote_root is blank -- rclone would target the remote's default "
            "directory, which for SFTP is your home directory on the NAS, not "
            "the project tree. Set the absolute NAS path your admin gave you, "
            "e.g. /mnt/<pool>/<share>/<tree> (TrueNAS) or "
            "/volume1/<share>/<tree> (Synology)"
        )
    elif not remote_root.startswith("/"):
        errors.append(
            f"remote_root is not absolute: {remote_root!r} -- an SFTP session "
            f"starts in your home directory on the NAS, so this resolves to "
            f"~/{remote_root} and will miss the project tree"
        )

    # remote_down (2026-09-25): WARNINGS only. A bad download route parks
    # lane B on its own (paused, nothing deleted) and never touches uploads,
    # so it is not a reason to stop the whole companion syncing.
    remote_down = str(cfg.get("remote_down") or "").strip()
    remote_down_root = str(cfg.get("remote_down_root") or "").strip()
    if remote_down_root and not remote_down:
        warnings.append(
            "remote_down_root is set but remote_down is blank -- it is ignored, "
            "and downloads use remote/remote_root")
    if remote_down and remote_down.rstrip(":") == str(cfg.get("remote", "")).strip():
        warnings.append(
            "remote_down names the same rclone remote as remote -- downloads "
            "take the same route either way; leave remote_down blank")
    if remote_down and not remote_down_root:
        warnings.append(
            f"remote_down is set and remote_down_root is blank, so downloads read "
            f"{remote_root or '(blank remote_root)'} on {remote_down}. That is "
            f"only right if {remote_down} is a second route to the same server "
            f"with the same paths; a tunnel serving the tree as its root needs "
            f'remote_down_root = "/"')

    if not str(cfg.get("editor_name", "")).strip():
        warnings.append(
            "editor_name is blank -- popup 'Fix' destinations will land in "
            "'B-roll/Editor Added/' with an empty name component, and (with "
            "require_login=false) dashboard reporting silently stops entirely: "
            "the server rejects a blank editor_name on every report. Local "
            "rclone/Syncthing sync lanes are unaffected either way."
        )
    if not str(cfg.get("active_project", "")).strip():
        warnings.append(
            "active_project is blank -- the popup fixer has no project to file "
            "editor-added media into, so it will suggest a destination at the "
            "root of the tree. Which projects sync is decided by your ticks on "
            "the dashboard, not by this key."
        )

    # Absent is fine (load_config merges DEFAULTS in); PRESENT AND WRONG is
    # the failure being caught here.
    log_path = cfg.get("log_path", DEFAULTS["log_path"])
    if not isinstance(log_path, str) or not log_path.strip():
        # setup_logging() does log_path.parent.mkdir() on Path(cfg["log_path"])
        # with no coercion: a non-str raises TypeError and a blank string
        # raises PermissionError, both of which used to kill the windowed exe
        # before it could say why (AUDIT_2 CORE-H2).
        errors.append(
            f"log_path must be a non-blank path string, got {log_path!r} -- "
            f"the default is {DEFAULTS['log_path']!r}"
        )

    folder_ids = cfg.get("syncthing_folder_ids") or []
    projects = cfg.get("projects") or []
    if folder_ids and len(folder_ids) != len(projects):
        warnings.append(
            f"syncthing_folder_ids has {len(folder_ids)} entry/entries but "
            f"projects has {len(projects)} -- they are positional pairs, so "
            f"lane C's folder-ID check will be skipped or mismatched"
        )

    dashboard_url = str(cfg.get("dashboard_url", "")).strip()
    if not dashboard_url:
        # Since 2026-08-17 this key has no default at all -- it used to carry
        # one deployment's tailnet IP, i.e. a compiled-in tenant identity, and
        # a companion nobody had configured phoned that home (WP0,
        # docs/SYNOLOGY_PORT_PLAN.md). So "blank" now means "nobody has
        # pointed this install at a dashboard" as often as it means "the admin
        # switched reporting off", and the difference has to be SAID.
        #
        # A WARNING, not an error, on purpose: errors here stop the lanes
        # outright (DEL-3), and a blank dashboard_url breaks nothing the lanes
        # themselves do -- it breaks SIGN-IN, which app.py already gates on and
        # already names ("sign-in required (require_login=true) -- sync lanes/
        # sequencer will not start"). Two gates for one fault would have made
        # every legacy non-managed install unstartable for a reason it does not
        # have.
        message = (
            "dashboard_url is blank -- this companion is not pointed at any "
            "dashboard, so there is no reporting, no managed sync selection, "
            "no upgrade channel and no site manifest. Set it to the URL your "
            "admin gave you (the installer normally writes it)"
        )
        if bool(cfg.get("require_login", DEFAULTS["require_login"])):
            message += (
                " -- and require_login is on, so nobody can sign in and NO "
                "SYNC LANE WILL EVER START until it is set"
            )
        warnings.append(message)
    else:
        if not (dashboard_url.startswith("http://") or dashboard_url.startswith("https://")):
            warnings.append(
                f"dashboard_url is set but doesn't start with http:// or https://: "
                f"{dashboard_url!r} -- the dashboard reporter will fail to post"
            )
        if not str(cfg.get("dashboard_token", "")).strip():
            warnings.append(
                "dashboard_url is set but dashboard_token is blank -- reports will "
                "be sent without the X-CCSync-Token header, which the dashboard "
                "server may reject"
            )
        # A lookup only for a SAVE (G1a review round 1): at start the answer
        # is a warning either way, and startup must not wait on DNS.
        level, sentence = dashboard_url_problem(dashboard_url, lookup=for_save)
        if level == "error" and for_save:
            errors.append(f"dashboard_url {dashboard_url!r}: {sentence}")
        elif level:
            warnings.append(f"dashboard_url {dashboard_url!r}: {sentence}")

    # LG-1: the four reporting switches are bools. A wrong-typed one is read
    # as OFF (telemetry_policy._switch_value, the direction that withholds),
    # so it is a warning: it costs a report field, never sync.
    for key in ("report_resolve_project", "report_local_manifest",
                "report_media_tree", "report_input_idle"):
        if key in cfg and not isinstance(cfg.get(key), bool):
            warnings.append(
                f"{key} must be true or false, got {cfg.get(key)!r} -- treated as "
                f"false, so this computer does not report it"
            )

    try:
        report_interval = float(cfg.get("dashboard_report_interval", DEFAULTS["dashboard_report_interval"]))
        if report_interval <= 0:
            raise ValueError
    except (TypeError, ValueError):
        errors.append(
            f"dashboard_report_interval must be a positive number, got "
            f"{cfg.get('dashboard_report_interval')!r}"
        )

    mode = str(cfg.get("mode", "editor")).strip().lower()
    if mode not in MODE_PROFILES:
        warnings.append(
            f"unknown mode {cfg.get('mode')!r} -- treated as 'editor' "
            f"(valid: {', '.join(sorted(MODE_PROFILES))})"
        )

    # Every numeric key whose bad value raises inside CompanionApp.__init__ /
    # _build_lanes rather than being caught here. The loop used to omit
    # exactly the ones that crash: poll_interval="fast" (which run()'s own
    # comment names as the case it protects against), transfers="four",
    # scan_interval_up="soon" and watch_debounce_seconds=None all produced
    # errors == [] and then raised at construction, taking the windowed exe
    # down with no log line (AUDIT_2 CORE-M4).
    for key in (
        "selection_poll_interval", "project_rotation_seconds", "sequencer_idle_seconds",
        "selection_fetch_ttl", "project_roots_ttl",
        "dashboard_report_interval_active", "manifest_refresh_interval", "media_tree_refresh_interval",
        "popup_snooze_seconds", "resolve_scripting_warning_interval",
        "poll_interval", "transfers", "scan_interval_up", "scan_interval_down",
        "watch_debounce_seconds",
        # Transport tuning: a string in sftp_concurrency is the same class of
        # bug -- it crashes lane construction.
        "sftp_concurrency", "sftp_connections", "checkers",
        "lane_c_max_folder_concurrency",
        "express_debounce_seconds", "express_max_batch",
    ):
        try:
            value = float(cfg.get(key, DEFAULTS[key]))
            if value <= 0:
                raise ValueError
        except (TypeError, ValueError):
            errors.append(f"{key} must be a positive number, got {cfg.get(key)!r}")

    # Same, but 0 is legal here: it means "disable this behaviour entirely".
    for key in ("structure_clone_every_n_passes", "orphan_scan_every_n_passes"):
        try:
            if float(cfg.get(key, DEFAULTS[key])) < 0:
                raise ValueError
        except (TypeError, ValueError):
            errors.append(
                f"{key} must be a number >= 0 (0 disables it), got {cfg.get(key)!r}"
            )

    # WARNINGS, not errors, and deliberately so. Everything in the numeric
    # loop above either crashes construction or scopes what syncs; these two
    # only tune how patient the shutdown/keep-awake guards are, and
    # coerce_numeric already falls back to the packaged default. Making them
    # errors would mean a typo in a power-management knob sets
    # config_problems -- which STOPS every lane (DEL-3) and, since
    # _shutdown_block_reason() returns None on config_problems, switches off
    # the very guards the key was being tuned for.
    for key in ("keep_awake_stale_seconds", "keep_awake_max_hold_seconds"):
        try:
            value = float(cfg.get(key, DEFAULTS[key]))
            if value <= 0:
                raise ValueError
        except (TypeError, ValueError):
            warnings.append(
                f"{key} must be a positive number, got {cfg.get(key)!r} -- "
                f"using the default ({DEFAULTS[key]})"
            )
    # Same class, but 0 is legal (it means "first warning only").
    try:
        value = float(cfg.get("drive_reminder_minutes", DEFAULTS["drive_reminder_minutes"]))
        if value < 0:
            raise ValueError
    except (TypeError, ValueError):
        warnings.append(
            f"drive_reminder_minutes must be a number >= 0 (0 disables the "
            f"reminders), got {cfg.get('drive_reminder_minutes')!r} -- using the "
            f"default ({DEFAULTS['drive_reminder_minutes']})"
        )
    # CR-383: the same class again (0 = the check is off).
    try:
        value = float(cfg.get("unopened_scan_minutes", DEFAULTS["unopened_scan_minutes"]))
        if value < 0:
            raise ValueError
    except (TypeError, ValueError):
        warnings.append(
            f"unopened_scan_minutes must be a number >= 0 (0 turns the check "
            f"off), got {cfg.get('unopened_scan_minutes')!r} -- using the "
            f"default ({DEFAULTS['unopened_scan_minutes']})"
        )
    # CR-319: a WARNING, like the two above, and never an error. A bad value
    # here crashes nothing (coerce_count falls back to the default) and
    # scopes nothing that syncs -- it only decides whether a busy project may
    # go again before a quiet one is re-checked -- so it must not become a
    # config_problems entry, which stops every lane (DEL-3).
    # 2026-11-05, the same class as lane_b_idle_recheck_seconds below: a bad
    # value falls back to the default and scopes nothing that syncs, so a
    # warning, never an error.
    for key, off in (("lane_a_verify_seconds", "re-checks every pass"),
                     ("sftp_connections_verify", "uses sftp_connections"),
                     ("checkers_verify", "uses checkers")):
        try:
            value = float(cfg.get(key, DEFAULTS[key]))
            if value < 0:
                raise ValueError
        except (TypeError, ValueError):
            warnings.append(
                f"{key} must be a number >= 0 (0 {off}), got {cfg.get(key)!r} -- "
                f"using the default ({DEFAULTS[key]})"
            )
    try:
        value = float(cfg.get("lane_b_idle_recheck_seconds",
                              DEFAULTS["lane_b_idle_recheck_seconds"]))
        if value < 0:
            raise ValueError
    except (TypeError, ValueError):
        warnings.append(
            f"lane_b_idle_recheck_seconds must be a number >= 0 (0 disables the "
            f"skip-ahead), got {cfg.get('lane_b_idle_recheck_seconds')!r} -- using the "
            f"default ({DEFAULTS['lane_b_idle_recheck_seconds']})"
        )

    # A WARNING, and it must never become an error. Errors stop every sync
    # lane (DEL-3), and a machine with no ffmpeg is a machine that syncs
    # perfectly well and merely cannot make its own proxies -- the notifier
    # still tells it which clips are missing them. Only checked when
    # generation is actually on, so an editor is never warned about a binary
    # this machine was never going to run.
    if proxy_generation_enabled(cfg):
        ffmpeg_path = str(cfg.get("ffmpeg_path", DEFAULTS["ffmpeg_path"]) or "").strip()
        if not ffmpeg_path:
            warnings.append(
                "ffmpeg_path is blank but proxy generation is on -- no proxies "
                "will be generated on this machine; syncing is unaffected"
            )
        elif not _ffmpeg_resolves(ffmpeg_path):
            warnings.append(
                f"ffmpeg not found ({ffmpeg_path!r}) but proxy generation is on "
                f"-- this machine will report missing proxies and generate none. "
                f"Install ffmpeg (or set ffmpeg_path to it), or set "
                f"proxy_gen_enabled = false. Syncing is unaffected either way."
            )

    # The project-library walk (docs/LIBRARY_WALK_PLAN.md, 2026-08-26).
    # WARNINGS, never errors: an unreadable library costs nothing but the old
    # API walk, and stopping every sync lane over a Resolve-side read
    # optimisation would be wildly out of proportion (DEL-3).
    try:
        port = int(cfg.get("library_db_port", DEFAULTS["library_db_port"]))
        if not (0 < port < 65536):
            raise ValueError
    except (TypeError, ValueError):
        warnings.append(
            f"library_db_port must be a TCP port number, got "
            f"{cfg.get('library_db_port')!r} -- using the default "
            f"({DEFAULTS['library_db_port']})"
        )

    # A password with nothing to send it to is the shape of a half-finished
    # edit, and it is silent: the locator falls back to Resolve's log, finds
    # a host, and uses THAT library with this password -- or finds nothing
    # and quietly walks the API forever while the editor believes they
    # configured something.
    if str(cfg.get("library_db_password", "") or "") and not str(
            cfg.get("library_db_host", "") or "").strip():
        warnings.append(
            "library_db_password is set but library_db_host is blank -- the "
            "password is only used for whichever library Resolve's own log "
            "names, if any. Set library_db_host to be sure which library is "
            "being read."
        )

    scheme = str(cfg.get("lane_c_pause_scheme", DEFAULTS["lane_c_pause_scheme"])).strip().lower()
    if scheme not in ("none", "rotate"):
        warnings.append(
            f"unknown lane_c_pause_scheme {cfg.get('lane_c_pause_scheme')!r} -- "
            f"treated as 'none' (valid: none, rotate)"
        )

    return errors, warnings


# What may follow an ignored project name and still be the SAME scratch
# project: Resolve's duplicate suffix -- "New Doc 1", "New Doc 2",
# "Untitled Project (3)". Nothing else ("New Doc Final" is a real project).
_NUMBERED_DUPLICATE_RE = re.compile(r"^[\s_\-]*[\(\[]?\d+[\)\]]?$")


def normalize_ignored_projects(values: Any) -> set[str]:
    """The `ignored_resolve_projects` config list as a normalized match set.

    Normalization is strip + lower + internal-whitespace collapse, so a
    hand-edited "  New  Doc " entry still matches Resolve's "New Doc".
    Blank/garbage entries are dropped; a non-list (already coerced by
    load_config, but this is also called with raw values) yields an empty
    set, i.e. "ignore nothing" -- never an exception.
    """
    try:
        items = list(values or [])
    except TypeError:
        return set()
    normalized: set[str] = set()
    for value in items:
        if value is None:
            continue
        try:
            text = " ".join(str(value).split()).lower()
        except Exception:
            continue
        if text:
            normalized.add(text)
    return normalized


def is_ignored_project(name: Any, ignored: Any) -> bool:
    """True if `name` is one of the ignored scratch/utility Resolve projects.

    Matching is a PREFIX match, not equality: Resolve names duplicates of its
    scratch projects "New Doc 1", "New Doc 2", "Untitled Project (3)", and
    the Blackmagic Proxy Generator's helper project counts up like that all
    day. Only a trailing number (with optional spaces/dashes/underscores and
    optional brackets) is allowed after the ignored name -- "New Documentary"
    and "New Doc Final" are real projects and never match.

    `ignored` may be the raw config list or an already-normalized set; both
    are accepted so callers can normalize once at construction. Never raises.
    """
    try:
        candidate = " ".join(str(name or "").split()).lower()
    except Exception:
        return False
    if not candidate:
        return False

    if isinstance(ignored, (set, frozenset)):
        entries = ignored
    else:
        entries = normalize_ignored_projects(ignored)

    for entry in entries:
        if candidate == entry:
            return True
        if candidate.startswith(entry):
            if _NUMBERED_DUPLICATE_RE.match(candidate[len(entry):]):
                return True
    return False


def coerce_numeric(cfg: dict[str, Any], key: str, default: Any) -> float:
    """float(cfg[key]) with the packaged default as a never-raise fallback.

    validate_config() now flags these, and _start_lanes() refuses to run on
    an error -- but CompanionApp is still CONSTRUCTED first, and construction
    must not raise on a hand-edited value (that is the failure mode with no
    log line and no tray)."""
    try:
        value = float(cfg.get(key, default))
        if value <= 0:
            raise ValueError
        return value
    except (TypeError, ValueError):
        log.error("config: %s=%r is not a positive number -- using %r", key, cfg.get(key), default)
        return float(default)


def coerce_count(cfg: dict[str, Any], key: str, default: Any) -> int:
    """coerce_numeric's sibling for the "every N passes, 0 disables" knobs.

    Same never-raise contract and the same reason for existing (construction
    must survive a hand-edited value -- see coerce_numeric), but 0 is a legal
    value here rather than an error, so these cannot go through
    coerce_numeric's positive-only gate. A negative number is garbage and
    falls back to the packaged default."""
    try:
        value = int(float(cfg.get(key, default)))
        if value < 0:
            raise ValueError
        return value
    except (TypeError, ValueError):
        log.error(
            "config: %s=%r is not a number >= 0 (0 disables it) -- using %r",
            key, cfg.get(key), default,
        )
        return int(default)


def proxy_generation_enabled(cfg: dict[str, Any]) -> bool:
    """Whether THIS machine should encode the missing proxies itself.

    Tri-state: an explicit `proxy_gen_enabled` (true or false) wins outright;
    absent/None -- the shipped default -- derives `not lane_b_enabled`.

    That derivation is not a preference, it is the lane-B sweep. Lane B is
    `rclone sync`, the one verb in this system that DELETES local files, and a
    proxy generated locally for a SYNCED project exists nowhere on the NAS --
    so the next lane-B pass moves it into .ccsync-trash and the encode is
    thrown away. The loop only closes through the machine whose local_root IS
    the NAS tree (the base rig, which runs lane_b_enabled=false): editor
    originals go up lane A, the base rig generates, and lane B fans the result
    back out to the fleet. So generation defaults on exactly where the result
    lands somewhere it survives and reaches everyone.

    Editors can still force it on -- proxies for projects lane B never touches
    do survive -- and the NOTIFIER is unconditional either way: knowing a clip
    is invisible to the fleet is useful on every machine.

    The base rig gets `lane_b_enabled = False` from MODE_PROFILES rather than
    from this function noticing `sync_enabled` is off. Deliberate: "sync is
    off" is NOT the same claim as "lane B will never sweep this tree". An
    editor who disables sync for a week, generates proxies while away, then
    re-enables it hands the next lane-B pass a tree full of files the NAS has
    never seen -- which is precisely the sweep this derivation exists to dodge.

    Never raises: a hand-edited non-boolean falls back to the derivation.
    """
    value = cfg.get("proxy_gen_enabled", DEFAULTS["proxy_gen_enabled"])
    if isinstance(value, bool):
        return value
    if value is not None:
        # bool("false") is True, so a string here cannot be coerced honestly.
        log.error(
            "config: proxy_gen_enabled=%r is not true/false -- deriving it "
            "from lane_b_enabled instead", value,
        )
    return not bool(cfg.get("lane_b_enabled", DEFAULTS["lane_b_enabled"]))


# ffmpeg's own -b:v grammar, narrowed to what this app writes: a number with
# an optional K/M multiplier ("7M", "700k", "2.5M").
_BITRATE_RE = re.compile(r"^\d+(\.\d+)?[KkMm]?$")


def coerce_bitrate(cfg: dict[str, Any], key: str, default: Any) -> str:
    """An ffmpeg -b:v value from config, with the packaged default as a
    never-raise fallback.

    ffmpeg gives no useful protection here: a bogus -b:v either kills the
    spawn (one failed encode per clip, for as long as the value stays wrong)
    or is parsed as something else entirely -- "fast" reads as 0 bits/s, which
    encodes an unwatchable proxy rather than an error. Same contract as
    coerce_numeric: garbage is LOGGED and the packaged default is used."""
    value = cfg.get(key, default)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        # A bare number is bits per second, which is what ffmpeg reads it as.
        return str(value)
    if isinstance(value, str) and _BITRATE_RE.match(value.strip()):
        return value.strip()
    log.error(
        "config: %s=%r is not an ffmpeg bitrate like \"7M\" or \"700k\" -- using %r",
        key, value, default,
    )
    return str(default)


def _ffmpeg_resolves(ffmpeg_path: str) -> bool:
    """Cheap "is there a binary at all" check for validate_config().

    Deliberately NOT a -version probe: this runs at startup before anything is
    on screen, and the runnable check belongs to the generator (which caches
    it). which() first because it is the one that knows about PATHEXT -- an
    absolute "C:\\tools\\ffmpeg" is really ffmpeg.exe on disk."""
    try:
        candidate = str(Path(str(ffmpeg_path)).expanduser())
        if shutil.which(candidate) is not None:
            return True
        return Path(candidate).exists()
    except Exception:
        # Unresolvable for some other reason -- say nothing rather than warn
        # about an ffmpeg that may well be fine.
        return True


def resolved_log_path(cfg: dict[str, Any]) -> Path:
    """Never raises. A non-str or blank `log_path` falls back to the packaged
    default -- Path(5) raises TypeError, and this is called from
    CompanionApp.__init__, _build_lanes AND setup_logging, i.e. three places
    where an exception means the windowed exe vanishes silently (AUDIT_2
    CORE-H2). validate_config() reports the bad value."""
    raw = cfg.get("log_path", DEFAULTS["log_path"])
    if not isinstance(raw, str) or not raw.strip():
        raw = DEFAULTS["log_path"]
    try:
        return Path(raw).expanduser()
    except Exception:
        return Path(DEFAULTS["log_path"]).expanduser()


def resolved_local_root(cfg: dict[str, Any]) -> Path:
    """Never raises, for the same reason resolved_log_path() doesn't: a
    hand-edited or mis-templated `local_root = 5` is valid TOML, and this is
    the FIRST statement of _start_lut_link(), which start() calls outside any
    try -- so Path(5)'s TypeError tore the process down before the tray icon
    existed, leaving the editor with no tray, no toast and only a log line
    they had no tray menu item to open (COMP-CORE-4, 2026-08-14).

    A non-str value degrades to Path(""), i.e. exactly the "we don't know
    where the tree is" state every caller already refuses on (fixer's
    CORE-H1 guard, _local_root_is_broken); validate_config() reports the bad
    value."""
    raw = cfg.get("local_root", "")
    if not isinstance(raw, str):
        raw = ""
    try:
        return Path(raw).expanduser()
    except Exception:
        return Path("")
