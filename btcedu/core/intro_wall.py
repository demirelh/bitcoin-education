"""The studio wall in the title sequence shows the episode's opening picture.

The studio shot that ends the title sequence was generated once with the LED
wall as a green screen. ``scripts/build_intro_wall.py`` measured it: the key of
the wall in every frame (presenter, desk and ceiling stay; the take's panel
seams key out with the green), the shot with the green taken out, and where
the wide studio plate lies in each frame. Here the episode's picture is put on
that plate exactly as the opening shot frames it, so it moves with the panels
and the cut into the opening finds the same wall. Its last seconds ease into the
closer framing the opening scene starts on (the opening camera's ``pull``), so
the renderer's dissolve into that scene changes only the presenter's pose. A
stored sequence paired with this rebuild must end the same way.
"""

from __future__ import annotations

import hashlib
import json
import logging
import subprocess
import tempfile
import threading
from pathlib import Path

from PIL import Image, ImageChops, ImageFilter, ImageOps

logger = logging.getLogger(__name__)

#: The studio shot fades in over the end of the 3D title sequence.
CROSSFADE_SECONDS = 0.6
#: Beyond the opening shot's frame the wall continues the picture, mirrored and fading
#: into a blurred, darker copy of it.
MIRROR_PIXELS = 160
SURROUND_BLUR = 40
SURROUND_LEVEL = 0.55
#: Softens the wide plate's seams to the opening layer's look (measured on both).
SEAM_BLUR = 3
SEAM_GAIN = 1.9
#: The wall canvas reaches this far beyond the plate: a second camera sees past its edges.
CANVAS_MARGIN = 800
#: The push into the opening's closer framing, then the hold the dissolve runs over.
PUSH_IN_SECONDS = 1.2
HANDOVER_SECONDS = 0.6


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


def _sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _still(picture: Path, filters: str, target: Path) -> Image.Image:
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(picture)]
        + ["-vf", f"{filters},format=rgb24", "-frames:v", "1", str(target)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0 or not target.is_file():
        raise IntroWallError(f"cannot scale {picture}: {result.stderr[-300:]}")
    with Image.open(target) as image:
        return image.convert("RGB")


def _framed_picture(
    picture: Path, zone, fit_mode: str, focus_point
) -> tuple[Image.Image, int, int]:
    """The picture scaled as the opening shot scales it, uncropped, and where its crop starts."""
    from btcedu.services.studio_compositor import _fit_filters

    with Image.open(picture) as source:
        if source.mode in ("RGBA", "LA", "PA") or "transparency" in source.info:
            if source.convert("RGBA").getchannel("A").getextrema()[0] < 255:
                raise IntroWallError("a transparent opening picture is not put on the wall")
    if fit_mode != "cover":
        raise IntroWallError(f"opening picture fit {fit_mode!r} is not supported on the wall")
    with tempfile.TemporaryDirectory() as tmp:
        shown = _still(
            picture,
            _fit_filters(zone.width, zone.height, fit_mode, focus_point),
            Path(tmp) / "shown.png",
        )
        scaled = _still(
            picture,
            f"scale={zone.width}:{zone.height}:force_original_aspect_ratio=increase",
            Path(tmp) / "scaled.png",
        )
    x = int((scaled.width - zone.width) * focus_point[0])
    y = int((scaled.height - zone.height) * focus_point[1])
    for dx, dy in ((0, 0), (1, 0), (0, 1), (1, 1), (-1, 0), (0, -1)):
        box = (x + dx, y + dy, x + dx + zone.width, y + dy + zone.height)
        if ImageChops.difference(scaled.crop(box), shown).getbbox() is None:
            return scaled, x + dx, y + dy
    raise IntroWallError("cannot place the picture as the opening shot shows it")


def _mirrored(image: Image.Image, margin: int) -> tuple[Image.Image, Image.Image]:
    """``image`` continued by its own reflection, with a mask fading over that margin."""
    w, h = image.size
    out = Image.new("RGB", (w + 2 * margin, h + 2 * margin))
    out.paste(image, (margin, margin))
    out.paste(image.crop((0, 0, margin, h)).transpose(Image.Transpose.FLIP_LEFT_RIGHT), (0, margin))
    out.paste(
        image.crop((w - margin, 0, w, h)).transpose(Image.Transpose.FLIP_LEFT_RIGHT),
        (margin + w, margin),
    )
    out.paste(
        out.crop((0, margin, out.width, 2 * margin)).transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    )
    out.paste(
        out.crop((0, h, out.width, margin + h)).transpose(Image.Transpose.FLIP_TOP_BOTTOM),
        (0, margin + h),
    )

    def ramp(length: int) -> list[int]:
        inner = length - 2 * margin
        return [
            round(255 * min(1.0, (i + 1) / margin, (length - i) / margin)) if inner > 0 else 255
            for i in range(length)
        ]

    across = Image.new("L", (out.width, 1))
    across.putdata(ramp(out.width))
    down = Image.new("L", (1, out.height))
    down.putdata(ramp(out.height))
    mask = ImageChops.darker(
        across.resize(out.size, Image.Resampling.NEAREST),
        down.resize(out.size, Image.Resampling.NEAREST),
    )
    return out, mask


def _wall_canvas(
    data: dict, studio, plate: Path, picture: Path, fit_mode: str, focus_point
) -> Image.Image:
    """The whole wall in plate coordinates shifted by ``CANVAS_MARGIN``, showing the
    picture as the opening does; beyond the plate's wall the blurred picture goes on."""
    zone = studio.display_zone.rect
    scaled, crop_x, crop_y = _framed_picture(picture, zone, fit_mode, focus_point)
    plate_w, plate_h = data["plate_size"]
    size = (plate_w + 2 * CANVAS_MARGIN, plate_h + 2 * CANVAS_MARGIN)
    surround = ImageOps.fit(scaled, size, Image.Resampling.BILINEAR)
    surround = surround.filter(ImageFilter.GaussianBlur(SURROUND_BLUR))
    canvas = surround.point([round(v * SURROUND_LEVEL) for v in range(256)] * 3)
    origin_x, origin_y = data["opening_origin"]
    extended, mask = _mirrored(scaled, MIRROR_PIXELS)
    canvas.paste(
        extended,
        (
            CANVAS_MARGIN + origin_x + zone.x - crop_x - MIRROR_PIXELS,
            CANVAS_MARGIN + origin_y + zone.y - crop_y - MIRROR_PIXELS,
        ),
        mask,
    )
    # The take's own seams key out with the green; the plate's lie over the picture instead.
    canvas = canvas.convert("RGBA")
    canvas.alpha_composite(
        _seam_layer(studio, plate, origin_x, origin_y), (CANVAS_MARGIN, CANVAS_MARGIN)
    )
    return canvas.convert("RGB")


def _on_canvas(coefficients: list[float]) -> tuple[float, ...]:
    """Frame-to-plate coefficients moved onto the canvas, which starts ``CANVAS_MARGIN`` early."""
    a, b, c, d, e, f, g, h = coefficients
    m = CANVAS_MARGIN
    return (a + m * g, b + m * h, c + m, d + m * g, e + m * h, f + m, g, h)


def _seam_layer(studio, plate: Path, origin_x: int, origin_y: int) -> Image.Image:
    """The panel seams over the whole wall, drawn as softly as the opening shot draws them.

    The wide plate has sharp two-pixel seams, the opening shot's layer soft ones at
    the same places; the opening's own layer is used where it reaches, so the seams
    do not change at the cut.
    """
    with Image.open(plate) as source:
        layer = source.convert("RGBA")
    alpha = layer.getchannel("A")
    solid = alpha.point(lambda v: 255 if v >= 200 else 0)
    lines = Image.composite(Image.new("L", alpha.size, 7), alpha, solid)
    soft = lines.point(lambda v: max(0, v - 7)).filter(ImageFilter.GaussianBlur(SEAM_BLUR))
    soft = soft.point(lambda v: min(255, round(v * SEAM_GAIN) + 7))
    # Only the wall: the plate's desk and floor must never show where the take keys green.
    layer.putalpha(Image.composite(Image.new("L", alpha.size, 0), soft, solid))
    with Image.open(studio.asset_path(studio.shadow_layer)) as source:
        opening = source.convert("RGBA")
    wall_only = opening.getchannel("A").point(lambda v: 255 if v < 200 else 0)
    layer.paste(opening, (origin_x, origin_y), wall_only)
    return layer


def _push_in(studio, size: tuple[int, int], frames: int, fps: int) -> dict[int, tuple]:
    """Source windows of the shot's last frames, easing into the framing the opening opens on."""
    from btcedu.core.scene_planner import TEMPLATE_OPENING
    from btcedu.services.studio_compositor import _ease

    camera = studio.cameras.get(TEMPLATE_OPENING)
    if camera is None or camera.pull <= 0:
        return {}
    ramp = round(PUSH_IN_SECONDS * fps)
    first = max(0, frames - ramp - round(HANDOVER_SECONDS * fps))
    full = (0.0, 0.0, float(size[0]), float(size[1]))
    target = camera.window(1 + camera.pull)
    return {
        n: tuple(
            a + (b - a) * _ease((n - first + 1) / ramp) for a, b in zip(full, target, strict=True)
        )
        for n in range(first, frames)
    }


def _opening_plate(studio) -> Path:
    from btcedu.core.scene_planner import TEMPLATE_OPENING

    move = studio.moves.get(TEMPLATE_OPENING)
    if move is None or move.world is None:
        raise IntroWallError("the studio has no wide plate for the opening")
    return studio.asset_path(move.world)


def _check_measurement(data: dict, studio, files: dict[str, Path]) -> None:
    """Refuse a measurement taken of another studio or another studio shot."""
    zone = studio.display_zone.rect
    if (
        data.get("schema") != 2
        or data.get("shadow_layer_sha256") != _sha256(studio.asset_path(studio.shadow_layer))
        or data.get("plate_sha256") != _sha256(_opening_plate(studio))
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
    picture: Path,
    output: Path,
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
    data = json.loads(Path(meta).read_text(encoding="utf-8"))
    _check_measurement(
        data, studio, {"sequence": sequence, "base": base, "shot": shot, "mask": mask}
    )
    width, height, fps = int(data["width"]), int(data["height"]), int(data["fps"])
    placements = data["perspective"]
    total_frames = int(data["frames"])
    if len(placements) != total_frames:
        raise IntroWallError("the measurement has no placement for every frame")
    canvas = _wall_canvas(data, studio, _opening_plate(studio), picture, fit_mode, focus_point)
    size = (width, height)
    closing = _push_in(studio, size, total_frames, fps)

    offset = round(_duration(base) - CROSSFADE_SECONDS, 3)
    graph = (
        f"[0:v]fps={fps},format=yuv420p,settb=AVTB[a];"
        f"[1:v]format=yuv420p,settb=AVTB[b];"
        f"[a][b]xfade=transition=fade:duration={CROSSFADE_SECONDS}:offset={offset}[v]"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    partial = output.with_name(output.stem + ".part.mp4")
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
            for index, coefficients in enumerate(placements):
                fore = shot_in.stdout.read(width * height * 3)
                key = mask_in.stdout.read(width * height)
                if len(fore) < width * height * 3 or len(key) < width * height:
                    break
                wall_key = Image.frombuffer("L", size, key, "raw", "L", 0, 1)
                shown = canvas.transform(
                    size,
                    Image.Transform.PERSPECTIVE,
                    _on_canvas(coefficients),
                    Image.Resampling.BILINEAR,
                )
                # The shot already carries everything but the wall, weighted by 1 - key.
                frame = ImageChops.add(
                    Image.frombuffer("RGB", size, fore, "raw", "RGB", 0, 1),
                    ImageChops.multiply(shown, Image.merge("RGB", (wall_key,) * 3)),
                )
                if index in closing:
                    frame = frame.transform(
                        size, Image.Transform.EXTENT, closing[index], Image.Resampling.BICUBIC
                    )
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
    logger.info("Title sequence wall shows %s", Path(picture).name)
    return output
