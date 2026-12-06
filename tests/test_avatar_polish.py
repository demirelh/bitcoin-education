"""The presenter shot as a viewer sees it: head in frame, lists beside her, studio sound."""

from __future__ import annotations

import dataclasses
import subprocess
from pathlib import Path

import pytest

from btcedu.core import key_facts, voice_room
from btcedu.core.anchor_autocheck import MIN_HEADROOM, headroom_in_shot
from btcedu.core.scene_renderer import presenter_left_edge
from btcedu.core.studio_manifest import load_studio_manifest
from btcedu.services.ffmpeg_service import OverlaySpec, _build_key_facts_card

REPO = Path(__file__).resolve().parents[1]
STUDIO = REPO / "assets" / "almanya24" / "studio" / "manifest.json"
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
# HeyGen's 1080p clips: the hair starts around y=40.
HEAD_TOP, CLIP_HEIGHT = 40, 1080


@pytest.fixture(scope="module")
def studio():
    return load_studio_manifest(STUDIO)


def _with_camera(studio, template_id, **crop):
    camera = studio.cameras[template_id]
    moved = dataclasses.replace(camera, crop=dataclasses.replace(camera.crop, **crop))
    return dataclasses.replace(studio, cameras={**studio.cameras, template_id: moved})


# --- head room ---------------------------------------------------------------


@pytest.mark.parametrize("template_id", sorted(load_studio_manifest(STUDIO).cameras))
def test_every_camera_keeps_the_whole_head_in_frame(studio, template_id):
    assert headroom_in_shot(HEAD_TOP, CLIP_HEIGHT, studio, template_id) >= MIN_HEADROOM


def test_a_crop_that_starts_below_the_hair_is_caught(studio):
    # The first side shot started its crop at y=200 and cut a third of the head.
    cut = _with_camera(studio, "studio_anchor_return", y=200)
    assert headroom_in_shot(HEAD_TOP, CLIP_HEIGHT, cut, "studio_anchor_return") < 0


# --- key facts beside the presenter ------------------------------------------


def _spec(kind, start=0.0, end=10.0, position="right_panel"):
    return OverlaySpec(
        text="BAŞLIK",
        overlay_type=kind,
        fontsize=30,
        fontcolor="white",
        font=FONT,
        position=position,
        start=start,
        end=end,
        items=[("Birinci madde", 1.0), ("İkinci madde", 3.0)],
    )


def test_cards_move_left_of_the_presenter_and_keep_clear_of_her(studio):
    for template_id in studio.cameras:
        edge = presenter_left_edge(studio, template_id)
        [card] = key_facts.beside_presenter([_spec("key_facts")], edge)
        width = int(card.position.partition(":")[2])
        assert card.position.startswith("left_panel:")
        assert key_facts.LEFT_PANEL_X + width + key_facts.PRESENTER_GAP <= edge


def test_a_map_gives_way_only_while_a_card_shows():
    overlays = [
        _spec("key_facts", 0, 10),
        _spec("location_map", 5, 12),
        _spec("location_map", 20, 25),
        _spec("lower_third", 0, 4),
    ]
    kinds = [(s.overlay_type, s.start) for s in key_facts.beside_presenter(overlays, 1161)]
    assert kinds == [("key_facts", 0), ("location_map", 20), ("lower_third", 0)]


def test_no_room_beside_her_leaves_the_overlays_alone():
    overlays = [_spec("key_facts")]
    assert key_facts.beside_presenter(overlays, 400) == overlays


def test_the_left_panel_is_drawn_on_the_left_without_dimming():
    card = _spec("key_facts", position="left_panel:700")
    filters = _build_key_facts_card(card, FONT)
    assert any(f.startswith("drawbox=x=64:") and ":w=700:" in f for f in filters)
    assert not any("w=iw:h=ih" in f for f in filters)


# --- studio voice -------------------------------------------------------------


def _tone(path: Path, seconds: float = 3.0) -> Path:
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=220:duration={seconds}:sample_rate=44100",
            "-c:a",
            "libmp3lame",
            str(path),
        ],
        check=True,
    )
    return path


def test_the_voice_room_is_off_unless_the_profile_asks():
    assert not voice_room.VoiceRoomConfig.from_render_config({}).enabled
    config = voice_room.VoiceRoomConfig.from_render_config(
        {"voice_room": {"enabled": True, "room_mix": 0.3, "unknown": 1}}
    )
    assert config.enabled and config.room_mix == 0.3


def test_disabled_returns_the_dry_take(tmp_path):
    source = tmp_path / "ch01.mp3"
    source.write_bytes(b"x")
    config = voice_room.VoiceRoomConfig()
    assert voice_room.studio_voice(source, tmp_path / "voice", config) == source


def test_the_studio_voice_keeps_the_exact_length_and_is_cached(tmp_path):
    source = _tone(tmp_path / "ch01.mp3")
    config = voice_room.VoiceRoomConfig(enabled=True)
    out = voice_room.studio_voice(source, tmp_path / "voice", config)
    assert out != source and out.parent == tmp_path / "voice"
    assert abs(voice_room._duration(out) - voice_room._duration(source)) < 0.002
    stamp = out.stat().st_mtime_ns
    assert voice_room.studio_voice(source, tmp_path / "voice", config) == out
    assert out.stat().st_mtime_ns == stamp


def test_a_failed_chain_falls_back_to_the_dry_take(tmp_path, monkeypatch):
    source = _tone(tmp_path / "ch01.mp3")
    monkeypatch.setattr(voice_room, "filter_graph", lambda config, duration: "[0:a]nonsense[out]")
    config = voice_room.VoiceRoomConfig(enabled=True)
    assert voice_room.studio_voice(source, tmp_path / "voice", config) == source
