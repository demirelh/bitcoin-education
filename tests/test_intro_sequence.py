"""The 3D title sequence: dated segment, music over the joined programme, credits."""

import json
import tarfile
from pathlib import Path
from unittest.mock import patch

import pytest

from btcedu.config import Settings
from btcedu.core.publisher import _image_credits
from btcedu.core.remote_render import _job_filter, _profile_assets
from btcedu.core.renderer import (
    _intro_credit_lines,
    _intro_sequence_fingerprint,
    _intro_sequence_source,
    _output_resolution,
)
from btcedu.services.ffmpeg_service import (
    MediaInfo,
    create_video_intro_segment,
    mix_intro_music,
)


def _clip_info(duration: float) -> MediaInfo:
    return MediaInfo(
        duration_seconds=duration,
        width=1920,
        height=1080,
        codec_video="h264",
        codec_audio=None,
        size_bytes=1,
        format_name="mp4",
    )


def test_sequence_segment_fades_the_date_in_and_carries_a_silent_track(tmp_path):
    out = tmp_path / "intro.mp4"
    with (
        patch("btcedu.services.ffmpeg_service.probe_media", return_value=_clip_info(15.96)),
        patch("btcedu.services.ffmpeg_service.find_font_path", return_value="/f/Roboto.ttf"),
    ):
        result = create_video_intro_segment(
            output_path=str(out),
            video_path="inputs/intro_sequence.mp4",
            date_text="GÜNÜN HABERLERİ · 08.12.2026",
            date_at=14.16,
            dry_run=True,
        )

    cmd = result.ffmpeg_command
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert "text='GÜNÜN HABERLERİ · 08.12.2026'" in graph
    assert "alpha='if(lt(t,14.16),0,if(lt(t,14.66),(t-14.16)/0.5,1))'" in graph
    # Silent: the title music is mixed over the joined programme, not here.
    assert "anullsrc=r=44100:cl=stereo" in cmd
    assert cmd[cmd.index("-t") + 1] == "15.960"
    assert result.duration_seconds == 15.96


def test_sequence_segment_without_a_date_draws_no_text(tmp_path):
    with patch("btcedu.services.ffmpeg_service.probe_media", return_value=_clip_info(15.96)):
        result = create_video_intro_segment(
            output_path=str(tmp_path / "intro.mp4"),
            video_path="inputs/intro_sequence.mp4",
            dry_run=True,
        )
    graph = result.ffmpeg_command[result.ffmpeg_command.index("-filter_complex") + 1]
    assert "drawtext" not in graph


def test_title_music_keeps_the_programme_length_and_picture():
    cmd = mix_intro_music(
        video_path="render/draft.mp4",
        music_path="render/inputs/intro_music.mp3",
        output_path="render/draft.music.mp4",
        intro_seconds=15.96,
        dry_run=True,
    )
    graph = cmd[cmd.index("-filter_complex") + 1]
    # The programme's sound is the first amix input and sets the length: with
    # the music first, everything after the 30-second track fell silent.
    assert "[0:a][music]amix=inputs=2:duration=first:normalize=0[a]" in graph
    # Full level until just before the first words, then ducked, then faded.
    assert "if(lt(t,15.56),1,if(lt(t,16.76)," in graph
    assert "afade=t=out:st=22.96:d=5.0" in graph
    assert cmd[cmd.index("-c:v") + 1] == "copy"


_MERKEL = {
    "author": "Palazzo Chigi",
    "title": "Merkel.webm",
    "page": "https://x/M",
    "license": "CC BY 3.0",
    "license_url": "https://creativecommons.org/licenses/by/3.0",
}
_WALL = {
    "author": "F. Lee Cockran",
    "title": "Wall.jpg",
    "page": "https://x/W",
    "license": "Public domain",
}


def _sequence(tmp_path, credits=(_MERKEL, _WALL), clip=True, music=True) -> dict:
    cfg = {
        "intro_video": str(tmp_path / "intro.mp4"),
        "intro_music": str(tmp_path / "music.mp3"),
        "intro_credits": str(tmp_path / "credits.json"),
    }
    if clip:
        (tmp_path / "intro.mp4").write_bytes(b"clip")
    if music:
        (tmp_path / "music.mp3").write_bytes(b"music")
    if credits is not None:
        (tmp_path / "credits.json").write_text(json.dumps(list(credits)), encoding="utf-8")
    return cfg


def test_fingerprint_only_exists_for_a_configured_sequence(tmp_path):
    assert _intro_sequence_fingerprint({}) is None

    cfg = _sequence(tmp_path)
    first = _intro_sequence_fingerprint(cfg)
    (tmp_path / "intro.mp4").write_bytes(b"another clip")
    second = _intro_sequence_fingerprint(cfg)
    (tmp_path / "credits.json").write_text(json.dumps([_WALL]), encoding="utf-8")
    third = _intro_sequence_fingerprint(cfg)

    assert first["video_sha256"] != second["video_sha256"]
    # Corrected credits re-render, so the manifest the description reads follows.
    assert second["credits_sha256"] != third["credits_sha256"]


def test_credit_lines_name_licence_link_and_change(tmp_path):
    path = tmp_path / "credits.json"
    path.write_text(json.dumps([_MERKEL, _WALL]), encoding="utf-8")

    assert _intro_credit_lines(str(path)) == [
        "Giriş: Palazzo Chigi, “Merkel.webm”, https://x/M, "
        "CC BY 3.0 (https://creativecommons.org/licenses/by/3.0), "
        "kırpılıp 3B giriş montajına yerleştirildi",
        "Giriş: F. Lee Cockran, “Wall.jpg”, https://x/W, Public domain, "
        "kırpılıp 3B giriş montajına yerleştirildi",
    ]


@pytest.mark.parametrize(
    "entries",
    [
        [],
        [_MERKEL, {k: v for k, v in _WALL.items() if k != "author"}],
        [{k: v for k, v in _MERKEL.items() if k != "license_url"}],
        [_MERKEL, "not an entry"],
    ],
)
def test_incomplete_credits_give_no_lines(tmp_path, entries):
    path = tmp_path / "credits.json"
    path.write_text(json.dumps(entries), encoding="utf-8")
    assert _intro_credit_lines(str(path)) is None


def test_unreadable_credits_give_no_lines(tmp_path):
    assert _intro_credit_lines(str(tmp_path / "missing.json")) is None
    assert _intro_credit_lines("") is None


def test_complete_sequence_is_used(tmp_path):
    clip, music, credits = _intro_sequence_source(_sequence(tmp_path))
    assert (clip, music) == (tmp_path / "intro.mp4", tmp_path / "music.mp3")
    assert len(credits) == 2


@pytest.mark.parametrize(
    "missing",
    [{"clip": False}, {"music": False}, {"credits": None}, {"credits": ({"title": "x"},)}],
)
def test_incomplete_sequence_falls_back_to_the_card(tmp_path, missing):
    # CC BY pictures without their credits must not reach a published video.
    assert _intro_sequence_source(_sequence(tmp_path, **missing)) is None


def test_runner_gets_the_sequence_assets(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = {
        "intro_video": "data/assets/a/intro.mp4",
        "intro_music": "data/assets/a/music.mp3",
        "intro_credits": "data/assets/a/credits.json",
    }
    for relative in cfg.values():
        Path(relative).parent.mkdir(parents=True, exist_ok=True)
        Path(relative).write_bytes(b"x")
    with patch("btcedu.core.remote_render._profile_render_config", return_value=cfg):
        assert _profile_assets(Settings(), episode=None) == list(cfg.values())


def test_runner_rebuilds_the_sequence_copies_itself(tmp_path):
    keep = _job_filter(tmp_path)
    assert keep(tarfile.TarInfo("episode/render/draft.music.mp4")) is None
    assert keep(tarfile.TarInfo("episode/render/inputs/intro_sequence.mp4")) is None
    assert keep(tarfile.TarInfo("episode/chapters.json")) is not None


def test_description_credits_the_sequence_the_render_recorded(tmp_path):
    settings = Settings(outputs_dir=str(tmp_path))
    render_dir = tmp_path / "ep" / "render"
    render_dir.mkdir(parents=True)
    (render_dir / "render_manifest.json").write_text(
        json.dumps({"intro_credits": ["Giriş: Anefo, “Brandt.jpg”, https://x/B, CC0"]}),
        encoding="utf-8",
    )

    assert _image_credits(settings, "ep") == ["- Giriş: Anefo, “Brandt.jpg”, https://x/B, CC0"]


def test_description_has_no_sequence_credits_without_the_sequence(tmp_path):
    settings = Settings(outputs_dir=str(tmp_path))
    render_dir = tmp_path / "ep" / "render"
    render_dir.mkdir(parents=True)
    (render_dir / "render_manifest.json").write_text(json.dumps({"timeline": []}))

    assert _image_credits(settings, "ep") == []


def test_programme_is_scaled_with_lanczos_and_keeps_its_sound():
    from btcedu.services.ffmpeg_service import upscale_video

    cmd = upscale_video("render/draft.mp4", "render/draft.scaled.mp4", "2560x1440", dry_run=True)

    assert cmd[cmd.index("-vf") + 1] == "scale=2560:1440:flags=lanczos,format=yuv420p"
    assert cmd[cmd.index("-c:a") + 1] == "copy"


def test_output_resolution_only_when_it_differs_from_the_render():
    settings = Settings(render_resolution="1920x1080")
    assert _output_resolution({}, settings) is None
    assert _output_resolution({"output_resolution": "1920x1080"}, settings) is None
    assert _output_resolution({"output_resolution": "2560x1440"}, settings) == "2560x1440"


def test_runner_rebuilds_the_scaled_programme_itself(tmp_path):
    keep = _job_filter(tmp_path)
    assert keep(tarfile.TarInfo("episode/render/draft.scaled.mp4")) is None
