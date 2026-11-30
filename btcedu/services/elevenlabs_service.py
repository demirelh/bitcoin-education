"""ElevenLabs TTS service abstraction."""

import base64
import logging
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from io import BytesIO
from typing import Protocol

import requests

logger = logging.getLogger(__name__)

# ElevenLabs Starter pricing (per 1000 characters)
ELEVENLABS_COST_PER_1K_CHARS = 0.30


class ElevenLabsAPIError(RuntimeError):
    """Structured ElevenLabs API failure for reliable retry classification."""

    def __init__(self, status_code: int, detail: str, error_code: str | None = None):
        self.status_code = status_code
        self.error_code = error_code
        self.detail = detail
        code_suffix = f" ({error_code})" if error_code else ""
        super().__init__(f"ElevenLabs API error {status_code}{code_suffix}: {detail}")


# Maximum characters per API request
MAX_CHARS_PER_REQUEST = 5000

# A spent monthly plan comes back as HTTP 401 — the same status as a bad key —
# so the body is what tells the two apart. ElevenLabs fills ``code`` and
# ``status`` with ``quota_exceeded``; the message is matched as well for the
# endpoints that only phrase it in prose.
_QUOTA_EXHAUSTED = re.compile(
    r"quota[_\s-]?exceeded|not enough credits|insufficient credits|"
    r"credits remaining",
    re.IGNORECASE,
)


# HTTP 429 comes in two flavours. A plan's concurrency cap
# (``concurrent_limit`` / ``too_many_concurrent_requests``) only says "wait
# until one of your own requests finishes" — it is transient by construction
# when several takes are synthesized in parallel and must never fail a stage.
# Everything else on 429 keeps the old, short retry budget.
_CONCURRENCY_429 = re.compile(r"concurrent_limit|too_many_concurrent_requests", re.IGNORECASE)
CONCURRENCY_429_MAX_RETRIES = 8
CONCURRENCY_429_MAX_WAIT = 30.0


def _is_concurrency_limit(response) -> bool:
    """Whether a 429 response is the plan's concurrent-request cap."""
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 — body is optional on a 429
        body = None
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, dict):
            for key in ("code", "status"):
                value = detail.get(key)
                if isinstance(value, str) and _CONCURRENCY_429.search(value):
                    return True
    text = getattr(response, "text", "")
    return isinstance(text, str) and bool(_CONCURRENCY_429.search(text))


def _is_quota_exhausted(error: ElevenLabsAPIError) -> bool:
    """Whether the account behind the request has no credits left."""
    if str(getattr(error, "error_code", "") or "").lower() == "quota_exceeded":
        return True
    return bool(_QUOTA_EXHAUSTED.search(str(getattr(error, "detail", "") or "")))


# ElevenLabs API base URL
API_BASE = "https://api.elevenlabs.io/v1"


@dataclass
class TTSRequest:
    """Request for text-to-speech synthesis."""

    text: str
    voice_id: str
    model: str = "eleven_multilingual_v2"
    stability: float = 0.5
    similarity_boost: float = 0.75
    style: float = 0.0
    use_speaker_boost: bool = True
    speed: float = 1.0


@dataclass
class WordTiming:
    """When a single spoken word starts and ends inside the take."""

    word: str
    start: float
    end: float


@dataclass
class TTSResponse:
    """Response from text-to-speech synthesis."""

    audio_bytes: bytes
    duration_seconds: float
    sample_rate: int
    model: str
    voice_id: str
    character_count: int
    cost_usd: float
    # Filled from the API's own character alignment. ``None`` means the take
    # was produced without it — subtitles then fall back to spreading the text
    # across the measured duration, which is why nothing downstream may
    # require this.
    word_timings: list[WordTiming] | None = None


class TTSService(Protocol):
    """Protocol for TTS services."""

    def synthesize(self, request: TTSRequest) -> TTSResponse: ...


class ElevenLabsService:
    """ElevenLabs TTS service using REST API."""

    def __init__(
        self,
        api_key: str,
        default_voice_id: str = "",
        default_model: str = "eleven_multilingual_v2",
        before_api_call: Callable[[int, int], None] | None = None,
        after_api_call: Callable[[int], None] | None = None,
        fallback_api_keys: Sequence[str] = (),
        request_timestamps: bool = True,
        max_concurrent_requests: int = 0,
        release_api_call: Callable[[int], None] | None = None,
    ):
        self.api_key = api_key
        self.default_voice_id = default_voice_id
        self.default_model = default_model
        self.before_api_call = before_api_call
        self.after_api_call = after_api_call
        # Ask for the character alignment alongside the audio. It costs no
        # extra credits and is the only exact source of subtitle timing we
        # have, but it must never be a precondition for getting audio.
        self.request_timestamps = request_timestamps
        # Reserve accounts, tried in order and only after the one in use has
        # reported its quota spent.
        self.fallback_api_keys = [
            key.strip()
            for key in fallback_api_keys
            if key and key.strip() and key.strip() != api_key
        ]
        # Called for an attempt that ``before_api_call`` admitted but that was
        # never billed (non-200, network error) so a reservation can be freed.
        self.release_api_call = release_api_call
        # One service instance is shared by all take workers of a stage. The
        # lock guards the account, the reserve list and the endpoint choice;
        # ``_account_generation`` counts switches so that several requests
        # rejected by the *same* spent account move on exactly once.
        self._lock = threading.Lock()
        self._account_generation = 0
        # Caps requests actually in flight at the provider (0 = unlimited,
        # the old serial behaviour). Backoff sleeps happen outside the slot.
        self.max_concurrent_requests = max(0, int(max_concurrent_requests or 0))
        self._slots = (
            threading.BoundedSemaphore(self.max_concurrent_requests)
            if self.max_concurrent_requests
            else None
        )
        # Measurements for the stage's timing log line.
        self.provider_wait_seconds = 0.0
        self.request_count = 0

    def synthesize(self, request: TTSRequest) -> TTSResponse:
        """Synthesize text to speech.

        Chunks text if >5000 chars, calls API per chunk,
        concatenates if multi-chunk, measures duration via pydub.
        """
        voice_id = request.voice_id or self.default_voice_id
        model = request.model or self.default_model

        if not voice_id:
            raise ValueError("No voice_id provided and no default configured")

        voice_settings = {
            "stability": request.stability,
            "similarity_boost": request.similarity_boost,
            "style": request.style,
            "use_speaker_boost": request.use_speaker_boost,
            "speed": request.speed,
        }

        char_count = len(request.text)

        # Chunk if necessary
        if char_count > MAX_CHARS_PER_REQUEST:
            chunks = _chunk_text(request.text, MAX_CHARS_PER_REQUEST)
            logger.info(
                "Text length %d exceeds limit, split into %d chunks",
                char_count,
                len(chunks),
            )
        else:
            chunks = [request.text]

        # Synthesize each chunk
        audio_parts = []
        word_timings: list[WordTiming] | None = []
        sent_chars = 0
        for i, chunk in enumerate(chunks):
            logger.info("Synthesizing chunk %d/%d (%d chars)", i + 1, len(chunks), len(chunk))
            try:
                audio_data, chunk_words = self._call_with_retry(
                    chunk,
                    voice_id,
                    model,
                    voice_settings,
                    sent_chars=sent_chars,
                )
            except Exception as exc:
                incurred = _compute_cost(sent_chars)
                try:
                    exc.cost_usd = max(float(getattr(exc, "cost_usd", 0.0)), incurred)
                except (TypeError, ValueError):
                    exc.cost_usd = incurred
                raise
            if word_timings is not None:
                if chunk_words is None:
                    # One chunk without timings makes the whole take's timeline
                    # unusable: everything after it would be shifted by an
                    # unknown amount. Better no timings than wrong ones.
                    word_timings = None
                else:
                    offset = sum(_measure_duration(part)[0] for part in audio_parts)
                    word_timings.extend(
                        WordTiming(item.word, item.start + offset, item.end + offset)
                        for item in chunk_words
                    )
            audio_parts.append(audio_data)
            sent_chars += len(chunk)

        # Concatenate if multi-chunk
        if len(audio_parts) == 1:
            audio_bytes = audio_parts[0]
        else:
            audio_bytes = _concatenate_audio(audio_parts)

        # Measure duration
        duration_seconds, sample_rate = _measure_duration(audio_bytes)

        # Compute cost
        cost_usd = _compute_cost(char_count)

        logger.info(
            "TTS complete: %d chars, %.1fs, %d Hz, $%.3f",
            char_count,
            duration_seconds,
            sample_rate,
            cost_usd,
        )

        return TTSResponse(
            audio_bytes=audio_bytes,
            duration_seconds=duration_seconds,
            sample_rate=sample_rate,
            model=model,
            voice_id=voice_id,
            character_count=char_count,
            cost_usd=cost_usd,
            word_timings=word_timings or None,
        )

    def _disable_timestamps(self, error: ElevenLabsAPIError) -> bool:
        """Give up on the timestamped endpoint after it refuses the request.

        Only for refusals of the endpoint itself, never for a rate limit or a
        spent quota — those say nothing about whether alignment is available
        and would throw the timings away for the rest of the run over a
        temporary condition.
        """
        if error.status_code not in {400, 403, 404, 405, 422}:
            return False
        if _is_quota_exhausted(error):
            return False
        with self._lock:
            if not self.request_timestamps:
                # Another worker already switched; just resend plainly.
                return True
            self.request_timestamps = False
        logger.warning(
            "ElevenLabs refused the timestamped endpoint (%d: %s); continuing without "
            "word timings — subtitles will be spread across the measured duration instead",
            error.status_code,
            error.detail[:120],
        )
        return True

    def _switch_to_reserve_account(
        self, error: ElevenLabsAPIError, generation: int | None = None
    ) -> bool:
        """Move to the next configured account after a quota rejection.

        Deliberately narrow. Only an exhausted plan justifies spending a
        reserve; a rejected or revoked key must stay a loud failure, because
        silently draining the spare account would hide the misconfiguration
        until there is nothing left to fall back on.

        A rejected request is not billed, so nothing is lost by re-sending the
        same chunk on the new account.

        ``generation`` is the account generation the failed request was sent
        with. When parallel requests are all rejected by the same spent
        account, only the first one to get here spends a reserve; the others
        see that the account has already moved on and simply resend.
        """
        if not _is_quota_exhausted(error):
            return False
        with self._lock:
            if generation is not None and generation != self._account_generation:
                return True
            if not self.fallback_api_keys:
                return False
            self.api_key = self.fallback_api_keys.pop(0)
            self._account_generation += 1
            remaining = len(self.fallback_api_keys)
        logger.warning(
            "ElevenLabs quota exhausted (%s); switching to the next configured "
            "account, %d reserve(s) left after this one",
            error.detail[:120],
            remaining,
        )
        return True

    def _post_in_slot(self, url: str, payload: dict, headers: dict):
        """One HTTP request; the caller holds the concurrency slot, if any.

        The budget hook runs inside the same slot so that reservations never
        outnumber the requests actually in flight.
        """
        started = time.monotonic()
        try:
            return requests.post(url, json=payload, headers=headers, timeout=120)
        finally:
            elapsed = time.monotonic() - started
            with self._lock:
                self.provider_wait_seconds += elapsed
                self.request_count += 1

    def _release(self, chars: int) -> None:
        if self.release_api_call is not None:
            self.release_api_call(chars)

    def _call_with_retry(
        self,
        text: str,
        voice_id: str,
        model: str,
        voice_settings: dict,
        max_retries: int = 3,
        sent_chars: int = 0,
    ) -> tuple[bytes, list[WordTiming] | None]:
        """Call ElevenLabs API with exponential backoff on rate limits.

        Thread-safe: account, endpoint and generation are read under the lock
        for every attempt, so a switch made by another worker is picked up by
        the next request of this one.
        """
        payload = {
            "text": text,
            "model_id": model,
            "voice_settings": voice_settings,
        }
        attempt = 0
        concurrency_retries = 0

        while attempt < max_retries:
            with self._lock:
                api_key = self.api_key
                generation = self._account_generation
                timestamps = self.request_timestamps
            url = f"{API_BASE}/text-to-speech/{voice_id}"
            if timestamps:
                url += "/with-timestamps"
            headers = {
                "xi-api-key": api_key,
                "Content-Type": "application/json",
                "Accept": "application/json" if timestamps else "audio/mpeg",
            }
            admitted = False
            billed = False
            try:
                if self._slots is not None:
                    self._slots.acquire()
                try:
                    if self.before_api_call is not None:
                        self.before_api_call(sent_chars, len(text))
                    admitted = True
                    response = self._post_in_slot(url, payload, headers)
                finally:
                    if self._slots is not None:
                        self._slots.release()

                if response.status_code == 200:
                    # Billed the moment the provider answers 200; settle the
                    # budget before decoding so a decode error cannot hide it.
                    billed = True
                    if self.after_api_call is not None:
                        self.after_api_call(len(text))
                    return _decode_audio_response(response)

                if response.status_code == 429:
                    if (
                        _is_concurrency_limit(response)
                        and concurrency_retries < CONCURRENCY_429_MAX_RETRIES
                    ):
                        # Our own plan's parallel cap: wait for a slot to free
                        # up. Not counted against the ordinary retry budget.
                        wait_time = min(2.0**concurrency_retries, CONCURRENCY_429_MAX_WAIT)
                        concurrency_retries += 1
                        logger.warning(
                            "ElevenLabs concurrency limit (%d/%d), retrying in %.0fs...",
                            concurrency_retries,
                            CONCURRENCY_429_MAX_RETRIES,
                            wait_time,
                        )
                        self._release(len(text))
                        admitted = False
                        time.sleep(wait_time)
                        continue
                    if attempt < max_retries - 1:
                        wait_time = 2**attempt
                        logger.warning(
                            "ElevenLabs rate limit (attempt %d/%d), retrying in %ds...",
                            attempt + 1,
                            max_retries,
                            wait_time,
                        )
                        self._release(len(text))
                        admitted = False
                        time.sleep(wait_time)
                        attempt += 1
                        continue
                    raise ElevenLabsAPIError(
                        429,
                        f"rate limit exceeded after {max_retries} retries",
                        "rate_limit_exceeded",
                    )

                error_detail = response.text[:200]
                error_code = None
                try:
                    body = response.json()
                    detail = body.get("detail") if isinstance(body, dict) else None
                    if isinstance(detail, dict):
                        # ElevenLabs reports quota exhaustion in both
                        # fields; reading only one has already been enough
                        # to misclassify a spent plan as a bad key.
                        error_code = detail.get("code") or detail.get("status")
                except (TypeError, ValueError):
                    pass
                api_error = ElevenLabsAPIError(
                    response.status_code,
                    error_detail,
                    error_code,
                )
                if timestamps and self._disable_timestamps(api_error):
                    # The account or model does not serve the timestamped
                    # endpoint. Subtitles are worth a lot less than the
                    # broadcast, so the same chunk is fetched plainly.
                    self._release(len(text))
                    admitted = False
                    continue
                if self._switch_to_reserve_account(api_error, generation):
                    # Same chunk, fresh account. Not counted as a retry:
                    # the first account will never answer differently.
                    self._release(len(text))
                    admitted = False
                    continue
                raise api_error

            except requests.RequestException as e:
                if admitted and not billed:
                    self._release(len(text))
                    admitted = False
                if attempt < max_retries - 1:
                    wait_time = 2**attempt
                    logger.warning(
                        "ElevenLabs request error (attempt %d/%d): %s, retrying in %ds...",
                        attempt + 1,
                        max_retries,
                        e,
                        wait_time,
                    )
                    time.sleep(wait_time)
                    attempt += 1
                else:
                    raise RuntimeError(
                        f"ElevenLabs request failed after {max_retries} retries: {e}"
                    ) from e
            except BaseException:
                if admitted and not billed:
                    self._release(len(text))
                raise

        raise RuntimeError(f"ElevenLabs call failed after {max_retries} attempts")


def _chunk_text(text: str, limit: int = MAX_CHARS_PER_REQUEST) -> list[str]:
    """Split text at sentence boundaries, never exceeding limit per chunk."""
    if len(text) <= limit:
        return [text]

    chunks = []
    remaining = text

    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break

        # Find the best split point within the limit
        split_pos = limit
        # Try sentence-ending punctuation
        for sep in [". ", "! ", "? "]:
            pos = remaining.rfind(sep, 0, limit)
            if pos != -1:
                split_pos = pos + len(sep)
                break
        else:
            # Fallback: split at last space
            pos = remaining.rfind(" ", 0, limit)
            if pos != -1:
                split_pos = pos + 1

        chunks.append(remaining[:split_pos])
        remaining = remaining[split_pos:]

    return chunks


def _concatenate_audio(chunks: list[bytes]) -> bytes:
    """Join multiple MP3 audio chunks using pydub."""
    from pydub import AudioSegment

    combined = AudioSegment.empty()
    for chunk_bytes in chunks:
        segment = AudioSegment.from_mp3(BytesIO(chunk_bytes))
        combined += segment

    buffer = BytesIO()
    combined.export(buffer, format="mp3")
    return buffer.getvalue()


def _measure_duration(audio_bytes: bytes) -> tuple[float, int]:
    """Measure duration and sample rate of MP3 audio bytes."""
    from pydub import AudioSegment

    segment = AudioSegment.from_mp3(BytesIO(audio_bytes))
    duration_seconds = len(segment) / 1000.0
    sample_rate = segment.frame_rate
    return duration_seconds, sample_rate


def _compute_cost(char_count: int) -> float:
    """Compute cost based on character count (ElevenLabs Starter pricing)."""
    return char_count / 1000 * ELEVENLABS_COST_PER_1K_CHARS


def _words_from_alignment(alignment: object) -> list[WordTiming] | None:
    """Turn the API's per-character alignment into per-word timings.

    Characters are what the API reports and words are what a subtitle line is
    made of, so the collapse happens here rather than being repeated by every
    caller. A word runs from the start of its first character to the end of its
    last; whitespace only separates.

    Anything malformed yields ``None`` rather than an exception: a broadcast
    must not fail over its subtitles.
    """
    if not isinstance(alignment, dict):
        return None
    characters = alignment.get("characters")
    starts = alignment.get("character_start_times_seconds")
    ends = alignment.get("character_end_times_seconds")
    if not isinstance(characters, list) or not isinstance(starts, list):
        return None
    if not isinstance(ends, list) or not (len(characters) == len(starts) == len(ends)):
        return None

    words: list[WordTiming] = []
    letters: list[str] = []
    start: float | None = None
    end: float | None = None
    for character, char_start, char_end in zip(characters, starts, ends, strict=True):
        if not isinstance(character, str):
            return None
        if character.isspace():
            if letters and start is not None and end is not None:
                words.append(WordTiming("".join(letters), start, end))
            letters, start, end = [], None, None
            continue
        try:
            char_start = float(char_start)
            char_end = float(char_end)
        except (TypeError, ValueError):
            return None
        letters.append(character)
        start = char_start if start is None else start
        end = char_end if end is None else max(end, char_end)
    if letters and start is not None and end is not None:
        words.append(WordTiming("".join(letters), start, end))
    return words or None


def _decode_audio_response(response) -> tuple[bytes, list[WordTiming] | None]:
    """Read audio, and the alignment if the endpoint returned one.

    The timestamped endpoint answers with JSON carrying base64 audio; the plain
    one answers with the MP3 itself. Deciding by what actually came back rather
    than by what was asked for means a body in the unexpected shape still
    yields audio.
    """
    try:
        body = response.json()
    except (AttributeError, TypeError, ValueError):
        body = None
    if not isinstance(body, dict) or "audio_base64" not in body:
        return response.content, None
    audio = base64.b64decode(body["audio_base64"])
    alignment = body.get("alignment") or body.get("normalized_alignment")
    return audio, _words_from_alignment(alignment)
