"""Flow between shots: dissolves where the picture changes, a second camera on long takes."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from btcedu.core.scene_planner import CAMERA_ANCHOR_CLOSE, TEMPLATE_ANCHOR
from btcedu.core.scene_renderer import pick_camera_cut, presenter_left_edge
from btcedu.core.studio_manifest import load_studio_manifest
from btcedu.services import ffmpeg_service
from btcedu.services.studio_compositor import StudioCompositeRequest, build_composite_command

REPO = Path(__file__).resolve().parents[1]
STUDIO = REPO / "assets" / "almanya24" / "studio" / "manifest.json"


@pytest.fixture(scope="module")
def studio():
    return load_studio_manifest(STUDIO)


def _clip(path: Path, colour: str, seconds: float = 2.0) -> str:
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y", "-f", "lavfi",
            "-i", f"color={colour}:s=160x90:r=25:d={seconds}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
        ],
        check=True,
    )  # fmt: skip
    return str(path)


def _pixel(path: str, at: float) -> tuple[int, int, int]:
    raw = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-ss", str(at), "-i", path, "-frames:v", "1",
            "-vf", "scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ],
        check=True,
        capture_output=True,
    ).stdout  # fmt: skip
    return tuple(raw[:3])


def _length(path: str) -> float:
    return float(ffmpeg_service.probe_media(path).duration_seconds)


# --- dissolves -----------------------------------------------------------------


def test_a_dissolve_blends_two_shots_and_keeps_the_exact_length(tmp_path):
    red, blue, green = (_clip(tmp_path / f"{c}.mp4", c) for c in ("red", "blue", "green"))
    out = str(tmp_path / "joined.mp4")
    ffmpeg_service.join_with_dissolves(
        [(red, 2.0), (blue, 2.0), (green, 2.0)],
        [False, True, False],
        out,
        dissolve_seconds=0.4,
        fps=25,
    )
    assert _length(out) == pytest.approx(6.0, abs=0.05)
    assert _pixel(out, 1.9)[0] > 240  # still red before the dissolve
    r, _, b = _pixel(out, 2.2)
    assert 80 < r < 180 and 80 < b < 180  # half way through
    assert _pixel(out, 2.6)[2] > 240  # blue
    assert _pixel(out, 4.1)[1] > 100  # a hard cut to green, no blend


def test_a_chapter_dissolves_from_the_previous_last_frame_without_growing(tmp_path):
    red = _clip(tmp_path / "red.mp4", "red")
    still = tmp_path / "last.png"
    ffmpeg_service.extract_last_frame(_clip(tmp_path / "white.mp4", "white"), str(still))
    out = str(tmp_path / "joined.mp4")
    ffmpeg_service.join_with_dissolves(
        [(red, 2.0)], [False], out, dissolve_seconds=0.4, fps=25, lead_frame=str(still)
    )
    assert _length(out) == pytest.approx(2.0, abs=0.05)
    assert min(_pixel(out, 0.0)) > 230  # starts on the previous picture, not black
    assert _pixel(out, 0.6)[1] < 20  # then the chapter's own shot


def test_every_piece_needs_a_flag():
    with pytest.raises(ValueError):
        ffmpeg_service.join_with_dissolves([("a", 1.0)], [], "o.mp4", dissolve_seconds=0.4, fps=25)


# --- second camera -----------------------------------------------------------------


def test_the_cut_lands_on_the_pause_nearest_the_middle(monkeypatch):
    monkeypatch.setattr(ffmpeg_service, "detect_pauses", lambda *a, **k: [2.0, 9.0, 14.5, 27.0])
    assert pick_camera_cut("n.mp3", 0.0, 30.0, 16.0) == 14.5


def test_no_cut_on_short_shots_or_without_a_usable_pause(monkeypatch):
    monkeypatch.setattr(ffmpeg_service, "detect_pauses", lambda *a, **k: [2.0, 27.0])
    assert pick_camera_cut("n.mp3", 0.0, 30.0, 16.0) == 0.0  # too close to the ends
    monkeypatch.setattr(ffmpeg_service, "detect_pauses", lambda *a, **k: [7.0])
    assert pick_camera_cut("n.mp3", 0.0, 12.0, 16.0) == 0.0  # shot too short


def test_pauses_are_measured_after_the_lead_in(monkeypatch):
    seen = {}

    def fake(path, start, duration, **_):
        seen.update(start=start, duration=duration)
        return [10.0]

    monkeypatch.setattr(ffmpeg_service, "detect_pauses", fake)
    assert pick_camera_cut("n.mp3", -2.0, 26.0, 16.0, lead=2.0) == 12.0
    assert seen == {"start": 0.0, "duration": 24.0}


def test_detect_pauses_finds_a_real_gap(tmp_path):
    audio = tmp_path / "speech.wav"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "sine=f=300:d=2",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono:d=1",
            "-f", "lavfi", "-i", "sine=f=300:d=2",
            "-filter_complex", "[0][1][2]concat=n=3:v=0:a=1", str(audio),
        ],
        check=True,
    )  # fmt: skip
    pauses = ffmpeg_service.detect_pauses(str(audio), 0.0, 5.0)
    assert len(pauses) == 1 and pauses[0] == pytest.approx(2.5, abs=0.1)


def test_the_close_camera_is_part_of_the_studio(studio):
    assert CAMERA_ANCHOR_CLOSE in studio.cameras
    # Key facts stay clear of her under the tighter framing as well.
    assert presenter_left_edge(studio, CAMERA_ANCHOR_CLOSE) > 900


def test_the_compositor_cuts_one_take_between_two_cameras(studio, tmp_path):
    request = StudioCompositeRequest(
        manifest=studio,
        audio_path=str(tmp_path / "a.m4a"),
        output_path=str(tmp_path / "o.mp4"),
        avatar_clip=str(tmp_path / "clip.webm"),
        template_id=TEMPLATE_ANCHOR,
        camera_cut_seconds=10.0,
        cut_camera_id=CAMERA_ANCHOR_CLOSE,
    )
    args, _ = build_composite_command(request, 24.0, perspective_available=True)
    graph = args[args.index("-filter_complex") + 1]
    cut_frame = 10 * studio.fps
    # One filter switches framing per frame; nothing is split and buffered.
    assert "split" not in graph
    assert f"if(lt(on,{cut_frame})" in graph
    close = studio.cameras[CAMERA_ANCHOR_CLOSE].crop
    assert f"{close.x + close.width / 2:g}" in graph

    single = StudioCompositeRequest(
        manifest=studio,
        audio_path=str(tmp_path / "a.m4a"),
        output_path=str(tmp_path / "o.mp4"),
        avatar_clip=str(tmp_path / "clip.webm"),
        template_id=TEMPLATE_ANCHOR,
    )
    args, _ = build_composite_command(single, 24.0, perspective_available=True)
    assert "if(lt(on," not in args[args.index("-filter_complex") + 1]
