"""Unit tests for HeyGenVoiceService and provider routing in btcedu.core.tts."""

from __future__ import annotations

import json
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from btcedu.services.elevenlabs_service import TTSRequest
from btcedu.services.heygen_voice_service import (
    HeyGenVoiceAPIError,
    HeyGenVoiceService,
    compute_heygen_tts_cost,
    words_from_original_characters,
)


def _fake_mp3() -> bytes:
    return b"ID3\x04" + b"\x00" * 64


def test_compute_heygen_tts_cost():
    assert compute_heygen_tts_cost(0, auth_mode="oauth") == 0.0
    assert compute_heygen_tts_cost(300, auth_mode="oauth") == 0.0194
    assert compute_heygen_tts_cost(1200, auth_mode="oauth") == 0.0388
    assert compute_heygen_tts_cost(1000, auth_mode="api_key", model="heygen-voice-1") == 0.015
    assert compute_heygen_tts_cost(1000, auth_mode="api_key", model="heygen-voice-1-turbo") == 0.004
    assert (
        compute_heygen_tts_cost(1000, auth_mode="api_key", model="heygen-voice-1-turbo-free") == 0.0
    )


def test_words_from_original_characters():
    chars = [
        {"text": "İ", "start_time": 0.1, "end_time": 0.2},
        {"text": "y", "start_time": 0.2, "end_time": 0.3},
        {"text": "i", "start_time": 0.3, "end_time": 0.4},
        {"text": " ", "start_time": 0.4, "end_time": 0.5},
        {"text": "g", "start_time": 0.5, "end_time": 0.6},
        {"text": "ü", "start_time": 0.6, "end_time": 0.7},
        {"text": "n", "start_time": 0.7, "end_time": 0.8},
    ]
    words = words_from_original_characters(chars)
    assert words is not None
    assert [(w.word, w.start, w.end) for w in words] == [
        ("İyi", 0.1, 0.4),
        ("gün", 0.5, 0.8),
    ]
    assert words_from_original_characters([]) is None
    assert words_from_original_characters(None) is None


def test_oauth_cli_strips_api_key_and_returns_mp3_with_timings(tmp_path, monkeypatch):
    fake_cli = tmp_path / "heygen"
    fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setenv("HEYGEN_API_KEY", "secret-must-not-leak")

    captured_env = {}
    captured_payload = {}

    def _fake_run(cmd, *, input, env, capture_output, text, timeout):
        captured_env.update(env)
        captured_payload.update(json.loads(input))
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps(
                {
                    "data": {
                        "audio_url": "https://cdn.example/test.mp3",
                        "original_characters": [
                            {"text": "M", "start_time": 0.0, "end_time": 0.1},
                            {"text": "e", "start_time": 0.1, "end_time": 0.2},
                        ],
                    }
                }
            ),
            stderr="",
        )

    dl = MagicMock(content=_fake_mp3())
    dl.raise_for_status.return_value = None

    reserved, settled, released = [], [], []
    svc = HeyGenVoiceService(
        auth_mode="oauth",
        cli_path=str(fake_cli),
        default_voice_id="v1",
        language="tr",
        expressiveness_boost=0.0,
        before_api_call=lambda s, c: reserved.append((s, c)),
        after_api_call=lambda c: settled.append(c),
        release_api_call=lambda c: released.append(c),
    )

    with (
        patch("btcedu.services.heygen_voice_service.subprocess.run", side_effect=_fake_run),
        patch("btcedu.services.heygen_voice_service.requests.get", return_value=dl),
        patch("btcedu.services.heygen_voice_service._measure_duration", return_value=(1.5, 44100)),
    ):
        resp = svc.synthesize(TTSRequest(text="Me", voice_id="v1", model="heygen-voice-1"))

    assert "HEYGEN_API_KEY" not in captured_env
    assert captured_payload["with_timestamps"] is True
    assert captured_payload["output_format"]["encoding"] == "mp3"
    assert captured_payload["language"] == "tr"
    assert resp.audio_bytes == _fake_mp3()
    assert resp.sample_rate == 44100
    assert resp.duration_seconds == 1.5
    assert resp.word_timings is not None and resp.word_timings[0].word == "Me"
    assert reserved == [(0, 2)]
    assert settled == [2]
    assert released == []


def test_api_key_mode_fails_fast_on_402_and_releases_budget():
    bad = MagicMock(status_code=402, text="no credit")
    bad.json.return_value = {"error": {"code": "insufficient_credit", "message": "Balance empty"}}
    released = []
    svc = HeyGenVoiceService(
        auth_mode="api_key",
        api_key="test-key",
        default_voice_id="v1",
        max_retries=3,
        release_api_call=lambda c: released.append(c),
    )
    with patch("btcedu.services.heygen_voice_service.requests.post", return_value=bad) as post:
        with pytest.raises(HeyGenVoiceAPIError) as exc_info:
            svc.synthesize(TTSRequest(text="Merhaba", voice_id="v1", model="heygen-voice-1"))

    assert exc_info.value.status_code == 402
    assert post.call_count == 1
    assert released == [7]


def test_invalid_auth_mode_and_deferred_api_key_check():
    with pytest.raises(ValueError, match="auth_mode"):
        HeyGenVoiceService(auth_mode="magic")
    # Deferred so dry_run=True can instantiate the service without a key.
    svc = HeyGenVoiceService(auth_mode="api_key", api_key="", default_voice_id="v1")
    with pytest.raises(HeyGenVoiceAPIError) as exc_info:
        svc.synthesize(TTSRequest(text="Merhaba", voice_id="v1", model="heygen-voice-1"))
    assert exc_info.value.status_code == 401


def test_download_retry_does_not_rebill_synthesis(tmp_path):
    import requests as _requests

    fake_cli = tmp_path / "heygen"
    fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")
    ok_proc = subprocess.CompletedProcess(
        [str(fake_cli)],
        0,
        stdout=json.dumps({"data": {"audio_url": "https://cdn.example/a.mp3"}}),
        stderr="",
    )
    good_dl = MagicMock(content=_fake_mp3())
    good_dl.raise_for_status.return_value = None
    settled = []
    svc = HeyGenVoiceService(
        auth_mode="oauth",
        cli_path=str(fake_cli),
        default_voice_id="v1",
        after_api_call=lambda c: settled.append(c),
    )
    with (
        patch("btcedu.services.heygen_voice_service.subprocess.run", return_value=ok_proc) as run,
        patch(
            "btcedu.services.heygen_voice_service.requests.get",
            side_effect=[_requests.ConnectionError("cdn blip"), good_dl],
        ) as get_mock,
        patch("btcedu.services.heygen_voice_service.time.sleep"),
        patch("btcedu.services.heygen_voice_service._measure_duration", return_value=(1.0, 44100)),
    ):
        resp = svc.synthesize(TTSRequest(text="Selam", voice_id="v1", model="heygen-voice-1"))

    assert run.call_count == 1
    assert get_mock.call_count == 2
    assert settled == [5]
    assert resp.audio_bytes == _fake_mp3()


def test_cli_reads_stderr_when_stdout_is_whitespace(tmp_path):
    fake_cli = tmp_path / "heygen"
    fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")
    err_proc = subprocess.CompletedProcess(
        [str(fake_cli)],
        1,
        stdout="\n  \n",
        stderr=json.dumps({"error": {"code": "insufficient_credit", "message": "Empty"}}),
    )
    svc = HeyGenVoiceService(auth_mode="oauth", cli_path=str(fake_cli), default_voice_id="v1")
    with patch("btcedu.services.heygen_voice_service.subprocess.run", return_value=err_proc) as run:
        with pytest.raises(HeyGenVoiceAPIError) as exc_info:
            svc.synthesize(TTSRequest(text="Selam", voice_id="v1", model="heygen-voice-1"))

    assert exc_info.value.status_code == 402
    assert exc_info.value.error_code == "insufficient_credit"
    assert run.call_count == 1


def test_tts_budget_uses_heygen_cost_fn():
    from btcedu.core.tts import _TTSBudget
    from btcedu.services.errors import PipelineError

    budget = _TTSBudget(
        tts_budget=0.03,
        episode_limit=5.0,
        prior_episode_cost=lambda: 0.0,
        cost_fn=lambda chars: compute_heygen_tts_cost(chars, auth_mode="oauth"),
    )
    budget.reserve(0, 300)  # 0.0194 <= 0.03
    budget.settle(300)
    assert budget.spent == pytest.approx(0.0194)
    with pytest.raises(PipelineError, match="TTS credit budget exceeded"):
        budget.reserve(300, 300)  # 0.0388 > 0.03
