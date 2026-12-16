"""The studio wall in the title sequence switches to the episode's opening picture.

The studio shot that ends the title sequence was generated once and finishes on
a held frame of the opening shot. ``scripts/build_intro_wall.py`` measured that
hold: how the shot lies on the opening shot, and which pixels of every held frame
are visible wall rather than presenter, desk or seam. Here the wall dissolves to
the opening shot's own wall with the episode's picture, so the cut into the
opening finds the same wall.
"""

from __future__ import annotations

import hashlib
import json
import logging
import subprocess
import tempfile
import threading
from pathlib import Path

from PIL import Image

logger = logging.getLogger(__name__)

#: The studio shot fades in over the end of the 3D title sequence.
CROSSFADE_SECONDS = 0.6
#: The wall changes picture over this long once the camera has come to rest.
DISSOLVE_SECONDS = 0.6


class IntroWallError(RuntimeError):
    """The sequence could not be built; the caller keeps the stored one."""


def _decoder(path: Path, pix_fmt: str) -> subprocess.Popen:
    return subprocess.Popen(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-f", "rawvideo"]
        + ["-pix_fmt", pix_fmt, "-"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )


def _duration(path: Path) -> float:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0"]
            + [str(path)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        return float(out.stdout.strip())
    except (ValueError, subprocess.TimeoutExpired) as exc:
        raise IntroWallError(f"cannot read the length of {path}") from exc


def _moves_more_than(coeffs: list[float], width: int, height: int, pixels: float) -> bool:
    """Whether the registration shifts any frame corner by more than ``pixels``."""
    a, b, c, d, e, f, g, h = coeffs
    for x, y in ((0, 0), (width, 0), (0, height), (width, height)):
        den = g * x + h * y + 1
        dx, dy = (a * x + b * y + c) / den - x, (d * x + e * y + f) / den - y
        if abs(dx) > pixels or abs(dy) > pixels:
            return True
    return False


def _sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _opening_wall(studio, plate: Path, picture: Path, fit_mode: str, focus_point) -> Image.Image:
    """The opening shot without its presenter, built with the compositor's own filters."""
    from btcedu.services.studio_compositor import _fit_filters

    zone = studio.display_zone.rect
    fit = _fit_filters(zone.width, zone.height, fit_mode, focus_point)
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "wall.png"
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-y"]
            + ["-i", str(plate), "-i", str(picture)]
            + ["-i", str(studio.asset_path(studio.shadow_layer))]
            + [
                "-filter_complex",
                f"[0:v]scale={studio.width}:{studio.height},setsar=1,format=rgba[bg];"
                f"[1:v]{fit},setsar=1,format=rgba[disp];"
                f"[bg][disp]overlay={zone.x}:{zone.y}:format=auto[wall];"
                f"[2:v]scale={studio.width}:{studio.height},setsar=1,format=rgba[set];"
                f"[wall][set]overlay=0:0:format=auto,format=rgb24[v]",
            ]
            + ["-map", "[v]", "-frames:v", "1", str(target)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0 or not target.is_file():
            raise IntroWallError(f"opening wall failed: {result.stderr[-400:]}")
        with Image.open(target) as image:
            return image.convert("RGB")


def _check_measurement(data: dict, studio, files: dict[str, Path]) -> None:
    """Refuse a measurement taken of another studio or another studio shot."""
    zone = studio.display_zone.rect
    if (
        data.get("shadow_layer_sha256") != _sha256(studio.asset_path(studio.shadow_layer))
        or data.get("display_zone") != [zone.x, zone.y, zone.width, zone.height]
        or (int(data["width"]), int(data["height"])) != (studio.width, studio.height)
    ):
        raise IntroWallError("the studio changed since the shot was measured")
    recorded = data.get("sha256") or {}
    changed = [name for name, path in files.items() if recorded.get(name) != _sha256(path)]
    if changed:
        raise IntroWallError(f"not the measured files: {', '.join(changed)}")


def build_intro_with_wall(
    *,
    sequence: Path,
    base: Path,
    shot: Path,
    mask: Path,
    meta: Path,
    studio,
    plate: Path,
    picture: Path,
    output: Path,
    notice_text: str,
    font: str,
    fit_mode: str = "cover",
    focus_point: tuple[float, float] = (0.5, 0.5),
    crf: int = 16,
    preset: str = "veryfast",
    timeout_seconds: int = 1200,
) -> Path:
    """Write the title sequence with ``picture`` on the studio wall to ``output``.

    ``sequence`` is the stored title sequence the measurement belongs to; it is
    only compared, so a replaced sequence is never paired with an old measurement.
    """
    from btcedu.services.ffmpeg_service import (
        OverlaySpec,
        _build_drawtext_filter,
        find_font_path,
    )

    data = json.loads(Path(meta).read_text(encoding="utf-8"))
    _check_measurement(
        data, studio, {"sequence": sequence, "base": base, "shot": shot, "mask": mask}
    )
    width, height, fps = int(data["width"]), int(data["height"]), int(data["fps"])
    total_frames, hold = int(data["frames"]), int(data["hold_from_frame"])
    wall = _opening_wall(studio, plate, picture, fit_mode, focus_point)
    if _moves_more_than(data["registration"], width, height, 0.5):
        wall = wall.transform(
            (width, height),
            Image.Transform.PERSPECTIVE,
            data["registration"],
            Image.Resampling.BILINEAR,
        )

    base_seconds = _duration(base)
    offset = round(base_seconds - CROSSFADE_SECONDS, 3)
    total = round(offset + total_frames / fps, 3)
    notice = _build_drawtext_filter(
        OverlaySpec(
            text=notice_text,
            overlay_type="ai_notice",
            fontsize=28,
            fontcolor="white",
            font=font,
            position="top_left_label",
            start=round(base_seconds, 3),
            end=total,
            boxcolor="black@0.45",
            boxborderw=8,
        ),
        find_font_path(font),
    )
    graph = (
        f"[0:v]fps={fps},format=yuv420p,settb=AVTB[a];"
        f"[1:v]format=yuv420p,settb=AVTB[b];"
        f"[a][b]xfade=transition=fade:duration={CROSSFADE_SECONDS}:offset={offset},"
        f"{notice}[v]"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    partial = output.with_name(output.stem + ".part.mp4")
    size = (width, height)
    dissolve = max(1, round(DISSOLVE_SECONDS * fps))
    processes: list[subprocess.Popen] = []
    expired = threading.Event()

    def stop_all() -> None:
        expired.set()
        for proc in processes:
            if proc.poll() is None:
                proc.kill()

    written, returncode = 0, None
    watchdog = threading.Timer(timeout_seconds, stop_all)
    with tempfile.TemporaryFile() as encode_log:
        try:
            encoder = subprocess.Popen(
                ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(base)]
                + ["-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}"]
                + ["-r", str(fps), "-i", "-", "-filter_complex", graph, "-map", "[v]", "-an"]
                + ["-c:v", "libx264", "-preset", preset, "-crf", str(crf)]
                + ["-pix_fmt", "yuv420p", "-movflags", "+faststart", str(partial)],
                stdin=subprocess.PIPE,
                stderr=encode_log,
            )
            processes.append(encoder)
            shot_in = _decoder(shot, "rgb24")
            processes.append(shot_in)
            mask_in = _decoder(mask, "gray")
            processes.append(mask_in)
            watchdog.start()
            for n in range(total_frames):
                buffer = shot_in.stdout.read(width * height * 3)
                if len(buffer) < width * height * 3:
                    break
                frame = Image.frombuffer("RGB", size, buffer, "raw", "RGB", 0, 1)
                if n >= hold:
                    weight = mask_in.stdout.read(width * height)
                    if len(weight) < width * height:
                        break
                    visible = Image.frombuffer("L", size, weight, "raw", "L", 0, 1)
                    share = min(1.0, (n - hold + 1) / dissolve)
                    if share < 1.0:
                        visible = visible.point([round(v * share) for v in range(256)])
                    frame = Image.composite(wall, frame, visible)
                encoder.stdin.write(frame.tobytes())
                written += 1
            encoder.stdin.close()
            returncode = encoder.wait()
        except (BrokenPipeError, OSError) as exc:
            if not expired.is_set():
                raise IntroWallError(f"encoder stopped: {exc}") from exc
        finally:
            watchdog.cancel()
            for proc in processes:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
            if returncode != 0 or written != total_frames or expired.is_set():
                partial.unlink(missing_ok=True)
        if expired.is_set():
            raise IntroWallError(f"timed out after {timeout_seconds}s")
        if written != total_frames:
            raise IntroWallError(f"only {written} of {total_frames} studio frames could be read")
        if returncode != 0:
            encode_log.seek(0)
            detail = encode_log.read().decode("utf-8", "replace")[-600:]
            raise IntroWallError(f"encode failed (exit {returncode}): {detail}")
    partial.replace(output)
    logger.info("Title sequence wall switches to %s", Path(picture).name)
    return output
