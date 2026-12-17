"""ffmpeg service: Video composition via ffmpeg CLI."""

import json
import logging
import re
import subprocess
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

# Ken Burns movement patterns cycled per chapter
KEN_BURNS_PATTERNS = ["zoom_in", "zoom_out", "pan_left", "pan_right", "pan_up"]


@dataclass
class OverlaySpec:
    """Text overlay specification for ffmpeg drawtext filter."""

    text: str
    overlay_type: str  # lower_third, title, quote, statistic
    fontsize: int
    fontcolor: str
    font: str
    position: str  # bottom_center, center, top_center
    start: float  # seconds
    end: float  # seconds
    box: bool = True
    boxcolor: str = "black@0.6"
    boxborderw: int = 10
    # key_facts only: (text, seconds into the segment at which it is spoken)
    items: list[tuple[str, float]] = field(default_factory=list)
    # topic_strip only: index of the current topic in ``items``
    highlight: int = -1


@dataclass
class SegmentResult:
    """Result of creating a single video segment."""

    segment_path: str
    duration_seconds: float
    size_bytes: int
    ffmpeg_command: list[str]
    returncode: int
    stderr: str


@dataclass
class ConcatResult:
    """Result of concatenating video segments."""

    output_path: str
    duration_seconds: float
    size_bytes: int
    segment_count: int
    ffmpeg_command: list[str]
    returncode: int
    stderr: str


@dataclass
class MediaInfo:
    """Media file metadata from ffprobe."""

    duration_seconds: float
    width: int | None
    height: int | None
    codec_video: str | None
    codec_audio: str | None
    size_bytes: int
    format_name: str


# Position mappings for overlay text
OVERLAY_POSITIONS = {
    "bottom_center": "x=(w-text_w)/2:y=h-th-60",
    # Two-line lower third: the headline sits above the summary line. Both stay
    # inside the title-safe area and above the subtitle band.
    "lower_third_headline": "x=(w-text_w)/2:y=h-th-140",
    "lower_third_subtext": "x=(w-text_w)/2:y=h-th-78",
    "center": "x=(w-text_w)/2:y=(h-text_h)/2",
    "top_center": "x=(w-text_w)/2:y=60",
    # Below the topic strip, which takes the top 44 px.
    "top_left_label": "x=40:y=64",
}


def get_ffmpeg_version() -> str:
    """Get ffmpeg version string."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            # Parse first line like "ffmpeg version 6.1.1"
            first_line = result.stdout.split("\n")[0]
            return first_line.strip()
        return "unknown"
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return "unknown"


# Debian nests families in per-package subdirectories (for example
# roboto/unhinted/), so the font trees are scanned as a whole: naming the leaf
# directories individually silently misses whole families.
_FONT_SEARCH_PATHS = [
    Path("/usr/share/fonts"),
    Path("/usr/local/share/fonts"),
    Path.home() / ".fonts",
]


def _font_key(name: str) -> str:
    """Comparable form of a font name: lowercase, punctuation removed.

    Lets the configured ``Roboto-Condensed-Bold`` match the file Debian ships as
    ``RobotoCondensed-Bold.ttf``.
    """
    return re.sub(r"[^a-z0-9]", "", name.lower())


# Font files live on a read-only system directory and this runs once per
# overlay, so the recursive scan is cached for the life of the process.
@lru_cache(maxsize=64)
def find_font_path(font_name: str) -> str:
    """Find font file path or return fontconfig name.

    Args:
        font_name: Font name like "NotoSans-Bold"

    Returns:
        Absolute path to font file or original name if not found
    """
    wanted = _font_key(font_name)
    exact: str | None = None
    prefixed: str | None = None

    for base_dir in _FONT_SEARCH_PATHS:
        if not base_dir.exists():
            continue
        # sorted() keeps the choice deterministic; rglob order is filesystem
        # dependent and would otherwise vary between machines.
        for font_file in sorted(base_dir.rglob("*.ttf")):
            key = _font_key(font_file.stem)
            if key == wanted:
                exact = str(font_file.absolute())
                break
            # Only accept a longer name if nothing exact turns up, otherwise
            # "NotoSans-Bold" resolves to "NotoSans-BoldItalic" and every
            # overlay silently renders in italic.
            if prefixed is None and key.startswith(wanted):
                prefixed = str(font_file.absolute())
        if exact:
            break

    resolved = exact or prefixed
    if resolved:
        return resolved

    # Fallback: try DejaVu-Bold as a known-good fallback
    for base_dir in _FONT_SEARCH_PATHS:
        if not base_dir.exists():
            continue
        for dejavu_bold in sorted(base_dir.rglob("DejaVuSans-Bold.ttf")):
            logger.warning("Font %s not found, using DejaVuSans-Bold fallback", font_name)
            return str(dejavu_bold.absolute())

    # Last resort: return fontconfig name and let ffmpeg handle it
    logger.warning("Font %s not found in system paths, passing to fontconfig", font_name)
    return font_name


def _escape_drawtext(text: str) -> str:
    """Escape special characters for ffmpeg drawtext filter.

    Args:
        text: Text to display

    Returns:
        Escaped text safe for drawtext filter
    """
    # Escape ffmpeg-specific special chars
    # Note: Turkish chars (ş,ç,ğ,ı,ö,ü,İ) pass through unmodified
    text = text.replace("\\", "\\\\")  # Backslash must be first
    text = text.replace(":", "\\:")
    # ffmpeg drawtext treats ASCII apostrophes as filter delimiters even when
    # passed without a shell. A typographic apostrophe preserves the intended
    # Turkish punctuation without leaking the rest of the filter onto screen.
    text = text.replace("'", "’")
    return text


def _build_drawtext_filter(overlay: OverlaySpec, font_path: str) -> str:
    """Build ffmpeg drawtext filter string from overlay spec.

    Args:
        overlay: Overlay specification
        font_path: Path to font file

    Returns:
        drawtext filter string
    """
    escaped_text = _escape_drawtext(overlay.text)
    position = OVERLAY_POSITIONS.get(overlay.position, OVERLAY_POSITIONS["center"])

    option_parts = [
        f"fontfile={font_path}",
        f"text='{escaped_text}'",
        f"fontsize={overlay.fontsize}",
        f"fontcolor={overlay.fontcolor}",
        position,
    ]

    if overlay.box:
        option_parts.append(f"box={1 if overlay.box else 0}")
        option_parts.append(f"boxcolor={overlay.boxcolor}")
        option_parts.append(f"boxborderw={overlay.boxborderw}")

    # Add timing constraint
    option_parts.append(f"enable='between(t\\,{overlay.start}\\,{overlay.end})'")

    return "drawtext=" + ":".join(option_parts)


def _escape_subtitle_path(path: str) -> str:
    """Escape a path for use inside an ffmpeg filter argument.

    Two levels of quoting apply: the filtergraph's own, and the one the filter
    performs on its option value. Getting this wrong turns a colon in a path
    into an option separator and the render fails with a message that names
    neither the file nor the reason.
    """
    return path.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def _build_subtitles_filter(subtitle_path: str) -> str:
    """Burn an ASS file into the picture via libass."""
    return f"ass=filename='{_escape_subtitle_path(subtitle_path)}'"


# A single move spread over a long shot is too slow to see, so longer shots
# travel between several framings instead, one every ~10 s.
KEN_BURNS_PATH_MIN_SECONDS = 14.0
_KEN_BURNS_LEG_SECONDS = 10.0
# (zoom steps, horizontal, vertical position within the free margin, 0..1)
_KEN_BURNS_FRAMINGS = [
    (0, 0.5, 0.5),
    (2, 0.3, 0.35),
    (1, 0.7, 0.5),
    (2, 0.5, 0.65),
    (1, 0.3, 0.55),
    (2, 0.7, 0.35),
]


def _piecewise(values: list[float], frames: list[int], var: str) -> str:
    """Eased interpolation through *values* at *frames*, as an ffmpeg expression."""
    expr = f"{values[-1]:.5f}"
    for k in range(len(values) - 2, -1, -1):
        a, b = values[k], values[k + 1]
        f0, f1 = frames[k], frames[k + 1]
        leg = f"{a:.5f}+({b - a:.5f})*(1-cos(PI*({var}-{f0})/{f1 - f0}))/2"
        expr = f"if(lt({var},{f1}),{leg},{expr})"
    return expr


def _build_kenburns_path(
    pattern: str, duration: float, width: str, height: str, fps: int, zoom_ratio: float
) -> str:
    # The framings repeat in a loop, so the expression stays the same size
    # however long the shot is.
    leg = max(int(_KEN_BURNS_LEG_SECONDS * fps), 2)
    count = len(_KEN_BURNS_FRAMINGS)
    first = KEN_BURNS_PATTERNS.index(pattern) if pattern in KEN_BURNS_PATTERNS else 0
    framings = [_KEN_BURNS_FRAMINGS[(first + k) % count] for k in range(count + 1)]
    frames = [k * leg for k in range(count + 1)]
    var = f"mod(on,{count * leg})"
    # Crop rectangle as fractions of the frame. Each framing is a valid
    # rectangle, and so is every blend of two of them.
    sizes = [1 / (1 + zoom_ratio * steps) for steps, _, _ in framings]
    xs = [(1 - size) * u for size, (_, u, _) in zip(sizes, framings, strict=True)]
    ys = [(1 - size) * v for size, (_, _, v) in zip(sizes, framings, strict=True)]
    size_e, x_e, y_e = (_piecewise(v, frames, var) for v in (sizes, xs, ys))
    left, right = f"W*({x_e})", f"W*(({x_e})+({size_e}))"
    top, bottom = f"H*({y_e})", f"H*(({y_e})+({size_e}))"
    corners = [(left, top), (right, top), (left, bottom), (right, bottom)]
    points = ":".join(f"x{i}='{cx}':y{i}='{cy}'" for i, (cx, cy) in enumerate(corners))
    return (
        f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={width}:{height},fps={fps},"
        f"perspective={points}:interpolation=linear:sense=source:eval=frame"
    )


def _build_kenburns_filter(
    pattern: str,
    duration: float,
    resolution: str = "1920x1080",
    fps: int = 25,
    zoom_ratio: float = 0.04,
) -> str:
    """Ken Burns move for a looped still image, cropped to fill the frame.

    zoompan crops at whole source pixels, so a slow move alternates between
    standing still and jumping a pixel. ``perspective`` samples the source with
    sub-pixel interpolation; measured on a 1920x1080 photo the frame-to-frame
    jitter drops from ~1 px to 0.001 px. The move eases in and out and stops at
    its end position instead of running past it.

    Args:
        pattern: Movement pattern (zoom_in, zoom_out, pan_left, pan_right, pan_up)
        duration: Segment duration in seconds
        resolution: Output resolution (WxH)
        fps: Output framerate
        zoom_ratio: Total zoom range (e.g. 0.04 = 1.0 to 1.04)

    Returns:
        filter chain for filter_complex (scale, crop, fps, perspective)
    """
    width, height = resolution.split("x")
    last_frame = max(int(duration * fps) - 1, 1)
    r = zoom_ratio
    if duration > KEN_BURNS_PATH_MIN_SECONDS:
        return _build_kenburns_path(pattern, duration, width, height, fps, zoom_ratio)
    ease = f"(1-cos(PI*min(1,on/{last_frame})))/2"

    if pattern in ("zoom_in", "zoom_out"):
        progress = ease if pattern == "zoom_in" else f"(1-{ease})"
        scale = f"(1/(1+{r}*{progress}))"
        x = f"(W-W*{scale})/2"
        y = f"(H-H*{scale})/2"
    else:
        scale = f"(1/(1+{r}))"
        x = f"(W-W*{scale})/2"
        y = f"(H-H*{scale})/2"
        if pattern == "pan_left":
            x = f"(W-W*{scale})*(1-{ease})"
        elif pattern == "pan_right":
            x = f"(W-W*{scale})*{ease}"
        elif pattern == "pan_up":
            y = f"(H-H*{scale})*(1-{ease})"
        else:
            scale = f"(1/(1+{r}*{ease}))"
            x = f"(W-W*{scale})/2"
            y = f"(H-H*{scale})/2"
    w = f"W*{scale}"
    h = f"H*{scale}"
    corners = [(x, y), (f"{x}+{w}", y), (x, f"{y}+{h}"), (f"{x}+{w}", f"{y}+{h}")]
    points = ":".join(f"x{i}='{cx}':y{i}='{cy}'" for i, (cx, cy) in enumerate(corners))
    return (
        f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={width}:{height},fps={fps},"
        f"perspective={points}:interpolation=linear:sense=source:eval=frame"
    )


def _build_animated_lower_third(
    overlay: OverlaySpec,
    font_path: str,
    slide_duration: float = 0.4,
    accent_color: str = "#F7931A",
) -> list[str]:
    """Build animated lower third with gradient background and slide-in.

    Returns a list of filter strings (drawbox + drawtext) to be chained.
    """
    escaped_text = _escape_drawtext(overlay.text)
    start = overlay.start
    end = overlay.end
    enable = f"enable='between(t\\,{start}\\,{end})'"

    # A headline plus a summary line needs a taller bar than a single line, and
    # the two lines need enough vertical distance not to overlap.
    lines = overlay.text.split("\\n") if "\\n" in overlay.text else [overlay.text]
    two_line = len(lines) >= 2
    head_size = min(overlay.fontsize, 46) if two_line else overlay.fontsize
    sub_size = max(int(head_size * 0.66), 24)
    bar_h = (head_size + sub_size + 46) if two_line else 100
    # drawtext resolves `h` to the input height; drawbox resolves `h` to the box
    # height it is currently drawing, so it must use `ih` for the frame height.
    bar_y = f"h-{bar_h}-70"
    box_y = f"ih-{bar_h}-70"

    filters = []

    # Gradient background: two stacked drawbox at different opacities
    filters.append(f"drawbox=x=0:y={box_y}:w=iw:h={bar_h}:color=black@0.7:t=fill:{enable}")
    filters.append(f"drawbox=x=0:y={box_y}:w=iw:h={bar_h // 2}:color=black@0.5:t=fill:{enable}")

    # Accent stripe on left edge
    filters.append(f"drawbox=x=0:y={box_y}:w=4:h={bar_h}:color={accent_color}:t=fill:{enable}")

    # Slide-in animation for x position
    slide_x = (
        f"if(lt(t-{start}\\,{slide_duration})\\,"
        f"-text_w+(text_w+60)*(t-{start})/{slide_duration}\\,60)"
    )

    if two_line:
        headline = _escape_drawtext(lines[0])
        subtext = _escape_drawtext(lines[1])
        filters.append(
            f"drawtext=fontfile={font_path}:text='{headline}'"
            f":fontsize={head_size}:fontcolor={overlay.fontcolor}"
            f":x='{slide_x}':y={bar_y}+14:{enable}"
        )
        filters.append(
            f"drawtext=fontfile={font_path}:text='{subtext}'"
            f":fontsize={sub_size}:fontcolor={overlay.fontcolor}@0.85"
            f":x='{slide_x}':y={bar_y}+{head_size + 24}:{enable}"
        )
    else:
        filters.append(
            f"drawtext=fontfile={font_path}:text='{escaped_text}'"
            f":fontsize={overlay.fontsize}:fontcolor={overlay.fontcolor}"
            f":x='{slide_x}':y={bar_y}+({bar_h}-text_h)/2:{enable}"
        )

    return filters


def _wrap_to_width(text: str, font_path: str | None, fontsize: int, max_width: int) -> list[str]:
    """Break *text* into lines no wider than *max_width* pixels (drawtext never wraps)."""
    try:
        from PIL import ImageFont

        measure = ImageFont.truetype(font_path, fontsize).getlength
    except Exception:

        def measure(line: str) -> float:
            return len(line) * fontsize * 0.5

    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if current and measure(candidate) > max_width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def _build_key_facts_card(
    overlay: OverlaySpec,
    font_path: str,
    accent_color: str = "#F7931A",
    fade_seconds: float = 0.3,
) -> list[str]:
    """Key facts panel: a title bar, then one block per item.

    Right by default, centred for the rundown, and ``left_panel:<width>``
    beside a presenter who stands on the right.

    Each block appears with its own background when its words are spoken, so
    the panel grows with the narration instead of showing an empty box. Item
    times may be negative (spoken before a cut); such an item is fully visible
    from the first frame.
    """
    centered = overlay.position == "center_panel"
    left = overlay.position.startswith("left_panel")
    card_w, top = (1100, 250) if centered else (620, 150)
    if left:
        # Beside the presenter: "left_panel:<width>", never over her.
        card_w = int(overlay.position.partition(":")[2] or card_w)
    pad, head_h, gap = 24, 58, 16
    title_size = 30
    item_size = overlay.fontsize
    line_h = int(item_size * 1.3)
    bullet = 12
    text_x_offset = pad + bullet + 16
    max_text_w = card_w - text_x_offset - pad
    end = overlay.end
    if left:
        box_x = "64"
        text_x = f"{64 + text_x_offset}"
        title_x = f"{64 + pad}"
    elif centered:
        box_x = f"(iw-{card_w})/2"
        text_x = f"(w-{card_w})/2+{text_x_offset}"
        title_x = f"(w-{card_w})/2+{pad}"
    else:
        box_x = f"iw-{card_w + 64}"
        text_x = f"w-{card_w + 64 - text_x_offset}"
        title_x = f"w-{card_w + 64 - pad}"

    filters = []
    card_enable = f"enable='between(t\\,{overlay.start}\\,{end})'"
    if centered:
        # The list replaces the picture as the subject, so the picture recedes.
        filters.append(f"drawbox=x=0:y=0:w=iw:h=ih:color=black@0.55:t=fill:{card_enable}")
    filters.append(
        f"drawbox=x={box_x}:y={top}:w={card_w}:h={head_h}:color={accent_color}@0.95"
        f":t=fill:{card_enable}"
    )
    filters.append(
        f"drawtext=fontfile={font_path}:text='{_escape_drawtext(overlay.text)}'"
        f":fontsize={title_size}:fontcolor=white"
        f":x={title_x}:y={top + (head_h - title_size) // 2}:{card_enable}"
    )

    y = top + head_h
    for text, at in overlay.items:
        lines = _wrap_to_width(text, font_path, item_size, max_text_w)
        if len(lines) > 2:
            lines = [lines[0], " ".join(lines[1:])]
        block_h = gap + len(lines) * line_h + gap
        enable = f"enable='between(t\\,{at}\\,{end})'"
        alpha = f"alpha='min(1\\,max(0\\,(t-({at}))/{fade_seconds}))'"
        filters.append(
            f"drawbox=x={box_x}:y={y}:w={card_w}:h={block_h}:color=black@0.72:t=fill:{enable}"
        )
        filters.append(
            f"drawbox=x={box_x}+{pad}:y={y + gap + (line_h - bullet) // 2}"
            f":w={bullet}:h={bullet}:color={accent_color}:t=fill:{enable}"
        )
        for line_index, line in enumerate(lines):
            filters.append(
                f"drawtext=fontfile={font_path}:text='{_escape_drawtext(line)}'"
                f":fontsize={item_size}:fontcolor={overlay.fontcolor}"
                f":x={text_x}:y={y + gap + line_index * line_h}:{alpha}:{enable}"
            )
        y += block_h
    return filters


def _fit_label(text: str, font_path: str | None, fontsize: int, max_width: int) -> str:
    """*text* cut at a word boundary, with an ellipsis, so it fits *max_width* pixels."""
    words = text.split()
    for count in range(len(words), 0, -1):
        candidate = " ".join(words[:count]) + ("" if count == len(words) else "…")
        if len(_wrap_to_width(candidate, font_path, fontsize, max_width)) == 1:
            return candidate
    return words[0] if words else ""


def _build_topic_strip(
    overlay: OverlaySpec,
    font_path: str,
    accent_color: str = "#F7931A",
) -> list[str]:
    """Row of all topics along the top edge, the current one highlighted."""
    margin, height = 40, 44
    labels = [text for text, _ in overlay.items]
    if not labels:
        return []
    enable = f"enable='between(t\\,{overlay.start}\\,{overlay.end})'"
    slot = (1920 - 2 * margin) // len(labels)
    filters = [f"drawbox=x=0:y=0:w=iw:h={height}:color=black@0.55:t=fill:{enable}"]
    for index, label in enumerate(labels):
        x = margin + index * slot
        current = index == overlay.highlight
        if current:
            filters.append(
                f"drawbox=x={x}:y=0:w={slot - 4}:h={height}:color={accent_color}@0.95"
                f":t=fill:{enable}"
            )
        text = _escape_drawtext(_fit_label(label, font_path, overlay.fontsize, slot - 24))
        color = "white" if current else "white@0.6"
        filters.append(
            f"drawtext=fontfile={font_path}:text='{text}':fontsize={overlay.fontsize}"
            f":fontcolor={color}:x={x}+({slot - 4}-text_w)/2:y=({height}-text_h)/2:{enable}"
        )
    return filters


def _build_image_overlay(
    overlay: OverlaySpec, input_index: int, in_label: str, out_label: str, fade: float = 0.3
) -> list[str]:
    """Composite a still image (``overlay.text`` is its path) for its time window.

    ``overlay.position`` holds "x:y" in pixels. A start before 0 means the image
    was already on screen before a cut, so it does not fade in again.
    """
    start, end = overlay.start, overlay.end
    x, y = overlay.position.split(":")
    fades = [f"fade=t=out:st={max(end - fade, 0):.3f}:d={fade}:alpha=1"]
    if start > 0:
        fades.insert(0, f"fade=t=in:st={start:.3f}:d={fade}:alpha=1")
    image = f"img{input_index}"
    return [
        f"[{input_index}:v]format=rgba,{','.join(fades)}[{image}]",
        f"[{in_label}][{image}]overlay=x={x}:y={y}"
        f":enable='between(t\\,{max(start, 0):.3f}\\,{end:.3f})'[{out_label}]",
    ]


_PANEL_BUILDERS = {
    "key_facts": _build_key_facts_card,
    "topic_strip": _build_topic_strip,
}


def _build_ticker_filters(
    ticker_text: str,
    font_path: str,
    speed: int = 80,
    height: int = 50,
    fontsize: int = 28,
) -> list[str]:
    """Build scrolling news ticker filter strings.

    Returns list of filter strings (separator line + background + scrolling text).
    """
    escaped = _escape_drawtext(ticker_text)
    filters = [
        # Separator line (drawbox `h` is the box height -> use `ih` for frame height)
        f"drawbox=x=0:y=ih-{height}-1:w=iw:h=1:color=white@0.8:t=fill",
        # Ticker background
        f"drawbox=x=0:y=ih-{height}:w=iw:h={height}:color=black@0.8:t=fill",
        # Scrolling text
        (
            f"drawtext=fontfile={font_path}:text='{escaped}'"
            f":fontsize={fontsize}:fontcolor=white"
            f":x='w-mod(t*{speed}\\,w+text_w)'"
            f":y=h-{height}+({height}-text_h)/2"
        ),
    ]
    return filters


def _build_color_correction_filter(
    saturation: float = 0.85,
    brightness: float = 0.02,
    blue_shift: float = 0.05,
) -> str:
    """Build color correction filter for news film look."""
    return (
        f"eq=saturation={saturation}:brightness={brightness},"
        f"colorbalance=rs=-0.03:gs=-0.01:bs={blue_shift}"
    )


def create_intro_segment(
    output_path: str,
    show_name: str,
    episode_title: str,
    episode_date: str,
    slogan: str | None = None,
    audio_path: str | None = None,
    duration: float = 4.0,
    resolution: str = "1920x1080",
    fps: int = 25,
    bg_color: str = "#004B87",
    accent_color: str = "#F7931A",
    font: str = "NotoSans-Bold",
    crf: int = 23,
    preset: str = "medium",
    timeout_seconds: int = 60,
    dry_run: bool = False,
) -> SegmentResult:
    """Create a branded intro segment with a softly fading audio sting."""
    font_path = find_font_path(font)
    escaped_show = _escape_drawtext(show_name)
    escaped_title = _escape_drawtext(episode_title)
    escaped_date = _escape_drawtext(episode_date)
    escaped_slogan = _escape_drawtext(slogan or "")

    # If accent_color and bg_color are identical (or near-identical), the show
    # name text would be invisible against the background. Fall back to white
    # in that case so the profile branding is always readable.
    def _hex_to_rgb(h: str) -> tuple[int, int, int]:
        h = h.lstrip("#")
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)

    try:
        _r1, _g1, _b1 = _hex_to_rgb(accent_color)
        _r2, _g2, _b2 = _hex_to_rgb(bg_color)
        _dist = abs(_r1 - _r2) + abs(_g1 - _g2) + abs(_b1 - _b2)
    except Exception:
        _dist = 999
    _show_color = "white" if _dist < 60 else accent_color

    fade_out_start = max(0, duration - 0.7)
    audio_fade_out_start = max(0, duration - 1.2)

    filter_parts = [
        f"[0:v]"
        f"drawbox=x=0:y=0:w=iw:h=18:color={accent_color}:t=fill,"
        f"drawbox=x=0:y=ih-18:w=iw:h=18:color={accent_color}:t=fill,"
        f"drawtext=fontfile={font_path}:text='GÜNÜN HABERLERİ'"
        f":fontsize=28:fontcolor=white@0.75"
        f":x=(w-text_w)/2:y=(h/2)-185"
        f":enable='between(t\\,0.3\\,{duration})',"
        f"drawtext=fontfile={font_path}:text='{escaped_show}'"
        f":fontsize=104:fontcolor={_show_color}"
        f":x=(w-text_w)/2:y=(h/2)-125"
        f":enable='between(t\\,0.5\\,{duration})',"
        f"drawtext=fontfile={font_path}:text='{escaped_slogan}'"
        f":fontsize=38:fontcolor=white"
        f":x=(w-text_w)/2:y=(h/2)+5"
        f":enable='between(t\\,0.9\\,{duration})',"
        f"drawtext=fontfile={font_path}:text='{escaped_title}'"
        f":fontsize=36:fontcolor=white@0.82"
        f":x=(w-text_w)/2:y=(h/2)+80"
        f":enable='between(t\\,1.3\\,{duration})',"
        f"drawtext=fontfile={font_path}:text='{escaped_date}'"
        f":fontsize=28:fontcolor=white@0.6"
        f":x=(w-text_w)/2:y=(h/2)+135"
        f":enable='between(t\\,1.6\\,{duration})',"
        f"fade=t=in:st=0:d=0.5,fade=t=out:st={fade_out_start}:d=0.7"
        f"[v]",
        f"[1:a]atrim=duration={duration},asetpts=PTS-STARTPTS,"
        f"afade=t=in:st=0:d=0.35,"
        f"afade=t=out:st={audio_fade_out_start}:d=1.2[a]",
    ]

    filter_complex = ";".join(filter_parts)

    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c={bg_color}:s={resolution}:d={duration}:r={fps}",
    ]
    if audio_path and Path(audio_path).exists():
        cmd.extend(["-stream_loop", "-1", "-i", audio_path])
    else:
        cmd.extend(["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"])
    cmd.extend(
        [
            "-filter_complex",
            filter_complex,
            "-map",
            "[v]",
            "-map",
            "[a]",
            "-c:v",
            "libx264",
            "-preset",
            preset,
            "-crf",
            str(crf),
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ac",
            "2",
            "-ar",
            "44100",
            "-t",
            str(duration),
            output_path,
        ]
    )

    if dry_run:
        logger.info("Dry-run: would create intro segment")
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).touch()
        return SegmentResult(
            segment_path=output_path,
            duration_seconds=duration,
            size_bytes=0,
            ffmpeg_command=cmd,
            returncode=0,
            stderr="[dry-run]",
        )

    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)
    size_bytes = Path(output_path).stat().st_size if Path(output_path).exists() else 0

    if returncode != 0:
        raise RuntimeError(f"Intro segment creation failed (exit {returncode}): {stderr}")

    return SegmentResult(
        segment_path=output_path,
        duration_seconds=duration,
        size_bytes=size_bytes,
        ffmpeg_command=cmd,
        returncode=returncode,
        stderr=stderr,
    )


def create_video_intro_segment(
    output_path: str,
    video_path: str,
    date_text: str = "",
    date_at: float = 0.0,
    date_until: float = 0.0,
    font: str = "NotoSans-Bold",
    resolution: str = "1920x1080",
    fps: int = 25,
    crf: int = 23,
    preset: str = "medium",
    timeout_seconds: int = 120,
    dry_run: bool = False,
    handover_frame: str = "",
    handover_seconds: float = 0.0,
) -> SegmentResult:
    """A pre-rendered title sequence with the episode date faded in at ``date_at``.

    With ``date_until`` the date fades out again there, for a sequence that runs on
    past the title card. With ``handover_frame`` its last ``handover_seconds``
    dissolve into that picture, the first frame of the programme that follows.

    The segment carries a silent track: the title music runs on under the
    opening words, across the segment boundary, so ``mix_intro_music`` lays it
    over the finished programme instead.
    """
    duration = probe_media(video_path).duration_seconds
    width, height = (int(v) for v in resolution.split("x"))
    scale = height / 1080
    filters = [
        f"scale={width}:{height}:force_original_aspect_ratio=decrease",
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2",
        f"fps={fps}",
    ]
    if date_text:
        font_path = find_font_path(font)
        fade_end = round(date_at + 0.5, 3)
        shown = "1"
        if date_until > date_at:
            out_at = max(date_until, fade_end)
            shown = f"if(lt(t,{out_at}),1,max(0,1-(t-{out_at})/0.5))"
        filters.append(
            f"drawtext=fontfile={font_path}:text='{_escape_drawtext(date_text)}'"
            f":fontsize={round(30 * scale)}:fontcolor=0x7fb2e0"
            f":x=(w-text_w)/2:y={round(910 * scale)}"
            f":alpha='if(lt(t,{date_at}),0,if(lt(t,{fade_end}),(t-{date_at})/0.5,{shown}))'"
        )
    handover: list[str] = []
    if handover_frame and handover_seconds > 0:
        # Fully opaque on the last frame, so the cut into the programme shows no step.
        start = max(0.0, (round(duration * fps) - 1) / fps - handover_seconds)
        handover = ["-loop", "1", "-framerate", str(fps), "-i", handover_frame]
        graph = (
            f"[0:v]{','.join(filters)}[main];"
            f"[2:v]scale={width}:{height},format=rgba,"
            f"fade=t=in:st={start:.3f}:d={handover_seconds:.3f}:alpha=1[next];"
            f"[main][next]overlay=0:0:shortest=1,format=yuv420p[v]"
        )
    else:
        filters.append("format=yuv420p")
        graph = f"[0:v]{','.join(filters)}[v]"

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        video_path,
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=44100:cl=stereo",
        *handover,
        "-filter_complex",
        graph,
        "-map",
        "[v]",
        "-map",
        "1:a",
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-crf",
        str(crf),
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ac",
        "2",
        "-ar",
        "44100",
        "-t",
        f"{duration:.3f}",
        output_path,
    ]

    if dry_run:
        logger.info("Dry-run: would create video intro segment")
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).touch()
        return SegmentResult(
            segment_path=output_path,
            duration_seconds=duration,
            size_bytes=0,
            ffmpeg_command=cmd,
            returncode=0,
            stderr="[dry-run]",
        )

    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)
    if returncode != 0:
        raise RuntimeError(f"Video intro segment failed (exit {returncode}): {stderr}")

    return SegmentResult(
        segment_path=output_path,
        duration_seconds=duration,
        size_bytes=Path(output_path).stat().st_size if Path(output_path).exists() else 0,
        ffmpeg_command=cmd,
        returncode=returncode,
        stderr=stderr,
    )


def mix_intro_music(
    video_path: str,
    music_path: str,
    output_path: str,
    intro_seconds: float,
    duck_gain: float = 0.18,
    tail_seconds: float = 7.0,
    fade_seconds: float = 5.0,
    audio_bitrate: str = "192k",
    timeout_seconds: int = 600,
    dry_run: bool = False,
) -> list[str]:
    """Lay the title music over the programme so it runs on under the opening.

    Full level for the title sequence, ducked under the first words, faded out
    ``tail_seconds`` after the sequence ends. The programme's own sound sets
    the length (``duration=first``) and the picture is copied unchanged.
    """
    duck_start = round(max(intro_seconds - 0.4, 0.0), 3)
    duck_end = round(intro_seconds + 0.8, 3)
    fade_start = round(intro_seconds + tail_seconds, 3)
    music_end = round(fade_start + fade_seconds, 3)
    envelope = (
        f"if(lt(t,{duck_start}),1,if(lt(t,{duck_end}),"
        f"1-{round(1 - duck_gain, 4)}*(t-{duck_start})/{round(duck_end - duck_start, 3)},"
        f"{duck_gain}))"
    )
    filter_complex = (
        f"[1:a]aresample=44100,aformat=channel_layouts=stereo,"
        f"volume='{envelope}':eval=frame,"
        f"afade=t=out:st={fade_start}:d={fade_seconds},atrim=0:{music_end}[music];"
        f"[0:a][music]amix=inputs=2:duration=first:normalize=0[a]"
    )
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        video_path,
        "-i",
        music_path,
        "-filter_complex",
        filter_complex,
        "-map",
        "0:v",
        "-map",
        "[a]",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        audio_bitrate,
        "-ac",
        "2",
        "-ar",
        "44100",
        "-movflags",
        "+faststart",
        output_path,
    ]

    if dry_run:
        logger.info("Dry-run: would mix the title music into %s", video_path)
        return cmd

    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)
    if returncode != 0:
        raise RuntimeError(f"Title music mix failed (exit {returncode}): {stderr}")
    return cmd


def upscale_video(
    input_path: str,
    output_path: str,
    resolution: str,
    crf: int = 23,
    preset: str = "medium",
    timeout_seconds: int = 1800,
    dry_run: bool = False,
) -> list[str]:
    """Scale the finished programme to ``resolution`` for upload; the sound is copied.

    YouTube gives uploads of 1440p and above its better codecs and more bitrate,
    also for the 1080p stream most viewers watch.
    """
    width, height = (int(v) for v in resolution.split("x"))
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        input_path,
        "-vf",
        f"scale={width}:{height}:flags=lanczos,format=yuv420p",
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-crf",
        str(crf),
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        output_path,
    ]
    if dry_run:
        logger.info("Dry-run: would scale %s to %s", input_path, resolution)
        return cmd
    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)
    if returncode != 0:
        raise RuntimeError(f"Scaling to {resolution} failed (exit {returncode}): {stderr}")
    return cmd


def create_topic_intro_segment(
    output_path: str,
    topic_title: str,
    topic_index: int,
    total_topics: int,
    channel_name: str = "ALMANYA24",
    section_label: str = "GÜNDEM",
    show_counter: bool = True,
    audio_path: str | None = None,
    duration: float = 2.4,
    resolution: str = "1920x1080",
    fps: int = 25,
    bg_color: str = "#004B87",
    accent_color: str = "#F7931A",
    font: str = "NotoSans-Bold",
    crf: int = 23,
    preset: str = "medium",
    timeout_seconds: int = 60,
    dry_run: bool = False,
) -> SegmentResult:
    """Create a short branded topic card before a news chapter."""
    font_path = find_font_path(font)
    clean_title = " ".join(topic_title.split())
    if len(clean_title) > 88:
        clean_title = f"{clean_title[:85].rstrip()}..."
    title_fontsize = 58 if len(clean_title) <= 45 else 46 if len(clean_title) <= 65 else 38

    escaped_title = _escape_drawtext(clean_title)
    escaped_channel = _escape_drawtext(channel_name)
    escaped_section = _escape_drawtext(section_label)
    escaped_progress = _escape_drawtext(f"{topic_index:02d} / {total_topics:02d}")
    # The counter is a production detail, not news. Profiles can hide it so the
    # card carries nothing but the headline.
    progress_layer = (
        f"drawtext=fontfile={font_path}:text='{escaped_progress}'"
        f":fontsize=28:fontcolor={accent_color}:x=w-text_w-95:y=h-115,"
        if show_counter
        else ""
    )
    fade_out_start = max(0, duration - 0.55)
    audio_fade_out_start = max(0, duration - 0.9)

    filter_complex = ";".join(
        [
            f"[0:v]"
            f"drawbox=x=0:y=0:w=22:h=ih:color={accent_color}:t=fill,"
            f"drawbox=x=95:y=(h/2)-125:w=145:h=8:color={accent_color}:t=fill,"
            f"drawtext=fontfile={font_path}:text='{escaped_section}'"
            f":fontsize=30:fontcolor=white@0.72:x=95:y=(h/2)-185,"
            f"drawtext=fontfile={font_path}:text='{escaped_title}'"
            f":fontsize={title_fontsize}:fontcolor=white:x=95:y=(h-text_h)/2,"
            f"drawtext=fontfile={font_path}:text='{escaped_channel}'"
            f":fontsize=28:fontcolor=white@0.65:x=95:y=h-115,"
            f"{progress_layer}"
            f"fade=t=in:st=0:d=0.25,fade=t=out:st={fade_out_start}:d=0.55[v]",
            f"[1:a]atrim=duration={duration},asetpts=PTS-STARTPTS,"
            f"volume=0.72,afade=t=in:st=0:d=0.2,"
            f"afade=t=out:st={audio_fade_out_start}:d=0.9[a]",
        ]
    )

    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c={bg_color}:s={resolution}:d={duration}:r={fps}",
    ]
    if audio_path and Path(audio_path).exists():
        cmd.extend(["-stream_loop", "-1", "-i", audio_path])
    else:
        cmd.extend(["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"])
    cmd.extend(
        [
            "-filter_complex",
            filter_complex,
            "-map",
            "[v]",
            "-map",
            "[a]",
            "-c:v",
            "libx264",
            "-preset",
            preset,
            "-crf",
            str(crf),
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ac",
            "2",
            "-ar",
            "44100",
            "-t",
            str(duration),
            output_path,
        ]
    )

    if dry_run:
        logger.info("Dry-run: would create topic intro segment")
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).touch()
        return SegmentResult(
            segment_path=output_path,
            duration_seconds=duration,
            size_bytes=0,
            ffmpeg_command=cmd,
            returncode=0,
            stderr="[dry-run]",
        )

    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)
    size_bytes = Path(output_path).stat().st_size if Path(output_path).exists() else 0
    if returncode != 0:
        raise RuntimeError(f"Topic intro creation failed (exit {returncode}): {stderr}")

    return SegmentResult(
        segment_path=output_path,
        duration_seconds=duration,
        size_bytes=size_bytes,
        ffmpeg_command=cmd,
        returncode=returncode,
        stderr=stderr,
    )


def create_outro_segment(
    output_path: str,
    source_text: str,
    audio_path: str | None = None,
    duration: float = 3.0,
    resolution: str = "1920x1080",
    fps: int = 25,
    bg_color: str = "#004B87",
    accent_color: str = "#F7931A",
    font: str = "NotoSans-Bold",
    crf: int = 23,
    preset: str = "medium",
    timeout_seconds: int = 60,
    dry_run: bool = False,
) -> SegmentResult:
    """Create outro segment with source attribution.

    Given an audio file the closing card carries the programme's sting like the
    intro does; without one it stays silent, which is what a viewer hears as the
    picture running out of sound at the end.
    """
    font_path = find_font_path(font)
    escaped_source = _escape_drawtext(source_text)

    fade_out_start = max(0, duration - 0.5)
    audio_fade_out_start = max(0, duration - 1.0)

    filter_complex = (
        f"[0:v]"
        f"drawtext=fontfile={font_path}:text='{escaped_source}'"
        f":fontsize=40:fontcolor=white"
        f":x=(w-text_w)/2:y=(h/2)-20"
        f":enable='between(t\\,0.5\\,{duration})',"
        f"drawtext=fontfile={font_path}"
        f":text='Bir sonraki bölümde görüşürüz'"
        f":fontsize=28:fontcolor={accent_color}"
        f":x=(w-text_w)/2:y=(h/2)+40"
        f":enable='between(t\\,1.0\\,{duration})',"
        f"fade=t=in:st=0:d=0.5,fade=t=out:st={fade_out_start}:d=0.5"
        f"[v]"
    )

    has_audio = bool(audio_path and Path(audio_path).exists())
    if has_audio:
        filter_complex += (
            f";[1:a]atrim=duration={duration},asetpts=PTS-STARTPTS,"
            f"afade=t=in:st=0:d=0.35,"
            f"afade=t=out:st={audio_fade_out_start}:d=1.0[a]"
        )

    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c={bg_color}:s={resolution}:d={duration}:r={fps}",
    ]
    if has_audio:
        cmd.extend(["-stream_loop", "-1", "-i", audio_path])
    else:
        cmd.extend(["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"])
    cmd.extend(
        [
            "-filter_complex",
            filter_complex,
            "-map",
            "[v]",
            "-map",
            "[a]" if has_audio else "1:a",
            "-c:v",
            "libx264",
            "-preset",
            preset,
            "-crf",
            str(crf),
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ac",
            "2",
            "-ar",
            "44100",
            "-t",
            str(duration),
            output_path,
        ]
    )

    if dry_run:
        logger.info("Dry-run: would create outro segment")
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).touch()
        return SegmentResult(
            segment_path=output_path,
            duration_seconds=duration,
            size_bytes=0,
            ffmpeg_command=cmd,
            returncode=0,
            stderr="[dry-run]",
        )

    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)
    size_bytes = Path(output_path).stat().st_size if Path(output_path).exists() else 0

    if returncode != 0:
        raise RuntimeError(f"Outro segment creation failed (exit {returncode}): {stderr}")

    return SegmentResult(
        segment_path=output_path,
        duration_seconds=duration,
        size_bytes=size_bytes,
        ffmpeg_command=cmd,
        returncode=returncode,
        stderr=stderr,
    )


def create_segment(
    image_path: str,
    audio_path: str,
    output_path: str,
    duration: float,
    overlays: list[OverlaySpec],
    resolution: str = "1920x1080",
    fps: int = 25,
    crf: int = 23,
    preset: str = "medium",
    audio_bitrate: str = "192k",
    font: str = "NotoSans-Bold",
    fade_in_duration: float = 0.0,  # Sprint 10: fade in duration (seconds)
    fade_out_duration: float = 0.0,  # Sprint 10: fade out duration (seconds)
    timeout_seconds: int = 300,
    dry_run: bool = False,
    # Video quality enhancements
    ken_burns_pattern: str | None = None,
    ken_burns_zoom_ratio: float = 0.04,
    animated_lower_thirds: bool = False,
    lower_third_slide_duration: float = 0.4,
    lower_third_accent_color: str = "#F7931A",
    ticker_text: str | None = None,
    ticker_speed: int = 80,
    ticker_height: int = 50,
    ticker_fontsize: int = 28,
    color_correction: bool = False,
    color_saturation: float = 0.85,
    color_brightness: float = 0.02,
    color_blue_shift: float = 0.05,
) -> SegmentResult:
    """Create a video segment from image + audio + overlays.

    Args:
        image_path: Path to image file
        audio_path: Path to audio file
        output_path: Path for output video
        duration: Duration in seconds
        overlays: List of text overlays
        resolution: Output resolution (WxH)
        fps: Framerate
        crf: H.264 quality (0-51, lower = better)
        preset: H.264 encoding speed preset
        audio_bitrate: AAC audio bitrate
        font: Font name for text overlays
        fade_in_duration: Fade in duration (Sprint 10)
        fade_out_duration: Fade out duration (Sprint 10)
        timeout_seconds: Max execution time
        dry_run: If True, build command but don't execute
        ken_burns_pattern: Movement pattern or None to disable
        ken_burns_zoom_ratio: Total zoom range for Ken Burns
        animated_lower_thirds: Enable animated lower third overlays
        lower_third_slide_duration: Slide-in animation duration
        lower_third_accent_color: Accent color for lower third stripe
        ticker_text: Scrolling ticker text or None to disable
        ticker_speed: Ticker scroll speed in px/sec
        ticker_height: Ticker bar height in pixels
        ticker_fontsize: Ticker text font size
        color_correction: Enable news film color correction
        color_saturation: Color correction saturation
        color_brightness: Color correction brightness
        color_blue_shift: Color correction blue shift

    Returns:
        SegmentResult with paths and metadata

    Raises:
        FileNotFoundError: If image or audio doesn't exist
        RuntimeError: If ffmpeg execution fails
    """
    t_start = time.monotonic()

    # Validate inputs
    if not Path(image_path).exists():
        raise FileNotFoundError(f"Image not found: {image_path}")
    if not Path(audio_path).exists():
        raise FileNotFoundError(f"Audio not found: {audio_path}")

    # Build filter_complex
    width, height = resolution.split("x")

    if ken_burns_pattern:
        kb_filter = _build_kenburns_filter(
            ken_burns_pattern,
            duration,
            resolution,
            fps,
            ken_burns_zoom_ratio,
        )
        filter_parts = [
            f"[0:v]{kb_filter},settb=expr=1/{fps},format=yuv420p,setparams=range=limited[raw]"
        ]
    else:
        # Standard: scale and pad image to exact resolution
        filter_parts = [
            f"[0:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,"
            f"fps={fps},settb=expr=1/{fps},format=yuv420p,setparams=range=limited[raw]"
        ]

    # Color correction (applied before overlays)
    if color_correction:
        cc_filter = _build_color_correction_filter(
            color_saturation,
            color_brightness,
            color_blue_shift,
        )
        filter_parts.append(f"[raw]{cc_filter}[scaled]")
    else:
        filter_parts.append("[raw]copy[scaled]")

    # Build overlay chain
    font_path = find_font_path(font) if (overlays or ticker_text) else None
    image_inputs: list[str] = []
    has_overlays = bool(overlays) or bool(ticker_text)

    if has_overlays:
        last_label = "scaled"
        filter_idx = 0

        # Text overlays
        for overlay in overlays:
            if animated_lower_thirds and overlay.overlay_type == "lower_third":
                # Animated lower third: multiple filter strings
                lt_filters = _build_animated_lower_third(
                    overlay,
                    font_path,
                    slide_duration=lower_third_slide_duration,
                    accent_color=lower_third_accent_color,
                )
                for lt_f in lt_filters:
                    out_label = f"ov{filter_idx}"
                    filter_parts.append(f"[{last_label}]{lt_f}[{out_label}]")
                    last_label = out_label
                    filter_idx += 1
            elif overlay.overlay_type == "location_map":
                out_label = f"ov{filter_idx}"
                filter_parts.extend(
                    _build_image_overlay(overlay, 2 + len(image_inputs), last_label, out_label)
                )
                image_inputs.append(overlay.text)
                last_label = out_label
                filter_idx += 1
            elif overlay.overlay_type in _PANEL_BUILDERS:
                for kf_filter in _PANEL_BUILDERS[overlay.overlay_type](
                    overlay, font_path, accent_color=lower_third_accent_color
                ):
                    out_label = f"ov{filter_idx}"
                    filter_parts.append(f"[{last_label}]{kf_filter}[{out_label}]")
                    last_label = out_label
                    filter_idx += 1
            else:
                drawtext_filter = _build_drawtext_filter(overlay, font_path)
                out_label = f"ov{filter_idx}"
                filter_parts.append(f"[{last_label}]{drawtext_filter}[{out_label}]")
                last_label = out_label
                filter_idx += 1

        # News ticker (after overlays, before fade)
        if ticker_text:
            ticker_filters = _build_ticker_filters(
                ticker_text,
                font_path,
                ticker_speed,
                ticker_height,
                ticker_fontsize,
            )
            for tf in ticker_filters:
                out_label = f"ov{filter_idx}"
                filter_parts.append(f"[{last_label}]{tf}[{out_label}]")
                last_label = out_label
                filter_idx += 1

        # Rename last overlay label to pre_fade
        filter_parts.append(f"[{last_label}]copy[pre_fade]")
    else:
        filter_parts.append("[scaled]copy[pre_fade]")

    fade_input = "pre_fade"

    # Add fade filters (Sprint 10)
    if fade_in_duration > 0 or fade_out_duration > 0:
        fade_filters = []
        if fade_in_duration > 0:
            fade_filters.append(f"fade=t=in:st=0:d={fade_in_duration}")
        if fade_out_duration > 0:
            fade_out_start = max(0, duration - fade_out_duration)
            fade_filters.append(f"fade=t=out:st={fade_out_start}:d={fade_out_duration}")
        fade_chain = ",".join(fade_filters)
        filter_parts.append(f"[{fade_input}]{fade_chain}[v]")
    else:
        # No fades: rename final label
        filter_parts.append(f"[{fade_input}]copy[v]")

    filter_complex = ";".join(filter_parts)

    # Build ffmpeg command
    cmd = [
        "ffmpeg",
        "-y",
        "-loop",
        "1",  # Loop image
        "-i",
        image_path,
        "-i",
        audio_path,
        *[arg for path in image_inputs for arg in ("-loop", "1", "-i", path)],
        "-filter_complex",
        filter_complex,
        "-map",
        "[v]",
        "-map",
        "1:a",
    ]

    # Add audio fade filter (Sprint 10)
    if fade_in_duration > 0 or fade_out_duration > 0:
        audio_filters = []
        if fade_in_duration > 0:
            audio_filters.append(f"afade=t=in:st=0:d={fade_in_duration}")
        if fade_out_duration > 0:
            afade_out_start = max(0, duration - fade_out_duration)
            audio_filters.append(f"afade=t=out:st={afade_out_start}:d={fade_out_duration}")
        cmd.extend(["-af", ",".join(audio_filters)])

    # Continue with codec and output settings
    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            preset,
            "-crf",
            str(crf),
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(fps),
            "-video_track_timescale",
            str(fps * 512),
            "-c:a",
            "aac",
            "-b:a",
            audio_bitrate,
            "-ac",
            "2",
            "-ar",
            "44100",
            "-t",
            str(duration),
            "-shortest",
            output_path,
        ]
    )

    if dry_run:
        logger.info("Dry-run: would run ffmpeg command (not executing)")
        # Create empty placeholder file
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).touch()
        return SegmentResult(
            segment_path=output_path,
            duration_seconds=duration,
            size_bytes=0,
            ffmpeg_command=cmd,
            returncode=0,
            stderr="[dry-run]",
        )

    # Execute ffmpeg
    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)

    elapsed = time.monotonic() - t_start
    logger.info("Segment render took %.1fs: %s", elapsed, output_path)

    # Get output file size
    size_bytes = 0
    if Path(output_path).exists():
        size_bytes = Path(output_path).stat().st_size

    if returncode != 0:
        raise RuntimeError(f"ffmpeg segment creation failed (exit code {returncode}): {stderr}")

    return SegmentResult(
        segment_path=output_path,
        duration_seconds=duration,
        size_bytes=size_bytes,
        ffmpeg_command=cmd,
        returncode=returncode,
        stderr=stderr,
    )


def normalize_video_clip(
    input_path: str,
    output_path: str,
    target_duration: float | None = None,
    resolution: str = "1920x1080",
    fps: int = 25,
    crf: int = 23,
    preset: str = "medium",
    timeout_seconds: int = 300,
    dry_run: bool = False,
) -> SegmentResult:
    """Normalize a stock video clip for render pipeline compatibility.

    - Scale and pad to target resolution (preserving aspect ratio)
    - Transcode to H.264/yuv420p
    - Match target FPS
    - Strip audio track
    - Optionally trim to target_duration

    Args:
        input_path: Path to input video file
        output_path: Path for normalized output video
        target_duration: Optional duration to trim to (seconds)
        resolution: Target resolution (WxH)
        fps: Target framerate
        crf: H.264 quality (0-51, lower = better)
        preset: H.264 encoding speed preset
        timeout_seconds: Max execution time
        dry_run: If True, build command but don't execute

    Returns:
        SegmentResult with paths and metadata

    Raises:
        FileNotFoundError: If input doesn't exist
        RuntimeError: If ffmpeg execution fails
    """
    if not Path(input_path).exists():
        raise FileNotFoundError(f"Video not found: {input_path}")

    width, height = resolution.split("x")

    filter_complex = (
        f"[0:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,"
        f"format=yuv420p,"
        f"fps={fps}[v]"
    )

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        input_path,
        "-filter_complex",
        filter_complex,
        "-map",
        "[v]",
        "-an",  # Strip audio
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-crf",
        str(crf),
    ]

    if target_duration is not None:
        cmd.extend(["-t", str(target_duration)])

    cmd.append(output_path)

    if dry_run:
        logger.info("Dry-run: would normalize video clip (not executing)")
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).touch()
        return SegmentResult(
            segment_path=output_path,
            duration_seconds=target_duration or 0.0,
            size_bytes=0,
            ffmpeg_command=cmd,
            returncode=0,
            stderr="[dry-run]",
        )

    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)

    size_bytes = 0
    if Path(output_path).exists():
        size_bytes = Path(output_path).stat().st_size

    if returncode != 0:
        raise RuntimeError(f"ffmpeg video normalization failed (exit code {returncode}): {stderr}")

    return SegmentResult(
        segment_path=output_path,
        duration_seconds=target_duration or 0.0,
        size_bytes=size_bytes,
        ffmpeg_command=cmd,
        returncode=returncode,
        stderr=stderr,
    )


def create_video_segment(
    video_path: str,
    audio_path: str,
    output_path: str,
    duration: float,
    overlays: list[OverlaySpec],
    resolution: str = "1920x1080",
    fps: int = 25,
    crf: int = 23,
    preset: str = "medium",
    audio_bitrate: str = "192k",
    font: str = "NotoSans-Bold",
    fade_in_duration: float = 0.0,
    fade_out_duration: float = 0.0,
    timeout_seconds: int = 300,
    dry_run: bool = False,
    # Video quality enhancements (subset — no Ken Burns for video clips)
    animated_lower_thirds: bool = False,
    lower_third_slide_duration: float = 0.4,
    lower_third_accent_color: str = "#F7931A",
    ticker_text: str | None = None,
    ticker_speed: int = 80,
    ticker_height: int = 50,
    ticker_fontsize: int = 28,
    color_correction: bool = False,
    color_saturation: float = 0.85,
    color_brightness: float = 0.02,
    color_blue_shift: float = 0.05,
) -> SegmentResult:
    """Create a video segment from a video clip + TTS audio + overlays.

    Similar to create_segment() but input is a video file, not a still image.
    Uses -stream_loop -1 to loop short clips to fill the chapter duration.
    """
    t_start = time.monotonic()

    if not Path(video_path).exists():
        raise FileNotFoundError(f"Video not found: {video_path}")
    if not Path(audio_path).exists():
        raise FileNotFoundError(f"Audio not found: {audio_path}")

    width, height = resolution.split("x")

    # Build filter_complex
    filter_parts = [
        f"[0:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,"
        f"fps={fps},settb=expr=1/{fps},format=yuv420p,setparams=range=limited[raw]"
    ]

    # Color correction
    if color_correction:
        cc_filter = _build_color_correction_filter(
            color_saturation,
            color_brightness,
            color_blue_shift,
        )
        filter_parts.append(f"[raw]{cc_filter}[scaled]")
    else:
        filter_parts.append("[raw]copy[scaled]")

    # Build overlay chain
    font_path = find_font_path(font) if (overlays or ticker_text) else None
    image_inputs: list[str] = []
    has_overlays = bool(overlays) or bool(ticker_text)

    if has_overlays:
        last_label = "scaled"
        filter_idx = 0

        for overlay in overlays:
            if animated_lower_thirds and overlay.overlay_type == "lower_third":
                lt_filters = _build_animated_lower_third(
                    overlay,
                    font_path,
                    slide_duration=lower_third_slide_duration,
                    accent_color=lower_third_accent_color,
                )
                for lt_f in lt_filters:
                    out_label = f"ov{filter_idx}"
                    filter_parts.append(f"[{last_label}]{lt_f}[{out_label}]")
                    last_label = out_label
                    filter_idx += 1
            elif overlay.overlay_type == "location_map":
                out_label = f"ov{filter_idx}"
                filter_parts.extend(
                    _build_image_overlay(overlay, 2 + len(image_inputs), last_label, out_label)
                )
                image_inputs.append(overlay.text)
                last_label = out_label
                filter_idx += 1
            elif overlay.overlay_type in _PANEL_BUILDERS:
                for kf_filter in _PANEL_BUILDERS[overlay.overlay_type](
                    overlay, font_path, accent_color=lower_third_accent_color
                ):
                    out_label = f"ov{filter_idx}"
                    filter_parts.append(f"[{last_label}]{kf_filter}[{out_label}]")
                    last_label = out_label
                    filter_idx += 1
            else:
                drawtext_filter = _build_drawtext_filter(overlay, font_path)
                out_label = f"ov{filter_idx}"
                filter_parts.append(f"[{last_label}]{drawtext_filter}[{out_label}]")
                last_label = out_label
                filter_idx += 1

        if ticker_text:
            ticker_filters = _build_ticker_filters(
                ticker_text,
                font_path,
                ticker_speed,
                ticker_height,
                ticker_fontsize,
            )
            for tf in ticker_filters:
                out_label = f"ov{filter_idx}"
                filter_parts.append(f"[{last_label}]{tf}[{out_label}]")
                last_label = out_label
                filter_idx += 1

        filter_parts.append(f"[{last_label}]copy[pre_fade]")
    else:
        filter_parts.append("[scaled]copy[pre_fade]")

    fade_input = "pre_fade"

    if fade_in_duration > 0 or fade_out_duration > 0:
        fade_filters = []
        if fade_in_duration > 0:
            fade_filters.append(f"fade=t=in:st=0:d={fade_in_duration}")
        if fade_out_duration > 0:
            fade_out_start = max(0, duration - fade_out_duration)
            fade_filters.append(f"fade=t=out:st={fade_out_start}:d={fade_out_duration}")
        fade_chain = ",".join(fade_filters)
        filter_parts.append(f"[{fade_input}]{fade_chain}[v]")
    else:
        filter_parts.append(f"[{fade_input}]copy[v]")

    filter_complex = ";".join(filter_parts)

    # Build ffmpeg command — key difference: -stream_loop -1 before -i video
    cmd = [
        "ffmpeg",
        "-y",
        "-stream_loop",
        "-1",
        "-i",
        video_path,
        "-i",
        audio_path,
        *[arg for path in image_inputs for arg in ("-loop", "1", "-i", path)],
        "-filter_complex",
        filter_complex,
        "-map",
        "[v]",
        "-map",
        "1:a",
    ]

    # Add audio fade filter
    if fade_in_duration > 0 or fade_out_duration > 0:
        audio_filters = []
        if fade_in_duration > 0:
            audio_filters.append(f"afade=t=in:st=0:d={fade_in_duration}")
        if fade_out_duration > 0:
            afade_out_start = max(0, duration - fade_out_duration)
            audio_filters.append(f"afade=t=out:st={afade_out_start}:d={fade_out_duration}")
        cmd.extend(["-af", ",".join(audio_filters)])

    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            preset,
            "-crf",
            str(crf),
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(fps),
            "-video_track_timescale",
            str(fps * 512),
            "-c:a",
            "aac",
            "-b:a",
            audio_bitrate,
            "-ac",
            "2",
            "-ar",
            "44100",
            "-t",
            str(duration),
            "-shortest",
            output_path,
        ]
    )

    if dry_run:
        logger.info("Dry-run: would run ffmpeg video segment command (not executing)")
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).touch()
        return SegmentResult(
            segment_path=output_path,
            duration_seconds=duration,
            size_bytes=0,
            ffmpeg_command=cmd,
            returncode=0,
            stderr="[dry-run]",
        )

    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)

    elapsed = time.monotonic() - t_start
    logger.info("Video segment render took %.1fs: %s", elapsed, output_path)

    size_bytes = 0
    if Path(output_path).exists():
        size_bytes = Path(output_path).stat().st_size

    if returncode != 0:
        raise RuntimeError(
            f"ffmpeg video segment creation failed (exit code {returncode}): {stderr}"
        )

    return SegmentResult(
        segment_path=output_path,
        duration_seconds=duration,
        size_bytes=size_bytes,
        ffmpeg_command=cmd,
        returncode=returncode,
        stderr=stderr,
    )


def replace_audio_track(
    video_path: str,
    audio_path: str,
    output_path: str,
    audio_bitrate: str = "192k",
    timeout_seconds: int = 600,
    dry_run: bool = False,
) -> SegmentResult:
    """Put an audio file onto an existing video without re-encoding the video.

    Used to build a chapter whose picture changes with the presenter: the shots
    are rendered silently and joined, then the chapter's own narration track is
    laid over the result. The audio therefore stays exactly the file TTS
    produced, including the pauses between speakers.
    """
    if not Path(video_path).exists():
        raise FileNotFoundError(f"Video not found: {video_path}")
    if not Path(audio_path).exists():
        raise FileNotFoundError(f"Audio not found: {audio_path}")

    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        video_path,
        "-i",
        audio_path,
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        audio_bitrate,
        # Every other segment is written as 44.1 kHz stereo. The narration MP3 is
        # mono, and the concat demuxer cannot join segments whose channel layout
        # differs - the joined file then plays silence for the mono parts. So the
        # replacement track is resampled to match the rest of the programme.
        "-ac",
        "2",
        "-ar",
        "44100",
        "-shortest",
        output_path,
    ]
    if dry_run:
        return SegmentResult(
            segment_path=output_path,
            duration_seconds=0.0,
            size_bytes=0,
            ffmpeg_command=cmd,
            returncode=0,
            stderr="[dry-run]",
        )

    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)
    if returncode != 0:
        raise RuntimeError(f"ffmpeg audio replacement failed (exit code {returncode}): {stderr}")

    duration_seconds = 0.0
    try:
        duration_seconds = probe_media(output_path).duration_seconds
    except Exception as exc:  # noqa: BLE001 - duration is informational only
        logger.warning("Could not probe duration of %s: %s", output_path, exc)

    return SegmentResult(
        segment_path=output_path,
        duration_seconds=duration_seconds,
        size_bytes=Path(output_path).stat().st_size,
        ffmpeg_command=cmd,
        returncode=returncode,
        stderr=stderr,
    )


def _audio_layout(path: str) -> tuple[str, str, str] | None:
    """Return (codec, channels, sample_rate) of the first audio stream, if any."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=codec_name,channels,sample_rate",
                "-of",
                "csv=p=0",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # noqa: BLE001
        logger.warning("Could not probe audio layout of %s: %s", path, exc)
        return None
    line = (result.stdout or "").strip().splitlines()
    if result.returncode != 0 or not line:
        return None
    parts = [p.strip() for p in line[0].split(",")]
    if len(parts) < 3:
        return None
    return (parts[0], parts[1], parts[2])


def _assert_uniform_audio(segment_paths: list[str]) -> None:
    """Fail loudly when the segments do not share one audio layout.

    The concat demuxer copies streams, so it cannot join segments whose codec,
    channel count or sample rate differ. It does not error out either - it writes
    a file that simply plays silence for the odd segments. Catching the mismatch
    here turns a silent, hard-to-spot defect into a readable failure.
    """
    layouts: dict[tuple[str, str, str], list[str]] = {}
    for seg_path in segment_paths:
        layout = _audio_layout(seg_path)
        if layout is None:
            continue
        layouts.setdefault(layout, []).append(Path(seg_path).name)
    if len(layouts) < 2:
        return
    detail = "; ".join(
        f"{'/'.join(layout)}: {', '.join(names)}" for layout, names in sorted(layouts.items())
    )
    raise RuntimeError(f"Segments have mismatched audio layouts and would play silent - {detail}")


def join_with_dissolves(
    pieces: list[tuple[str, float]],
    dissolve_before: list[bool],
    output_path: str,
    *,
    dissolve_seconds: float,
    fps: int,
    crf: int = 23,
    preset: str = "medium",
    lead_frame: str | None = None,
    timeout_seconds: int = 600,
) -> None:
    """Join silent shots, cross-dissolving where *dissolve_before* says so.

    The joined picture keeps exactly the summed length of *pieces*: the outgoing
    shot is held on its last frame for the dissolve instead of eating into
    either shot, so the narration laid over it later stays in sync. A
    *lead_frame* (the last picture of the previous chapter) dissolves into the
    first shot without lengthening it.
    """
    if not pieces or len(dissolve_before) != len(pieces):
        raise ValueError("Every piece needs exactly one dissolve flag")
    d = float(dissolve_seconds)
    norm = f"settb=AVTB,fps={fps},format=yuv420p,setsar=1"
    cmd = ["ffmpeg", "-y"]
    filters: list[str] = []
    offset = 0
    if lead_frame:
        cmd += ["-loop", "1", "-framerate", str(fps), "-t", f"{d:.3f}", "-i", lead_frame]
        offset = 1
    for path, _ in pieces:
        cmd += ["-i", path]
    for i in range(offset + len(pieces)):
        filters.append(f"[{i}:v]{norm}[v{i}]")

    if lead_frame:
        current, length = "v0", d
        first_dissolve = True
    else:
        current, length = "v0", float(pieces[0][1])
        first_dissolve = False
    start = 0 if lead_frame else 1
    for n, index in enumerate(range(start, len(pieces))):
        label = f"v{index + offset}"
        out = f"j{n}"
        if first_dissolve and index == 0:
            filters.append(
                f"[{current}][{label}]xfade=transition=fade:duration={d:.3f}:offset=0[{out}]"
            )
            length = float(pieces[0][1])
        elif dissolve_before[index]:
            filters.append(
                f"[{current}]tpad=stop_mode=clone:stop_duration={d:.3f}[h{n}];"
                f"[h{n}][{label}]xfade=transition=fade:duration={d:.3f}:"
                f"offset={length:.3f}[{out}]"
            )
            length += float(pieces[index][1])
        else:
            filters.append(f"[{current}][{label}]concat=n=2:v=1:a=0[{out}]")
            length += float(pieces[index][1])
        current = out

    cmd += [
        "-filter_complex",
        ";".join(filters),
        "-map",
        f"[{current}]",
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-crf",
        str(crf),
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(fps),
        "-t",
        f"{length:.3f}",
        "-movflags",
        "+faststart",
        output_path,
    ]
    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)
    if returncode != 0:
        raise RuntimeError(f"ffmpeg dissolve join failed: {stderr[-500:]}")


def extract_last_frame(video_path: str, output_path: str, timeout_seconds: int = 60) -> None:
    """Write the final picture of *video_path* as a still image."""
    cmd = [
        "ffmpeg",
        "-y",
        "-sseof",
        "-0.1",
        "-i",
        video_path,
        "-update",
        "1",
        "-frames:v",
        "1",
        output_path,
    ]
    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)
    if returncode != 0 or not Path(output_path).exists():
        raise RuntimeError(f"Could not extract the last frame of {video_path}: {stderr[-300:]}")


def extract_first_frame(video_path: str, output_path: str, timeout_seconds: int = 60) -> None:
    """Write the first picture of *video_path* as a still image."""
    cmd = ["ffmpeg", "-y", "-i", video_path, "-update", "1", "-frames:v", "1", output_path]
    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)
    if returncode != 0 or not Path(output_path).exists():
        raise RuntimeError(f"Could not extract the first frame of {video_path}: {stderr[-300:]}")


def detect_pauses(
    audio_path: str,
    start: float,
    duration: float,
    *,
    noise_db: float = -32.0,
    min_silence: float = 0.25,
    timeout_seconds: int = 60,
) -> list[float]:
    """Midpoints of speech pauses within a window of *audio_path*, relative to *start*."""
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-ss",
        f"{max(start, 0.0):.3f}",
        "-t",
        f"{duration:.3f}",
        "-i",
        audio_path,
        "-af",
        f"silencedetect=n={noise_db}dB:d={min_silence}",
        "-f",
        "null",
        "-",
    ]
    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)
    if returncode != 0:
        return []
    pauses: list[float] = []
    begin = None
    for line in stderr.splitlines():
        if "silence_start:" in line:
            try:
                begin = float(line.split("silence_start:")[1].split()[0])
            except (IndexError, ValueError):
                begin = None
        elif "silence_end:" in line and begin is not None:
            try:
                end = float(line.split("silence_end:")[1].split()[0])
            except (IndexError, ValueError):
                begin = None
                continue
            pauses.append(round((begin + end) / 2, 3))
            begin = None
    return pauses


def concatenate_segments(
    segment_paths: list[str],
    output_path: str,
    timeout_seconds: int = 600,
    dry_run: bool = False,
) -> ConcatResult:
    """Concatenate video segments into single output.

    Args:
        segment_paths: List of segment video paths (in order)
        output_path: Path for concatenated output
        timeout_seconds: Max execution time
        dry_run: If True, build command but don't execute

    Returns:
        ConcatResult with metadata

    Raises:
        ValueError: If segment_paths is empty
        FileNotFoundError: If any segment doesn't exist
        RuntimeError: If ffmpeg execution fails
    """
    if not segment_paths:
        raise ValueError("No segments to concatenate")

    # Validate all segments exist
    for seg_path in segment_paths:
        if not Path(seg_path).exists():
            raise FileNotFoundError(f"Segment not found: {seg_path}")

    if not dry_run:
        _assert_uniform_audio(segment_paths)

    # Create concat list file (must use absolute paths)
    concat_list_path = Path(output_path).parent / "concat_list.txt"
    concat_list_path.parent.mkdir(parents=True, exist_ok=True)

    with open(concat_list_path, "w", encoding="utf-8") as f:
        for seg_path in segment_paths:
            abs_path = Path(seg_path).absolute()
            # ffmpeg concat format: file '/absolute/path/to/file.mp4'
            f.write(f"file '{abs_path}'\n")

    # Build ffmpeg command
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_list_path),
        "-c",
        "copy",  # Stream copy (no re-encoding)
        # Move moov atom to the front so browsers can start streaming and
        # decoding audio immediately instead of waiting for the full file.
        # Without this, HTML5 <video> often plays video but drops/mutes audio
        # until the entire moov table has downloaded.
        "-movflags",
        "+faststart",
        output_path,
    ]

    if dry_run:
        logger.info("Dry-run: would concatenate %d segments", len(segment_paths))
        Path(output_path).touch()
        return ConcatResult(
            output_path=output_path,
            duration_seconds=0.0,
            size_bytes=0,
            segment_count=len(segment_paths),
            ffmpeg_command=cmd,
            returncode=0,
            stderr="[dry-run]",
        )

    # Execute ffmpeg
    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)

    # Get output metadata
    size_bytes = 0
    duration_seconds = 0.0
    if Path(output_path).exists():
        size_bytes = Path(output_path).stat().st_size
        try:
            media_info = probe_media(output_path)
            duration_seconds = media_info.duration_seconds
        except Exception as e:
            logger.warning("Could not probe concatenated video duration: %s", e)

    if returncode != 0:
        raise RuntimeError(f"ffmpeg concatenation failed (exit code {returncode}): {stderr}")

    return ConcatResult(
        output_path=output_path,
        duration_seconds=duration_seconds,
        size_bytes=size_bytes,
        segment_count=len(segment_paths),
        ffmpeg_command=cmd,
        returncode=returncode,
        stderr=stderr,
    )


def burn_in_subtitles(
    video_path: str,
    subtitle_path: str,
    output_path: str,
    *,
    crf: int = 23,
    preset: str = "medium",
    timeout_seconds: int = 1800,
    dry_run: bool = False,
) -> int:
    """Write a second copy of *video_path* with the subtitles in the picture.

    One pass over the finished video rather than a filter in every segment:
    the version without subtitles is the one that gets published, so it must
    not pay for the one that does. The audio is copied untouched — it has
    already been levelled and re-encoding it here would only lose quality.

    Returns the size of the written file in bytes.
    """
    if not Path(video_path).exists():
        raise FileNotFoundError(f"Video not found: {video_path}")
    if not Path(subtitle_path).exists():
        raise FileNotFoundError(f"Subtitle file not found: {subtitle_path}")

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        video_path,
        "-vf",
        _build_subtitles_filter(subtitle_path),
        "-c:v",
        "libx264",
        "-crf",
        str(crf),
        "-preset",
        preset,
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        output_path,
    ]

    if dry_run:
        logger.info("Dry-run: would burn %s into %s", subtitle_path, video_path)
        Path(output_path).touch()
        return 0

    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)
    if returncode != 0:
        raise RuntimeError(f"ffmpeg subtitle burn-in failed (exit code {returncode}): {stderr}")
    return Path(output_path).stat().st_size if Path(output_path).exists() else 0


def probe_media(file_path: str) -> MediaInfo:
    """Probe media file with ffprobe.

    Args:
        file_path: Path to media file

    Returns:
        MediaInfo with metadata

    Raises:
        FileNotFoundError: If file doesn't exist
        RuntimeError: If ffprobe fails
    """
    if not Path(file_path).exists():
        raise FileNotFoundError(f"Media file not found: {file_path}")

    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        file_path,
    ]

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

        if result.returncode != 0:
            raise RuntimeError(f"ffprobe failed: {result.stderr}")

        data = json.loads(result.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        raise RuntimeError(f"ffprobe execution failed: {e}") from e

    # Extract metadata
    format_info = data.get("format", {})
    duration_seconds = float(format_info.get("duration", 0.0))
    size_bytes = int(format_info.get("size", 0))
    format_name = format_info.get("format_name", "unknown")

    # Find video and audio streams
    video_stream = None
    audio_stream = None
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video" and not video_stream:
            video_stream = stream
        elif stream.get("codec_type") == "audio" and not audio_stream:
            audio_stream = stream

    width = video_stream.get("width") if video_stream else None
    height = video_stream.get("height") if video_stream else None
    codec_video = video_stream.get("codec_name") if video_stream else None
    codec_audio = audio_stream.get("codec_name") if audio_stream else None

    return MediaInfo(
        duration_seconds=duration_seconds,
        width=width,
        height=height,
        codec_video=codec_video,
        codec_audio=codec_audio,
        size_bytes=size_bytes,
        format_name=format_name,
    )


def extract_audio_clip(
    input_path: str,
    output_path: str,
    *,
    start_seconds: float,
    end_seconds: float,
    timeout: int = 120,
) -> str:
    """Extract a bounded MP3 clip for selective transcription."""
    if not Path(input_path).exists():
        raise FileNotFoundError(f"Media file not found: {input_path}")
    if start_seconds < 0:
        raise ValueError("start_seconds must be non-negative")
    if end_seconds <= start_seconds:
        raise ValueError("end_seconds must be greater than start_seconds")

    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-ss",
        f"{start_seconds:.3f}",
        "-i",
        input_path,
        "-t",
        f"{end_seconds - start_seconds:.3f}",
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-codec:a",
        "libmp3lame",
        "-b:a",
        "64k",
        "-y",
        output_path,
    ]
    returncode, stderr = _run_ffmpeg(cmd, timeout)
    if returncode != 0:
        raise RuntimeError(f"ffmpeg audio clip extraction failed: {stderr}")
    if not Path(output_path).exists():
        raise RuntimeError(f"ffmpeg did not create audio clip: {output_path}")
    return output_path


def generate_test_video(
    output_path: str,
    duration: float = 2.0,
    resolution: str = "1920x1080",
    fps: int = 25,
    dry_run: bool = False,
) -> SegmentResult:
    """Generate a synthetic test video using ffmpeg's testsrc2 filter.

    No external input files needed — uses lavfi source. Intended for
    hardware smoke-testing the video pipeline on the target device.

    Args:
        output_path: Destination path for the generated MP4.
        duration: Duration in seconds (default 2s).
        resolution: Output resolution as WxH (default 1920x1080).
        fps: Frame rate (default 25).
        dry_run: If True, build command but don't execute.

    Returns:
        SegmentResult with command and metadata.

    Raises:
        RuntimeError: If ffmpeg fails.
    """
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=duration={duration}:size={resolution}:rate={fps}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-crf",
        "23",
        output_path,
    ]

    if dry_run:
        logger.info("Dry-run: would generate test video (not executing)")
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).touch()
        return SegmentResult(
            segment_path=output_path,
            duration_seconds=duration,
            size_bytes=0,
            ffmpeg_command=cmd,
            returncode=0,
            stderr="[dry-run]",
        )

    returncode, stderr = _run_ffmpeg(cmd, 60)
    size_bytes = Path(output_path).stat().st_size if Path(output_path).exists() else 0

    if returncode != 0:
        raise RuntimeError(f"Test video generation failed (exit {returncode}): {stderr}")

    return SegmentResult(
        segment_path=output_path,
        duration_seconds=duration,
        size_bytes=size_bytes,
        ffmpeg_command=cmd,
        returncode=returncode,
        stderr=stderr,
    )


def generate_silent_audio(
    output_path: str,
    duration: float = 2.0,
    sample_rate: int = 44100,
    dry_run: bool = False,
) -> SegmentResult:
    """Generate a silent AAC audio file using ffmpeg's anullsrc filter.

    No external input files needed. Intended for hardware smoke-testing
    the TTS audio path on the target device alongside generate_test_video().

    Args:
        output_path: Destination path for the generated M4A/AAC file.
        duration: Duration in seconds (default 2s).
        sample_rate: Sample rate in Hz (default 44100).
        dry_run: If True, build command but don't execute.

    Returns:
        SegmentResult with command and metadata.

    Raises:
        RuntimeError: If ffmpeg fails.
    """
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"anullsrc=r={sample_rate}:cl=stereo",
        "-t",
        str(duration),
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        output_path,
    ]

    if dry_run:
        logger.info("Dry-run: would generate silent audio (not executing)")
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).touch()
        return SegmentResult(
            segment_path=output_path,
            duration_seconds=duration,
            size_bytes=0,
            ffmpeg_command=cmd,
            returncode=0,
            stderr="[dry-run]",
        )

    returncode, stderr = _run_ffmpeg(cmd, 60)
    size_bytes = Path(output_path).stat().st_size if Path(output_path).exists() else 0

    if returncode != 0:
        raise RuntimeError(f"Silent audio generation failed (exit {returncode}): {stderr}")

    return SegmentResult(
        segment_path=output_path,
        duration_seconds=duration,
        size_bytes=size_bytes,
        ffmpeg_command=cmd,
        returncode=returncode,
        stderr=stderr,
    )


def prepend_silence(
    input_path: str, output_path: str, seconds: float, timeout_seconds: int = 120
) -> None:
    """Write ``input_path`` with ``seconds`` of silence in front of it.

    ``.wav`` is written as PCM so a later encode is the only lossy step; any
    other suffix as MP3, the format the avatar provider already receives.
    """
    codec = (
        ["-c:a", "pcm_s16le"]
        if Path(output_path).suffix.lower() == ".wav"
        else ["-c:a", "libmp3lame", "-b:a", "192k"]
    )
    delay = max(0, round(seconds * 1000))
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        input_path,
        "-af",
        f"adelay=delays={delay}:all=1",
        *codec,
        output_path,
    ]
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)
    if returncode != 0:
        Path(output_path).unlink(missing_ok=True)
        raise RuntimeError(f"Could not prepend silence (exit {returncode}): {stderr[-400:]}")


def join_audio(
    inputs: list[str], output_path: str, gaps: list[float], timeout_seconds: int = 300
) -> None:
    """Concatenate audio as 44.1 kHz mono, ``gaps[i]`` of silence after input i.

    ``.wav`` is written as PCM, so its length is exact to the sample; any other
    suffix as MP3.
    """
    if not inputs or len(gaps) != len(inputs) - 1:
        raise ValueError("join_audio needs one gap fewer than inputs")
    cmd = ["ffmpeg", "-y"]
    for path in inputs:
        cmd += ["-i", path]
    filters: list[str] = []
    labels: list[str] = []
    for index in range(len(inputs)):
        filters.append(f"[{index}:a]aresample=44100,aformat=channel_layouts=mono[a{index}]")
        labels.append(f"[a{index}]")
        if index < len(gaps) and gaps[index] > 0:
            filters.append(f"anullsrc=r=44100:cl=mono:d={gaps[index]:.3f}[g{index}]")
            labels.append(f"[g{index}]")
    filters.append(f"{''.join(labels)}concat=n={len(labels)}:v=0:a=1[out]")
    cmd += ["-filter_complex", ";".join(filters), "-map", "[out]"]
    if Path(output_path).suffix.lower() == ".wav":
        cmd += ["-c:a", "pcm_s16le", output_path]
    else:
        cmd += ["-c:a", "libmp3lame", "-b:a", "192k", output_path]
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    returncode, stderr = _run_ffmpeg(cmd, timeout_seconds)
    if returncode != 0:
        Path(output_path).unlink(missing_ok=True)
        raise RuntimeError(f"Could not join audio (exit {returncode}): {stderr[-400:]}")


# ---------------------------------------------------------------------------
# Frame extraction & style filtering (frame-extraction pipeline)
# ---------------------------------------------------------------------------

_STYLE_FILTER_PRESETS: dict[str, str] = {
    "news_recolor": "hue=h=15:s=1.1,curves=vintage,vignette=PI/4,eq=contrast=1.05",
    "warm_tint": "colortemperature=temperature=6500,eq=saturation=1.1",
    "cool_tint": "colortemperature=temperature=4500,eq=saturation=0.9:contrast=1.05",
    "sketch": "edgedetect=low=0.1:high=0.3,negate,eq=contrast=1.2:brightness=0.05",
}


@dataclass
class ExtractedFrame:
    """Metadata for a single extracted keyframe."""

    frame_path: str
    timestamp_seconds: float
    scene_score: float
    width: int
    height: int
    size_bytes: int


def extract_keyframes(
    video_path: str,
    output_dir: str,
    scene_threshold: float = 0.3,
    min_interval_seconds: float = 2.0,
    max_frames: int = 100,
    timeout: int = 300,
    dry_run: bool = False,
) -> list[ExtractedFrame]:
    """Extract keyframes from *video_path* using ffmpeg scene-change detection.

    Writes PNG files into *output_dir* (``frame_0001.png``, …).

    Args:
        video_path: Input video file.
        output_dir: Directory to write frame images.
        scene_threshold: Scene-change threshold (0.0–1.0). Higher → fewer frames.
        min_interval_seconds: Minimum gap between consecutive frames.
        max_frames: Hard cap on frames extracted.
        timeout: Subprocess timeout in seconds.
        dry_run: If True, skip execution and return empty list.

    Returns:
        List of :class:`ExtractedFrame`, sorted by timestamp.
    """
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    if dry_run:
        logger.info("Dry-run: would extract keyframes from %s", video_path)
        return []

    # --- Pass 1: detect scene-change timestamps via showinfo ---------------
    detect_cmd = [
        "ffmpeg",
        "-i",
        video_path,
        "-filter:v",
        f"select='gt(scene,{scene_threshold})',showinfo",
        "-vsync",
        "vfr",
        "-f",
        "null",
        "-",
    ]
    returncode, stderr = _run_ffmpeg(detect_cmd, timeout)
    if returncode != 0:
        logger.warning("Scene detection failed (exit %d), falling back to interval", returncode)
        return _extract_uniform_frames(video_path, output_dir, max_frames, timeout)

    # Parse timestamps from showinfo lines:  pts_time:12.345
    import re

    timestamps: list[float] = []
    for m in re.finditer(r"pts_time:\s*([\d.]+)", stderr):
        ts = float(m.group(1))
        if not timestamps or (ts - timestamps[-1]) >= min_interval_seconds:
            timestamps.append(ts)
            if len(timestamps) >= max_frames:
                break

    if not timestamps:
        logger.warning("No scene changes detected, falling back to interval extraction")
        return _extract_uniform_frames(video_path, output_dir, max_frames, timeout)

    # --- Pass 2: extract frames at those timestamps ------------------------
    frames: list[ExtractedFrame] = []
    for idx, ts in enumerate(timestamps, 1):
        frame_file = str(out / f"frame_{idx:04d}.png")
        cmd = [
            "ffmpeg",
            "-ss",
            f"{ts:.3f}",
            "-i",
            video_path,
            "-frames:v",
            "1",
            "-y",
            frame_file,
        ]
        rc, err = _run_ffmpeg(cmd, 30)
        if rc != 0:
            logger.warning("Failed to extract frame at %.1fs: %s", ts, err)
            continue
        fp = Path(frame_file)
        if not fp.exists():
            continue
        info = _probe_image_dimensions(frame_file)
        frames.append(
            ExtractedFrame(
                frame_path=frame_file,
                timestamp_seconds=ts,
                scene_score=scene_threshold,  # actual score not available in pass-2
                width=info[0],
                height=info[1],
                size_bytes=fp.stat().st_size,
            )
        )
    return frames


def _extract_uniform_frames(
    video_path: str,
    output_dir: str,
    max_frames: int,
    timeout: int,
) -> list[ExtractedFrame]:
    """Fallback: extract evenly-spaced frames when scene detection fails."""
    info = probe_media(video_path)
    if info.duration_seconds <= 0:
        return []
    interval = max(info.duration_seconds / max_frames, 2.0)
    out = Path(output_dir)
    frames: list[ExtractedFrame] = []
    ts = 0.0
    idx = 0
    while ts < info.duration_seconds and idx < max_frames:
        idx += 1
        frame_file = str(out / f"frame_{idx:04d}.png")
        cmd = [
            "ffmpeg",
            "-ss",
            f"{ts:.3f}",
            "-i",
            video_path,
            "-frames:v",
            "1",
            "-y",
            frame_file,
        ]
        rc, _ = _run_ffmpeg(cmd, 30)
        fp = Path(frame_file)
        if rc == 0 and fp.exists():
            dim = _probe_image_dimensions(frame_file)
            frames.append(
                ExtractedFrame(
                    frame_path=frame_file,
                    timestamp_seconds=ts,
                    scene_score=0.0,
                    width=dim[0],
                    height=dim[1],
                    size_bytes=fp.stat().st_size,
                )
            )
        ts += interval
    return frames


def _probe_image_dimensions(path: str) -> tuple[int, int]:
    """Return (width, height) for an image via ffprobe, or (0, 0) on failure."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "json",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        data = json.loads(result.stdout)
        stream = data.get("streams", [{}])[0]
        return int(stream.get("width", 0)), int(stream.get("height", 0))
    except Exception:
        return 0, 0


def crop_frame(
    input_path: str,
    output_path: str,
    crop_region: tuple[int, int, int, int] | None = None,
    target_size: tuple[int, int] = (1920, 1080),
    timeout: int = 30,
    dry_run: bool = False,
) -> str:
    """Crop and scale a frame image.

    Args:
        input_path: Source image file.
        output_path: Destination image file.
        crop_region: ``(x, y, width, height)`` or *None* for full frame.
        target_size: ``(width, height)`` to scale to after cropping.
        timeout: Subprocess timeout.
        dry_run: If True, create an empty file and return immediately.

    Returns:
        Path to the output image.
    """
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)

    if dry_run:
        Path(output_path).touch()
        return output_path

    filters: list[str] = []
    if crop_region:
        x, y, w, h = crop_region
        filters.append(f"crop={w}:{h}:{x}:{y}")
    tw, th = target_size
    filters.append(f"scale={tw}:{th}")
    vf = ",".join(filters)

    cmd = ["ffmpeg", "-i", input_path, "-filter:v", vf, "-frames:v", "1", "-y", output_path]
    rc, err = _run_ffmpeg(cmd, timeout)
    if rc != 0:
        raise RuntimeError(f"crop_frame failed (exit {rc}): {err}")
    return output_path


def apply_style_filter(
    input_path: str,
    output_path: str,
    filter_preset: str = "news_recolor",
    timeout: int = 30,
    dry_run: bool = False,
) -> str:
    """Apply a visual style filter to an image for copyright differentiation.

    Args:
        input_path: Source image.
        output_path: Destination image.
        filter_preset: Key in :data:`_STYLE_FILTER_PRESETS`.
        timeout: Subprocess timeout.
        dry_run: If True, copy *input_path* to *output_path* unchanged.

    Returns:
        Path to the styled image.

    Raises:
        ValueError: If *filter_preset* is unknown.
    """
    if filter_preset not in _STYLE_FILTER_PRESETS:
        raise ValueError(
            f"Unknown filter preset '{filter_preset}', choose from {list(_STYLE_FILTER_PRESETS)}"
        )
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)

    if dry_run:
        import shutil

        shutil.copy2(input_path, output_path)
        return output_path

    vf = _STYLE_FILTER_PRESETS[filter_preset]
    cmd = ["ffmpeg", "-i", input_path, "-filter:v", vf, "-frames:v", "1", "-y", output_path]
    rc, err = _run_ffmpeg(cmd, timeout)
    if rc != 0:
        raise RuntimeError(f"apply_style_filter failed (exit {rc}): {err}")
    return output_path


def _run_ffmpeg(cmd: list[str], timeout: int) -> tuple[int, str]:
    """Run ffmpeg command with timeout.

    Args:
        cmd: Command list
        timeout: Timeout in seconds

    Returns:
        Tuple of (returncode, stderr)
    """
    # Every ffmpeg invocation in the render path passes through here, which
    # makes it the one place where the files a render actually opens can be
    # held against the set that was measured. Outside a protected render the
    # guard is not armed and this costs a function call.
    from btcedu.core.render_guard import inspect as _guard_inspect

    _guard_inspect(cmd)

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return result.returncode, result.stderr
    except subprocess.TimeoutExpired:
        logger.error("ffmpeg command timed out after %ds", timeout)
        return -1, f"Command timed out after {timeout}s"
    except FileNotFoundError:
        logger.error("ffmpeg executable not found")
        return -1, "ffmpeg not found in PATH"
