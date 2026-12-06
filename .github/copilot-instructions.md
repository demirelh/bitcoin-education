# btcedu — Copilot Instructions

Condensed companion to `CLAUDE.md`. The per-directory `CLAUDE.md` files
(`btcedu/core/`, `btcedu/models/`, `btcedu/services/`, `btcedu/web/`,
`btcedu/prompts/`, `tests/`) remain authoritative for details — do not duplicate
them here.

## Purpose

Automated pipeline that turns German news (currently the 20:00 ARD
tagesschau) into Turkish YouTube videos under the ALMANYA24 brand and feeds the
ALMANYA24 newsroom website. Python 3.12, Click CLI, Flask
dashboard, SQLAlchemy 2.0 + SQLite + FTS5, Pydantic settings. Runs on a
Raspberry Pi via systemd timers behind a Caddy reverse proxy.
Entry point: `btcedu = "btcedu.cli:cli"`.

## Repository Structure

- `btcedu/core/` — pipeline stages and orchestration (`pipeline.py`), plus
  `weather/` (deterministic weather visuals), `final_review.py`,
  `narration_lock.py`, `retention.py`, `regression_runner.py`
- `btcedu/services/` — external API wrappers behind Protocols
- `btcedu/models/` — SQLAlchemy models and Pydantic schemas
- `btcedu/profiles/` — profile YAML: stage routing, providers, gates
- `btcedu/prompts/` — versioned templates (YAML frontmatter + Jinja2)
- `btcedu/web/` — Flask dashboard (`api.py`, `static/app.js`)
- `btcedu/core/editorial/` — ALMANYA24 newsroom (claims, evidence, Turkish
  articles, website); daily run assembled in `scripts/almanya24_preview/`
- `btcedu/failover/` — external control plane, leases/fencing and node coordination
- `tests/` — pytest suite (~4420 tests)
- `docs/implementation/` — implementation notes and audits
- `docs/ROADMAP.md` — single planning file: goal, status, next steps

## Pipeline (v2)

```
download → transcribe → transcript_analyze → transcript_verify → correct →
transcript_qa → review_gate_transcript_qa → review_gate_1 → segment →
translate → adapt → review_gate_2 → chapterize → frameextract → imagegen →
review_gate_stock → tts → sceneplan → anchorgen → review_gate_anchor → render →
review_gate_3 → publish
```

v1 is legacy: stored v1 episodes keep a compatibility path, new v1 profiles are
not supported. All v2-only stages are guarded in `_run_stage()`.

## Planning

When asked where the project stands or how to continue, read `docs/ROADMAP.md`
and work from its "Nächste Schritte". Update its checkboxes and status log after
finishing an item.

## Coding Rules

- ruff-enforced: line length 100, select E/W/F/I/UP, ignore UP042
- SQLAlchemy 2.0 `Mapped[]` / `mapped_column()` with `Base` from `btcedu/db.py`
  (**exception**: `MediaAsset` uses its own `declarative_base()`)
- Timestamps via `_utcnow()` → `datetime.now(UTC)`
- Stage signature: `generate_X(session, episode_id, settings, force=False)` →
  result dataclass
- Stage functions are lazy-imported in `_run_stage()` to avoid circular imports
- Migrations: abstract `Migration` class, `MIGRATIONS` list, check-before-act
- Comment only what needs clarification; keep changes surgical

## Testing

- `pytest` (full), `pytest tests/test_pipeline.py -x -q` (targeted)
- **Never** call a real external API in a test — mock every provider
- `MediaAsset` tests must `create_all()` both metadata sets
- Lazy-imported functions must be patched at their **source** module
- `btcedu regression-run` replays recent episodes against a cloned DB and
  copied outputs; it never touches production data
- Failover tests use local Flask/SQLite fakes; never contact the production
  control plane

## Models & Providers

Provider choice is profile-owned, not hardcoded. LLM calls go through
`services/claude_service.call_claude()` (providers: `anthropic`, `openai`,
`github_models`, `copilot_cli`). `tagesschau_tr` routes primary generation
through Flux or Ideogram and uses Pexels as the terminal fallback; other
profiles may route among Flux, Ideogram, DALL-E, Gemini or Pexels. Empty imagegen
fallback searches try the same leading four, then two subject words (at most
three queries), retaining photo exclusions and crediting the successful query;
provider errors and exhausted searches still fail. Weather
cards are rendered deterministically (HTML/SVG + headless Chromium), never by
an image model. TTS uses ElevenLabs.
ElevenLabs may hold several accounts (`ELEVENLABS_API_KEY_FALLBACK`); the
next one is taken up only when the current plan reports its quota spent.
Generated takes are levelled to −15 LUFS before the noise check reads them and
before they are accepted — see the gotchas in `CLAUDE.md`. TTS has no reusable
take cache: intro, chapters and outro are synthesized as ordinary fresh parts.
Parts may be processed in parallel (`tts.parallel_takes`, provider cap
`tts.max_concurrent_requests`); output, manifest order and hashes are identical
to a serial run, and the cost budget is reserved before each call.

## Configuration

`.env` → `btcedu/config.py` (`Settings`, pydantic-settings). Profile YAML owns
stage routing and may override applicable `.env` values. Never invent settings —
verify against `btcedu/config.py` and the profile file.

## Idempotency

Every stage: SHA-256 content hash + provenance file, `.stale` markers for
downstream invalidation, partial recovery (skip unchanged chapters),
`PipelineRun` / `ContentArtifact` / `MediaAsset` records.
`render --force` still skips segments whose picture and audio are unchanged;
changed render settings invalidate them automatically via
`render/segments/.render_settings`.

Scheduled runs acquire the local pipeline lock, close orphaned `RUNNING`
`PipelineRun` rows after an unclean reboot, and resume from every durable v2
episode status. When failover is enabled, recorder/pipeline/publish work also
requires central leases with fencing tokens; uncertain `processing` or
`publishing` states fail closed until `btcedu failover-reconcile` resolves them.

## Review Gates

`has_approved_review()` / `has_pending_review()` pause the pipeline; gates
resume only when the **current** artifacts are approved, superseded reviews get
`ReviewStatus.SUPERSEDED`. `review_gate_transcript_qa` and `review_gate_2` can
be adjudicated automatically by an independent model when the profile enables
it. `review_gate_3` runs deterministic weather video checks and is fail-closed.
Automatic render approvals bind current video bytes. Publish retries after a
re-render rerun Gate 3 before a new approval; publish integrity checks stay strict.
Publish-only regression is dry-run, preserves stale approval hashes and resets
PUBLISHED to APPROVED only in its cloned database.

## Cost Guard

Cumulative episode cost is checked against `max_episode_cost_usd` before paid
calls. `settings.dry_run` must produce placeholders instead of API calls.

## External APIs & Secrets

Credentials come from `.env` / environment only. **Never** commit secrets, keys,
tokens, failover credential files or `auth/` session data, and never print them
in logs or output.
Two safeguards back this up: `Settings` masks credential fields in its own
`repr`, and `utils/secrets.install_log_redaction()` strikes the configured
values out of every log record — needed because a third-party library may
quote a rejected key back in its own error text.
External data that is not part of the approved narration (e.g. Open-Meteo
temperatures) must be attributed and excluded from claim validation.

## Ground Rules

- Do not hallucinate modules, CLI commands, settings or endpoints — verify them
  in the code before writing about them.
- Respect existing files and conventions; prefer minimal, targeted edits over
  rewrites or repository-wide modernization.
- Do not create parallel documentation or new agent-instruction systems.
- Pushes run `.githooks/pre-push`: every commit outside `docs/` needs the
  trailer `QA-Review: freigegeben`, set only after `qa-reviewer` approved it.

<!--
Documentation sync
Baseline: 999f4fd
Synced through: current working tree
Date: 2026-11-12
-->
