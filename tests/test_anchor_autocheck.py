"""The technical inspection that lets presenter clips approve themselves."""

import json
from types import SimpleNamespace
from unittest.mock import patch

from btcedu.core import anchor_autocheck
from btcedu.core.anchor_autocheck import check_presenter_clips


def _setup(tmp_path, clip_seconds=60.0):
    anchor = tmp_path / "ep" / "anchor"
    anchor.mkdir(parents=True)
    (anchor / "batch_00.webm").write_bytes(b"x")
    scenes = [
        {
            "scene_id": "s1",
            "video_path": "anchor/batch_00.webm",
            "clip_offset_seconds": 0,
            "clip_duration_seconds": 20,
        },
        {
            "scene_id": "s2",
            "video_path": "anchor/batch_00.webm",
            "clip_offset_seconds": 20,
            "clip_duration_seconds": 30,
        },
    ]
    (anchor / "manifest.json").write_text(json.dumps({"scenes": scenes}))
    return SimpleNamespace(outputs_dir=str(tmp_path))


def _scene(problems):
    return lambda clip, scene, workdir, webm, studio=None: (
        [f"{scene['scene_id']}: {p}" for p in problems],
        {"scene_id": scene["scene_id"]},
    )


def test_clean_clips_pass_and_leave_a_record(tmp_path):
    settings = _setup(tmp_path)
    with (
        patch.object(anchor_autocheck, "_clip_duration", return_value=60.0),
        patch.object(anchor_autocheck, "_inspect_scene", side_effect=_scene([])),
    ):
        result = check_presenter_clips(settings, "ep")
    assert result.passed and result.checked_scenes == 2
    record = json.loads((tmp_path / "ep" / "anchor" / "auto_check.json").read_text())
    assert record["passed"] is True


def test_a_finding_in_one_scene_fails_the_check(tmp_path):
    settings = _setup(tmp_path)
    with (
        patch.object(anchor_autocheck, "_clip_duration", return_value=60.0),
        patch.object(anchor_autocheck, "_inspect_scene", side_effect=_scene(["Bild steht still"])),
    ):
        result = check_presenter_clips(settings, "ep")
    assert not result.passed
    assert "s1: Bild steht still" in result.problems


def test_a_clip_shorter_than_its_scenes_fails(tmp_path):
    settings = _setup(tmp_path)
    with (
        patch.object(anchor_autocheck, "_clip_duration", return_value=30.0),
        patch.object(anchor_autocheck, "_inspect_scene", side_effect=_scene([])),
    ):
        result = check_presenter_clips(settings, "ep")
    assert not result.passed
    assert any("s2" in p and "endet" in p for p in result.problems)


def test_no_manifest_is_no_approval(tmp_path):
    assert not check_presenter_clips(SimpleNamespace(outputs_dir=str(tmp_path)), "ep").passed
