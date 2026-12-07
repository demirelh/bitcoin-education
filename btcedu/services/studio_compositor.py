"""Composite one presenter scene into the ALMANYA24 studio.

This module does exactly one thing and does it without touching the database,
the pipeline or the episode: given a studio description, an avatar clip, a piece
of topic media and a narration file, it produces one finished shot. That
isolation is the point -- compositing is the step most likely to be wrong in a
way only a human eye catches, so it has to be runnable and testable on its own.

Three rules are non-negotiable and are enforced here rather than trusted.

The presenter clip must really carry an alpha channel when the studio is in
alpha mode. An opaque file silently treated as transparent produces a black
rectangle standing in the studio, and it produces it for the whole bulletin.

The avatar's own audio never reaches the output. HeyGen returns the audio it was
given, re-encoded; using it would replace the levelled ElevenLabs take with a
generation-loss copy and, worse, could end up mixed alongside it. Only the
original TTS file is mapped.

The output lasts exactly as long as the narration. The picture is padded to fit
the audio -- never the other way round -- because a shot that is cut to the
video's length cuts off the end of a sentence.
"""

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageFilter, ImageOps

from btcedu.core.studio_manifest import (
    ALPHA_MODE_OPAQUE,
    ALPHA_MODE_WEBM,
    ASSET_KIND_IMAGE,
    ASSET_KIND_VIDEO,
    FIT_CONTAIN,
    FIT_COVER,
    Camera,
    CameraMove,
    Rect,
    StudioManifest,
)

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 900
# The encoder rounds the last frame; anything larger than this is a real
# mismatch between narration and picture.
DURATION_TOLERANCE_SECONDS = 0.35

_ALPHA_PIX_FMT = re.compile(
    r"^(yuva\d|gbrap|ya\d|pal8$)|^(argb|abgr|rgba|bgra)|(rgba|bgra)(64(le|be))?$"
)


class StudioCompositeError(RuntimeError):
    """Compositing refused or failed. Never downgraded to a warning."""


@dataclass(frozen=True)
class DisplayMedia:
    """The editorial medium shown in the studio monitor.

    It is always a file the pipeline already produced for this chapter. The
    reporter's blocks show the very same file full-frame; nothing is generated
    a second time for the studio.
    """

    path: str
    kind: str = ASSET_KIND_IMAGE
    fit_mode: str = FIT_COVER
    focus_point: tuple[float, float] = (0.5, 0.5)
    is_fallback: bool = False


@dataclass(frozen=True)
class StudioCompositeRequest:
    """Everything one composited shot needs."""

    manifest: StudioManifest
    audio_path: str
    output_path: str
    scene_id: str = ""
    avatar_clip: str | None = None
    display_media: DisplayMedia | None = None
    background_override: str | None = None
    duration_seconds: float | None = None
    template_id: str = ""
    #: The scene's window in a presenter clip shared by the whole bulletin;
    #: a duration of 0 plays the clip from its start.
    avatar_offset_seconds: float = 0.0
    avatar_duration_seconds: float = 0.0
    #: Cut from the template's camera to *cut_camera_id* this many seconds in;
    #: 0 keeps one camera for the whole shot.
    camera_cut_seconds: float = 0.0
    cut_camera_id: str = ""


@dataclass
class StudioCompositeResult:
    """What was produced, and which optional paths were actually taken."""

    output_path: str
    duration_seconds: float
    size_bytes: int
    width: int
    height: int
    fps: int
    alpha_mode: str
    used_perspective: bool = False
    used_fallback_media: bool = False
    used_camera_move: bool = False
    ffmpeg_command: list[str] = field(default_factory=list)
    dry_run: bool = False


def _run(cmd: list[str], timeout: int) -> tuple[int, str]:
    """Run a command as an argument list. Never through a shell."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return result.returncode, result.stderr
    except subprocess.TimeoutExpired:
        return -1, f"timed out after {timeout}s"
    except FileNotFoundError:
        return -1, f"{cmd[0]} not found in PATH"


def _ffprobe_streams(path: str) -> list[dict]:
    if not Path(path).exists():
        raise StudioCompositeError(f"Media file not found: {path}")
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        str(path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        raise StudioCompositeError(f"ffprobe could not read {path}: {exc}") from exc
    if result.returncode != 0:
        raise StudioCompositeError(f"ffprobe failed on {path}: {result.stderr.strip()}")
    try:
        return json.loads(result.stdout).get("streams", [])
    except json.JSONDecodeError as exc:
        raise StudioCompositeError(f"ffprobe returned unreadable JSON for {path}") from exc


def _pix_fmt_has_alpha(pix_fmt: str) -> bool:
    return bool(_ALPHA_PIX_FMT.search((pix_fmt or "").strip().lower()))


def probe_has_alpha(path: str) -> bool:
    """Does this file's first video stream actually carry transparency?

    Asked of the file, not of its extension. A ``.webm`` encoded as ``yuv420p``
    is opaque, and the pipeline has no way to notice that later.

    WebM carries VP8/VP9 transparency out of band: the pixel format stays
    ``yuv420p`` and the alpha plane travels in Matroska block additions, flagged
    by an ``alpha_mode`` tag. A pixel-format check alone would therefore call
    every real HeyGen delivery opaque and refuse it.
    """
    for stream in _ffprobe_streams(path):
        if stream.get("codec_type") != "video":
            continue
        if _pix_fmt_has_alpha(str(stream.get("pix_fmt") or "")):
            return True
        tags = {str(k).lower(): str(v) for k, v in (stream.get("tags") or {}).items()}
        return tags.get("alpha_mode") in ("1", "true")
    raise StudioCompositeError(f"No video stream in {path}")


def probe_duration(path: str) -> float:
    """Duration of a media file in seconds."""
    if not Path(path).exists():
        raise StudioCompositeError(f"Media file not found: {path}")
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        raise StudioCompositeError(f"ffprobe could not read {path}: {exc}") from exc
    try:
        return float((result.stdout or "").strip())
    except ValueError as exc:
        raise StudioCompositeError(f"Could not determine duration of {path}") from exc


@lru_cache(maxsize=1)
def has_perspective_filter() -> bool:
    """Is the local ffmpeg able to project the monitor into a tilted wall?

    Cached because it costs a subprocess and cannot change while we run. When it
    is missing the monitor is filled as a plain rectangle instead; that is a
    cosmetic downgrade, not a reason to refuse a bulletin.
    """
    if shutil.which("ffmpeg") is None:
        return False
    returncode, _ = (0, "")
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        returncode = result.returncode
        text = result.stdout or ""
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False
    if returncode != 0:
        return False
    return any(line.split()[1:2] == ["perspective"] for line in text.splitlines() if line.strip())


def _num(value: float) -> str:
    """Render a number for a filter string, refusing anything that is not one.

    Filter graphs are strings, which makes them the one place a manifest value
    could turn into a second filter. Every number that reaches a graph goes
    through here, and nothing else ever does.
    """
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        raise StudioCompositeError(f"Refusing non-finite number in filter graph: {value!r}")
    return f"{number:.6f}".rstrip("0").rstrip(".") or "0"


def _fit_filters(
    width: int,
    height: int,
    fit_mode: str,
    focus_point: tuple[float, float],
) -> str:
    """Scale a picture into a box, either filling it or fitting inside it."""
    w, h = _num(width), _num(height)
    if fit_mode == FIT_CONTAIN:
        return (
            f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black"
        )
    if fit_mode != FIT_COVER:
        raise StudioCompositeError(f"Unsupported fit mode: {fit_mode!r}")
    fx, fy = _num(focus_point[0]), _num(focus_point[1])
    # The focus point decides which part survives the crop, so a face on the
    # left of a 16:9 photo is not cropped out of a 4:3 monitor.
    return (
        f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}:(iw-ow)*{fx}:(ih-oh)*{fy}"
    )


def _camera_corners(camera: Camera, fps: int, duration: float, frame: str) -> list[tuple[str, str]]:
    """Source corners of *camera* at output frame *frame*, pushing in over *duration*."""
    crop = camera.crop
    last_frame = _num(max(int(duration * fps) - 1, 1))
    size = f"(1/(1+{_num(camera.push)}*min(1,({frame})/{last_frame})))"
    cx, cy = _num(crop.x + crop.width / 2), _num(crop.y + crop.height / 2)
    half_w, half_h = _num(crop.width / 2), _num(crop.height / 2)
    left, right = f"{cx}-{half_w}*{size}", f"{cx}+{half_w}*{size}"
    top, bottom = f"{cy}-{half_h}*{size}", f"{cy}+{half_h}*{size}"
    return [(left, top), (right, top), (left, bottom), (right, bottom)]


def _camera_filter(
    camera: Camera,
    width: int,
    height: int,
    fps: int,
    duration: float,
    perspective_available: bool,
    *,
    cut_camera: Camera | None = None,
    cut_seconds: float = 0.0,
) -> str:
    """Frame the shot through a virtual camera, optionally pushing in slowly.

    The push samples sub-pixel through ``perspective`` like the Ken Burns move;
    a crop stepping whole pixels would visibly judder. With a *cut_camera* the
    same filter switches to the second framing at *cut_seconds*: one pass, no
    frames held back, so a long take costs no more memory than a single camera.
    """
    crop = camera.crop
    cutting = cut_camera is not None and perspective_available and 0 < cut_seconds < duration
    if not cutting and (camera.push <= 0 or not perspective_available):
        return (
            f"crop={_num(crop.width)}:{_num(crop.height)}:{_num(crop.x)}:{_num(crop.y)},"
            f"scale={_num(width)}:{_num(height)}:flags=lanczos,setsar=1"
        )
    corners = _camera_corners(camera, fps, cut_seconds if cutting else duration, "on")
    if cutting:
        cut_frame = _num(int(round(cut_seconds * fps)))
        second = _camera_corners(cut_camera, fps, duration - cut_seconds, f"on-{cut_frame}")
        corners = [
            (f"if(lt(on,{cut_frame}),{ax},{bx})", f"if(lt(on,{cut_frame}),{ay},{by})")
            for (ax, ay), (bx, by) in zip(corners, second, strict=True)
        ]
    points = ":".join(f"x{i}='{x}':y{i}='{y}'" for i, (x, y) in enumerate(corners))
    return f"perspective={points}:interpolation=linear:sense=source:eval=frame,setsar=1"


def _avatar_input_args(path: str, offset: float = 0.0, length: float = 0.0) -> list[str]:
    window: list[str] = []
    if length > 0:
        window = ["-ss", _num(max(0.0, offset)), "-t", _num(length)]
    # ffmpeg's native VP9 decoder drops the alpha plane; only libvpx keeps it.
    if Path(path).suffix.lower() == ".webm":
        return [*window, "-c:v", "libvpx-vp9", "-i", path]
    return [*window, "-i", path]


def _corner_bbox(corners: tuple[tuple[int, int], ...]) -> Rect:
    xs = [point[0] for point in corners]
    ys = [point[1] for point in corners]
    return Rect(min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))


def _input_args(path: str, kind: str, fps: int, duration: float) -> list[str]:
    """Read a still as a clip of the required length, a video as itself."""
    if kind == ASSET_KIND_IMAGE:
        return ["-loop", "1", "-framerate", str(fps), "-t", _num(duration), "-i", str(path)]
    return ["-stream_loop", "-1", "-i", str(path)]


def _resolve_background(request: StudioCompositeRequest) -> tuple[str, str]:
    manifest = request.manifest
    if request.background_override:
        override = Path(request.background_override)
        kind = (
            ASSET_KIND_VIDEO
            if override.suffix.lower() in {".mp4", ".webm", ".mov"}
            else (ASSET_KIND_IMAGE)
        )
        return str(override), kind
    return str(manifest.asset_path(manifest.background)), manifest.background.kind


def build_composite_command(
    request: StudioCompositeRequest,
    duration: float,
    *,
    perspective_available: bool,
) -> tuple[list[str], bool]:
    """Build the ffmpeg invocation. Pure, so the graph itself can be tested."""
    manifest = request.manifest
    width, height, fps = manifest.width, manifest.height, manifest.fps

    args: list[str] = ["ffmpeg", "-y", "-nostdin"]
    filters: list[str] = []
    index = 0

    pad = _num(max(0.0, duration))
    # An opaque clip already is the studio camera: it is the bottom layer and
    # the wall is drawn over it, inside the zone the presenter never enters.
    opaque_presenter = bool(request.avatar_clip) and manifest.alpha_mode == ALPHA_MODE_OPAQUE
    if opaque_presenter:
        args += ["-i", str(request.avatar_clip)]
        filters.append(
            f"[{index}:v]scale={_num(width)}:{_num(height)},setsar=1,"
            f"fps={_num(fps)},format=rgba,tpad=stop_mode=clone:stop_duration={pad}[bg]"
        )
    else:
        background_path, background_kind = _resolve_background(request)
        args += _input_args(background_path, background_kind, fps, duration)
        filters.append(
            f"[{index}:v]scale={_num(width)}:{_num(height)},setsar=1,"
            f"fps={_num(fps)},format=rgba[bg]"
        )
    index += 1
    current = "bg"
    used_perspective = False

    camera = manifest.cameras.get(request.template_id) if request.template_id else None
    if request.display_media is not None and (camera is None or camera.display):
        zone = manifest.display_zone
        args += _input_args(request.display_media.path, request.display_media.kind, fps, duration)
        media_index = index
        index += 1

        fit = _fit_filters(
            zone.rect.width,
            zone.rect.height,
            request.display_media.fit_mode,
            request.display_media.focus_point,
        )
        if zone.corners and perspective_available:
            used_perspective = True
            top_left, top_right, bottom_right, bottom_left = zone.corners
            # The manifest goes round the quad; ffmpeg reads it row by row.
            ordered = (top_left, top_right, bottom_left, bottom_right)
            points = ":".join(_num(v) for point in ordered for v in point)
            bbox = _corner_bbox(zone.corners)
            # The monitor picture is stretched across the whole canvas and then
            # projected onto the wall's four corners; the projection undoes the
            # stretch. Cropping back to the quad's bounding box keeps whatever
            # the projection leaves at the edges out of the rest of the frame.
            filters.append(
                f"[{media_index}:v]{fit},scale={_num(width)}:{_num(height)},"
                f"setsar=1,fps={_num(fps)},format=rgba,"
                f"perspective={points}:sense=destination,"
                f"crop={_num(bbox.width)}:{_num(bbox.height)}:"
                f"{_num(bbox.x)}:{_num(bbox.y)}[disp]"
            )
            overlay_x, overlay_y = _num(bbox.x), _num(bbox.y)
        else:
            filters.append(f"[{media_index}:v]{fit},setsar=1,fps={_num(fps)},format=rgba[disp]")
            overlay_x, overlay_y = _num(zone.rect.x), _num(zone.rect.y)

        filters.append(f"[{current}][disp]overlay={overlay_x}:{overlay_y}:format=auto[withdisp]")
        current = "withdisp"

    if manifest.shadow_layer is not None and request.avatar_clip and not opaque_presenter:
        args += _input_args(
            str(manifest.asset_path(manifest.shadow_layer)),
            manifest.shadow_layer.kind,
            fps,
            duration,
        )
        shadow_index = index
        index += 1
        filters.append(
            f"[{shadow_index}:v]scale={_num(width)}:{_num(height)},setsar=1,"
            f"fps={_num(fps)},format=rgba[shadow]"
        )
        filters.append(f"[{current}][shadow]overlay=0:0:format=auto[withshadow]")
        current = "withshadow"

    if request.avatar_clip and not opaque_presenter:
        args += _avatar_input_args(
            str(request.avatar_clip),
            request.avatar_offset_seconds,
            request.avatar_duration_seconds,
        )
        avatar_index = index
        index += 1
        presenter = manifest.presenter
        # If the clip is shorter than the narration the last frame is held.
        # Letting the presenter vanish mid-sentence would be worse than a
        # motionless second.
        filters.append(
            f"[{avatar_index}:v]scale=iw*{_num(presenter.scale)}:ih*{_num(presenter.scale)},"
            f"setsar=1,fps={_num(fps)},format=rgba,"
            f"tpad=stop_mode=clone:stop_duration={pad}[avatar]"
        )
        filters.append(
            f"[{current}][avatar]"
            f"overlay={_num(presenter.anchor_x)}-w/2:{_num(presenter.anchor_y)}-h:"
            f"format=auto:shortest=0[withavatar]"
        )
        current = "withavatar"

    if manifest.foreground_layer is not None:
        args += _input_args(
            str(manifest.asset_path(manifest.foreground_layer)),
            manifest.foreground_layer.kind,
            fps,
            duration,
        )
        foreground_index = index
        index += 1
        filters.append(
            f"[{foreground_index}:v]scale={_num(width)}:{_num(height)},setsar=1,"
            f"fps={_num(fps)},format=rgba[fg]"
        )
        filters.append(f"[{current}][fg]overlay=0:0:format=auto[withfg]")
        current = "withfg"

    cut_camera = manifest.cameras.get(request.cut_camera_id) if request.cut_camera_id else None
    if camera is not None:
        # A second camera on the same take cuts in at a pause, like a director
        # cutting from the wide to the close shot of one presenter.
        framing = _camera_filter(
            camera,
            width,
            height,
            fps,
            duration,
            perspective_available,
            cut_camera=cut_camera,
            cut_seconds=float(request.camera_cut_seconds or 0.0),
        )
        filters.append(f"[{current}]{framing}[cam]")
        current = "cam"

    filters.append(f"[{current}]format=yuv420p[vout]")

    args += ["-i", str(request.audio_path)]
    audio_index = index

    args += [
        "-filter_complex",
        ";".join(filters),
        "-map",
        "[vout]",
        # Only the narration is mapped. The avatar's own track is never even
        # offered to the muxer, so a second audio stream cannot appear.
        "-map",
        f"{audio_index}:a:0",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(fps),
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ac",
        "2",
        "-ar",
        "44100",
        "-t",
        _num(duration),
        str(request.output_path),
    ]
    return args, used_perspective


def camera_move_for(request: StudioCompositeRequest) -> CameraMove | None:
    """The camera move this scene opens with, if the studio defines one for it."""
    manifest = request.manifest
    move = manifest.moves.get(request.template_id) if request.template_id else None
    if move is None or not request.avatar_clip or manifest.alpha_mode != ALPHA_MODE_WEBM:
        return None
    # A moving medium cannot be frozen into the wall; such scenes keep the plain shot.
    if request.display_media is not None and request.display_media.kind != ASSET_KIND_IMAGE:
        return None
    return move


def build_move_encode_command(request: StudioCompositeRequest, duration: float) -> list[str]:
    """Encoder for frames rendered in Python, muxed with the narration only."""
    manifest = request.manifest
    return [
        "ffmpeg",
        "-y",
        "-nostdin",
        "-v",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{manifest.width}x{manifest.height}",
        "-r",
        str(manifest.fps),
        "-i",
        "-",
        "-i",
        str(request.audio_path),
        "-map",
        "0:v",
        "-map",
        "1:a:0",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(manifest.fps),
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ac",
        "2",
        "-ar",
        "44100",
        "-t",
        _num(duration),
        str(request.output_path),
    ]


def _ease(u: float) -> float:
    u = min(max(u, 0.0), 1.0)
    return u * u * (3 - 2 * u)


def _move_world(request: StudioCompositeRequest, move: CameraMove) -> Image.Image:
    """The whole studio with the topic medium behind the cut-out wall."""
    manifest = request.manifest
    with Image.open(manifest.asset_path(move.world)) as source:
        world = source.convert("RGBA")
    base = Image.new("RGBA", world.size, (8, 14, 24, 255))
    media = request.display_media
    if media is not None:
        wall = move.wall
        with Image.open(media.path) as source:
            topic = source.convert("RGB")
        size = (wall.width, wall.height)
        if media.fit_mode == FIT_CONTAIN:
            fitted = ImageOps.pad(topic, size, Image.Resampling.LANCZOS, color=(8, 14, 24))
        else:
            fitted = ImageOps.fit(
                topic, size, Image.Resampling.LANCZOS, centering=media.focus_point
            )
        base.paste(fitted, (wall.x, wall.y))
    base.alpha_composite(world)
    return base.convert("RGB")


def _move_foreground(request: StudioCompositeRequest, move: CameraMove, size) -> Image.Image | None:
    """The desk layer placed where the medium shot sits in the world, or None."""
    manifest = request.manifest
    if manifest.foreground_layer is None or manifest.foreground_layer.kind != ASSET_KIND_IMAGE:
        return None
    with Image.open(manifest.asset_path(manifest.foreground_layer)) as source:
        layer = source.convert("RGBA").resize(
            (move.end.width, move.end.height), Image.Resampling.LANCZOS
        )
    placed = Image.new("RGBA", size, (0, 0, 0, 0))
    placed.paste(layer, (move.end.x, move.end.y))
    return placed


def _presenter_decoder(
    clip: str, scale: float, fps: int, offset: float = 0.0, length: float = 0.0
) -> tuple[list[str], tuple[int, int]]:
    streams = [s for s in _ffprobe_streams(clip) if s.get("codec_type") == "video"]
    if not streams:
        raise StudioCompositeError(f"No video stream in {clip}")
    width = max(2, round(int(streams[0].get("width") or 0) * scale / 2) * 2)
    height = max(2, round(int(streams[0].get("height") or 0) * scale / 2) * 2)
    cmd = ["ffmpeg", "-nostdin", "-v", "error", *_avatar_input_args(clip, offset, length)]
    cmd += ["-vf", f"fps={_num(fps)},scale={width}:{height}:flags=bicubic"]
    cmd += ["-f", "rawvideo", "-pix_fmt", "rgba", "-"]
    return cmd, (width, height)


def _render_camera_move(
    request: StudioCompositeRequest,
    move: CameraMove,
    duration: float,
    timeout_seconds: int,
) -> None:
    """Fly from the wide studio onto the medium shot, then hold it.

    Rendered frame by frame because the presenter grows faster than the wall
    behind her (parallax) and the wall drifts out of focus; an ffmpeg graph of
    per-frame perspective filters needs minutes and gigabytes on the Pi. The
    camera samples sub-pixel, and once it has arrived the background is reused.
    """
    manifest = request.manifest
    width, height, fps = manifest.width, manifest.height, manifest.fps
    presenter = manifest.presenter
    end = move.end
    anchor_x = end.x + presenter.anchor_x * end.width / width
    anchor_y = end.y + presenter.anchor_y * end.height / height
    world = _move_world(request, move)
    foreground_world = _move_foreground(request, move, world.size)
    decode_cmd, (clip_w, clip_h) = _presenter_decoder(
        str(request.avatar_clip),
        presenter.scale,
        fps,
        request.avatar_offset_seconds,
        request.avatar_duration_seconds,
    )
    frame_bytes = clip_w * clip_h * 4
    total = max(1, round(duration * fps))
    move_frames = max(1.0, move.seconds * fps)
    deadline = time.monotonic() + timeout_seconds

    def camera(u: float) -> tuple[float, float, float, float]:
        x = move.start.x + (end.x - move.start.x) * u
        y = move.start.y + (end.y - move.start.y) * u
        w = move.start.width + (end.width - move.start.width) * u
        h = move.start.height + (end.height - move.start.height) * u
        return x, y, w, h

    def background(u: float) -> Image.Image:
        x, y, w, h = camera(u)
        frame = world.transform(
            (width, height),
            Image.Transform.EXTENT,
            (x, y, x + w, y + h),
            Image.Resampling.BILINEAR,
        )
        if move.focus_blur * u > 0.2:
            frame = frame.filter(ImageFilter.GaussianBlur(move.focus_blur * u))
        return frame

    def foreground(u: float) -> Image.Image | None:
        if foreground_world is None:
            return None
        x, y, w, h = camera(u)
        return foreground_world.transform(
            (width, height), Image.Transform.EXTENT, (x, y, x + w, y + h), Image.Resampling.BILINEAR
        )

    with tempfile.TemporaryFile() as encode_log, tempfile.TemporaryFile() as decode_log:
        decoder = subprocess.Popen(decode_cmd, stdout=subprocess.PIPE, stderr=decode_log)
        encoder = subprocess.Popen(
            build_move_encode_command(request, duration),
            stdin=subprocess.PIPE,
            stderr=encode_log,
        )
        try:
            held_background = None
            held_foreground = None
            pres = None
            for n in range(total):
                if time.monotonic() > deadline:
                    raise StudioCompositeError(f"Camera move timed out after {timeout_seconds}s")
                buffer = decoder.stdout.read(frame_bytes) if decoder.stdout else b""
                if len(buffer) == frame_bytes:
                    pres = Image.frombuffer("RGBA", (clip_w, clip_h), buffer, "raw", "RGBA", 0, 1)
                elif pres is None:
                    raise StudioCompositeError(
                        f"Avatar clip {request.avatar_clip} yielded no frame"
                    )
                # A clip shorter than the narration keeps its last frame, as in the plain shot.
                u = _ease(n / move_frames)
                if u >= 1.0:
                    if held_background is None:
                        held_background = background(1.0)
                        held_foreground = foreground(1.0)
                    frame = held_background.copy()
                    front = held_foreground
                else:
                    frame = background(u)
                    front = foreground(u)
                x, y, w, h = camera(u)
                relative = (end.width / w) ** (1.0 + move.parallax)
                shown = pres
                if abs(relative - 1.0) > 1e-4:
                    size = (max(2, round(clip_w * relative)), max(2, round(clip_h * relative)))
                    shown = pres.resize(size, Image.Resampling.BILINEAR)
                left = (anchor_x - x) / w * width - shown.width / 2
                top = (anchor_y - y) / h * height - shown.height
                frame.paste(shown, (round(left), round(top)), shown)
                if front is not None:
                    frame.paste(front, (0, 0), front)
                encoder.stdin.write(frame.tobytes())
            encoder.stdin.close()
            returncode = encoder.wait(timeout=max(1, deadline - time.monotonic()))
        except (BrokenPipeError, subprocess.TimeoutExpired, StudioCompositeError) as exc:
            encoder.kill()
            encoder.wait()
            encode_log.seek(0)
            detail = encode_log.read().decode("utf-8", "replace").strip()[-800:]
            raise StudioCompositeError(
                f"Camera move failed for scene {request.scene_id or '?'}: {exc} {detail}"
            ) from exc
        finally:
            decoder.kill()
            decoder.wait()
        if returncode != 0:
            encode_log.seek(0)
            detail = encode_log.read().decode("utf-8", "replace").strip()[-800:]
            raise StudioCompositeError(
                f"Camera move encode failed for scene {request.scene_id or '?'} "
                f"(exit {returncode}): {detail}"
            )


def _validate_output(path: Path, request: StudioCompositeRequest, duration: float) -> float:
    """Refuse a result that is empty, truncated, silent or the wrong size."""
    if not path.exists() or path.stat().st_size == 0:
        raise StudioCompositeError(f"Compositing produced no output: {path}")

    streams = _ffprobe_streams(str(path))
    video = [s for s in streams if s.get("codec_type") == "video"]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    if not video:
        raise StudioCompositeError(f"Composited file has no video stream: {path}")
    if len(audio) != 1:
        raise StudioCompositeError(
            f"Composited file must carry exactly one audio track, found {len(audio)}: {path}"
        )

    manifest = request.manifest
    actual_w = int(video[0].get("width") or 0)
    actual_h = int(video[0].get("height") or 0)
    if (actual_w, actual_h) != (manifest.width, manifest.height):
        raise StudioCompositeError(
            f"Composited file is {actual_w}x{actual_h}, expected {manifest.width}x{manifest.height}"
        )

    actual_duration = probe_duration(str(path))
    if abs(actual_duration - duration) > DURATION_TOLERANCE_SECONDS:
        raise StudioCompositeError(
            f"Composited file lasts {actual_duration:.3f}s but the narration is "
            f"{duration:.3f}s; the end of the sentence would be lost"
        )
    return actual_duration


def composite_studio_scene(
    request: StudioCompositeRequest,
    *,
    dry_run: bool = False,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> StudioCompositeResult:
    """Render one presenter scene into the studio."""
    manifest = request.manifest
    output_path = Path(request.output_path)

    if not Path(request.audio_path).exists():
        raise StudioCompositeError(f"Narration audio not found: {request.audio_path}")
    if request.avatar_clip and not Path(request.avatar_clip).exists():
        raise StudioCompositeError(f"Avatar clip not found: {request.avatar_clip}")
    if request.display_media is not None and not Path(request.display_media.path).exists():
        raise StudioCompositeError(f"Topic medium not found: {request.display_media.path}")

    if request.avatar_clip and manifest.alpha_mode == ALPHA_MODE_WEBM and not dry_run:
        if not probe_has_alpha(request.avatar_clip):
            raise StudioCompositeError(
                f"Studio is in {ALPHA_MODE_WEBM} mode but {request.avatar_clip} has no alpha "
                "channel. Compositing it would put an opaque rectangle in the studio."
            )

    if manifest.alpha_mode == ALPHA_MODE_OPAQUE and request.display_media is not None:
        zone = manifest.display_zone
        if not zone.presenter_free and manifest.occlusion_mask is None:
            raise StudioCompositeError(
                "Opaque fallback: the topic monitor may only be drawn where the presenter "
                "provably is not. Mark the display zone presenter_free or supply an "
                "occlusion mask."
            )

    duration = request.duration_seconds
    if duration is None:
        duration = 0.0 if dry_run else probe_duration(request.audio_path)
    if not dry_run and duration <= 0:
        raise StudioCompositeError(
            f"Narration {request.audio_path} has no usable duration ({duration})"
        )

    move = camera_move_for(request)
    perspective_available = False if dry_run or move else has_perspective_filter()
    # Written beside the target and moved into place only once it has passed
    # every check, so an interrupted run never leaves a half video that the
    # next run would treat as finished. The real suffix is kept because ffmpeg
    # picks the muxer from it; the leading dot keeps it out of media globs.
    temp_path = output_path.with_name(f".{output_path.stem}.part{output_path.suffix}")
    build_request = replace(request, output_path=str(temp_path))
    if move is not None:
        cmd, used_perspective = build_move_encode_command(build_request, duration), False
    else:
        cmd, used_perspective = build_composite_command(
            build_request, duration, perspective_available=perspective_available
        )

    if dry_run:
        return StudioCompositeResult(
            output_path=str(output_path),
            duration_seconds=duration,
            size_bytes=0,
            width=manifest.width,
            height=manifest.height,
            fps=manifest.fps,
            alpha_mode=manifest.alpha_mode,
            used_perspective=used_perspective,
            used_fallback_media=bool(
                request.display_media is not None and request.display_media.is_fallback
            ),
            used_camera_move=move is not None,
            ffmpeg_command=cmd,
            dry_run=True,
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path.unlink(missing_ok=True)
    if move is not None:
        try:
            _render_camera_move(build_request, move, duration, timeout_seconds)
        except (StudioCompositeError, OSError) as exc:
            temp_path.unlink(missing_ok=True)
            if isinstance(exc, StudioCompositeError):
                raise
            raise StudioCompositeError(f"Camera move failed: {exc}") from exc
    else:
        returncode, stderr = _run(cmd, timeout_seconds)
        if returncode != 0:
            temp_path.unlink(missing_ok=True)
            raise StudioCompositeError(
                f"Studio compositing failed for scene {request.scene_id or '?'} "
                f"(exit {returncode}): {stderr.strip()[-800:]}"
            )

    try:
        actual_duration = _validate_output(temp_path, request, duration)
    except StudioCompositeError:
        temp_path.unlink(missing_ok=True)
        raise

    os.replace(temp_path, output_path)
    logger.info(
        "Composited scene %s into the studio: %.3fs, %s",
        request.scene_id or output_path.stem,
        actual_duration,
        output_path.name,
    )
    return StudioCompositeResult(
        output_path=str(output_path),
        duration_seconds=actual_duration,
        size_bytes=output_path.stat().st_size,
        width=manifest.width,
        height=manifest.height,
        fps=manifest.fps,
        alpha_mode=manifest.alpha_mode,
        used_perspective=used_perspective,
        used_fallback_media=bool(
            request.display_media is not None and request.display_media.is_fallback
        ),
        used_camera_move=move is not None,
        ffmpeg_command=cmd,
    )
