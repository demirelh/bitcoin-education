import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

import click

from btcedu.config import get_settings
from btcedu.db import get_session_factory, init_db
from btcedu.models.episode import Episode, EpisodeStatus

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

# Exit code contract shared by the deterministic/zero-cost QA commands
# (transcript-analyze, transcript-verify, transcript-qa, translation-qa):
#   0 = every requested episode was processed with no RED/blocking finding
#   1 = at least one episode raised an execution error (bad input, missing
#       artifact, API failure, etc.) — this always takes priority over 2
#   2 = no execution errors, but at least one episode produced a RED /
#       blocking QA finding. This is a valid, script-detectable operational
#       result (not a bug), distinct from a command execution failure.
EXIT_OK = 0
EXIT_EXECUTION_FAILURE = 1
EXIT_QA_BLOCKED = 2


def _qa_exit_code(*, has_failure: bool, has_blocking: bool) -> int:
    """Resolve the shared QA-command exit code from accumulated flags."""
    if has_failure:
        return EXIT_EXECUTION_FAILURE
    if has_blocking:
        return EXIT_QA_BLOCKED
    return EXIT_OK


@click.group()
@click.pass_context
def cli(ctx: click.Context) -> None:
    """btcedu - Bitcoin Education Automation Pipeline"""
    ctx.ensure_object(dict)

    # Don't initialize database during resilient parsing (help, completion)
    if ctx.resilient_parsing:
        return

    try:
        # Allow tests to inject settings and session_factory via ctx.obj
        if "settings" not in ctx.obj:
            settings = get_settings()
            ctx.obj["settings"] = settings
        else:
            settings = ctx.obj["settings"]

        # Before anything can log: a library that rejects a credential tends
        # to quote it back in its own error text, and that text lands on disk.
        from btcedu.utils.secrets import install_log_redaction

        install_log_redaction(settings)

        if "session_factory" not in ctx.obj:
            init_db(settings.database_url)
            ctx.obj["session_factory"] = get_session_factory(settings.database_url)

            # Check for pending migrations on CLI startup
            _check_pending_migrations(ctx.obj["session_factory"])
    except Exception as e:
        # If database initialization fails during help display, store the error
        # The actual command will fail properly if it tries to access the database
        # This allows --help to work even when the database is unavailable
        import sqlalchemy.exc

        if isinstance(e, (sqlalchemy.exc.OperationalError, sqlalchemy.exc.DatabaseError)):
            ctx.obj["db_init_error"] = e
        else:
            # Re-raise non-database errors
            raise


def _check_pending_migrations(session_factory):
    """Check and warn if there are pending migrations."""
    session = session_factory()
    try:
        from btcedu.migrations import get_pending_migrations

        pending = get_pending_migrations(session)
        if pending:
            migration_list = ", ".join(m.version for m in pending)
            logging.warning(f"⚠ Database migration required. Pending: {migration_list}")
            logging.warning("  Run: btcedu migrate")
    except Exception:
        # Silently ignore errors during migration check
        # (e.g., if schema_migrations table doesn't exist yet)
        pass
    finally:
        session.close()


@cli.command()
@click.option(
    "--profile",
    default=None,
    help="Content profile to assign to newly detected episodes.",
)
@click.option(
    "--channel",
    "channel_name",
    default=None,
    help="Channel name from DB to detect from (uses that channel's RSS URL).",
)
@click.option(
    "--all-channels",
    "all_channels",
    is_flag=True,
    default=False,
    help="Detect from every active channel using each channel's own profile and title filter.",
)
@click.pass_context
def detect(
    ctx: click.Context, profile: str | None, channel_name: str | None, all_channels: bool
) -> None:
    """Check feed for new episodes and insert into DB."""
    from btcedu.core.detector import detect_all_active_channels, detect_episodes
    from btcedu.models.channel import Channel

    settings = ctx.obj["settings"]
    # If --profile specified, temporarily override default_content_profile
    if profile:
        settings = settings.model_copy(update={"default_content_profile": profile})
    session = ctx.obj["session_factory"]()
    try:
        if all_channels:
            result = detect_all_active_channels(session, settings)
            click.echo(f"Found: {result.found}  New: {result.new}  Total in DB: {result.total}")
            return
        feed_url_override = None
        if channel_name:
            ch = session.query(Channel).filter(Channel.name == channel_name).first()
            if not ch:
                raise click.ClickException(f"Channel '{channel_name}' not found in DB.")
            if not ch.rss_url:
                raise click.ClickException(f"Channel '{channel_name}' has no RSS URL configured.")
            feed_url_override = ch.rss_url
        result = detect_episodes(session, settings, feed_url=feed_url_override)
        click.echo(f"Found: {result.found}  New: {result.new}  Total in DB: {result.total}")
    finally:
        session.close()


@cli.command()
@click.option("--max", "max_count", type=int, default=None, help="Max new episodes to insert.")
@click.option(
    "--since",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    default=None,
    help="Only videos published on or after YYYY-MM-DD.",
)
@click.option(
    "--until",
    "until_date",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    default=None,
    help="Only videos published on or before YYYY-MM-DD.",
)
@click.option(
    "--dry-run", is_flag=True, default=False, help="Print what would be inserted, don't write."
)
@click.pass_context
def backfill(
    ctx: click.Context,
    max_count: int | None,
    since: datetime | None,
    until_date: datetime | None,
    dry_run: bool,
) -> None:
    """Import full YouTube channel history via yt-dlp.

    Unlike 'detect' (which reads the RSS feed limited to ~15 videos),
    this command uses yt-dlp to list ALL videos from the channel.
    """
    from btcedu.core.detector import backfill_episodes

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    try:
        result = backfill_episodes(
            session,
            settings,
            max_count=max_count,
            since=since.date() if since else None,
            until=until_date.date() if until_date else None,
            dry_run=dry_run,
        )
        prefix = "[dry-run] " if dry_run else ""
        click.echo(f"{prefix}Found: {result.found}  New: {result.new}  Total in DB: {result.total}")
    except Exception as e:
        click.echo(f"Backfill failed: {e}", err=True)
        sys.exit(1)
    finally:
        session.close()


@cli.command()
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) to download (repeatable).",
)
@click.option("--force", is_flag=True, default=False, help="Re-download even if file exists.")
@click.pass_context
def download(ctx: click.Context, episode_ids: tuple[str, ...], force: bool) -> None:
    """Download audio for specified episodes."""
    from btcedu.core.detector import download_episode

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    try:
        for eid in episode_ids:
            try:
                path = download_episode(session, eid, settings, force=force)
                click.echo(f"[OK] {eid} -> {path}")
            except Exception as e:
                click.echo(f"[FAIL] {eid}: {e}", err=True)
    finally:
        session.close()


@cli.command()
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) to transcribe (repeatable).",
)
@click.option("--force", is_flag=True, default=False, help="Re-transcribe even if file exists.")
@click.pass_context
def transcribe(ctx: click.Context, episode_ids: tuple[str, ...], force: bool) -> None:
    """Transcribe audio for specified episodes via Whisper API."""
    from btcedu.core.transcriber import transcribe_episode

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    try:
        for eid in episode_ids:
            try:
                path = transcribe_episode(session, eid, settings, force=force)
                click.echo(f"[OK] {eid} -> {path}")
            except Exception as e:
                click.echo(f"[FAIL] {eid}: {e}", err=True)
    finally:
        session.close()


@cli.command(name="transcript-analyze")
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) whose transcript should be analyzed (repeatable).",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Re-analyze even if the deterministic artifact is current.",
)
@click.pass_context
def transcript_analyze(
    ctx: click.Context,
    episode_ids: tuple[str, ...],
    force: bool,
) -> None:
    """Flag suspicious transcript segments without external API calls.

    Deterministic and zero-cost: no simulate-only mode is offered because
    there are no external calls or spend to simulate — every run does the
    same (free) work whether or not you inspect the result first.

    Exit codes: 0 GREEN/YELLOW, 1 an episode failed to process, 2 no
    failures but at least one episode has a RED (critical) finding.
    """
    from btcedu.core.transcript_analyzer import analyze_transcript

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    has_failure = False
    has_blocking = False
    try:
        for episode_id in episode_ids:
            try:
                result = analyze_transcript(
                    session,
                    episode_id,
                    settings,
                    force=force,
                )
                if result.skipped and result.reason != "already current":
                    click.echo(f"[SKIP] {episode_id} -> {result.reason}")
                    continue
                status = (
                    "RED"
                    if result.critical_count
                    else "YELLOW"
                    if result.suspicious_count
                    else "GREEN"
                )
                if status == "RED":
                    has_blocking = True
                click.echo(
                    f"[{status}] {episode_id} -> "
                    f"{result.suspicious_count}/{result.segment_count} suspicious "
                    f"({result.critical_count} critical) "
                    "cost=$0.0000 (deterministic, zero-cost)"
                )
            except Exception as exc:
                click.echo(f"[FAIL] {episode_id}: {exc}", err=True)
                has_failure = True
    finally:
        session.close()

    exit_code = _qa_exit_code(has_failure=has_failure, has_blocking=has_blocking)
    if exit_code:
        sys.exit(exit_code)


@cli.command(name="transcript-verify")
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) whose suspicious transcript regions should be verified.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Re-verify even if the verification artifact is current.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Resolve regions and limits without ffmpeg or external API calls.",
)
@click.pass_context
def transcript_verify(
    ctx: click.Context,
    episode_ids: tuple[str, ...],
    force: bool,
    dry_run: bool,
) -> None:
    """Verify selected transcript regions with the secondary ASR provider.

    --dry-run resolves regions and cost limits without making the (billed)
    secondary-provider calls, since this stage does external API calls
    unlike transcript-analyze/-qa and translation-qa.

    Exit codes: 0 GREEN, 1 an episode failed to process, 2 no failures but
    at least one episode has a RED (critical mismatch) finding.
    """
    from btcedu.core.transcript_verifier import verify_transcript

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    has_failure = False
    has_blocking = False
    try:
        for episode_id in episode_ids:
            try:
                result = verify_transcript(
                    session,
                    episode_id,
                    settings,
                    force=force,
                    dry_run=dry_run,
                )
                if result.skipped and result.reason != "already current":
                    click.echo(f"[SKIP] {episode_id} -> {result.reason}")
                    continue
                status = "RED" if result.critical_count else "GREEN"
                if status == "RED":
                    has_blocking = True
                click.echo(
                    f"[{status}] {episode_id} -> {result.regions_checked} regions "
                    f"({result.critical_count} critical, cost=${result.cost_usd:.4f})"
                )
            except Exception as exc:
                click.echo(f"[FAIL] {episode_id}: {exc}", err=True)
                has_failure = True
    finally:
        session.close()

    exit_code = _qa_exit_code(has_failure=has_failure, has_blocking=has_blocking)
    if exit_code:
        sys.exit(exit_code)


@cli.command(name="transcript-qa")
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) whose corrected transcript should be evaluated.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Re-evaluate even if the transcript QA artifact is current.",
)
@click.pass_context
def transcript_qa(
    ctx: click.Context,
    episode_ids: tuple[str, ...],
    force: bool,
) -> None:
    """Evaluate transcript uncertainty and display blocking findings.

    Deterministic and zero-cost: no simulate-only mode is offered because
    there are no external calls or spend to simulate.

    Exit codes: 0 GREEN/YELLOW, 1 an episode failed to process, 2 no
    failures but at least one episode is RED/blocked (the same signal that
    would create a review_gate_transcript_qa task) and needs a human look
    before the pipeline continues.
    """
    from btcedu.core.transcript_qa import evaluate_transcript_qa, load_transcript_qa

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    has_failure = False
    has_blocking = False
    try:
        for episode_id in episode_ids:
            try:
                result = evaluate_transcript_qa(
                    session,
                    episode_id,
                    settings,
                    force=force,
                )
                document = load_transcript_qa(settings, episode_id)
                if result.skipped and not document:
                    click.echo(f"[SKIP] {episode_id} -> {result.reason}")
                    continue
                if result.blocked:
                    has_blocking = True
                summary = (document or {}).get("summary", {})
                click.echo(
                    f"[{result.status.upper()}] {episode_id} -> "
                    f"{'BLOCKED' if result.blocked else 'auto-continue'} "
                    f"(critical={summary.get('critical_count', 0)}, "
                    f"major={summary.get('major_count', 0)}, "
                    f"minor={summary.get('minor_count', 0)}, "
                    f"blocking={summary.get('blocking_count', 0)}, "
                    "cost=$0.0000 (deterministic, zero-cost))"
                )
                for finding in (document or {}).get("findings", []):
                    if not finding.get("blocking"):
                        continue
                    start = finding.get("start_seconds", 0)
                    end = finding.get("end_seconds", 0)
                    segment_ids = ", ".join(finding.get("segment_ids", []))
                    click.echo(
                        f"  - {finding.get('severity', '').upper()} "
                        f"{finding.get('category')} [{segment_ids}] "
                        f"{start:.1f}-{end:.1f}s: {finding.get('message', '')}"
                    )
            except Exception as exc:
                click.echo(f"[FAIL] {episode_id}: {exc}", err=True)
                has_failure = True
    finally:
        session.close()

    exit_code = _qa_exit_code(has_failure=has_failure, has_blocking=has_blocking)
    if exit_code:
        sys.exit(exit_code)


@cli.command(name="translation-qa")
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) whose story translation should be checked.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Re-evaluate even if the deterministic translation QA artifact is current.",
)
@click.pass_context
def translation_qa(
    ctx: click.Context,
    episode_ids: tuple[str, ...],
    force: bool,
) -> None:
    """Run zero-cost deterministic translation quality checks.

    Deterministic and zero-cost: no simulate-only mode is offered because
    there are no external calls or spend to simulate.

    Exit codes: 0 GREEN/YELLOW, 1 an episode failed to process, 2 no
    failures but at least one episode is RED and should be reviewed before
    the translation is trusted downstream.
    """
    from btcedu.core.translation_qa import load_translation_qa, run_translation_qa

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    has_failure = False
    has_blocking = False
    try:
        for episode_id in episode_ids:
            try:
                result = run_translation_qa(
                    session,
                    episode_id,
                    settings,
                    force=force,
                )
                document = load_translation_qa(settings, episode_id)
                if result.skipped and not document:
                    click.echo(f"[SKIP] {episode_id} -> {result.reason}")
                    if result.reason != "translation QA disabled by profile":
                        has_failure = True
                    continue
                if result.status == "red":
                    has_blocking = True
                summary = (document or {}).get("summary", {})
                click.echo(
                    f"[{result.status.upper()}] {episode_id} -> "
                    f"(critical={summary.get('critical_count', 0)}, "
                    f"major={summary.get('major_count', 0)}, "
                    f"minor={summary.get('minor_count', 0)}, "
                    f"info={summary.get('info_count', 0)}, "
                    "cost=$0.0000 (deterministic, zero-cost))"
                )
                for finding in (document or {}).get("findings", []):
                    click.echo(
                        f"  - {finding.get('severity', '').upper()} "
                        f"{finding.get('category')} "
                        f"[{finding.get('story_id') or 'document'}]: "
                        f"{finding.get('explanation', '')}"
                    )
            except Exception as exc:
                click.echo(f"[FAIL] {episode_id}: {exc}", err=True)
                has_failure = True
    finally:
        session.close()

    exit_code = _qa_exit_code(has_failure=has_failure, has_blocking=has_blocking)
    if exit_code:
        sys.exit(exit_code)


@cli.command()
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    help="Episode ID(s) to process (repeatable). If omitted, processes all pending episodes.",
)
@click.option("--force", is_flag=True, default=False, help="Force re-run of completed stages.")
@click.option(
    "--profile",
    default=None,
    help="Only process episodes with this content profile (when no --episode-id given).",
)
@click.pass_context
def run(ctx: click.Context, episode_ids: tuple[str, ...], force: bool, profile: str | None) -> None:
    """Run the full pipeline for specific or all pending episodes."""
    from btcedu.core.pipeline import run_episode_pipeline_coordinated, write_report
    from btcedu.core.runlock import PipelineBusyError, pipeline_lock
    from btcedu.services.failover_service import FailoverExecutionRejected

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    try:
        if episode_ids:
            episodes = session.query(Episode).filter(Episode.episode_id.in_(episode_ids)).all()
        else:
            q = (
                session.query(Episode)
                .filter(
                    Episode.status.in_(
                        [
                            EpisodeStatus.NEW,
                            EpisodeStatus.DOWNLOADED,
                            EpisodeStatus.TRANSCRIBED,
                            EpisodeStatus.CORRECTED,
                            EpisodeStatus.SEGMENTED,
                            EpisodeStatus.TRANSLATED,
                            EpisodeStatus.ADAPTED,
                            EpisodeStatus.CHAPTERIZED,
                            EpisodeStatus.IMAGES_GENERATED,
                            EpisodeStatus.TTS_DONE,
                            EpisodeStatus.SCENE_PLANNED,
                            EpisodeStatus.RENDERED,
                            EpisodeStatus.APPROVED,
                        ]
                    )
                )
                .order_by(Episode.published_at.asc())
            )
            if profile:
                q = q.filter(Episode.content_profile == profile)
            episodes = q.all()

        if not episodes:
            click.echo("No episodes to process.")
            return

        has_failure = False
        try:
            # Two concurrent runs share one SQLite database, and a long stage
            # holds its write transaction open for minutes; the second run then
            # dies with "database is locked" mid-stage, after it has already
            # paid for the API calls of that stage. The batch entrypoints take
            # this lock for exactly that reason, and a manual run collides with
            # the autostart timer just as badly.
            with pipeline_lock(settings):
                for ep in episodes:
                    click.echo(f"Processing: {ep.episode_id} ({ep.title})")
                    try:
                        report = run_episode_pipeline_coordinated(
                            session, ep, settings, force=force
                        )
                    except FailoverExecutionRejected as exc:
                        click.echo(f"  -> SKIP: {exc}")
                        continue
                    write_report(report, settings.reports_dir)

                    for sr in report.stages:
                        if sr.status == "success":
                            click.echo(f"  {sr.stage}: {sr.detail} ({sr.duration_seconds:.1f}s)")
                        elif sr.status == "failed":
                            click.echo(f"  {sr.stage}: FAILED - {sr.error}", err=True)

                    if report.success:
                        click.echo(f"  -> OK (${report.total_cost_usd:.4f})")
                    else:
                        click.echo(f"  -> FAILED: {report.error}", err=True)
                        has_failure = True
        except PipelineBusyError as exc:
            raise click.ClickException(f"Pipeline busy: {exc}") from exc

        if has_failure:
            sys.exit(1)
    finally:
        session.close()


@cli.command(name="failover-heartbeat")
@click.option("--json-output", is_flag=True, default=False, help="Print the raw JSON response.")
@click.pass_context
def failover_heartbeat_cmd(ctx: click.Context, json_output: bool) -> None:
    """Send one node heartbeat to the external failover control plane."""
    from btcedu.services.failover_service import (
        FailoverControlPlaneClient,
        build_node_health,
        failover_boot_id,
        load_failover_client_config,
    )
    from btcedu.version import get_git_commit

    settings = ctx.obj["settings"]
    if load_failover_client_config(settings) is None:
        click.echo("Failover disabled.")
        return

    session = ctx.obj["session_factory"]()
    try:
        client = FailoverControlPlaneClient.from_settings(settings)
        result = client.heartbeat(
            boot_id=failover_boot_id(),
            git_commit=get_git_commit(),
            health=build_node_health(settings, session),
        )
    finally:
        session.close()

    payload = {
        "mode": result.mode.value,
        "effective_owner_role": (
            result.effective_owner_role.value if result.effective_owner_role else None
        ),
        "effective_owner_node": result.effective_owner_node,
        "eligible": result.eligible,
    }
    if json_output:
        click.echo(json.dumps(payload, ensure_ascii=False))
        return
    owner = payload["effective_owner_role"] or "none"
    if payload["effective_owner_node"]:
        owner = f"{owner}/{payload['effective_owner_node']}"
    click.echo(
        f"mode={payload['mode']} owner={owner} eligible={'yes' if payload['eligible'] else 'no'}"
    )


@cli.command(name="failover-reconcile")
@click.option(
    "--resource",
    required=True,
    help="Lease resource, e.g. pipeline:profile/edition/date.",
)
@click.option(
    "--resolution",
    required=True,
    type=click.Choice(["retry", "completed"], case_sensitive=False),
    help="Operator resolution to record.",
)
@click.option(
    "--status",
    default=None,
    help=(
        "Optional reconciled status override. Defaults to failed/publish_failed for retry and "
        "completed/published for completed."
    ),
)
@click.option(
    "--youtube-id",
    default=None,
    help="YouTube video id required when reconciling a published result.",
)
@click.option("--json-output", is_flag=True, default=False, help="Print the raw JSON response.")
@click.pass_context
def failover_reconcile_cmd(
    ctx: click.Context,
    resource: str,
    resolution: str,
    status: str | None,
    youtube_id: str | None,
    json_output: bool,
) -> None:
    """Reconcile an uncertain failover broadcast status.

    Examples:

        btcedu failover-reconcile --resource pipeline:tagesschau_tr/2000/2026-08-22 \
            --resolution retry
        btcedu failover-reconcile --resource publish:tagesschau_tr/2000/2026-08-22 \
            --resolution completed --status published --youtube-id YT123
    """
    from btcedu.services.failover_service import (
        FailoverControlPlaneClient,
        FailoverError,
        failover_enabled,
        load_failover_operator_config,
    )

    settings = ctx.obj["settings"]
    if not failover_enabled(settings):
        raise click.ClickException("Failover is disabled")
    if load_failover_operator_config(settings) is None:
        raise click.ClickException("No failover operator token is configured")

    try:
        payload = FailoverControlPlaneClient.operator_from_settings(settings).reconcile_broadcast(
            resource=resource,
            resolution=resolution,
            status=status,
            youtube_id=youtube_id,
        )
    except FailoverError as exc:
        raise click.ClickException(str(exc)) from exc

    if json_output:
        click.echo(json.dumps(payload, ensure_ascii=False))
        return

    summary = (
        f"resource={payload.get('resource')} resolution={resolution} "
        f"status={payload.get('status')} fencing={payload.get('fencing_token')}"
    )
    if payload.get("youtube_id"):
        summary = f"{summary} youtube_id={payload['youtube_id']}"
    click.echo(summary)


@cli.command(name="regression-run")
@click.option(
    "--from-stage",
    required=True,
    help="Stage to rerun; multi-stage execution stops after chapterize.",
)
@click.option(
    "--only-stage",
    is_flag=True,
    help="Run only --from-stage; supports any stage in the profile pipeline.",
)
@click.option("--profile", default="tagesschau_tr", show_default=True)
@click.option("--count", default=3, show_default=True, type=click.IntRange(min=1))
@click.pass_context
def regression_run(
    ctx: click.Context,
    from_stage: str,
    only_stage: bool,
    profile: str,
    count: int,
) -> None:
    """Run recent episodes against isolated copies of their data."""
    from btcedu.core.regression_runner import run_recent_episode_regression

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    try:
        result = run_recent_episode_regression(
            session,
            settings,
            from_stage=from_stage,
            profile=profile,
            count=count,
            only_stage=only_stage,
        )
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        session.close()

    click.echo("Episodes: " + ", ".join(result.episode_ids))
    failed = False
    for stage in result.stages:
        stage_results = [item for item in result.results if item.stage == stage]
        if not stage_results:
            continue
        click.echo(f"\n{stage}:")
        for item in stage_results:
            marker = "OK" if item.status != "failed" else "FAIL"
            click.echo(f"  [{marker}] {item.episode_id}: {item.detail}")
            failed = failed or item.status == "failed"
        if failed:
            break

    if failed:
        raise click.ClickException("3-episode regression failed")
    if only_stage:
        click.echo(f"\nRegression passed for {from_stage}.")
    else:
        click.echo("\nRegression passed through chapterize.")


@cli.command(name="run-latest")
@click.option(
    "--profile",
    default=None,
    help="Only process episodes with this content profile.",
)
@click.option(
    "--all-channels",
    "all_channels",
    is_flag=True,
    default=False,
    help="Detect from every active channel (per-channel profile + title filter) "
    "instead of the single default feed.",
)
@click.pass_context
def run_latest_cmd(ctx: click.Context, profile: str | None, all_channels: bool) -> None:
    """Detect new episodes, then process the newest pending one."""
    from btcedu.core.pipeline import run_latest, write_report
    from btcedu.core.runlock import PipelineBusyError

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    try:
        try:
            report = run_latest(session, settings, profile=profile, detect_all=all_channels)
        except PipelineBusyError as exc:
            raise click.ClickException(f"Pipeline busy: {exc}") from exc

        if report is None:
            click.echo("No pending episodes to process.")
            return

        write_report(report, settings.reports_dir)

        click.echo(f"Episode: {report.episode_id} ({report.title})")
        for sr in report.stages:
            if sr.status == "success":
                click.echo(f"  {sr.stage}: {sr.detail} ({sr.duration_seconds:.1f}s)")
            elif sr.status == "failed":
                click.echo(f"  {sr.stage}: FAILED - {sr.error}", err=True)

        if report.success:
            click.echo(f"-> OK (${report.total_cost_usd:.4f})")
        else:
            click.echo(f"-> FAILED: {report.error}", err=True)
            sys.exit(1)
    finally:
        session.close()


@cli.command(name="run-pending")
@click.option("--max", "max_episodes", type=int, default=None, help="Max episodes to process.")
@click.option(
    "--since",
    type=click.DateTime(),
    default=None,
    help="Only episodes published after this date (YYYY-MM-DD).",
)
@click.option(
    "--profile",
    default=None,
    help="Only process episodes with this content profile.",
)
@click.pass_context
def run_pending_cmd(
    ctx: click.Context,
    max_episodes: int | None,
    since: datetime | None,
    profile: str | None,
) -> None:
    """Process all pending episodes through the pipeline."""
    from btcedu.core.pipeline import run_pending, write_report

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    try:
        # Add timezone info if since was provided
        if since is not None and since.tzinfo is None:
            since = since.replace(tzinfo=UTC)

        reports = run_pending(
            session, settings, max_episodes=max_episodes, since=since, profile=profile
        )

        if not reports:
            click.echo("No pending episodes to process.")
            return

        has_failure = False
        for report in reports:
            write_report(report, settings.reports_dir)
            status_str = "OK" if report.success else "FAILED"
            click.echo(
                f"  [{status_str}] {report.episode_id}: {report.title[:50]} "
                f"(${report.total_cost_usd:.4f})"
            )
            if not report.success:
                has_failure = True

        ok = sum(1 for r in reports if r.success)
        fail = len(reports) - ok
        total_cost = sum(r.total_cost_usd for r in reports)
        click.echo(f"\nDone: {ok} ok, {fail} failed, ${total_cost:.4f} total cost")

        if has_failure:
            sys.exit(1)
    finally:
        session.close()


@cli.command()
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) to retry (repeatable).",
)
@click.pass_context
def retry(ctx: click.Context, episode_ids: tuple[str, ...]) -> None:
    """Retry failed episodes from their last successful stage.

    This is the pipeline's resume/restart command: it clears the episode's
    error state and re-enters ``run_episode_pipeline`` at the episode's
    current status, so already-completed stages are skipped and only the
    failed/remaining stages re-run. No separate "resume" or "restart"
    command is offered — this one already covers that need.
    """
    from btcedu.core.pipeline import retry_episode, write_report
    from btcedu.core.runlock import PipelineBusyError, pipeline_lock

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    try:
        has_failure = False
        try:
            # Same reasoning as ``run``: a retry is a full pipeline run and
            # must not overlap with the autostart timer.
            with pipeline_lock(settings):
                for eid in episode_ids:
                    try:
                        report = retry_episode(session, eid, settings)
                        write_report(report, settings.reports_dir)

                        if report.success:
                            click.echo(
                                f"[OK] {eid}: retry succeeded (${report.total_cost_usd:.4f})"
                            )
                        else:
                            click.echo(f"[FAIL] {eid}: {report.error}", err=True)
                            has_failure = True
                    except ValueError as e:
                        click.echo(f"[FAIL] {eid}: {e}", err=True)
                        has_failure = True
        except PipelineBusyError as exc:
            raise click.ClickException(f"Pipeline busy: {exc}") from exc

        if has_failure:
            sys.exit(1)
    finally:
        session.close()


@cli.command()
@click.option(
    "--episode-id", "episode_id", type=str, required=True, help="Episode to show report for."
)
@click.pass_context
def report(ctx: click.Context, episode_id: str) -> None:
    """Show the latest pipeline report for an episode."""
    settings = ctx.obj["settings"]
    report_dir = Path(settings.reports_dir) / episode_id

    if not report_dir.exists():
        click.echo(f"No reports found for {episode_id}")
        return

    reports = sorted(report_dir.glob("report_*.json"), reverse=True)
    if not reports:
        click.echo(f"No reports found for {episode_id}")
        return

    latest = reports[0]
    data = json.loads(latest.read_text())

    click.echo(f"=== Report: {episode_id} ===")
    click.echo(f"  Title:     {data['title']}")
    click.echo(f"  Status:    {'OK' if data['success'] else 'FAILED'}")
    click.echo(f"  Started:   {data['started_at']}")
    click.echo(f"  Completed: {data['completed_at']}")
    click.echo(f"  Cost:      ${data['total_cost_usd']:.4f}")

    if data.get("error"):
        click.echo(f"  Error:     {data['error']}")

    click.echo("  Stages:")
    for stage in data.get("stages", []):
        status_str = stage["status"].upper()
        detail = stage.get("detail", "")
        error = stage.get("error", "")
        duration = stage.get("duration_seconds", 0)
        line = f"    {stage['stage']:<12} {status_str:<8} {duration:.1f}s"
        if detail:
            line += f"  {detail}"
        if error:
            line += f"  ERROR: {error}"
        click.echo(line)


@cli.command()
@click.pass_context
def status(ctx: click.Context) -> None:
    """Show pipeline status: counts by status + last 10 episodes."""
    session = ctx.obj["session_factory"]()
    try:
        from sqlalchemy import func

        rows = session.query(Episode.status, func.count()).group_by(Episode.status).all()
        total = sum(c for _, c in rows)
        click.echo(f"=== Episodes: {total} ===")
        for s, c in rows:
            click.echo(f"  {s.value:<14} {c}")

        click.echo("")
        click.echo("--- Last 10 episodes ---")
        recent = session.query(Episode).order_by(Episode.detected_at.desc()).limit(10).all()
        if not recent:
            click.echo("  (none)")
        for ep in recent:
            pub = ep.published_at.strftime("%Y-%m-%d") if ep.published_at else "???"
            err = ""
            if ep.error_message:
                err = f"  !! {ep.error_message[:40]}"
            click.echo(f"  [{ep.status.value:<12}] {ep.episode_id}  {pub}  {ep.title[:50]}{err}")
    finally:
        session.close()


@cli.command()
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) to correct (repeatable).",
)
@click.option("--force", is_flag=True, default=False, help="Re-correct even if output exists.")
@click.pass_context
def correct(ctx: click.Context, episode_ids: tuple[str, ...], force: bool) -> None:
    """Correct Whisper transcripts for specified episodes (v2 pipeline)."""
    from btcedu.core.corrector import correct_transcript

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    try:
        for eid in episode_ids:
            try:
                result = correct_transcript(session, eid, settings, force=force)
                click.echo(
                    f"[OK] {eid} -> {result.corrected_path} "
                    f"({result.change_count} changes, ${result.cost_usd:.4f})"
                )
            except Exception as e:
                click.echo(f"[FAIL] {eid}: {e}", err=True)
    finally:
        session.close()


@cli.command()
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) to segment into stories (repeatable).",
)
@click.option("--force", is_flag=True, default=False, help="Re-segment even if output exists.")
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Write request JSON instead of calling Claude API.",
)
@click.pass_context
def segment(ctx: click.Context, episode_ids: tuple[str, ...], force: bool, dry_run: bool) -> None:
    """Segment corrected broadcast transcript into discrete news stories (v2 news pipeline)."""
    from btcedu.core.segmenter import segment_broadcast

    settings = ctx.obj["settings"]
    if dry_run:
        settings.dry_run = True

    session = ctx.obj["session_factory"]()
    try:
        for eid in episode_ids:
            try:
                result = segment_broadcast(session, eid, settings, force=force)
                if result.skipped:
                    click.echo(f"[SKIP] {eid} -> segment not enabled or already up-to-date")
                else:
                    click.echo(
                        f"[OK] {eid} -> {result.story_count} stories, "
                        f"~{result.total_duration_seconds}s total, "
                        f"${result.cost_usd:.4f}"
                    )
            except Exception as e:
                click.echo(f"[FAIL] {eid}: {e}", err=True)
    finally:
        session.close()


@cli.command()
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) to translate (repeatable).",
)
@click.option("--force", is_flag=True, default=False, help="Re-translate even if output exists.")
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Write request JSON instead of calling Claude API.",
)
@click.pass_context
def translate(ctx: click.Context, episode_ids: tuple[str, ...], force: bool, dry_run: bool) -> None:
    """Translate corrected German transcripts to Turkish (v2 pipeline)."""
    from btcedu.core.translator import translate_transcript

    settings = ctx.obj["settings"]
    if dry_run:
        settings.dry_run = True

    session = ctx.obj["session_factory"]()
    try:
        for eid in episode_ids:
            try:
                result = translate_transcript(session, eid, settings, force=force)
                if result.skipped:
                    click.echo(f"[SKIP] {eid} -> already up-to-date (idempotent)")
                else:
                    click.echo(
                        f"[OK] {eid} -> {result.translated_path} "
                        f"({result.input_char_count}→{result.output_char_count} chars, "
                        f"${result.cost_usd:.4f})"
                    )
            except Exception as e:
                click.echo(f"[FAIL] {eid}: {e}", err=True)
    finally:
        session.close()


@cli.command()
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) to adapt (repeatable).",
)
@click.option("--force", is_flag=True, default=False, help="Re-adapt even if output exists.")
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Write request JSON instead of calling Claude API.",
)
@click.pass_context
def adapt(ctx: click.Context, episode_ids: tuple[str, ...], force: bool, dry_run: bool) -> None:
    """Adapt Turkish translation for Turkey context (v2 pipeline)."""
    from btcedu.core.adapter import adapt_script

    settings = ctx.obj["settings"]
    if dry_run:
        settings.dry_run = True

    session = ctx.obj["session_factory"]()
    try:
        for eid in episode_ids:
            try:
                result = adapt_script(session, eid, settings, force=force)
                if result.skipped:
                    click.echo(f"[SKIP] {eid} -> already up-to-date (idempotent)")
                else:
                    click.echo(
                        f"[OK] {eid} -> {result.adapted_path} "
                        f"({result.adaptation_count} adaptations: "
                        f"T1={result.tier1_count}, T2={result.tier2_count}, "
                        f"${result.cost_usd:.4f})"
                    )
            except Exception as e:
                click.echo(f"[FAIL] {eid}: {e}", err=True)
    finally:
        session.close()


@cli.command()
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) to build a broadcast script for (repeatable).",
)
@click.option("--force", is_flag=True, default=False, help="Rebuild even if output exists.")
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Write request JSON instead of calling the editorial model.",
)
@click.pass_context
def script(ctx: click.Context, episode_ids: tuple[str, ...], force: bool, dry_run: bool) -> None:
    """Build the dual-presenter broadcast script (v2 pipeline).

    Ranks the adapted stories into an airtime budget and splits them between the
    female main anchor and the male reporter. Chapterize then maps the script
    one-to-one, so this stage decides what actually airs.
    """
    from btcedu.core.scripter import generate_script

    settings = ctx.obj["settings"]
    if dry_run:
        settings.dry_run = True

    session = ctx.obj["session_factory"]()
    try:
        for eid in episode_ids:
            try:
                result = generate_script(session, eid, settings, force=force)
                if result.skipped:
                    click.echo(f"[SKIP] {eid} -> already up-to-date (idempotent)")
                    continue
                click.echo(
                    f"[OK] {eid} -> {result.story_count} stories "
                    f"({result.omitted_count} omitted), "
                    f"~{result.estimated_duration_seconds / 60:.1f} min, "
                    f"anchor {result.anchor_share * 100:.0f}% "
                    f"(${result.cost_usd:.4f})"
                )
                qa = result.qa_result
                if qa is not None:
                    for finding in qa.findings:
                        click.echo(
                            f"       [{finding.severity}] {finding.category}: {finding.explanation}"
                        )
            except Exception as e:
                click.echo(f"[FAIL] {eid}: {e}", err=True)
    finally:
        session.close()


@cli.command()
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) to chapterize (repeatable).",
)
@click.option("--force", is_flag=True, default=False, help="Re-chapterize even if output exists.")
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Write request JSON instead of calling Claude API.",
)
@click.pass_context
def chapterize(
    ctx: click.Context, episode_ids: tuple[str, ...], force: bool, dry_run: bool
) -> None:
    """Chapterize adapted script into production JSON (v2 pipeline)."""
    from btcedu.core.chapterizer import chapterize_script

    settings = ctx.obj["settings"]
    if dry_run:
        settings.dry_run = True

    session = ctx.obj["session_factory"]()
    try:
        for eid in episode_ids:
            try:
                result = chapterize_script(session, eid, settings, force=force)
                if result.skipped:
                    click.echo(f"[SKIP] {eid} -> already up-to-date (idempotent)")
                else:
                    click.echo(
                        f"[OK] {eid} -> {result.chapter_count} chapters, "
                        f"~{result.estimated_duration_seconds}s total, "
                        f"{result.input_tokens} in / {result.output_tokens} out "
                        f"(${result.cost_usd:.4f})"
                    )
            except Exception as e:
                click.echo(f"[FAIL] {eid}: {e}", err=True)
    finally:
        session.close()


@cli.command()
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) to generate images for (repeatable).",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Regenerate all images even if they exist.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Write request JSON instead of calling APIs.",
)
@click.option(
    "--chapter",
    "chapter_id",
    default=None,
    help="Regenerate images for a specific chapter only.",
)
@click.pass_context
def imagegen(
    ctx: click.Context,
    episode_ids: tuple[str, ...],
    force: bool,
    dry_run: bool,
    chapter_id: str | None,
) -> None:
    """Generate images for chapters (v2 pipeline, Sprint 7)."""
    from btcedu.core.image_generator import generate_images

    settings = ctx.obj["settings"]
    if dry_run:
        settings.dry_run = True

    session = ctx.obj["session_factory"]()
    try:
        for eid in episode_ids:
            try:
                result = generate_images(session, eid, settings, force=force, chapter_id=chapter_id)
                if result.skipped:
                    click.echo(f"[SKIP] {eid} -> already up-to-date (idempotent)")
                else:
                    click.echo(
                        f"[OK] {eid} -> {result.generated_count}/{result.image_count} "
                        f"images generated, {result.template_count} placeholders, "
                        f"{result.failed_count} failed, {result.input_tokens} in / "
                        f"{result.output_tokens} out (${result.cost_usd:.4f})"
                    )
            except Exception as e:
                click.echo(f"[FAIL] {eid}: {e}", err=True)
    finally:
        session.close()


@cli.command("frame-edit")
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) to edit frames for (repeatable).",
)
@click.option("--force", is_flag=True, default=False, help="Re-edit even if current.")
@click.option("--dry-run", is_flag=True, default=False, help="Copy frames without Gemini.")
@click.pass_context
def frame_edit(
    ctx: click.Context,
    episode_ids: tuple[str, ...],
    force: bool,
    dry_run: bool,
) -> None:
    """Edit extracted frames via Gemini (translate DE text to TR)."""
    from btcedu.core.frame_editor import edit_frames

    settings = ctx.obj["settings"]
    if dry_run:
        settings.dry_run = True

    session = ctx.obj["session_factory"]()
    try:
        for eid in episode_ids:
            try:
                result = edit_frames(session, eid, settings, force=force)
                if result.skipped:
                    click.echo(f"[SKIP] {eid} -> already up-to-date")
                else:
                    click.echo(
                        f"[OK] {eid} -> {result.chapters_edited} edited, "
                        f"{result.chapters_skipped} skipped (${result.total_cost_usd:.4f})"
                    )
            except Exception as e:
                click.echo(f"[FAIL] {eid}: {e}", err=True)
    finally:
        session.close()


@cli.command()
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) to generate TTS audio for (repeatable).",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Regenerate all audio even if current.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Write silent MP3 placeholders instead of calling ElevenLabs API.",
)
@click.option(
    "--chapter",
    "chapter_id",
    default=None,
    help="Regenerate audio for a specific chapter only.",
)
@click.pass_context
def tts(
    ctx: click.Context,
    episode_ids: tuple[str, ...],
    force: bool,
    dry_run: bool,
    chapter_id: str | None,
) -> None:
    """Generate TTS audio for chapters (v2 pipeline, Sprint 8)."""
    from btcedu.core.tts import generate_tts

    settings = ctx.obj["settings"]
    if dry_run:
        settings.dry_run = True

    session = ctx.obj["session_factory"]()
    try:
        for eid in episode_ids:
            try:
                result = generate_tts(session, eid, settings, force=force, chapter_id=chapter_id)
                if result.skipped:
                    click.echo(f"[SKIP] {eid} -> already up-to-date (idempotent)")
                else:
                    click.echo(
                        f"[OK] {eid} -> {result.segment_count} segments, "
                        f"{result.total_duration_seconds:.1f}s total, "
                        f"{result.total_characters} chars "
                        f"(${result.cost_usd:.4f})"
                    )
            except Exception as e:
                click.echo(f"[FAIL] {eid}: {e}", err=True)
    finally:
        session.close()


@cli.command()
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) to plan scenes for (repeatable).",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Rebuild the scene plan even if it is current.",
)
@click.pass_context
def sceneplan(
    ctx: click.Context,
    episode_ids: tuple[str, ...],
    force: bool,
) -> None:
    """Build the per-speaker-block shot list (v2 pipeline). Free, no API calls."""
    from btcedu.core.scene_planner import plan_scenes

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    try:
        for eid in episode_ids:
            try:
                result = plan_scenes(session, eid, settings, force=force)
                if result.skipped:
                    click.echo(f"[SKIP] {eid} -> already up-to-date (idempotent)")
                else:
                    click.echo(
                        f"[OK] {eid} -> {result.scene_count} scenes, "
                        f"{result.anchor_scene_count} presenter "
                        f"({result.anchor_duration_seconds:.1f}s of "
                        f"{result.total_duration_seconds:.1f}s)"
                    )
            except Exception as e:
                click.echo(f"[FAIL] {eid}: {e}", err=True)
    finally:
        session.close()


@cli.command()
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) to render video for (repeatable).",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Re-render even if draft video is current.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Generate render manifest and segments without executing ffmpeg.",
)
@click.option(
    "--where",
    type=click.Choice(["auto", "github", "local"]),
    default="auto",
    help="Where to render. 'auto' follows the dashboard/.env setting.",
)
@click.pass_context
def render(
    ctx: click.Context,
    episode_ids: tuple[str, ...],
    force: bool,
    dry_run: bool,
    where: str,
) -> None:
    """Render draft video from chapters, images, and TTS audio (v2 pipeline, Sprint 9)."""
    from btcedu.core.remote_render import get_render_mode, render_video_remote
    from btcedu.core.renderer import render_video
    from btcedu.core.runlock import PipelineBusyError, pipeline_lock

    settings = ctx.obj["settings"]
    if dry_run:
        settings.dry_run = True

    session = ctx.obj["session_factory"]()
    try:
        mode = get_render_mode(session, settings) if where == "auto" else where
        if dry_run and mode == "github":
            mode = "local"  # the runner has nothing to do in dry-run mode
        click.echo(f"Render mode: {mode}")
        try:
            with pipeline_lock(settings):
                for eid in episode_ids:
                    try:
                        if mode == "github":
                            try:
                                result = render_video_remote(session, eid, settings, force=force)
                            except Exception as exc:
                                # Same reasoning as the automatic run: the Pi can
                                # still do the work, just slower. Only an explicit
                                # --where github stays a hard failure, because then
                                # the runner is what was actually asked for.
                                if where != "auto" or not getattr(
                                    settings, "github_render_fallback_local", True
                                ):
                                    raise
                                click.echo(
                                    f"[WARN] {eid}: remote render failed ({exc}); "
                                    "rendering locally instead",
                                    err=True,
                                )
                                session.rollback()
                                # The remote attempt recorded its failure on the
                                # episode; a successful local render must not
                                # leave that showing on the dashboard.
                                episode = (
                                    session.query(Episode).filter_by(episode_id=eid).one_or_none()
                                )
                                if episode is not None:
                                    episode.error_message = None
                                    session.commit()
                                result = render_video(session, eid, settings, force=force)
                        else:
                            result = render_video(session, eid, settings, force=force)
                        if result.skipped:
                            click.echo(f"[SKIP] {eid} -> already up-to-date (idempotent)")
                        else:
                            click.echo(
                                f"[OK] {eid} -> {result.segment_count} segments, "
                                f"{result.total_duration_seconds:.1f}s, "
                                f"{result.total_size_bytes / 1024 / 1024:.1f}MB [{mode}]"
                            )
                    except Exception as e:
                        click.echo(f"[FAIL] {eid}: {e}", err=True)
        except PipelineBusyError as exc:
            raise click.ClickException(f"Pipeline busy: {exc}") from exc
    finally:
        session.close()


@cli.group()
@click.pass_context
def review(ctx: click.Context) -> None:
    """Review system commands."""
    pass


@review.command(name="list")
@click.option(
    "--status",
    default=None,
    help="Filter by status (pending, approved, rejected, changes_requested).",
)
@click.pass_context
def review_list(ctx: click.Context, status: str | None) -> None:
    """List review tasks."""
    from btcedu.models.review import ReviewStatus, ReviewTask

    session = ctx.obj["session_factory"]()
    try:
        query = session.query(ReviewTask).order_by(ReviewTask.created_at.desc())

        if status:
            query = query.filter(ReviewTask.status == status)
        else:
            # Default: show pending + in_review
            query = query.filter(
                ReviewTask.status.in_([ReviewStatus.PENDING.value, ReviewStatus.IN_REVIEW.value])
            )

        tasks = query.all()
        if not tasks:
            click.echo("No review tasks found.")
            return

        click.echo(f"{'ID':<5} {'Episode':<20} {'Stage':<10} {'Status':<20} {'Created'}")
        click.echo("-" * 80)
        for t in tasks:
            ep = session.query(Episode).filter(Episode.episode_id == t.episode_id).first()
            title = ep.title[:18] if ep else t.episode_id[:18]
            created = t.created_at.strftime("%Y-%m-%d %H:%M") if t.created_at else "?"
            click.echo(f"{t.id:<5} {title:<20} {t.stage:<10} {t.status:<20} {created}")
    finally:
        session.close()


@review.command()
@click.argument("review_id", type=int)
@click.option("--notes", default=None, help="Optional approval notes.")
@click.option("--rating", type=click.IntRange(1, 5), default=None, help="Quality rating 1-5.")
@click.pass_context
def approve(ctx: click.Context, review_id: int, notes: str | None, rating: int | None) -> None:
    """Approve a review task."""
    from btcedu.core.reviewer import approve_review

    session = ctx.obj["session_factory"]()
    try:
        decision = approve_review(session, review_id, notes=notes, quality_rating=rating)
        stars = f" ({'\u2605' * rating}{'\u2606' * (5 - rating)})" if rating else ""
        click.echo(f"[OK] Review {review_id} approved{stars} (decision {decision.id})")
    except ValueError as e:
        click.echo(f"[FAIL] {e}", err=True)
    finally:
        session.close()


@review.command()
@click.argument("review_id", type=int)
@click.option("--notes", default=None, help="Optional rejection notes.")
@click.option("--rating", type=click.IntRange(1, 5), default=None, help="Quality rating 1-5.")
@click.pass_context
def reject(ctx: click.Context, review_id: int, notes: str | None, rating: int | None) -> None:
    """Reject a review task (reverts episode to TRANSCRIBED)."""
    from btcedu.core.reviewer import reject_review

    session = ctx.obj["session_factory"]()
    try:
        decision = reject_review(session, review_id, notes=notes, quality_rating=rating)
        stars = f" ({'\u2605' * rating}{'\u2606' * (5 - rating)})" if rating else ""
        click.echo(f"[OK] Review {review_id} rejected{stars} (decision {decision.id})")
    except ValueError as e:
        click.echo(f"[FAIL] {e}", err=True)
    finally:
        session.close()


@review.command(name="request-changes")
@click.argument("review_id", type=int)
@click.option("--notes", required=True, help="Feedback describing changes needed.")
@click.option("--rating", type=click.IntRange(1, 5), default=None, help="Quality rating 1-5.")
@click.pass_context
def request_changes_cmd(ctx: click.Context, review_id: int, notes: str, rating: int | None) -> None:
    """Request changes on a review task (reverts episode and marks artifacts stale)."""
    from btcedu.core.reviewer import request_changes

    session = ctx.obj["session_factory"]()
    try:
        decision = request_changes(session, review_id, notes=notes, quality_rating=rating)
        stars = f" ({'\u2605' * rating}{'\u2606' * (5 - rating)})" if rating else ""
        click.echo(f"[OK] Changes requested on review {review_id}{stars} (decision {decision.id})")
    except ValueError as e:
        click.echo(f"[FAIL] {e}", err=True)
    finally:
        session.close()


@review.command()
@click.option("--stage", default=None, help="Filter by stage (e.g. correct, render).")
@click.option("--profile", default=None, help="Filter by content profile.")
@click.option("--json-output", "json_out", is_flag=True, help="Output as JSON.")
@click.pass_context
def feedback(ctx: click.Context, stage: str | None, profile: str | None, json_out: bool) -> None:
    """Export all review feedback (ratings + notes) for analysis."""
    import json

    from btcedu.core.reviewer import get_all_feedback

    session = ctx.obj["session_factory"]()
    try:
        results = get_all_feedback(session, stage=stage, profile=profile)
        if not results:
            click.echo("No feedback found.")
            return

        if json_out:
            click.echo(json.dumps(results, ensure_ascii=False, indent=2))
        else:
            for fb in results:
                stars = (
                    f"{'★' * fb['quality_rating']}{'☆' * (5 - fb['quality_rating'])}"
                    if fb["quality_rating"]
                    else "—"
                )
                click.echo(
                    f"[{fb['stage']:15s}] {stars}  {fb['decision']:20s}  "
                    f"{fb['episode_id']}  {fb['decided_at'][:10] if fb['decided_at'] else ''}"
                )
                if fb["notes"]:
                    click.echo(f"  → {fb['notes'][:120]}")
            click.echo(f"\nTotal: {len(results)} feedback entries")
    finally:
        session.close()


@cli.group()
@click.pass_context
def prompt(ctx: click.Context) -> None:
    """Prompt version management commands."""
    pass


@prompt.command(name="list")
@click.option("--name", default=None, help="Filter by prompt name.")
@click.pass_context
def prompt_list(ctx: click.Context, name: str | None) -> None:
    """List prompt versions."""
    from btcedu.core.prompt_registry import PromptRegistry
    from btcedu.models.prompt_version import PromptVersion

    session = ctx.obj["session_factory"]()
    try:
        if name:
            registry = PromptRegistry(session)
            versions = registry.get_history(name)
        else:
            versions = (
                session.query(PromptVersion)
                .order_by(PromptVersion.name, PromptVersion.version.desc())
                .all()
            )

        if not versions:
            click.echo("No prompt versions registered.")
            return

        click.echo(
            f"{'ID':<5} {'Name':<25} {'Ver':<5} {'Default':<9} "
            f"{'Hash':<14} {'Model':<30} {'Created'}"
        )
        click.echo("-" * 110)
        for pv in versions:
            created = pv.created_at.strftime("%Y-%m-%d %H:%M") if pv.created_at else "?"
            default = "✓" if pv.is_default else ""
            hash_short = pv.content_hash[:12] if pv.content_hash else "?"
            click.echo(
                f"{pv.id:<5} {pv.name:<25} {pv.version:<5} {default:<9} {hash_short:<14} "
                f"{(pv.model or ''):<30} {created}"
            )
    finally:
        session.close()


@prompt.command()
@click.argument("version_id", type=int)
@click.pass_context
def promote(ctx: click.Context, version_id: int) -> None:
    """Promote a prompt version to default."""
    from btcedu.core.prompt_registry import PromptRegistry

    session = ctx.obj["session_factory"]()
    try:
        registry = PromptRegistry(session)
        registry.promote_to_default(version_id)
        click.echo(f"[OK] Prompt version {version_id} promoted to default.")
    except ValueError as e:
        click.echo(f"[FAIL] {e}", err=True)
    finally:
        session.close()


@cli.command()
@click.option("--episode-id", "episode_id", type=str, default=None, help="Filter by episode ID")
@click.pass_context
def cost(ctx: click.Context, episode_id: str | None) -> None:
    """Show API usage costs from PipelineRun records."""
    from sqlalchemy import func

    from btcedu.models.episode import PipelineRun

    session = ctx.obj["session_factory"]()
    try:
        query = session.query(
            PipelineRun.stage,
            func.count().label("runs"),
            func.sum(PipelineRun.input_tokens).label("input_tokens"),
            func.sum(PipelineRun.output_tokens).label("output_tokens"),
            func.sum(PipelineRun.estimated_cost_usd).label("total_cost"),
        )

        if episode_id:
            ep = session.query(Episode).filter(Episode.episode_id == episode_id).first()
            if not ep:
                click.echo(f"Episode not found: {episode_id}")
                return
            query = query.filter(PipelineRun.episode_id == ep.id)

        rows = query.group_by(PipelineRun.stage).all()

        if not rows:
            click.echo("No pipeline runs recorded yet.")
            return

        click.echo("=== API Usage Costs ===")
        grand_total = 0.0
        for row in rows:
            cost_val = row.total_cost or 0.0
            grand_total += cost_val
            click.echo(
                f"  {row.stage.value:<12} "
                f"runs={row.runs}  "
                f"in={row.input_tokens or 0:>8}  "
                f"out={row.output_tokens or 0:>8}  "
                f"${cost_val:.4f}"
            )
        click.echo(f"  {'TOTAL':<12} ${grand_total:.4f}")

        # Episode count and per-episode average
        ep_count = session.query(func.count(func.distinct(PipelineRun.episode_id))).scalar()
        if ep_count and ep_count > 0:
            click.echo(f"\n  Episodes processed: {ep_count}")
            click.echo(f"  Avg cost/episode:   ${grand_total / ep_count:.4f}")
    finally:
        session.close()


@cli.command(name="init-db")
@click.pass_context
def init_db_cmd(ctx: click.Context) -> None:
    """Initialize the database (create tables)."""
    click.echo("Database initialized successfully.")


@cli.command()
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Show what would be applied without making changes.",
)
@click.pass_context
def migrate(ctx: click.Context, dry_run: bool) -> None:
    """Run pending database migrations."""
    from btcedu.migrations import get_pending_migrations, run_migrations

    session = ctx.obj["session_factory"]()
    try:
        pending = get_pending_migrations(session)

        if not pending:
            click.echo("✓ Database is up to date. No migrations needed.")
            return

        click.echo(f"Found {len(pending)} pending migration(s):")
        for migration in pending:
            click.echo(f"  • {migration.version}: {migration.description}")

        if dry_run:
            click.echo("\n[DRY RUN] No changes were made.")
            return

        click.echo("\nApplying migrations...")
        run_migrations(session, dry_run=False)
        click.echo("\n✓ All migrations completed successfully!")
    except Exception as e:
        click.echo(f"\n✗ Migration failed: {e}", err=True)
        sys.exit(1)
    finally:
        session.close()


@cli.command(name="migrate-status")
@click.pass_context
def migrate_status(ctx: click.Context) -> None:
    """Show migration status (applied and pending)."""
    from btcedu.migrations import get_applied_migrations, get_pending_migrations

    session = ctx.obj["session_factory"]()
    try:
        applied = get_applied_migrations(session)
        pending = get_pending_migrations(session)

        if applied:
            click.echo(f"Applied migrations ({len(applied)}):")
            for version in applied:
                click.echo(f"  ✓ {version}")
        else:
            click.echo("No migrations applied yet.")

        if pending:
            click.echo(f"\nPending migrations ({len(pending)}):")
            for migration in pending:
                click.echo(f"  • {migration.version}: {migration.description}")
            click.echo("\nRun 'btcedu migrate' to apply pending migrations.")
        else:
            click.echo("\n✓ Database is up to date.")
    finally:
        session.close()


@cli.command()
@click.option("--tail", "tail_n", type=int, default=50, help="Show last N lines.")
def journal(tail_n: int) -> None:
    """Show the project progress log."""
    from btcedu.utils.journal import JOURNAL_PATH

    if not JOURNAL_PATH.exists():
        click.echo(f"No journal yet at {JOURNAL_PATH}")
        return

    lines = JOURNAL_PATH.read_text(encoding="utf-8").splitlines()
    if len(lines) <= tail_n:
        click.echo("\n".join(lines))
    else:
        click.echo(f"... ({len(lines) - tail_n} lines above) ...\n")
        click.echo("\n".join(lines[-tail_n:]))


@cli.command()
@click.option("--host", default="127.0.0.1", help="Bind address (use 0.0.0.0 for LAN).")
@click.option("--port", default=5000, type=int, help="Port number.")
@click.option("--production", is_flag=True, default=False, help="Print gunicorn command instead.")
def web(host: str, port: int, production: bool) -> None:
    """Start the web dashboard."""
    if production:
        venv = Path(sys.executable).parent
        cmd = (
            f'{venv / "gunicorn"} -w 2 -b {host}:{port} --timeout 300 "btcedu.web.app:create_app()"'
        )
        click.echo("Run this command for production:\n")
        click.echo(f"  {cmd}")
        return

    from btcedu.web.app import create_app

    app = create_app()
    click.echo(f"Starting dashboard on http://{host}:{port}")
    app.run(host=host, port=port, debug=False)


@cli.group()
@click.pass_context
def stock(ctx: click.Context) -> None:
    """Stock image management (Pexels)."""
    pass


@stock.command()
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) to search images for (repeatable).",
)
@click.option("--force", is_flag=True, default=False, help="Re-search even if candidates exist.")
@click.option("--per-page", default=None, type=int, help="Override candidates per chapter.")
@click.pass_context
def search(
    ctx: click.Context, episode_ids: tuple[str, ...], force: bool, per_page: int | None
) -> None:
    """Search Pexels for candidate images per chapter."""
    from btcedu.core.stock_images import search_stock_images

    settings = ctx.obj["settings"]
    if per_page is not None:
        settings.pexels_results_per_chapter = per_page

    session = ctx.obj["session_factory"]()
    try:
        for eid in episode_ids:
            try:
                result = search_stock_images(session, eid, settings, force=force)
                click.echo(
                    f"[OK] {eid} -> {result.chapters_searched} chapters, "
                    f"{result.total_candidates} candidates "
                    f"({result.skipped_chapters} skipped)"
                )
            except Exception as e:
                click.echo(f"[FAIL] {eid}: {e}", err=True)
    finally:
        session.close()


@stock.command(name="list")
@click.option("--episode-id", required=True, help="Episode ID to show status for.")
@click.pass_context
def stock_list(ctx: click.Context, episode_id: str) -> None:
    """Show stock image selection status per chapter."""
    import json as json_mod
    from pathlib import Path

    settings = ctx.obj["settings"]
    ep_dir = Path(settings.outputs_dir) / episode_id
    manifest_path = ep_dir / "images" / "candidates" / "candidates_manifest.json"

    if not manifest_path.exists():
        click.echo(f"No candidates manifest for {episode_id}. Run 'btcedu stock search' first.")
        return

    manifest = json_mod.loads(manifest_path.read_text(encoding="utf-8"))
    chapters = manifest.get("chapters", {})

    if not chapters:
        click.echo("No chapter candidates found.")
        return

    click.echo(f"{'Chapter':<8} {'Rank':<6} {'Status':<12} {'Details':<35} {'Query'}")
    click.echo("-" * 100)

    for ch_id in sorted(chapters.keys()):
        ch_data = chapters[ch_id]
        candidates = ch_data.get("candidates", [])
        query = ch_data.get("search_query", "")

        locked = [c for c in candidates if c.get("locked")]
        selected = [c for c in candidates if c.get("selected")]

        if locked:
            status = "[locked]"
            detail = f"pexels:{locked[0]['pexels_id']}"
            rank = str(locked[0].get("rank", "-"))
        elif selected:
            status = "[selected]"
            detail = f"pexels:{selected[0]['pexels_id']}"
            rank = str(selected[0].get("rank", "-"))
        elif candidates:
            status = "[pending]"
            detail = f"{len(candidates)} candidates"
            rank = "-"
        else:
            status = "[empty]"
            detail = "no candidates"
            rank = "-"

        click.echo(f"{ch_id:<8} {rank:<6} {status:<12} {detail:<35} {query[:35]}")


@stock.command(name="select")
@click.option("--episode-id", required=True)
@click.option(
    "--chapter",
    "chapter_id",
    required=True,
    help="Chapter to select image for (e.g. ch03).",
)
@click.option(
    "--photo-id",
    "pexels_id",
    required=True,
    type=int,
    help="Pexels photo ID to select.",
)
@click.option(
    "--lock",
    is_flag=True,
    default=False,
    help="Lock selection (won't change on re-search).",
)
@click.pass_context
def stock_select(
    ctx: click.Context,
    episode_id: str,
    chapter_id: str,
    pexels_id: int,
    lock: bool,
) -> None:
    """Select a specific Pexels photo for a chapter."""
    from btcedu.core.stock_images import select_stock_image

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    try:
        select_stock_image(session, episode_id, chapter_id, pexels_id, settings, lock=lock)
        locked_msg = " (locked)" if lock else ""
        click.echo(f"[OK] Selected pexels:{pexels_id} for {episode_id}/{chapter_id}{locked_msg}")
    except Exception as e:
        click.echo(f"[FAIL] {e}", err=True)
    finally:
        session.close()


@stock.command(name="rank")
@click.option(
    "--episode-id",
    required=True,
    help="Episode ID to rank candidates for.",
)
@click.option("--force", is_flag=True, default=False, help="Re-rank even locked chapters.")
@click.option("--dry-run", "dry_run", is_flag=True, default=False, help="Skip LLM calls.")
@click.pass_context
def stock_rank(ctx: click.Context, episode_id: str, force: bool, dry_run: bool) -> None:
    """Rank stock image candidates using LLM."""
    from btcedu.core.stock_images import rank_candidates

    settings = ctx.obj["settings"]
    if dry_run:
        settings.dry_run = True
    session = ctx.obj["session_factory"]()
    try:
        result = rank_candidates(session, episode_id, settings, force=force)
        click.echo(
            f"[OK] {episode_id} -> {result.chapters_ranked} ranked, "
            f"{result.chapters_skipped} skipped, "
            f"${result.total_cost_usd:.4f}"
        )
    except Exception as e:
        click.echo(f"[FAIL] {e}", err=True)
    finally:
        session.close()


@stock.command(name="auto-select")
@click.option("--episode-id", required=True)
@click.pass_context
def stock_auto_select(ctx: click.Context, episode_id: str) -> None:
    """Auto-select first candidate per chapter and finalize manifest (dev/test only)."""
    from btcedu.core.stock_images import auto_select_best

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    try:
        result = auto_select_best(session, episode_id, settings)
        click.echo(
            f"[OK] {episode_id} -> {result.selected_count} selected, "
            f"{result.placeholder_count} placeholders"
        )
    except Exception as e:
        click.echo(f"[FAIL] {e}", err=True)
    finally:
        session.close()


@cli.group()
@click.pass_context
def profile(ctx: click.Context) -> None:
    """Content profile management."""
    pass


@profile.command(name="list")
@click.pass_context
def profile_list(ctx: click.Context) -> None:
    """List all available content profiles."""
    from btcedu.profiles import get_registry, reset_registry

    settings = ctx.obj["settings"]
    reset_registry()
    registry = get_registry(settings)
    profiles = registry.list_profiles()

    if not profiles:
        click.echo("No profiles found.")
        return

    for p in profiles:
        click.echo(f"  {p.name:24s} {p.display_name} ({p.source_language}→{p.target_language})")


@profile.command(name="show")
@click.argument("name")
@click.pass_context
def profile_show(ctx: click.Context, name: str) -> None:
    """Show details for a specific content profile."""
    from btcedu.profiles import ProfileNotFoundError, get_registry, reset_registry

    settings = ctx.obj["settings"]
    reset_registry()
    registry = get_registry(settings)

    try:
        p = registry.get(name)
    except ProfileNotFoundError as e:
        click.echo(f"Error: {e}", err=True)
        raise SystemExit(1)

    click.echo(f"Profile: {p.name}")
    click.echo(f"  Display Name:     {p.display_name}")
    click.echo(f"  Source Language:   {p.source_language}")
    click.echo(f"  Target Language:   {p.target_language}")
    click.echo(f"  Domain:           {p.domain}")
    click.echo(f"  Pipeline Version: {p.pipeline_version}")
    click.echo(f"  Stages Enabled:   {p.stages_enabled}")
    if p.stage_config:
        click.echo(f"  Stage Config:     {json.dumps(p.stage_config, indent=4)}")
    if p.youtube:
        click.echo(f"  YouTube:          {json.dumps(p.youtube, indent=4)}")
    if p.review_gates:
        click.echo(f"  Review Gates:     {json.dumps(p.review_gates, indent=4)}")
    if p.prompt_namespace:
        click.echo(f"  Prompt Namespace: {p.prompt_namespace}")


@cli.command(name="smoke-test-pipeline")
@click.option(
    "--profile",
    default=None,
    help="Profile to validate (default: all profiles).",
)
@click.pass_context
def smoke_test_pipeline(ctx: click.Context, profile: str | None) -> None:
    """Validate a content profile's pipeline configuration (no DB, no API calls).

    Checks: profile YAML parse, stage list, prompt templates, YouTube metadata,
    TTS config, stock image vocabulary. PASS/FAIL output.
    """
    from pathlib import Path as _Path

    from btcedu.core.pipeline import _get_stages
    from btcedu.core.prompt_registry import TEMPLATES_DIR
    from btcedu.profiles import get_registry, reset_registry

    settings = ctx.obj["settings"]
    reset_registry()
    registry = get_registry(settings)

    all_profiles = registry.list_profiles()
    if not all_profiles:
        click.echo("[FAIL] No profiles found.", err=True)
        raise SystemExit(1)

    profiles_to_check = [registry.get(profile)] if profile else all_profiles

    all_pass = True

    for p in profiles_to_check:
        click.echo(f"\n=== Profile: {p.name} ({p.display_name}) ===")
        fails = []

        # 1. Stage list
        try:
            from btcedu.models.episode import Episode as _Ep

            dummy_ep = _Ep.__new__(_Ep)
            dummy_ep.pipeline_version = 2
            dummy_ep.content_profile = p.name
            stages = _get_stages(settings, dummy_ep)
            stage_names = [s[0] for s in stages]
            click.echo(f"  Stages ({len(stages)}): {' → '.join(stage_names)}")
        except Exception as e:
            fails.append(f"Stage list: {e}")

        # 2. Prompt templates
        prompt_ns = p.prompt_namespace
        templates_to_check = ["system.md", "correct_transcript.md", "translate.md"]
        if p.stage_config.get("segment", {}).get("enabled"):
            templates_to_check.append("segment_broadcast.md")
        templates_dir = _Path(TEMPLATES_DIR)
        for tmpl_name in templates_to_check:
            if prompt_ns:
                ns_path = templates_dir / prompt_ns / tmpl_name
                base_path = templates_dir / tmpl_name
                if ns_path.exists():
                    click.echo(f"  Template {tmpl_name}: OK (namespace override)")
                elif base_path.exists():
                    click.echo(f"  Template {tmpl_name}: OK (base fallback)")
                else:
                    fails.append(f"Template {tmpl_name}: not found in {prompt_ns}/ or base")
            else:
                base_path = templates_dir / tmpl_name
                if base_path.exists():
                    click.echo(f"  Template {tmpl_name}: OK")
                else:
                    click.echo(f"  Template {tmpl_name}: missing (non-critical)")

        # 3. YouTube metadata preview
        yt = p.youtube
        if yt:
            click.echo(f"  YouTube category: {yt.get('category_id', 'default')}")
            click.echo(f"  YouTube tags: {yt.get('tags', [])}")
            click.echo(f"  YouTube language: {yt.get('default_language', 'tr')}")
        else:
            click.echo("  YouTube: (no profile override — using settings defaults)")

        # 4. TTS config
        tts_cfg = p.stage_config.get("tts", {})
        if tts_cfg:
            voice = tts_cfg.get("voice_id") or "(settings default)"
            click.echo(f"  TTS: voice_id={voice}, stability={tts_cfg.get('stability', 'default')}")
        else:
            click.echo("  TTS: (no profile override — using settings defaults)")

        # 5. Render accent color
        render_cfg = p.stage_config.get("render", {})
        accent = render_cfg.get("accent_color", "#F7931A (default)")
        click.echo(f"  Render accent color: {accent}")

        # 6. Domain tag for stock images
        click.echo(f"  Stock image domain tag: {p.domain or 'finance (default)'}")

        # Result
        if fails:
            all_pass = False
            click.echo("  [FAIL] Issues:")
            for f in fails:
                click.echo(f"    - {f}", err=True)
        else:
            click.echo("  [PASS]")

    click.echo("")
    if all_pass:
        click.echo("[PASS] All profile smoke tests passed.")
    else:
        click.echo("[FAIL] Some profile smoke tests failed.", err=True)
        raise SystemExit(1)


@cli.command(name="smoke-test-video")
@click.option(
    "--resolution",
    default=None,
    help="Override render resolution (default: from settings, e.g. 1920x1080).",
)
@click.option(
    "--keep",
    is_flag=True,
    default=False,
    help="Keep temporary files after the test (default: delete on success).",
)
@click.pass_context
def smoke_test_video(ctx: click.Context, resolution: str | None, keep: bool) -> None:
    """Smoke-test the video pipeline (normalize + segment) against the local ffmpeg build.

    Generates a synthetic test video and audio via ffmpeg lavfi filters,
    runs normalize_video_clip() and create_video_segment(), then validates
    the output. No external files or API keys required.

    Run this on the Raspberry Pi to confirm the ARM64 ffmpeg build supports
    the required filters (testsrc2, libx264, yuv420p, stream_loop).

    Exit code 0 = all steps passed. Exit code 1 = any step failed.
    """
    import shutil
    import sys
    import tempfile

    from btcedu.services.ffmpeg_service import (
        create_video_segment,
        generate_silent_audio,
        generate_test_video,
        get_ffmpeg_version,
        normalize_video_clip,
        probe_media,
    )

    settings = ctx.obj["settings"]
    target_resolution = resolution or getattr(settings, "render_resolution", "1920x1080")
    fps = getattr(settings, "render_fps", 25)
    crf = getattr(settings, "render_crf", 23)
    preset = getattr(settings, "render_preset", "medium")
    timeout = getattr(settings, "render_timeout_segment", 300)

    ffmpeg_ver = get_ffmpeg_version()
    click.echo(f"ffmpeg: {ffmpeg_ver}")
    click.echo(f"Target resolution: {target_resolution}, fps={fps}, crf={crf}")

    work_dir = tempfile.mkdtemp(prefix="btcedu_smoke_")
    click.echo(f"Working directory: {work_dir}")

    failed = False

    try:
        # Step 1: generate synthetic test video (testsrc2 → libx264/yuv420p)
        raw_video = str(Path(work_dir) / "raw_test.mp4")
        click.echo("\n[1/4] Generating synthetic test video via testsrc2...")
        try:
            generate_test_video(raw_video, duration=2.0, resolution=target_resolution, fps=fps)
            size = Path(raw_video).stat().st_size
            click.echo(f"  PASS  raw_test.mp4  ({size} bytes)")
        except Exception as e:
            click.echo(f"  FAIL  generate_test_video: {e}", err=True)
            failed = True

        if not failed:
            # Step 2: normalize_video_clip (scale/pad/yuv420p/fps normalization)
            norm_video = str(Path(work_dir) / "normalized.mp4")
            click.echo("[2/4] Running normalize_video_clip()...")
            try:
                normalize_video_clip(
                    input_path=raw_video,
                    output_path=norm_video,
                    resolution=target_resolution,
                    fps=fps,
                    crf=crf,
                    preset=preset,
                    timeout_seconds=timeout,
                )
                size = Path(norm_video).stat().st_size
                click.echo(f"  PASS  normalized.mp4  ({size} bytes)")
            except Exception as e:
                click.echo(f"  FAIL  normalize_video_clip: {e}", err=True)
                failed = True

        # Step 3: generate silent audio (anullsrc → aac)
        silent_audio = str(Path(work_dir) / "silent.m4a")
        click.echo("[3/4] Generating silent audio via anullsrc...")
        try:
            generate_silent_audio(silent_audio, duration=2.0)
            size = Path(silent_audio).stat().st_size
            click.echo(f"  PASS  silent.m4a  ({size} bytes)")
        except Exception as e:
            click.echo(f"  FAIL  generate_silent_audio: {e}", err=True)
            failed = True

        if not failed:
            # Step 4: create_video_segment (stream_loop + TTS audio + overlay pipeline)
            segment_out = str(Path(work_dir) / "segment.mp4")
            click.echo("[4/4] Running create_video_segment() with stream_loop...")
            try:
                create_video_segment(
                    video_path=norm_video,
                    audio_path=silent_audio,
                    output_path=segment_out,
                    duration=2.0,
                    overlays=[],
                    resolution=target_resolution,
                    fps=fps,
                    crf=crf,
                    preset=preset,
                    timeout_seconds=timeout,
                )
                # Validate output with ffprobe
                info = probe_media(segment_out)
                size = Path(segment_out).stat().st_size
                duration_ok = abs(info.duration_seconds - 2.0) < 0.5
                codec_ok = info.codec_video == "h264"
                click.echo(
                    f"  {'PASS' if (duration_ok and codec_ok) else 'WARN'}  segment.mp4  "
                    f"({size} bytes, duration={info.duration_seconds:.2f}s, "
                    f"codec={info.codec_video}, audio={info.codec_audio})"
                )
                if not duration_ok:
                    click.echo("  WARN  Output duration outside ±0.5s of target 2.0s", err=True)
                if not codec_ok:
                    click.echo(f"  WARN  Expected h264, got {info.codec_video}", err=True)
            except Exception as e:
                click.echo(f"  FAIL  create_video_segment: {e}", err=True)
                failed = True

    finally:
        if keep:
            click.echo(f"\nFiles retained at: {work_dir}")
        else:
            shutil.rmtree(work_dir, ignore_errors=True)

    if failed:
        click.echo("\n[FAIL] Smoke test failed — see errors above.", err=True)
        sys.exit(1)
    else:
        click.echo("\n[PASS] All smoke-test steps passed.")


@cli.command(context_settings={"allow_interspersed_args": False, "ignore_unknown_options": True})
@click.option("--json-only", is_flag=True, help="Output only the JSON summary.")
@click.option("--output", "-o", type=click.Path(), help="Write output to file instead of stdout.")
@click.pass_context
def llm_report(ctx: click.Context, json_only: bool, output: str | None) -> None:
    """Generate LLM provider introspection report.

    This command transparently reports which models and providers are accessible
    or known to the AI running in this production pipeline.

    Note: This command does not require database access.
    """
    from btcedu.utils.llm_introspection import format_full_report, generate_json_summary

    if json_only:
        content = json.dumps(generate_json_summary(), indent=2, ensure_ascii=False)
    else:
        content = format_full_report()

    if output:
        output_path = Path(output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(content, encoding="utf-8")
        click.echo(f"Report written to: {output_path}")
    else:
        click.echo(content)


@cli.command()
@click.option(
    "--episode-id",
    "episode_ids",
    multiple=True,
    required=True,
    help="Episode ID(s) to publish to YouTube (repeatable).",
)
@click.option("--force", is_flag=True, default=False, help="Re-publish even if already published.")
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Simulate upload without calling YouTube API.",
)
@click.option(
    "--privacy",
    type=click.Choice(["unlisted", "private", "public"]),
    default=None,
    help="Override the selected target's privacy default.",
)
@click.option(
    "--target",
    type=click.Choice(["test", "production"]),
    default=None,
    help="Override the profile's YouTube publish target.",
)
@click.pass_context
def publish(
    ctx: click.Context,
    episode_ids: tuple[str, ...],
    force: bool,
    dry_run: bool,
    privacy: str | None,
    target: str | None,
) -> None:
    """Publish approved episode video to YouTube (v2 pipeline, Sprint 11)."""
    from btcedu.core.publisher import publish_video

    settings = ctx.obj["settings"]
    if dry_run:
        settings.dry_run = True

    session = ctx.obj["session_factory"]()
    had_failure = False
    try:
        for eid in episode_ids:
            try:
                result = publish_video(
                    session,
                    eid,
                    settings,
                    force=force,
                    privacy=privacy,
                    target=target,
                )
                target_label = result.publish_target or target or "configured"
                if result.skipped:
                    click.echo(
                        f"[SKIP] {eid} -> {target_label} already uploaded at "
                        f"{result.youtube_url}"
                    )
                elif result.dry_run:
                    click.echo(
                        f"[DRY-RUN] {eid} -> would publish to {target_label} "
                        f"(video_id={result.youtube_video_id})"
                    )
                else:
                    click.echo(f"[OK] {eid} -> {target_label}: {result.youtube_url}")
            except Exception as e:
                had_failure = True
                click.echo(f"[FAIL] {eid}: {e}", err=True)
    finally:
        session.close()
    if had_failure:
        ctx.exit(1)


@cli.command(name="publish-review")
@click.option("--episode-id", required=True, help="Episode to prepare for final publish approval.")
@click.option(
    "--target",
    type=click.Choice(["test", "production"]),
    default=None,
    help="Override the profile's YouTube publish target.",
)
@click.option(
    "--privacy",
    type=click.Choice(["unlisted", "private", "public"]),
    default=None,
    help="Override the selected target's privacy default.",
)
@click.pass_context
def publish_review(
    ctx: click.Context,
    episode_id: str,
    target: str | None,
    privacy: str | None,
) -> None:
    """Create an artifact-bound final review for one YouTube target."""
    from btcedu.core.publisher import request_publish_review

    session = ctx.obj["session_factory"]()
    try:
        task = request_publish_review(
            session,
            episode_id,
            ctx.obj["settings"],
            target=target,
            privacy=privacy,
        )
        click.echo(f"[OK] Publish review {task.id} ready for {episode_id}")
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        session.close()


@cli.command(name="youtube-auth")
@click.option(
    "--target",
    type=click.Choice(["test", "production"]),
    default=None,
    help="OAuth target (default: YOUTUBE_DEFAULT_TARGET).",
)
@click.pass_context
def youtube_auth(ctx: click.Context, target: str | None) -> None:
    """Run OAuth2 authentication flow for YouTube Data API.

    Opens a browser window to authorize the app. Saves credentials to
    the target-specific configured credentials path.
    """
    from btcedu.services.youtube_service import authenticate, resolve_youtube_target

    settings = ctx.obj["settings"]
    target_config = resolve_youtube_target(settings, target_override=target)

    click.echo(f"YouTube target    : {target_config.name}")
    click.echo(f"Client secrets    : {target_config.client_secrets_path}")
    click.echo(f"Credentials output: {target_config.credentials_path}")
    click.echo("A browser window will open to authorize this target...")
    try:
        channel = authenticate(
            client_secrets_path=target_config.client_secrets_path,
            credentials_path=target_config.credentials_path,
            expected_channel_id=target_config.expected_channel_id,
            target_name=target_config.name,
        )
        click.echo(
            f"[OK] Authenticated {channel.get('channel_name')} "
            f"({channel.get('channel_id')})"
        )
        click.echo(f"[OK] Credentials saved to: {target_config.credentials_path}")
        if not target_config.expected_channel_id:
            click.echo(
                f"[ACTION] Set YOUTUBE_{target_config.name.upper()}_CHANNEL_ID="
                f"{channel.get('channel_id')} before uploading."
            )
    except Exception as e:
        raise click.ClickException(f"Authentication failed: {e}") from e


@cli.command(name="youtube-studio-login")
@click.pass_context
def youtube_studio_login(ctx: click.Context) -> None:
    """Open Chromium with the Studio upload profile to sign in once (run on the Pi desktop)."""
    import subprocess

    settings = ctx.obj["settings"]
    profile = Path(settings.youtube_studio_profile_dir).resolve()
    profile.mkdir(parents=True, exist_ok=True)
    profile.chmod(0o700)
    click.echo(f"Profile: {profile}\nSign in to YouTube Studio, then close the window.")
    subprocess.run(
        [
            settings.youtube_studio_chromium,
            f"--user-data-dir={profile}",
            "--password-store=basic",
            "https://studio.youtube.com",
        ],
        check=False,
    )


@cli.command(name="youtube-studio-check")
@click.pass_context
def youtube_studio_check(ctx: click.Context) -> None:
    """Verify the Studio upload profile is signed in to the expected channel."""
    from btcedu.services.youtube_service import YouTubeAuthError, resolve_youtube_target
    from btcedu.services.youtube_studio_service import YouTubeStudioService

    settings = ctx.obj["settings"]
    target = resolve_youtube_target(settings, {"publish_target": "production"})
    service = YouTubeStudioService(
        settings.youtube_studio_profile_dir,
        expected_channel_id=target.expected_channel_id,
        chromium_path=settings.youtube_studio_chromium,
        headless=True,
    )
    try:
        click.echo(f"[OK] Studio signed in, channel {service.check_session()}")
    except YouTubeAuthError as exc:
        raise click.ClickException(str(exc)) from exc


@cli.command(name="heygen-web-login")
@click.option("--port", default=9225, show_default=True, help="Local DevTools port.")
@click.pass_context
def heygen_web_login(ctx: click.Context, port: int) -> None:
    """Open the HeyGen web profile for a one-time sign-in via chrome://inspect."""
    import os
    import subprocess

    settings = ctx.obj["settings"]
    profile = Path(settings.heygen_web_profile_dir).expanduser().resolve()
    profile.mkdir(parents=True, exist_ok=True)
    profile.chmod(0o700)
    env = dict(os.environ)
    env.setdefault("WAYLAND_DISPLAY", "wayland-0")
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    click.echo(
        f"Profile: {profile}\n"
        f"On your PC open chrome://inspect/#devices, add localhost:{port}, inspect the\n"
        "HeyGen tab and sign in. Press Ctrl+C here when you see app.heygen.com."
    )
    try:
        subprocess.run(
            [
                settings.youtube_studio_chromium,
                "--ozone-platform=wayland",
                f"--user-data-dir={profile}",
                "--password-store=basic",
                "--remote-debugging-address=127.0.0.1",
                f"--remote-debugging-port={port}",
                # Google's native FedCM prompt is invisible over chrome://inspect.
                "--disable-features=FedCm",
                "https://app.heygen.com/login",
            ],
            env=env,
            check=False,
        )
    except KeyboardInterrupt:
        pass


def _heygen_web_service(settings, profile: str, output_dir: str = "data/heygen/clips"):
    from btcedu.core.anchor_config import resolve_anchor_config
    from btcedu.services.heygen_web_service import HeyGenWebService

    config = resolve_anchor_config(profile, settings)
    looks = config.active_looks
    template = looks[0].avatar_look_id if looks else config.avatar_id
    return HeyGenWebService(
        api_key=settings.heygen_api_key,
        output_dir=output_dir,
        template_video_id=template,
        profile_dir=settings.heygen_web_profile_dir,
        chromium_path=settings.youtube_studio_chromium,
        engine=config.engine,
        output_format=config.output_format,
        cost_per_second_usd=config.cost_per_second_usd,
    )


_HEYGEN_PROFILE = click.option(
    "--profile", default="tagesschau_tr", show_default=True, help="Content profile."
)


@cli.command(name="heygen-web-check")
@_HEYGEN_PROFILE
@click.pass_context
def heygen_web_check(ctx: click.Context, profile: str) -> None:
    """Verify the HeyGen web profile is signed in and record the credits left.

    The reading feeds the dashboard and alerts once a day below the threshold.
    """
    from btcedu.services.anchor_service import AnchorAPIError
    from btcedu.services.credits_service import HEYGEN_LOW_CREDITS, record_heygen_credits

    settings = ctx.obj["settings"]
    try:
        credits = _heygen_web_service(settings, profile).check_session()
    except AnchorAPIError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"[OK] HeyGen web signed in, {credits} credits left")
    with ctx.obj["session_factory"]() as session:
        try:
            snapshot = record_heygen_credits(session, settings, credits)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    if snapshot["credits"] < HEYGEN_LOW_CREDITS:
        click.echo(f"[WARN] below {HEYGEN_LOW_CREDITS} credits — top up the HeyGen plan")


@cli.command(name="heygen-web-clip")
@click.argument("audio", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--title", default="", help="Video title in HeyGen (default: file name).")
@click.option(
    "--output-dir", default="data/heygen/clips", show_default=True, help="Download folder."
)
@_HEYGEN_PROFILE
@click.pass_context
def heygen_web_clip(
    ctx: click.Context, audio: Path, title: str, output_dir: str, profile: str
) -> None:
    """Order one presenter clip for AUDIO in the HeyGen web app and download it."""
    from btcedu.services.anchor_service import AnchorAPIError, AnchorRequest

    service = _heygen_web_service(ctx.obj["settings"], profile, output_dir)
    request = AnchorRequest(
        source_image_path="",
        source_image_url="",
        audio_path=str(audio),
        chapter_id=title or audio.stem,
    )
    try:
        video_id = service.submit_anchor_video(request)
        click.echo(f"Ordered {video_id}; waiting for HeyGen ...")
        response = service.collect_anchor_video(video_id, request)
    except AnchorAPIError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(
        f"[OK] {response.video_path} ({response.duration_seconds:.1f}s, "
        f"{response.size_bytes / 1e6:.1f} MB)"
    )


@cli.command(name="youtube-status")
@click.option(
    "--target",
    type=click.Choice(["test", "production"]),
    default=None,
    help="Target to inspect (default: YOUTUBE_DEFAULT_TARGET).",
)
@click.pass_context
def youtube_status(ctx: click.Context, target: str | None) -> None:
    """Check target-specific YouTube credential configuration."""
    from btcedu.services.youtube_service import (
        YOUTUBE_CAPTIONS_INSERT_QUOTA_UNITS,
        YOUTUBE_CHANNELS_LIST_QUOTA_UNITS,
        YOUTUBE_THUMBNAILS_SET_QUOTA_UNITS,
        YOUTUBE_VIDEOS_INSERT_DAILY_LIMIT,
        check_token_status,
        resolve_youtube_target,
    )

    settings = ctx.obj["settings"]
    target_config = resolve_youtube_target(settings, target_override=target)

    try:
        status = check_token_status(credentials_path=target_config.credentials_path)
        has_creds = "error" not in status or "No credentials" not in status.get("error", "")
        click.echo(f"Target           : {target_config.name}")
        click.echo(f"Expected channel : {target_config.expected_channel_id or '(not configured)'}")
        click.echo(f"Default privacy  : {target_config.default_privacy}")
        click.echo(f"Credentials file : {target_config.credentials_path}")
        click.echo(f"Credentials exist: {has_creds}")
        if has_creds:
            click.echo(f"Token valid      : {status.get('valid', False)}")
            click.echo(f"Token expired    : {status.get('expired', 'N/A')}")
            click.echo(f"Expiry           : {status.get('expiry', 'N/A')}")
            click.echo(f"Can refresh      : {status.get('can_refresh', False)}")
        if "error" in status:
            click.echo(f"Error            : {status['error']}")
        click.echo(
            f"Quota model      : videos.insert 1 call ({YOUTUBE_VIDEOS_INSERT_DAILY_LIMIT}/day "
            "bucket); general units "
            f"channel={YOUTUBE_CHANNELS_LIST_QUOTA_UNITS}, "
            f"thumbnail={YOUTUBE_THUMBNAILS_SET_QUOTA_UNITS}, "
            f"captions={YOUTUBE_CAPTIONS_INSERT_QUOTA_UNITS}"
        )
    except Exception as e:
        raise click.ClickException(f"Could not check status: {e}") from e


@cli.command(name="thumbnail")
@click.argument("episode_id")
@click.option("--n", "n_candidates", type=int, default=3, help="Number of thumbnail candidates")
@click.option("--force", is_flag=True, help="Regenerate even if candidates exist")
@click.pass_context
def thumbnail_cmd(ctx: click.Context, episode_id: str, n_candidates: int, force: bool) -> None:
    """Generate 3 YouTube thumbnail candidates for an episode (Ideogram v2)."""
    from btcedu.core.thumbnail_generator import generate_thumbnails

    settings = ctx.obj["settings"]
    session_factory = ctx.obj["session_factory"]
    with session_factory() as session:
        result = generate_thumbnails(
            session, episode_id, settings, n_candidates=n_candidates, force=force
        )
    click.echo(f"Generated {len(result.candidates)} thumbnail candidate(s) for {episode_id}")
    for c in result.candidates:
        click.echo(f"  [{c.variant}] {c.file_path} — hook: {c.hook_text!r} — ${c.cost_usd:.3f}")
    click.echo(f"Total cost: ${result.total_cost_usd:.3f}")


@cli.command(name="credits")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON")
@click.pass_context
def credits_cmd(ctx: click.Context, as_json: bool) -> None:
    """Show live credits/balances and rolling spend for all external APIs."""
    from btcedu.services.credits_service import get_all_credits, to_dict

    settings = ctx.obj["settings"]
    session_factory = ctx.obj["session_factory"]
    with session_factory() as session:
        statuses = get_all_credits(session, settings)

    if as_json:
        click.echo(json.dumps([to_dict(s) for s in statuses], indent=2, default=str))
        return

    def _emoji(status: str) -> str:
        return {"ok": "🟢", "warn": "🟡", "critical": "🔴", "unknown": "⚪"}.get(status, "⚪")

    timestamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    click.echo(f"\n=== 💳 API Credits & Usage (as of {timestamp}) ===\n")
    for s in statuses:
        icon = _emoji(s.status)
        click.echo(f"{icon} {s.display_name}")
        if s.kind == "live_balance":
            if s.balance_usd is not None:
                click.echo(f"    Balance: ${s.balance_usd:,.3f}")
            if s.chars_limit is not None:
                remaining = (s.chars_limit or 0) - (s.chars_used or 0)
                pct = 100.0 * (s.chars_used or 0) / max(s.chars_limit, 1)
                click.echo(
                    f"    Characters: {s.chars_used:,} / {s.chars_limit:,}  "
                    f"({pct:.0f}% used, {remaining:,} left)"
                )
            if s.tier:
                click.echo(f"    Tier: {s.tier}")
            if s.credits_remaining is not None:
                click.echo(f"    Credits: {s.credits_remaining:,} left ({s.credit_snapshot_at})")
            elif s.provider == "heygen" and s.note:
                click.echo(f"    ({s.note})")
        else:  # usage_tracking
            click.echo(
                f"    Spent today: ${s.spent_today_usd or 0:.2f}  |  "
                f"7d: ${s.spent_7d_usd or 0:.2f}  |  "
                f"30d: ${s.spent_30d_usd or 0:.2f}"
            )
            if s.note:
                click.echo(f"    ({s.note})")
        if s.dashboard_url:
            click.echo(f"    ↗ {s.dashboard_url}")
        if s.error:
            click.echo(f"    ⚠ Error: {s.error}")
        click.echo()


@cli.command(name="weather-render")
@click.argument("episode_id")
@click.option("--force", is_flag=True, default=False, help="Force re-render even if current.")
@click.option("--chapter-id", default=None, help="Render a specific chapter only.")
@click.option(
    "--narration",
    default=None,
    help="Override narration text (for testing/preview without an episode).",
)
@click.option(
    "--broadcast-date",
    default=None,
    help="Broadcast date (YYYY-MM-DD) used to resolve relative day references.",
)
@click.pass_context
def weather_render_cmd(
    ctx: click.Context,
    episode_id: str,
    force: bool,
    chapter_id: str | None,
    narration: str | None,
    broadcast_date: str | None,
) -> None:
    """Render weather visual for a specific episode or test narration.

    Uses the deterministic weather renderer: detect → extract → validate →
    plan → render. Outputs a branded 1920x1080 weather card.

    Episode mode delegates to generate_images() for proper manifest/provenance/
    downstream invalidation. Direct --narration mode exits nonzero when
    validation blocks.
    """
    settings = ctx.obj["settings"]

    if narration:
        # Direct narration mode (testing/preview) — standalone, no manifest
        from btcedu.core.weather.extractor import extract_weather_data
        from btcedu.core.weather.renderer import render_weather_visual
        from btcedu.core.weather.scene_planner import plan_weather_scenes
        from btcedu.core.weather.validator import validate_weather_data

        output_dir = Path(settings.outputs_dir) / episode_id / "images"
        output_dir.mkdir(parents=True, exist_ok=True)

        from datetime import date as _date

        parsed_broadcast = _date.fromisoformat(broadcast_date) if broadcast_date else None
        weather_data = extract_weather_data(
            narration,
            story_id=chapter_id or "weather_test",
            broadcast_date=parsed_broadcast,
        )
        validation = validate_weather_data(weather_data, narration)
        scene_plan = plan_weather_scenes(weather_data, 30.0)
        target = output_dir / f"{chapter_id or 'weather_test'}_weather.png"
        result = render_weather_visual(
            weather_data,
            scene_plan,
            target,
            force=force,
        )
        click.echo("Detection: weather narration provided directly")
        click.echo(f"Regions: {len(weather_data.regions)}")
        click.echo(f"Validation: {'PASS' if validation.valid else 'BLOCKED'}")
        click.echo(f"Render: {result.fallback_level} → {result.output_path}")
        if result.findings:
            for finding in result.findings:
                click.echo(f"  [{finding.severity.value}] {finding.message}")
        # Exit nonzero when validation/render blocked
        if validation.publish_blocked or not result.success:
            ctx.exit(1)
        return

    # Episode mode: delegate to generate_images for proper manifest/provenance
    session_factory = ctx.obj["session_factory"]
    session = session_factory()
    try:
        from btcedu.core.image_generator import generate_images

        result = generate_images(
            session,
            episode_id,
            settings,
            force=force,
            chapter_id=chapter_id,
        )
        click.echo(
            f"Image generation complete: {result.image_count} images "
            f"({result.deterministic_count} deterministic, "
            f"{result.generated_count} generated, {result.failed_count} failed)"
        )
        if result.failed_count > 0:
            ctx.exit(1)
    except (ValueError, FileNotFoundError, RuntimeError) as e:
        raise click.ClickException(str(e))
    finally:
        session.close()


@cli.command(name="notify-test")
@click.option("--message", default=None, help="Custom message text.")
@click.pass_context
def notify_test(ctx: click.Context, message: str | None) -> None:
    """Send a test notification through the WhatsApp service."""
    from btcedu.services.notify_service import send_notification

    settings = ctx.obj["settings"]
    if not settings.notify_whatsapp_enabled:
        raise click.ClickException(
            "WhatsApp notifications are disabled. Set NOTIFY_WHATSAPP_ENABLED=true in .env"
        )
    text = message or "\u2705 btcedu Testnachricht - Benachrichtigungen funktionieren."
    if send_notification(settings, text):
        click.echo(f"[OK] Notification sent via {settings.notify_whatsapp_url}")
    else:
        raise click.ClickException(
            f"Notification was not accepted by {settings.notify_whatsapp_url} - "
            "check that the whatsapp service is running (systemctl status whatsapp)."
        )


@cli.group(name="roadmap-chat")
def roadmap_chat() -> None:
    """Talk to the roadmap coordinator (dashboard and WhatsApp)."""


@roadmap_chat.command(name="inbound")
@click.argument("text")
@click.pass_context
def roadmap_chat_inbound(ctx: click.Context, text: str) -> None:
    """Hand one WhatsApp message to the coordinator; prints the acknowledgement."""
    from btcedu.core import roadmap_agent

    try:
        click.echo(roadmap_agent.handle_inbound(ctx.obj["settings"], text))
    except roadmap_agent.ChatError as exc:
        click.echo(str(exc))


@roadmap_chat.command(name="status")
@click.pass_context
def roadmap_chat_status(ctx: click.Context) -> None:
    """Show what the coordinator and its agents are doing."""
    from btcedu.core import roadmap_agent

    click.echo(roadmap_agent.status_text(ctx.obj["settings"]))


@cli.command(name="media-sync")
@click.option("--entry", "only", default=None, help="Sync a single collection key.")
@click.option("--pause", default=3.0, show_default=True, help="Seconds between downloads.")
@click.pass_context
def media_sync(ctx: click.Context, only: str | None, pause: float) -> None:
    """Mirror the free-photo collection from Wikimedia Commons into data/media-library."""
    from btcedu.core.media_library import library_root, sync_library

    settings = ctx.obj["settings"]
    summary = sync_library(settings, only=only, pause=pause)
    click.echo(
        f"[OK] {summary['entries']} entries synced, {summary['new_files']} new files "
        f"in {library_root(settings)}"
    )
    if summary["failed"]:
        click.echo(f"[WARN] failed: {', '.join(summary['failed'])}")
    if summary["stopped"]:
        raise click.ClickException(f"Stopped early, {summary['stopped']}")


@cli.command(name="generate-password-hash")
def generate_password_hash_command() -> None:
    """Create the dashboard operator password hash for WEB_OPERATOR_PASSWORD_HASH.

    The password is never an argument and never a prompt that echoes, so it does
    not reach the shell history, the process list or the terminal scrollback.
    Only the hash is printed; no configuration file is touched, because writing
    into `.env` from a helper is exactly how a credential ends up committed.
    """
    import getpass

    from werkzeug.security import generate_password_hash

    try:
        password = getpass.getpass("Passwort: ")
        confirmation = getpass.getpass("Passwort wiederholen: ")
    except (EOFError, KeyboardInterrupt) as exc:
        raise click.ClickException("Abgebrochen.") from exc

    if not password:
        raise click.ClickException("Kein Passwort eingegeben.")
    if password != confirmation:
        raise click.ClickException("Die beiden Eingaben stimmen nicht überein.")
    if len(password) < 12:
        raise click.ClickException(
            "Das Passwort muss mindestens 12 Zeichen haben. Es schützt jede "
            "Freigabe, jeden Provideraufruf und jede Kostenentscheidung."
        )

    click.echo("")
    click.echo("WEB_OPERATOR_PASSWORD_HASH=" + generate_password_hash(password))
    click.echo("")
    click.echo("Diese Zeile in .env beziehungsweise die systemd-EnvironmentFile eintragen.")
    click.echo("Das Klartextpasswort nirgends speichern.")


@cli.command(name="anchor-readiness")
@click.option(
    "--profile",
    default="tagesschau_tr",
    help="Content profile whose anchor configuration should be checked.",
)
@click.option(
    "--json",
    "json_output",
    is_flag=True,
    default=False,
    help="Emit the versioned machine-readable report instead of text.",
)
@click.option(
    "--online",
    is_flag=True,
    default=False,
    help="Additionally run free, read-only provider checks (no upload, no generation).",
)
@click.option(
    "--studio-mode",
    type=click.Choice(["alpha_webm", "opaque_mp4"], case_sensitive=False),
    default=None,
    help="Which studio compositing mode to check against. Defaults to the profile's.",
)
@click.pass_context
def anchor_readiness(
    ctx: click.Context,
    profile: str,
    json_output: bool,
    online: bool,
    studio_mode: str | None,
) -> None:
    """Check whether the ALMANYA24 presenter may and can be generated.

    The default run is entirely offline and free. Exit codes: 0 ready,
    1 warnings only, 2 blocked, 3 usage error.

    Examples:

        btcedu anchor-readiness --profile tagesschau_tr
        btcedu anchor-readiness --profile tagesschau_tr --json
        btcedu anchor-readiness --profile tagesschau_tr --studio-mode opaque_mp4
        btcedu anchor-readiness --profile tagesschau_tr --online
    """
    from btcedu.core.anchor_readiness import (
        EXIT_USAGE,
        evaluate_readiness,
        format_report,
        online_notice,
        resolve_studio_mode,
    )

    settings = ctx.obj["settings"]

    try:
        from btcedu.core.anchor_config import resolve_anchor_config

        config = resolve_anchor_config(profile, settings)
    except Exception:  # noqa: BLE001 - the report says why; the mode still needs a default
        config = None
    mode = resolve_studio_mode(config, studio_mode)

    if online and not json_output:
        # Printed before the first request, so the promise is visible rather
        # than merely documented.
        click.echo(online_notice())
        click.echo("")

    try:
        session = ctx.obj["session_factory"]()
    except Exception:  # noqa: BLE001 - readiness still works without a database
        session = None

    try:
        report = evaluate_readiness(
            profile,
            settings,
            studio_mode=mode,
            online=online,
            session=session,
        )
    except Exception as exc:  # noqa: BLE001 - a broken invocation is exit code 3
        click.echo(f"Readiness could not be evaluated: {exc}", err=True)
        ctx.exit(EXIT_USAGE)
        return
    finally:
        if session is not None:
            session.close()

    if json_output:
        click.echo(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        click.echo(format_report(report))
    ctx.exit(report.exit_code)


@cli.group(name="avatar-reconcile")
@click.pass_context
def avatar_reconcile(ctx: click.Context) -> None:
    """Resolve avatar jobs whose outcome the pipeline refuses to guess."""
    pass


@avatar_reconcile.command(name="list")
@click.option("--episode-id", default="", help="Restrict to one episode.")
@click.option("--all", "show_all", is_flag=True, default=False, help="Include settled jobs.")
@click.option("--json", "json_output", is_flag=True, default=False, help="Machine-readable output.")
@click.pass_context
def avatar_reconcile_list(
    ctx: click.Context, episode_id: str, show_all: bool, json_output: bool
) -> None:
    """List avatar jobs awaiting an operator decision."""
    from btcedu.core.avatar_reconcile import list_jobs

    session = ctx.obj["session_factory"]()
    try:
        views = list_jobs(session, episode_id=episode_id, unresolved_only=not show_all)
    finally:
        session.close()

    if json_output:
        click.echo(
            json.dumps(
                {"schema_version": 1, "jobs": [v.to_dict() for v in views]},
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if not views:
        click.echo("No avatar jobs awaiting reconciliation.")
        return

    click.echo(
        f"{'ID':<6} {'Episode':<18} {'Scene':<16} {'Status':<20} "
        f"{'Provider job':<24} {'USD':>7} {'Age/h':>7}"
    )
    click.echo("-" * 100)
    for view in views:
        click.echo(
            f"{view.job_id:<6} {view.episode_id[:18]:<18} {view.scene_id[:16]:<16} "
            f"{view.status:<20} {(view.provider_job_id or '-')[:24]:<24} "
            f"{view.reserved_cost_usd:>7.3f} {view.age_hours:>7.1f}"
        )


@avatar_reconcile.command(name="inspect")
@click.option("--job-id", required=True, type=int, help="Ledger id of the job.")
@click.option("--json", "json_output", is_flag=True, default=False, help="Machine-readable output.")
@click.pass_context
def avatar_reconcile_inspect(ctx: click.Context, job_id: int, json_output: bool) -> None:
    """Show everything locally known about one job. No provider access."""
    from btcedu.core.avatar_reconcile import ReconciliationError, inspect_job

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    try:
        data = inspect_job(session, job_id, outputs_dir=settings.outputs_dir)
    except ReconciliationError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        session.close()

    if json_output:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))
        return

    job = data["job"]
    click.echo(f"Job {job['job_id']}: {job['episode_id']} / {job['scene_id']}")
    click.echo(f"  status         {job['status']}")
    click.echo(f"  provider       {job['provider']} ({job['engine'] or 'engine unset'})")
    click.echo(f"  provider job   {job['provider_job_id'] or '-'}")
    click.echo(f"  look           {job['look_id'] or '-'}")
    click.echo(f"  reserved cost  {job['reserved_cost_usd']:.3f} USD")
    click.echo(f"  age            {job['age_hours']:.1f} h, {job['attempt_count']} attempt(s)")
    click.echo(f"  content hash   {data['hashes']['content_hash']}")
    click.echo(
        f"  output         {data['files']['output_path'] or '-'} "
        f"({'present' if data['files']['output_exists'] else 'absent'})"
    )
    click.echo(f"  manifest       {data['manifest_status']}")
    if job["note"]:
        click.echo(f"  note           {job['note']}")
    if data["audit"]:
        click.echo("  audit:")
        for entry in data["audit"]:
            click.echo(
                f"    {entry['created_at']} {entry['action']} "
                f"{entry['from_status']}->{entry['to_status']} by {entry['operator_ref']}"
            )
    click.echo("")
    click.echo(f"Next safe action: {data['next_safe_action']}")


@avatar_reconcile.command(name="attach")
@click.option("--job-id", required=True, type=int, help="Ledger id of the job.")
@click.option("--provider-job-id", required=True, help="Provider job id found by the operator.")
@click.option("--operator-ref", required=True, help="Non-personal operator reference.")
@click.option("--note", required=True, help="What established that this job belongs here.")
@click.option(
    "--confirm",
    is_flag=True,
    default=False,
    help="Required. Attaching a job id by hand is an assertion, not a lookup.",
)
@click.pass_context
def avatar_reconcile_attach(
    ctx: click.Context,
    job_id: int,
    provider_job_id: str,
    operator_ref: str,
    note: str,
    confirm: bool,
) -> None:
    """Bind a manually identified provider job id to a held job."""
    from btcedu.core.avatar_reconcile import ReconciliationError, attach_provider_job_id
    from btcedu.core.operator_identity import cli_operator

    session = ctx.obj["session_factory"]()
    try:
        job = attach_provider_job_id(
            session,
            job_id,
            provider_job_id=provider_job_id,
            operator_ref=cli_operator(operator_ref),
            note=note,
            confirm=confirm,
        )
        click.echo(f"[OK] job {job_id} now carries provider job {job.provider_job_id}")
    except ReconciliationError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        session.close()


@avatar_reconcile.command(name="resolve")
@click.option("--job-id", required=True, type=int, help="Ledger id of the job.")
@click.option(
    "--decision",
    required=True,
    type=click.Choice(
        ["running", "delivered", "not-billed", "unresolved", "abandon"], case_sensitive=False
    ),
    help="What the provider confirmed, or what the operator decided.",
)
@click.option("--note", required=True, help="Reason and evidence. Required for every decision.")
@click.option("--operator-ref", required=True, help="Non-personal operator reference.")
@click.option("--output-path", default="", help="Collected clip, required for 'delivered'.")
@click.option("--duration-seconds", default=0.0, type=float, help="Clip duration for 'delivered'.")
@click.option("--cost-usd", default=None, type=float, help="Actual billed cost, if known.")
@click.option("--provider-job-id", default="", help="Provider job the decision refers to.")
@click.pass_context
def avatar_reconcile_resolve(
    ctx: click.Context,
    job_id: int,
    decision: str,
    note: str,
    operator_ref: str,
    output_path: str,
    duration_seconds: float,
    cost_usd: float | None,
    provider_job_id: str,
) -> None:
    """Record an operator decision about a held avatar job.

    A provider job nobody can find is never resolved as 'not-billed': after the
    provider's retention window a 404 proves only that the video expired, not
    that it was free. Use 'unresolved' or 'abandon' instead.
    """
    from btcedu.core.avatar_reconcile import ReconciliationError, resolve
    from btcedu.core.operator_identity import cli_operator

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    try:
        job = resolve(
            session,
            job_id,
            decision=decision.lower(),
            note=note,
            operator_ref=cli_operator(operator_ref),
            output_path=output_path,
            duration_seconds=duration_seconds,
            cost_usd=cost_usd,
            provider_job_id=provider_job_id,
            outputs_dir=settings.outputs_dir,
        )
        click.echo(f"[OK] job {job_id} recorded as {decision.lower()} -> status {job.status}")
    except ReconciliationError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        session.close()


@cli.command(name="avatar-status")
@click.argument("episode_id")
@click.option("--json", "json_output", is_flag=True, default=False, help="Machine-readable output.")
@click.pass_context
def avatar_status(ctx: click.Context, episode_id: str, json_output: bool) -> None:
    """Show what the avatar stage of one episode is doing right now."""
    import json as _json

    from btcedu.core.anchor_config import resolve_anchor_config
    from btcedu.core.avatar_runtime import runtime_snapshot
    from btcedu.models.episode import Episode

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    try:
        episode = session.query(Episode).filter(Episode.episode_id == episode_id).first()
        if episode is None:
            raise click.ClickException(f"Episode not found: {episode_id}")
        profile = getattr(episode, "content_profile", None) or settings.default_content_profile
        config = resolve_anchor_config(profile, settings)
        snapshot = runtime_snapshot(
            session,
            episode_id,
            provider=config.provider,
            max_concurrent_jobs=config.max_concurrent_jobs,
        )
        if json_output:
            click.echo(_json.dumps(snapshot, indent=2))
            return

        breaker = snapshot["circuit_breaker"]
        click.echo(f"Episode:      {episode_id} ({profile})")
        click.echo(f"Provider:     {snapshot['provider']}")
        click.echo(
            f"Jobs:         {snapshot['active_jobs']} active, "
            f"{snapshot['available_slots']} slot(s) free of "
            f"{snapshot['max_concurrent_jobs']}, "
            f"{snapshot['waiting_submits']} waiting"
        )
        if snapshot["next_poll_at"]:
            click.echo(f"Next poll:    {snapshot['next_poll_at']}")
        if snapshot["last_error_type"]:
            click.echo(
                f"Last error:   {snapshot['last_error_type']} "
                f"(HTTP {snapshot['last_status_code']}), "
                f"{snapshot['retry_count']} retr(y/ies) so far"
            )
        click.echo(
            f"Breaker:      {breaker['state']} "
            f"({'submissions allowed' if breaker['submissions_allowed'] else 'submissions held'})"
        )
        click.echo(
            f"Cost:         ${snapshot['cost_actual_usd']:.4f} spent, "
            f"${snapshot['cost_reserved_usd']:.4f} reserved, "
            f"${snapshot['cost_unresolved_usd']:.4f} unresolved"
        )
        validation = snapshot["validation"]
        click.echo(
            f"Clips:        {validation['validated']} validated, "
            f"{validation['quarantined']} quarantined, {validation['pending']} pending"
        )
        for job in snapshot["jobs"]:
            click.echo(
                f"  - {job['scene_id']:<16} {job['status']:<20} "
                f"{job['validation_status']:<12} ${job['cost_usd']:.4f}"
            )
    finally:
        session.close()


@cli.group(name="avatar-breaker")
@click.pass_context
def avatar_breaker_group(ctx: click.Context) -> None:
    """Inspect and reset the provider circuit breaker."""
    pass


@avatar_breaker_group.command(name="status")
@click.option("--provider", default="heygen", help="Avatar provider.")
@click.option("--json", "json_output", is_flag=True, default=False, help="Machine-readable output.")
@click.pass_context
def avatar_breaker_status(ctx: click.Context, provider: str, json_output: bool) -> None:
    """Show whether new avatar submissions are currently allowed."""
    import json as _json

    from btcedu.core import avatar_breaker as breaker_module

    session = ctx.obj["session_factory"]()
    try:
        view = breaker_module.status(session, provider)
        if json_output:
            click.echo(_json.dumps(view.to_dict(), indent=2))
            return
        click.echo(f"Provider:     {view.provider}")
        click.echo(f"State:        {view.state}")
        click.echo(f"Submissions:  {'allowed' if view.submissions_allowed else 'held'}")
        click.echo(f"Failures:     {view.consecutive_failures} consecutive")
        if view.reason:
            click.echo(f"Reason:       {view.reason}")
        if view.cooldown_remaining_seconds:
            click.echo(f"Cooldown:     {view.cooldown_remaining_seconds:.0f}s remaining")
    finally:
        session.close()


@avatar_breaker_group.command(name="reset")
@click.option("--provider", default="heygen", help="Avatar provider.")
@click.option("--operator-ref", required=True, help="Non-confidential operator reference.")
@click.option("--note", required=True, help="Why the provider condition is considered resolved.")
@click.pass_context
def avatar_breaker_reset(ctx: click.Context, provider: str, operator_ref: str, note: str) -> None:
    """Close the breaker again after a human checked the provider.

    Deliberately manual and audited: the breaker opened because something was
    wrong, and forgetting that automatically is how an account gets locked or a
    quota gets burned twice.
    """
    from btcedu.core import avatar_breaker as breaker_module

    session = ctx.obj["session_factory"]()
    try:
        from btcedu.core.operator_identity import cli_operator

        ref = cli_operator(operator_ref)
        view = breaker_module.reset(session, provider, operator_ref=ref, note=note)
        click.echo(f"[OK] breaker for {provider} reset to {view.state} by {ref}")
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        session.close()


@cli.command(name="smoke-test-almanya24")
@click.option("--keep", is_flag=True, default=False,
              help="Keep the generated artifacts instead of deleting them.")
@click.option("--dir", "target_dir", default="",
              help="Where to build the run (default: a temporary directory).")
def smoke_test_almanya24(keep: bool, target_dir: str) -> None:
    """Run one whole synthetic ALMANYA24 episode, offline and for free.

    Builds a complete throwaway episode — studio, media, narration, look pool,
    consent record and profile — and drives it through the real pipeline from
    the shot list to a simulated private upload. HeyGen and YouTube are local
    doubles: no network, no credentials, no production database, no cost, and
    no video is published anywhere.

    Everything it can prove is structural: ordering, hashes, ledger entries,
    review stops and refusals. Nothing it produces says anything about how the
    real presenter will look; only the HeyGen pilot can show that.
    """
    import shutil as _shutil
    import tempfile

    from btcedu.core.almanya24_smoke import SMOKE_MARKER, SmokeError, build_world, run_dry_run

    root = Path(target_dir) if target_dir else Path(tempfile.mkdtemp(prefix="almanya24-smoke-"))
    root.mkdir(parents=True, exist_ok=True)
    click.echo(f"[{SMOKE_MARKER}] synthetic ALMANYA24 dry run in {root}")
    click.echo(f"[{SMOKE_MARKER}] no provider is contacted and nothing is published")

    world = None
    try:
        world = build_world(root, real_media=True)
        result = run_dry_run(world, echo=lambda message: click.echo(f"  {message}"))
    except SmokeError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        if world is not None:
            world.close()

    click.echo("")
    for phase in result.phases:
        click.echo(f"  {'[OK]  ' if phase.ok else '[FAIL]'} {phase.name}: {phase.detail}")

    click.echo("")
    click.echo(f"  presenter clips ordered : {result.anchor_orders}")
    click.echo(f"  simulated avatar cost   : ${result.anchor_cost_usd:.4f} (not billed)")
    click.echo(f"  simulated uploads       : {len(result.uploads)}")
    for upload in result.uploads:
        click.echo(f"    -> {upload['title']} [{upload['privacy_status']}]")

    if keep and result.video_path:
        click.echo("")
        click.echo(f"  test video: {result.video_path}")
        click.echo("  SYNTHETIC FIXTURE — not broadcast material")
    elif not keep:
        _shutil.rmtree(root, ignore_errors=True)
        click.echo("")
        click.echo("  artifacts removed (use --keep to inspect them)")

    if not result.ok:
        raise click.ClickException("the synthetic dry run did not complete")
    click.echo("")
    click.echo(f"[{SMOKE_MARKER}] dry run complete")


@cli.group(name="site")
def site_group() -> None:
    """Public ALMANYA24 website: publish, build, switch, reconcile.

    Every command here is manual on purpose. Nothing in the pipeline may put an
    article in front of readers on its own.
    """


@site_group.command(name="publish")
@click.argument("article_revision_id")
@click.option("--section", default="haber", help="Public section for this topic.")
@click.option("--operator", required=True, help="Who is publishing.")
@click.option("--correction", default="", help="Reader-visible reason for a replacement.")
@click.pass_context
def site_publish(
    ctx: click.Context,
    article_revision_id: str,
    section: str,
    operator: str,
    correction: str,
) -> None:
    """Offer an approved article revision under its public address."""
    from btcedu.core.editorial.public import PublicationBlocked, publish_article
    from btcedu.models.article import ArticleRevision

    session = ctx.obj["session_factory"]()
    try:
        article = (
            session.query(ArticleRevision)
            .filter_by(article_revision_id=article_revision_id)
            .one_or_none()
        )
        if article is None:
            raise click.ClickException(f"Unknown article revision {article_revision_id}")
        try:
            publication = publish_article(
                session,
                article,
                operator_ref=f"cli:{operator}",
                section=section,
                correction_summary=correction,
            )
        except PublicationBlocked as exc:
            raise click.ClickException(f"Not publishable: {exc}") from exc
        click.echo(f"[OK] /{publication.section}/{publication.slug}/ ({publication.status})")
    finally:
        session.close()


@site_group.command(name="withdraw")
@click.argument("slug")
@click.option("--operator", required=True, help="Who is withdrawing.")
@click.option("--reason", required=True, help="Reader-visible reason.")
@click.pass_context
def site_withdraw(ctx: click.Context, slug: str, operator: str, reason: str) -> None:
    """Take an article back and leave a tombstone in its place."""
    from btcedu.core.editorial.public import withdraw_publication
    from btcedu.models.publication import Publication

    session = ctx.obj["session_factory"]()
    try:
        publication = session.query(Publication).filter_by(slug=slug).one_or_none()
        if publication is None:
            raise click.ClickException(f"Unknown publication {slug}")
        withdraw_publication(
            session, publication, operator_ref=f"cli:{operator}", summary=reason
        )
        click.echo(f"[OK] withdrawn: /{publication.section}/{publication.slug}/")
    finally:
        session.close()


@site_group.command(name="build")
@click.option("--operator", default="", help="Who triggered the build.")
@click.option("--switch/--no-switch", default=False, help="Point 'current' at the result.")
@click.pass_context
def site_build(ctx: click.Context, operator: str, switch: bool) -> None:
    """Render the public site into a fresh release directory."""
    from btcedu.core.editorial.site_export import SiteConfig, build_site, switch_release

    settings = ctx.obj["settings"]
    root = Path(settings.newsroom_site_dir)
    session = ctx.obj["session_factory"]()
    try:
        result = build_site(
            session,
            root=root,
            config=SiteConfig.from_settings(settings),
            operator_ref=f"cli:{operator}" if operator else "",
        )
        click.echo(
            f"[OK] release {result.release_id}: {result.article_count} articles, "
            f"{result.withdrawn_count} tombstones -> {result.directory}"
        )
        for slug, reasons in result.skipped:
            click.echo(f"[SKIP] {slug}: {'; '.join(reasons)}")
        if switch:
            pointer = switch_release(session, root=root, release_id=result.release_id)
            click.echo(f"[OK] live: {pointer}")
    finally:
        session.close()


@site_group.command(name="switch")
@click.argument("release_id")
@click.pass_context
def site_switch(ctx: click.Context, release_id: str) -> None:
    """Point the public directory at a finished release."""
    from btcedu.core.editorial.site_export import switch_release

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    try:
        pointer = switch_release(
            session, root=Path(settings.newsroom_site_dir), release_id=release_id
        )
        click.echo(f"[OK] live: {pointer}")
    finally:
        session.close()


@site_group.command(name="reconcile")
@click.pass_context
def site_reconcile(ctx: click.Context) -> None:
    """Clean up unreferenced builds after a crash; never touch what is served."""
    from btcedu.core.editorial.site_export import live_release, reconcile_releases

    settings = ctx.obj["settings"]
    session = ctx.obj["session_factory"]()
    try:
        removed = reconcile_releases(session, root=Path(settings.newsroom_site_dir))
        live = live_release(session)
        click.echo(f"[OK] removed {len(removed)} unreferenced build(s)")
        click.echo(f"[OK] live release: {live.release_id if live else 'none'}")
    finally:
        session.close()


@cli.group(name="topics")
def topics_group() -> None:
    """Topic graph: proposals, merges, reverts.

    A proposal is a suggestion that two broadcasts are the same story. Only an
    operator turns it into a link, because a wrong merge silently rewrites what
    a reader is told happened.
    """


@topics_group.command(name="proposals")
@click.option("--limit", default=20, show_default=True, help="How many to list.")
@click.pass_context
def topics_proposals(ctx: click.Context, limit: int) -> None:
    """List open update proposals."""
    from btcedu.models.editorial import Topic
    from btcedu.models.topic_graph import ProposalStatus, UpdateProposal

    session = ctx.obj["session_factory"]()
    try:
        proposals = (
            session.query(UpdateProposal)
            .filter_by(status=ProposalStatus.OPEN.value)
            .order_by(UpdateProposal.score.desc())
            .limit(limit)
            .all()
        )
        if not proposals:
            click.echo("no open proposals")
            return
        for proposal in proposals:
            topic = session.get(Topic, proposal.topic_id)
            title = topic.title if topic is not None else "?"
            click.echo(
                f"{proposal.proposal_id}  score={proposal.score:.2f}  "
                f"topic={title!r}  signals={proposal.signals}"
            )
    finally:
        session.close()


def _load_proposal(session, proposal_id: str):
    from btcedu.models.topic_graph import UpdateProposal

    proposal = (
        session.query(UpdateProposal).filter_by(proposal_id=proposal_id).one_or_none()
    )
    if proposal is None:
        raise click.ClickException(f"Unknown proposal {proposal_id}")
    return proposal


@topics_group.command(name="accept")
@click.argument("proposal_id")
@click.option("--operator", required=True, help="Who is accepting.")
@click.pass_context
def topics_accept(ctx: click.Context, proposal_id: str, operator: str) -> None:
    """Attach the proposed broadcast to the topic. This publishes nothing."""
    from btcedu.core.editorial.topics import TopicGraphError, accept_proposal

    session = ctx.obj["session_factory"]()
    try:
        proposal = _load_proposal(session, proposal_id)
        try:
            accept_proposal(session, proposal, operator_ref=f"cli:{operator}")
        except (TopicGraphError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"[OK] accepted {proposal_id}")
    finally:
        session.close()


@topics_group.command(name="reject")
@click.argument("proposal_id")
@click.option("--operator", required=True, help="Who is rejecting.")
@click.pass_context
def topics_reject(ctx: click.Context, proposal_id: str, operator: str) -> None:
    """Decline a proposed link."""
    from btcedu.core.editorial.topics import reject_proposal

    session = ctx.obj["session_factory"]()
    try:
        proposal = _load_proposal(session, proposal_id)
        try:
            reject_proposal(session, proposal, operator_ref=f"cli:{operator}")
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"[OK] rejected {proposal_id}")
    finally:
        session.close()


@topics_group.command(name="merge")
@click.argument("primary_topic_key")
@click.argument("merged_topic_key")
@click.option("--operator", required=True, help="Who is merging.")
@click.option("--rationale", required=True, help="Why these are one story.")
@click.pass_context
def topics_merge(
    ctx: click.Context,
    primary_topic_key: str,
    merged_topic_key: str,
    operator: str,
    rationale: str,
) -> None:
    """Declare two topics one story, keeping both rows for a revert."""
    from btcedu.core.editorial.topics import TopicGraphError, merge_topics
    from btcedu.models.editorial import Topic

    session = ctx.obj["session_factory"]()
    try:
        topics = {}
        for key in (primary_topic_key, merged_topic_key):
            topic = session.query(Topic).filter_by(topic_key=key).one_or_none()
            if topic is None:
                raise click.ClickException(f"Unknown topic {key}")
            topics[key] = topic
        try:
            merge = merge_topics(
                session,
                primary=topics[primary_topic_key],
                merged=topics[merged_topic_key],
                operator_ref=f"cli:{operator}",
                rationale=rationale,
            )
        except (TopicGraphError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"[OK] merge {merge.merge_id}")
    finally:
        session.close()


@topics_group.command(name="revert-merge")
@click.argument("merge_id")
@click.option("--operator", required=True, help="Who is reverting.")
@click.pass_context
def topics_revert_merge(ctx: click.Context, merge_id: str, operator: str) -> None:
    """Undo a merge, removing only the links that merge itself added."""
    from btcedu.core.editorial.topics import TopicGraphError, revert_merge
    from btcedu.models.topic_graph import TopicMerge

    session = ctx.obj["session_factory"]()
    try:
        merge = session.query(TopicMerge).filter_by(merge_id=merge_id).one_or_none()
        if merge is None:
            raise click.ClickException(f"Unknown merge {merge_id}")
        try:
            revert_merge(session, merge, operator_ref=f"cli:{operator}")
        except (TopicGraphError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"[OK] reverted {merge_id}")
    finally:
        session.close()


@cli.group(name="recheck")
def recheck_group() -> None:
    """Re-examine published articles after a source or licence changed."""


@recheck_group.command(name="queue")
@click.option(
    "--kind",
    type=click.Choice(["source_observation", "media_asset", "source_revision"]),
    required=True,
    help="What changed.",
)
@click.option("--ref", required=True, help="Identifier of the changed dependency.")
@click.option("--reason", required=True, help="Why a recheck is needed.")
@click.pass_context
def recheck_queue(ctx: click.Context, kind: str, ref: str, reason: str) -> None:
    """Queue rechecks for every publication that depends on REF."""
    from btcedu.core.editorial.recheck import queue_rechecks
    from btcedu.models.topic_graph import DependencyKind

    session = ctx.obj["session_factory"]()
    try:
        jobs = queue_rechecks(
            session, kind=DependencyKind(kind), ref=ref, reason=reason
        )
        click.echo(f"[OK] queued {len(jobs)} recheck(s)")
    finally:
        session.close()


@recheck_group.command(name="run")
@click.option("--limit", default=10, show_default=True, help="How many jobs to run.")
@click.pass_context
def recheck_run(ctx: click.Context, limit: int) -> None:
    """Run pending rechecks. Nothing is withdrawn automatically."""
    from btcedu.core.editorial.recheck import pending_rechecks, run_recheck, scan_changes

    session = ctx.obj["session_factory"]()
    try:
        changed = scan_changes(session)
        click.echo("Changed references: " + json.dumps(changed))
        jobs = list(pending_rechecks(session, limit=limit))
        if not jobs:
            click.echo("no pending rechecks")
            return
        for job in jobs:
            outcome = run_recheck(session, job)
            click.echo(f"{job.job_id}  {outcome.status}  {outcome.detail}")
    finally:
        session.close()


@recheck_group.command(name="issues")
@click.option("--limit", default=20, show_default=True, help="How many to list.")
@click.pass_context
def recheck_issues(ctx: click.Context, limit: int) -> None:
    """List the open source and licence issues waiting for a person."""
    from btcedu.models.topic_graph import IssueStatus, SourceIssue

    session = ctx.obj["session_factory"]()
    try:
        issues = (
            session.query(SourceIssue)
            .filter_by(status=IssueStatus.OPEN.value)
            .order_by(SourceIssue.created_at)
            .limit(limit)
            .all()
        )
        if not issues:
            click.echo("no open issues")
            return
        for issue in issues:
            click.echo(f"{issue.issue_id}  {issue.kind}  {issue.ref}  {issue.detail}")
    finally:
        session.close()


@recheck_group.command(name="resolve")
@click.argument("issue_id")
@click.pass_context
def recheck_resolve(ctx: click.Context, issue_id: str) -> None:
    """Mark an issue handled."""
    from btcedu.core.editorial.recheck import resolve_issue
    from btcedu.models.topic_graph import SourceIssue

    session = ctx.obj["session_factory"]()
    try:
        issue = session.query(SourceIssue).filter_by(issue_id=issue_id).one_or_none()
        if issue is None:
            raise click.ClickException(f"Unknown issue {issue_id}")
        resolve_issue(session, issue)
        click.echo(f"[OK] resolved {issue_id}")
    finally:
        session.close()


@cli.group(name="edition")
def edition_group() -> None:
    """Videos derived from an approved article revision.

    Script and finished file are approved separately, and neither approval
    uploads anything. A render is started by the ordinary pipeline commands.
    """


def _load_edition(session, edition_id: str):
    from btcedu.models.video_edition import VideoEdition

    edition = session.query(VideoEdition).filter_by(edition_id=edition_id).one_or_none()
    if edition is None:
        raise click.ClickException(f"Unknown edition {edition_id}")
    return edition


def _research_run_for(session, edition):
    """The research run whose evidence the article was approved against."""
    from btcedu.models.article import ArticleRevision
    from btcedu.models.editorial import EditorialRevision, ResearchRun

    article = session.get(ArticleRevision, edition.article_revision_id)
    revision = session.get(EditorialRevision, article.editorial_revision_id)
    run = (
        session.query(ResearchRun)
        .filter_by(topic_id=revision.topic_id)
        .order_by(ResearchRun.id.desc())
        .first()
    )
    if run is None:
        raise click.ClickException("No research run for this topic")
    return run


@edition_group.command(name="build")
@click.argument("article_revision_id")
@click.option("--profile", default="", help="Content profile that will render it.")
@click.pass_context
def edition_build(ctx: click.Context, article_revision_id: str, profile: str) -> None:
    """Derive a video edition from an approved article revision."""
    from btcedu.core.editorial.video import EditionError, build_edition
    from btcedu.models.article import ArticleRevision
    from btcedu.models.editorial import EditorialRevision, ResearchRun

    session = ctx.obj["session_factory"]()
    try:
        article = (
            session.query(ArticleRevision)
            .filter_by(article_revision_id=article_revision_id)
            .one_or_none()
        )
        if article is None:
            raise click.ClickException(f"Unknown article revision {article_revision_id}")
        revision = session.get(EditorialRevision, article.editorial_revision_id)
        run = (
            session.query(ResearchRun)
            .filter_by(topic_id=revision.topic_id)
            .order_by(ResearchRun.id.desc())
            .first()
        )
        if run is None:
            raise click.ClickException("No research run for this topic")
        profile_obj = None
        if profile:
            from btcedu.profiles import get_registry

            profile_obj = get_registry(ctx.obj["settings"]).get(profile)
        try:
            edition = build_edition(
                session, article, research_run=run, profile=profile_obj
            )
        except EditionError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"[OK] edition {edition.edition_id} ({edition.status})")
    finally:
        session.close()


@edition_group.command(name="show")
@click.argument("edition_id")
@click.pass_context
def edition_show(ctx: click.Context, edition_id: str) -> None:
    """Print the spoken parts, their credits and anything still blocking."""
    from btcedu.core.editorial.video import (
        edition_blockers,
        edition_media,
        edition_segments,
    )

    session = ctx.obj["session_factory"]()
    try:
        edition = _load_edition(session, edition_id)
        run = _research_run_for(session, edition)
        click.echo(f"edition {edition.edition_id}  status={edition.status}")
        for segment in edition_segments(session, edition):
            click.echo(f"  {segment.position:2d} {segment.role:14s} {segment.purpose}")
        for media in edition_media(session, edition):
            notice = media.on_screen_notice or "-"
            click.echo(
                f"  media {media.position}: {media.role} [{notice}] {media.on_screen_credit}"
            )
        for reason in edition_blockers(session, edition, research_run=run):
            click.echo(f"  BLOCKED: {reason}")
    finally:
        session.close()


@edition_group.command(name="approve-media")
@click.argument("edition_id")
@click.option("--operator", required=True)
@click.option("--note", required=True, help="Video/profile/crop rights rationale.")
@click.pass_context
def edition_approve_media(ctx, edition_id: str, operator: str, note: str) -> None:
    from btcedu.core.editorial.video import EditionError, approve_video_media

    session = ctx.obj["session_factory"]()
    try:
        edition = _load_edition(session, edition_id)
        approve_video_media(
            session, edition, operator_ref=operator.strip(),
            research_run=_research_run_for(session, edition), note=note,
        )
        click.echo(f"[OK] video media approved for {edition_id}")
    except EditionError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        session.close()


@edition_group.command(name="bind")
@click.argument("edition_id")
@click.pass_context
def edition_bind(ctx, edition_id: str) -> None:
    """Create the production episode; does not run TTS, render or upload."""
    from btcedu.core.editorial.production import bind_episode
    from btcedu.core.editorial.video import EditionError

    session = ctx.obj["session_factory"]()
    try:
        episode = bind_episode(session, _load_edition(session, edition_id), ctx.obj["settings"])
        click.echo(f"[OK] edition bound to {episode.episode_id}")
    except EditionError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        session.close()


@edition_group.command(name="approve-script")
@click.argument("edition_id")
@click.option("--operator", required=True, help="Who approves the spoken text.")
@click.option("--note", default="", help="Anything worth recording.")
@click.pass_context
def edition_approve_script(
    ctx: click.Context, edition_id: str, operator: str, note: str
) -> None:
    """Accept the spoken text. This renders nothing."""
    from btcedu.core.editorial.video import EditionError, approve_script

    session = ctx.obj["session_factory"]()
    try:
        edition = _load_edition(session, edition_id)
        run = _research_run_for(session, edition)
        try:
            approve_script(
                session,
                edition,
                operator_ref=f"cli:{operator}",
                research_run=run,
                note=note,
            )
        except (EditionError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"[OK] script approved for {edition_id}")
    finally:
        session.close()


@edition_group.command(name="reject-script")
@click.argument("edition_id")
@click.option("--operator", required=True, help="Who rejects it.")
@click.option("--note", required=True, help="Why the script cannot go ahead.")
@click.pass_context
def edition_reject_script(
    ctx: click.Context, edition_id: str, operator: str, note: str
) -> None:
    """Send a script back with a reason."""
    from btcedu.core.editorial.video import reject_script

    session = ctx.obj["session_factory"]()
    try:
        edition = _load_edition(session, edition_id)
        try:
            reject_script(session, edition, operator_ref=f"cli:{operator}", note=note)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"[OK] script rejected for {edition_id}")
    finally:
        session.close()


@edition_group.command(name="approve-video")
@click.argument("edition_id")
@click.argument("video_path")
@click.option("--operator", required=True, help="Who watched and accepted the file.")
@click.option("--note", default="", help="Anything worth recording.")
@click.pass_context
def edition_approve_video(
    ctx: click.Context, edition_id: str, video_path: str, operator: str, note: str
) -> None:
    """Accept one specific rendered file. Nothing is uploaded here."""
    from btcedu.core.editorial.video import EditionError, approve_final_video

    session = ctx.obj["session_factory"]()
    try:
        edition = _load_edition(session, edition_id)
        run = _research_run_for(session, edition)
        try:
            approve_final_video(
                session,
                edition,
                operator_ref=f"cli:{operator}",
                video_path=video_path,
                research_run=run,
                note=note,
            )
        except (EditionError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"[OK] final video approved for {edition_id}")
    finally:
        session.close()


@edition_group.command(name="inputs")
@click.argument("edition_id")
@click.argument("dest")
@click.pass_context
def edition_inputs(ctx: click.Context, edition_id: str, dest: str) -> None:
    """Write the approved render inputs into DEST for inspection."""
    from btcedu.core.editorial.video import EditionError, collect_render_inputs

    session = ctx.obj["session_factory"]()
    try:
        edition = _load_edition(session, edition_id)
        run = _research_run_for(session, edition)
        try:
            manifest = collect_render_inputs(
                session, edition, dest=Path(dest), research_run=run
            )
        except EditionError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"[OK] {len(manifest['media'])} media file(s) -> {dest}")
    finally:
        session.close()


@cli.command(name="profiles-validate")
@click.option("--profile", default="", help="Validate one profile instead of all.")
@click.pass_context
def profiles_validate(ctx: click.Context, profile: str) -> None:
    """Check profiles before a run instead of discovering them mid-pipeline."""
    from btcedu.core.profile_validation import (
        ProfileConfigurationError,
        profile_problems,
        registry_load_errors,
    )
    from btcedu.profiles import get_registry

    settings = ctx.obj["settings"]
    registry = get_registry(settings)
    failed = False

    for path, error in registry_load_errors(settings):
        failed = True
        click.echo(f"[FAIL] {path}: {error}")

    profiles = registry.list_profiles()
    if profile:
        try:
            profiles = [registry.get(profile)]
        except Exception as exc:
            raise click.ClickException(str(exc)) from exc

    for item in profiles:
        problems = profile_problems(item)
        if problems:
            failed = True
            click.echo(f"[FAIL] {item.name}")
            for reason in problems:
                click.echo(f"       {reason}")
        else:
            click.echo(f"[OK]   {item.name}")

    if failed:
        raise click.ClickException("at least one profile is not usable")
    if not profiles:
        raise ProfileConfigurationError("<none>", ["no profiles were loaded"])


@cli.command(name="newsroom-report")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def newsroom_report(ctx: click.Context, as_json: bool) -> None:
    """Coverage, source concentration, cost and open work, counted from the DB."""
    import dataclasses

    from btcedu.core.editorial.report import build_report, format_report, report_warnings

    session = ctx.obj["session_factory"]()
    try:
        report = build_report(session)
        if as_json:
            payload = dataclasses.asdict(report)
            payload["warnings"] = list(report_warnings(report))
            payload.pop("generated_at", None)
            payload.pop("since", None)
            click.echo(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            click.echo(format_report(report))
    finally:
        session.close()


@cli.command(name="newsroom-draft")
@click.argument("stories_path", type=click.Path(exists=True, path_type=Path))
@click.option("--story-id", required=True)
@click.option("--provider", type=click.Choice(["anthropic", "openai"]), required=True)
@click.option("--model", required=True)
@click.option("--max-call-cost", type=click.FloatRange(min=0.001), required=True)
@click.option("--image-subject", default="", help="Explicit image intent; blank means no image.")
@click.option(
    "--execute", is_flag=True, help="Explicitly permit configured research provider calls."
)
@click.pass_context
def newsroom_draft(
    ctx, stories_path: Path, story_id: str, provider: str, model: str,
    max_call_cost: float, image_subject: str, execute: bool,
) -> None:
    """Run a selected transcript story through research and a private TR draft."""
    from btcedu.core.editorial.media import MediaRequirement
    from btcedu.core.editorial.workflow import draft_story
    from btcedu.models.media_rights import MediaRole
    from btcedu.models.story_schema import StoryDocument
    from btcedu.services.commons_service import WikimediaCommonsProvider
    from btcedu.services.document_fetcher import DocumentFetcher
    from btcedu.services.editorial_model import EditorialModel
    from btcedu.services.search_service import BraveSearchProvider

    settings = ctx.obj["settings"]
    if not execute or not settings.newsroom_enabled or settings.dry_run:
        raise click.ClickException(
            "Requires --execute and enabled newsroom; offline execution uses injected fixtures"
        )
    if settings.newsroom_search_provider != "brave":
        raise click.ClickException("No approved search provider configured")
    if image_subject and settings.newsroom_media_provider != "wikimedia_commons":
        raise click.ClickException("No approved media provider configured")
    document = StoryDocument.model_validate_json(stories_path.read_text(encoding="utf-8"))
    story = next((item for item in document.stories if item.story_id == story_id), None)
    if story is None:
        raise click.ClickException("Story ID is absent from the transcript story document")
    fetcher = DocumentFetcher.from_settings(settings)
    session = ctx.obj["session_factory"]()
    try:
        article = draft_story(
            session, episode_id=document.episode_id, story=story, settings=settings,
            model_caller=EditorialModel(settings, provider=provider, model=model),
            provider_name=provider, model_name=model, max_call_cost_usd=max_call_cost,
            source_published_at=datetime.fromisoformat(document.broadcast_date).replace(tzinfo=UTC),
            search_provider=BraveSearchProvider(settings.brave_search_api_key),
            fetcher=fetcher, media_provider=WikimediaCommonsProvider(fetcher),
            media_requirement=MediaRequirement(
                subject=image_subject, role=MediaRole.SYMBOLIC
            ) if image_subject else None,
        )
        click.echo(f"Private draft: {article.article_revision_id}; manual review required")
    finally:
        session.close()
