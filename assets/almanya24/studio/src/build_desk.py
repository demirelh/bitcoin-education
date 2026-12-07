"""Cut the presenter desk out of the studio into the foreground layer.

The presenter used to stand in front of the desk, knees and folded hands in
view, as if pasted onto the set. A news presenter stands behind the desk: the
desk and everything below its top edge is drawn over her.

The desk is cut from the set layer that is already drawn behind her, so in the
medium shot the foreground repeats the background pixel for pixel and only the
presenter is covered. Its outline is found from the lit rim along its top edge;
below that edge the layer is opaque to the bottom of the frame (the desk front
stops above the floor, and her legs must not show under it).

Run from the repository root:
    .venv/bin/python assets/almanya24/studio/src/build_desk.py
It writes layers/desk_front.webp and records it in manifest.json.
"""

import hashlib
import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

STUDIO = Path(__file__).resolve().parents[1]
RIM_LUMINANCE = 185  # the desk's top rim is the brightest edge below the wall
RIM_SEARCH_FROM = 585  # medium-shot rows above this belong to the wall
EDGE_TOLERANCE = 6.0  # px a detected rim point may stray from the fitted curve
EDGE_SOFTNESS = 1.2
OUTPUT = "layers/desk_front.webp"
ASSET_VERSION = "1.1.0"


def desk_outline(luminance: np.ndarray) -> list[tuple[float, float]]:
    """Polygon of the desk and everything below it, in medium-shot pixels."""
    height, width = luminance.shape
    rim = luminance[RIM_SEARCH_FROM + 8 : RIM_SEARCH_FROM + 14, :].max(axis=0)
    left = int(np.argmax(rim > RIM_LUMINANCE))
    xs = np.array([*range(left, width, 10), width - 1])
    top = np.full(xs.shape, np.nan)
    for i, x in enumerate(xs):
        bright = np.where(luminance[RIM_SEARCH_FROM:, x] > RIM_LUMINANCE)[0]
        if bright.size:
            top[i] = bright.min() + RIM_SEARCH_FROM - 2
    found = ~np.isnan(top)
    top[~found] = np.interp(xs[~found], xs[found], top[found])
    fitted = np.polyval(np.polyfit(xs, top, 2), xs)
    top = np.where(np.abs(top - fitted) > EDGE_TOLERANCE, fitted, top)
    return [*zip(xs.tolist(), top.tolist()), (width - 1, height - 1), (int(xs[0]), height - 1)]


def main() -> None:
    with Image.open(STUDIO / "layers" / "set_medium.webp") as source:
        shot = source.convert("RGBA")
    luminance = np.asarray(shot.convert("RGB")).astype(np.float32).mean(axis=-1)
    mask = Image.new("L", shot.size, 0)
    ImageDraw.Draw(mask).polygon(desk_outline(luminance), fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(EDGE_SOFTNESS))
    shot.putalpha(mask)
    target = STUDIO / OUTPUT
    shot.save(target, lossless=True, method=4)

    path = STUDIO / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["foreground_layer"] = {
        "path": OUTPUT,
        "kind": "image",
        "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
    }
    manifest["asset_version"] = ASSET_VERSION
    path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"foreground_layer": manifest["foreground_layer"]}))


if __name__ == "__main__":
    main()
