# btcedu — ALMANYA24 News Video Pipeline

Automated pipeline: the German 20:00 ARD tagesschau → Turkish YouTube news videos
under the ALMANYA24 brand, plus a Turkish newsroom website built from the same
stories. The name `btcedu` is historic (the project started with German Bitcoin
podcasts; profile `bitcoin_podcast` still exists).
Stack: Python 3.12, Click CLI, Flask web dashboard, SQLAlchemy 2.0 + SQLite + FTS5, Pydantic settings.
Deployed on Raspberry Pi via systemd timers + Caddy reverse proxy.
Entry point: `btcedu = "btcedu.cli:cli"` (pyproject.toml).

**Goal, status and next steps live in `docs/ROADMAP.md`** — the single planning
file. Read it when asked where the project stands or how to continue; after
finishing a roadmap item, tick it, add a status-log line and reset
"Nächste Schritte".

## Build & Test

```bash
pip install -e ".[dev,web]"          # install with dev + web deps
pip install -e ".[youtube]"          # optional YouTube upload deps
pytest                               # run full test suite
pytest tests/test_pipeline.py -x -q  # run specific test file
ruff check btcedu/ tests/            # lint (py312, line-length 100, E/W/F/I/UP)
./run.sh                             # production deploy: git pull → pip → migrate → restart
                                     # (also links the QA pre-push hook, see below)
                                     # (refuses a dirty tree; ALLOW_DIRTY=1 stashes instead)
btcedu regression-run --from-stage correct --only-stage  # isolated stage replay
```

Current collection baseline: **4420 tests** (`pytest --collect-only -q`,
2026-11-12).

**Pushes need QA approval.** `.githooks/pre-push` (linked by `run.sh`) refuses
any pushed commit that changes something outside `docs/` unless it carries the
trailer `QA-Review: freigegeben`, added after `qa-reviewer` answered
"freigegeben": `git commit --trailer 'QA-Review: freigegeben'`. Only the
operator may skip a single push with `--no-verify`.

## Pipeline Architecture

New profiles use v2. Existing stored v1 episodes retain a compatibility path;
new v1 profile definitions are not supported.

**v1 (legacy):** NEW → DOWNLOADED → TRANSCRIBED → CHUNKED → GENERATED → REFINED → COMPLETED
**v2 (current):**
```
download → transcribe → transcript_analyze → transcript_verify → correct →
transcript_qa → review_gate_transcript_qa → review_gate_1 → segment →
translate → adapt → review_gate_2/translation quality gate → chapterize →
frameextract → imagegen → review_gate_stock → tts → sceneplan → anchorgen →
review_gate_anchor → render → review_gate_3 → publish
```

`segment` is inserted before `translate` when the profile enables it.
Translation QA runs deterministic checks before an independent LLM cascade.
GREEN stores the approved narration hash; RED blocks chapterize and creates an
artifact-bound review. Automatic targeted translate/adapt retries are bounded.
Chapterize must preserve the approved narration modulo explicit technical
normalization (`core/narration_lock.py` restores minor drift deterministically).
Review gates resume only when their current artifacts are approved; superseded
reviews get `ReviewStatus.SUPERSEDED`.
All v2-only stages are guarded in `_run_stage()` — v1 episodes cannot enter v2 stages.

**Gate adjudication (profile-owned):** `review_gate_transcript_qa` and
`review_gate_2` may be adjudicated automatically by an independent model
(`gate_adjudication` / `validation_adjudication` in the profile, provider
`copilot_cli`). With `block_on_hold: false` the pipeline continues unattended
and records decisions in `gate_adjudication.json`. Unattended profiles also
resume episodes that are parked on a pending gate.
A 'hold' whose upheld findings all belong to stories is resolved without a
person: the broadcast script leaves those stories out (`script_omissions.json`,
reason "çeviri denetimi"), and `adjudication_publish_hold` ignores holds that
only concern omitted stories. Before that, upheld findings are re-translated with the
adjudicator's reason as instruction, on their own budget (`quality_gate.max_adjudication_repairs`,
separate from the YELLOW `max_automatic_retries`), including transcript findings. A finding
without a `story_id` is assigned through its transcript segments (`stories.json`); only one
that maps to no single story keeps the hold.
Publish honors the current artifact-bound `translation_qa` approval for both
the non-green gate and its open critical findings. Findings remain in the audit;
changing the gate or narration invalidates that approval.
If the translation producer returns only Copilot's `******` redaction marker,
the existing bounded translation retry uses the configured
`translate.validation_adjudication` route for a fresh, fully validated translation;
it does not read unredacted session data, accept the marker as narration or
adjudicate its own retry's factual risks.

**review_gate_3** additionally runs deterministic weather video checks
(`core/final_review.py`: blank/freeze/stale frames, resolution, narration
coverage). The checker is fail-closed — a crash blocks the gate.
Automatic render approval is bound to the current video bytes. A publish retry
after a re-render reruns Gate 3's safety checks before recording a fresh approval;
it never rewrites the old approval or bypasses publish's integrity check.
Publish-only regression replays force dry-run, retain stale approval hashes and
reset already-published episodes to APPROVED only in the isolated database.

**imagegen dispatch**: provider selection is profile-owned. `tagesschau_tr`
routes primary generation through Flux or Ideogram and uses Pexels as the
terminal fallback; other profiles may route among Flux, Ideogram, DALL-E,
Gemini, or Pexels. Imagegen never reports success with a manifest entry
pointing at a file that was never written.
Pexels search retries timeouts and connection failures within its three-attempt
budget. If fallback still fails, imagegen reports that terminal error rather
than the earlier generative-provider failure.
An empty imagegen fallback search retries the same leading subject terms at
four, then two words (at most three queries), retaining photo exclusions and
crediting the successful query. Exhausted searches still fail the stage.
With `imagegen.free_media_first` (`tagesschau_tr`), a `b_roll` chapter first
gets a freely licensed photograph from the curated collection or a Wikidata
portrait (`core/free_media.py`, same rights check as the newsroom): a place or
topic must be named in the headline, a person may come from the narration. The
photo is fitted to 16:9 on a blurred copy of itself (noted in the credit), and
`publisher._image_credits` lists every such credit in the YouTube description.

**Weather chapters** are never generated by an image model. `btcedu/core/weather/`
detects them, extracts claims deterministically from the approved narration
(`allow_external_weather_data: false`) and renders an HTML/SVG card via
headless Chromium (Pillow fallback if no Chromium binary is available).
Animated weather videos are deferred until render so their scene plan uses the
actual TTS duration. The render guard admits only the exact successfully
generated video path; `images/` as a whole remains inventory-bound.
Per-city temperatures from Open-Meteo/DWD ICON
(`services/meteo_service.py`) are attributed context data only and are excluded
from claim validation.

**Ingest sources (tagesschau_tr):** the profile prefers the *local* recording
produced by `ard-recorder` (`/mnt/photo-backup/tagesschau/recordings/<date>/`)
over the YouTube feed. The local file is ready ~20:21, one to two hours before
the same broadcast is uploaded, which is the single largest latency saving in
the pipeline. The YouTube branch is untouched and remains the fallback whenever
no local file exists. Configured under `ingest.local_recorder` in the profile;
see `services/local_recorder_service.py` and `docs/local-recorder-ingest.md`.
When failover is enabled, the primary accepts its live recorder output and the
secondary accepts only completion-verified ARD Mediathek VOD sidecars carrying
the expected node role and provenance.

**Retention**: `core/retention.py` prunes expired episodes (files + DB rows)
during `detect`. Controlled by `episode_retention_days` (0 = off); profiles may
override via `ingest.retention_days`.

**Remote render**: the render stage can run on a GitHub Actions runner
(~2.5x faster than the Pi). `core/remote_render.py` packs the episode's render
inputs plus a `render_*` settings snapshot, ships them via a temporary draft
release, and the workflow calls the *same* `render_video()` — there is no second
render implementation. The result comes back as a run artifact; the Pi writes
the DB records. Default `RENDER_EXECUTION_MODE=github`, switchable at runtime in
the dashboard (`app_settings` table) or via `btcedu render --where local`.
Failures fall back to a local render. See `docs/remote-render.md`.

**Primary/secondary failover (implemented, opt-in):** `btcedu/failover/` ships
an independently deployable Flask/SQLite control plane. Nodes authenticate with
separate bearer-token files, heartbeat to the control plane and acquire
recorder/pipeline/publish leases with monotonically increasing fencing tokens.
Modes are `automatic`, `force_primary`, `force_secondary` and `paused`; the
dashboard proxies central status/mode rather than storing a local copy. A
durable `processing` or `publishing` record blocks blind takeover after a crash;
an operator must use `btcedu failover-reconcile` for an uncertain outcome.
Production activation still requires an external HTTPS host, DNS/TLS and
per-node credentials; see `docs/runbooks/failover-control-plane.md`.

**Reboot recovery and observability:** scheduled `run-latest`/`run-pending`
calls obtain the exclusive local pipeline lock, mark orphaned `RUNNING`
`PipelineRun` rows interrupted, and select every resumable v2 status including
`SCRIPTED`, `FRAMES_EXTRACTED` and `ANCHOR_GENERATED`. A `RUNNING` row is
committed before long stage work. The dashboard shows pipeline/stage start
times, completion times, summed retry duration/cost and attempt counts.

**ALMANYA24 newsroom (website):** `btcedu/core/editorial/` turns the video
pipeline's `data/outputs/<episode>/stories.json` into claim-checked Turkish
articles (research, evidence, licensed media, article revisions; `news_*`
tables). The unattended daily run is `editorial/daily.run_daily()`, assembled in
`scripts/almanya24_preview/daily_run.py` and scheduled by
`deploy/almanya24-daily.timer`. It currently writes only to the development
preview (`data/almanya24-preview/`, served under `/almanya24-dev/`, noindex);
the production `news_*` tables are empty. `btcedu site …` (publish, build,
switch, withdraw) is manual by design. See
`docs/implementation/almanya24-daily-automation.md` and
`docs/plans/almanya24-news-platform/`.

## Coding Conventions

- Python 3.12, ruff-enforced (line-length 100, select E/W/F/I/UP, ignore UP042)
- SQLAlchemy 2.0: `Mapped[]` / `mapped_column()` with `Base` from `btcedu/db.py`
- Datetime: `datetime.now(UTC)` via `_utcnow()` helper in each model file
- Stage functions: `generate_X(session, episode_id, settings, force=False)` → result dataclass
- All external APIs mocked in tests (no real API calls)
- Migrations: abstract `Migration` class, `MIGRATIONS` list, check-before-act idempotency

## Key Design Patterns

1. **Stage pattern**: service layer (Protocol) → core module (orchestration) → idempotency (SHA-256 hash + provenance) → cost guard → dry-run → PipelineRun record
2. **Cascade invalidation**: upstream changes write selective `.stale` markers downstream
3. **Review gates**: `has_approved_review()` / `has_pending_review()` → pause pipeline
4. **Prompt versioning**: YAML frontmatter + Jinja2 templates, PromptRegistry tracks SHA-256 hashes in DB
5. **Cost guard**: cumulative episode cost vs `max_episode_cost_usd`

## Critical Gotchas

- **YouTube downloads need EJS and a JavaScript runtime.** Install
  `yt-dlp[default]>=2026.12.12` and Node.js >=22 on PATH. Both audio and video
  downloads explicitly enable Node (`--js-runtimes node`); Deno remains enabled
  by yt-dlp by default. Missing challenge support or an outdated extractor can
  produce media HTTP 403, which is not evidence of a bad pipeline API key.

- **HeyGen's Avatar 6 promotion can block the editor late.** A locator handler
  chooses `Aktuelle Modelle beibehalten` when it appears; never accept an engine
  upgrade or force the paid order through the overlay.

- **HeyGen can leave a cloned AI Studio editor partially loaded.** If the
  pre-order template check times out with an empty body or a visible avatar
  panel, reload that same draft once. Persistent readiness failures, unexpected
  nonempty pages and engine mismatches still fail before ordering; never clone
  or submit again as timeout recovery.

- **MediaAsset uses own Base**: `declarative_base()` in `media_asset.py`, NOT `btcedu.db.Base`. Tests must `create_all()` both metadata sets separately.
- **pydub + Python 3.13**: `audioop` removed. Tests mock via `sys.modules`. Production needs `pyaudioop`.
- **Chapter.visual is singular** (`Visual`), not a list. Narration has `.text`, `.word_count`, `.estimated_duration_seconds`.
- **Lazy imports**: stage functions lazy-imported in `_run_stage()` to avoid circular deps.
- **Disabled anchors must not require studio assets.** Scene plans may be
  persisted while `anchor_enabled=false`; if such a plan contains studio
  scenes, render ignores the plan and uses the established chapter path.
  Reporter-only scene plans remain usable without a studio package.
- **Every take is levelled to −15 LUFS before anything else reads it**
  (`_normalize_loudness` in `core/tts.py`, two-pass EBU R128 so the gain is linear
  and the delivery is untouched). ElevenLabs returns the same voice up to 18 dB apart
  between generations. The ordering matters twice over: the noise check measures
  absolute levels, so on unlevelled takes it correlates with loudness (r = +0.77) and
  keeps the *quietest* take rather than the cleanest.
  Levelling must keep the 44.1 kHz rate explicitly (`loudnorm` works at 192 kHz
  internally) and must run again after the fallback rewrites the best take's bytes.
- **TTS has no reusable take cache.** Intro and outro use the same fresh
  synthesis, quality checks, retries, budget accounting and manifest path as
  every ordinary chapter; identical text must still cause a new provider call.
- **TTS provider calls are capped at 750 characters** and quality retries apply per
  chunk, so one noisy response never rebills a whole long speaker segment. Manifests
  aggregate quality by voice; consistently clean voices use one fewer allowed attempt.
  Profile `tts.max_cost_usd` is a hard stage budget charged after every successful call.
- **TTS parts run in parallel, the result must not.** `tts.parallel_takes`
  (default 1 = serial; `TTS_PARALLEL_TAKES` in `.env` caps the profile value —
  or applies directly when the profile sets none — so `=1` is the emergency
  brake) processes that many 750-char parts at once, each with its full retry
  chain; `tts.max_concurrent_requests` (`ELEVENLABS_MAX_CONCURRENT_REQUESTS`,
  default 2) caps requests in flight at
  ElevenLabs. The stage is CPU-bound by the stutter check, not by the provider, so
  the whisper model is loaded with one worker per take. Chapters are assembled and
  booked strictly in chapter order on the calling thread (no DB access in workers),
  takes are written to hidden work files and moved into place. The budget *reserves*
  each call's cost before sending, so parallel calls can never jointly overshoot
  `tts.max_cost_usd` or `max_episode_cost_usd`. Voice quality statistics are read
  once at stage start and never updated mid-run. After the first final failure no
  new provider call starts; the stage fails with that original error. A 429
  `concurrent_limit` / `too_many_concurrent_requests` is waited out with its own
  backoff budget, not counted as a failure.
- **A spent ElevenLabs plan is an HTTP 401, same as a bad key.** The body tells
  them apart (`detail.code` / `detail.status` = `quota_exceeded`). Reserve
  accounts live in `ELEVENLABS_API_KEY_FALLBACK` (comma-separated) and
  `ElevenLabsService` moves to the next one only on quota exhaustion — a
  rejected key stays a loud failure, because silently draining the spare would
  hide the misconfiguration until nothing is left. The switch is sticky for the
  rest of the run and the rejected request is not billed, so the chunk is simply
  re-sent. With parallel requests the switch happens once per exhausted account:
  a rejection is compared against the account generation it was sent with.
- **Copilot CLI calls leave no saved session.** `_call_copilot_cli()` passes a
  fresh `--session-id` and deletes `~/.copilot/session-state/<id>` (or under
  `$COPILOT_HOME`) plus its rows in `session-store.db` afterwards; otherwise every
  pipeline call appears as a chat session in VS Code.
- **Uploads can go through YouTube Studio instead of the API.** Profile
  `youtube.upload_method: studio` makes the publisher use
  `services/youtube_studio_service.py` (Playwright + system Chromium, persistent
  profile `data/youtube/studio-profile`, signed in once with `btcedu
  youtube-studio-login`, checked with `btcedu youtube-studio-check`). Same
  `upload_video` contract, safety checks and PublishJob records as the API path;
  once the file is handed to Studio every failure is indeterminate (check the
  channel before retrying). The subtitle file-type dialog uses scoped
  `ytcp-button[type="filled"]` (continue), not `#confirm-button`.
  If optional subtitles fail, cancel that nested dialog before closing the
  caption editor and verify the upload wizard is actionable; Escape does not
  dismiss its modal backdrop. Failed cleanup remains indeterminate.
  `youtube.thumbnail: news_frame` (tagesschau_tr) passes a generated presenter
  thumbnail; Studio accepts custom thumbnails only after the channel's phone
  verification and otherwise skips it with a warning (never fails the upload).
  `youtube.auto_publish_max_age_hours` keeps
  `auto_publish` from uploading the backlog. Operator accepted the ToS risk
  (2026-11-30); switch back to `api` when the API quota is granted.
- **YouTube deps are optional**: `pip install -e ".[youtube]"`. `run.sh` auto-installs if `data/client_secret.json` exists.
- **YouTube chapter marks come from the rendered timeline, not from the audio.**
  Intro, per-topic cards and outro sit between the chapters, so summing TTS
  durations drifts further with every chapter (17 s by the end of a 9-minute
  bulletin). `render_manifest.json` carries a `timeline` in concat order with
  absolute `start_seconds`; the publisher reads it and falls back to the
  narration estimate only for videos rendered before that field existed. A mark
  points at the *topic card* announcing its chapter, so a viewer jumping there
  sees the title. YouTube silently discards **all** marks unless the first is at
  `0:00`, there are at least three and every section lasts 10 s — `publisher.
  _conform_chapter_marks` enforces this and emits nothing rather than something
  YouTube will drop. Because a re-render moves every mark, an *auto-generated*
  `youtube_metadata.json` is refreshed when the timeline hash changes; metadata
  a human edited is never overwritten.
- **SQLAlchemy string relationships** (e.g. `"ReviewItemDecision"`) require the target module to be imported at runtime, not just under `TYPE_CHECKING`.
- **Local recorder deduplication is bidirectional.** The same broadcast reaches
  the DB by two routes: the local file at ~20:21 and the YouTube upload one to
  two hours later. Both directions must be suppressed — filtering only the feed
  lets any broadcast that YouTube delivered first (all of them from before the
  recorder existed, plus every evening the recorder misses) be re-ingested from
  disk and run again at full API cost. Matching keys on the broadcast date in
  the *title*, because an upload past midnight carries the next day's
  `published_at`.
- **A local episode must never reach yt-dlp.** `Episode.url` holds a filesystem
  path for `source == "local_recorder"`; `download_episode` extracts audio with
  ffmpeg and links the video instead. `_validate_url` would reject the path.
- **Raspberry Pi**: ffmpeg uses software encoding (slow). Production
  recommendation: `RENDER_PRESET=veryfast`, `RENDER_CRF=16`,
  `RENDER_TIMEOUT_SEGMENT=3600`; these are tuning values, not generic Settings
  defaults. `ultrafast` + CRF 18 wrote Ken Burns shots at ~27 Mbit/s (SSIM 0.990)
  where `veryfast` + CRF 16 needs ~9 Mbit/s (SSIM 0.987) at ~30% more encode
  time; the 25 Mbit/s videos filled the SD card. Beat shots are deleted once their
  chapter is joined (they are re-encoded on every render anyway).

## Config (.env)

Key settings: transcription primary/fallback/secondary providers, transcript QA
thresholds, `qa_review_enabled`, `qa_model`, LLM/provider credentials,
`default_content_profile`, `dry_run`, `max_episode_cost_usd`,
`episode_retention_days`, image/TTS/render providers,
`FAILOVER_*`, `NOTIFY_WHATSAPP_*`, `WEB_*` (dashboard login, see
`docs/dashboard-auth.md`), and YouTube OAuth paths. Profile YAML owns stage routing
and may override applicable `.env` values. Full list: `btcedu/config.py`.

Credentials never reach a log: `Settings` masks them in its own `repr`, and
`utils/secrets.install_log_redaction()` strikes the configured values out of
every log record (a library can quote a rejected key back in its error text).
The `tagesschau_tr` transcription stage normally uses OpenAI. A permanent
OpenAI credit-quota error walks the profile's fallback list in order:
`faster_whisper_github/large-v3-turbo` on a GitHub runner (~6 min per bulletin,
same provider class as local; see `docs/remote-render.md`), then local
`faster_whisper/small` (~45 min on the Pi). Other primary errors retain their
existing failure behavior.
Selective verification has its own profile-owned `transcription.secondary.fallback`:
on permanent OpenAI quota exhaustion, `tagesschau_tr` uses local
`faster_whisper/small` for the selected clips, without retrying the spent account.
`faster-whisper` and its compatible `av<19` are base runtime dependencies,
not optional speech-check requirements. Install the package with the same Python
that runs `btcedu`; an installation in a different virtualenv does not satisfy
the local verification fallback. `speechcheck` remains a compatibility extra.
It must not reuse the provider/model that produced the primary transcript
(local and GitHub faster-whisper count as the same provider). A matching primary,
a failed fallback, authentication errors and ordinary rate limits remain failures.
Successful regions retain their actual provider/model and billed cost.
Verification clamps audio ranges to the media duration but retains every selected
source segment ID and its text, including ASR tail repetitions timestamped past EOF.
Apply context padding after clamping the source timestamps: even a finding more
than one context window past EOF must use the final context window of real audio.
Never drop those findings or relax the nonempty `source_segment_ids` schema.

## Notifications and the roadmap coordinator

WhatsApp runs through the standalone `whatsapp-service` (Baileys linked device,
REST API, `/home/pi/services/whatsapp-service`, not in this repository).
`NOTIFY_WHATSAPP_ENABLED` switches the transport; automatic failure alerts
(failed stage, incomplete recording) go through `notify_service.send_alert()`
and are off with `NOTIFY_WHATSAPP_FAILURES=false`. The service swallows
transport errors and is skipped in dry-run mode; `btcedu notify-test` sends a
test message; `/whatsapp` shows the pairing QR code.

Every message in the owner's WhatsApp self-chat is handed to
`btcedu roadmap-chat inbound -- <text>` (service `coordinator` config, argv
only, no shell). `core/roadmap_agent.py` runs the `roadmap-lead` agent per
message in its own tmux session in the `../bitcoin-education-roadmap` worktree,
queues messages while a run is active, keeps one Copilot session for context
plus `data/roadmap-chat/memory.md` as long-term memory, and sends the final
answer back over WhatsApp. The dashboard page `/roadmap` shows the same chat
and a live per-agent activity panel (`GET /api/roadmap/activity`).

<!--
Documentation sync
Baseline: 999f4fd
Synced through: current working tree
Date: 2026-11-12
-->
