"""ffmpeg/ffprobe wrappers for the companion's proxy generator.

REHOMED from `broll/indexer/broll_index/ffmpeg_tools.py` (2026-08-10), copied
rather than imported -- same call as `music_worker.py:1-16`. The indexer is a
base-rig pipeline with its own venv and a system ffmpeg on PATH; the companion
is a frozen, windowed app on every editor machine, so the two modules cannot
share a file without dragging the indexer's assumptions onto the fleet. What
changed in the move:

  * every entry point takes `ffmpeg_path` (the `ffmpeg_path` config key). The
    indexer hardcodes the bare name "ffmpeg" because PATH is guaranteed there;
    on an editor machine the binary is wherever the installer put it, and a
    LaunchAgent's PATH is /usr/bin:/bin:/usr/sbin:/sbin (see the INST-7 note in
    the generated config.toml -- the same reason `rclone_path` exists).
  * every subprocess carries `creationflags=_win_creationflags()`. The indexer
    runs in a console; the companion does not (build.spec, console=False), so
    an unflagged spawn flashes a black window on the editor's desktop for each
    probe.
  * `ffmpeg_available()` is new, modeled on `rclone_lane.rclone_available` --
    ffmpeg is optional here (absent = notifier-only), so "is it there?" is a
    question this module has to answer without raising, and cheaply enough to
    ask on every tick.
  * the encoding functions became PURE ARGV BUILDERS. The indexer's
    `build_proxy` runs, verifies and retries in one call; the companion's
    proxy_gen needs Popen with a drained stderr pipe, a 2 s poll for "the user
    came back", and a kill path -- none of which fits inside a subprocess.run.
    Splitting argv from execution also makes the flag set testable without an
    ffmpeg anywhere near the suite.
  * `probe_video()` gained timecode extraction (ship-blocker: Resolve's
    LinkProxyMedia refuses a proxy whose timecode does not match the original,
    proxy_relink.py:35-37) plus audio facts, and lost `shot_date`, which only
    the search index cares about.

The browser-preview spec below is deliberately IDENTICAL to the b-roll one, so
a proxy generated for a YouTube download doubles as its b-roll preview. If the
b-roll side ever changes, this file has to change with it -- test_ffmpeg_tools
asserts the whole preview flag subsequence literally AND compares it against
the indexer's own build_proxy by importing that module (audit F8, 2026-09-17:
the literal alone failed nothing when the other side moved).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger("ccsync.ffmpeg")

# Decode subprocess output as UTF-8 rather than the system codepage. Windows
# defaults to the locale codec (cp1252 here, cp950 on a zh-TW box), which
# raises UnicodeDecodeError on ffprobe/ffmpeg output carrying CJK titles or
# metadata -- real archive filenames hit this immediately. errors="replace"
# keeps a stray undecodable byte from killing a whole encode.
TEXT_UTF8 = {"text": True, "encoding": "utf-8", "errors": "replace"}


class UnreadableMediaError(RuntimeError):
    """This file cannot be read as media -- not a transient failure.

    Seen on the real archive: a 108 MB .mp4 with a valid `ftyp` header but no
    `moov` atom, i.e. an incomplete download. Re-running will never fix it, so
    the message needs to say WHY rather than just echoing the command line.

    The companion raises this for subprocess plumbing failures too (ffprobe
    missing, timing out, emitting non-JSON). The caller -- proxy_gen -- has
    exactly one response to any of them: count the attempt and move on to the
    next clip. Two exception types would buy it nothing and give it a way to
    crash its own worker thread.
    """


def _win_creationflags() -> int:
    """CREATE_NO_WINDOW: a duplicate of `rclone_lane._win_creationflags`
    (:326-334), which itself mirrors `upgrade._default_spawn`. Copied a third
    time rather than imported because this module must not pull the sync
    package in (proxy generation runs on the base rig with `sync_enabled=false`
    and no lane objects at all), and one `if sys.platform` is a smaller debt
    than that import edge. Every ffmpeg/ffprobe spawn needs it: the companion
    is a windowed build (build.spec, console=False), so an unflagged spawn
    flashes a console window on the editor's desktop -- and the generator
    spawns one per clip, unattended, which would be a strobe light.
    A no-op (0) off Windows."""
    if sys.platform == "win32":
        return subprocess.CREATE_NO_WINDOW
    return 0


# ---------------------------------------------------------------------------
# locating the binaries
# ---------------------------------------------------------------------------

def _managed_binary(name: str) -> Optional[str]:
    """The companion-installed copy of a bare `ffmpeg`/`ffprobe`, or None.

    sidecar_tools (2026-08-16) puts a pinned static ffmpeg + ffprobe into the
    same tools dir yt-dlp lives in, because no editor machine had one and the
    local YouTube downloader cannot merge without it. It is a FALLBACK behind
    PATH on purpose: an editor's own install (`winget install Gyan.FFmpeg`,
    brew) keeps winning, exactly as before, and this only answers when the
    bare name resolves to nothing. Only the bare default names are mapped --
    an explicit `ffmpeg_path` that does not exist stays not-found rather than
    silently running a different binary. Deferred import: sidecar_tools
    imports this module for the own-install check."""
    stem = os.path.basename(name).lower()
    for suffix in (".exe", ""):
        if stem.endswith(suffix):
            stem = stem[: len(stem) - len(suffix)] if suffix else stem
            break
    if stem not in ("ffmpeg", "ffprobe") or os.path.dirname(name):
        return None
    try:
        from . import sidecar_tools
        candidate = sidecar_tools.managed_path(stem)
        return str(candidate) if candidate.is_file() else None
    except Exception:
        return None


def _resolve_binary(path: str, managed_fallback: bool = True) -> Optional[str]:
    """Absolute path to `path`, or None if it isn't there. Never raises.

    A bare name goes through PATH first and then, unless `managed_fallback`
    is off, the companion's own tools dir (_managed_binary)."""
    try:
        if not os.path.isabs(path):
            found = shutil.which(path)
            if found is None and managed_fallback:
                found = _managed_binary(path)
            return found
        return path if os.path.exists(path) else None
    except OSError:
        return None


def spawn_argv(cmd) -> list[str]:
    """`cmd` with argv[0] resolved the way ffmpeg_available resolved it.

    bug-comp-media-1 (2026-09-24): the argv builders put the CONFIG value
    (the bare default "ffmpeg") at argv[0], and Popen looks only on PATH --
    so a machine whose only ffmpeg is the sidecar-installed copy (the normal
    vendor-build laptop, CR-53) reported ffmpeg/ffprobe/nvenc to the fleet,
    claimed proxy-480p/audio-extract/peaks, and failed every spawn with
    WinError 2, while proxy_gen's gate read RUNNING and burned three
    attempts per clip. Resolution happens HERE, at the spawn, rather than in
    the builders (whose argv the suites pin flag for flag against the
    indexer's) or once at startup (the generator must start working the
    instant the sidecar lands, with no restart). An argv[0] that resolves to
    nothing is passed through unchanged, so the spawn fails with the real
    OS error exactly as before."""
    argv = [str(part) for part in cmd]
    if argv:
        argv[0] = _resolve_binary(argv[0]) or argv[0]
    return argv


def ffprobe_for(ffmpeg_path: str) -> str:
    """The ffprobe that belongs to `ffmpeg_path`.

    Every ffmpeg distribution ships ffprobe beside ffmpeg, and the installer
    drops both in one directory, so the sibling is the right answer AND the
    only one that works when the binaries are deliberately kept off PATH (the
    rclone_path precedent again). Falling back to the bare name keeps a
    PATH-installed ffmpeg (`winget install Gyan.FFmpeg`) working when
    `ffmpeg_path` is itself just "ffmpeg" and shutil.which comes up empty
    because PATH changed since the probe.
    """
    resolved = _resolve_binary(ffmpeg_path)
    if resolved:
        directory = os.path.dirname(resolved)
        stem = os.path.basename(resolved)
        # Preserve the ".exe" (or any other suffix the platform uses) rather
        # than assuming: a frozen ffmpeg.exe next to a bare "ffprobe" is not a
        # combination that exists in the wild.
        candidate = os.path.join(directory, stem.replace("ffmpeg", "ffprobe", 1))
        if candidate != resolved and os.path.exists(candidate):
            return candidate
    return "ffprobe"


# Successful `ffmpeg -version` probes are cached for this long, per path.
# Same reasoning as RCLONE_PROBE_TTL_SECONDS (rclone_lane.py:468-475): the
# generator's tick asks "is ffmpeg there?" every 15 s and the tray asks again
# for its menu, and each miss is a window-suppressed CreateProcess plus a
# binary load purely to re-learn what was true 200 ms ago. Only SUCCESSES are
# cached -- a missing or broken ffmpeg must be re-probed every time so the
# generator starts working the instant it is installed, with no restart.
FFMPEG_PROBE_TTL_SECONDS = 300.0
_ffmpeg_probe_cache: dict[str, tuple[float, str]] = {}
_ffmpeg_probe_lock = threading.Lock()


def reset_ffmpeg_available_cache() -> None:
    """Drop every cached probe result (config change repointing ffmpeg_path,
    a Phase-2 installer step that just put ffmpeg there, or tests)."""
    with _ffmpeg_probe_lock:
        _ffmpeg_probe_cache.clear()


def ffmpeg_available(ffmpeg_path: str, use_cache: bool = True) -> tuple[bool, str]:
    """Check whether `ffmpeg_path` resolves to a runnable ffmpeg binary.

    Returns (available, message). Never raises -- ffmpeg is an OPTIONAL
    dependency (absent means the companion still notifies about proxy gaps,
    it just can't fill them), so no caller of this is prepared for a throw.
    """
    if use_cache:
        with _ffmpeg_probe_lock:
            entry = _ffmpeg_probe_cache.get(ffmpeg_path)
        if entry is not None and (time.monotonic() - entry[0]) < FFMPEG_PROBE_TTL_SECONDS:
            return True, entry[1]

    # bug-comp-media-1 (2026-09-24): the SAME resolver spawn_argv uses, so the
    # capability this answers for the fleet is the binary a spawn will run.
    resolved = _resolve_binary(ffmpeg_path)
    if resolved is None:
        if not os.path.isabs(ffmpeg_path):
            return False, f"ffmpeg not found on PATH ('{ffmpeg_path}')"
        return False, f"ffmpeg not found at '{ffmpeg_path}'"

    try:
        proc = subprocess.run(
            [resolved, "-version"],
            capture_output=True,
            timeout=10,
            encoding="utf-8",
            errors="replace",
            creationflags=_win_creationflags(),
        )
    except Exception as exc:
        return False, f"ffmpeg at '{resolved}' failed to run: {exc}"
    if proc.returncode != 0:
        return False, f"ffmpeg at '{resolved}' exited {proc.returncode}"
    with _ffmpeg_probe_lock:
        _ffmpeg_probe_cache[ffmpeg_path] = (time.monotonic(), resolved)
    return True, resolved


# ---------------------------------------------------------------------------
# encoder detection
# ---------------------------------------------------------------------------

# The only encoders this module ever names. Reporting the full `-encoders`
# output (several hundred lines) to the dashboard would be absurd, and the
# generator only ever chooses between a GPU and a CPU path per quality tier.
INTERESTING_ENCODERS = ("hevc_nvenc", "h264_nvenc", "libx265", "libx264")

_encoder_cache: dict[str, frozenset[str]] = {}
_encoder_lock = threading.Lock()


def reset_encoder_cache() -> None:
    """Forget which encoders each ffmpeg reported (tests, or a config change
    repointing ffmpeg_path at a differently-built binary)."""
    with _encoder_lock:
        _encoder_cache.clear()


def encoders_if_known(ffmpeg_path: str) -> Optional[frozenset[str]]:
    """What detect_encoders already learned about this binary, or None.

    ZERO I/O -- a lock-guarded dict read. For callers that must answer inside a
    web request and would rather say "not asked yet" than spend ffmpeg's
    startup on it (broll_server's ingest capability probe, 2026-08-18). None
    and an empty set are different answers: nothing has probed, versus this
    build offers none of the interesting encoders.
    """
    with _encoder_lock:
        return _encoder_cache.get(ffmpeg_path)


def detect_encoders(ffmpeg_path: str) -> frozenset[str]:
    """Which of INTERESTING_ENCODERS this ffmpeg build offers. Never raises.

    Cached without a TTL, unlike the availability probe: a binary's encoder
    list cannot change while it sits on disk, and `-encoders` is the expensive
    end of ffmpeg's startup. An empty set is NOT cached -- it means the probe
    itself failed (missing binary, timeout), and the generator would otherwise
    be stuck on the CPU path for the life of the process because ffmpeg was
    briefly unreachable on a network drive.

    NB an encoder being LISTED is not proof it will run: NVENC on a machine
    with no NVIDIA GPU (or with every session already taken) is compiled in and
    fails at encode time. That is why the generator keeps its one-shot CPU
    retry rather than trusting this.
    """
    with _encoder_lock:
        cached = _encoder_cache.get(ffmpeg_path)
    if cached is not None:
        return cached

    try:
        proc = subprocess.run(
            # bug-comp-media-1 (2026-09-24): resolved, or a managed-only
            # machine reports nvenc false and encodes on the CPU for ever.
            spawn_argv([ffmpeg_path, "-hide_banner", "-encoders"]),
            capture_output=True,
            timeout=20,
            encoding="utf-8",
            errors="replace",
            creationflags=_win_creationflags(),
        )
    except Exception as exc:
        log.debug("ffmpeg -encoders failed for %s: %s", ffmpeg_path, exc)
        return frozenset()
    if proc.returncode != 0:
        log.debug("ffmpeg -encoders exited %s for %s", proc.returncode, ffmpeg_path)
        return frozenset()

    text = proc.stdout or ""
    # Substring match on the whole listing, exactly as the indexer did: the
    # line format (" V....D hevc_nvenc  NVIDIA NVENC hevc encoder") has moved
    # between ffmpeg releases, and the names are distinctive enough that a
    # false positive would need an encoder description to quote one.
    found = frozenset(name for name in INTERESTING_ENCODERS if name in text)
    if found:
        with _encoder_lock:
            _encoder_cache[ffmpeg_path] = found
    return found


# ---------------------------------------------------------------------------
# probe
# ---------------------------------------------------------------------------

# A probe of a file on a sleeping USB drive or a stalled SMB mount can sit
# there indefinitely; the generator's worker thread is the one that would be
# stuck, and it is also the thread that has to notice "the user came back".
PROBE_TIMEOUT_SECONDS = 60


def _parse_fps(rate: str) -> Optional[float]:
    if not rate or rate in ("0/0",):
        return None
    if "/" in rate:
        num, _, den = rate.partition("/")
        try:
            num_f, den_f = float(num), float(den)
        except ValueError:
            return None
        return num_f / den_f if den_f else None
    try:
        return float(rate)
    except ValueError:
        return None


def _float_or_none(value) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int_or_none(value) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _tags(obj) -> dict:
    """`tags` off a format/stream dict, tolerating both a missing key and an
    explicit JSON null (ffprobe emits both, depending on version)."""
    if not isinstance(obj, dict):
        return {}
    tags = obj.get("tags")
    return tags if isinstance(tags, dict) else {}


def timecode_from_probe(info: dict) -> tuple[Optional[str], bool]:
    """(the source timecode, did a tmcd stream produce it).

    Order matters and is not arbitrary. Container-level (`format.tags.timecode`)
    is what QuickTime/MP4 recordings carry and what ffmpeg's own `-timecode`
    writes back, so a round trip through us is stable. MXF and many camera
    formats instead carry a dedicated `tmcd` timecode TRACK, which surfaces as
    a data stream with the same tag; that is the fallback, and a tag on any
    other stream is the last resort.

    The second half of the tuple is what dropframe_normalized needs and
    nothing downstream can recover (audit F6, 2026-09-17): a `tmcd` track
    carries the drop-frame BIT and ffprobe prints that bit AS THE SEPARATOR,
    so a colon from such a file is a genuine non-drop timecode; a Sony body's
    `rtmd` data stream prints colons whatever the camera counted. Presence of
    a tmcd stream anywhere decides it rather than which tag the string came
    from, because the mov demuxer copies the tmcd track's value up into
    `format.tags.timecode`. Verified on both real cases 2026-09-17:
    Johnny_Harris cam-1-050.mov (data/tmcd, 13:53:30:02 at 30000/1001,
    genuinely non-drop) and an FX3 original (data/rtmd, colon, no tmcd).

    None is a legitimate answer (screen recordings, YouTube downloads have no
    timecode at all) and must not be confused with failure -- the generator
    simply omits `-timecode`, and Resolve's LinkProxyMedia is happy as long as
    neither side claims one.

    Indexer parity: broll_index/ffmpeg_tools.timecode_from_probe, pinned by
    companion/tests/test_broll_ingest_media.py.
    """
    streams = [s for s in (info.get("streams") or []) if isinstance(s, dict)]
    has_tmcd = any(s.get("codec_tag_string") == "tmcd" for s in streams)

    container = _tags(info.get("format")).get("timecode")
    if container:
        return str(container), has_tmcd
    for stream in streams:
        if stream.get("codec_tag_string") == "tmcd":
            value = _tags(stream).get("timecode")
            if value:
                return str(value), True
    for stream in streams:
        value = _tags(stream).get("timecode")
        if value:
            return str(value), has_tmcd
    return None, False


def _timecode_from(info: dict) -> Optional[str]:
    """timecode_from_probe's first half, for callers that do not decide
    drop-frame themselves."""
    return timecode_from_probe(info)[0]


# The only rates drop-frame timecode exists at. 23.976 is fractional too but
# has no DF variant; integer rates never drop. Copied from
# broll/indexer/broll_index/ffmpeg_tools.py:97-99 with dropframe_normalized
# below -- the two modules already keep the browser-preview spec identical,
# and this is the same kind of shared fact.
# 119.88 since 2026-12-07: Resolve counts a Sony 119.88p clip drop-frame
# (see rtmd_hfr_scaled).
NTSC_DF_RATES = (29.97, 59.94, 119.88)


def dropframe_normalized(tc: Optional[str], fps: Optional[float],
                         from_tmcd: bool = False) -> Optional[str]:
    """The timecode string as Resolve will count it against an NTSC source.

    Sony bodies store the start TC in an rtmd data stream whose tag prints
    with COLONS even when the camera counts drop-frame -- and at 59.94 the
    non-drop reading of "03:40:27:12" is a different absolute frame than the
    drop reading, so a proxy carrying the tag verbatim fails the
    LinkProxyMedia validation R10 exists for (proven live 2026-08-12: colon
    form refused, semicolon form accepted, byte-identical otherwise; the
    matching clip property in Resolve reads "Drop frame: 1"). A genuinely
    non-drop NTSC source would get a wrong (semicolon) form here and its link
    would be refused -- which is the status quo for it, never a wrong pairing:
    Resolve validates every attach.

    `from_tmcd` is the 2026-09-17 half of the rule (audit F6,
    docs/BROLL_PROXY_TIERS_PLAN.md section 4): a tmcd track carries the
    drop-frame bit itself and ffprobe prints it as the separator, so THAT
    colon is a genuine non-drop timecode and rewriting it is what makes
    Resolve refuse the proxy. KNOWN_BUGS R17's tenth case is exactly this --
    231 of the Johnny Harris shoot's 377 proxies are 29.97 NDF with a tmcd
    track. Normalise only what came from a file with no tmcd stream, i.e. the
    rtmd/format-tag case the 2026-08-12 measurement was made on.

    Ported verbatim from the indexer (COMP-MEDIA-1, 2026-08-14): R10's second
    half landed only on the b-roll preview pipeline, so the companion -- which
    makes the fleet's EDITING proxies -- kept writing the colon form.
    test_ffmpeg_tools carries the indexer's own regression test so the two
    copies cannot drift again.
    """
    if not tc or ";" in tc or fps is None or from_tmcd:
        return tc
    if not any(abs(fps - rate) < 0.01 for rate in NTSC_DF_RATES):
        return tc
    head, sep, frames = tc.rpartition(":")
    return f"{head};{frames}" if sep else tc


# What a tmcd track's time base names, when it names a rate at all: the
# 1001-based NTSC timescales and the plain integer ones. Anything else
# (Resolve's own 24p renders write 1/12288) says nothing about the rate and
# is left alone.
_TMCD_TIMEBASE_RATES = {24000: 24, 30000: 30, 60000: 60,
                        24: 24, 25: 25, 30: 30, 50: 50, 60: 60}


def tmcd_rate_scaled(tc: Optional[str], fps: Optional[float],
                     info: dict) -> Optional[str]:
    """The timecode with its frame field counted at the VIDEO's rate.

    A DJI Osmo Pocket 3 shooting 59.94p writes its tmcd track at 29.97
    (time base 1/30000) and prints `12:46:20;07`; Resolve counts the start at
    the clip's own rate and reads `12:46:20;14` -- the same instant, the
    frame field doubled (measured 2026-12-05 on all 14 of 林飛帆's Pocket 3
    clips in the FF5 Elections project, each one linked with the doubled form
    on a proxy made 2026-07-20). A proxy carrying the printed form is refused
    by LinkProxyMedia exactly like R10's, so this is applied before
    dropframe_normalized wherever a proxy's timecode is decided.

    Acts only on a clear signal: a tmcd stream whose time base names a rate
    from _TMCD_TIMEBASE_RATES and a video running at exactly TWICE that
    nominal rate. Every other file -- no tmcd, a matching rate, a time base
    that names nothing -- comes back untouched, so the cases measured before
    (Sony rtmd, the Johnny Harris NDF tmcd, the Osmo Action 3 at 29.97 with
    1/30000) cannot change. Doubling is exact for drop-frame too: 59.94 DF
    drops frames 0-3 where 29.97 DF drops 0-1.
    """
    if not tc or not fps:
        return tc
    streams = [s for s in (info.get("streams") or []) if isinstance(s, dict)]
    tmcd = next((s for s in streams if s.get("codec_tag_string") == "tmcd"), None)
    if tmcd is None:
        return tc
    num, _, den = str(tmcd.get("time_base") or "").partition("/")
    try:
        if int(num) != 1:
            return tc
        nominal = _TMCD_TIMEBASE_RATES.get(int(den))
    except ValueError:
        return tc
    if not nominal or round(fps) != 2 * nominal:
        return tc
    m = re.match(r"^(.*[:;.])(\d+)$", tc)
    if not m:
        return tc
    return f"{m.group(1)}{int(m.group(2)) * 2:02d}"


def rtmd_hfr_scaled(tc, fps, info):
    """The timecode with its frame field counted the way Resolve counts a
    Sony high-frame-rate clip.

    An FX3 shooting 119.88p prints its rtmd timecode with a frame field up to
    119 (`13:50:05:36`), but Resolve reads the same clip's Start TC as
    `13:50:05;018` -- drop-frame, the frame field HALVED. Measured 2026-12-07
    on 8 Base Drone FX3 clips across 7 shoot days (36->18, 76->38, 60->30,
    108->54, 112->56, 04->02, 44->22, 88->44), and a proxy remuxed with
    `13:50:05;18` linked first time where the printed form, the drop form of
    the printed frame and no timecode at all were each refused. 102 Base
    Drone proxies made with the printed form showed offline for a
    proxy-only editor.

    Acts only on a Sony rtmd stream (no tmcd anywhere: a tmcd track counts
    its own rate, tmcd_rate_scaled's case) and a video at 119.88/120. The
    drop-frame separator is added afterwards by dropframe_normalized, which
    counts 119.88 as an NTSC drop-frame rate for this reason.
    """
    if not tc or not fps or round(fps) != 120:
        return tc
    streams = [s for s in (info.get("streams") or []) if isinstance(s, dict)]
    if any(s.get("codec_tag_string") == "tmcd" for s in streams):
        return tc
    if not any(s.get("codec_tag_string") == "rtmd" for s in streams):
        return tc
    m = re.match(r"^(.*[:;.])(\d+)$", tc)
    if not m:
        return tc
    return f"{m.group(1)}{int(m.group(2)) // 2:02d}"


def probe_video(ffmpeg_path: str, path: str | Path) -> dict:
    """Facts about a source clip, or UnreadableMediaError.

    Returns {duration_s, fps, width, height, codec, has_audio,
    audio_channels, timecode}. `timecode` is DROP-FRAME NORMALIZED against
    `fps` before it is returned, so every caller -- own_proxy_cmd today, any
    other tomorrow -- writes the form Resolve counts in (COMP-MEDIA-1,
    2026-08-14; see dropframe_normalized). `has_audio` decides nothing here -- the argv
    builders always ask for AAC, and ffmpeg ignores an audio codec for a
    silent input -- but the generator reports it, and a clip with no audio
    stream at all is worth being able to see when a proxy comes back silent.
    """
    cmd = [
        ffprobe_for(ffmpeg_path), "-v", "error",
        "-print_format", "json",
        "-show_format", "-show_streams",
        str(path),
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            creationflags=_win_creationflags(),
            **TEXT_UTF8,
        )
    except subprocess.TimeoutExpired:
        raise UnreadableMediaError(
            f"ffprobe timed out after {PROBE_TIMEOUT_SECONDS}s on "
            f"{Path(path).name} -- unreachable drive, or a file still being written"
        )
    except OSError as exc:
        # Missing/unrunnable ffprobe. Deliberately the same exception type as
        # bad media: proxy_gen treats "can't probe this clip" as one outcome.
        raise UnreadableMediaError(f"ffprobe could not be run ({cmd[0]}): {exc}")

    if result.returncode != 0:
        err = (result.stderr or "").strip()
        hint = ""
        if "moov atom not found" in err:
            hint = " -- file is truncated or incompletely downloaded"
        elif "Invalid data found" in err:
            hint = " -- file is not valid media"
        raise UnreadableMediaError(
            f"ffprobe failed on {Path(path).name}: {err[:200]}{hint}"
        )

    try:
        info = json.loads(result.stdout or "")
    except ValueError as exc:
        raise UnreadableMediaError(f"ffprobe output on {Path(path).name} was not JSON: {exc}")
    if not isinstance(info, dict):
        raise UnreadableMediaError(f"ffprobe output on {Path(path).name} was not an object")

    fmt = info.get("format") or {}
    streams = [s for s in (info.get("streams") or []) if isinstance(s, dict)]
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video_stream is None:
        # An audio-only or metadata-only file that landed in a video directory.
        # There is nothing to make a proxy of, and it is never going to change.
        raise UnreadableMediaError(f"{Path(path).name} has no video stream")
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration_s = _float_or_none(fmt.get("duration"))
    if duration_s is None:
        duration_s = _float_or_none(video_stream.get("duration"))

    fps = _parse_fps(video_stream.get("avg_frame_rate", "") or "") or _parse_fps(
        video_stream.get("r_frame_rate", "") or ""
    )

    # `creation_time` is an ISO timestamp ("2026-08-14T09:12:33.000000Z");
    # the first 10 characters are the date the camera recorded, which is what
    # `videos.shot_date` stores. Re-added 2026-08-18 for b-roll INGEST: the
    # rehoming comment above says it was dropped because "only the search
    # index cares about it", and the search index is now something this
    # machine fills (docs/BROLL_INGEST_PLAN.md §3.3). Same derivation as
    # broll_index/ffmpeg_tools.probe_video, so an ingested clip's shot_date
    # matches a base-rig-indexed one's.
    creation_time = _tags(fmt).get("creation_time") or _tags(video_stream).get("creation_time")

    start_tc, tc_from_tmcd = timecode_from_probe(info)

    # The stream's own rate first: `format.bit_rate` is the whole container,
    # so a 1080p H.264 original with a PCM audio track reads 1.5 Mbps heavier
    # than its picture and the detail API would call it "not edit-weight" on
    # the strength of its sound.
    bitrate = _int_or_none(video_stream.get("bit_rate"))
    if bitrate is None:
        bitrate = _int_or_none(fmt.get("bit_rate"))

    return {
        "duration_s": duration_s,
        "fps": fps,
        "width": video_stream.get("width"),
        "height": video_stream.get("height"),
        "codec": video_stream.get("codec_name"),
        "has_audio": audio_stream is not None,
        "audio_channels": (audio_stream or {}).get("channels"),
        "shot_date": str(creation_time)[:10] if creation_time else None,
        # Normalized HERE rather than in the argv builder: the tag is only
        # wrong relative to the source's frame rate, and this is the one place
        # that holds both (COMP-MEDIA-1, 2026-08-14) -- and, since 2026-09-17,
        # relative to whether a tmcd track printed it (audit F6).
        # ...and, since 2026-12-05, relative to the rate a tmcd track
        # counts at (a 59.94 DJI Pocket 3 prints 29.97 frames; see
        # tmcd_rate_scaled).
        "timecode": dropframe_normalized(
            rtmd_hfr_scaled(tmcd_rate_scaled(start_tc, fps, info), fps, info),
            fps, tc_from_tmcd),
        # The three columns migration 012 added to `videos` (2026-09-17, plan
        # section 5 / audit F3). `start_tc` is the timecode AS THE FILE PRINTS
        # IT: the column describes the SOURCE, and the normalisation above is
        # a property of a proxy written against it. They travel to the server
        # in the ingest checkpoint's `probe` dict, so the indexer's
        # probe_video and this one have to agree on all three.
        # broll-indexer-2 / proxy-tiers-7 (2026-09-18): NOT the raw
        # `nb_frames`. This module's own count_frames docstring says a
        # container's claim is not a count, and this column is what decides an
        # offline clip's LENGTH on a remote editor's timeline. The indexer's
        # twin got the same cross-check in the same pass (CR-286R); the two
        # producers of one wire field have to agree about how confident it is.
        "frames": _plausible_frames(
            _int_or_none(video_stream.get("nb_frames")), duration_s, fps),
        "start_tc": start_tc,
        "bitrate": bitrate,
    }


# ---------------------------------------------------------------------------
# edit-weight: does this file need an editing proxy at all?
# ---------------------------------------------------------------------------
#
# A VERBATIM copy of broll/web/app/edit_weight.py, and it has to stay one: the
# companion decides at INGEST whether to encode `Proxy/<stem>.mov`, and the
# b-roll detail API answers `original_is_edit_weight` about the same file
# later. If the two ever disagree, the page tells a remote editor to expect an
# editing proxy that was deliberately never made (plan section 5 items 1-2,
# 2026-09-17). test_broll_ingest_media.py loads the web copy by path and
# compares them case by case, exactly as it does for the preview argv and the
# hash. Never import across: `broll/web` is a tree on a container's PYTHONPATH
# and this is a frozen exe on an editor's machine.
EDIT_WEIGHT_MAX_HEIGHT = 1080
EDIT_WEIGHT_MAX_BITRATE = 12_000_000
EDIT_WEIGHT_CODECS = ("h264", "hevc")


def is_edit_weight(height, bitrate, codec) -> Optional[bool]:
    """Is this file already an editing proxy? None = cannot tell.

    None is the answer when the bitrate is unknown: a row indexed before
    migration 012 added the column (2026-09-17), or a probe that could not
    read one. It must stay distinguishable from False -- a missing bitrate
    read as 0 would say "tiny, definitely edit-weight" and send a remote
    editor a multi-GB camera master.
    """
    if bitrate is None:
        return None
    name = str(codec or "").lower()
    # Any ProRes flavour counts. The archive holds Proxy and LT, which are
    # cheap; a 6K ProRes 422 master is excluded by the height and bitrate
    # tests below, not by its codec name.
    cheap_codec = name in EDIT_WEIGHT_CODECS or name.startswith("prores")
    if not cheap_codec or height is None:
        return False
    try:
        return int(height) <= EDIT_WEIGHT_MAX_HEIGHT and int(bitrate) <= EDIT_WEIGHT_MAX_BITRATE
    except (TypeError, ValueError):
        # A height or bitrate that is not a number is not a measurement, and
        # guessing here would be this rule inventing a verdict.
        return None


# ---------------------------------------------------------------------------
# argv builders -- PURE. No I/O, no probing, no filesystem.
# ---------------------------------------------------------------------------
#
# Everything below returns a list[str] and touches nothing. proxy_gen owns the
# spawning (Popen, drained stderr, BELOW_NORMAL priority, 2 s kill poll), and
# keeping the flags here means the whole encoding spec is assertable in a unit
# test on a machine with no ffmpeg -- which is every CI-shaped machine and most
# of the fleet.

# The muxer both builders name explicitly, and the ONE thing `container`
# changes about either argv (R14, 2026-08-19).
#
# It has to be explicit at all because the generator encodes to
# `<name>.<ext>.partial` and ffmpeg picks its muxer by extension: ".partial"
# names none, so without `-f` every encode dies at muxer init (EINVAL) before a
# single frame -- the whole 1040-clip base-rig queue, overnight 2026-08-11.
#
# It is a PARAMETER because two pipelines share these builders and only one of
# them wants to move. `proxy_gen` writes `Proxy/<stem>.mov` so the Blackmagic
# Proxy Generator recognises companion output as done: BPG watches folders
# rather than files and knows only its own `.mov`, so handing it one editor's
# folder re-encoded 172 clips this fleet had already proxied, ~3.8 GB of
# duplicates. B-roll INGEST keeps `.mp4`, because the browser serves those
# bytes with a hardcoded `Content-Type: video/mp4`
# (`broll/web/app/routes_media.py`) -- R14 was written before ingest shared
# this builder and says the b-roll browser is untouched; that is only true if
# the container stays a per-caller choice.
#
# Both containers take `-movflags +faststart` and the `hvc1` tag: they are the
# same QuickTime family, and only the muxer name differs.
PROXY_CONTAINER = "mp4"

# -- own footage: HEVC Main-10, 1080p, ~7 Mbps ----------------------------
#
# Chosen to match the FF4-era Resolve proxies already in the tree, so a
# generated proxy and a hand-made one look and cut the same. 10-bit is not
# vanity: the source is 10-bit log, and an 8-bit proxy bands visibly in the
# sky the moment anyone puts a LUT on the viewer.
OWN_MAX_HEIGHT = 1080
OWN_BITRATE = "7M"
OWN_AUDIO_BITRATE = "192k"

# VBR headroom, as multiples of the target bitrate: 7M -> 10M peak, 14M buffer.
# The peak exists so a hard pan or a grain-heavy shot doesn't smear; the buffer
# is the usual 2 s at peak. Derived rather than hardcoded so that overriding
# `proxy_gen_bitrate` moves all three numbers together -- a config with a 20M
# target and a 10M ceiling would clamp every busy frame and nobody would know.
OWN_MAXRATE_FACTOR = 1.43
OWN_BUFSIZE_FACTOR = 2.0

_RATE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([kKmMgG]?)\s*$")


def _scaled_rate(bitrate: str, factor: float) -> str:
    """`bitrate` times `factor`, in the unit it was written in ("7M" -> "10M").

    An unparseable bitrate returns the input unchanged, which yields
    maxrate == bufsize == bitrate: a valid, merely conservative, encode. The
    alternative -- raising -- would turn a typo in config.toml into a
    generator that never runs, and config validation already warns about it.
    """
    match = _RATE_RE.match(bitrate or "")
    if not match:
        return bitrate
    value, unit = float(match.group(1)), match.group(2)
    scaled = value * factor
    # Integers stay integers ("10M", not "10.01M"): ffmpeg accepts both, but
    # the log line and the dashboard field are read by people.
    return f"{round(scaled)}{unit}" if scaled >= 1 else f"{scaled:g}{unit}"


def own_proxy_cmd(
    ffmpeg_path: str,
    src: str | Path,
    dest: str | Path,
    *,
    nvenc: bool,
    max_height: int = OWN_MAX_HEIGHT,
    bitrate: str = OWN_BITRATE,
    timecode: Optional[str] = None,
    container: str = PROXY_CONTAINER,
    input_args: tuple[str, ...] = (),
    rgb_source: bool = False,
    vf: Optional[str] = None,
    nvenc_preset: str = "p5",
) -> list[str]:
    """argv for an own-footage proxy: HEVC Main-10, `max_height`p, ~`bitrate`.

    `input_args` go just before `-i` (decoder options such as
    `-hwaccel vulkan` for ffmpeg-braw). `rgb_source` is for a decoder that
    hands out RGB (BRAW: gbrp16le, full range): swscale's default RGB->YUV
    matrix is BT.601, so the scale is told BT.709 limited range explicitly
    and the stream is tagged to match, or Resolve shows the proxy with
    shifted colours next to its original (braw_tools.py, 2026-12-04).

    `vf` replaces the scale chain whole (ffmpeg-braw's GPU path scales and
    converts on the GPU, braw_tools.proxy_args); `nvenc_preset` is p5 for
    everything else, p3 for BRAW (measured 2026-12-05: the same quality at
    7 Mbit/s, about 0.4 s less per 33 s clip).

    `timecode` (from probe_video) is the ship-blocker: Resolve's
    LinkProxyMedia refuses a proxy whose timecode doesn't match the original
    (proxy_relink.py:35-37), and an mp4 written without one starts at
    00:00:00:00. It is omitted entirely when the source has none -- writing a
    zero timecode onto a source that claims none is a mismatch of its own.
    """
    maxrate = _scaled_rate(bitrate, OWN_MAXRATE_FACTOR)
    bufsize = _scaled_rate(bitrate, OWN_BUFSIZE_FACTOR)

    if nvenc:
        # p5 is the slow-ish end of the NVENC presets: this runs while the user
        # is away, so encode speed is worth trading for bitrate efficiency.
        video_codec = [
            "-c:v", "hevc_nvenc",
            "-profile:v", "main10",
            "-pix_fmt", "p010le",
            "-preset", nvenc_preset,
            "-rc", "vbr",
            "-b:v", bitrate,
            "-maxrate", maxrate,
            "-bufsize", bufsize,
        ]
    else:
        video_codec = [
            "-c:v", "libx265",
            "-pix_fmt", "yuv420p10le",
            "-preset", "medium",
            "-b:v", bitrate,
            "-maxrate", maxrate,
            "-bufsize", bufsize,
            # x265 prints its encoder banner and a per-run summary on stderr
            # unconditionally, which the generator's bounded stderr deque would
            # otherwise store instead of the actual error when one comes.
            "-x265-params", "log-level=error",
        ]

    scale = f"scale=-2:'trunc(min({max_height},ih)/2)*2'"
    colour: list[str] = []
    if rgb_source:
        scale += ":out_color_matrix=bt709:out_range=tv"
        colour = ["-colorspace", "bt709"]
    cmd = [
        ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error", "-nostats",
        *input_args,
        "-i", str(src),
        # ffmpeg's DEFAULT stream selection takes exactly one video and one
        # audio stream, and camera originals in this tree routinely carry two
        # or more (Sony/Canon MXF dual pairs, dual-system, .mts): without this
        # the editor cuts on a proxy whose scratch/lav track simply is not
        # there, and it reappears only on the original (MED-1, 2026-08-11).
        # `0:a?` rather than `0:a` because a silent original must still encode.
        "-map", "0:v:0", "-map", "0:a?",
        # Carry the source's metadata (creation time, camera tags, reel name)
        # into the proxy: Resolve reads several of them when matching a proxy
        # to its original, and losing them costs nothing to avoid.
        "-map_metadata", "0",
    ]
    if timecode:
        cmd += ["-timecode", str(timecode)]
    cmd += [
        # Never upscale: a 720p source should stay 720p rather than being
        # inflated to the proxy height, which costs bytes and adds nothing.
        # trunc(.../2)*2 because -2 only guarantees the WIDTH is even: an
        # odd-height source (RGB/4:4:4 screen capture, ffv1/utvideo) passed its
        # height straight through and died at encoder init, which the failure
        # cap then made permanent (MED-12, 2026-08-11).
        "-vf", vf or scale,
        *video_codec,
        *colour,
        # QuickTime and Resolve refuse HEVC-in-mp4 tagged with the default
        # `hev1`; `hvc1` is the tag both accept. Without it the file plays in
        # VLC, which is exactly how this gets missed until an editor's timeline
        # shows Media Offline.
        "-tag:v", "hvc1",
        "-c:a", "aac", "-b:a", OWN_AUDIO_BITRATE,
        "-movflags", "+faststart",
        # The generator encodes to `<name>.<ext>.partial` and ffmpeg chooses
        # the muxer by extension: ".partial" names none, so without an explicit
        # format EVERY encode dies at muxer init (EINVAL) before a single
        # frame -- the whole 1040-clip base-rig queue, overnight 2026-08-11.
        # `container` is the caller's, not this builder's: see PROXY_CONTAINER.
        "-f", container,
        str(dest),
    ]
    return cmd


# -- YouTube downloads: the b-roll preview spec, verbatim ------------------
#
# Browser-preview encoding defaults, copied unchanged from
# broll/indexer/broll_index/ffmpeg_tools.py -- the justification is the reason
# to keep them identical, and test_broll_ingest_media.py now compares the two
# argvs by IMPORTING that module rather than by a hand copy (audit F8).
#
# The history, because it is the argument for the numbers rather than against
# them. Measured 2026-08-11 on real archive footage: at 720p/cq26 the proxy
# came out at ~95% of source size, because that archive was YouTube downloads
# that were ALREADY compressed -- re-encoding 1080p->720p at high quality
# saved almost nothing, and on the 1 TB queue of the day that was ~991 GB of
# proxies, more than the free disk. 540p/cq34 measured ~3.7x smaller
# (~4.5 MB/min vs ~17 MB/min) across three sample files, and the quality cost
# was acceptable because the preview was ONLY ever browsed.
#
# Both halves of that justification stopped holding on 2026-09-17
# (docs/BROLL_PROXY_TIERS_PLAN.md section 4, owner's complaint 3): the editors
# cannot judge a clip at 540p, and in phase 3 this file becomes the FIRST
# PROXY RESOLVE LINKS on a remote machine, so it is cut on, not just browsed.
# 1080p at cq25/crf23 is roughly 3-5 Mbps, about 10x today's files; the
# archive's own originals are 6.5-8.3 Mbps, so it is still a saving, and it
# applies to NEW CLIPS ONLY -- nothing re-encodes what is already there.
PROXY_HEIGHT = 1080
PROXY_CQ = 25          # h264_nvenc constant-quality
PROXY_CRF = 23         # libx264 equivalent, used when NVENC is unavailable
PROXY_AUDIO_BITRATE = "128k"


def preview_proxy_cmd(
    ffmpeg_path: str,
    src: str | Path,
    dest: str | Path,
    *,
    nvenc: bool,
    height: int = PROXY_HEIGHT,
    cq: int = PROXY_CQ,
    crf: int = PROXY_CRF,
    timecode: Optional[str] = None,
    fps: Optional[float] = None,
    container: str = PROXY_CONTAINER,
) -> list[str]:
    """argv for a 1080p browsing proxy -- byte-for-byte the b-roll spec.

    `timecode` is None for the YouTube tier (a download has none to preserve)
    and carries the source's for b-roll INGEST (2026-08-18): the indexer's own
    build_proxy reads it off the source and passes it, because Resolve's
    LinkProxyMedia refuses a proxy whose timecode does not match the original
    (R10). Omitted entirely when there is none -- writing a zero timecode onto
    a source that claims none is a mismatch of its own. Pass the DROP-FRAME
    NORMALIZED value probe_video already returns.

    `fps` is the SOURCE's rate and buys one keyframe per second, so scrubbing
    the b-roll page lands close to the pointer (2026-09-17, plan section 4).
    It stays optional and is omitted rather than guessed when the caller does
    not know it: ffmpeg's own default beats a made-up number, and this builder
    is PURE -- it will not probe to find out.
    """
    video_codec = [
        "-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", str(cq),
    ] if nvenc else [
        "-c:v", "libx264", "-preset", "medium", "-crf", str(crf),
    ]
    cmd = [
        ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src),
        # Never upscale: a 360p source should stay 360p rather than being
        # inflated to the proxy height, which costs bytes and adds nothing.
        # The even-height trunc is the ONE thing in this argv that is not
        # byte-identical to the b-roll indexer's build_proxy: -2 guards the
        # width only, and an odd-height source fails at encoder init (MED-12,
        # 2026-08-11). The indexer needs the same edit for parity; until it
        # gets one the two differ on odd-height sources ONLY, where the
        # indexer's version does not encode at all.
        "-vf", f"scale=-2:'trunc(min({height},ih)/2)*2'",
        *video_codec,
        # One second of frames. round(), not int(): 29.97 is 30 keyframes'
        # worth of interval, and 29 would drift a frame per second against
        # every other reader of this file.
        *(["-g", str(round(fps))] if fps and round(fps) >= 1 else []),
        # 8-bit 4:2:0, ALWAYS. Copied from the indexer's build_proxy
        # (:261-267), where it was added after every Creators_Club preview
        # from a 10-bit source came back as a black rectangle in the editors'
        # browsers: without the pin libx264 inherits the source's pixel format,
        # and our own shoots are 10-bit (FX3/FX30 XAVC) -> H.264 High 10 /
        # yuv420p10le, which posters fine and plays nowhere. This companion
        # copy shipped WITHOUT the flag for a week (COMP-MEDIA drift, found
        # 2026-08-18 writing the ingest plan §0): the two pipelines produced
        # different files for the same 10-bit input, which is the one thing
        # this tier exists to prevent.
        "-pix_fmt", "yuv420p",
    ]
    if timecode:
        cmd += ["-timecode", str(timecode)]
    cmd += [
        "-c:a", "aac", "-b:a", PROXY_AUDIO_BITRATE,
        "-movflags", "+faststart",
        # The one deliberate divergence from the b-roll indexer's argv, and at
        # the default container it changes no output byte: the indexer writes
        # straight to `<name>.mp4`, this pipeline writes to
        # `<name>.<ext>.partial`, and ffmpeg cannot pick a muxer from
        # ".partial" (EINVAL at init, overnight 2026-08-11). `container` is the
        # caller's: proxy_gen asks for mov (R14), b-roll ingest does not.
        "-f", container,
        str(dest),
    ]
    return cmd


# -- verification ---------------------------------------------------------

def verify_decodes_cmd(ffmpeg_path: str, path: str | Path) -> list[str]:
    """argv that decodes a file end to end into nothing, printing only errors.

    Container metadata (duration, dimensions) can look perfectly correct while
    the bitstream is damaged, so checking ffprobe output is NOT enough -- only
    a real decode catches it. Measured on the b-roll archive: 17% of proxies
    produced under 6-way concurrent NVENC had corrupt bitstreams ("Invalid NAL
    unit size") while reporting the right duration and resolution.
    """
    return [ffmpeg_path, "-v", "error", "-i", str(path), "-f", "null", "-"]


def count_frames_cmd(ffprobe_path: str, path: str | Path) -> list[str]:
    """argv that COUNTS the video packets in a file.

    `nb_frames` is a container field and is absent or a lie in exactly the
    cases that matter (an mp4 a killed encoder left behind still carries the
    count it intended), so the check that decides whether a proxy is short
    counts packets instead. Parity: broll_index/ffmpeg_tools.py, same name,
    same flags -- one pipeline passing a proxy the other would reject is the
    whole reason both carry one spec.
    """
    return [
        ffprobe_path, "-v", "error",
        "-count_packets",
        "-select_streams", "v:0",
        "-show_entries", "stream=nb_read_packets",
        "-print_format", "json",
        str(path),
    ]


def parse_frame_count(stdout_text: Optional[str]) -> Optional[int]:
    """The packet count out of a count_frames_cmd run, or None.

    None means "could not tell", never zero: the caller's answer to an
    unreadable count is to SKIP the comparison, and a 0 would fail every proxy
    on a machine whose ffprobe printed something unexpected.
    """
    try:
        payload = json.loads(stdout_text or "")
        streams = payload.get("streams") or []
        return _int_or_none((streams[0] or {}).get("nb_read_packets"))
    except (ValueError, AttributeError, IndexError, TypeError):
        return None


def frames_match(src_frames: int, dst_frames: int) -> bool:
    """Is a proxy's frame count acceptable against its source's?

    The companion's half of `broll/indexer/broll_index/ffmpeg_tools.
    frames_match`, and a VERBATIM twin of it on purpose: three producers make
    proxies for this archive (this module, the indexer's build_proxy, and
    make_own_proxies) and a tolerance on one of them is a fleet with two
    rules about the same file.

    EXACT, and comp-broll-tiers-3 (2026-09-18) is the decision, not an
    omission. The VFR mechanism that finding proposed was measured and
    refuted (a filtered encode passes VFR timestamps through: 200 packets in,
    200 out, both containers), and the Reproductive Rights clips were 1 to 18
    frames short with Resolve refusing every one - so "a frame rate's worth"
    of slack would readmit exactly the defect this check was written for.
    What comp-broll-tiers-3 changed is the BLAST RADIUS: a mismatch on the
    editing proxy drops that tier instead of failing the whole clip.
    """
    return src_frames == dst_frames


def _plausible_frames(claimed: Optional[int], duration_s: Any,
                      fps: Any) -> Optional[int]:
    """`claimed` if duration x fps agrees with it, else None.

    broll-indexer-2 / proxy-tiers-7, and a verbatim twin of the indexer's
    helper of the same name. "Cannot tell" is the answer when there is
    nothing to check the claim against: a container with no duration or no
    rate leaves it as it stands, which is what every reader had before.
    """
    if claimed is None or claimed <= 0:
        return None
    try:
        duration = float(duration_s or 0.0)
        rate = float(fps or 0.0)
    except (TypeError, ValueError):
        return claimed
    if not duration or not rate:
        return claimed
    expected = duration * rate
    # One frame of slack for a rounded container duration, plus 1% for the
    # rate being an average over a VFR file.
    if abs(claimed - expected) <= max(1.0, expected * 0.01):
        return claimed
    return None


def count_frames(ffmpeg_path: str, path: str | Path) -> Optional[int]:
    """How many video frames a file actually contains, or None.

    The Reproductive Rights lesson (2026-09-17): seven proxies were 1-18
    frames short of their originals, Resolve refused every one as a proxy, and
    nothing said so -- the editor saw "sync is stuck" for a day. A preview is
    the first proxy Resolve links in phase 3, so a short one has to fail its
    item visibly. Never raises: an unreadable count is None and the comparison
    is skipped, because a check that cannot run must not condemn good media.
    """
    try:
        result = subprocess.run(
            count_frames_cmd(ffprobe_for(ffmpeg_path), path),
            capture_output=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            creationflags=_win_creationflags(),
            **TEXT_UTF8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return parse_frame_count(result.stdout)


def count_decode_errors(stderr_text: Optional[str]) -> int:
    """How many libav errors a verify_decodes_cmd run reported.

    `-v error` prints one line per problem and nothing at all for a clean
    decode, so the count is just the non-blank lines. Blank-line tolerant on
    purpose: the stream arrives having been through a bounded deque and a
    line-ending translation, and a trailing "\\n" must not read as one error --
    that would condemn every good proxy the generator makes.
    """
    return len([ln for ln in (stderr_text or "").splitlines() if ln.strip()])
