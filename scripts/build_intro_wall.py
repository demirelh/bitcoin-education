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

A take from a second camera (``--side``) ends elsewhere: its last kept frame
(``--until`` cuts the take) is anchored by matching its panel seams to the
plate's (``--seams take_x:plate_x,...`` and ``--rows take_y:plate_y,...``), and
the camera is tracked from there. Each take frame is played once at the render
rate, and the key is limited to the green itself.

    python scripts/build_intro_wall.py --side --take k2_take2.mp4 \\
        --seams 92:848,376:1156,645:1450,905:1732,1178:2028,1474:2349,1813:2718 \\
        --rows 330:620,505:820 --until 186 --studio assets/almanya24/studio \\
        --base intro_sequence.mp4 --sequence intro_sequence_follow.mp4 --out studio_wall_k2

A new stored sequence built from the measurement needs its hash written to the
measurement's ``sha256.sequence``; renders reject the pairing otherwise.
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
#: A second camera's placement must keep the plate's seams this close to the take's.
SIDE_RESIDUAL_MEDIAN, SIDE_RESIDUAL_P95 = 12.0, 40.0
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
    try:
        while len(buffer := proc.stdout.read(size)) == size:
            yield np.frombuffer(buffer, np.uint8).reshape(height, width, 3)
    except GeneratorExit:
        proc.kill()
        proc.wait()
        raise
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


def _plausible(motion: np.ndarray | None, size: tuple[int, int]) -> bool:
    """A frame-to-frame move a dolly can make: corners shift < 120 px, no strong tilt."""
    if motion is None or not np.all(np.isfinite(motion)):
        return False
    w, h = size
    corners = np.float32([[0, 0], [w, 0], [w, h], [0, h]]).reshape(-1, 1, 2)
    moved = cv2.perspectiveTransform(corners, motion)
    return bool(np.abs(moved - corners).max() < 120 and np.abs(motion[2, :2]).max() < 2e-4)


def _relative(prev: tuple, cur: tuple) -> tuple[np.ndarray, str]:
    """Motion of the wall from one frame to the next, and how it was found.

    On the seams first, else on any detail inside the green; a homography when at
    least 12 points agree and the move is plausible, else a similarity transform,
    else none.
    """
    (pg8, pseams, pgray), (_, seams, gray) = prev, cur
    solid = cv2.morphologyEx((pg8 > 60).astype(np.uint8), cv2.MORPH_CLOSE, np.ones((15, 15)))
    inner = cv2.erode(solid, np.ones((25, 25), np.uint8))
    flow = dict(winSize=(41, 41), maxLevel=4)
    size = (pgray.shape[1], pgray.shape[0])
    fallback, kind = np.eye(3), "none"
    for src, dst, mask, quality in (
        (pseams, seams, _feature_mask(pg8, pseams), 0.05),
        (pgray, gray, inner, 0.01),
    ):
        pts = cv2.goodFeaturesToTrack(src, 800, quality, 12, mask=mask, blockSize=9)
        if pts is None or len(pts) < 8:
            continue
        nxt, st, _ = cv2.calcOpticalFlowPyrLK(src, dst, pts, None, **flow)
        back, st2, _ = cv2.calcOpticalFlowPyrLK(dst, src, nxt, None, **flow)
        ok = (st.ravel() == 1) & (st2.ravel() == 1)
        ok &= np.linalg.norm((back - pts).reshape(-1, 2), axis=1) < 0.5
        if ok.sum() >= 12:
            relative, _ = cv2.findHomography(pts[ok], nxt[ok], cv2.RANSAC, 1.0)
            if _plausible(relative, size):
                return relative, "homography"
        if ok.sum() >= 4 and kind == "none":
            similar, _ = cv2.estimateAffinePartial2D(pts[ok], nxt[ok])
            if similar is not None and _plausible(np.vstack([similar, [0, 0, 1]]), size):
                fallback, kind = np.vstack([similar, [0, 0, 1]]), "similarity"
    return fallback, kind


def _track_side(take: Path, width: int, height: int):
    """Frame-to-frame motion of the wall seen from a second camera, and how each was found."""
    moves, kinds, prev = [], [], None
    for frame in _frames(take, width, height):
        green8, seams = _seams(_greenness(frame))
        cur = (green8, seams, cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
        if prev is not None:
            motion, kind = _relative(prev, cur)
            moves.append(motion)
            kinds.append(kind)
        prev = cur
    return moves, kinds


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


def _settled(candidate: np.ndarray, after: np.ndarray, size: tuple[int, int]) -> bool:
    """Whether a placement keeps the frame in front of the plate, close to its known neighbour."""
    w, h = size
    grid = np.float32([[x, y] for x in np.linspace(0, w, 5) for y in np.linspace(0, h, 5)])
    to_plate = np.linalg.inv(candidate)
    if not np.all(np.isfinite(to_plate)):
        return False
    depth = grid @ to_plate[2, :2] + to_plate[2, 2]
    if np.any(depth <= 0):
        return False
    here = cv2.perspectiveTransform(grid.reshape(-1, 1, 2), to_plate)
    there = cv2.perspectiveTransform(grid.reshape(-1, 1, 2), np.linalg.inv(after))
    return bool(np.abs(here - there).max() < 250)


def _measure_side(args, manifest, world, plate_path, plate_seams, end, wall_rect) -> None:
    """Measure a second camera's take: anchored on its last kept frame, tracked from there."""
    from btcedu.core.intro_wall import CANVAS_MARGIN

    width, height = int(manifest["width"]), int(manifest["height"])
    take_w, take_h, take_rate = _probe(args.take)
    if (take_w, take_h) != (width, height):
        raise SystemExit(f"take is {take_w}x{take_h}, the studio is {width}x{height}")
    moves, kinds = _track_side(args.take, width, height)
    count = len(moves) + 1
    if not 10 <= args.until <= count:
        raise SystemExit(f"--until must be within 10..{count}")

    seams, rows = _pairs(args.seams), _pairs(args.rows)
    take_pts = np.float32([[tx, ty] for tx, _ in seams for ty, _ in rows])
    plate_pts = np.float32([[px, py] for _, px in seams for _, py in rows])
    guess, _ = cv2.findHomography(plate_pts, take_pts)
    if guess is None:
        raise SystemExit("the seam pairs do not give a placement")
    quad = np.float32(
        [
            [end["x"], end["y"]],
            [end["x"] + width, end["y"]],
            [end["x"] + width, end["y"] + height],
            [end["x"], end["y"] + height],
        ]
    ).reshape(-1, 1, 2)

    total = args.until
    placements = [None] * count
    placements[total - 1] = guess
    frozen = 0
    # Backwards to the first frame, then forwards past the cut (kept only for smoothing).
    steps = [(k, k + 1, np.linalg.inv(moves[k])) for k in range(total - 2, -1, -1)]
    steps += [(k + 1, k, moves[k]) for k in range(total - 1, count - 1)]
    for k, known, move in steps:
        candidate = move @ placements[known]
        # Where a move cannot be trusted the picture stays put rather than jumping.
        if not _settled(candidate, placements[known], (width, height)):
            candidate = placements[known]
            frozen += k < total
        placements[k] = candidate
    corners = np.array([cv2.perspectiveTransform(quad, h).reshape(4, 2) for h in placements])
    corners = _smooth(corners, count)[:total]
    placements = [
        cv2.getPerspectiveTransform(quad.reshape(4, 2), c.astype(np.float32)) for c in corners
    ]
    sample = np.float32(
        [[x, y] for y in range(0, height, 16) for x in range(0, width, 16)]
    ).reshape(-1, 1, 2)
    inside = np.array([world.width, world.height]) + CANVAS_MARGIN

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
    errors, written = [], 0
    frames = _frames(args.take, width, height)
    for k, frame in enumerate(frames):
        if k >= total:
            frames.close()
            break
        green = _greenness(frame)
        solid = cv2.morphologyEx(
            (green > KEY_HIGH).astype(np.uint8), cv2.MORPH_CLOSE, np.ones((15, 15))
        )
        region = cv2.dilate(solid, np.ones((21, 21), np.uint8)).astype(np.float32)
        key = np.clip((green - KEY_LOW) / (KEY_HIGH - KEY_LOW), 0, 1) * region
        b, g, r = (frame[..., i].astype(np.float32) for i in range(3))
        clean = np.dstack([b, np.minimum(g, np.maximum(r, b)), r])  # despill the whole frame
        fore_out.stdin.write(
            np.clip(clean * (1 - key[..., None]) + 0.5, 0, 255).astype(np.uint8).tobytes()
        )
        key_out.stdin.write(np.clip(key * 255 + 0.5, 0, 255).astype(np.uint8).tobytes())
        written += 1
        keyed = key[::16, ::16].reshape(-1) > 0.5
        if keyed.any():
            on_plate = cv2.perspectiveTransform(sample, np.linalg.inv(placements[k]))
            on_plate = on_plate.reshape(-1, 2)[keyed]
            if np.any(on_plate < -CANVAS_MARGIN) or np.any(on_plate > inside):
                raise SystemExit(f"frame {k}: the wall reaches beyond the picture canvas")
        if k % 6 == 0 and solid.mean() > 0.05:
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
        raise SystemExit("no panel seams could be compared")
    median, p95 = float(np.median(errors)), float(np.percentile(errors, 95))
    if median > SIDE_RESIDUAL_MEDIAN or p95 > SIDE_RESIDUAL_P95:
        raise SystemExit(f"seams off by {median:.1f} px (median), {p95:.1f} px (95th)")

    coefficients = []
    for placement in placements:
        to_plate = np.linalg.inv(placement)
        coefficients.append([float(v) for v in (to_plate / to_plate[2, 2]).reshape(-1)[:8]])
    kept = kinds[: total - 1]
    _write_meta(
        args,
        manifest,
        world,
        plate_path,
        end,
        wall_rect,
        total,
        coefficients,
        {
            "camera": "side",
            "take_fps": str(take_rate),
            "until_take_frame": total,
            "anchor_seams": args.seams,
            "tracking": {kind: kept.count(kind) for kind in sorted(set(kept))},
            "frozen_frames": frozen,
            "anchor_rows": args.rows,
            "seam_residual_px": {
                "median": round(float(np.median(errors)), 2),
                "p95": round(float(np.percentile(errors, 95)), 2),
                "max": round(max(errors), 2),
            },
        },
    )
    print(
        f"{total} frames ({frozen} frozen), seam residual median {median:.2f} px, 95th {p95:.2f} px"
    )


def _write_meta(args, manifest, world, plate_path, end, wall_rect, total, coefficients, extra):
    zone = manifest["display_zone"]["rect"]
    layer_path = args.studio / manifest["shadow_layer"]["path"]
    meta = {
        "schema": 2,
        "width": int(manifest["width"]),
        "height": int(manifest["height"]),
        "fps": args.fps,
        "frames": total,
        "plate_size": [world.width, world.height],
        "plate_wall": [wall_rect["x"], wall_rect["y"], wall_rect["width"], wall_rect["height"]],
        "opening_origin": [end["x"], end["y"]],
        "perspective": coefficients,
        **extra,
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


def _pairs(text: str) -> list[tuple[float, float]]:
    return [tuple(float(v) for v in item.split(":")) for item in text.split(",")]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--take", required=True, type=Path)
    parser.add_argument("--side", action="store_true", help="a second camera's take")
    parser.add_argument("--seams", help="take_x:plate_x pairs of vertical seams (--side)")
    parser.add_argument("--rows", help="take_y:plate_y pairs of horizontal seams (--side)")
    parser.add_argument("--until", type=int, help="take frames to keep (--side)")
    parser.add_argument("--opening", type=Path, help="green end frame given")
    parser.add_argument("--studio", required=True, type=Path, help="studio asset directory")
    parser.add_argument("--base", required=True, type=Path, help="3D title sequence")
    parser.add_argument("--sequence", required=True, type=Path, help="stored full sequence")
    parser.add_argument("--hold-from", type=float, help="seconds; camera still")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--fps", type=int, default=25)
    args = parser.parse_args()
    if args.side:
        if not (args.seams and args.rows and args.until):
            raise SystemExit("--side needs --seams, --rows and --until")
    elif args.opening is None or args.hold_from is None:
        raise SystemExit("--opening and --hold-from are required")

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

    if args.side:
        _measure_side(args, manifest, world, plate_path, plate_seams, end, wall_rect)
        return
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
