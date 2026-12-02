"""Build the studio layers and manifest.candidate.json from the studio photo.

Run from the repository root after changing ``src/studio_photo.jpg`` or the
geometry below:  .venv/bin/python assets/almanya24/studio/src/build_studio.py
Needs numpy (asset tool only, not a pipeline dependency). The candidate becomes
the live studio only when renamed to manifest.json (see ../README.md).
"""

import hashlib
import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

STUDIO = Path(__file__).resolve().parents[1]
WORLD_SCALE = 1.2  # the medium shot is 1:1 pixels of the world
MEDIUM = (840, 276, 1920, 1080)  # regular presenter shot, world pixels
OPENING_START = (360, 0, 2411, 1356)  # first frame of the opening camera move
PLATE_BLUR = 3.0
SEAM_COLOR = (8, 14, 24)
SEAM_STRENGTH = 0.45  # the tagesschau wall shows its picture almost seamlessly


def _close(mask: np.ndarray, size: int = 9) -> np.ndarray:
    image = Image.fromarray((mask * 255).astype(np.uint8))
    image = image.filter(ImageFilter.MaxFilter(size)).filter(ImageFilter.MinFilter(size))
    return np.asarray(image) > 127


def _envelope(values: np.ndarray, *, lower: bool, tolerance: float = 6.0) -> np.ndarray:
    """The wall edge per column: measured where visible, fitted where something covers it.

    Whatever stands in front of the wall (the desk) only ever moves the measured
    edge inward, so the fit keeps the outermost points and drops the rest.
    """
    x = np.arange(values.size) / values.size
    keep = values > 0
    for _ in range(8):
        predicted = np.polyval(np.polyfit(x[keep], values[keep], 3), x)
        outer = values >= predicted - tolerance if lower else values <= predicted + tolerance
        keep = (values > 0) & outer
    agrees = keep & (np.abs(values - predicted) <= tolerance)
    return np.where(agrees, values, predicted)


def _open(mask: np.ndarray, size: int) -> np.ndarray:
    image = Image.fromarray((mask * 255).astype(np.uint8))
    image = image.filter(ImageFilter.MinFilter(size)).filter(ImageFilter.MaxFilter(size))
    return np.asarray(image) > 127


def wall_mask(rgb: np.ndarray) -> np.ndarray:
    """The bright blue LED wall between the ceiling and its base, minus the desk."""
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    raw = _close((b > r + 18) & (lum > 95))
    started = np.cumsum(raw, axis=0) > 0
    run = np.cumprod(np.where(started, raw, True), axis=0).astype(bool) & started
    cols = np.arange(raw.shape[1])
    tops = np.array([np.argmax(run[:, c]) if run[:, c].any() else -1 for c in cols])
    bases = np.array([np.where(run[:, c])[0].max() if run[:, c].any() else -1 for c in cols])
    top = _envelope(tops.astype(float), lower=False)
    base = _envelope(bases.astype(float), lower=True)
    rows = np.arange(raw.shape[0])[:, None]
    band = (rows >= top[None, :]) & (rows <= base[None, :])
    # The opening drops the desk's lit rim, which is as blue as the wall.
    wall = band & _open(raw, 31)
    return _fill_holes(_largest_part(wall))


def _flood(mask: np.ndarray, seed: tuple[int, int]) -> np.ndarray:
    """Pixels of ``mask`` connected to ``seed``."""
    # A copy: an image made from a NumPy array ignores floodfill writes.
    image = Image.fromarray((mask * 255).astype(np.uint8)).copy()
    ImageDraw.floodfill(image, seed, 128)
    return np.asarray(image) == 128


def _largest_part(mask: np.ndarray) -> np.ndarray:
    ys, xs = np.nonzero(mask)
    # The wall's middle row at mid-width is wall in any photo of this set.
    rows = ys[xs == mask.shape[1] // 2]
    return _flood(mask, (mask.shape[1] // 2, int(np.median(rows))))


def _fill_holes(mask: np.ndarray) -> np.ndarray:
    """Close reflections inside the wall; what touches the border stays open."""
    padded = np.pad(~mask, 1, constant_values=True)
    outside = _flood(padded, (0, 0))[1:-1, 1:-1]
    return ~outside


def _blur(values: np.ndarray, radius: float) -> np.ndarray:
    image = Image.fromarray(np.clip(values * 255, 0, 255).astype(np.uint8))
    return np.asarray(image.filter(ImageFilter.GaussianBlur(radius))).astype(np.float32) / 255


def cut_wall(rgb: np.ndarray, wall: np.ndarray, scale: float, softness: float) -> Image.Image:
    """The wall made transparent except its seams.

    Edge pixels take the colour of what stands in front of the wall (desk,
    floor), not the seam colour, which would draw a dark outline round it.
    """
    lum = 0.299 * rgb[..., 0] + 0.587 * rgb[..., 1] + 0.114 * rgb[..., 2]
    local = np.asarray(
        Image.fromarray(lum.astype(np.uint8)).filter(ImageFilter.GaussianBlur(22 * scale))
    ).astype(np.float32)
    seam = np.clip((local - lum) / (local + 1e-3) * 4.0, 0, 1) * SEAM_STRENGTH + 0.03
    front = ~wall
    cover = _blur(front.astype(np.float32), softness)
    weight = np.maximum(cover, 1e-3)[..., None]
    front_rgb = np.stack(
        [_blur(rgb[..., i] / 255 * front, softness) for i in range(3)], axis=-1
    ) * 255 / weight
    share = (cover / (cover + seam + 1e-3))[..., None]
    in_wall = share * front_rgb + (1 - share) * np.array(SEAM_COLOR, np.float32)
    colour = np.where(wall[..., None], in_wall, rgb)
    alpha = np.where(wall, np.maximum(seam, cover), 1.0)
    image = Image.fromarray(colour.clip(0, 255).astype(np.uint8)).convert("RGBA")
    image.putalpha(Image.fromarray((np.clip(alpha, 0, 1) * 255).astype(np.uint8)))
    return image


def _box(wall: np.ndarray) -> tuple[int, int, int, int]:
    ys, xs = np.nonzero(wall)
    return int(xs.min()), int(ys.min()), int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1)


def _crop(image: Image.Image, rect: tuple[int, int, int, int]) -> Image.Image:
    x, y, w, h = rect
    return image.crop((x, y, x + w, y + h))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _rect(rect: tuple[int, int, int, int]) -> dict:
    return dict(zip(("x", "y", "width", "height"), rect, strict=True))


def main() -> None:
    source = Image.open(STUDIO / "src" / "studio_photo.jpg").convert("RGB")
    size = (round(source.width * WORLD_SCALE), round(source.height * WORLD_SCALE))
    photo = source.resize(size, Image.Resampling.LANCZOS)
    wall = wall_mask(np.asarray(photo).astype(np.float32))
    world = cut_wall(np.asarray(photo).astype(np.float32), wall, WORLD_SCALE, 1.2)
    wall_box = _box(wall)

    plate = _crop(photo, MEDIUM).filter(ImageFilter.GaussianBlur(PLATE_BLUR))
    x, y, w, h = MEDIUM
    # As soft as the blurred plate, so the wall picture does not look pasted on.
    set_layer = cut_wall(
        np.asarray(plate).astype(np.float32), wall[y : y + h, x : x + w], 1.0, PLATE_BLUR
    )

    files = {
        "world": ("plate/world.webp", world),
        "background": ("plate/wall.webp", plate),
        "shadow_layer": ("layers/set_medium.webp", set_layer),
    }
    for relative, image in files.values():
        image.save(STUDIO / relative, quality=92, method=4)

    def asset(relative: str) -> dict:
        return {"path": relative, "kind": "image", "sha256": _sha256(STUDIO / relative)}

    manifest = {
        "schema_version": 1,
        "studio_version": "1.0.0",
        "asset_version": "1.0.0",
        "name": "ALMANYA24 Studio (LED wall, Shirley medium shot)",
        "width": 1920,
        "height": 1080,
        "fps": 25,
        "alpha_mode": "alpha_webm",
        "background": asset(files["background"][0]),
        "display_zone": {
            "zone_id": "media_wall",
            "rect": _rect((0, 0, 1920, 860)),
            "fit_mode": "cover",
            "presenter_free": False,
        },
        "presenter": {"anchor_x": 1430, "anchor_y": 1080, "scale": 0.92},
        "shadow_layer": asset(files["shadow_layer"][0]),
        # The return after a report cuts to the side camera, framed closer.
        "cameras": {"studio_anchor_return": {"crop": _rect((560, 200, 1360, 765))}},
        "fallback_display_media": asset("fallback/neutral.webp"),
        "moves": {
            "studio_opening_wide": {
                "world": asset(files["world"][0]),
                "wall": _rect(wall_box),
                "start": _rect(OPENING_START),
                "end": _rect(MEDIUM),
                "seconds": 3.2,
                "parallax": 0.3,
                "focus_blur": 2.6,
                "lead_in": 2.5,
            }
        },
        "logo_zone": _rect((60, 930, 260, 56)),
        "safe_areas": {
            "lower_third": _rect((60, 900, 1000, 110)),
            "ticker": _rect((0, 1030, 1920, 50)),
            "subtitle": _rect((240, 900, 800, 40)),
        },
        "provenance": {
            "source": "AI-generated studio photo (Ideogram V2, upscaled x2), 2026-12-01",
            "builder": "src/build_studio.py",
            "rights": "generated with the project's own Ideogram account; no third-party footage",
        },
    }
    text = json.dumps(manifest, indent=2) + "\n"
    (STUDIO / "manifest.candidate.json").write_text(text, encoding="utf-8")
    print(json.dumps({"world": world.size, "wall": wall_box}))


if __name__ == "__main__":
    main()
