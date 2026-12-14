import logging
import warnings
from pathlib import Path
from typing import Literal

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # API Keys
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    whisper_api_key: str = ""  # falls back to openai_api_key if empty
    claude_api_key: str = ""  # deprecated alias for anthropic_api_key

    @model_validator(mode="after")
    def _migrate_claude_api_key(self) -> "Settings":
        """Support CLAUDE_API_KEY as a deprecated alias for ANTHROPIC_API_KEY."""
        if self.claude_api_key:
            if not self.anthropic_api_key:
                self.anthropic_api_key = self.claude_api_key
                warnings.warn(
                    "CLAUDE_API_KEY is deprecated. Use ANTHROPIC_API_KEY instead.",
                    DeprecationWarning,
                    stacklevel=2,
                )
            else:
                logger.debug(
                    "Both ANTHROPIC_API_KEY and CLAUDE_API_KEY set; using ANTHROPIC_API_KEY."
                )
            self.claude_api_key = ""  # clear after migration
        return self

    @model_validator(mode="after")
    def _migrate_legacy_youtube_target(self) -> "Settings":
        """Keep an existing single-target production setup operational."""
        configured = self.model_fields_set
        legacy_fields = {
            "youtube_client_secrets_path": "youtube_production_client_secrets_path",
            "youtube_credentials_path": "youtube_production_credentials_path",
            "youtube_default_privacy": "youtube_production_default_privacy",
        }
        for legacy_name, production_name in legacy_fields.items():
            if legacy_name in configured and production_name not in configured:
                setattr(self, production_name, getattr(self, legacy_name))
        return self

    # Database
    database_url: str = "sqlite:///data/btcedu.db"

    # Podcast Source
    source_type: str = "youtube_rss"  # "youtube_rss" or "rss"
    podcast_youtube_channel_id: str = ""
    podcast_rss_url: str = ""

    # Audio / Raw Data
    raw_data_dir: str = "data/raw"
    audio_format: str = "m4a"
    max_audio_chunk_mb: int = 24

    # Transcription
    transcripts_dir: str = "data/transcripts"
    whisper_model: str = "whisper-1"
    whisper_language: str = "de"
    transcription_primary_provider: str = "openai"
    transcription_primary_model: str = ""  # empty keeps whisper_model as the legacy default
    transcription_secondary_enabled: bool = False
    transcription_secondary_provider: str = "openai"
    transcription_secondary_model: str = ""
    transcription_secondary_mode: str = "suspicious_segments_only"
    transcription_secondary_minimum_severity: str = "minor"
    transcription_suspicious_segment_context_seconds: float = 15.0
    transcription_max_secondary_audio_seconds: float = 300.0
    transcription_max_secondary_clips: int = 10
    transcription_openai_cost_per_minute_usd: float = 0.006
    transcript_qa_enabled: bool = True
    transcript_qa_block_on_critical: bool = True
    transcript_qa_max_major_findings: int = 3
    transcript_qa_auto_continue_below_threshold: bool = True

    # Content Generation
    llm_provider: str = "anthropic"  # "anthropic" | "openai" | "github_models" | "copilot_cli"
    claude_model: str = "claude-sonnet-4-20250514"
    openai_llm_model: str = "gpt-4o"  # fallback model when using openai provider
    github_token: str = ""  # PAT with models:read scope
    github_models_model: str = (
        "openai/gpt-4.1"  # e.g. "openai/gpt-4.1", "anthropic/claude-sonnet-4.5"
    )
    github_models_endpoint: str = "https://models.github.ai/inference"
    # Copilot retires model ids without notice; a stage then fails with
    # 'Model "..." from --model flag is not available'. Keep this on a current
    # id and verify a new value with `copilot --model <id> -p ok` before use.
    copilot_cli_model: str = "claude-sonnet-5.5"  # e.g. "claude-sonnet-5.5", "gpt-6.1-sol"
    # Model of the roadmap coordinator (WhatsApp/dashboard chat). Passed with
    # --model on every run: a resumed session otherwise keeps the model it was
    # started with, even after that id is retired.
    roadmap_chat_model: str = "claude-opus-5.5"
    copilot_cli_binary: str = "copilot"
    copilot_cli_timeout: int = 900  # seconds per call

    # One-shot Copilot repair of a failed stage, launched in a detached tmux
    # session. Started at most once per distinct automatic error and never in
    # dry-run mode.
    copilot_auto_fix_enabled: bool = True
    copilot_auto_fix_model: str = "gpt-6.1-sol"

    # Independent second-opinion QA of the adapted script (after adapt, before
    # Review Gate 2). Profile configuration controls routing, escalation, and
    # whether unresolved findings block the pipeline.
    qa_review_enabled: bool = True
    qa_model: str = "gpt-6.1-sol"  # Copilot CLI model id for the QA second opinion
    claude_max_tokens: int = 16384
    claude_temperature: float = 0.3
    max_retries: int = 3
    retry_base_delay: float = 1.0  # seconds, for retry decorator
    retry_max_delay: float = 60.0  # seconds, max backoff cap
    retry_jitter: bool = True  # add random jitter to prevent thundering herd
    max_stage_retries: int = 3  # max retries per stage on transient errors
    dry_run: bool = False

    # Pipeline Version Control
    pipeline_version: int = 2  # v2 pipeline (v1 legacy removed)
    profiles_dir: str = "btcedu/profiles"
    default_content_profile: str = "bitcoin_podcast"
    max_episode_cost_usd: float = 15.0  # per-episode cost safety cap (raised for anchor)

    # Image Generation (Sprint 7)
    image_gen_provider: str = "dalle3"  # "dalle3" | "flux" | "ideogram" | "pexels"
    image_gen_model: str = "gpt-image-1"
    image_gen_size: str = "1536x1024"  # gpt-image-1 landscape (closest to 1920x1080)
    image_gen_quality: str = "standard"  # legacy vocabulary; mapped to gpt-image-1's own
    image_gen_style_prefix: str = (
        "Professional educational content illustration for Bitcoin/cryptocurrency video. "
        "Clean, modern, minimalist design. "
    )

    # Flux.1 via fal.ai (photoreal hero shots)
    fal_api_key: str = ""

    # Ideogram v2 (text-in-image, thumbnails)
    ideogram_api_key: str = ""

    # Per-chapter-type provider routing (auto-select best provider per visual type)
    image_gen_smart_routing: bool = True

    # Gemini Image Editing
    gemini_api_key: str = ""
    gemini_image_model: str = "gemini-2.5-flash-image"
    gemini_image_edit_enabled: bool = True

    # Frame Extraction
    frame_extraction_enabled: bool = False
    frame_extract_video_height: int = 720
    frame_extract_scene_threshold: float = 0.3
    frame_extract_min_interval: float = 2.0
    frame_extract_max_frames: int = 100
    frame_extract_style_preset: str = "news_recolor"
    frame_extract_style_provider: str = "ffmpeg"  # "ffmpeg" or "dalle_edit"
    frame_extract_anchor_detection: bool = True
    frame_extract_crop_anchor: bool = True

    # Stock Images / Pexels
    pexels_api_key: str = ""
    pexels_results_per_chapter: int = 5  # Candidates to fetch per chapter (3-8)
    pexels_orientation: str = "landscape"  # "landscape" | "portrait" | "square"
    pexels_download_size: str = "large2x"  # "original" | "large2x" | "landscape"

    # Stock Video / Phase 4
    pexels_video_enabled: bool = False  # Enable video candidate search for b_roll chapters
    pexels_video_per_chapter: int = 2  # Video candidates per b_roll chapter
    pexels_video_max_duration: int = 30  # Max clip duration to download (seconds)
    pexels_video_preferred_quality: str = "hd"  # "hd" or "sd"

    # TTS / ElevenLabs (Sprint 8)
    elevenlabs_api_key: str = ""
    # Reserve accounts, comma-separated. Used only once the key before it
    # reports its quota as exhausted, so a sold-out plan mid-episode does not
    # abort the run. Order is the order of use.
    elevenlabs_api_key_fallback: str = ""
    elevenlabs_voice_id: str = ""
    elevenlabs_model: str = "eleven_multilingual_v2"
    elevenlabs_stability: float = 0.5
    elevenlabs_similarity_boost: float = 0.75
    elevenlabs_style: float = 0.0
    elevenlabs_use_speaker_boost: bool = True
    # Playback speed for ElevenLabs voice_settings (0.7–1.2; 1.0 = normal).
    # Higher = faster/less sluggish delivery.
    elevenlabs_speed: float = 1.0
    # Requests in flight at ElevenLabs at once, across all parallel takes of a
    # stage. Plan caps: Starter 3, Creator 5, Pro 10 — 2 stays below every
    # paid plan. A 429 "concurrent_limit" is still retried with backoff.
    # Profile override: ``tts.max_concurrent_requests``.
    elevenlabs_max_concurrent_requests: int = 2
    # TTS takes (750-char parts incl. their loudness/noise/stutter checks)
    # processed at once. The profile (``tts.parallel_takes``) sets the value;
    # this setting is an upper bound on top of it, so ``TTS_PARALLEL_TAKES=1``
    # in .env forces serial processing without editing versioned YAML (e.g.
    # when the Pi runs short of memory). Without a profile value it applies
    # directly. Unset or blank: profile value, else 1 (serial).
    tts_parallel_takes: int | None = None

    @field_validator("tts_parallel_takes", mode="before")
    @classmethod
    def _empty_parallel_takes_is_unset(cls, value):
        # ``TTS_PARALLEL_TAKES=`` left blank in .env must mean "no cap",
        # not a validation error that stops every btcedu process.
        if isinstance(value, str) and not value.strip():
            return None
        return value

    # Listening to what a take actually says. The noise check reads levels and
    # cannot see a voice stumbling over its opening words, which is how "İyi
    # Dağ'ım, İyi Akşamlar" reached a finished video. Costs roughly half a
    # minute of CPU per take. Needs the ``speechcheck`` extra — without it the
    # check disables itself. Empty model disables the check.
    tts_stutter_check_enabled: bool = True
    tts_stutter_model: str = "small"
    # Where takes are checked: "github" (one runner for the whole TTS stage,
    # falls back to the Pi on any failure) or "local". Empty lets the profile's
    # tts.stutter_check_where decide; "local" here is the emergency switch.
    tts_stutter_check_where: str = ""

    # Anchor / talking-avatar video generation
    did_api_key: str = ""
    did_source_image_path: str = "data/anchor/default.png"
    did_source_image_url: str = ""
    did_cost_per_second_usd: float = 0.015
    heygen_api_key: str = ""
    heygen_avatar_id: str = ""
    heygen_engine: str = "avatar_iv"
    heygen_avatar_type: str = "digital_twin"
    # The adapter also supports WebM alpha; keep MP4 until the renderer can
    # composite transparent presenters over a studio scene.
    heygen_output_format: str = "mp4"
    heygen_resolution: str = "1080p"
    heygen_aspect_ratio: str = "auto"
    # Signed-in browser profile for ordering clips in the HeyGen web app
    # (profile `anchor.submit_via: web`); sign in with `btcedu heygen-web-login`.
    heygen_web_profile_dir: str = "data/heygen/browser-profile"
    # HeyGen CLI binary for OAuth-billed HeyGen Voice TTS (`tts.provider: heygen_voice`).
    heygen_cli_path: str = "~/.local/bin/heygen"
    anchor_provider: str = "d-id"
    anchor_enabled: bool = False
    anchor_max_cost_usd: float = 15.0
    anchor_max_chunk_seconds: int = 270

    # Render / ffmpeg (Sprint 9-10)
    render_resolution: str = "1920x1080"
    render_fps: int = 25
    render_crf: int = 23
    render_preset: str = "medium"
    render_audio_bitrate: str = "192k"
    render_font: str = "NotoSans-Bold"
    render_timeout_segment: int = 300  # 5 minutes
    render_timeout_concat: int = 600  # 10 minutes
    render_transition_duration: float = 0.5  # seconds for fade in/out (Sprint 10)

    # Video quality enhancements (each individually toggleable)
    render_ken_burns_enabled: bool = False
    render_ken_burns_zoom_ratio: float = 0.04  # total zoom range (1.0 -> 1.04)

    render_lower_thirds_animated: bool = False
    render_lower_thirds_slide_duration: float = 0.4  # slide-in seconds
    render_lower_thirds_gradient: bool = True  # gradient vs solid box

    render_ticker_enabled: bool = False
    render_ticker_speed: int = 80  # px/sec scroll speed
    render_ticker_height: int = 50  # ticker bar height px
    render_ticker_fontsize: int = 28

    # Subtitles. On by default: a large part of the audience meets the video
    # muted in a feed, where the picture and the subtitle are all there is.
    # Produces a caption track plus a second video file with the lines burned
    # in; the plain video stays the one that gets published. The profile may
    # switch them off or restyle them.
    render_subtitles_enabled: bool = True

    render_intro_enabled: bool = False
    render_intro_duration: float = 4.0
    render_intro_bg_color: str = "#004B87"
    render_intro_show_name: str = "Bitcoin Haberleri"
    render_outro_enabled: bool = False
    render_outro_duration: float = 3.0
    render_outro_bg_color: str = "#004B87"
    render_outro_text: str = "Kaynak: Einundzwanzig Podcast"

    render_color_correction_enabled: bool = False
    render_color_saturation: float = 0.85  # <1.0 = desaturated
    render_color_brightness: float = 0.02
    render_color_blue_shift: float = 0.05  # cool tint

    # Remote render (offload the ffmpeg work to a GitHub Actions runner).
    # The Pi needs ~47 min for a 10-minute bulletin and saturates all cores
    # doing it; a hosted runner is roughly 2.5x faster. The local renderer
    # stays fully functional and is the fallback.
    render_execution_mode: str = "github"  # "github" | "local"
    github_render_repo: str = ""  # "owner/repo"; empty -> derived from git remote
    github_render_workflow: str = "render.yml"
    github_render_timeout: int = 5400  # seconds to wait for the run (90 min)
    github_render_poll_interval: int = 20  # seconds between run status polls
    # Seconds the dispatched run may take to appear in the API before the
    # offload gives up (and falls back to a local render). GitHub creates the
    # run asynchronously; 120s was too short under load.
    github_render_run_lookup_timeout: int = 420
    github_render_fallback_local: bool = True  # render locally if the offload fails
    # Transcription on a GitHub runner (provider "faster_whisper_github").
    github_transcribe_workflow: str = "transcribe.yml"
    github_transcribe_timeout: int = 2700  # seconds to wait for the run (45 min)
    github_transcribe_poll_interval: int = 15
    github_transcribe_run_lookup_timeout: int = 420
    # Stutter checks on a GitHub runner during the TTS stage.
    github_stutter_workflow: str = "stutter.yml"
    github_stutter_ready_timeout: int = 300  # runner start incl. ffmpeg and model
    github_stutter_verdict_timeout: int = 240  # per take, once the runner is ready
    github_stutter_poll_interval: float = 2.0

    # YouTube Publishing
    youtube_default_target: Literal["test", "production"] = "test"
    youtube_test_client_secrets_path: str = "data/youtube/test/client_secret.json"
    youtube_test_credentials_path: str = "data/youtube/test/credentials.json"
    youtube_test_channel_id: str = ""
    youtube_test_default_privacy: Literal["private", "unlisted", "public"] = "private"
    youtube_production_client_secrets_path: str = "data/youtube/production/client_secret.json"
    youtube_production_credentials_path: str = "data/youtube/production/credentials.json"
    youtube_production_channel_id: str = ""
    youtube_production_default_privacy: Literal["private", "unlisted", "public"] = "unlisted"

    # Deprecated single-target settings remain accepted so an existing .env
    # does not stop the application from starting. Publishing never falls back
    # to them: each target must have its own explicit path above.
    youtube_client_secrets_path: str = "data/client_secret.json"
    youtube_credentials_path: str = "data/.youtube_credentials.json"
    youtube_default_privacy: str = "unlisted"
    youtube_upload_chunk_size_mb: int = 10
    youtube_category_id: str = "27"  # Education
    youtube_default_language: str = "tr"
    # Browser upload through YouTube Studio (profile ``youtube.upload_method: studio``).
    youtube_studio_profile_dir: str = "data/youtube/studio-profile"
    youtube_studio_chromium: str = "/usr/bin/chromium"
    youtube_studio_headless: bool = True

    # Primary/secondary failover coordination
    failover_enabled: bool = False
    failover_node_id: str = ""
    failover_node_role: str = "primary"  # "primary" | "secondary"
    failover_control_plane_url: str = ""
    failover_token: str = ""
    failover_token_file: str = ""
    failover_operator_token: str = ""
    failover_operator_token_file: str = ""
    failover_request_timeout_seconds: int = 5
    failover_heartbeat_interval_seconds: int = 60
    failover_pipeline_lease_ttl_seconds: int = 540
    failover_pipeline_lease_renew_interval_seconds: int = 120
    failover_publish_lease_ttl_seconds: int = 900

    # Agent (meta-agent that creates GitHub Issues for Copilot)
    agent_enabled: bool = False
    agent_interval_hours: int = 24
    agent_max_issues_per_run: int = 3
    agent_github_repo: str = ""  # e.g. "demirelh/bitcoin-education"
    agent_assignee: str = "copilot"
    agent_label: str = "agent-generated"
    agent_dry_run: bool = True  # safe default: propose only, don't create issues
    agent_model: str = "claude-sonnet-4-20250514"
    agent_max_tokens: int = 2048

    # Notifications (WhatsApp via local whatsapp-service REST API)
    notify_whatsapp_enabled: bool = False
    # Transport stays on for the roadmap coordinator; this only silences failure alerts.
    notify_whatsapp_failures: bool = True
    notify_whatsapp_url: str = "http://127.0.0.1:3010"
    notify_whatsapp_token: str = ""
    notify_whatsapp_timeout: int = 15
    notify_whatsapp_number: str = ""  # empty: use the service default recipient

    # Output
    outputs_dir: str = "data/outputs"
    episode_retention_days: int = 0  # 0 disables global cleanup; profiles may override
    newsroom_enabled: bool = False
    newsroom_data_dir: str = "data/newsroom"
    newsroom_search_provider: Literal["disabled", "brave"] = "disabled"
    brave_search_api_key: str = ""
    newsroom_research_max_claims: int = 5
    newsroom_research_max_queries: int = 20
    newsroom_research_max_documents: int = 10
    newsroom_research_max_cost_usd: float = 0.75
    newsroom_research_timeout_seconds: int = 600
    newsroom_fetch_connect_timeout_seconds: float = 5.0
    newsroom_fetch_read_timeout_seconds: float = 20.0
    newsroom_fetch_max_redirects: int = 3
    newsroom_fetch_max_bytes: int = 2 * 1024 * 1024
    newsroom_fetch_cache_ttl_seconds: int = 6 * 3600
    # Wikimedia throttles clients whose User-Agent names no operator contact.
    newsroom_fetch_contact: str = ""
    newsroom_media_provider: Literal["disabled", "wikimedia_commons"] = "disabled"
    newsroom_media_max_candidates: int = 8
    newsroom_site_dir: str = "data/newsroom/site"
    newsroom_site_name: str = "ALMANYA24"
    newsroom_site_base_url: str = "https://example.invalid"
    newsroom_site_imprint: str = ""
    newsroom_site_privacy: str = ""
    newsroom_site_contact: str = ""
    newsroom_site_usage_rights: str = ""
    #: Development only: show stored drafts on the site without an editorial
    #: approval. The checks still run and their results are still recorded and
    #: displayed — a negative result simply stops being a hard stop, and every
    #: affected page says so in plain words. Never enable this anywhere a
    #: reader could mistake the result for a published article.
    newsroom_dev_auto_release: bool = False

    @model_validator(mode="after")
    def _keep_newsroom_data_outside_episode_outputs(self) -> "Settings":
        """Private editorial evidence must never enter retention or render packages."""
        outputs = Path(self.outputs_dir).expanduser().resolve()
        newsroom = Path(self.newsroom_data_dir).expanduser().resolve()
        if outputs == newsroom or outputs in newsroom.parents or newsroom in outputs.parents:
            raise ValueError("newsroom_data_dir and outputs_dir must not overlap")
        return self

    # Reports & Logs
    reports_dir: str = "data/reports"
    logs_dir: str = "data/logs"

    # Dashboard authentication. Defaults are the safe ones: the app refuses to
    # start unauthenticated unless it is explicitly bound to loopback, and it
    # refuses to start authenticated without a credential. Both failures are
    # louder than a dashboard that silently serves the whole pipeline to anyone
    # who guesses the URL.
    web_auth_enabled: bool = True
    web_bind_host: str = "127.0.0.1"  # what the WSGI server actually binds
    web_session_secret: str = ""
    web_operator_username: str = ""
    web_operator_password_hash: str = ""  # `btcedu generate-password-hash`
    web_operator_display_name: str = ""  # cosmetic only, never the audit identity
    web_session_lifetime_minutes: int = 720
    web_cookie_secure: bool = True  # HTTPS-only cookie; false only for local http
    web_login_max_attempts: int = 5
    web_login_cooldown_seconds: int = 60  # doubles per further failure
    web_login_cooldown_max_seconds: int = 900
    # Mount point when a reverse proxy serves the dashboard under a sub-path and
    # strips it (Caddy `handle_path /dashboard/*`). Without this the app builds
    # root-relative URLs, so the login form posts outside its own mount and the
    # stylesheet 404s. Empty means "not mounted under a prefix", and then the
    # `X-Forwarded-Prefix` header is discarded rather than believed: only the
    # value configured here is ever honoured, so a client cannot relocate the
    # app by sending the header itself.
    web_forwarded_prefix: str = ""

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}

    def __repr_args__(self):
        """Never spell out a credential when this object is printed.

        A settings instance reaches a log or a traceback more easily than it
        looks — an exception raised while a value is being passed around
        carries the whole object with it, and that used to mean every key the
        process holds ended up on disk in clear text. Masking here closes it
        for ``repr``, ``str`` and every message that interpolates the object,
        without asking any caller to remember.
        """
        from btcedu.utils.secrets import is_secret_field

        for name, value in super().__repr_args__():
            if name and is_secret_field(str(name)) and value:
                yield name, "[REDACTED]"
            else:
                yield name, value

    @property
    def rss_url(self) -> str:
        if self.podcast_rss_url:
            return self.podcast_rss_url
        if self.podcast_youtube_channel_id:
            return (
                f"https://www.youtube.com/feeds/videos.xml"
                f"?channel_id={self.podcast_youtube_channel_id}"
            )
        return ""

    @property
    def effective_whisper_api_key(self) -> str:
        return self.whisper_api_key or self.openai_api_key

    @property
    def elevenlabs_api_keys(self) -> list[str]:
        """Every ElevenLabs account to use, primary first.

        A monthly quota is bought per account, so a second account is the only
        way to keep producing once the first is spent. Duplicates and blanks
        are dropped: retrying the very same exhausted key wastes a call and
        muddies the log.
        """
        ordered: list[str] = []
        for candidate in [self.elevenlabs_api_key, *self.elevenlabs_api_key_fallback.split(",")]:
            key = candidate.strip()
            if key and key not in ordered:
                ordered.append(key)
        return ordered


def get_settings() -> Settings:
    return Settings()
