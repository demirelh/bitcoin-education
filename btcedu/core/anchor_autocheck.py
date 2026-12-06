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

from PIL import Image, ImageChops, ImageStat

from btcedu.config import Settings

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


def _inspect_scene(clip: Path, scene: dict, workdir: Path, webm: bool) -> tuple[list[str], dict]:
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
    if volume is None or volume < MIN_MEAN_VOLUME_DB:
        problems.append(f"{sid}: kein Ton ({volume} dB)")
    return problems, m


def check_presenter_clips(settings: Settings, episode_id: str) -> AutoCheckResult:
    """Inspect every presenter scene of the episode's anchor manifest."""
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
            problems, m = _inspect_scene(clip, scene, Path(tmp), webm)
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
