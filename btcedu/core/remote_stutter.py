"""Stutter checks on a GitHub runner, for the length of one TTS stage.

On the Pi faster-whisper ``small`` needs about ninety seconds per take, which is
most of the TTS stage. A hosted runner reads a take several times faster, but a
workflow run takes a minute or two to start, so one run serves the whole stage:
the first take that needs a check starts it, the runner loads the model once and
then picks takes off a temporary draft release, judges each with the very same
:func:`btcedu.core.tts_stutter.check_take` the Pi would use, and leaves the
verdict next to it. When the stage ends the release is deleted and the runner
stops.

Any trouble -- the run never becomes ready, a verdict does not arrive, the API
fails -- sends that take and every later one to the local check. A remote
failure costs time, never a verdict.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from btcedu.core.tts_stutter import StutterVerdict

logger = logging.getLogger(__name__)

JOB_PREFIX = "job-"
VERDICT_PREFIX = "verdict-"
READY_ASSET = "ready.json"
FAILED_ASSET = "failed.json"


def asset_uploaded(asset: dict) -> bool:
    # GitHub lists an asset as "starter" while it is still uploading; fetching it then 404s.
    return asset.get("state", "uploaded") == "uploaded"


def verdict_to_dict(verdict: StutterVerdict, seconds: float) -> dict:
    return {
        "stuttered": verdict.stuttered,
        "reason": verdict.reason,
        "heard": verdict.heard,
        "seconds": round(seconds, 1),
    }


def verdict_from_dict(data: dict) -> StutterVerdict:
    if data.get("error"):
        raise RuntimeError(f"runner could not check the take: {data['error']}")
    stuttered = data.get("stuttered")
    if stuttered is not None and not isinstance(stuttered, bool):
        raise ValueError(f"invalid verdict {stuttered!r}")
    return StutterVerdict(stuttered, str(data.get("reason") or ""), str(data.get("heard") or ""))


def job_payload(audio: Path, text: str) -> bytes:
    return json.dumps(
        {
            "name": audio.name,
            "text": text,
            "audio": base64.b64encode(audio.read_bytes()).decode("ascii"),
        }
    ).encode("utf-8")


@dataclass
class _Slot:
    event: threading.Event = field(default_factory=threading.Event)
    verdict: StutterVerdict | None = None
    error: str = ""


class RemoteStutterChecker:
    """Duck-types a stutter model: :meth:`check_take` is what the TTS loop calls."""

    def __init__(
        self,
        settings,
        episode_id: str,
        local_model: Callable[[], object],
        *,
        client_factory: Callable[[], tuple[object, str, str]] | None = None,
    ) -> None:
        self._settings = settings
        self._episode_id = episode_id
        self._local_model = local_model
        self._client_factory = client_factory or self._default_client
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._slots: dict[str, _Slot] = {}
        self._client = None
        self._release_id: int | None = None
        self._started = False
        self._deadline = 0.0
        self._failed = ""
        self._poller: threading.Thread | None = None
        self.remote_checks = 0
        self.local_checks = 0
        self.remote_seconds = 0.0

    # -- what the TTS loop sees ---------------------------------------------

    def check_take(self, audio: Path, text: str) -> StutterVerdict:
        if not self._failed:
            try:
                return self._check_remote(audio, text)
            except Exception as exc:  # noqa: BLE001 - any remote failure means: check here
                self._give_up(f"{type(exc).__name__}: {exc}")
        from btcedu.core import tts_stutter

        with self._lock:
            self.local_checks += 1
        return tts_stutter.check_take(audio, text, model=self._local_model())

    def close(self) -> None:
        """End the remote session; the runner stops once its release is gone."""
        self._stop.set()
        self._ready.set()
        if self._poller is not None:
            self._poller.join(timeout=30)
        if self._client is not None and self._release_id is not None:
            self._client.delete_release(self._release_id)
        if self._started:
            logger.info(
                "Stutter checks for %s: %d on the runner (%.0fs there), %d local%s",
                self._episode_id,
                self.remote_checks,
                self.remote_seconds,
                self.local_checks,
                f" ({self._failed})" if self._failed else "",
            )

    # -- remote session -------------------------------------------------------

    def _default_client(self):
        from btcedu.core.remote_render import (
            current_branch,
            current_git_commit,
            remote_branch_head,
            resolve_repo,
        )
        from btcedu.services.github_actions_service import GitHubActionsClient

        commit = current_git_commit()
        branch = current_branch()
        if remote_branch_head(branch) != commit:
            raise RuntimeError(
                f"local HEAD {commit[:8]} is not origin/{branch}; the runner would "
                "check with different code"
            )
        token = getattr(self._settings, "github_token", "") or os.environ.get("GITHUB_TOKEN", "")
        return GitHubActionsClient(token, resolve_repo(self._settings)), branch, commit

    def _start(self) -> None:
        """Dispatch the run once, on the first take that needs a check."""
        with self._lock:
            if self._started:
                return
            self._started = True
            self._deadline = time.monotonic() + float(self._settings.github_stutter_ready_timeout)
        client, branch, commit = self._client_factory()
        self._client = client
        session = f"{self._episode_id}-{uuid.uuid4().hex[:8]}"
        release = client.create_draft_release(
            tag=f"stutter-job-{session}",
            body=f"Stutter checks for {self._episode_id}. Deleted automatically.",
        )
        self._release_id = release["id"]
        client.dispatch_workflow(
            self._settings.github_stutter_workflow,
            ref=branch,
            inputs={
                "job_id": session,
                "release_id": str(release["id"]),
                "commit": commit,
                "model": self._settings.tts_stutter_model,
            },
        )
        logger.info("Stutter-check runner requested for %s (%s)", self._episode_id, session)
        self._poller = threading.Thread(target=self._poll, name="stutter-remote-poll", daemon=True)
        self._poller.start()

    def _check_remote(self, audio: Path, text: str) -> StutterVerdict:
        self._start()
        if not self._ready.wait(max(0.0, self._deadline - time.monotonic())):
            raise TimeoutError("the runner did not become ready")
        if self._failed or self._stop.is_set():
            raise RuntimeError(self._failed or "session closed")
        job_id = uuid.uuid4().hex[:12]
        slot = _Slot()
        with self._lock:
            self._slots[job_id] = slot
        try:
            self._client.upload_release_asset_bytes(
                self._release_id, job_payload(audio, text), f"{JOB_PREFIX}{job_id}.json"
            )
            if not slot.event.wait(float(self._settings.github_stutter_verdict_timeout)):
                raise TimeoutError("no verdict from the runner")
            if slot.verdict is None:
                raise RuntimeError(slot.error or self._failed or "no verdict")
            with self._lock:
                self.remote_checks += 1
            return slot.verdict
        finally:
            with self._lock:
                self._slots.pop(job_id, None)

    def _poll(self) -> None:
        errors = 0
        interval = float(self._settings.github_stutter_poll_interval)
        while not self._stop.wait(interval):
            if self._failed:
                return
            if not self._ready.is_set() and time.monotonic() > self._deadline:
                self._give_up("the runner did not become ready")
                return
            try:
                assets = self._client.list_release_assets(self._release_id)
                errors = 0
            except Exception as exc:  # noqa: BLE001
                errors += 1
                if errors >= 3:
                    self._give_up(f"cannot list the release: {exc}")
                    return
                continue
            by_name = {asset.get("name"): asset for asset in assets}
            if FAILED_ASSET in by_name:
                self._give_up("the runner could not load the model")
                return
            if READY_ASSET in by_name:
                self._ready.set()
            for name, asset in by_name.items():
                if name.startswith(VERDICT_PREFIX) and asset_uploaded(asset):
                    self._collect(name[len(VERDICT_PREFIX) : -len(".json")], asset, by_name)

    def _collect(self, job_id: str, asset: dict, by_name: dict) -> None:
        with self._lock:
            slot = self._slots.get(job_id)
        if slot is None or slot.event.is_set():
            return
        try:
            data = json.loads(self._client.download_release_asset(asset["id"]))
            slot.verdict = verdict_from_dict(data)
            with self._lock:
                self.remote_seconds += float(data.get("seconds") or 0.0)
        except Exception as exc:  # noqa: BLE001
            slot.error = f"{type(exc).__name__}: {exc}"
        slot.event.set()
        for name in (f"{JOB_PREFIX}{job_id}.json", f"{VERDICT_PREFIX}{job_id}.json"):
            stale = by_name.get(name)
            if stale:
                try:
                    self._client.delete_release_asset(stale["id"])
                except Exception:  # noqa: BLE001 - the release is deleted at the end anyway
                    pass

    def _give_up(self, reason: str) -> None:
        with self._lock:
            if self._failed:
                return
            self._failed = reason
            slots = list(self._slots.values())
        logger.warning("Stutter checks for %s fall back to the Pi: %s", self._episode_id, reason)
        self._ready.set()
        for slot in slots:
            slot.error = slot.error or reason
            slot.event.set()
