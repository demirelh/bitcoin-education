"""Measure the held end of the title sequence's studio shot, once per generated shot.

The studio shot ends on a still camera over the opening shot. For every held
frame this writes how much of each pixel is visible wall (the opening shot's
wall area minus the presenter), so ``btcedu.core.intro_wall`` can dissolve the
wall to the episode's picture. Needs OpenCV (``.[frames]``), onnxruntime and the
MODNet portrait-matting model (Apache-2.0, e.g. Xenova/modnet ``onnx/model.onnx``).

    python scripts/build_intro_wall.py --take seedance.mp4 --opening last_frame.png \
        --studio assets/almanya24/studio --modnet modnet.onnx --hold-from 8.2 \
        --base intro_sequence.mp4 --sequence intro_sequence_studio.mp4 \
        --out data/assets/tagesschau_tr/intro3d/studio_wall

Writes ``studio_shot.mp4`` (the take at the render rate), ``studio_shot_wall.mkv``
(FFV1 grey, held frames only) and ``studio_shot_wall.json``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort
from PIL import Image


def _frames(path: Path, width: int, height: int):
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
        stdout=subprocess.PIPE,
    )
    size = width * height * 3
    while len(buffer := proc.stdout.read(size)) == size:
        yield np.frombuffer(buffer, np.uint8).reshape(height, width, 3)
    proc.wait()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--take", required=True, type=Path)
    parser.add_argument("--opening", required=True, type=Path, help="frame the take ends on")
    parser.add_argument("--studio", required=True, type=Path, help="studio asset directory")
    parser.add_argument("--modnet", required=True, type=Path)
    parser.add_argument("--hold-from", required=True, type=float, help="seconds; camera still")
    parser.add_argument("--base", required=True, type=Path, help="3D title sequence")
    parser.add_argument("--sequence", required=True, type=Path, help="stored full sequence")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--fps", type=int, default=25)
    args = parser.parse_args()

    manifest = json.loads((args.studio / "manifest.json").read_text(encoding="utf-8"))
    width, height = int(manifest["width"]), int(manifest["height"])
    zone = manifest["display_zone"]["rect"]
    layer_path = args.studio / manifest["shadow_layer"]["path"]
    layer = np.asarray(Image.open(layer_path).convert("RGBA"), np.float32)[..., 3] / 255.0
    wall = np.zeros((height, width), np.float32)
    wall[zone["y"] : zone["y"] + zone["height"], zone["x"] : zone["x"] + zone["width"]] = 1.0
    wall *= 1.0 - layer

    args.out.mkdir(parents=True, exist_ok=True)
    shot = args.out / "studio_shot.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(args.take), "-an"]
        + ["-vf", f"fps={args.fps},format=yuv420p", "-c:v", "libx264", "-preset", "slow"]
        + ["-crf", "10", "-profile:v", "high", str(shot)],
        check=True,
    )

    session = ort.InferenceSession(str(args.modnet), providers=["CPUExecutionProvider"])

    def person(frame: np.ndarray) -> np.ndarray:
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        x = cv2.resize(rgb, (896, 512), interpolation=cv2.INTER_AREA)
        x = (x.astype(np.float32) / 127.5 - 1.0).transpose(2, 0, 1)[None]
        alpha = session.run(None, {"input": x})[0][0, 0]
        return np.clip(cv2.resize(alpha, (width, height), interpolation=cv2.INTER_LINEAR), 0, 1)

    first = round(args.hold_from * args.fps)
    held, total = [], 0
    for index, frame in enumerate(_frames(shot, width, height)):
        total += 1
        if index >= first:
            held.append(frame)

    # Where the held shot lies on the opening shot, matched on everything but her.
    opening = cv2.imread(str(args.opening))
    middle = held[len(held) // 2]
    sift = cv2.SIFT_create(nfeatures=8000)
    k_open, d_open = sift.detectAndCompute(
        cv2.cvtColor(opening, cv2.COLOR_BGR2GRAY), ((person(opening) < 0.1) * 255).astype(np.uint8)
    )
    k_shot, d_shot = sift.detectAndCompute(
        cv2.cvtColor(middle, cv2.COLOR_BGR2GRAY), ((person(middle) < 0.1) * 255).astype(np.uint8)
    )
    good = [
        pair[0]
        for pair in cv2.BFMatcher(cv2.NORM_L2).knnMatch(d_shot, d_open, k=2)
        if len(pair) == 2 and pair[0].distance < 0.7 * pair[1].distance
    ]
    src = np.float32([k_shot[m.queryIdx].pt for m in good])
    dst = np.float32([k_open[m.trainIdx].pt for m in good])
    registration, inliers = cv2.findHomography(src, dst, cv2.USAC_MAGSAC, 2.0)
    moved = cv2.perspectiveTransform(src.reshape(-1, 1, 2), registration).reshape(-1, 2)
    error = float(np.median(np.linalg.norm(moved - dst, axis=1)[inliers.ravel() > 0]))
    wall_in_shot = cv2.warpPerspective(wall, np.linalg.inv(registration), (width, height))

    encoder = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray"]
        + ["-s", f"{width}x{height}", "-r", str(args.fps), "-i", "-"]
        + ["-c:v", "ffv1", "-level", "3", str(args.out / "studio_shot_wall.mkv")],
        stdin=subprocess.PIPE,
    )
    for frame in held:
        visible = wall_in_shot * (1.0 - person(frame))
        encoder.stdin.write(np.clip(visible * 255 + 0.5, 0, 255).astype(np.uint8).tobytes())
    encoder.stdin.close()
    if encoder.wait() != 0:
        raise SystemExit("mask encode failed")

    coefficients = (registration / registration[2, 2]).reshape(-1)[:8]
    meta = {
        "schema": 1,
        "width": width,
        "height": height,
        "fps": args.fps,
        "frames": total,
        "hold_from_frame": first,
        "registration": [float(v) for v in coefficients],
        "registration_median_px": round(error, 3),
        "display_zone": [zone["x"], zone["y"], zone["width"], zone["height"]],
        "shadow_layer_sha256": hashlib.sha256(layer_path.read_bytes()).hexdigest(),
        "sha256": {
            name: hashlib.sha256(path.read_bytes()).hexdigest()
            for name, path in (
                ("sequence", args.sequence),
                ("base", args.base),
                ("shot", shot),
                ("mask", args.out / "studio_shot_wall.mkv"),
            )
        },
    }
    (args.out / "studio_shot_wall.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    print(f"{len(held)} held frames from {first}, registration error {error:.2f} px")


if __name__ == "__main__":
    main()
