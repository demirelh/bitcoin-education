"""Technical inspection of presenter clips, so the avatar gate can approve itself.

A profile with ``auto_approve_after_checks`` lets the pipeline approve the
avatar stage without a person once every presenter scene passes these checks.
They look at what a reviewer would catch at a glance: a clip that is too short
for its scenes, a presenter that is missing, cut off or not freed from the
background, a frozen picture, or silence where she should be speaking.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image, ImageChops, ImageStat

from btcedu.config import Settings

if TYPE_CHECKING:
    from btcedu.core.studio_manifest import StudioManifest

logger = logging.getLogger(__name__)

#: Share of the frame the presenter covers. A standing presenter in a 16:9
#: frame covers roughly a fifth; far less means she is missing or cropped,
#: far more means the background was not removed.
MIN_COVERAGE = 0.05
MAX_COVERAGE = 0.60
#: A rendered person has texture; a flat block of colour does not.
MIN_PRESENTER_STDDEV = 12.0
#: Mean pixel change inside the presenter between two moments of speech.
MIN_MOTION = 1.0
#: Speech, not silence, in the scene's part of the clip.
MIN_MEAN_VOLUME_DB = -40.0
DURATION_TOLERANCE_SECONDS = 1.0
#: Free space above the head in the finished shot, as a share of the frame
#: height. The topic strip covers the top ~4 %; a news camera leaves more.
MIN_HEADROOM = 0.06


@dataclass
class AutoCheckResult:
    problems: list[str] = field(default_factory=list)
    checked_scenes: int = 0
    measurements: list[dict] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.checked_scenes > 0 and not self.problems

    def summary(self) -> str:
        if self.passed:
            return f"automatisch geprüft: {self.checked_scenes} Szenen ohne Befund"
        return "; ".join(self.problems)


def _run(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


def _clip_duration(path: Path) -> float:
    out = _run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)]
    )
    try:
        return float(json.loads(out.stdout)["format"]["duration"])
    except (KeyError, TypeError, ValueError):
        return 0.0


def _clip_height(path: Path) -> int:
    out = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=height",
            "-of",
            "json",
            str(path),
        ]
    )
    try:
        return int(json.loads(out.stdout)["streams"][0]["height"])
    except (KeyError, IndexError, TypeError, ValueError):
        return 0


def _frame(path: Path, at: float, target: Path, webm: bool) -> Image.Image | None:
    decoder = ["-c:v", "libvpx-vp9"] if webm else []
    _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-ss",
            f"{at:.3f}",
            *decoder,
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-vf",
            "scale=480:-1",
            "-y",
            str(target),
        ]
    )
    if not target.exists():
        return None
    with Image.open(target) as img:
        return img.convert("RGBA")


def _mean_volume(path: Path, start: float, duration: float) -> float | None:
    out = _run(
        [
            "ffmpeg",
            "-v",
            "info",
            "-ss",
            f"{start:.3f}",
            "-t",
            f"{max(duration, 0.5):.3f}",
            "-i",
            str(path),
            "-vn",
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        ]
    )
    match = re.search(r"mean_volume:\s*(-?[\d.]+) dB", out.stderr or "")
    return float(match.group(1)) if match else None


def headroom_in_shot(
    head_top: int, clip_height: int, studio: StudioManifest, template_id: str
) -> float:
    """Space above the head in the finished shot, as a share of its height.

    Negative when the head is cut off. The presenter stands with her clip's
    bottom edge on ``anchor_y``, scaled by ``presenter.scale``; a camera of the
    scene's template then crops the studio frame.
    """
    placement = studio.presenter
    top = placement.anchor_y - (clip_height - head_top) * placement.scale
    camera = studio.cameras.get(template_id)
    if camera is None:
        return top / studio.height
    # A push-in ends on a tighter crop around the same centre.
    crop = camera.crop
    height = crop.height / (1 + camera.push)
    crop_top = crop.y + (crop.height - height) / 2
    return (top - crop_top) / height


def _inspect_scene(
    clip: Path,
    scene: dict,
    workdir: Path,
    webm: bool,
    studio: StudioManifest | None = None,
) -> tuple[list[str], dict]:
    sid = scene.get("scene_id", "?")
    offset = float(scene.get("clip_offset_seconds") or 0.0)
    length = float(scene.get("clip_duration_seconds") or scene.get("duration_seconds") or 0.0)
    problems: list[str] = []
    a = _frame(clip, offset + length * 0.35, workdir / f"{sid}_a.png", webm)
    b = _frame(clip, offset + length * 0.65, workdir / f"{sid}_b.png", webm)
    if a is None or b is None:
        return [f"{sid}: Bild nicht lesbar"], {"scene_id": sid}

    alpha = a.getchannel("A")
    mask = alpha.point(lambda v: 255 if v > 128 else 0)
    coverage = sum(mask.histogram()[255:]) / (mask.width * mask.height)
    gray_a, gray_b = a.convert("L"), b.convert("L")
    texture = ImageStat.Stat(gray_a, mask).stddev[0] if coverage else 0.0
    motion = (
        ImageStat.Stat(ImageChops.difference(gray_a, gray_b), mask).mean[0] if coverage else 0.0
    )
    volume = _mean_volume(clip, offset, length)
    m = {
        "scene_id": sid,
        "coverage": round(coverage, 3),
        "texture": round(texture, 1),
        "motion": round(motion, 2),
        "mean_volume_db": volume,
    }

    if not MIN_COVERAGE <= coverage <= MAX_COVERAGE:
        problems.append(f"{sid}: Moderatorin bedeckt {coverage:.0%} des Bildes")
    if coverage and texture < MIN_PRESENTER_STDDEV:
        problems.append(f"{sid}: Moderatorin ist eine einfarbige Fläche")
    if coverage and motion < MIN_MOTION:
        problems.append(f"{sid}: Bild steht still")
    if studio is not None and coverage:
        bbox = mask.getbbox()
        # The frame was scaled down for speed; placement works in clip pixels.
        clip_height = _clip_height(clip) or mask.height
        if bbox is not None:
            from btcedu.core.scene_planner import CAMERA_ANCHOR_CLOSE, TEMPLATE_ANCHOR

            template_id = str(scene.get("template_id") or "")
            head_top = round(bbox[1] * clip_height / mask.height)
            cameras = [template_id]
            # Long front shots may cut to the close camera, which must fit the head too.
            if template_id == TEMPLATE_ANCHOR and CAMERA_ANCHOR_CLOSE in studio.cameras:
                cameras.append(CAMERA_ANCHOR_CLOSE)
            headroom = min(
                headroom_in_shot(head_top, clip_height, studio, camera) for camera in cameras
            )
            m["headroom"] = round(headroom, 3)
            if headroom < MIN_HEADROOM:
                problems.append(f"{sid}: Kopf angeschnitten (Abstand oben {headroom:.0%})")
    if volume is None or volume < MIN_MEAN_VOLUME_DB:
        problems.append(f"{sid}: kein Ton ({volume} dB)")
    return problems, m


def check_presenter_clips(
    settings: Settings, episode_id: str, studio: StudioManifest | None = None
) -> AutoCheckResult:
    """Inspect every presenter scene of the episode's anchor manifest.

    With the *studio* the head must also stay inside each scene's camera crop.
    """
    base = Path(settings.outputs_dir) / episode_id
    result = AutoCheckResult()
    try:
        manifest = json.loads((base / "anchor" / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        result.problems.append(f"Avatar-Manifest nicht lesbar: {exc}")
        return result
    scenes = [s for s in manifest.get("scenes") or [] if s.get("video_path")]
    if not scenes:
        result.problems.append("keine Szenen mit Moderatorinnen-Clip")
        return result

    durations: dict[str, float] = {}
    with tempfile.TemporaryDirectory(prefix="anchor-check-") as tmp:
        for scene in scenes:
            clip = base / scene["video_path"]
            if not clip.is_file():
                result.problems.append(f"{scene.get('scene_id')}: Clip fehlt")
                continue
            key = str(clip)
            if key not in durations:
                durations[key] = _clip_duration(clip)
            end = float(scene.get("clip_offset_seconds") or 0.0) + float(
                scene.get("clip_duration_seconds") or scene.get("duration_seconds") or 0.0
            )
            if end > durations[key] + DURATION_TOLERANCE_SECONDS:
                result.problems.append(
                    f"{scene.get('scene_id')}: Clip endet bei {durations[key]:.1f}s, "
                    f"Szene braucht {end:.1f}s"
                )
                continue
            webm = clip.suffix.lower() == ".webm"
            problems, m = _inspect_scene(clip, scene, Path(tmp), webm, studio)
            result.problems.extend(problems)
            result.measurements.append(m)
            result.checked_scenes += 1

    try:
        (base / "anchor" / "auto_check.json").write_text(
            json.dumps(
                {
                    "passed": result.passed,
                    "problems": result.problems,
                    "measurements": result.measurements,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass
    logger.info("Presenter auto-check for %s: %s", episode_id, result.summary())
    return result
