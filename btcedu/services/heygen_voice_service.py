"""HeyGen Voice 1 text-to-speech service implementing the ``TTSService`` protocol.

Supports two authentication modes:
- ``oauth`` (default): invokes the official ``heygen`` CLI without ``HEYGEN_API_KEY``
  in the subprocess environment so it uses the stored OAuth session
  (``~/.heygen/credentials``), refreshes tokens automatically, and bills to the
  workspace's web-plan credits.
- ``api_key``: calls ``POST https://api.heygen.com/v3/models/audio/tts`` directly
  with ``X-Api-Key`` and bills to the API wallet.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

import requests

from btcedu.services.elevenlabs_service import (
    TTSRequest,
    TTSResponse,
    WordTiming,
    _chunk_text,
    _concatenate_audio,
    _measure_duration,
)

logger = logging.getLogger(__name__)

HEYGEN_TTS_URL = "https://api.heygen.com/v3/models/audio/tts"
MAX_CHARS_PER_REQUEST = 3000
DEFAULT_MODEL = "heygen-voice-1"
DEFAULT_LANGUAGE = "tr"
DEFAULT_EXPRESSIVENESS_BOOST = 0.0
DEFAULT_MAX_CONCURRENT_REQUESTS = 2

# HeyGen Pro plan: 0.018 EUR = 0.0193 USD per credit (ECB 2026-12-15), rounded up;
# ~1 credit/min, min 1/call.
OAUTH_CREDIT_USD = 0.0194
OAUTH_CHARS_PER_CREDIT = 900
# Published v3 API estimate per 1,000 characters.
API_COST_PER_1K_CHARS = {
    "heygen-voice-1": 0.015,
    "heygen-voice-1-turbo": 0.004,
    "heygen-voice-1-turbo-free": 0.0,
}

_TRANSIENT_STATUSES = {429, 500, 502, 503, 504}
_NON_RETRYABLE_CODES = {
    "unauthorized",
    "forbidden",
    "invalid_parameter",
    "insufficient_credit",
    "usage_limit_reached",
    "voice_not_found",
    "voice_expired",
    "voice_training_failed",
}


class HeyGenVoiceAPIError(RuntimeError):
    """Error raised when a HeyGen Voice TTS request fails."""

    def __init__(self, status_code: int, detail: str, error_code: str | None = None):
        self.status_code = status_code
        self.detail = detail
        self.error_code = error_code
        super().__init__(f"HeyGen Voice API error {status_code}: {detail}")


def compute_heygen_tts_cost(
    char_count: int,
    *,
    auth_mode: str = "oauth",
    model: str = DEFAULT_MODEL,
) -> float:
    """Estimate USD cost for one HeyGen Voice synthesis call."""
    if char_count <= 0 or model == "heygen-voice-1-turbo-free":
        return 0.0
    if auth_mode == "oauth":
        credits = max(1, (char_count + OAUTH_CHARS_PER_CREDIT - 1) // OAUTH_CHARS_PER_CREDIT)
        return round(credits * OAUTH_CREDIT_USD, 4)
    rate = API_COST_PER_1K_CHARS.get(model, API_COST_PER_1K_CHARS[DEFAULT_MODEL])
    return round((char_count / 1000.0) * rate, 4)


def words_from_original_characters(characters: object) -> list[WordTiming] | None:
    """Group HeyGen's ``original_characters`` alignment list into word timings."""
    if not isinstance(characters, list) or not characters:
        return None

    words: list[WordTiming] = []
    buf: list[str] = []
    word_start: float | None = None
    word_end: float = 0.0

    for entry in characters:
        if not isinstance(entry, dict):
            continue
        ch = str(entry.get("text") or "")
        try:
            start = float(entry["start_time"])
            end = float(entry["end_time"])
        except (KeyError, TypeError, ValueError):
            continue
        if not ch or ch.isspace():
            if buf and word_start is not None:
                words.append(WordTiming("".join(buf), word_start, word_end))
                buf = []
                word_start = None
        else:
            if word_start is None:
                word_start = start
            buf.append(ch)
            word_end = max(word_end, end)

    if buf and word_start is not None:
        words.append(WordTiming("".join(buf), word_start, word_end))
    return words or None


def _wav_to_mp3(wav_bytes: bytes) -> bytes:
    """Convert WAV bytes to 44.1 kHz 128 kbps MP3 when HeyGen returns WAV."""
    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "wav",
            "-i",
            "pipe:0",
            "-ar",
            "44100",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "128k",
            "-f",
            "mp3",
            "pipe:1",
        ],
        input=wav_bytes,
        capture_output=True,
        check=True,
        timeout=60,
    )
    return proc.stdout


def _extract_error(payload: object, fallback: str) -> tuple[str | None, str]:
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            code = err.get("code")
            msg = err.get("message") or err.get("detail") or fallback
            return (str(code) if code else None, str(msg)[:300])
        if isinstance(err, str) and err:
            return (None, err[:300])
    return (None, fallback[:300])


class HeyGenVoiceService:
    """HeyGen Voice 1 TTS service (OAuth via ``heygen`` CLI or direct API key)."""

    def __init__(
        self,
        *,
        auth_mode: str = "oauth",
        api_key: str = "",
        cli_path: str = "~/.local/bin/heygen",
        default_voice_id: str = "",
        default_model: str = DEFAULT_MODEL,
        language: str = DEFAULT_LANGUAGE,
        expressiveness_boost: float = DEFAULT_EXPRESSIVENESS_BOOST,
        max_request_chars: int = MAX_CHARS_PER_REQUEST,
        timeout_seconds: float = 180.0,
        max_retries: int = 3,
        before_api_call: Callable[[int, int], None] | None = None,
        after_api_call: Callable[[int], None] | None = None,
        release_api_call: Callable[[int], None] | None = None,
        max_concurrent_requests: int = DEFAULT_MAX_CONCURRENT_REQUESTS,
    ):
        auth_mode = (auth_mode or "oauth").strip().lower()
        if auth_mode not in {"oauth", "api_key"}:
            raise ValueError(f"Unsupported HeyGen Voice auth_mode: {auth_mode!r}")

        self.auth_mode = auth_mode
        self.api_key = api_key
        self.cli_path = str(Path(cli_path).expanduser())
        self.default_voice_id = default_voice_id
        self.default_model = default_model or DEFAULT_MODEL
        self.language = (language or "").strip().lower()
        self.expressiveness_boost = float(expressiveness_boost)
        self.max_request_chars = max(100, int(max_request_chars))
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.before_api_call = before_api_call
        self.after_api_call = after_api_call
        self.release_api_call = release_api_call
        self.max_concurrent_requests = max(1, int(max_concurrent_requests))
        self._provider_slots = threading.Semaphore(self.max_concurrent_requests)
        self._stats_lock = threading.Lock()
        self.provider_requests = 0
        self.provider_wait_seconds = 0.0

    def synthesize(self, request: TTSRequest) -> TTSResponse:
        """Synthesize *request.text* to 44.1 kHz MP3 bytes with optional word timings."""
        voice_id = request.voice_id or self.default_voice_id
        if not voice_id:
            raise ValueError("HeyGen Voice requires a voice_id")
        model = request.model or self.default_model
        text = request.text.strip()
        if not text:
            raise ValueError("Text for TTS synthesis cannot be empty")

        chunks = _chunk_text(text, self.max_request_chars)
        audio_chunks: list[bytes] = []
        chunk_timings: list[list[WordTiming] | None] = []
        total_chars = 0
        total_cost = 0.0

        for chunk in chunks:
            if self.before_api_call is not None:
                self.before_api_call(total_chars, len(chunk))
            try:
                data = self._synthesize_with_retry(chunk, voice_id, model)
            except Exception:
                self._release(len(chunk))
                raise
            # Synthesis succeeded and is now billed; settle before downloading from CDN.
            total_chars += len(chunk)
            total_cost += compute_heygen_tts_cost(len(chunk), auth_mode=self.auth_mode, model=model)
            if self.after_api_call is not None:
                self.after_api_call(len(chunk))
            audio_url = str(data.get("audio_url") or "").strip()
            mp3_bytes = self._download_audio(audio_url)
            timings = words_from_original_characters(data.get("original_characters"))
            audio_chunks.append(mp3_bytes)
            chunk_timings.append(timings)

        if len(audio_chunks) == 1:
            combined_audio = audio_chunks[0]
            word_timings = chunk_timings[0]
        else:
            combined_audio = _concatenate_audio(audio_chunks)
            word_timings = None
            if all(t is not None for t in chunk_timings):
                merged: list[WordTiming] = []
                offset = 0.0
                for chunk_bytes, timings in zip(audio_chunks, chunk_timings, strict=True):
                    assert timings is not None
                    for wt in timings:
                        merged.append(WordTiming(wt.word, wt.start + offset, wt.end + offset))
                    dur, _ = _measure_duration(chunk_bytes)
                    offset += dur
                word_timings = merged or None

        duration, sample_rate = _measure_duration(combined_audio)
        return TTSResponse(
            audio_bytes=combined_audio,
            duration_seconds=duration,
            sample_rate=sample_rate,
            model=model,
            voice_id=voice_id,
            character_count=total_chars,
            cost_usd=round(total_cost, 4),
            word_timings=word_timings,
        )

    def _release(self, chars: int) -> None:
        if self.release_api_call is not None:
            self.release_api_call(chars)

    def _build_payload(self, text: str, voice_id: str, model: str) -> dict:
        payload: dict = {
            "model": model,
            "voice_id": voice_id,
            "text": text,
            "expressiveness_boost": self.expressiveness_boost,
            "with_timestamps": True,
            "output_format": {
                "encoding": "mp3",
                "sample_rate_hertz": 44100,
                "bitrate_bps": 128000,
            },
        }
        if self.language:
            payload["language"] = self.language
        return payload

    def _synthesize_with_retry(self, text: str, voice_id: str, model: str) -> dict:
        payload = self._build_payload(text, voice_id, model)
        last_error: Exception | None = None

        for attempt in range(self.max_retries):
            try:
                t0 = time.monotonic()
                with self._provider_slots:
                    waited = time.monotonic() - t0
                    with self._stats_lock:
                        self.provider_wait_seconds += waited
                        self.provider_requests += 1
                    data = (
                        self._invoke_cli(payload)
                        if self.auth_mode == "oauth"
                        else self._invoke_http(payload)
                    )
                if not str(data.get("audio_url") or "").strip():
                    raise HeyGenVoiceAPIError(502, "HeyGen Voice response missing audio_url")
                return data
            except HeyGenVoiceAPIError as exc:
                last_error = exc
                if exc.error_code in _NON_RETRYABLE_CODES or exc.status_code in {
                    400,
                    401,
                    402,
                    403,
                    404,
                }:
                    raise
                if attempt + 1 < self.max_retries:
                    wait_s = min(2**attempt * 2, 16)
                    logger.warning(
                        "HeyGen Voice transient error (%s), retrying in %ds (%d/%d)",
                        exc,
                        wait_s,
                        attempt + 1,
                        self.max_retries,
                    )
                    time.sleep(wait_s)
            except (requests.RequestException, subprocess.TimeoutExpired, OSError) as exc:
                last_error = exc
                if attempt + 1 < self.max_retries:
                    wait_s = min(2**attempt * 2, 16)
                    logger.warning(
                        "HeyGen Voice transport error (%s), retrying in %ds (%d/%d)",
                        exc,
                        wait_s,
                        attempt + 1,
                        self.max_retries,
                    )
                    time.sleep(wait_s)

        if isinstance(last_error, HeyGenVoiceAPIError):
            raise last_error
        raise HeyGenVoiceAPIError(
            503,
            f"HeyGen Voice request failed after {self.max_retries} attempts: {last_error}",
        )

    def _invoke_cli(self, payload: dict) -> dict:
        if not Path(self.cli_path).is_file():
            raise HeyGenVoiceAPIError(
                500,
                f"HeyGen CLI not found at {self.cli_path}",
                error_code="invalid_parameter",
            )
        # Strip HEYGEN_API_KEY so the CLI uses the stored OAuth session (web-plan credits).
        env = {k: v for k, v in os.environ.items() if k != "HEYGEN_API_KEY"}
        proc = subprocess.run(
            [self.cli_path, "model", "audio", "tts", "create", "-d", "-"],
            input=json.dumps(payload),
            env=env,
            capture_output=True,
            text=True,
            timeout=self.timeout_seconds,
        )
        raw = (proc.stdout or "").strip() or (proc.stderr or "").strip()
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
        if proc.returncode != 0:
            code, detail = _extract_error(parsed, raw or f"exit {proc.returncode}")
            status = (
                402
                if code == "insufficient_credit"
                else (
                    401
                    if code == "unauthorized"
                    else (
                        429
                        if code == "rate_limit_exceeded"
                        else (400 if code in _NON_RETRYABLE_CODES else 500)
                    )
                )
            )
            raise HeyGenVoiceAPIError(status, detail, error_code=code)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("data"), dict):
            raise HeyGenVoiceAPIError(502, f"Unexpected HeyGen CLI output: {raw[:200]}")
        return parsed["data"]

    def _invoke_http(self, payload: dict) -> dict:
        if not self.api_key:
            raise HeyGenVoiceAPIError(
                401,
                "HeyGen Voice API key mode requires HEYGEN_API_KEY",
                error_code="unauthorized",
            )
        response = requests.post(
            HEYGEN_TTS_URL,
            headers={
                "X-Api-Key": self.api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json=payload,
            timeout=self.timeout_seconds,
        )
        try:
            parsed = response.json()
        except ValueError:
            parsed = None
        if response.status_code != 200:
            code, detail = _extract_error(parsed, response.text[:300])
            raise HeyGenVoiceAPIError(response.status_code, detail, error_code=code)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("data"), dict):
            raise HeyGenVoiceAPIError(502, "Unexpected HeyGen Voice HTTP response")
        return parsed["data"]

    def _download_audio(self, url: str) -> bytes:
        # Retry only the CDN download — never re-bill the paid synthesis call.
        last_error: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                resp = requests.get(url, timeout=self.timeout_seconds)
                resp.raise_for_status()
                audio_bytes = resp.content
                if audio_bytes[:4] == b"RIFF":
                    return _wav_to_mp3(audio_bytes)
                return audio_bytes
            except requests.RequestException as exc:
                last_error = exc
                if attempt + 1 < self.max_retries:
                    time.sleep(min(2**attempt, 8))
        raise HeyGenVoiceAPIError(
            503,
            f"HeyGen Voice audio download failed after {self.max_retries} attempts: {last_error}",
        )
