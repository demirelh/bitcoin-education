"""Deterministic YouTube thumbnail for news bulletins (no paid image generation).

A frame of the presenter in the studio (taken mid-scene from the rendered video)
carries the lead story's headline on a dark brand panel, the brand mark and the
broadcast date. The presenter stands on the right, so all text sits on the left
and the bottom-right corner (YouTube's duration badge) stays empty.

Profiles opt in with ``youtube.thumbnail: news_frame``.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import subprocess
from datetime import date, datetime
from itertools import combinations
from pathlib import Path
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

STYLE_VERSION = "news_frame_v1"
WIDTH, HEIGHT = 1280, 720
MAX_BYTES = 2 * 1024 * 1024
# Presenter scenes in order of preference; the medium shot looks straight into the camera.
_SCENE_PREFERENCE = ("studio_anchor_medium", "studio_anchor_return", "studio_opening_wide")
_NON_STORY_VISUALS = {"title_card", "outro", "intro", "bumper"}
# Part of the 1920x1080 studio frame that is used (fractions): leaves out the topic
# strip on top, the AI disclosure top-left, lower thirds and the ticker at the bottom,
# and moves the presenter closer to the camera.
_CROP = (0.25, 45 / 1080, 1.0, 855 / 1080)
# Text column: everything left of this x (thumbnail pixels) may carry text.
_TEXT_LEFT = 56
_TEXT_RIGHT = 610
_FONT_FALLBACKS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
)
_BERLIN = ZoneInfo("Europe/Berlin")


def turkish_upper(text: str) -> str:
    """Upper-case with Turkish dotted/dotless i (``i`` -> ``İ``, ``ı`` -> ``I``)."""
    return text.replace("i", "İ").replace("ı", "I").upper()


def _hex_rgb(value: str, default: tuple[int, int, int]) -> tuple[int, int, int]:
    value = (value or "").strip().lstrip("#")
    if len(value) != 6:
        return default
    try:
        return tuple(int(value[i : i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]
    except ValueError:
        return default


def _resolve_font(font_name: str | None) -> str:
    if font_name:
        try:
            from btcedu.services.ffmpeg_service import find_font_path

            path = find_font_path(font_name)
            if Path(path).is_file():
                return path
        except Exception:  # pragma: no cover - font lookup is best effort
            pass
    for candidate in _FONT_FALLBACKS:
        if Path(candidate).is_file():
            return candidate
    raise FileNotFoundError("No bold TrueType font found for the thumbnail")


def _story_chapter(chapters: list[dict], chapter_id: str | None, brand: str) -> dict | None:
    by_id = {c.get("chapter_id"): c for c in chapters}
    chapter = by_id.get(chapter_id) if chapter_id else None
    if chapter and _is_story(chapter, brand):
        return chapter
    for chapter in sorted(chapters, key=lambda c: c.get("order", 0)):
        if _is_story(chapter, brand):
            return chapter
    return None


def _is_story(chapter: dict, brand: str) -> bool:
    title = (chapter.get("title") or "").strip()
    visual = chapter.get("visual") or {}
    kind = visual.get("type") if isinstance(visual, dict) else None
    return bool(title) and title.upper() != brand.upper() and kind not in _NON_STORY_VISUALS


def select_frame(manifest: dict, chapters: list[dict], brand: str) -> tuple[float, str | None]:
    """Return (seconds, chapter_id) of a presenter frame for the lead story."""
    scenes = manifest.get("scenes") or []
    # Scene times leave out the title sequence; the timeline says where each chapter sits.
    chapter_starts = {
        t.get("chapter_id"): float(t.get("start_seconds") or 0.0)
        for t in manifest.get("timeline") or []
        if t.get("kind") == "chapter"
    }
    story_ids = [c.get("chapter_id") for c in chapters if _is_story(c, brand)]
    for template in _SCENE_PREFERENCE:
        for chapter_id in [*story_ids, None]:
            for scene in scenes:
                if scene.get("template_id") != template:
                    continue
                if chapter_id is not None and scene.get("chapter_id") != chapter_id:
                    continue
                start = float(scene.get("start_seconds_in_episode") or 0.0)
                if scene.get("chapter_id") in chapter_starts:
                    start = chapter_starts[scene["chapter_id"]] + float(
                        scene.get("start_seconds_in_chapter") or 0.0
                    )
                duration = float(scene.get("duration_seconds") or 0.0)
                return start + duration / 2, scene.get("chapter_id")
    total = float(manifest.get("total_duration_seconds") or 0.0)
    return (total * 0.1 if total else 5.0), None


def _extract_frame(video: Path, seconds: float):
    from PIL import Image

    out = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-ss",
            f"{seconds:.3f}",
            "-i",
            str(video),
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "-",
        ],
        capture_output=True,
        check=True,
        timeout=120,
    ).stdout
    if not out:
        raise RuntimeError(f"ffmpeg returned no frame at {seconds:.1f}s")
    return Image.open(io.BytesIO(out)).convert("RGB")


def _wrap(draw, text: str, font, max_width: int) -> list[str]:
    """Wrap into as few lines as possible, then balance their widths."""
    words = text.split()
    lines: list[str] = []
    for word in words:
        if lines and draw.textlength(f"{lines[-1]} {word}", font=font) <= max_width:
            lines[-1] = f"{lines[-1]} {word}"
        else:
            lines.append(word)
    if len(lines) < 2 or len(words) > 14:
        return lines
    best, best_width = lines, max(draw.textlength(line, font=font) for line in lines)
    for cuts in combinations(range(1, len(words)), len(lines) - 1):
        bounds = (0, *cuts, len(words))
        candidate = [" ".join(words[a:b]) for a, b in zip(bounds, bounds[1:], strict=False)]
        width = max(draw.textlength(line, font=font) for line in candidate)
        if width < best_width:
            best, best_width = candidate, width
    return best


def fit_headline(draw, text: str, font_path: str, max_width: int, max_height: int):
    """Largest font at which ``text`` fits: three lines preferred, four as a last resort."""
    from PIL import ImageFont

    for max_lines, sizes in ((3, range(118, 47, -2)), (4, range(80, 33, -2))):
        for size in sizes:
            font = ImageFont.truetype(font_path, size)
            lines = _wrap(draw, text, font, max_width)
            line_height = int(size * 1.08)
            if (
                len(lines) <= max_lines
                and all(draw.textlength(line, font=font) <= max_width for line in lines)
                and line_height * len(lines) <= max_height
            ):
                return font, lines, line_height
    # Never drop words: an over-long title just runs taller.
    return font, lines, line_height


def compose(
    frame,
    headline: str,
    date_label: str,
    *,
    brand: str = "ALMANYA24",
    accent: tuple[int, int, int] = (0, 75, 135),
    font_path: str,
):
    """Lay out the thumbnail on ``frame`` (any size, 16:9 studio picture)."""
    from PIL import Image, ImageDraw, ImageFilter, ImageFont

    w, h = frame.size
    box = (int(_CROP[0] * w), int(_CROP[1] * h), int(_CROP[2] * w), int(_CROP[3] * h))
    img = frame.crop(box).resize((WIDTH, HEIGHT), Image.LANCZOS)

    # Dark brand panel: opaque behind the text, fading out before the presenter.
    navy = tuple(max(0, int(c * 0.35)) for c in accent)
    panel = Image.new("RGBA", (WIDTH, HEIGHT), (*navy, 0))
    alpha = Image.new("L", (WIDTH, 1))
    solid, fade_end = _TEXT_RIGHT + 5, _TEXT_RIGHT + 115
    for x in range(WIDTH):
        if x <= solid:
            a = 238
        elif x >= fade_end:
            a = 0
        else:
            a = int(238 * (1 - (x - solid) / (fade_end - solid)) ** 1.6)
        alpha.putpixel((x, 0), a)
    panel.putalpha(alpha.resize((WIDTH, HEIGHT)))
    img = Image.alpha_composite(img.convert("RGBA"), panel)
    draw = ImageDraw.Draw(img)

    # Brand mark and date, top-left.
    brand_font = ImageFont.truetype(font_path, 50)
    date_font = ImageFont.truetype(font_path, 40)
    bx, by = _TEXT_LEFT, 44
    bbox = draw.textbbox((0, 0), brand, font=brand_font)
    bw, bh = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad_x, pad_y = 20, 14
    draw.rectangle((bx, by, bx + bw + 2 * pad_x, by + bh + 2 * pad_y), fill=(*accent, 255))
    draw.rectangle(
        (bx, by + bh + 2 * pad_y, bx + bw + 2 * pad_x, by + bh + 2 * pad_y + 6),
        fill=(255, 255, 255, 255),
    )
    draw.text(
        (bx + pad_x - bbox[0], by + pad_y - bbox[1]),
        brand,
        font=brand_font,
        fill=(255, 255, 255, 255),
    )
    dbox = draw.textbbox((0, 0), date_label, font=date_font)
    dx = bx + bw + 2 * pad_x + 22
    dy = by + pad_y + (bh - (dbox[3] - dbox[1])) // 2 - dbox[1]
    draw.text((dx, dy), date_label, font=date_font, fill=(225, 233, 245, 255))

    # Headline: 2-3 big lines between the brand mark and the lower edge.
    top, bottom = 190, HEIGHT - 70
    max_width = _TEXT_RIGHT - _TEXT_LEFT
    font, lines, line_height = fit_headline(
        draw, turkish_upper(headline), font_path, max_width, bottom - top - 30
    )
    block = line_height * len(lines)
    y = top + (bottom - top - block) // 2
    draw.rectangle((_TEXT_LEFT, y - 30, _TEXT_LEFT + 120, y - 20), fill=(255, 255, 255, 255))
    shadow = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow)
    asc = font.getbbox("H")[1]
    for i, line in enumerate(lines):
        sdraw.text(
            (_TEXT_LEFT + 3, y + i * line_height - asc + 4), line, font=font, fill=(0, 0, 0, 170)
        )
    img = Image.alpha_composite(img, shadow.filter(ImageFilter.GaussianBlur(4)))
    draw = ImageDraw.Draw(img)
    for i, line in enumerate(lines):
        draw.text(
            (_TEXT_LEFT, y + i * line_height - asc), line, font=font, fill=(255, 255, 255, 255)
        )
    return img.convert("RGB")


def _save_jpeg(img, path: Path) -> None:
    for quality in (92, 86, 80, 72, 64):
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality, optimize=True, progressive=True)
        if buf.tell() < MAX_BYTES:
            break
    tmp = path.with_suffix(".jpg.part")
    tmp.write_bytes(buf.getvalue())
    tmp.replace(path)


def _date_label(value: date | datetime | None) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            from datetime import UTC

            value = value.replace(tzinfo=UTC)
        value = value.astimezone(_BERLIN).date()
    return value.strftime("%d.%m.%Y")


def build_news_thumbnail(
    episode_dir: Path,
    *,
    broadcast_date: date | datetime | None = None,
    brand: str = "ALMANYA24",
    accent_color: str = "#004B87",
    font_name: str | None = None,
    output_path: Path | None = None,
    force: bool = False,
) -> Path | None:
    """Write ``render/thumbnail.jpg`` for an episode; returns None if there is no video."""
    episode_dir = Path(episode_dir)
    video = episode_dir / "render" / "draft.mp4"
    if not video.is_file():
        return None
    manifest_path = episode_dir / "render" / "render_manifest.json"
    chapters_path = episode_dir / "chapters.json"
    manifest = json.loads(manifest_path.read_text("utf-8")) if manifest_path.is_file() else {}
    chapters = (
        json.loads(chapters_path.read_text("utf-8")).get("chapters", [])
        if chapters_path.is_file()
        else []
    )
    seconds, chapter_id = select_frame(manifest, chapters, brand)
    chapter = _story_chapter(chapters, chapter_id, brand)
    headline = (chapter or {}).get("title") or brand
    date_label = _date_label(broadcast_date)
    font_path = _resolve_font(font_name)

    out = Path(output_path) if output_path else episode_dir / "render" / "thumbnail.jpg"
    stat = video.stat()
    key = hashlib.sha256(
        json.dumps(
            [
                STYLE_VERSION,
                stat.st_size,
                stat.st_mtime_ns,
                round(seconds, 3),
                headline,
                date_label,
                brand,
                accent_color,
                font_path,
            ],
            ensure_ascii=False,
        ).encode()
    ).hexdigest()
    sidecar = out.with_suffix(".json")
    if not force and out.is_file() and sidecar.is_file():
        try:
            if json.loads(sidecar.read_text("utf-8")).get("cache_key") == key:
                return out
        except (OSError, json.JSONDecodeError):
            pass

    frame = _extract_frame(video, seconds)
    img = compose(
        frame,
        headline,
        date_label,
        brand=brand,
        accent=_hex_rgb(accent_color, (0, 75, 135)),
        font_path=font_path,
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    _save_jpeg(img, out)
    sidecar.write_text(
        json.dumps(
            {
                "cache_key": key,
                "style": STYLE_VERSION,
                "frame_seconds": round(seconds, 3),
                "chapter_id": chapter_id,
                "headline": headline,
                "date": date_label,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    logger.info("Thumbnail written: %s (frame %.1fs, %s)", out, seconds, headline)
    return out
