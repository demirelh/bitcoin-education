#!/usr/bin/env python3
"""Check TTS takes for stutters on a GitHub Actions runner.

Started by ``btcedu/core/remote_stutter.py`` at the first take of a TTS stage.
Loads the recogniser once, announces itself with ``ready.json`` on the job's
draft release, then judges every ``job-<id>.json`` that appears there with
``tts_stutter.check_take`` -- the same code the Pi runs locally -- and answers
with ``verdict-<id>.json``. Stops when the Pi deletes the release, when no take
has arrived for a while, or at the time limit.
"""

import argparse
import base64
import json
import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from btcedu.core import tts_stutter  # noqa: E402
from btcedu.core.remote_stutter import (  # noqa: E402
    FAILED_ASSET,
    JOB_PREFIX,
    READY_ASSET,
    VERDICT_PREFIX,
    asset_uploaded,
    verdict_to_dict,
)
from btcedu.services.github_actions_service import (  # noqa: E402
    GitHubActionsClient,
    GitHubActionsError,
)


def _upload_json(client, release_id: int, name: str, data: dict) -> None:
    client.upload_release_asset_bytes(release_id, json.dumps(data).encode("utf-8"), name)


def check_job(client, release_id: int, model, asset: dict) -> None:
    job_id = asset["name"][len(JOB_PREFIX) : -len(".json")]
    try:
        job = json.loads(client.download_release_asset(asset["id"]))
        suffix = Path(job.get("name") or "take.mp3").suffix or ".mp3"
        with tempfile.TemporaryDirectory(prefix="stutter-") as tmp:
            audio = Path(tmp) / f"take{suffix}"
            audio.write_bytes(base64.b64decode(job["audio"]))
            started = time.monotonic()
            verdict = tts_stutter.check_take(audio, job["text"], model=model)
        result = verdict_to_dict(verdict, time.monotonic() - started)
    except Exception as exc:  # noqa: BLE001 - the Pi checks this take itself
        result = {"error": f"{type(exc).__name__}: {exc}"[:500]}
    _upload_json(client, release_id, f"{VERDICT_PREFIX}{job_id}.json", result)
    print(f"{job_id}: {result.get('stuttered')} {result.get('seconds', '')}s", flush=True)


def serve(
    client,
    release_id: int,
    model,
    *,
    workers: int,
    poll_interval: float,
    idle_timeout: float,
    max_seconds: float,
    clock=time.monotonic,
    sleep=time.sleep,
) -> str:
    """Answer jobs until the release is gone, the Pi went quiet, or time is up."""
    started = last_job = clock()
    seen: set[str] = set()
    errors = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        running = []
        while True:
            try:
                assets = client.list_release_assets(release_id)
                errors = 0
            except GitHubActionsError as exc:
                if exc.status_code == 404:
                    return "release deleted"
                errors += 1
                if errors > 10:
                    raise
                sleep(poll_interval)
                continue
            names = {asset.get("name") for asset in assets}
            for asset in assets:
                name = asset.get("name") or ""
                answered = f"{VERDICT_PREFIX}{name[len(JOB_PREFIX) :]}" in names
                if (
                    name.startswith(JOB_PREFIX)
                    and name not in seen
                    and not answered
                    and asset_uploaded(asset)
                ):
                    seen.add(name)
                    last_job = clock()
                    running.append(pool.submit(check_job, client, release_id, model, asset))
            running = [future for future in running if not future.done()]
            if not running and clock() - last_job > idle_timeout:
                return "idle"
            if clock() - started > max_seconds:
                return "time limit"
            sleep(poll_interval)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-id", type=int, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--poll-interval", type=float, default=3.0)
    parser.add_argument("--idle-timeout", type=float, default=600.0)
    parser.add_argument("--max-seconds", type=float, default=50 * 60)
    args = parser.parse_args()

    client = GitHubActionsClient(os.environ["GH_TOKEN"], os.environ["GITHUB_REPOSITORY"])
    workers = os.cpu_count() or 2
    started = time.monotonic()
    model = tts_stutter.load_model(args.model, num_workers=workers, cpu_threads=1)
    if model is None:
        _upload_json(client, args.release_id, FAILED_ASSET, {"model": args.model})
        return 1
    _upload_json(
        client,
        args.release_id,
        READY_ASSET,
        {"model": args.model, "workers": workers, "load_seconds": time.monotonic() - started},
    )
    print(f"ready: {args.model}, {workers} workers", flush=True)
    reason = serve(
        client,
        args.release_id,
        model,
        workers=workers,
        poll_interval=args.poll_interval,
        idle_timeout=args.idle_timeout,
        max_seconds=args.max_seconds,
    )
    print(f"stopping: {reason}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
