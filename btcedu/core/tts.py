"""TTS generation: Create per-chapter MP3 audio from chapter narration text."""

import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy.orm import Session

from btcedu.config import Settings
from btcedu.core import loudness
from btcedu.models.chapter_schema import ChapterDocument
from btcedu.models.content_artifact import ContentArtifact
from btcedu.models.episode import Episode, EpisodeStatus, PipelineRun, RunStatus
from btcedu.models.media_asset import MediaAsset, MediaAssetType

logger = logging.getLogger(__name__)

_TTS_MAX_REQUEST_CHARS = 750


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _positive_int(value, default: int) -> int:
    """A count from profile/settings; anything odd falls back to *default*."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number >= 1 else default


class _TakeCancelled(Exception):
    """A take that was not started (or not continued) because another failed."""


class _TakeRunner:
    """Runs TTS takes inline (1 worker) or on a bounded thread pool.

    A *take job* is one 750-character part with its full quality-retry chain
    (synthesis, loudness, noise floor, run-off and stutter checks). Jobs never
    touch the database; everything that does stays on the calling thread.

    After the first real failure no further job starts and no further provider
    call is admitted (see :meth:`check`); jobs already running may finish.
    """

    def __init__(self, workers: int = 1):
        self.workers = max(1, int(workers))
        self._abort = threading.Event()
        self._lock = threading.Lock()
        self.first_error: BaseException | None = None
        self.jobs = 0
        self._pool = (
            ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="tts-take")
            if self.workers > 1
            else None
        )

    @property
    def inline(self) -> bool:
        return self._pool is None

    @property
    def aborted(self) -> bool:
        return self._abort.is_set()

    def fail(self, error: BaseException) -> None:
        """Record the first real failure and stop starting new work."""
        if isinstance(error, _TakeCancelled):
            return
        with self._lock:
            if self.first_error is None:
                self.first_error = error
        self._abort.set()

    def check(self) -> None:
        """Raise if the stage is aborting — called before every provider call."""
        if self._abort.is_set():
            raise _TakeCancelled("TTS stage aborted after an earlier failure")

    def submit(self, fn: Callable, *args, **kwargs) -> Future:
        def job():
            self.check()
            try:
                return fn(*args, **kwargs)
            except BaseException as exc:
                self.fail(exc)
                raise

        with self._lock:
            self.jobs += 1
        if self._pool is not None:
            return self._pool.submit(job)
        future: Future = Future()
        try:
            future.set_result(job())
        except BaseException as exc:  # noqa: BLE001 - delivered via result()
            future.set_exception(exc)
        return future

    def shutdown(self) -> None:
        """Drop queued jobs, let running ones finish, release the threads."""
        if self._pool is not None:
            self._pool.shutdown(wait=True, cancel_futures=True)


class _TTSBudget:
    """Thread-safe hard budget for provider calls of one TTS stage.

    The expected cost of a request is *reserved* before it is sent and
    *settled* once it is billed (HTTP 200) or *released* when it is not, so
    parallel requests can never jointly overshoot ``tts.max_cost_usd`` or the
    episode cap — the check counts everything already in flight.
    """

    def __init__(
        self,
        tts_budget: float,
        episode_limit: float,
        prior_episode_cost: Callable[[], float],
        runner: "_TakeRunner | None" = None,
        cost_fn: Callable[[int], float] | None = None,
    ):
        self.tts_budget = tts_budget
        self.episode_limit = episode_limit
        self._prior_episode_cost = prior_episode_cost
        self.runner = runner
        self._cost_fn = cost_fn
        self._lock = threading.Lock()
        self.spent = 0.0
        self.reserved = 0.0

    def _cost(self, chars: int) -> float:
        if self._cost_fn is not None:
            return self._cost_fn(chars)
        from btcedu.services.elevenlabs_service import _compute_cost

        return _compute_cost(chars)

    def committed(self) -> float:
        with self._lock:
            return self.spent + self.reserved

    def reserve(self, sent_chars: int, chunk_chars: int) -> None:
        from btcedu.services.errors import ErrorCategory, PipelineError

        del sent_chars
        if self.runner is not None:
            self.runner.check()
        episode_total_cost = self._prior_episode_cost()
        next_cost = self._cost(chunk_chars)
        with self._lock:
            projected_tts = self.spent + self.reserved + next_cost
            if projected_tts > self.tts_budget:
                error = PipelineError(
                    f"TTS credit budget exceeded before API call: "
                    f"${projected_tts:.4f} > ${self.tts_budget:.4f}",
                    ErrorCategory.PERMANENT_COST_LIMIT,
                )
                error.cost_usd = self.spent
                raise error
            projected_episode = episode_total_cost + projected_tts
            if projected_episode > self.episode_limit:
                error = PipelineError(
                    f"Episode cost limit exceeded before TTS API call: "
                    f"${projected_episode:.4f} > ${self.episode_limit:.4f}",
                    ErrorCategory.PERMANENT_COST_LIMIT,
                )
                error.cost_usd = self.spent
                raise error
            self.reserved += next_cost

    def settle(self, billed_chars: int) -> None:
        cost = self._cost(billed_chars)
        with self._lock:
            self.reserved = max(0.0, self.reserved - cost)
            self.spent += cost

    def release(self, chars: int) -> None:
        cost = self._cost(chars)
        with self._lock:
            self.reserved = max(0.0, self.reserved - cost)


@dataclass
class AudioEntry:
    """Metadata for a single generated or placeholder audio file."""

    chapter_id: str
    chapter_title: str
    text_length: int
    text_hash: str
    duration_seconds: float
    file_path: str  # Relative path from episode outputs dir
    sample_rate: int
    model: str
    voice_id: str
    mime_type: str
    size_bytes: int
    cost_usd: float
    metadata: dict


@dataclass
class TTSResult:
    """Summary of TTS generation operation for one episode."""

    episode_id: str
    tts_path: Path
    manifest_path: Path
    provenance_path: Path
    segment_count: int = 0
    total_duration_seconds: float = 0.0
    total_characters: int = 0
    cost_usd: float = 0.0
    skipped: bool = False


def generate_tts(
    session: Session,
    episode_id: str,
    settings: Settings,
    force: bool = False,
    chapter_id: str | None = None,
) -> TTSResult:
    """Generate TTS audio for all chapters (or a specific chapter) in an episode.

    Args:
        session: SQLAlchemy database session
        episode_id: Episode identifier
        settings: Application configuration
        force: If True, regenerate all audio even if current
        chapter_id: If provided, only regenerate this specific chapter

    Returns:
        TTSResult with paths, counts, duration, cost, and skip status

    Raises:
        ValueError: If episode/chapter not found or chapters.json invalid
        RuntimeError: If TTS API fails
    """
    episode = session.query(Episode).filter(Episode.episode_id == episode_id).first()
    if not episode:
        raise ValueError(f"Episode not found: {episode_id}")

    if episode.source == "editorial_revision":
        from btcedu.core.editorial.production import require_production

        require_production(session, episode, settings)

    # V2 pipeline only
    if episode.pipeline_version != 2:
        raise ValueError(
            f"Episode {episode_id} is v1 pipeline (pipeline_version={episode.pipeline_version}). "
            "TTS is only supported for v2 pipeline."
        )

    # Check episode status (allow IMAGES_GENERATED or TTS_DONE for idempotency)
    if episode.status not in (EpisodeStatus.IMAGES_GENERATED, EpisodeStatus.TTS_DONE) and not force:
        raise ValueError(
            f"Episode {episode_id} is in status '{episode.status.value}', "
            "expected 'images_generated' or 'tts_done'. Use --force to override."
        )

    # Resolve paths
    chapters_path = Path(settings.outputs_dir) / episode_id / "chapters.json"
    if not chapters_path.exists():
        raise FileNotFoundError(
            f"Chapters file not found for episode {episode_id}: {chapters_path}"
        )

    tts_dir = Path(settings.outputs_dir) / episode_id / "tts"
    manifest_path = tts_dir / "manifest.json"
    provenance_path = Path(settings.outputs_dir) / episode_id / "provenance" / "tts_provenance.json"

    # Load chapters
    chapters_doc = _load_chapters(chapters_path)

    # Resolve profile-only voice/model/params + pronunciation lexicon up front so
    # the idempotency hash reflects them: a voice, model, voice-param or lexicon
    # change now forces regeneration (previously only narration text was hashed).
    tts_config = _resolve_tts_config(episode, settings)
    voice_sig = _voice_config_signature(tts_config)
    lexicon = tts_config["pronunciation_lexicon"]
    normalize = tts_config["speech_normalization"]
    chapters_hash = _compute_tts_content_hash(chapters_doc, lexicon, voice_sig, normalize)

    # Idempotency check
    if not force and chapter_id is None:
        if _is_tts_current(
            manifest_path,
            provenance_path,
            chapters_hash,
            {chapter.chapter_id for chapter in chapters_doc.chapters},
        ):
            logger.info("TTS is current for %s (use --force to regenerate)", episode_id)
            # Still advance episode status so pipeline can proceed
            if episode.status == EpisodeStatus.IMAGES_GENERATED:
                episode.status = EpisodeStatus.TTS_DONE
                session.commit()
            return TTSResult(
                episode_id=episode_id,
                tts_path=tts_dir,
                manifest_path=manifest_path,
                provenance_path=provenance_path,
                skipped=True,
            )

    # Create PipelineRun record
    pipeline_run = PipelineRun(
        episode_id=episode.id,
        stage="tts",
        status=RunStatus.RUNNING.value,
        started_at=_utcnow(),
    )
    session.add(pipeline_run)
    session.commit()

    stage_started = time.monotonic()
    runner: _TakeRunner | None = None
    remote_stutter = None
    remote_stutter_token = None
    budget: _TTSBudget | None = None
    tts_service = None
    max_concurrent = 0
    total_cost = 0.0
    try:
        # Voice/model/params + lexicon were resolved above (profile-only).
        _voice_id = tts_config["voice_id"]
        _model = tts_config["model"]
        _stability = tts_config["stability"]
        _style = tts_config["style"]
        _speed = tts_config["speed"]
        _role_voices = tts_config.get("voices") or {}
        _adaptive_retries = bool(tts_config["adaptive_retries"])
        _default_retry_limit = _adaptive_retry_limit(
            settings,
            _voice_id,
            tts_config["noise_retries"],
            enabled=_adaptive_retries,
        )
        for voice in _role_voices.values():
            voice["effective_noise_retries"] = _adaptive_retry_limit(
                settings,
                str(voice.get("voice_id") or _voice_id),
                int(voice.get("noise_retries", tts_config["noise_retries"])),
                enabled=_adaptive_retries,
            )
        tts_budget = min(
            float(tts_config["max_cost_usd"]),
            float(settings.max_episode_cost_usd),
        )
        total_cost = 0.0

        # Parallel takes (M4). Quality statistics above are computed once, at
        # stage start, from earlier manifests — never updated mid-run — so the
        # retry limit a part gets cannot depend on which parts finished first.
        parallel_takes = 1 if settings.dry_run else int(tts_config.get("parallel_takes", 1))
        max_concurrent = int(tts_config.get("max_concurrent_requests", 2))
        runner = _TakeRunner(parallel_takes)
        if tts_config.get("stutter_check_where") == "github" and not settings.dry_run:
            from btcedu.core.remote_stutter import RemoteStutterChecker

            workers = runner.workers
            remote_stutter = RemoteStutterChecker(
                settings,
                episode_id,
                local_model=lambda: _local_stutter_model(settings, workers),
            )
            remote_stutter_token = _REMOTE_STUTTER.set(remote_stutter)
        if runner.inline:
            # Serial: exactly the old behaviour, the episode cost is re-read
            # from the database before every provider call.
            def _prior_episode_cost() -> float:
                return _get_episode_total_cost(session, episode_id)

        else:
            # Parallel: workers must never touch the session, so the cost of
            # the earlier stages is read once here. This stage's own spend is
            # tracked (and reserved ahead of each call) by the budget itself.
            _prior_snapshot = _get_episode_total_cost(session, episode_id)

            def _prior_episode_cost() -> float:
                return _prior_snapshot

        _provider = tts_config["provider"]
        if _provider == "heygen_voice":
            from btcedu.services.heygen_voice_service import (
                HeyGenVoiceService,
                compute_heygen_tts_cost,
            )

            _auth_mode = tts_config["auth_mode"]
            budget = _TTSBudget(
                tts_budget,
                float(settings.max_episode_cost_usd),
                _prior_episode_cost,
                runner,
                cost_fn=lambda chars: compute_heygen_tts_cost(
                    chars, auth_mode=_auth_mode, model=_model
                ),
            )
            tts_service = HeyGenVoiceService(
                auth_mode=_auth_mode,
                api_key=getattr(settings, "heygen_api_key", ""),
                cli_path=getattr(settings, "heygen_cli_path", "~/.local/bin/heygen"),
                default_voice_id=_voice_id,
                default_model=_model,
                language=tts_config["language"],
                expressiveness_boost=tts_config["expressiveness_boost"],
                max_request_chars=tts_config["max_request_chars"],
                before_api_call=budget.reserve,
                after_api_call=budget.settle,
                release_api_call=budget.release,
                max_concurrent_requests=max_concurrent,
            )
        else:
            budget = _TTSBudget(
                tts_budget,
                float(settings.max_episode_cost_usd),
                _prior_episode_cost,
                runner,
            )
            # Create TTS service (profile model is honoured, not the global default)
            from btcedu.services.elevenlabs_service import ElevenLabsService

            # Reserve accounts, if any are configured. Read defensively: only a
            # real settings object exposes the resolved list.
            _configured_keys = getattr(settings, "elevenlabs_api_keys", None)
            _reserve_keys = (
                list(_configured_keys)[1:] if isinstance(_configured_keys, list) else []
            )

            tts_service = ElevenLabsService(
                api_key=settings.elevenlabs_api_key,
                default_voice_id=_voice_id,
                default_model=_model,
                before_api_call=budget.reserve,
                after_api_call=budget.settle,
                release_api_call=budget.release,
                fallback_api_keys=_reserve_keys,
                max_concurrent_requests=max_concurrent,
            )

        # Opening and closing are spoken chapters, not decorative render cards.
        # Keep every story type in the normal TTS path.
        chapters_to_process = chapters_doc.chapters
        if chapter_id:
            chapters_to_process = [c for c in chapters_doc.chapters if c.chapter_id == chapter_id]
            if not chapters_to_process:
                raise ValueError(f"Chapter {chapter_id} not found in chapters.json")

        # Load existing manifest for partial recovery
        existing_entries: dict[str, dict] = {}
        if manifest_path.exists():
            try:
                existing_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                existing_entries = {
                    entry["chapter_id"]: entry for entry in existing_manifest.get("segments", [])
                }
            except (json.JSONDecodeError, KeyError):
                logger.warning("Could not load existing manifest, will regenerate all")

        # Process each chapter
        audio_entries: list[AudioEntry] = []
        total_duration = 0.0
        total_characters = 0

        tts_dir.mkdir(parents=True, exist_ok=True)

        pending_chapters: list[Callable[[], AudioEntry]] = []

        def _book_chapter(entry: AudioEntry) -> float:
            nonlocal total_duration, total_characters
            audio_entries.append(entry)
            total_duration += entry.duration_seconds
            total_characters += entry.text_length
            _create_media_asset_record(session, episode_id, entry)
            return entry.cost_usd

        if chapter_id:
            for chapter in chapters_doc.chapters:
                if chapter.chapter_id == chapter_id:
                    continue
                existing = existing_entries.get(chapter.chapter_id)
                if not existing:
                    raise ValueError(
                        f"Cannot regenerate only {chapter_id}: manifest entry for "
                        f"{chapter.chapter_id} is missing; run the full TTS stage"
                    )
                mp3_path = Path(settings.outputs_dir) / episode_id / existing.get("file_path", "")
                if not mp3_path.exists():
                    raise ValueError(
                        f"Cannot regenerate only {chapter_id}: audio for "
                        f"{chapter.chapter_id} is missing; run the full TTS stage"
                    )
                synthesis_text = _synthesis_text(chapter.narration.text, lexicon, normalize)
                expected_hash = _chapter_tts_hash(
                    chapter.chapter_id,
                    chapter.narration.text,
                    synthesis_text,
                    voice_sig,
                )
                if existing.get("text_hash") != expected_hash:
                    raise ValueError(
                        f"Cannot regenerate only {chapter_id}: audio for "
                        f"{chapter.chapter_id} is stale; run the full TTS stage"
                    )
                entry = AudioEntry(
                    chapter_id=existing["chapter_id"],
                    chapter_title=existing.get("chapter_title", chapter.title),
                    text_length=existing.get("text_length", len(chapter.narration.text)),
                    text_hash=expected_hash,
                    duration_seconds=existing.get("duration_seconds", 0.0),
                    file_path=existing["file_path"],
                    sample_rate=existing.get("sample_rate", 44100),
                    model=existing.get("model", _model),
                    voice_id=existing.get("voice_id", _voice_id),
                    mime_type="audio/mpeg",
                    size_bytes=existing.get("size_bytes", 0),
                    cost_usd=0.0,
                    metadata=existing.get("metadata", {}),
                )
                audio_entries.append(entry)
                total_duration += entry.duration_seconds
                total_characters += entry.text_length

        for chapter in chapters_to_process:
            narration_text = chapter.narration.text
            synthesis_text = _synthesis_text(narration_text, lexicon, normalize)
            # Per-chapter idempotency hash: chapter_id + original text + synthesis
            # text + voice + model + voice params + lexicon. A change to any of
            # these regenerates just that chapter (chapter-level retry/recovery).
            segments = _speaker_segments(chapter) if _role_voices else []
            text_hash = _chapter_tts_hash(
                chapter.chapter_id,
                narration_text,
                synthesis_text,
                voice_sig,
                [s["role"] for s in segments],
            )

            # Partial recovery: skip chapters whose text+synthesis+voice are
            # unchanged and whose MP3 still exists; regenerate missing/changed.
            if not force and chapter.chapter_id in existing_entries:
                existing = existing_entries[chapter.chapter_id]
                mp3_path = Path(settings.outputs_dir) / episode_id / existing.get("file_path", "")
                if existing.get("text_hash") == text_hash and mp3_path.exists():
                    logger.info("Skipping unchanged chapter %s", chapter.chapter_id)
                    entry = AudioEntry(
                        chapter_id=existing["chapter_id"],
                        chapter_title=existing.get("chapter_title", chapter.title),
                        text_length=existing.get("text_length", len(narration_text)),
                        text_hash=text_hash,
                        duration_seconds=existing.get("duration_seconds", 0.0),
                        file_path=existing["file_path"],
                        sample_rate=existing.get("sample_rate", 44100),
                        model=existing.get("model", _model),
                        voice_id=existing.get("voice_id", _voice_id),
                        mime_type="audio/mpeg",
                        size_bytes=existing.get("size_bytes", 0),
                        cost_usd=0.0,  # No cost for skipped
                        metadata=existing.get("metadata", {}),
                    )
                    audio_entries.append(entry)
                    total_duration += entry.duration_seconds
                    total_characters += entry.text_length
                    continue

            # Cost guard — checked BEFORE every synthesis API call.
            if runner.inline:
                episode_total_cost = _get_episode_total_cost(session, episode_id)
                stage_cost = total_cost
            else:
                # Pre-check only; the hard guard is the per-call reservation.
                episode_total_cost = _prior_episode_cost()
                stage_cost = budget.committed()
            if episode_total_cost + stage_cost >= settings.max_episode_cost_usd:
                from btcedu.services.errors import ErrorCategory, PipelineError

                raise PipelineError(
                    f"Episode cost limit reached before TTS generation: "
                    f"${episode_total_cost + stage_cost:.4f} >= "
                    f"${settings.max_episode_cost_usd:.4f}",
                    ErrorCategory.PERMANENT_COST_LIMIT,
                )

            # Generate audio (profile voice/model/params; synthesis text carries
            # any pronunciation-lexicon substitutions, display narration does not)
            if segments:
                finish_chapter = _start_multi_voice_audio(
                    chapter,
                    segments,
                    tts_service,
                    tts_dir,
                    settings,
                    role_voices=_role_voices,
                    fallback={
                        "voice_id": _voice_id,
                        "model": _model,
                        "stability": _stability,
                        "similarity_boost": tts_config["similarity_boost"],
                        "style": _style,
                        "speed": _speed,
                        "use_speaker_boost": tts_config["use_speaker_boost"],
                        "noise_retries": tts_config["noise_retries"],
                        "effective_noise_retries": _default_retry_limit,
                        "noise_floor_max_db": tts_config["noise_floor_max_db"],
                        "voice_id_configured": bool(_voice_id),
                    },
                    lexicon=lexicon,
                    text_hash=text_hash,
                    normalize=normalize,
                    runner=runner,
                )
            else:
                finish_chapter = _start_single_audio(
                    chapter,
                    tts_service,
                    tts_dir,
                    settings,
                    voice_id=_voice_id,
                    model=_model,
                    stability=_stability,
                    similarity_boost=tts_config["similarity_boost"],
                    style=_style,
                    speed=_speed,
                    use_speaker_boost=tts_config["use_speaker_boost"],
                    synthesis_text=synthesis_text,
                    text_hash=text_hash,
                    max_attempts=_default_retry_limit,
                    noise_floor_max_db=tts_config["noise_floor_max_db"],
                    runner=runner,
                )
            pending_chapters.append(finish_chapter)
            if runner.inline:
                # Serial: the chapter is already synthesized; book it now so
                # the next chapter's cost guard sees it, exactly as before.
                total_cost += _book_chapter(pending_chapters.pop(0)())

        # Parallel: every take is queued; assemble the chapters strictly in
        # chapter order on this thread (DB writes stay here).
        while pending_chapters:
            total_cost += _book_chapter(pending_chapters.pop(0)())

        order_by_id = {chapter.chapter_id: chapter.order for chapter in chapters_doc.chapters}
        audio_entries.sort(key=lambda entry: order_by_id.get(entry.chapter_id, 10**9))
        quality_by_voice = _quality_summary(audio_entries)

        # Write manifest
        manifest_data = {
            "episode_id": episode_id,
            "schema_version": "1.0",
            "voice_id": _voice_id,
            "model": _model,
            "voice_config": voice_sig,
            "pronunciation_lexicon": lexicon,
            "generated_at": _utcnow().isoformat(),
            "total_duration_seconds": total_duration,
            "total_characters": total_characters,
            "total_cost_usd": total_cost,
            "provider_spend_usd": round(budget.spent, 4),
            "tts_budget_usd": tts_budget,
            "quality_by_voice": quality_by_voice,
            "segments": [asdict(entry) for entry in audio_entries],
        }
        manifest_path.write_text(
            json.dumps(manifest_data, indent=2, ensure_ascii=False), encoding="utf-8"
        )

        # Write provenance
        provenance_data = {
            "stage": "tts",
            "episode_id": episode_id,
            "timestamp": _utcnow().isoformat(),
            "model": _provider,
            "tts_model": _model,
            "voice_id": _voice_id,
            "voice_config": voice_sig,
            "pronunciation_lexicon_size": len(lexicon),
            "input_files": [str(chapters_path)],
            "input_content_hash": chapters_hash,
            "output_files": [str(manifest_path)]
            + [str(tts_dir / f"{entry.chapter_id}.mp3") for entry in audio_entries],
            "segment_count": len(audio_entries),
            "total_duration_seconds": total_duration,
            "total_characters": total_characters,
            "cost_usd": total_cost,
            "provider_spend_usd": round(budget.spent, 4),
            "tts_budget_usd": tts_budget,
        }
        provenance_path.parent.mkdir(parents=True, exist_ok=True)
        provenance_path.write_text(
            json.dumps(provenance_data, indent=2, ensure_ascii=False), encoding="utf-8"
        )

        # Create ContentArtifact record
        artifact = ContentArtifact(
            episode_id=episode_id,
            artifact_type="tts_audio",
            file_path=str(manifest_path.relative_to(Path(settings.outputs_dir) / episode_id)),
            prompt_hash=chapters_hash,
            model=_provider,
            created_at=_utcnow(),
        )
        session.add(artifact)

        # This stage is now current: clear any stale marker from cascade
        # invalidation so a single stale flag doesn't force endless regeneration.
        _stale_marker = manifest_path.with_suffix(".json.stale")
        if _stale_marker.exists():
            try:
                _stale_marker.unlink()
            except OSError as _e:  # pragma: no cover - defensive
                logger.warning("Could not remove TTS stale marker %s: %s", _stale_marker, _e)

        # Mark downstream stages stale (RENDER only — TTS never affects images)
        _mark_downstream_stale(episode_id, Path(settings.outputs_dir))

        # Update episode status
        episode.status = EpisodeStatus.TTS_DONE
        episode.error_message = None
        session.commit()

        # Update PipelineRun
        pipeline_run.status = RunStatus.SUCCESS.value
        pipeline_run.completed_at = _utcnow()
        pipeline_run.estimated_cost_usd = total_cost
        session.commit()

        logger.info(
            "TTS generation complete for %s: %d segments, %.1fs total, $%.3f",
            episode_id,
            len(audio_entries),
            total_duration,
            total_cost,
        )
        _log_stage_timing(episode_id, stage_started, runner, tts_service, max_concurrent)

        return TTSResult(
            episode_id=episode_id,
            tts_path=tts_dir,
            manifest_path=manifest_path,
            provenance_path=provenance_path,
            segment_count=len(audio_entries),
            total_duration_seconds=total_duration,
            total_characters=total_characters,
            cost_usd=total_cost,
            skipped=False,
        )

    except Exception as e:
        from btcedu.services.errors import ErrorCategory, PipelineError

        if runner is not None:
            # Stop admitting work and let in-flight takes run out. Finished
            # takes stay on disk; like a serial failure, nothing past the
            # failing chapter is booked and the manifest is not rewritten.
            runner.fail(e)
            runner.shutdown()
            if isinstance(e, _TakeCancelled) and runner.first_error is not None:
                e = runner.first_error
            _log_stage_timing(episode_id, stage_started, runner, tts_service, max_concurrent)
        _sweep_work_files(tts_dir)

        pipeline_run.status = RunStatus.FAILED.value
        pipeline_run.completed_at = _utcnow()
        pipeline_run.error_message = str(e)
        pipeline_run.estimated_cost_usd = max(
            total_cost,
            budget.spent if budget is not None else 0.0,
            float(getattr(e, "cost_usd", 0.0)),
        )
        if isinstance(e, PipelineError) and e.category == ErrorCategory.PERMANENT_COST_LIMIT:
            episode.status = EpisodeStatus.COST_LIMIT
        episode.error_message = str(e)
        session.commit()
        logger.error("TTS generation failed for %s: %s", episode_id, e)
        if e is sys.exc_info()[1]:
            raise
        raise e
    except BaseException as e:
        # Ctrl-C / SystemExit: stop admitting paid calls before waiting for
        # the takes still running, exactly as for an ordinary failure.
        if runner is not None:
            runner.fail(e)
        raise
    finally:
        if runner is not None:
            runner.shutdown()
        if remote_stutter is not None:
            _REMOTE_STUTTER.reset(remote_stutter_token)
            remote_stutter.close()


def _log_stage_timing(episode_id, started, runner, tts_service, max_concurrent) -> None:
    """One line per run to measure what parallel takes buy in production."""
    wait = getattr(tts_service, "provider_wait_seconds", 0.0)
    requests_sent = getattr(tts_service, "request_count", 0)
    logger.info(
        "TTS timing for %s: %.1fs wall, %d take jobs, parallel_takes=%d, "
        "provider_concurrency=%d, %d provider requests, provider wait %.1fs",
        episode_id,
        time.monotonic() - started,
        runner.jobs if runner is not None else 0,
        runner.workers if runner is not None else 1,
        max_concurrent,
        requests_sent if isinstance(requests_sent, int) else 0,
        wait if isinstance(wait, (int, float)) else 0.0,
    )


def _sweep_work_files(tts_dir: Path) -> None:
    """Remove hidden take/chunk/join scratch files left by an aborted run."""
    for directory in (tts_dir, tts_dir / "parts"):
        if not directory.is_dir():
            continue
        for path in directory.glob(".*.mp3"):
            if any(tag in path.name for tag in (".take.", ".chunk-", ".partial.")):
                try:
                    path.unlink()
                except OSError:  # pragma: no cover - best effort
                    logger.debug("Could not remove TTS scratch file %s", path)


def _load_chapters(chapters_path: Path) -> ChapterDocument:
    """Load and validate chapter JSON."""
    try:
        chapters_data = json.loads(chapters_path.read_text(encoding="utf-8"))
        return ChapterDocument(**chapters_data)
    except (json.JSONDecodeError, ValidationError) as e:
        raise ValueError(f"Invalid chapters.json at {chapters_path}: {e}") from e


def _compute_narration_hash(text: str) -> str:
    """Compute SHA-256 hash of a single narration text."""
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _compute_chapters_narration_hash(chapters_doc: ChapterDocument) -> str:
    """Compute SHA-256 hash of all chapter narration texts (not visual fields)."""
    relevant_data = [
        {"chapter_id": ch.chapter_id, "narration_text": ch.narration.text}
        for ch in chapters_doc.chapters
    ]
    content_str = json.dumps(relevant_data, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(content_str.encode("utf-8")).hexdigest()


def _resolve_tts_config(episode, settings: Settings) -> dict:
    """Resolve the profile-only TTS voice/model/params + pronunciation lexicon.

    Every synthesis parameter comes from the profile's ``stage_config.tts`` and
    falls back to ``settings``. The profile ``model`` is honoured (previously the
    global default was used). ``pronunciation_lexicon`` is an optional mapping of
    display text -> spoken substitution applied only to the synthesis text.
    """
    cfg: dict = {}
    try:
        from btcedu.profiles import get_registry as _get_profile_registry

        name = getattr(episode, "content_profile", "bitcoin_podcast") or "bitcoin_podcast"
        profile = _get_profile_registry(settings).get(name)
        cfg = (profile.stage_config.get("tts", {}) if profile else {}) or {}
    except Exception:  # noqa: BLE001 - fall back to settings defaults
        cfg = {}

    lexicon = cfg.get("pronunciation_lexicon") or {}
    if not isinstance(lexicon, dict):
        lexicon = {}
    provider = str(cfg.get("provider") or "elevenlabs").strip().lower()
    if provider not in {"elevenlabs", "heygen_voice"}:
        raise ValueError(f"Unsupported TTS provider: {provider!r}")
    default_max_chars = 3000 if provider == "heygen_voice" else _TTS_MAX_REQUEST_CHARS
    return {
        "provider": provider,
        "auth_mode": str(cfg.get("auth_mode") or "oauth").strip().lower(),
        "language": str(cfg.get("language") or "").strip().lower(),
        "expressiveness_boost": float(cfg.get("expressiveness_boost", 0.0)),
        "max_request_chars": _positive_int(
            cfg.get("max_request_chars", default_max_chars), default_max_chars
        ),
        "voice_id": cfg.get("voice_id") or settings.elevenlabs_voice_id,
        "model": cfg.get("model") or settings.elevenlabs_model,
        "stability": cfg.get("stability", settings.elevenlabs_stability),
        "similarity_boost": cfg.get("similarity_boost", settings.elevenlabs_similarity_boost),
        "style": cfg.get("style", settings.elevenlabs_style),
        "speed": cfg.get("speed", settings.elevenlabs_speed),
        "use_speaker_boost": cfg.get("use_speaker_boost", settings.elevenlabs_use_speaker_boost),
        "pronunciation_lexicon": {str(k): str(v) for k, v in lexicon.items()},
        "speech_normalization": bool(cfg.get("speech_normalization", True)),
        "noise_retries": int(cfg.get("noise_retries", _NOISE_MAX_TAKES)),
        "noise_floor_max_db": float(cfg.get("noise_floor_max_db", _NOISE_FLOOR_WARN_DB)),
        "adaptive_retries": bool(cfg.get("adaptive_retries", True)),
        "max_cost_usd": float(cfg.get("max_cost_usd", settings.max_episode_cost_usd)),
        # Throughput only — deliberately not part of the voice signature, so
        # changing them never invalidates audio that already exists.
        "parallel_takes": _resolve_parallel_takes(cfg, settings),
        "stutter_check_where": (
            str(getattr(settings, "tts_stutter_check_where", "") or "").strip().lower()
            or str(cfg.get("stutter_check_where") or "local").strip().lower()
        ),
        "max_concurrent_requests": _positive_int(
            cfg.get(
                "max_concurrent_requests",
                getattr(settings, "elevenlabs_max_concurrent_requests", 2),
            ),
            2,
        ),
        "voices": _resolve_role_voices(cfg, settings),
    }


def _resolve_parallel_takes(cfg: dict, settings: Settings) -> int:
    """Profile value, capped by ``TTS_PARALLEL_TAKES`` when that is set.

    The cap is the operator's emergency switch: lowering it in .env must win
    over the versioned profile, which ``run.sh``'s ``git pull`` would otherwise
    fight with.
    """
    cap = getattr(settings, "tts_parallel_takes", None)
    cap = _positive_int(cap, 1) if cap is not None else None
    profile = cfg.get("parallel_takes")
    if profile is None:
        return cap or 1
    value = _positive_int(profile, 1)
    return min(value, cap) if cap is not None else value


def _resolve_role_voices(cfg: dict, settings: Settings) -> dict:
    """Per-speaker-role voice settings, each falling back to the single voice.

    Profiles without a ``voices`` block get an empty mapping, so their episodes
    keep being synthesized with exactly one voice as before.
    """
    voices = cfg.get("voices")
    if not isinstance(voices, dict) or not voices:
        return {}
    default_voice = cfg.get("voice_id") or settings.elevenlabs_voice_id
    resolved: dict[str, dict] = {}
    for role, raw in voices.items():
        if not isinstance(raw, dict):
            continue
        resolved[str(role)] = {
            "voice_id": raw.get("voice_id") or default_voice,
            "model": raw.get("model") or cfg.get("model") or settings.elevenlabs_model,
            "stability": raw.get("stability", cfg.get("stability", settings.elevenlabs_stability)),
            "similarity_boost": raw.get(
                "similarity_boost",
                cfg.get("similarity_boost", settings.elevenlabs_similarity_boost),
            ),
            "style": raw.get("style", cfg.get("style", settings.elevenlabs_style)),
            "speed": raw.get("speed", cfg.get("speed", settings.elevenlabs_speed)),
            "use_speaker_boost": raw.get(
                "use_speaker_boost",
                cfg.get("use_speaker_boost", settings.elevenlabs_use_speaker_boost),
            ),
            "noise_retries": int(raw.get("noise_retries", cfg.get("noise_retries", 3))),
            "noise_floor_max_db": float(
                raw.get("noise_floor_max_db", cfg.get("noise_floor_max_db", -55.0))
            ),
            "voice_id_configured": bool(raw.get("voice_id")),
        }
    return resolved


def _voice_config_signature(cfg: dict) -> dict:
    """Subset of TTS config that changes the synthesized audio (for hashing)."""
    sig = {
        "voice_id": cfg.get("voice_id"),
        "model": cfg.get("model"),
        "stability": cfg.get("stability"),
        "similarity_boost": cfg.get("similarity_boost"),
        "style": cfg.get("style"),
        "speed": cfg.get("speed"),
        "use_speaker_boost": cfg.get("use_speaker_boost"),
        "pronunciation_lexicon": cfg.get("pronunciation_lexicon") or {},
        "voices": cfg.get("voices") or {},
    }
    provider = cfg.get("provider")
    if provider and provider != "elevenlabs":
        sig["provider"] = provider
        sig["language"] = cfg.get("language")
        sig["expressiveness_boost"] = cfg.get("expressiveness_boost")
    return sig


def _apply_pronunciation_lexicon(text: str, lexicon: dict) -> str:
    """Deterministic whole-word substitutions applied to SYNTHESIS text only.

    The display narration (chapters.json / the QA-locked approved text) is never
    modified — only the audio the engine reads uses these substitutions so proper
    nouns and tickers are pronounced correctly. Longest keys are applied first so
    multi-word phrases win over their constituent words.
    """
    if not lexicon or not text:
        return text
    out = text
    for key in sorted(lexicon, key=len, reverse=True):
        if not key:
            continue
        replacement = lexicon[key]
        pattern = re.compile(rf"(?<!\w){re.escape(key)}(?!\w)")
        out = pattern.sub(lambda _m, r=replacement: r, out)
    return out


def _synthesis_text(text: str, lexicon: dict, normalize: bool = True) -> str:
    """The text the engine actually speaks.

    Two transformations, in order: the lexicon fixes proper nouns and tickers,
    then the numbers are spelled out. The lexicon goes first so an entry can
    still match the digits it was written against.

    Nothing here reaches the display side. The approved narration, the chapter
    titles, the topic cards and the lower thirds keep their digits, because
    "%70" is easier to read than "yüzde yetmiş" and only harder to say.
    """
    spoken = _apply_pronunciation_lexicon(text, lexicon)
    if normalize:
        from btcedu.core.speech_normalize import normalize_speech

        spoken = normalize_speech(spoken)
    return spoken


def _chapter_tts_hash(
    chapter_id: str,
    original_text: str,
    synthesis_text: str,
    voice_sig: dict,
    roles: list[str] | None = None,
) -> str:
    """Per-chapter idempotency hash over text + synthesis text + voice config.

    The speaker roles are part of the hash because they decide which voice a
    chapter is spoken in. Without them a chapter that changes hands between
    presenters keeps the audio of the previous speaker.
    """
    payload = json.dumps(
        {
            "chapter_id": chapter_id,
            "original_text": original_text,
            "synthesis_text": synthesis_text,
            "voice_config": voice_sig,
            "roles": roles or [],
        },
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _compute_tts_content_hash(
    chapters_doc: ChapterDocument, lexicon: dict, voice_sig: dict, normalize: bool = True
) -> str:
    """Stage-level idempotency hash: narration + synthesis text + voice config.

    Changing the voice, model, voice params or lexicon changes this hash and so
    forces regeneration (previously only narration text was hashed).
    """
    relevant = {
        "voice_config": voice_sig,
        "chapters": [
            {
                "chapter_id": ch.chapter_id,
                "narration_text": ch.narration.text,
                "synthesis_text": _synthesis_text(ch.narration.text, lexicon, normalize),
            }
            for ch in chapters_doc.chapters
        ],
    }
    content_str = json.dumps(relevant, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(content_str.encode("utf-8")).hexdigest()


def _is_tts_current(
    manifest_path: Path,
    provenance_path: Path,
    chapters_hash: str,
    expected_chapter_ids: set[str] | None = None,
) -> bool:
    """Check if TTS output is current (idempotency)."""
    if not manifest_path.exists() or not provenance_path.exists():
        return False

    # Check for .stale marker
    stale_marker = manifest_path.with_suffix(".json.stale")
    if stale_marker.exists():
        logger.info("TTS manifest marked as stale")
        return False

    # Check provenance hash
    try:
        provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
        if provenance.get("input_content_hash") != chapters_hash:
            logger.info("Chapter narration content has changed")
            return False
    except (json.JSONDecodeError, KeyError) as e:
        logger.warning("Could not verify TTS provenance: %s", e)
        return False

    # Verify all MP3s exist
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        base_dir = manifest_path.parent.parent  # outputs/{ep_id}/
        segments = manifest.get("segments", [])
        actual_ids = {segment.get("chapter_id") for segment in segments}
        if expected_chapter_ids is not None and actual_ids != expected_chapter_ids:
            logger.info("TTS manifest chapter coverage is incomplete or stale")
            return False
        for segment in segments:
            mp3_path = base_dir / segment["file_path"]
            if not mp3_path.exists():
                logger.info("MP3 file missing: %s", mp3_path)
                return False
    except (json.JSONDecodeError, KeyError) as e:
        logger.warning("Could not verify TTS manifest: %s", e)
        return False

    return True


def _speaker_segments(chapter) -> list[dict]:
    """Speaker segments of a chapter, or ``[]`` when it names no speaker.

    A chapter spoken by one presenter is returned too: it still says *which*
    presenter, and that decides the voice. Discarding it fell back to the
    profile's main voice, which gave the opening, the closing and the weather to
    the reporter although the anchor presents them.

    Only returned when the segments actually reconstruct the chapter narration,
    so a stale or hand-edited ``metadata`` block can never change what is spoken.
    """
    metadata = getattr(chapter, "metadata", None) or {}
    raw = metadata.get("speaker_segments")
    if not isinstance(raw, list) or not raw:
        return []
    segments = []
    for item in raw:
        if not isinstance(item, dict):
            return []
        text = str(item.get("text") or "").strip()
        role = str(item.get("role") or "").strip()
        if not text or not role:
            return []
        segments.append({"role": role, "purpose": str(item.get("purpose") or ""), "text": text})

    from btcedu.core.narration_lock import normalize_narration_text

    composed = normalize_narration_text(" ".join(s["text"] for s in segments))
    if composed != normalize_narration_text(chapter.narration.text):
        logger.warning(
            "Speaker segments of chapter %s do not reconstruct its narration — "
            "falling back to single-voice synthesis",
            chapter.chapter_id,
        )
        return []
    return segments


def _concat_mp3(parts: list[Path], target: Path, pause_seconds: float) -> None:
    """Join MP3 parts into one file, inserting a short pause between speakers."""
    import shutil
    import subprocess

    # Written beside the target and moved into place, so a failed or
    # interrupted join never leaves a truncated chapter under the real name.
    partial = target.with_name(f".{target.stem}.partial{target.suffix}")
    if len(parts) == 1:
        shutil.copyfile(parts[0], partial)
        os.replace(partial, target)
        return

    inputs: list[str] = []
    for part in parts:
        inputs.extend(["-i", str(part)])
    silence = f"anullsrc=r=44100:cl=mono:d={pause_seconds}"
    filters = []
    for index in range(len(parts)):
        filters.append(f"[{index}:a]aresample=44100,aformat=channel_layouts=mono[a{index}]")
    concat_inputs = ""
    for index in range(len(parts)):
        concat_inputs += f"[a{index}]"
        if pause_seconds > 0 and index < len(parts) - 1:
            filters.append(f"{silence}[p{index}]")
            concat_inputs += f"[p{index}]"
    segment_count = len(parts) * 2 - 1 if pause_seconds > 0 else len(parts)
    filters.append(f"{concat_inputs}concat=n={segment_count}:v=0:a=1[out]")

    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        *inputs,
        "-filter_complex",
        ";".join(filters),
        "-map",
        "[out]",
        "-codec:a",
        "libmp3lame",
        "-q:a",
        "2",
        str(partial),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=600)
        if result.returncode != 0 or not partial.exists():
            raise RuntimeError(
                f"Could not join speaker audio for {target.name}: {result.stderr[:400]}"
            )
        os.replace(partial, target)
    finally:
        try:
            partial.unlink()
        except FileNotFoundError:
            pass


_NOISE_FLOOR_WARN_DB = -55.0
_NOISE_MAX_TAKES = 3
_NOISE_FLOOR_WINDOW_SAMPLES = 4410  # 100 ms at 44.1 kHz


def _media_duration_seconds(path: Path) -> float | None:
    """How long an audio file plays, or ``None`` when it cannot be read.

    Like the noise measurement, this must never fail a run: an unreadable file
    is a problem for the checks that follow, not a reason to raise here.
    """
    import subprocess

    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # noqa: BLE001
        logger.debug("Could not measure the duration of %s: %s", path, exc)
        return None

    try:
        return float((result.stdout or "").strip())
    except ValueError:
        return None


def _noise_floor_db(path: Path) -> float | None:
    """Noise floor of an audio file: the 1st percentile of its 100 ms RMS levels.

    ElevenLabs generations are not deterministic. The same text and the same
    voice settings occasionally come back with an audible background hiss, which
    the quiet passages make visible while the speech itself passes every level
    check.

    The reading is only meaningful once the take has been levelled. Measured
    across generations the floor tracks the speech level closely (r = +0.77),
    so comparing unlevelled takes picks the quietest one rather than the
    cleanest one — which is why ``_synthesize_clean_take`` levels first.

    Returns None when ffmpeg cannot analyse the file - the measurement is
    diagnostic only and must never fail a run.
    """
    import subprocess

    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(path),
                "-af",
                f"asetnsamples=n={_NOISE_FLOOR_WINDOW_SAMPLES}:p=0,"
                "astats=metadata=1:reset=1,"
                "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # noqa: BLE001
        logger.debug("Could not measure the noise floor of %s: %s", path, exc)
        return None

    levels: list[float] = []
    for line in (result.stdout or "").splitlines():
        if "RMS_level=" not in line:
            continue
        try:
            value = float(line.split("=", 1)[1].strip())
        except ValueError:
            continue
        if value > -1000:  # -inf marks a digitally silent window
            levels.append(value)
    if len(levels) < 20:
        return None
    levels.sort()
    return levels[len(levels) // 100]


#: Levelling lives in :mod:`btcedu.core.loudness` because the sting that opens
#: the video needs exactly the same treatment — it used to go into the encoder
#: at +0.56 dBTP, louder than the speech that follows and clipped with it.
#: These names are kept so the calls below and the tests still read the same.
_TARGET_LUFS = loudness.TARGET_LUFS
_PEAK_CEILING_DBFS = loudness.PEAK_CEILING_DBFS
_MIN_GAIN_DB = loudness.MIN_GAIN_DB
_LOUDNESS_RANGE_LU = loudness.LOUDNESS_RANGE_LU

#: What ElevenLabs returns. Kept through levelling so segments still join.
_TTS_SAMPLE_RATE = loudness.SAMPLE_RATE

_measure_loudness = loudness.measure_loudness
_parse_loudnorm_json = loudness.parse_loudnorm_json


def _normalize_loudness(
    path: Path,
    *,
    target_lufs: float = _TARGET_LUFS,
    peak_ceiling_dbfs: float = _PEAK_CEILING_DBFS,
) -> float | None:
    """Level a take to *target_lufs* in place. Returns the change, in dB.

    The narration is mono, which is the only reason this wrapper exists.
    """
    return loudness.normalize_loudness(
        path,
        target_lufs=target_lufs,
        peak_ceiling_dbfs=peak_ceiling_dbfs,
        channels=1,
        sample_rate=_TTS_SAMPLE_RATE,
    )


#: The stage's remote checker, when takes are checked on a GitHub runner. Set
#: on the stage's own thread, where every take is handed its checker.
_REMOTE_STUTTER: ContextVar = ContextVar("tts_remote_stutter", default=None)


def _stutter_model(settings: Settings, workers: int = 1):
    """What listens to takes: the stage's remote checker, else the local recogniser."""
    if getattr(settings, "tts_stutter_check_enabled", False) is not True:
        return None
    remote = _REMOTE_STUTTER.get()
    if remote is not None:
        return remote
    return _local_stutter_model(settings, workers)


def _local_stutter_model(settings: Settings, workers: int = 1):
    """The recogniser used to listen to takes, loaded once per episode.

    Loading costs more than a check does, so the result is memoised per model
    name. The same guarding as :func:`_cache_dir` applies: a stand-in settings
    object must not be able to switch the check on with a placeholder value.
    """
    enabled = getattr(settings, "tts_stutter_check_enabled", False)
    if not isinstance(enabled, bool) or not enabled:
        return None
    name = getattr(settings, "tts_stutter_model", "")
    if not isinstance(name, str) or not name.strip():
        return None

    global _STUTTER_MODELS
    workers = max(1, int(workers))
    key = name if workers == 1 else (name, workers)
    with _STUTTER_MODELS_LOCK:
        if key not in _STUTTER_MODELS:
            from btcedu.core import tts_stutter

            if workers == 1:
                _STUTTER_MODELS[key] = tts_stutter.load_model(name)
            else:
                # One shared model, *workers* concurrent transcriptions, the
                # cores split between them (Pi 4: 4 x 1 thread is fastest).
                threads = max(1, (os.cpu_count() or workers) // workers)
                _STUTTER_MODELS[key] = tts_stutter.load_model(
                    name, num_workers=workers, cpu_threads=threads
                )
        return _STUTTER_MODELS[key]


_STUTTER_MODELS: dict = {}
_STUTTER_MODELS_LOCK = threading.Lock()


def _synthesize_clean_take(
    tts_service,
    request,
    target: Path,
    *,
    max_attempts: int,
    noise_floor_max_db: float,
    label: str,
    stutter_model=None,
):
    """Synthesize *request* into *target*, retrying while the take is unusable.

    Every take is written and checked in a hidden work file next to *target*
    which only replaces *target* once a take has been chosen, so an aborted or
    failed run never leaves a half-processed file under the real name.
    Returns ``(response, noise_floor_db, attempts)``.
    """
    work = target.with_name(f".{target.stem}.take{target.suffix}")
    try:
        result = _clean_take_loop(
            tts_service,
            request,
            work,
            max_attempts=max_attempts,
            noise_floor_max_db=noise_floor_max_db,
            label=label,
            stutter_model=stutter_model,
        )
        os.replace(work, target)
        return result
    finally:
        try:
            work.unlink()
        except FileNotFoundError:
            pass


def _clean_take_loop(
    tts_service,
    request,
    target: Path,
    *,
    max_attempts: int,
    noise_floor_max_db: float,
    label: str,
    stutter_model=None,
):
    """Synthesize *request*, retrying while the take is unusable.

    Generation is stochastic: roughly one take in four comes back with a hiss
    that no level or duration check notices, and about one in twenty stumbles
    over its opening words. Retrying is the only remedy, so the best of at most
    *max_attempts* takes is kept. Every attempt is paid for, which is why the
    number of attempts is small and configurable.

    A stumble outranks a hiss. Hiss is a background the listener stops hearing;
    a voice saying "İyi Dağ'ım, İyi Akşamlar" at the top of the bulletin is the
    first thing they hear. So a clean-sounding take that stutters is rejected
    even though every level in it is right.

    Returns ``(response, noise_floor_db, attempts)``.
    """
    best_response = None
    best_floor: float | None = None
    last_response = None
    last_floor: float | None = None
    attempts = 0

    for attempt in range(1, max(1, max_attempts) + 1):
        attempts = attempt
        response = tts_service.synthesize(request)
        target.write_bytes(response.audio_bytes)
        # Levelling comes first on purpose. The noise floor is measured in
        # absolute terms, so before this a quiet take read as "clean" and a
        # loud one as "hissy" regardless of how much hiss either carried —
        # the check was picking the quietest take rather than the cleanest.
        # Once every take sits at the same speech level the reading compares.
        _normalize_loudness(target)
        floor = _noise_floor_db(target)
        # Kept as the emergency fallback below, and set before the rejections
        # so that fallback is never empty: returning nothing here would leave
        # the caller without audio at all.
        last_response, last_floor = response, floor

        # Both rejections come before the noise floor is allowed to accept
        # anything: a take that did not read the line must never be returned as
        # a considered choice or stored, however quiet it is.
        if _take_runs_off(target, request, label, attempt, max_attempts):
            continue
        if _take_stutters(target, request, stutter_model, label, attempt, max_attempts):
            continue

        if floor is None:
            return response, None, attempts
        if best_floor is None or floor < best_floor:
            best_response, best_floor = response, floor
        if floor <= noise_floor_max_db:
            if attempt > 1:
                logger.info("%s: take %d is clean (noise floor %.1f dB)", label, attempt, floor)
            return response, floor, attempts

        logger.warning(
            "%s: take %d has an audible noise bed (noise floor %.1f dB, expected below %.0f dB)%s",
            label,
            attempt,
            floor,
            noise_floor_max_db,
            " — retrying" if attempt < max(1, max_attempts) else "",
        )

    if best_response is None:
        # Not one take read the line as asked — every attempt either stumbled
        # over its opening or ran off from the text entirely. Publishing a
        # stumble is bad; publishing nothing at all is worse, and there is
        # nothing left to choose from.
        if last_response is not None:
            target.write_bytes(last_response.audio_bytes)
            _normalize_loudness(target)
            logger.error(
                "%s: none of the %d takes read the line correctly; keeping the last one "
                "— the audio should be checked by ear",
                label,
                attempts,
            )
        return last_response, last_floor, attempts

    if best_response is not None:
        target.write_bytes(best_response.audio_bytes)
        # Writing the bytes back undoes the levelling done above, so it has to
        # happen again — otherwise the one take that already failed the noise
        # check would also be the only one left at the wrong level.
        _normalize_loudness(target)
        logger.warning(
            "%s: keeping the cleanest of %d takes (noise floor %.1f dB)",
            label,
            attempts,
            best_floor,
        )
    return best_response, best_floor, attempts


def _service_chunk_limit(tts_service) -> int:
    raw = getattr(tts_service, "max_request_chars", None)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return _TTS_MAX_REQUEST_CHARS


def _tts_chunks(text: str, limit: int = _TTS_MAX_REQUEST_CHARS) -> list[str]:
    from btcedu.services.elevenlabs_service import _chunk_text

    return _chunk_text(text, limit)


def _voice_quality_history(settings: Settings, voice_id: str, limit: int = 20) -> dict:
    """Read recent manifests and summarize paid calls for one voice."""
    manifests = sorted(
        Path(settings.outputs_dir).glob("*/tts/manifest.json"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )[:limit]
    stats = {"chunks": 0, "takes": 0, "noisy_accepts": 0}
    for manifest_path in manifests:
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for segment in manifest.get("segments", []):
            metadata = segment.get("metadata") or {}
            parts = metadata.get("speaker_parts")
            if not isinstance(parts, list):
                parts = [
                    {
                        "voice_id": segment.get("voice_id"),
                        "chunks": metadata.get("chunks", 1),
                        "takes": metadata.get("takes", 1),
                        "noise_floor_db": metadata.get("noise_floor_db"),
                        "noise_floor_limit_db": metadata.get(
                            "noise_floor_limit_db", _NOISE_FLOOR_WARN_DB
                        ),
                    }
                ]
            for part in parts:
                if str(part.get("voice_id") or "") != voice_id:
                    continue
                chunks = max(int(part.get("chunks") or 1), 1)
                takes = max(int(part.get("takes") or chunks), chunks)
                stats["chunks"] += chunks
                stats["takes"] += takes
                floor = part.get("noise_floor_db")
                limit_db = part.get("noise_floor_limit_db", _NOISE_FLOOR_WARN_DB)
                if floor is not None and float(floor) > float(limit_db):
                    stats["noisy_accepts"] += 1
    return stats


def _adaptive_retry_limit(
    settings: Settings,
    voice_id: str,
    configured_limit: int,
    *,
    enabled: bool,
) -> int:
    """Use one fewer attempt for voices with a consistently clean history."""
    configured_limit = max(int(configured_limit), 1)
    if not enabled or configured_limit <= 2:
        return configured_limit
    stats = _voice_quality_history(settings, voice_id)
    if stats["chunks"] < 10:
        return configured_limit
    retries = stats["takes"] - stats["chunks"]
    retry_rate = retries / stats["chunks"]
    if retry_rate <= 0.05 and stats["noisy_accepts"] == 0:
        return configured_limit - 1
    return configured_limit


def _quality_summary(entries: list[AudioEntry]) -> dict[str, dict]:
    """Aggregate manifest quality metadata by provider voice."""
    summary: dict[str, dict] = {}
    for entry in entries:
        metadata = entry.metadata or {}
        parts = metadata.get("speaker_parts")
        if not isinstance(parts, list):
            parts = [
                {
                    "voice_id": entry.voice_id,
                    "characters": entry.text_length,
                    "chunks": metadata.get("chunks", 1),
                    "takes": metadata.get("takes", 1),
                    "noise_floor_db": metadata.get("noise_floor_db"),
                    "noise_floor_limit_db": metadata.get(
                        "noise_floor_limit_db", _NOISE_FLOOR_WARN_DB
                    ),
                    "cost_usd": entry.cost_usd,
                }
            ]
        for part in parts:
            voice_id = str(part.get("voice_id") or "unknown")
            voice = summary.setdefault(
                voice_id,
                {
                    "characters": 0,
                    "chunks": 0,
                    "takes": 0,
                    "retries": 0,
                    "noisy_accepts": 0,
                    "cost_usd": 0.0,
                },
            )
            chunks = max(int(part.get("chunks") or 1), 1)
            takes = max(int(part.get("takes") or chunks), chunks)
            voice["characters"] += int(part.get("characters") or 0)
            voice["chunks"] += chunks
            voice["takes"] += takes
            voice["retries"] += takes - chunks
            voice["cost_usd"] += float(part.get("cost_usd") or 0.0)
            floor = part.get("noise_floor_db")
            limit_db = part.get("noise_floor_limit_db", _NOISE_FLOOR_WARN_DB)
            if floor is not None and float(floor) > float(limit_db):
                voice["noisy_accepts"] += 1
    for voice in summary.values():
        voice["cost_usd"] = round(voice["cost_usd"], 4)
        voice["retry_rate"] = round(voice["retries"] / max(voice["chunks"], 1), 4)
    return summary


def _synthesize_chunked_clean_take(
    tts_service,
    request,
    target: Path,
    *,
    max_attempts: int,
    noise_floor_max_db: float,
    label: str,
    stutter_model=None,
):
    """Synthesize and validate bounded chunks so retries only rebuy one chunk."""
    return _start_chunked_clean_take(
        tts_service,
        request,
        target,
        runner=_TakeRunner(1),
        max_attempts=max_attempts,
        noise_floor_max_db=noise_floor_max_db,
        label=label,
        stutter_model=stutter_model,
    )()


def _start_chunked_clean_take(
    tts_service,
    request,
    target: Path,
    *,
    runner: _TakeRunner,
    max_attempts: int,
    noise_floor_max_db: float,
    label: str,
    stutter_model=None,
) -> Callable[[], tuple]:
    """Queue every chunk of *request* as a take job; return the assembler.

    The returned callable waits for the chunks **in text order** and joins
    them, so the result never depends on which chunk finished first.
    """
    from btcedu.services.elevenlabs_service import TTSResponse, WordTiming

    chunks = _tts_chunks(request.text, _service_chunk_limit(tts_service))
    if len(chunks) == 1:
        future = runner.submit(
            _synthesize_clean_take,
            tts_service,
            request,
            target,
            max_attempts=max_attempts,
            noise_floor_max_db=noise_floor_max_db,
            label=label,
            stutter_model=stutter_model,
        )
        return future.result

    logger.info(
        "%s: split %d characters into %d bounded TTS requests",
        label,
        len(request.text),
        len(chunks),
    )
    chunk_paths: list[Path] = []
    futures: list[Future] = []
    for index, chunk in enumerate(chunks):
        chunk_path = target.with_name(f".{target.stem}.chunk-{index:02d}{target.suffix}")
        chunk_paths.append(chunk_path)
        futures.append(
            runner.submit(
                _synthesize_clean_take,
                tts_service,
                replace(request, text=chunk),
                chunk_path,
                max_attempts=max_attempts,
                noise_floor_max_db=noise_floor_max_db,
                label=f"{label} chunk {index + 1}/{len(chunks)}",
                stutter_model=stutter_model,
            )
        )

    def finish():
        responses = []
        floors: list[float] = []
        total_takes = 0
        total_cost = 0.0
        total_duration = 0.0
        word_timings: list[WordTiming] | None = []
        try:
            for future in futures:
                response, floor, takes = future.result()
                responses.append(response)
                total_takes += takes
                total_cost += response.cost_usd * takes
                if floor is not None:
                    floors.append(floor)
                if word_timings is not None:
                    if response.word_timings is None:
                        word_timings = None
                    else:
                        word_timings.extend(
                            WordTiming(
                                word.word,
                                word.start + total_duration,
                                word.end + total_duration,
                            )
                            for word in response.word_timings
                        )
                total_duration += response.duration_seconds

            _concat_mp3(chunk_paths, target, 0.0)
            first = responses[0]
            average_take_cost = total_cost / total_takes if total_takes else 0.0
            combined = TTSResponse(
                audio_bytes=target.read_bytes(),
                duration_seconds=total_duration,
                sample_rate=first.sample_rate,
                model=first.model,
                voice_id=first.voice_id,
                character_count=len(request.text),
                cost_usd=average_take_cost,
                word_timings=word_timings or None,
            )
            return combined, max(floors) if floors else None, total_takes
        finally:
            for chunk_path in chunk_paths:
                try:
                    chunk_path.unlink()
                except FileNotFoundError:
                    pass

    return finish


_DURATION_MIN_RATIO = 0.5
_DURATION_MAX_RATIO = 2.0
# Measured across thirteen rendered chapters of the Turkish bulletin: the
# delivery sits between 13.0 and 16.0 characters a second, averaging 15.2. The
# bounds around it are wide on purpose — this is here to catch a take that ran
# away, not to police delivery, which is the profile's business.
_CHARS_PER_SECOND = 15.0


def _expected_duration_seconds(text: str) -> float | None:
    """Roughly how long *text* should take to say, or ``None`` if unusable.

    Short lines are not worth judging: a two-word handover has so little text
    that the character estimate is mostly noise, and a wrong verdict there
    costs a paid retry for nothing.
    """
    stripped = (text or "").strip()
    if len(stripped) < 40:
        return None
    return len(stripped) / _CHARS_PER_SECOND


def _take_runs_off(target: Path, request, label: str, attempt: int, max_attempts: int) -> bool:
    """Is this take wildly longer or shorter than the text it was given?

    ElevenLabs occasionally returns something that has nothing to do with the
    request: a 9-second greeting came back as 77 seconds of unbroken tone with
    no recognisable speech in it at all. Neither existing check reliably sees
    that. The noise floor happened to catch this one, but only because the
    noise was loud; a take that runs away into repetition sits at a perfectly
    respectable level. The stutter check reads the opening only, so anything
    that derails after the first sentence is invisible to it.

    Duration needs no recogniser, no model download and no API call, and the
    failure it catches is not subtle — it is off by a factor, not a fraction.
    Returns ``False`` whenever the check cannot run, so an unreadable file
    stays the noise check's problem rather than becoming a rejection here.
    """
    expected = _expected_duration_seconds(getattr(request, "text", ""))
    if expected is None:
        return False

    actual = _media_duration_seconds(target)
    if actual is None or actual <= 0:
        return False

    ratio = actual / expected
    if _DURATION_MIN_RATIO <= ratio <= _DURATION_MAX_RATIO:
        return False

    logger.warning(
        "%s: take %d runs %.1fx the expected length (%.1fs of audio for text that should "
        "take about %.1fs) — the voice did not read the line it was given%s",
        label,
        attempt,
        ratio,
        actual,
        expected,
        " — retrying" if attempt < max(1, max_attempts) else "",
    )
    return True


def _take_stutters(
    target: Path, request, model, label: str, attempt: int, max_attempts: int
) -> bool:
    """Does this take stumble over its script?

    Short takes are judged in full and long ones at the opening; that decision
    belongs to the checker, which is the only place that knows how long the
    audio runs.

    Returns ``False`` when the check cannot run. A missing recogniser must not
    silently reject every take — that would turn an optional quality check into
    an outage, and pay for three takes to publish nothing better.
    """
    if model is None:
        return False

    from btcedu.core import tts_stutter

    text = getattr(request, "text", "")
    if not text:
        return False

    if hasattr(model, "check_take"):
        verdict = model.check_take(target, text)
    else:
        verdict = tts_stutter.check_take(target, text, model=model)
    if not verdict.stuttered:
        return False

    logger.warning(
        "%s: take %d does not read the line as written (%s, heard %r)%s",
        label,
        attempt,
        verdict.reason,
        verdict.heard[:80],
        " — retrying" if attempt < max(1, max_attempts) else "",
    )
    return True


def _word_timings_metadata(response, offset: float = 0.0) -> list[dict] | None:
    """Word timings of a take as plain JSON, shifted by *offset*.

    Kept short (``w``/``s``/``e``) because a nine-minute bulletin carries some
    fourteen hundred of these and they live in a manifest that is read on every
    render.
    """
    timings = getattr(response, "word_timings", None)
    if not timings:
        return None
    return [
        {"w": item.word, "s": round(item.start + offset, 3), "e": round(item.end + offset, 3)}
        for item in timings
    ]


def _generate_multi_voice_audio(
    chapter,
    segments: list[dict],
    tts_service,
    output_dir: Path,
    settings: Settings,
    *,
    role_voices: dict,
    fallback: dict,
    lexicon: dict,
    text_hash: str,
    pause_seconds: float = 0.35,
    normalize: bool = True,
) -> AudioEntry:
    """Synthesize a chapter with one voice per speaker segment.

    Each segment is rendered with its role's voice and the parts are joined into
    the single chapter MP3 the renderer expects. Roles without a configured
    voice fall back to the profile's main voice, so an incomplete configuration
    degrades to today's behaviour instead of failing.
    """
    return _start_multi_voice_audio(
        chapter,
        segments,
        tts_service,
        output_dir,
        settings,
        role_voices=role_voices,
        fallback=fallback,
        lexicon=lexicon,
        text_hash=text_hash,
        pause_seconds=pause_seconds,
        normalize=normalize,
        runner=_TakeRunner(1),
    )()


def _start_multi_voice_audio(
    chapter,
    segments: list[dict],
    tts_service,
    output_dir: Path,
    settings: Settings,
    *,
    role_voices: dict,
    fallback: dict,
    lexicon: dict,
    text_hash: str,
    pause_seconds: float = 0.35,
    normalize: bool = True,
    runner: _TakeRunner,
) -> Callable[[], AudioEntry]:
    """Queue every speaker part of *chapter*; return the chapter assembler.

    Parts are collected, timed and joined strictly in segment order inside the
    returned callable, which must run on the caller's thread.
    """
    from btcedu.services.elevenlabs_service import TTSRequest

    parts_dir = output_dir / "parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    # Drop this chapter's previous parts. They are addressed by index and role,
    # so a shorter or differently cast sequence leaves the old files behind —
    # a stale `ch05_02_reporter_male.mp3` next to a forecast that is now spoken
    # by the anchor alone reads like a bug that is not there.
    for stale_part in parts_dir.glob(f"{chapter.chapter_id}_*.mp3"):
        try:
            stale_part.unlink()
        except OSError:  # pragma: no cover - best effort cleanup
            logger.debug("Could not remove stale TTS part %s", stale_part)
    mp3_filename = f"{chapter.chapter_id}.mp3"
    mp3_path = output_dir / mp3_filename

    # Phase 1: queue every part. Nothing here waits for a take.
    pending: list[tuple] = []
    for index, segment in enumerate(segments):
        role = segment["role"]
        voice = role_voices.get(role) or fallback
        spoken = _synthesis_text(segment["text"], lexicon, normalize)
        part_path = parts_dir / f"{chapter.chapter_id}_{index:02d}_{role}.mp3"

        if settings.dry_run:
            part_path.write_bytes(_create_silent_mp3())
            pending.append((segment, voice, spoken, part_path, None))
            continue
        finish_part = _start_chunked_clean_take(
            tts_service,
            TTSRequest(
                text=spoken,
                voice_id=voice.get("voice_id") or settings.elevenlabs_voice_id,
                model=voice.get("model") or settings.elevenlabs_model,
                stability=voice.get("stability"),
                similarity_boost=voice.get("similarity_boost"),
                style=voice.get("style"),
                use_speaker_boost=voice.get("use_speaker_boost"),
                speed=voice.get("speed"),
            ),
            part_path,
            runner=runner,
            max_attempts=int(
                voice.get(
                    "effective_noise_retries",
                    voice.get("noise_retries", _NOISE_MAX_TAKES),
                )
            ),
            noise_floor_max_db=float(voice.get("noise_floor_max_db", _NOISE_FLOOR_WARN_DB)),
            label=f"Chapter {chapter.chapter_id} part {index:02d} ({role})",
            stutter_model=_stutter_model(settings, runner.workers),
        )
        pending.append((segment, voice, spoken, part_path, finish_part))

    chunk_limit = _service_chunk_limit(tts_service)
    return lambda: _finish_multi_voice_audio(
        chapter,
        segments,
        settings,
        pending,
        mp3_path=mp3_path,
        mp3_filename=mp3_filename,
        text_hash=text_hash,
        pause_seconds=pause_seconds,
        chunk_limit=chunk_limit,
    )


def _finish_multi_voice_audio(
    chapter,
    segments: list[dict],
    settings: Settings,
    pending: list[tuple],
    *,
    mp3_path: Path,
    mp3_filename: str,
    text_hash: str,
    pause_seconds: float,
    chunk_limit: int = _TTS_MAX_REQUEST_CHARS,
) -> AudioEntry:
    """Collect the parts in segment order, join them and describe the chapter."""
    part_paths: list[Path] = []
    part_meta: list[dict] = []
    total_cost = 0.0
    total_duration = 0.0
    used_fallback: set[str] = set()
    model = None
    # Timings arrive relative to each part; the subtitle track needs them
    # relative to the chapter, so every part is shifted by what plays before
    # it — the parts already spoken plus the pause between each of them.
    word_timings: list[dict] | None = []

    for index, (segment, voice, spoken, part_path, finish_part) in enumerate(pending):
        role = segment["role"]
        if not voice.get("voice_id_configured", True):
            used_fallback.add(role)

        if finish_part is None:
            duration = 0.0
            cost = 0.0
            model = voice.get("model")
            noise_floor = None
            takes = 1
            part_words = None
        else:
            response, noise_floor, takes = finish_part()
            duration = response.duration_seconds
            cost = response.cost_usd * takes
            model = response.model
            part_words = _word_timings_metadata(
                response, offset=total_duration + pause_seconds * index
            )

        if word_timings is not None:
            # A part without timings would leave a silent hole of unknown
            # length in the chapter's track, so the chapter falls back to an
            # even spread as a whole rather than being subtitled in pieces.
            word_timings = None if part_words is None else word_timings + part_words

        part_paths.append(part_path)
        part_meta.append(
            {
                "role": role,
                "purpose": segment["purpose"],
                "voice_id": voice.get("voice_id"),
                "characters": len(segment["text"]),
                "duration_seconds": round(duration, 3),
                "file": part_path.name,
                "noise_floor_db": None if noise_floor is None else round(noise_floor, 1),
                "noise_floor_limit_db": float(
                    voice.get("noise_floor_max_db", _NOISE_FLOOR_WARN_DB)
                ),
                "takes": takes,
                "chunks": len(_tts_chunks(spoken, chunk_limit)),
                "retry_limit": int(
                    voice.get(
                        "effective_noise_retries",
                        voice.get("noise_retries", _NOISE_MAX_TAKES),
                    )
                ),
                "cost_usd": round(cost, 4),
            }
        )
        total_cost += cost
        total_duration += duration

    if settings.dry_run:
        # The placeholder frames are not a decodable stream, so joining them
        # with ffmpeg would fail. A single placeholder stands in for the chapter.
        mp3_path.write_bytes(_create_silent_mp3())
    else:
        _concat_mp3(part_paths, mp3_path, pause_seconds)
        if len(part_paths) > 1:
            total_duration += pause_seconds * (len(part_paths) - 1)

    if used_fallback:
        logger.warning(
            "Chapter %s: no voice configured for role(s) %s — used the main voice",
            chapter.chapter_id,
            ", ".join(sorted(used_fallback)),
        )

    logger.info(
        "Generated multi-voice TTS for chapter %s: %d segments, %.1fs, $%.3f",
        chapter.chapter_id,
        len(segments),
        total_duration,
        total_cost,
    )

    return AudioEntry(
        chapter_id=chapter.chapter_id,
        chapter_title=chapter.title,
        text_length=len(chapter.narration.text),
        text_hash=text_hash,
        duration_seconds=round(total_duration, 3),
        file_path=f"tts/{mp3_filename}",
        sample_rate=44100,
        model=str(model or settings.elevenlabs_model),
        voice_id=",".join(sorted({str(p["voice_id"]) for p in part_meta})),
        mime_type="audio/mpeg",
        size_bytes=mp3_path.stat().st_size if mp3_path.exists() else 0,
        cost_usd=total_cost,
        metadata={
            "generated_at": _utcnow().isoformat(),
            "multi_voice": True,
            "dry_run": settings.dry_run,
            "speaker_parts": part_meta,
            "pause_seconds": pause_seconds,
            "word_timings": word_timings or None,
        },
    )


def _generate_single_audio(
    chapter,
    tts_service,
    output_dir: Path,
    settings: Settings,
    *,
    voice_id: str,
    model: str,
    stability: float | None = None,
    similarity_boost: float | None = None,
    style: float | None = None,
    speed: float | None = None,
    use_speaker_boost: bool | None = None,
    synthesis_text: str | None = None,
    text_hash: str | None = None,
    max_attempts: int = _NOISE_MAX_TAKES,
    noise_floor_max_db: float = _NOISE_FLOOR_WARN_DB,
) -> AudioEntry:
    """Generate audio for a single chapter.

    Serial wrapper around :func:`_start_single_audio`; see there.
    """
    return _start_single_audio(
        chapter,
        tts_service,
        output_dir,
        settings,
        voice_id=voice_id,
        model=model,
        stability=stability,
        similarity_boost=similarity_boost,
        style=style,
        speed=speed,
        use_speaker_boost=use_speaker_boost,
        synthesis_text=synthesis_text,
        text_hash=text_hash,
        max_attempts=max_attempts,
        noise_floor_max_db=noise_floor_max_db,
    )()


def _start_single_audio(
    chapter,
    tts_service,
    output_dir: Path,
    settings: Settings,
    *,
    voice_id: str,
    model: str,
    stability: float | None = None,
    similarity_boost: float | None = None,
    style: float | None = None,
    speed: float | None = None,
    use_speaker_boost: bool | None = None,
    synthesis_text: str | None = None,
    text_hash: str | None = None,
    max_attempts: int = _NOISE_MAX_TAKES,
    noise_floor_max_db: float = _NOISE_FLOOR_WARN_DB,
    runner: _TakeRunner | None = None,
) -> Callable[[], AudioEntry]:
    """Queue the take(s) for a single chapter; return the entry builder.

    ``synthesis_text`` is what the engine actually speaks (after any
    pronunciation-lexicon substitutions); the display narration length/hash is
    derived from the original chapter narration so the manifest stays aligned
    with the locked text. In dry-run mode, writes a silent MP3 placeholder.
    """
    from btcedu.services.elevenlabs_service import TTSRequest

    narration_text = chapter.narration.text
    spoken_text = synthesis_text if synthesis_text is not None else narration_text
    if text_hash is None:
        text_hash = _compute_narration_hash(narration_text)
    lexicon_applied = spoken_text != narration_text
    mp3_filename = f"{chapter.chapter_id}.mp3"
    mp3_path = output_dir / mp3_filename

    # Use provided overrides or fall back to settings
    effective_voice_id = voice_id or settings.elevenlabs_voice_id
    effective_model = model or settings.elevenlabs_model
    effective_stability = stability if stability is not None else settings.elevenlabs_stability
    effective_similarity = (
        similarity_boost if similarity_boost is not None else settings.elevenlabs_similarity_boost
    )
    effective_style = style if style is not None else settings.elevenlabs_style
    effective_speed = speed if speed is not None else settings.elevenlabs_speed
    effective_speaker_boost = (
        use_speaker_boost
        if use_speaker_boost is not None
        else settings.elevenlabs_use_speaker_boost
    )

    if settings.dry_run:
        # Write a minimal silent MP3 placeholder
        silent_mp3 = _create_silent_mp3()
        mp3_path.write_bytes(silent_mp3)
        return lambda: AudioEntry(
            chapter_id=chapter.chapter_id,
            chapter_title=chapter.title,
            text_length=len(narration_text),
            text_hash=text_hash,
            duration_seconds=0.0,
            file_path=f"tts/{mp3_filename}",
            sample_rate=44100,
            model=effective_model,
            voice_id=effective_voice_id,
            mime_type="audio/mpeg",
            size_bytes=len(silent_mp3),
            cost_usd=0.0,
            metadata={"dry_run": True, "lexicon_applied": lexicon_applied},
        )

    # Call TTS service (speaks the synthesis text with the profile model/params)
    request = TTSRequest(
        text=spoken_text,
        voice_id=effective_voice_id,
        model=effective_model,
        stability=effective_stability,
        similarity_boost=effective_similarity,
        style=effective_style,
        use_speaker_boost=effective_speaker_boost,
        speed=effective_speed,
    )

    finish_take = _start_chunked_clean_take(
        tts_service,
        request,
        mp3_path,
        runner=runner if runner is not None else _TakeRunner(1),
        max_attempts=max_attempts,
        noise_floor_max_db=noise_floor_max_db,
        label=f"Chapter {chapter.chapter_id}",
        stutter_model=_stutter_model(settings, runner.workers if runner is not None else 1),
    )
    return lambda: _finish_single_audio(
        chapter,
        finish_take,
        mp3_path=mp3_path,
        mp3_filename=mp3_filename,
        narration_text=narration_text,
        spoken_text=spoken_text,
        text_hash=text_hash,
        lexicon_applied=lexicon_applied,
        max_attempts=max_attempts,
        noise_floor_max_db=noise_floor_max_db,
        chunk_limit=_service_chunk_limit(tts_service),
    )


def _finish_single_audio(
    chapter,
    finish_take: Callable[[], tuple],
    *,
    mp3_path: Path,
    mp3_filename: str,
    narration_text: str,
    spoken_text: str,
    text_hash: str,
    lexicon_applied: bool,
    max_attempts: int,
    noise_floor_max_db: float,
    chunk_limit: int = _TTS_MAX_REQUEST_CHARS,
) -> AudioEntry:
    """Wait for the chapter's take(s) and describe the result."""
    response, noise_floor, takes = finish_take()

    size_bytes = mp3_path.stat().st_size

    logger.info(
        "Generated TTS for chapter %s: %.1fs, %d chars, $%.3f",
        chapter.chapter_id,
        response.duration_seconds,
        response.character_count,
        response.cost_usd * takes,
    )

    return AudioEntry(
        chapter_id=chapter.chapter_id,
        chapter_title=chapter.title,
        text_length=len(narration_text),
        text_hash=text_hash,
        duration_seconds=response.duration_seconds,
        file_path=f"tts/{mp3_filename}",
        sample_rate=response.sample_rate,
        model=response.model,
        voice_id=response.voice_id,
        mime_type="audio/mpeg",
        size_bytes=size_bytes,
        cost_usd=response.cost_usd * takes,
        metadata={
            "generated_at": _utcnow().isoformat(),
            "lexicon_applied": lexicon_applied,
            "noise_floor_db": None if noise_floor is None else round(noise_floor, 1),
            "noise_floor_limit_db": noise_floor_max_db,
            "takes": takes,
            "chunks": len(_tts_chunks(spoken_text, chunk_limit)),
            "retry_limit": max_attempts,
            "word_timings": _word_timings_metadata(response),
        },
    )


def _create_silent_mp3() -> bytes:
    """Create a minimal valid MP3 file (silence placeholder for dry-run)."""
    # Minimal MP3 frame: MPEG1 Layer3, 128kbps, 44100Hz, stereo
    # This is a single valid MP3 frame of silence
    frame_header = bytes([0xFF, 0xFB, 0x90, 0x00])
    # Pad to frame size (417 bytes for 128kbps at 44100Hz)
    frame_data = bytes(413)
    return frame_header + frame_data


def _create_media_asset_record(
    session: Session,
    episode_id: str,
    entry: AudioEntry,
) -> None:
    """Create MediaAsset database record for generated audio."""
    media_asset = MediaAsset(
        episode_id=episode_id,
        asset_type=MediaAssetType.AUDIO,
        chapter_id=entry.chapter_id,
        file_path=entry.file_path,
        mime_type=entry.mime_type,
        size_bytes=entry.size_bytes,
        duration_seconds=entry.duration_seconds,
        meta=json.dumps(entry.metadata, ensure_ascii=False),
        created_at=_utcnow(),
    )
    session.add(media_asset)


def _mark_downstream_stale(episode_id: str, outputs_dir: Path) -> None:
    """Mark RENDER stage as stale when TTS changes."""
    stale_data = {
        "invalidated_at": _utcnow().isoformat(),
        "invalidated_by": "tts",
        "reason": "audio_changed",
    }

    render_draft = outputs_dir / episode_id / "render" / "draft.mp4"
    if render_draft.exists():
        stale_marker = render_draft.with_suffix(".mp4.stale")
        stale_marker.write_text(json.dumps(stale_data, ensure_ascii=False))
        logger.info("Marked render draft as stale: %s", stale_marker)


def _get_episode_total_cost(session: Session, episode_id: str) -> float:
    """Get cumulative cost for all pipeline runs for this episode.

    ``PipelineRun.episode_id`` is an integer FK to ``episodes.id``; resolve the
    string ``episode_id`` to that integer so the cost guard counts every prior
    stage rather than nothing.
    """
    from sqlalchemy import func

    episode = session.query(Episode).filter(Episode.episode_id == episode_id).first()
    if episode is None:
        return 0.0
    return float(
        session.query(func.coalesce(func.sum(PipelineRun.estimated_cost_usd), 0.0))
        .filter(PipelineRun.episode_id == episode.id)
        .scalar()
        or 0.0
    )
