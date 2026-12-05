"""fix_proxy_timecode's --tree mode: editing proxies under P:/Projects.

The FF5 Elections sweep (2026-12-05) found 319 clips Resolve would not link:
proxies made before COMP-MEDIA-1 / audit F6 carried the other drop-frame form,
the companion remembered each refusal, and nothing repaired the files.
"""
from __future__ import annotations

from pathlib import Path

import fix_proxy_timecode as fpt


def _touch(p: Path) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x")
    return p


def test_the_tree_walk_finds_proxies_and_nothing_else(tmp_path):
    keep = _touch(tmp_path / "Ep" / "B-roll" / "Proxy" / "A001.mp4")
    keep2 = _touch(tmp_path / "Ep" / "B-roll" / "Shoot" / "Proxy" / "C002.mov")
    _touch(tmp_path / "Ep" / "B-roll" / "Proxy" / "A002.mp4.1a2b.exp.partial")
    _touch(tmp_path / "Ep" / "B-roll" / "Proxy" / "._A001.mp4")
    _touch(tmp_path / "Ep" / "B-roll" / "Proxy" / ".fix~A003.mp4")
    _touch(tmp_path / "Ep" / "B-roll" / "Proxy" / "A003_C085.sidecar")  # BRAW
    _touch(tmp_path / "Ep" / "B-roll" / "A001.MP4")           # an original
    _touch(tmp_path / "Ep" / ".stversions" / "Proxy" / "old.mp4")

    assert fpt.candidate_tree_proxies(tmp_path) == sorted([keep, keep2])


def test_a_dji_lrf_twin_does_not_make_the_source_ambiguous(tmp_path):
    """A DJI body writes NAME.LRF beside every NAME.MP4; counted as a
    candidate it made every DJI clip "no-source" and the sweep skipped
    exactly the Airport footage it was run for."""
    src = _touch(tmp_path / "DJI_0005_D.MP4")
    _touch(tmp_path / "DJI_0005_D.LRF")
    _touch(tmp_path / "._DJI_0005_D.MP4")
    proxy = _touch(tmp_path / "Proxy" / "DJI_0005_D.mov")

    assert fpt.source_for(proxy) == src


def test_two_real_originals_with_one_stem_are_still_ambiguous(tmp_path):
    _touch(tmp_path / "clip.MP4")
    _touch(tmp_path / "clip.mov")
    proxy = _touch(tmp_path / "Proxy" / "clip.mp4")

    assert fpt.source_for(proxy) is None


def _probe(video_rate, tc, tmcd_time_base=None):
    """An ffprobe answer: Sony-style rtmd when tmcd_time_base is None."""
    streams = [{"codec_type": "video", "codec_tag_string": "avc1",
                "r_frame_rate": video_rate, "avg_frame_rate": video_rate}]
    if tmcd_time_base:
        streams.append({"codec_type": "data", "codec_tag_string": "tmcd",
                        "time_base": tmcd_time_base, "tags": {"timecode": tc}})
    else:
        streams.append({"codec_type": "data", "codec_tag_string": "rtmd",
                        "tags": {"timecode": tc}})
    return {"format": {}, "streams": streams}


def _plan(monkeypatch, tmp_path, stem, probe, proxy_has):
    _touch(tmp_path / f"{stem}.MP4")
    _touch(tmp_path / f"{stem}.LRF")
    proxy = _touch(tmp_path / "Proxy" / f"{stem}.mov")
    monkeypatch.setattr(fpt.ffmpeg_tools, "run_ffprobe", lambda p: probe)
    monkeypatch.setattr(fpt.ffmpeg_tools, "read_timecode", lambda p: proxy_has)
    return fpt.plan(proxy)


def test_a_proxy_with_the_wrong_drop_frame_form_is_planned_for_a_fix(
        monkeypatch, tmp_path):
    """The Elections B-roll root: Sony rtmd source (colon printed, camera
    counts DF), Aug 11 proxy carrying the colon form verbatim."""
    got = _plan(monkeypatch, tmp_path, "20260719_ff0322",
                _probe("30000/1001", "07:30:31:29"), "07:30:31:29")
    assert got == ("fix", "07:30:31;29")


def test_a_genuinely_non_drop_tmcd_source_wants_the_colon_form(
        monkeypatch, tmp_path):
    """The Airport DJI Osmo Action 3 case: a tmcd track says non-drop, the
    Aug 19-20 proxy said drop."""
    got = _plan(monkeypatch, tmp_path, "DJI_0005_D",
                _probe("30000/1001", "20:14:05:26", "1/30000"), "20:14:05;26")
    assert got == ("fix", "20:14:05:26")


def test_a_working_pocket3_5994_proxy_is_left_alone(monkeypatch, tmp_path):
    """林飛帆's Pocket 3 clips: tmcd at 29.97 prints ;07, Resolve reads ;14
    and the linked proxy carries ;14. The first dry run planned to "fix"
    all 14 into the form Resolve refuses."""
    got = _plan(monkeypatch, tmp_path, "DJI_0010_D",
                _probe("60000/1001", "12:46:20;07", "1/30000"), "12:46:20;14")
    assert got == ("ok", None)


def test_a_pocket3_proxy_with_the_printed_form_is_fixed(monkeypatch, tmp_path):
    got = _plan(monkeypatch, tmp_path, "DJI_0011_D",
                _probe("60000/1001", "12:46:42;18", "1/30000"), "12:46:42;18")
    assert got == ("fix", "12:46:42;36")
