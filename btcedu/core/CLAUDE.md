# btcedu/core/ — Pipeline Stage Modules

Each v2 stage module follows the same pattern:

## Stage Implementation Pattern

1. **Function signature**: `generate_X(session, episode_id, settings, force=False)` -> result dataclass
2. **Guards**: check `episode.pipeline_version == 2`, check episode status, check `force`
3. **Idempotency**: SHA-256 content hash + provenance JSON file + `.stale` marker check
4. **Partial recovery**: skip unchanged chapters on re-run
5. **Cost guard**: cumulative episode cost vs `settings.max_episode_cost_usd`
6. **Dry-run**: `settings.dry_run` -> placeholders instead of API calls
7. **PipelineRun record**: stage, status, cost, timestamps (created at start, updated at end)
8. **ContentArtifact record**: artifact_type, model, prompt_hash
9. **MediaAsset record**: for media outputs (images, audio, video)
10. **Downstream invalidation**: write `.stale` files for dependent stages
11. **Error handling**: set `episode.error_message` on failure, clear it on success

## Key Modules

- `pipeline.py` — orchestration: `_V2_STAGES`, `_run_stage()` (lazy imports),
  `run_episode_pipeline()`, lease-aware `run_episode_pipeline_coordinated()`,
  `run_pending()`, `run_latest()`. Scheduled entry points close orphaned
  `RUNNING` rows only after taking `pipeline.lock`, then resume from the
  episode's durable status.
- `reviewer.py` — review CRUD: `create_review_task()`, `approve_review()`, `reject_review()`, `has_approved_review()`, `has_pending_review()`, `approve_stage_for_artifacts()`
- `qa_reviewer.py` — transcript/translation QA plus `adjudicate_quality_gate()` and `adjudicate_transcript_qa_gate()` (independent-model gate decisions, written to `gate_adjudication.json`)
- `translation_qa.py` — deterministic checks + LLM cascade, GREEN/RED gate, bounded targeted retries
- `adapter.py` — conditional per-story adaptation. Keep its returned-operation allowlist strict;
  `anchor_unify` selection checks Turkish markers and German first-person source markers because
  Turkish may encode first person only in verb or possessive suffixes. Prompt outputs must label
  only operations performed by the current call, not matching features inherited from translation.
- `narration_lock.py` — approved-narration invariant: `normalize_narration_text()`, `compose_chapter_narration()`, `check_narration_lock()`, plus deterministic repair of minor drift/truncation
- `final_review.py` — deterministic weather video checks at `review_gate_3` (asset exists, 1920x1080, segment resolution, blank/freeze/stale frames, narration coverage). Fail-closed: a crash blocks the gate.
- `retention.py` — `prune_expired_episodes()` (files + DB rows), called from `detector.py`. Honors `episode_retention_days` / profile `ingest.retention_days`.
- `regression_runner.py` — `run_recent_episode_regression()`: replays recent
  episodes against a cloned DB and copied outputs, never touching production
  data; `btcedu regression-run --only-stage` can isolate any stage in the
  profile pipeline, while multi-stage runs stop after chapterize. Its temporary
  workspace lives under `outputs_dir/.regression-workspaces`, not the small
  system `/tmp` tmpfs used on the Raspberry Pi.
  Rebinding paths preserves stale approval hashes; publish-only replay forces
  dry-run and resets PUBLISHED to APPROVED only in the cloned database.
- `copilot_fix.py` — `start_copilot_fix()`: one-shot autonomous repair of a failed stage in a detached tmux session (`copilotfix`). Called from the failure branch of `run_episode_pipeline()`, at most once per distinct error (marker `provenance/copilot_fixes.json`), never in dry-run and disabled via `copilot_auto_fix_enabled`
- `weather/` — deterministic Tagesschau weather subsystem: `detector.py` (is this a weather chapter?), `extractor.py` (claims from approved narration), `scene_planner.py`, `renderer.py` (HTML/SVG → headless Chromium → PNG/MP4), `validator.py` (claims must be narration-backed), `models.py`, `lexicon.py`, `dates.py` (absolute Turkish date labels), `cities.py` (map projection), `templates/`, `assets/`
- `image_generator.py` — per-chapter pictures. On a provider error the chapter is retried with the profile's `fallback_provider`; if it still has no file the stage **fails** instead of writing a `*_failed.png` entry. The failure is re-classified from the underlying provider error (via `classify_error()`) instead of being hardcoded to `server_error`: a 401/403 from every configured provider is reported as `auth_error` ("Check .env for correct API keys") and a 402 as `quota_exhausted` ("Add credits"), not as a transient error that auto-resolves, and the per-chapter error text is included in the message. When chapters fail for different reasons, an actionable credential/billing category outranks an `unknown` one. Manifest and provenance are written first, so a rerun regenerates only the missing chapters (`_chapters_needing_regen`). A free-media chapter still gets its presenter-block pictures; a block whose
  generation fails falls back to Pexels, searched with the subject words of its English image
  prompt (`_stock_query_from_prompt`) and excluding photos the chapter already shows.
  With `imagegen.vision_check.enabled` (`tagesschau_tr`), every Pexels pick (chapter and
  presenter block) is first judged by a vision model (`image_relevance.py`, prompt
  `image_relevance.md`, one call per pick judging up to `max_candidates` downscaled photos
  against the chapter title/narration/beat text). Rejected photos (wrong-country cues such as
  US "VOTE" stickers, wrong event type, readable text) are skipped and listed under
  `metadata.relevance_check` in the manifest; if all are rejected the next shorter query is
  tried, then the unchecked first result is kept with a warning. API errors and dry-run fail
  open. `stock_images.rank_candidates` applies the same switch to the ranked selection.
  Person chapters alternate presenter blocks: even blocks get a further real photo of the
  person (`media_collection.depicted_photos`: Commons files whose structured data depicts
  them (P180), one per occasion, <= 10 years old, group shots last), odd blocks the topic.
  No Commons file is shown twice per episode (`shown_free`). When the headline/summary
  names two curated people, `free_media.fit_pair` shows both side by side and credits both.
  These photos come from the local mirror `data/media-library` (`media_library.py`, git-ignored),
  not from Commons during a broadcast. `btcedu media-sync` (nightly `btcedu-media-sync.timer`)
  re-lists every collection entry, downloads new files, drops vanished/no-longer-cleared ones and
  resumes with the longest-unsynced entry after a Commons 429. An entry the library has never
  seen is mirrored live once (`free_media._library_photos`).
- Imagegen fallback failures retain the terminal provider's error, not the original
  Flux/Ideogram refusal. An exhausted Pexels search timeout is reported as `network`,
  not as the earlier Flux `quota_exhausted`; Pexels retries transport failures within
  its existing three-attempt search budget.
  Empty fallback searches try the same leading four, then two subject words
  (at most three queries); each query retains photo exclusions, and the manifest
  records the successful query. HTTP/transport errors are not query misses;
  exhausted searches still fail rather than substituting an unrelated picture.
- `stock_images.py` (60KB) — Pexels stock search, intent extraction, ranking, candidate finalization
- `renderer.py` — ffmpeg: per-chapter segments -> concat -> draft.mp4, intro/topic-intro
  cards, ticker. A studio scene plan is ignored while `anchor_enabled=false`,
  preserving the chapter renderer without requiring studio or avatar artifacts;
  reporter-only scene plans remain valid. Animated weather videos are generated
  during render from the actual TTS duration and must be admitted to the render
  guard by exact path after successful creation; never widen the guard to all of
  `images/`.
  Ken Burns (`render.ken_burns_enabled`, `ken_burns_zoom_ratio`) moves only `b_roll`
  photographs, never cards, weather or deterministic graphics. It uses the sub-pixel
  `perspective` filter (zoompan juddered); shots over 14 s loop through six framings,
  one every 10 s, with a fixed-size expression. Costs ~10 fps on the Pi.
- `key_facts.py` — on-screen key facts card (profile `render.key_facts_enabled`).
  The script stage proposes 2-4 `key_facts` per story; only spans found verbatim
  in the chapter narration survive (chapterize and again at render). Each item is
  timed to its first spoken word via the TTS `word_timings`; `shot_overlays()`
  carries the card across beat/scene cuts while the lower third stays on shot 0.
  The opening chapter gets a `rundown` overlay ("BUGÜN"): chapterize finds each
  story's teaser verbatim in the opening narration (`key_facts.rundown()`), shows
  its headline when the teaser is spoken, centred over a dimmed title card.
  `render.topic_strip_enabled` adds a row of all topics (non-bumper chapters) along
  the top edge with the current one highlighted; it spans every shot of a chapter
  and is left off weather cards, whose header occupies that edge.
- `location_map.py` — `render.location_map_enabled`: a small Germany map (Natural Earth
  outline) marking the city a `b_roll` chapter is about, top-left for 7 s from its first
  spoken mention. Cities come from `data/de_cities.tsv` (GeoNames, >= 50k, CC BY 4.0;
  variants kept only if they start like the name). A headline city wins; otherwise the
  first city in the first 80 words that the previous chapter did not name; Berlin only
  from the headline. The PNG is an extra looped ffmpeg input under `render/maps/`,
  which also makes `publisher._image_credits` add the GeoNames credit.
- `frame_editor.py` — Gemini 2.0 Flash frame editing for tagesschau episodes (translates German text overlays to Turkish)
- `tts.py` — fresh per-part ElevenLabs synthesis (no reusable take cache),
  750-character provider chunks, −15 LUFS normalization before quality checks,
  adaptive per-voice retry ceilings and a profile-owned hard stage budget;
  optional parallel parts (`tts.parallel_takes`) with order-independent output
  and cost reservation before each provider call
- `publisher.py` — upload safety checks, timeline-based chapters and
  test/production target separation. A current artifact-bound `translation_qa`
  approval covers a non-green gate and its open critical findings without
  rewriting their lifecycle statuses; gate/narration edits invalidate approval.
  Automatic render approvals are artifact-bound. Pipeline publish retries after
  a re-render rerun Gate 3's input/weather checks before recording a new approval,
  leaving the old approval and publisher integrity checks unchanged.
  Successful PublishJobs are idempotent per
  target; test uploads stay private/independent, while production persists the
  YouTube ID before fallible central reconciliation. An `UPLOADING` job without
  an ID is reconciliation-required and blocks automatic retry.
- `news_thumbnail.py` — free, deterministic 1280x720 JPEG thumbnail
  (`youtube.thumbnail: news_frame`): a mid-scene presenter frame of the lead story
  from `draft.mp4`, its headline (Turkish upper case) on a dark brand panel, brand
  mark and date; text stays left, clear of the duration badge. Cached in
  `render/thumbnail.jpg` + `.json` by inputs. The publisher builds it after the
  safety checks; a failure only drops the thumbnail. Other profiles keep the
  legacy `images/<first chapter>.png` lookup.
- `../failover/coordination.py` — canonical broadcast IDs, heartbeat checks and
  renewable pipeline/publish `LeaseGuard`s

## Common Tasks

- **Adding a new stage**: follow the pattern in `tts.py` (cleanest example), add to `_V2_STAGES` in pipeline.py
- **Fixing a stage**: always clear `episode.error_message = None` on success path
- **Pipeline debugging**: check `PipelineRun` records, `episode.error_message`, `episode.retry_count`
- **HeyGen `fill order` timeout**: inspect `data/heygen/debug/*-fill-order.*`.
  The Avatar 6 promotion can cover `Erstellen`; web ordering dismisses it with
  `Aktuelle Modelle beibehalten` without changing the engine. A browser action
  timeout here is not evidence that the Pi lost its network connection.
- **HeyGen web template timeout**: inspect `data/heygen/debug/*-check-template.txt`.
  The cloned editor may be blank or show its avatar panel before the engine
  control is ready (2026-12-24 side-camera capture). Web ordering reloads that
  same draft once in either case, then checks its configured engine again.
  Persistent readiness failures and unexpected nonempty pages fail closed;
  this recovery never clones another draft or submits a paid order twice.
- **Local transcription**: `faster_whisper` is a supported provider and needs no
  API key. Profiles still route transcription; `tagesschau_tr` uses OpenAI as
  primary and as the independent suspicious-segment verifier. When the primary
  reports exhausted credits, `transcription.fallback` (a list) is tried in
  order: `large-v3-turbo` on a GitHub runner (`core/remote_transcribe.py`),
  then local `faster_whisper/small`.
- **Verification quota fallback**: `transcription.secondary.fallback` is separate
  from the primary fallback list. `tagesschau_tr` uses local `faster_whisper/small`
  for bounded suspicious clips only after permanent OpenAI quota exhaustion.
  `faster-whisper` and `av<19` are base dependencies; they must be installed in
  the Python environment running the pipeline, not merely another virtualenv.
  The switch stays active for the remaining clips; completed regions keep their
  cost and provider/model. Never use the primary transcript's actual provider/model
  as the fallback (local/GitHub faster-whisper are equivalent); fail closed instead.
  Authentication/rate-limit errors and fallback failures still fail the stage.
- **Verification EOF bounds**: ASR may repeat tail segments past the audio duration.
  Clamp original/clip ranges, but retain all selected source IDs and their primary text
  when expanding merged regions. Add context after clamping the source timestamps,
  so findings more than a context window past EOF use the final real audio window.
  Out-of-range text must still be compared, not silently dropped; without context,
  a region wholly past EOF still fails explicitly.
- **Reboot debugging**: a stage writes and commits its `RUNNING` row before
  work; retry summaries aggregate all attempts instead of showing only the last
- **Failover debugging**: `processing`/`publishing` are intentionally
  fail-closed. Do not delete records or bypass leases; use the authenticated
  `btcedu failover-reconcile` operator command after determining the outcome.
- **Cost extraction**: `run_episode_pipeline()` parses cost from `StageResult.detail` (splits on `$`)
- **Failure notifications**: a failed stage calls `services/notify_service.notify_stage_failure()`; notification errors are swallowed and must never affect the run
- **Structured translation output**: keep strict schema validation after the
  translator's `json_repair` fallback; malformed quoting may be repaired, but
  structurally or factually invalid story translations must still fail.
  A Copilot response containing only `******` is redacted, not malformed JSON.
  Use the profile's enabled `translate.validation_adjudication` route for the
  existing bounded retry, requesting a fresh translation with the explicit
  `StoryTranslationOutput` JSON schema (metadata arrays contain strings), and
  the same identity, factual and budget checks. Never recover masked content from CLI
  session files or let the independent retry adjudicate its own factual risks.
  Without that route, repeated redaction remains a loud failure.
- **Automatic repair**: the failure branch calls `_trigger_automatic_copilot_fix()`,
  which launches one `gpt-6.1-sol` repair in tmux. The error fingerprint is
  persisted before launch, so the same failure is never retried automatically,
  and a launch error is logged but never replaces the reported stage failure.
  Before any automatic or manually triggered Copilot fix may be committed,
  pushed or resumed, the affected stage must pass
  `btcedu regression-run --only-stage` against the three most recent episodes
  of the same profile in the isolated regression workspace.
- **Imagegen regression selection**: an `--only-stage imagegen` replay selects
  the most recent profile episodes that have `chapters.json`; episodes that
  never reached chapterize cannot validate imagegen and are excluded.
- **Copilot model ids expire**: GitHub retires ids without notice and the CLI
  then aborts with `Model "..." from --model flag is not available`, failing the
  stage. The active producer default is `claude-sonnet-5.5`. Verify any new id in
  `.env`, `config.py` or a profile with
  `copilot --model <id> -p ok` before committing it.

<!--
Documentation sync
Baseline: d1b4676
Synced through: current working tree
Date: 2026-08-22
-->
