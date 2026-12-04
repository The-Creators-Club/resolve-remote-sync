"""braw_tools: where ffmpeg-braw is, whether it is usable, and its install.

Nothing here downloads or runs a real binary: the opener and the usability
check are faked, the archive is built in memory.
"""

from __future__ import annotations

import hashlib
import io
import zipfile

import pytest

from ccsync_companion import braw_tools as bt
from ccsync_companion import ytdlp_manager as ytdlp_mod


@pytest.fixture(autouse=True)
def _isolate_tools_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    bt.reset_cache()


class _FakeResponse:
    def __init__(self, body: bytes):
        self._stream = io.BytesIO(body)
        self.headers = {"Content-Length": str(len(body))}

    def read(self, n=-1):
        return self._stream.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _archive(names=("ffmpeg.exe", "ffprobe.exe", "avcodec-63.dll"), folder=bt.FOLDER) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name in names:
            zf.writestr(f"{folder}/{name}", b"binary " + name.encode())
    return buf.getvalue()


def _pin(monkeypatch, body: bytes, digest=None):
    url = "https://github.com/x/y/releases/download/t/ffmpeg-braw-win64.zip"
    monkeypatch.setattr(bt, "pinned_asset", lambda *a, **k: (
        url, digest or hashlib.sha256(body).hexdigest()))
    return lambda u, headers, timeout: _FakeResponse(body)


def test_off_unless_explicitly_true():
    assert not bt.enabled({})
    assert not bt.enabled({"braw_proxies_ffmpeg": "yes"})
    assert bt.enabled({"braw_proxies_ffmpeg": True})


def test_the_configured_path_wins_over_the_managed_copy(tmp_path):
    assert bt.ffmpeg_path({}) == str(ytdlp_mod.tools_dir() / bt.FOLDER / "ffmpeg.exe") \
        or bt.ffmpeg_path({}).endswith("ffmpeg")
    assert bt.ffmpeg_path({"braw_ffmpeg_path": "D:/own/ffmpeg.exe"}) == "D:/own/ffmpeg.exe"


def test_hwaccel_modes():
    assert bt.hwaccel({}) == "auto"
    assert bt.hwaccel({"braw_ffmpeg_hwaccel": "Vulkan"}) == "vulkan"
    assert bt.hwaccel({"braw_ffmpeg_hwaccel": "cpu"}) == "cpu"
    assert bt.hwaccel({"braw_ffmpeg_hwaccel": "cuda"}) == "auto"


def test_proxy_args_gpu_and_cpu():
    args, vf = bt.proxy_args(gpu=True, lowres=True, max_height=1080)
    assert args[args.index("-hwaccel") + 1] == "vulkan" and "-lowres" in args
    assert vf.startswith("libplacebo=w=-2:h='trunc(min(1080,ih)/2)*2'")
    assert vf.endswith("hwdownload,format=p010le")
    args, vf = bt.proxy_args(gpu=False, lowres=False, max_height=720)
    assert args == ()
    assert vf == "scale=-2:'trunc(min(720,ih)/2)*2':out_color_matrix=bt709:out_range=tv"


def test_gpu_capable_reads_filters_and_hwaccels(tmp_path, monkeypatch):
    exe = tmp_path / "ffmpeg.exe"
    exe.write_bytes(b"x")
    listings = {"-filters": " T.. libplacebo        N->V       Apply various GPU filters\n",
                "-hwaccels": "Hardware acceleration methods:\ncuda\nvulkan\n"}
    monkeypatch.setattr(bt, "_listing", lambda path, what: listings[what])
    assert bt.gpu_capable(str(exe))
    bt.reset_cache()
    listings["-filters"] = " ... scale_vulkan      V->V       Scale Vulkan frames\n"
    assert not bt.gpu_capable(str(exe))


def test_names_reads_a_codec_listing():
    listing = ("Decoders:\n V..... = Video\n ------\n V.S..D braw   Blackmagic RAW\n"
               " A....D aac    AAC\n")
    assert bt._names(listing) == {"braw", "aac"}


def test_check_refuses_a_build_without_the_decoder(tmp_path, monkeypatch):
    exe = tmp_path / "ffmpeg.exe"
    exe.write_bytes(b"x")
    (tmp_path / "ffprobe.exe").write_bytes(b"x")
    listings = {"-decoders": " ------\n V....D h264  H.264\n",
                "-encoders": " ------\n V....D hevc_nvenc  NVENC\n"}
    monkeypatch.setattr(bt, "_listing", lambda path, what: listings[what])
    ok, why = bt.check(str(exe))
    assert not ok and "no BRAW decoder" in why

    listings["-decoders"] = " ------\n V.S..D braw  Blackmagic RAW\n"
    listings["-encoders"] = " ------\n V....D libx264  x264\n"
    ok, why = bt.check(str(exe))
    assert not ok and "hevc_nvenc" in why

    listings["-encoders"] = " ------\n V....D hevc_nvenc  NVENC\n"
    assert bt.check(str(exe)) == (True, "")


def test_check_says_not_installed_for_a_missing_file(tmp_path):
    ok, why = bt.check(str(tmp_path / "nope.exe"))
    assert not ok and "not installed" in why


def test_install_puts_the_verified_build_in_place(monkeypatch):
    opener = _pin(monkeypatch, _archive())
    monkeypatch.setattr(bt, "check", lambda path: (True, ""))
    ok, where = bt.install(github_open=opener)
    assert ok, where
    target = bt.install_dir()
    assert sorted(p.name for p in target.iterdir()) == ["avcodec-63.dll", "ffmpeg.exe",
                                                        "ffprobe.exe", bt.RELEASE_FILE]
    assert bt.installed_release() == bt.RELEASE_TAG
    leftovers = [p.name for p in target.parent.iterdir() if p.name != bt.FOLDER]
    assert leftovers == []


def test_install_refuses_a_checksum_mismatch(monkeypatch):
    opener = _pin(monkeypatch, _archive(), digest="0" * 64)
    ok, message = bt.install(github_open=opener)
    assert not ok and "checksum" in message
    assert not bt.install_dir().exists()


def test_install_refuses_an_archive_with_a_path_outside_its_folder(monkeypatch):
    opener = _pin(monkeypatch, _archive(names=("../evil.exe",)))
    monkeypatch.setattr(bt, "check", lambda path: (True, ""))
    ok, message = bt.install(github_open=opener)
    assert not ok and "unpack" in message
    assert not bt.install_dir().exists()
    assert not (bt.install_dir().parent / "evil.exe").exists()


def test_install_keeps_the_old_build_when_the_new_one_does_not_run(monkeypatch):
    opener = _pin(monkeypatch, _archive())
    target = bt.install_dir()
    target.mkdir(parents=True)
    (target / "ffmpeg.exe").write_bytes(b"old")
    monkeypatch.setattr(bt, "check", lambda path: (False, "no BRAW decoder"))
    ok, message = bt.install(github_open=opener)
    assert not ok and "does not run" in message
    assert (target / "ffmpeg.exe").read_bytes() == b"old"


def test_no_build_for_other_platforms():
    assert bt.pinned_asset(plat="darwin", machine="arm64") is None
    assert bt.pinned_asset(plat="win32", machine="AMD64") is not None
