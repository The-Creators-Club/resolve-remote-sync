"""ffmpeg-braw: our own FFmpeg build that decodes Blackmagic RAW.

WHY (2026-12-04). Stock ffmpeg cannot decode BRAW, so the proxy generator
counted every BRAW clip as "needs Resolve" and left it to the Blackmagic Proxy
Generator (bpg.py). The studio now has its own FFmpeg fork with a BRAW
decoder (github.com/The-Creators-Club/ffmpeg-braw, see
`Editing\\ffmpeg-braw`), so a machine that opts in makes BRAW proxies itself,
in the same queue and with the same recipe as every other camera original.

It is OPT-IN (`braw_proxies_ffmpeg`, off by default) because the decoder is
experimental: only the cameras listed on the fork's front page have been
tested. Turning it on from the Settings window offers to download the build
if this machine has none.

WHERE THE BINARY COMES FROM, in order:

1. `braw_ffmpeg_path` in config.toml, when set (an ffmpeg-braw the editor
   built or installed themselves). Used as given, never touched.
2. The managed copy: `<tools dir>/ffmpeg-braw/ffmpeg(.exe)`, installed by
   install() from the PINNED release asset below.

It is a SEPARATE binary from the companion's normal ffmpeg on purpose: the
fork is experimental, and only BRAW clips are ever handed to it. Every other
clip, and the verification decode of every proxy (a plain HEVC file), keeps
using `ffmpeg_path`.

PINNED like sidecar_tools: one release tag, one sha256, both in code. An
asset that does not match is not installed. The release is a zip holding one
folder, `ffmpeg-braw/`: ffmpeg.exe, ffprobe.exe and the DLLs they load
(shared MinGW build: the same libraries mpv uses on the studio machines).
Windows x64 only so far; elsewhere install() says so and nothing changes.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import zipfile
from pathlib import Path
from typing import Any, Callable, Optional

from . import ffmpeg_tools, sidecar_tools, ytdlp_manager
from . import upgrade as upgrade_mod

log = logging.getLogger("ccsync.braw_tools")

# -- the pin -----------------------------------------------------------------
# Built from the fork's `braw` branch (half-size decoding, libplacebo, NVENC;
# shared MinGW libraries), packed and published 2026-12-05. The digest was
# checked against a real download (curl | sha256sum). The first release,
# braw-win64-2026-12-04, had neither half size nor libplacebo: a machine on
# it still works, on the CPU path (gpu_capable() says no).
RELEASE_TAG = "braw-win64-2026-12-05"
RELEASE_PAGE = "https://github.com/The-Creators-Club/ffmpeg-braw"
PINNED_ASSETS: dict[tuple[str, str], tuple[str, str]] = {
    ("win32", "x64"): (
        f"{RELEASE_PAGE}/releases/download/{RELEASE_TAG}/ffmpeg-braw-win64.zip",
        "0029e322a26d6f682dbe4f2abad9a338cf99d6f9e2a4e16218e75e09a8898a20",
    ),
}
# The one folder inside the zip, and the managed install's folder name.
FOLDER = "ffmpeg-braw"
# Written into the install by install(): the release tag it came from.
RELEASE_FILE = "release.txt"
# The zip is 29 MB and inflates to about 70 MB. Ceiling against a runaway
# download, floor for the free-space check.
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
INSTALLED_BYTES = 80 * 1000 * 1000
DOWNLOAD_TIMEOUT_SECONDS = 600

# What a usable build must offer. The decoder, obviously; and hevc_nvenc,
# because the fork build carries no CPU HEVC encoder (no libx265), so a
# machine without NVENC keeps handing BRAW to the Blackmagic Proxy Generator.
DECODER = "braw"
ENCODER = "hevc_nvenc"

CONFIG_ENABLED = "braw_proxies_ffmpeg"
CONFIG_PATH = "braw_ffmpeg_path"
CONFIG_HWACCEL = "braw_ffmpeg_hwaccel"

HttpOpenFn = Callable[..., Any]


# ---------------------------------------------------------------------------
# where it is
# ---------------------------------------------------------------------------

def install_dir() -> Path:
    return ytdlp_manager.tools_dir() / FOLDER


def managed_ffmpeg() -> Path:
    return install_dir() / sidecar_tools.binary_name("ffmpeg")


def installed_release() -> str:
    """The release the managed copy came from ("" when unknown or absent)."""
    try:
        return (install_dir() / RELEASE_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def enabled(cfg: Optional[dict[str, Any]]) -> bool:
    """Has this machine opted in? A hand-edited non-boolean reads as off."""
    value = (cfg or {}).get(CONFIG_ENABLED, False)
    return value is True


def ffmpeg_path(cfg: Optional[dict[str, Any]]) -> str:
    """The ffmpeg-braw this machine would use: the configured one, else the
    managed one. Existence is not checked (usable() does that)."""
    configured = str((cfg or {}).get(CONFIG_PATH, "") or "").strip()
    if configured:
        return configured
    return str(managed_ffmpeg())


def hwaccel(cfg: Optional[dict[str, Any]]) -> str:
    """"auto" (the default: the GPU where the build and the machine can, else
    the CPU), "vulkan" (the GPU only) or "cpu". Anything else reads as auto."""
    value = str((cfg or {}).get(CONFIG_HWACCEL, "") or "").strip().lower()
    return value if value in ("vulkan", "cpu") else "auto"


# The GPU path (measured 2026-12-05 on creator-1, RTX 3080, a 33 s PYXIS 6K
# clip to a 1080p proxy): Vulkan decode at half size, libplacebo's Lanczos to
# the proxy size and BT.709 10-bit 4:2:0 on the GPU, then NVENC: 3.4 s, from
# local disk or the NAS alike. The CPU path with the same half-size decode is
# the fallback. Full size + CPU, the first version, took 28-39 s.
GPU_FILTER = "libplacebo"
_LIBPLACEBO_OPTS = ("format=p010le:colorspace=bt709:range=tv:downscaler=lanczos:"
                    "disable_linear=1:sigmoid=0:dithering=-1:peak_detect=0")


def proxy_args(*, gpu: bool, lowres: bool, max_height: int) -> tuple[tuple[str, ...], str]:
    """(the arguments before -i, the -vf chain) for a BRAW proxy.

    `lowres` decodes at half size (`-lowres 1`, the decoder reads half the
    bitstream and develops a quarter of the pixels); the caller asks for it
    only when half the clip's height is still at least the proxy's, so it
    never costs resolution. The GPU chain keeps the picture on the GPU until
    it is 1080p 10-bit YUV; libplacebo with linear-light scaling, dithering
    and peak detection off matches the CPU chain's picture to 50 dB."""
    height = f"trunc(min({int(max_height)},ih)/2)*2"
    low = ("-lowres", "1") if lowres else ()
    if gpu:
        args = ("-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk", *low,
                "-hwaccel", "vulkan", "-hwaccel_output_format", "vulkan")
        vf = (f"{GPU_FILTER}=w=-2:h='{height}':{_LIBPLACEBO_OPTS},"
              "hwdownload,format=p010le")
        return args, vf
    return low, (f"scale=-2:'{height}':out_color_matrix=bt709:out_range=tv")


def pinned_asset(plat: Optional[str] = None,
                 machine: Optional[str] = None) -> Optional[tuple[str, str]]:
    p = plat if plat is not None else sys.platform
    key = "win32" if p.startswith("win") else p
    arch = sidecar_tools.arch_key(machine)
    if arch is None:
        return None
    return PINNED_ASSETS.get((key, arch))


# ---------------------------------------------------------------------------
# is it usable
# ---------------------------------------------------------------------------

_gpu_cache: dict[str, tuple[float, bool]] = {}


def gpu_capable(path: str) -> bool:
    """Has this build the GPU path (Vulkan decoding and the libplacebo
    filter)? The first release had neither. Whether this MACHINE can run it
    is only learnt by running it: the generator falls back to the CPU path
    when the GPU attempt fails. Never raises."""
    try:
        mtime = os.path.getmtime(path)
        with _usable_lock:
            entry = _gpu_cache.get(path)
        if entry is not None and entry[0] == mtime:
            return entry[1]
        # `-filters` has no ------ line: "<flags> <name> <in->out> <text>"
        ok = (re.search(rf"^\s*\S+\s+{GPU_FILTER}\s", _listing(path, "-filters"), re.M) is not None
              and "vulkan" in _listing(path, "-hwaccels").split())
        with _usable_lock:
            _gpu_cache[path] = (mtime, ok)
        return ok
    except Exception:
        return False


# Successful checks are cached, per path, for as long as the binary's mtime
# is unchanged: the generator asks on every scan. A failure is never cached,
# so an install is picked up at the next scan with no restart.
_usable_cache: dict[str, tuple[float, bool]] = {}
_usable_lock = threading.Lock()


def _listing(path: str, what: str) -> str:
    proc = subprocess.run(
        [path, "-hide_banner", what],
        capture_output=True, timeout=20,
        creationflags=ffmpeg_tools._win_creationflags(),
        **ffmpeg_tools.TEXT_UTF8,
    )
    return proc.stdout or ""


def _names(listing: str) -> set[str]:
    """Codec names from an `ffmpeg -decoders/-encoders` listing (the second
    column of every row below the ------ line)."""
    names: set[str] = set()
    started = False
    for line in listing.splitlines():
        if not started:
            started = line.strip().startswith("------")
            continue
        parts = line.split()
        if len(parts) >= 2:
            names.add(parts[1])
    return names


def check(path: str) -> tuple[bool, str]:
    """(usable, why not). Never raises."""
    try:
        if not path or not os.path.isfile(path):
            return False, f"ffmpeg-braw is not installed ({path or 'no path'})"
        mtime = os.path.getmtime(path)
        with _usable_lock:
            entry = _usable_cache.get(path)
        if entry is not None and entry[0] == mtime and entry[1]:
            return True, ""
        if DECODER not in _names(_listing(path, "-decoders")):
            return False, f"{path} has no BRAW decoder"
        if ENCODER not in _names(_listing(path, "-encoders")):
            return False, (f"{path} has no {ENCODER} encoder, and the BRAW build "
                           "carries no CPU HEVC encoder")
        probe = ffmpeg_tools.ffprobe_for(path)
        if os.path.dirname(probe) != os.path.dirname(path):
            return False, f"there is no ffprobe beside {path}"
        with _usable_lock:
            _usable_cache[path] = (mtime, True)
        return True, ""
    except Exception as exc:
        return False, f"ffmpeg-braw at {path} could not be run ({exc})"


def usable(cfg: Optional[dict[str, Any]]) -> bool:
    return check(ffmpeg_path(cfg))[0]


def reset_cache() -> None:
    with _usable_lock:
        _usable_cache.clear()
        _gpu_cache.clear()


# ---------------------------------------------------------------------------
# install
# ---------------------------------------------------------------------------

def _safe_members(zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    """The zip's files, each one a plain name directly inside FOLDER/.
    Anything else (a ../ path, a subfolder, an absolute name) refuses the
    whole archive: a pinned asset never has one, so one means it is not ours."""
    members = []
    for info in zf.infolist():
        name = info.filename.replace("\\", "/")
        if info.is_dir():
            continue
        parts = name.split("/")
        if len(parts) != 2 or parts[0] != FOLDER or parts[1] in ("", ".", ".."):
            raise ValueError(f"unexpected entry in the archive: {info.filename!r}")
        members.append(info)
    return members


def install(github_open: Optional[HttpOpenFn] = None,
            progress: Optional[Callable[[int, int], None]] = None) -> tuple[bool, str]:
    """Download the pinned ffmpeg-braw, verify it, and put it in place.

    Returns (ok, message). Never raises. Same order as
    sidecar_tools.install_tool: stream to a `.new` with the digest computed as
    it lands, delete it unread if the digest is not the pin, unpack into a
    staging folder beside the target, check the unpacked build actually runs,
    then swap folders. A killed process leaves only `.new` leftovers that the
    next attempt removes."""
    asset = pinned_asset()
    if asset is None:
        return False, ("There is no ffmpeg-braw build for this computer yet "
                       "(Windows 64-bit only).")
    url, expected = asset
    try:
        base = ytdlp_manager.tools_dir()
        base.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return False, f"Could not create the tools folder ({exc})."
    try:
        free = shutil.disk_usage(str(base)).free
        if free < INSTALLED_BYTES * 2:
            return False, (f"Not enough free space at {base} "
                           f"({free // 1_000_000} MB free, about "
                           f"{INSTALLED_BYTES * 2 // 1_000_000} MB needed).")
    except Exception:
        log.debug("braw tools: free-space check failed; continuing", exc_info=True)

    archive_tmp = base / (FOLDER + ".zip.new")
    staging = base / (FOLDER + ".new")
    old = base / (FOLDER + ".old")
    target = install_dir()
    for leftover in (archive_tmp, staging, old):
        _remove(leftover)

    opener = github_open or ytdlp_manager.default_github_open
    digest = hashlib.sha256()
    written = 0
    try:
        with opener(url, {}, DOWNLOAD_TIMEOUT_SECONDS) as resp:
            status = upgrade_mod.redirect_status(resp)
            if status is not None:
                raise ValueError(f"the download answered HTTP {status}")
            total = int(getattr(resp, "headers", {}).get("Content-Length") or 0) \
                if hasattr(resp, "headers") else 0
            with archive_tmp.open("wb") as fh:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > MAX_DOWNLOAD_BYTES:
                        raise ValueError("the download is larger than any ffmpeg-braw build")
                    fh.write(chunk)
                    digest.update(chunk)
                    if progress is not None:
                        try:
                            progress(written, total)
                        except Exception:
                            pass
    except Exception as exc:
        _remove(archive_tmp)
        log.warning("braw tools: download of %s failed (%s)", url, exc)
        return False, f"The download failed ({exc})."

    if digest.hexdigest() != expected.lower():
        _remove(archive_tmp)
        log.warning("braw tools: sha256 mismatch (got %s, pinned %s) -- nothing installed",
                    digest.hexdigest()[:12], expected[:12])
        return False, ("The downloaded file is not the expected build (checksum "
                       "mismatch), so nothing was installed.")

    try:
        staging.mkdir(parents=True)
        with zipfile.ZipFile(archive_tmp) as zf:
            for info in _safe_members(zf):
                dest = staging / info.filename.replace("\\", "/").split("/")[1]
                with zf.open(info) as src, dest.open("wb") as out:
                    shutil.copyfileobj(src, out, 1024 * 1024)
    except Exception as exc:
        _remove(archive_tmp)
        _remove(staging)
        log.warning("braw tools: could not unpack the archive (%s)", exc)
        return False, f"Could not unpack the download ({exc})."
    _remove(archive_tmp)
    try:
        # which release this is, for a later companion to see that it is old
        (staging / RELEASE_FILE).write_text(RELEASE_TAG + "\n", encoding="utf-8")
    except OSError:
        log.debug("braw tools: could not record the release", exc_info=True)

    ok, why = check(str(staging / sidecar_tools.binary_name("ffmpeg")))
    if not ok:
        _remove(staging)
        return False, f"The downloaded build does not run on this computer: {why}."

    try:
        if target.exists():
            os.replace(target, old)
        os.replace(staging, target)
    except Exception as exc:
        # Put the previous install back if it was moved aside.
        if old.exists() and not target.exists():
            try:
                os.replace(old, target)
            except Exception:
                pass
        _remove(staging)
        return False, (f"Could not move the new build into place ({exc}). If a "
                       "proxy is being made with it right now, try again when it is done.")
    _remove(old)
    reset_cache()
    log.info("braw tools: installed ffmpeg-braw %s into %s", RELEASE_TAG, target)
    return True, str(target)


def _remove(path: Path) -> None:
    try:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.exists():
            path.unlink()
    except Exception:
        log.debug("braw tools: could not remove %s", path, exc_info=True)


def describe(cfg: Optional[dict[str, Any]]) -> str:
    """One line for the Settings window: on/off, and whether it can run."""
    if not enabled(cfg):
        return "off: BRAW clips go to the Blackmagic Proxy Generator"
    ok, why = check(ffmpeg_path(cfg))
    if ok:
        return "on: BRAW proxies are made here with ffmpeg-braw"
    return f"on, but not usable: {why}. BRAW clips still go to the Blackmagic Proxy Generator"

