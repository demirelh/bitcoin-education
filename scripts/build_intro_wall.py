"""Measure a green-wall studio take once, so every render can put its picture on the wall.

The take was generated with the LED wall as a chroma-key green screen. For every
frame this writes the wall's key (presenter, desk and ceiling stay; the take's
panel seams key out with the green), the take with the green removed, and
where the wide studio plate lies in the frame. ``btcedu.core.intro_wall`` then
lays the episode's picture onto the wall, glued to the panels as the camera
moves. Needs OpenCV (``.[frames]``).

    python scripts/build_intro_wall.py --take seedance_green.mp4 \\
        --opening last_frame_green.png --studio assets/almanya24/studio \\
        --base intro_sequence.mp4 --sequence intro_sequence_studio.mp4 \\
        --hold-from 8.8 --out data/assets/tagesschau_tr/intro3d/studio_wall

The camera is tracked on the panel seams in the take's own frame rate, anchored
at the wide first frame and at the opening shot the take ends on; from
``--hold-from`` the camera is still and the picture sits exactly where the
opening shot shows it. The take is then converted to the render rate with each
duplicated frame keeping its source frame's placement.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from fractions import Fraction
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

KEY_LOW, KEY_HIGH = 25, 60
SEAM_KERNEL = cv2.getStructuringElement(cv2.MORPH_RECT, (11, 11))
#: The camera may still creep this much after ``--hold-from`` (plate corners, pixels).
HOLD_TOLERANCE = 1.5
#: The take must end where the opening shot's wall lies, or the cut would jump.
END_TOLERANCE = 2.0
GREEN = (24, 168, 72)


def _probe(path: Path) -> tuple[int, int, Fraction]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries"]
        + ["stream=width,height,r_frame_rate", "-of", "csv=p=0", str(path)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    width, height, rate = out.split(",")
    return int(width), int(height), Fraction(rate)


def _frames(path: Path, width: int, height: int):
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", str(path), "-an", "-f", "rawvideo", "-pix_fmt", "bgr24"]
        + ["-"],
        stdout=subprocess.PIPE,
    )
    size = width * height * 3
    while len(buffer := proc.stdout.read(size)) == size:
        yield np.frombuffer(buffer, np.uint8).reshape(height, width, 3)
    if proc.wait() != 0:
        raise SystemExit(f"cannot decode {path}")


def _greenness(bgr: np.ndarray) -> np.ndarray:
    b, g, r = (bgr[..., i].astype(np.int16) for i in range(3))
    return g - np.maximum(r, b)


def _seams(green: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The green as an 8-bit map, and the panel seams in it (thin dark lines, bright)."""
    green8 = np.clip(green * 2, 0, 255).astype(np.uint8)
    seams = cv2.morphologyEx(green8, cv2.MORPH_BLACKHAT, SEAM_KERNEL).astype(np.int16) * 3
    return green8, cv2.GaussianBlur(np.clip(seams, 0, 255).astype(np.uint8), (0, 0), 1.0)


def _feature_mask(green8: np.ndarray, seams: np.ndarray) -> np.ndarray:
    solid = cv2.morphologyEx((green8 > 60).astype(np.uint8), cv2.MORPH_CLOSE, np.ones((15, 15)))
    inner = cv2.erode(solid, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (25, 25)))
    return inner & cv2.dilate((seams > 40).astype(np.uint8), np.ones((5, 5), np.uint8))


def _track(take: Path, width: int, height: int):
    """Frame-to-frame homographies of the wall from seam intersections, and the last frame."""
    moves, prev, last = [], None, None
    flow = dict(winSize=(41, 41), maxLevel=4)
    for index, frame in enumerate(_frames(take, width, height)):
        green8, seams = _seams(_greenness(frame))
        if prev is not None:
            pts = cv2.goodFeaturesToTrack(
                prev[1], 800, 0.05, 15, mask=_feature_mask(*prev), blockSize=9
            )
            if pts is None or len(pts) < 12:
                raise SystemExit(f"frame {index}: too few seam features to track")
            nxt, st, _ = cv2.calcOpticalFlowPyrLK(prev[1], seams, pts, None, **flow)
            back, st2, _ = cv2.calcOpticalFlowPyrLK(seams, prev[1], nxt, None, **flow)
            ok = (st.ravel() == 1) & (st2.ravel() == 1)
            ok &= np.linalg.norm((back - pts).reshape(-1, 2), axis=1) < 0.5
            if ok.sum() < 12:
                raise SystemExit(f"frame {index}: too few seam features survived")
            relative, _ = cv2.findHomography(pts[ok], nxt[ok], cv2.RANSAC, 1.0)
            if relative is None:
                raise SystemExit(f"frame {index}: no wall motion could be fitted")
            moves.append(relative)
        prev, last = (green8, seams), frame
    return moves, last


def _residuals(plate_seams: np.ndarray, placement: np.ndarray, green: np.ndarray) -> list[float]:
    """How far the plate's seams, as placed, lie from the take's seams, per wall tile (px)."""
    height, width = green.shape
    predicted = cv2.warpPerspective(plate_seams.astype(np.float32), placement, (width, height))
    seen = _seams(green)[1].astype(np.float32)
    area = ((green - KEY_LOW) > KEY_HIGH - KEY_LOW).astype(np.uint8)
    area = cv2.erode(cv2.morphologyEx(area, cv2.MORPH_CLOSE, np.ones((15, 15))), np.ones((9, 9)))
    criteria = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 50, 1e-4)
    shifts = []
    for top in range(0, height - 269, 270):
        for left in range(0, width - 319, 320):
            tile = (slice(top, top + 270), slice(left, left + 320))
            inside = area[tile]
            if inside.mean() < 0.6 or seen[tile][inside > 0].std() < 8 or predicted[tile].std() < 8:
                continue
            try:
                _, warp = cv2.findTransformECC(
                    predicted[tile],
                    seen[tile],
                    np.eye(2, 3, dtype=np.float32),
                    cv2.MOTION_TRANSLATION,
                    criteria,
                    inside,
                    5,
                )
            except cv2.error:
                continue
            shifts.append(float(np.hypot(warp[0, 2], warp[1, 2])))
    return shifts


def _smooth(corners: np.ndarray, hold: int, radius: int = 9, sigma: float = 3.0) -> np.ndarray:
    kernel = np.exp(-0.5 * (np.arange(-radius, radius + 1) / sigma) ** 2)
    kernel /= kernel.sum()
    # Point reflection at the start keeps a moving camera's first frame where it was.
    head = 2 * corners[0] - corners[radius:0:-1]
    tail = np.repeat(corners[-1:], radius, axis=0)
    padded = np.concatenate([head, corners, tail])
    out = np.stack(
        [np.convolve(padded[:, i, j], kernel, "valid") for i in range(4) for j in range(2)],
        axis=1,
    ).reshape(-1, 4, 2)
    out[hold:] = corners[hold:]
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--take", required=True, type=Path)
    parser.add_argument("--opening", required=True, type=Path, help="green end frame given")
    parser.add_argument("--studio", required=True, type=Path, help="studio asset directory")
    parser.add_argument("--base", required=True, type=Path, help="3D title sequence")
    parser.add_argument("--sequence", required=True, type=Path, help="stored full sequence")
    parser.add_argument("--hold-from", required=True, type=float, help="seconds; camera still")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--fps", type=int, default=25)
    args = parser.parse_args()

    manifest = json.loads((args.studio / "manifest.json").read_text(encoding="utf-8"))
    width, height = int(manifest["width"]), int(manifest["height"])
    take_w, take_h, take_rate = _probe(args.take)
    if (take_w, take_h) != (width, height):
        raise SystemExit(f"take is {take_w}x{take_h}, the studio is {width}x{height}")
    move = manifest["moves"]["studio_opening_wide"]
    end, wall_rect = move["end"], move["wall"]
    plate_path = args.studio / move["world"]["path"]
    world = Image.open(plate_path).convert("RGBA")
    cutout = (np.asarray(world.split()[3]) < 128).astype(np.float32)
    green_plate = Image.new("RGBA", world.size, GREEN + (255,))
    green_plate.alpha_composite(world)
    plate_seams = _seams(_greenness(cv2.cvtColor(np.asarray(green_plate), cv2.COLOR_RGBA2BGR)))[1]
    at_rest = np.array([[1, 0, -end["x"]], [0, 1, -end["y"]], [0, 0, 1]], float)

    moves, last = _track(args.take, width, height)
    count = len(moves) + 1
    start = np.diag([width / world.width, width / world.width, 1.0])
    ours = _seams(_greenness(cv2.imread(str(args.opening))))[0]
    theirs = _seams(_greenness(last))[0]
    half = np.diag([0.5, 0.5, 1.0])
    _, warp = cv2.findTransformECC(
        cv2.resize(ours, None, fx=0.5, fy=0.5),
        cv2.resize(theirs, None, fx=0.5, fy=0.5),
        np.eye(3, dtype=np.float32),
        cv2.MOTION_HOMOGRAPHY,
        (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 200, 1e-6),
        None,
        5,
    )
    finish = np.linalg.inv(half) @ warp.astype(float) @ half @ at_rest
    quad = np.float32(
        [
            [end["x"], end["y"]],
            [end["x"] + width, end["y"]],
            [end["x"] + width, end["y"] + height],
            [end["x"], end["y"] + height],
        ]
    ).reshape(-1, 1, 2)

    forward = [start]
    for relative in moves:
        forward.append(relative @ forward[-1])
    path = np.array([cv2.perspectiveTransform(quad, h).reshape(4, 2) for h in forward])
    hold = round(args.hold_from * float(take_rate))
    creep = float(np.abs(path[hold:] - path[hold]).max())
    if creep > HOLD_TOLERANCE:
        raise SystemExit(f"the camera still moves {creep:.1f} px after --hold-from")
    target = cv2.perspectiveTransform(quad, at_rest).reshape(4, 2)
    drift = float(np.abs(path[hold] - target).max())
    end_offset = float(np.abs(cv2.perspectiveTransform(quad, finish).reshape(4, 2) - target).max())
    if end_offset > END_TOLERANCE:
        raise SystemExit(f"the take ends {end_offset:.1f} px beside the opening shot's wall")
    # Tracking drift grows with the distance travelled, so the gap to the opening shot is
    # spread the same way; a short smoothing then takes out frame-to-frame jitter.
    steps = np.abs(np.diff(path, axis=0)).sum(axis=(1, 2))
    travelled = np.concatenate([[0.0], np.cumsum(steps)])
    share = np.clip(travelled / max(travelled[hold], 1e-9), 0, 1)[:, None, None]
    corners = path + share * (target - path[hold])
    corners[hold:] = target
    corners = _smooth(corners, hold)
    placements = [
        cv2.getPerspectiveTransform(quad.reshape(4, 2), c.astype(np.float32)) for c in corners
    ]

    # Render-rate frame n shows the last take frame due by then.
    slots = [int(k * args.fps / take_rate + Fraction(1, 2)) for k in range(count)]
    total = slots[-1] + 1
    source = [max(k for k in range(count) if slots[k] <= n) for n in range(total)]

    args.out.mkdir(parents=True, exist_ok=True)
    encode = ["-c:v", "libx264", "-preset", "slow", "-crf", "12", "-pix_fmt", "yuv444p"]
    raw = ["-f", "rawvideo", "-s", f"{width}x{height}", "-r", str(args.fps), "-i", "-"]
    fore_out = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-y", "-pix_fmt", "bgr24", *raw, *encode]
        + [str(args.out / "studio_shot.mp4")],
        stdin=subprocess.PIPE,
    )
    key_out = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-y", "-pix_fmt", "gray", *raw, "-c:v", "ffv1", "-level", "3"]
        + [str(args.out / "studio_shot_wall.mkv")],
        stdin=subprocess.PIPE,
    )
    errors = []
    written = 0
    for k, frame in enumerate(_frames(args.take, width, height)):
        region = cv2.warpPerspective(cutout, placements[k], (width, height))
        region = cv2.dilate(region, np.ones((17, 17), np.uint8))
        green = _greenness(frame)
        key = np.clip((green - KEY_LOW) / (KEY_HIGH - KEY_LOW), 0, 1) * region
        b, g, r = (frame[..., i].astype(np.float32) for i in range(3))
        clean = np.dstack([b, np.minimum(g, np.maximum(r, b)), r])  # despill the whole frame
        fore = np.clip(clean * (1 - key[..., None]) + 0.5, 0, 255).astype(np.uint8).tobytes()
        wall_key = np.clip(key * 255 + 0.5, 0, 255).astype(np.uint8).tobytes()
        for _ in range(source.count(k)):
            fore_out.stdin.write(fore)
            key_out.stdin.write(wall_key)
            written += 1
        if k < hold and k % 6 == 0:
            shifts = _residuals(plate_seams, placements[k], green)
            if shifts:
                errors.append(max(shifts))
    for proc in (fore_out, key_out):
        proc.stdin.close()
        if proc.wait() != 0:
            raise SystemExit("encode failed")
    if written != total:
        raise SystemExit(f"wrote {written} frames, expected {total}")
    if not errors:
        raise SystemExit("no panel seams could be compared during the move")

    coefficients = []
    for n in range(total):
        to_plate = np.linalg.inv(placements[source[n]])
        coefficients.append([float(v) for v in (to_plate / to_plate[2, 2]).reshape(-1)[:8]])
    zone = manifest["display_zone"]["rect"]
    layer_path = args.studio / manifest["shadow_layer"]["path"]
    meta = {
        "schema": 2,
        "width": width,
        "height": height,
        "fps": args.fps,
        "frames": total,
        "hold_from_frame": slots[hold],
        "take_fps": str(take_rate),
        "plate_size": [world.width, world.height],
        "plate_wall": [wall_rect["x"], wall_rect["y"], wall_rect["width"], wall_rect["height"]],
        "opening_origin": [end["x"], end["y"]],
        "perspective": coefficients,
        "tracking_drift_px": round(drift, 1),
        "end_offset_px": round(end_offset, 2),
        "hold_creep_px": round(creep, 2),
        # Largest tile offset per sampled frame between the plate seams as placed and the
        # take's own seams (which key out with the green); informational.
        "seam_residual_px": {
            "median": round(float(np.median(errors)), 2),
            "p95": round(float(np.percentile(errors, 95)), 2),
            "max": round(max(errors), 2),
        },
        "display_zone": [zone["x"], zone["y"], zone["width"], zone["height"]],
        "shadow_layer_sha256": hashlib.sha256(layer_path.read_bytes()).hexdigest(),
        "plate_sha256": hashlib.sha256(plate_path.read_bytes()).hexdigest(),
        "sha256": {
            name: hashlib.sha256(path.read_bytes()).hexdigest()
            for name, path in (
                ("sequence", args.sequence),
                ("base", args.base),
                ("shot", args.out / "studio_shot.mp4"),
                ("mask", args.out / "studio_shot_wall.mkv"),
            )
        },
    }
    (args.out / "studio_shot_wall.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    print(
        f"{total} frames from {count}, held from {slots[hold]}, drift {drift:.1f} px, "
        f"seam residual {meta['seam_residual_px']}"
    )


if __name__ == "__main__":
    main()
