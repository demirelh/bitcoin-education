"""Stutter checks on a GitHub runner: the Pi side, the runner loop and the fallback.

No network: a fake release store stands in for the GitHub API, and the real
runner loop (``scripts/stutter_worker.serve``) runs in a thread against it.
"""

from __future__ import annotations

import importlib.util
import itertools
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from btcedu.core import remote_stutter
from btcedu.core.remote_stutter import RemoteStutterChecker, verdict_from_dict
from btcedu.core.tts_stutter import StutterVerdict
from btcedu.services.github_actions_service import GitHubActionsError

_spec = importlib.util.spec_from_file_location(
    "stutter_worker", Path(__file__).resolve().parent.parent / "scripts" / "stutter_worker.py"
)
stutter_worker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(stutter_worker)


class FakeReleases:
    """The handful of release endpoints both sides use, kept in memory."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.assets: dict[int, dict] = {}
        self.ids = itertools.count(1)
        self.release_alive = False
        self.dispatched: list[dict] = []
        self.deleted_release = False

    def create_draft_release(self, tag, body=""):
        self.release_alive = True
        return {"id": 7, "tag_name": tag}

    def dispatch_workflow(self, workflow, ref, inputs):
        self.dispatched.append({"workflow": workflow, "ref": ref, **inputs})

    def upload_release_asset_bytes(self, release_id, data, name):
        with self.lock:
            asset_id = next(self.ids)
            self.assets[asset_id] = {"id": asset_id, "name": name, "data": data}
        return {"id": asset_id, "name": name}

    def list_release_assets(self, release_id):
        if not self.release_alive:
            raise GitHubActionsError("gone", status_code=404)
        with self.lock:
            return [{"id": a["id"], "name": a["name"]} for a in self.assets.values()]

    def download_release_asset(self, asset_id):
        with self.lock:
            return self.assets[asset_id]["data"]

    def delete_release_asset(self, asset_id):
        with self.lock:
            self.assets.pop(asset_id, None)

    def delete_release(self, release_id):
        self.release_alive = False
        self.deleted_release = True


def _settings(**overrides):
    values = {
        "github_stutter_workflow": "stutter.yml",
        "github_stutter_ready_timeout": 5,
        "github_stutter_verdict_timeout": 5,
        "github_stutter_poll_interval": 0.01,
        "tts_stutter_model": "small",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _take(tmp_path: Path, name="take.mp3") -> Path:
    path = tmp_path / name
    path.write_bytes(b"ID3 fake audio")
    return path


def _runner(store: FakeReleases, verdict: StutterVerdict, monkeypatch, *, ready=True):
    """The real runner loop in a thread, with the recogniser replaced."""
    seen = []

    def fake_check(audio, text, *, model):
        seen.append((Path(audio).read_bytes(), text))
        return verdict

    monkeypatch.setattr(stutter_worker.tts_stutter, "check_take", fake_check)
    if ready:
        store.upload_release_asset_bytes(7, b"{}", remote_stutter.READY_ASSET)
    thread = threading.Thread(
        target=stutter_worker.serve,
        args=(store, 7, object()),
        kwargs={"workers": 2, "poll_interval": 0.01, "idle_timeout": 30, "max_seconds": 30},
        daemon=True,
    )
    thread.start()
    return seen, thread


def _checker(store, settings=None, local=None):
    local_calls = []

    def local_model():
        local_calls.append(1)
        return local

    checker = RemoteStutterChecker(
        settings or _settings(),
        "ep-1",
        local_model,
        client_factory=lambda: (store, "main", "abc123"),
    )
    return checker, local_calls


def test_a_take_is_judged_on_the_runner(tmp_path, monkeypatch):
    store = FakeReleases()
    verdict = StutterVerdict(True, "repeated 'iyi'", "İyi dam, iyi akşamlar")
    checker, local_calls = _checker(store)
    seen = []

    def start_runner():
        while not store.dispatched:
            time.sleep(0.005)
        seen.extend(_runner(store, verdict, monkeypatch)[0])

    threading.Thread(target=start_runner, daemon=True).start()
    try:
        result = checker.check_take(_take(tmp_path), "İyi akşamlar")
    finally:
        checker.close()

    assert result == verdict
    assert checker.remote_checks == 1 and checker.local_checks == 0
    assert local_calls == []
    assert store.dispatched[0]["model"] == "small"
    assert store.dispatched[0]["commit"] == "abc123"
    assert store.deleted_release


def test_answered_jobs_are_removed_from_the_release(tmp_path, monkeypatch):
    store = FakeReleases()
    checker, _ = _checker(store)
    checker._start()
    _runner(store, StutterVerdict(False), monkeypatch)
    try:
        for i in range(3):
            assert checker.check_take(_take(tmp_path, f"t{i}.mp3"), "Metin").stuttered is False
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and any(
            a["name"].startswith(("job-", "verdict-")) for a in store.assets.values()
        ):
            time.sleep(0.01)
    finally:
        checker.close()

    assert [a["name"] for a in store.assets.values()] == [remote_stutter.READY_ASSET]


def test_parallel_takes_each_get_their_own_verdict(tmp_path, monkeypatch):
    store = FakeReleases()
    checker, _ = _checker(store)
    checker._start()

    def by_text(audio, text, *, model):
        return StutterVerdict(text == "bad", "repeated" if text == "bad" else "")

    _runner(store, StutterVerdict(False), monkeypatch)
    monkeypatch.setattr(stutter_worker.tts_stutter, "check_take", by_text)
    results = {}

    def check(text):
        results[text] = checker.check_take(_take(tmp_path, f"{text}.mp3"), text).stuttered

    threads = [threading.Thread(target=check, args=(t,)) for t in ("good", "bad", "fine")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    checker.close()

    assert results == {"good": False, "bad": True, "fine": False}


def test_a_runner_that_never_becomes_ready_sends_takes_to_the_pi(tmp_path, monkeypatch):
    store = FakeReleases()
    checker, local_calls = _checker(store, _settings(github_stutter_ready_timeout=0.2))
    local = object()
    checker._local_model = lambda: local_calls.append(1) or local
    monkeypatch.setattr(
        "btcedu.core.tts_stutter.check_take",
        lambda audio, text, *, model: StutterVerdict(False, heard=f"local {model is local}"),
    )

    first = checker.check_take(_take(tmp_path), "Metin")
    second = checker.check_take(_take(tmp_path, "b.mp3"), "Metin")
    checker.close()

    assert first.heard == "local True" and second.heard == "local True"
    assert checker.remote_checks == 0 and checker.local_checks == 2
    assert len(store.dispatched) == 1


def test_code_not_on_github_means_local_checks(tmp_path, monkeypatch):
    def refuse():
        raise RuntimeError("local HEAD is not origin/main")

    checker = RemoteStutterChecker(_settings(), "ep-1", lambda: "model", client_factory=refuse)
    monkeypatch.setattr(
        "btcedu.core.tts_stutter.check_take",
        lambda audio, text, *, model: StutterVerdict(False, heard=model),
    )

    verdict = checker.check_take(_take(tmp_path), "Metin")
    checker.close()

    assert verdict.heard == "model"
    assert checker.local_checks == 1


def test_a_runner_error_is_not_read_as_a_clean_take(tmp_path, monkeypatch):
    store = FakeReleases()
    checker, _ = _checker(store)
    checker._start()

    local_verdict = StutterVerdict(True, "repeated 'x'")

    def check(audio, text, *, model):
        # Runner and Pi share the module here; the model tells them apart.
        if model == "local":
            return local_verdict
        raise RuntimeError("ffprobe missing")

    _runner(store, StutterVerdict(False), monkeypatch)
    monkeypatch.setattr(stutter_worker.tts_stutter, "check_take", check)
    checker._local_model = lambda: "local"

    verdict = checker.check_take(_take(tmp_path), "Metin")
    checker.close()

    assert verdict is local_verdict
    assert checker.local_checks == 1


def test_a_failed_model_load_on_the_runner_falls_back(tmp_path, monkeypatch):
    store = FakeReleases()
    checker, _ = _checker(store)
    checker._start()
    store.upload_release_asset_bytes(7, b"{}", remote_stutter.FAILED_ASSET)
    monkeypatch.setattr(
        "btcedu.core.tts_stutter.check_take", lambda audio, text, *, model: StutterVerdict(False)
    )
    checker._local_model = lambda: "local"

    assert checker.check_take(_take(tmp_path), "Metin").stuttered is False
    checker.close()
    assert checker.local_checks == 1


def test_the_runner_stops_when_the_release_is_deleted(monkeypatch):
    store = FakeReleases()
    store.release_alive = True
    _, thread = _runner(store, StutterVerdict(False), monkeypatch)
    store.delete_release(7)
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_the_runner_stops_when_the_pi_goes_quiet():
    store = FakeReleases()
    store.release_alive = True
    clock = itertools.count(0, 10)

    reason = stutter_worker.serve(
        store,
        7,
        object(),
        workers=1,
        poll_interval=0,
        idle_timeout=25,
        max_seconds=1000,
        clock=lambda: next(clock),
        sleep=lambda _s: None,
    )

    assert reason == "idle"


@pytest.mark.parametrize("bad", [{"stuttered": "yes"}, {"error": "boom"}])
def test_a_malformed_verdict_is_rejected(bad):
    with pytest.raises((ValueError, RuntimeError)):
        verdict_from_dict(bad)


def test_the_tts_stage_hands_takes_to_the_remote_checker(tmp_path):
    from btcedu.core import tts as tts_module

    calls = []

    class Remote:
        def check_take(self, audio, text):
            calls.append((audio, text))
            return StutterVerdict(False)

    request = SimpleNamespace(text="İyi akşamlar")
    target = _take(tmp_path)

    stuttered = tts_module._take_stutters(target, request, Remote(), "label", 1, 3)

    assert stuttered is False
    assert calls == [(target, "İyi akşamlar")]


def test_the_remote_checker_is_only_used_while_the_stage_runs():
    from btcedu.core import tts as tts_module

    settings = SimpleNamespace(tts_stutter_check_enabled=True, tts_stutter_model="")
    remote = object()
    token = tts_module._REMOTE_STUTTER.set(remote)
    try:
        assert tts_module._stutter_model(settings, 4) is remote
    finally:
        tts_module._REMOTE_STUTTER.reset(token)
    assert tts_module._stutter_model(settings, 4) is None


def test_the_profile_checks_on_github_and_env_can_force_local():
    from btcedu.config import Settings
    from btcedu.core.tts import _resolve_tts_config

    episode = SimpleNamespace(content_profile="tagesschau_tr")

    assert _resolve_tts_config(episode, Settings())["stutter_check_where"] == "github"
    forced = Settings(tts_stutter_check_where="local")
    assert _resolve_tts_config(episode, forced)["stutter_check_where"] == "local"


def test_the_workflow_runs_the_worker_with_the_release_and_model():
    import yaml

    workflow = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "stutter.yml"
    doc = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    inputs = doc[True]["workflow_dispatch"]["inputs"]
    steps = doc["jobs"]["stutter"]["steps"]
    run = next(step["run"] for step in steps if "stutter_worker.py" in step.get("run", ""))

    assert {"job_id", "release_id", "model", "commit"} <= set(inputs)
    assert "inputs.release_id" in run and "inputs.model" in run
    assert json.dumps(doc["permissions"]) == '{"contents": "write"}'
