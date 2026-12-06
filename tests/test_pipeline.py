"""Tests for Phase 5 pipeline orchestration."""

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from btcedu.config import Settings
from btcedu.core.pipeline import (
    _STAGES,
    _STATUS_ORDER,
    PipelineReport,
    StagePlan,
    StageResult,
    _mark_orphaned_pipeline_runs_interrupted,
    _run_stage,
    resolve_pipeline_plan,
    retry_episode,
    run_episode_pipeline,
    run_latest,
    run_pending,
    write_report,
)
from btcedu.models.episode import (
    Episode,
    EpisodeStatus,
    PipelineRun,
    PipelineStage,
    RunStatus,
)
from btcedu.services.errors import ErrorCategory


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        anthropic_api_key="sk-ant-test",
        openai_api_key="sk-test",
        outputs_dir=str(tmp_path / "outputs"),
        reports_dir=str(tmp_path / "reports"),
        raw_data_dir=str(tmp_path / "raw"),
        transcripts_dir=str(tmp_path / "transcripts"),
        database_url=f"sqlite:///{tmp_path / 'pipeline.db'}",
        dry_run=True,  # Never call real APIs
        pipeline_version=2,
    )


@pytest.fixture
def new_episode(db_session):
    """Episode at NEW status."""
    ep = Episode(
        episode_id="ep_new",
        source="youtube_rss",
        title="Bitcoin und Lightning Netzwerk",
        url="https://youtube.com/watch?v=ep_new",
        status=EpisodeStatus.NEW,
        published_at=datetime(2025, 6, 1, tzinfo=UTC),
    )
    db_session.add(ep)
    db_session.commit()
    return ep


@pytest.fixture
def failed_episode(db_session):
    """Episode at TRANSLATED status with an error (simulating adapt failure)."""
    ep = Episode(
        episode_id="ep_fail",
        source="youtube_rss",
        title="Bitcoin Mining Erklaert",
        url="https://youtube.com/watch?v=ep_fail",
        status=EpisodeStatus.TRANSLATED,
        published_at=datetime(2025, 5, 15, tzinfo=UTC),
        pipeline_version=2,
        error_message="Stage 'adapt' failed: API timeout",
        retry_count=1,
    )
    db_session.add(ep)
    db_session.commit()
    return ep


@pytest.mark.parametrize("checker_fails", [False, True])
def test_publish_retry_rechecks_rerendered_auto_approval(
    db_session, new_episode, tmp_path, checker_fails
):
    from btcedu.core.final_review import FinalReviewResult
    from btcedu.core.publisher import PublishResult, _check_artifact_integrity
    from btcedu.core.reviewer import auto_approve_stage
    from btcedu.models.review import ReviewTask

    settings = _make_settings(tmp_path)
    new_episode.pipeline_version = 2
    new_episode.content_profile = "tagesschau_tr"
    new_episode.status = EpisodeStatus.APPROVED
    db_session.commit()
    draft = Path(settings.outputs_dir) / new_episode.episode_id / "render" / "draft.mp4"
    draft.parent.mkdir(parents=True)
    draft.write_bytes(b"previous render")
    old_review = auto_approve_stage(db_session, new_episode.episode_id, "render", [str(draft)])
    old_hash = old_review.artifact_hash
    draft.write_bytes(b"rerendered video")
    assert not _check_artifact_integrity(db_session, new_episode, settings).passed

    def publish(session, episode_id, settings, force=False):
        assert _check_artifact_integrity(session, new_episode, settings).passed
        return PublishResult(episode_id=episode_id, dry_run=True)

    with (
        patch("btcedu.core.pipeline._profile_pipeline_flags", return_value=(True, True)),
        patch("btcedu.core.publisher.generate_metadata_suggestion"),
        patch("btcedu.core.render_input_collector.require_episode_inputs_intact") as inputs,
        patch(
            "btcedu.core.final_review.run_weather_video_checks",
            return_value=FinalReviewResult(),
            side_effect=RuntimeError("checker failed") if checker_fails else None,
        ) as weather,
        patch("btcedu.core.publisher.publish_video", side_effect=publish) as upload,
    ):
        result = _run_stage(db_session, new_episode, settings, "publish", force=True)
        assert inputs.call_count == weather.call_count == 1
        if checker_fails:
            assert result.status == "failed"
            assert "checker failed" in result.error
            upload.assert_not_called()
            assert not _check_artifact_integrity(db_session, new_episode, settings).passed
        else:
            assert result.status == "success"
            upload.assert_called_once()
            assert _check_artifact_integrity(db_session, new_episode, settings).passed
            # An unchanged render must not create another automatic approval.
            _run_stage(db_session, new_episode, settings, "review_gate_3")

    reviews = (
        db_session.query(ReviewTask)
        .filter_by(episode_id=new_episode.episode_id, stage="render")
        .all()
    )
    assert len(reviews) == (1 if checker_fails else 2)
    assert old_review.artifact_hash == old_hash


# ── RunEpisodePipeline ───────────────────────────────────────────


class TestRunEpisodePipeline:
    @patch("btcedu.core.pipeline._run_stage")
    def test_processes_new_episode_end_to_end(self, mock_stage, db_session, new_episode, tmp_path):
        mock_stage.return_value = StageResult("mock", "success", 0.1, detail="ok")
        settings = _make_settings(tmp_path)

        report = run_episode_pipeline(db_session, new_episode, settings)

        assert report.success is True
        assert report.error is None
        # The mock does not advance status, so only the first ready stage is attempted.
        assert mock_stage.call_count >= 1
        assert report.completed_at is not None

    @patch("btcedu.core.pipeline._run_stage")
    def test_skips_completed_stages(self, mock_stage, db_session, tmp_path):
        """A TRANSLATED episode should skip earlier stages and run adapt."""
        ep = Episode(
            episode_id="ep_translated",
            source="youtube_rss",
            title="Test Translated",
            url="https://youtube.com/watch?v=ep_translated",
            status=EpisodeStatus.TRANSLATED,
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
            pipeline_version=2,
        )
        db_session.add(ep)
        db_session.commit()

        mock_stage.return_value = StageResult(
            "adapt",
            "success",
            0.5,
            detail="adapted ($0.0375)",
        )
        settings = _make_settings(tmp_path)

        report = run_episode_pipeline(db_session, ep, settings)

        assert report.success is True
        # Only adapt should have been called via _run_stage
        assert mock_stage.call_count == 1
        call_args = mock_stage.call_args
        assert call_args[0][3] == "adapt"  # stage_name arg

        skipped_before_adapt = [s.stage for s in report.stages[:9]]
        assert skipped_before_adapt == [
            "download",
            "transcribe",
            "transcript_analyze",
            "transcript_verify",
            "correct",
            "transcript_qa",
            "review_gate_transcript_qa",
            "review_gate_1",
            "translate",
        ]

    @patch("btcedu.core.pipeline._run_stage")
    def test_records_failure_and_increments_retry(
        self, mock_stage, db_session, new_episode, tmp_path
    ):
        mock_stage.return_value = StageResult(
            "download",
            "failed",
            0.1,
            error="Connection timeout",
        )
        settings = _make_settings(tmp_path)

        report = run_episode_pipeline(db_session, new_episode, settings)

        assert report.success is False
        assert "download" in report.error
        assert "Connection timeout" in report.error

        db_session.refresh(new_episode)
        assert new_episode.retry_count == 1
        assert new_episode.error_message is not None

    @patch("btcedu.core.copilot_fix.start_copilot_fix")
    @patch("btcedu.core.pipeline._run_stage")
    def test_failure_triggers_one_automatic_copilot_fix(
        self,
        mock_stage,
        mock_start_fix,
        db_session,
        new_episode,
        tmp_path,
    ):
        mock_stage.return_value = StageResult(
            "download",
            "failed",
            0.1,
            error="Connection timeout",
        )
        mock_start_fix.return_value = MagicMock(
            started=True,
            already_attempted=False,
            already_running=False,
        )

        report = run_episode_pipeline(db_session, new_episode, _make_settings(tmp_path))

        assert report.error == "Stage 'download' failed: Connection timeout"
        mock_start_fix.assert_called_once()
        assert mock_start_fix.call_args.args[3] == "download"
        assert mock_start_fix.call_args.args[4] == report.error
        assert mock_start_fix.call_args.kwargs["automatic"] is True
        assert mock_start_fix.call_args.kwargs["profile"] == new_episode.content_profile

    @patch("btcedu.core.copilot_fix.start_copilot_fix", side_effect=RuntimeError("no tmux"))
    @patch("btcedu.core.pipeline._run_stage")
    def test_copilot_fix_launch_error_does_not_mask_stage_failure(
        self, mock_stage, mock_fix, db_session, new_episode, tmp_path
    ):
        mock_stage.return_value = StageResult("download", "failed", 0.1, error="Boom")
        settings = _make_settings(tmp_path)

        report = run_episode_pipeline(db_session, new_episode, settings)

        assert report.success is False
        assert "Boom" in report.error

    @patch("btcedu.core.pipeline._run_stage")
    def test_stops_on_failure(self, mock_stage, db_session, new_episode, tmp_path):
        """Pipeline should stop after first failed stage."""
        mock_stage.return_value = StageResult(
            "download",
            "failed",
            0.1,
            error="fail",
        )
        settings = _make_settings(tmp_path)

        report = run_episode_pipeline(db_session, new_episode, settings)

        # Only 1 stage ran (download failed), rest never attempted
        assert mock_stage.call_count == 1
        # The report should have download (failed) + no more attempted stages
        attempted = [s for s in report.stages if s.status != "skipped"]
        assert len(attempted) == 1
        assert attempted[0].stage == "download"

    @patch("btcedu.core.pipeline._run_stage")
    def test_permanent_quota_failure_creates_dead_letter(
        self, mock_stage, db_session, new_episode, tmp_path
    ):
        from btcedu.models.dead_letter import DeadLetterEntry

        mock_stage.return_value = StageResult(
            "tts",
            "failed",
            0.1,
            error=(
                "[quota_exhausted] ElevenLabs quota exceeded — "
                "Provider quota exhausted. Add credits or renew the plan before retrying."
            ),
        )

        run_episode_pipeline(db_session, new_episode, _make_settings(tmp_path))

        entry = (
            db_session.query(DeadLetterEntry)
            .filter_by(
                episode_id=new_episode.episode_id,
            )
            .one()
        )
        assert entry.error_category == ErrorCategory.PERMANENT_QUOTA.value

    @patch("btcedu.core.pipeline._run_stage")
    def test_failure_without_error_field_reports_the_detail(
        self, mock_stage, db_session, new_episode, tmp_path
    ):
        """review_gate_3 put its reason in `detail`, so the episode read 'failed: None'."""
        mock_stage.return_value = StageResult(
            "review_gate_3",
            "failed",
            0.1,
            detail="weather video checks blocked publish: 1 critical finding(s)",
        )

        report = run_episode_pipeline(db_session, new_episode, _make_settings(tmp_path))

        assert "None" not in (report.error or "")
        assert "weather video checks blocked publish" in (report.error or "")
        db_session.refresh(new_episode)
        assert "weather video checks blocked publish" in (new_episode.error_message or "")

    @patch("btcedu.core.pipeline._run_stage")
    def test_clears_error_on_success(self, mock_stage, db_session, failed_episode, tmp_path):
        """Successful pipeline run clears previous error_message."""
        mock_stage.return_value = StageResult(
            "adapt",
            "success",
            0.5,
            detail="adapted ($0.0375)",
        )
        settings = _make_settings(tmp_path)

        report = run_episode_pipeline(db_session, failed_episode, settings)

        assert report.success is True
        db_session.refresh(failed_episode)
        assert failed_episode.error_message is None


# ── RunPending ───────────────────────────────────────────────────


class TestEnsureStagePipelineRun:
    """Gap-fill PipelineRun timing for stages that don't record their own."""

    @patch("btcedu.core.pipeline._run_stage")
    def test_fills_timing_for_download(self, mock_stage, db_session, new_episode, tmp_path):
        """download has no PipelineRun of its own → gap-fill creates one."""
        from btcedu.models.episode import PipelineRun, PipelineStage, RunStatus

        mock_stage.return_value = StageResult("download", "success", 12.5, detail="ok")
        settings = _make_settings(tmp_path)

        run_episode_pipeline(db_session, new_episode, settings)

        runs = (
            db_session.query(PipelineRun)
            .filter(
                PipelineRun.episode_id == new_episode.id,
                PipelineRun.stage == PipelineStage.DOWNLOAD,
                PipelineRun.status == RunStatus.SUCCESS,
            )
            .all()
        )
        assert len(runs) == 1
        dur = (runs[0].completed_at - runs[0].started_at).total_seconds()
        assert 12.0 <= dur <= 13.0
        assert runs[0].git_commit is not None

    def test_does_not_duplicate_existing_run(self, db_session, new_episode, tmp_path):
        """If the stage already recorded its own run, no duplicate is added."""
        from btcedu.core.pipeline import _ensure_stage_pipeline_run
        from btcedu.models.episode import PipelineRun, PipelineStage, RunStatus

        own = PipelineRun(
            episode_id=new_episode.id,
            stage=PipelineStage.TRANSLATE,
            status=RunStatus.SUCCESS,
            started_at=datetime(2025, 6, 1, 10, 0, 0, tzinfo=UTC),
            completed_at=datetime(2025, 6, 1, 10, 5, 0, tzinfo=UTC),
            estimated_cost_usd=0.42,
        )
        db_session.add(own)
        db_session.commit()

        # since = well before the existing run's completed_at → detected as
        # the stage's own record, so no duplicate is added.
        since = datetime(2025, 6, 1, 9, 0, 0, tzinfo=UTC)
        _ensure_stage_pipeline_run(db_session, new_episode, "translate", 300.0, since)

        runs = (
            db_session.query(PipelineRun)
            .filter(
                PipelineRun.episode_id == new_episode.id,
                PipelineRun.stage == PipelineStage.TRANSLATE,
            )
            .all()
        )
        assert len(runs) == 1
        assert runs[0].estimated_cost_usd == 0.42

    def test_ignores_review_gates(self, db_session, new_episode):
        """Review gates have no PipelineStage → no record is created."""
        from btcedu.core.pipeline import _ensure_stage_pipeline_run
        from btcedu.core.pipeline import _utcnow as _pu
        from btcedu.models.episode import PipelineRun

        _ensure_stage_pipeline_run(db_session, new_episode, "review_gate_1", 0.1, _pu())

        assert (
            db_session.query(PipelineRun).filter(PipelineRun.episode_id == new_episode.id).count()
            == 0
        )

    @patch("btcedu.core.pipeline._run_stage")
    def test_persists_running_stage_before_execution(
        self, mock_stage, db_session, new_episode, tmp_path
    ):
        from btcedu.models.episode import PipelineRun, PipelineStage, RunStatus

        def inspect_active_run(*_args, **_kwargs):
            active = (
                db_session.query(PipelineRun)
                .filter(
                    PipelineRun.episode_id == new_episode.id,
                    PipelineRun.stage == PipelineStage.DOWNLOAD,
                    PipelineRun.status == RunStatus.RUNNING,
                )
                .one()
            )
            assert active.completed_at is None
            return StageResult("download", "success", 1.0, detail="ok")

        mock_stage.side_effect = inspect_active_run

        run_episode_pipeline(db_session, new_episode, _make_settings(tmp_path))

        completed = (
            db_session.query(PipelineRun)
            .filter(
                PipelineRun.episode_id == new_episode.id,
                PipelineRun.stage == PipelineStage.DOWNLOAD,
            )
            .one()
        )
        assert completed.status == RunStatus.SUCCESS
        assert completed.completed_at is not None

    @patch("btcedu.core.pipeline._run_stage")
    def test_failed_stage_closes_running_record(
        self, mock_stage, db_session, new_episode, tmp_path
    ):
        from btcedu.models.episode import PipelineRun, PipelineStage, RunStatus

        mock_stage.return_value = StageResult("download", "failed", 1.0, error="network down")

        run_episode_pipeline(db_session, new_episode, _make_settings(tmp_path))

        failed = (
            db_session.query(PipelineRun)
            .filter(
                PipelineRun.episode_id == new_episode.id,
                PipelineRun.stage == PipelineStage.DOWNLOAD,
            )
            .one()
        )
        assert failed.status == RunStatus.FAILED
        assert failed.completed_at is not None
        assert failed.error_message == "network down"


class TestRunPending:
    @patch("btcedu.core.pipeline.run_episode_pipeline")
    def test_processes_in_published_at_order(self, mock_run, db_session, tmp_path):
        """Episodes should be processed oldest first."""
        ep1 = Episode(
            episode_id="ep_old",
            source="youtube_rss",
            title="Old",
            url="https://youtube.com/watch?v=old",
            status=EpisodeStatus.NEW,
            published_at=datetime(2025, 1, 1, tzinfo=UTC),
        )
        ep2 = Episode(
            episode_id="ep_new",
            source="youtube_rss",
            title="New",
            url="https://youtube.com/watch?v=new",
            status=EpisodeStatus.NEW,
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add_all([ep2, ep1])  # Add in wrong order
        db_session.commit()

        mock_run.return_value = PipelineReport(episode_id="mock", title="mock", success=True)
        settings = _make_settings(tmp_path)

        reports = run_pending(db_session, settings)

        assert len(reports) == 2
        # Verify order: oldest first
        call_episodes = [call.args[1].episode_id for call in mock_run.call_args_list]
        assert call_episodes == ["ep_old", "ep_new"]

    @patch("btcedu.core.pipeline.run_episode_pipeline")
    def test_respects_max_limit(self, mock_run, db_session, tmp_path):
        for i in range(5):
            db_session.add(
                Episode(
                    episode_id=f"ep_{i}",
                    source="youtube_rss",
                    title=f"Ep {i}",
                    url=f"https://youtube.com/watch?v={i}",
                    status=EpisodeStatus.NEW,
                    published_at=datetime(2025, 1, i + 1, tzinfo=UTC),
                )
            )
        db_session.commit()

        mock_run.return_value = PipelineReport(episode_id="mock", title="mock", success=True)
        settings = _make_settings(tmp_path)

        reports = run_pending(db_session, settings, max_episodes=2)

        assert len(reports) == 2
        assert mock_run.call_count == 2

    @patch("btcedu.core.pipeline.run_episode_pipeline")
    def test_respects_since_filter(self, mock_run, db_session, tmp_path):
        ep_old = Episode(
            episode_id="ep_old",
            source="youtube_rss",
            title="Old",
            url="https://youtube.com/watch?v=old",
            status=EpisodeStatus.NEW,
            published_at=datetime(2025, 1, 1, tzinfo=UTC),
        )
        ep_new = Episode(
            episode_id="ep_new",
            source="youtube_rss",
            title="New",
            url="https://youtube.com/watch?v=new",
            status=EpisodeStatus.NEW,
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add_all([ep_old, ep_new])
        db_session.commit()

        mock_run.return_value = PipelineReport(episode_id="mock", title="mock", success=True)
        settings = _make_settings(tmp_path)

        since = datetime(2025, 3, 1, tzinfo=UTC)
        reports = run_pending(db_session, settings, since=since)

        assert len(reports) == 1
        assert mock_run.call_args[0][1].episode_id == "ep_new"

    @patch("btcedu.core.pipeline.run_episode_pipeline")
    def test_includes_adapted_episodes(self, mock_run, db_session, tmp_path):
        """ADAPTED episodes are pending (need review/chapterize stages)."""
        ep = Episode(
            episode_id="ep_adapted",
            source="youtube_rss",
            title="Adapted",
            url="https://youtube.com/watch?v=adapted",
            status=EpisodeStatus.ADAPTED,
            pipeline_version=2,
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add(ep)
        db_session.commit()

        mock_run.return_value = PipelineReport(
            episode_id="ep_adapted", title="Adapted", success=True
        )
        settings = _make_settings(tmp_path)
        reports = run_pending(db_session, settings)

        assert len(reports) == 1
        mock_run.assert_called_once()

    @patch("btcedu.core.pipeline.run_episode_pipeline")
    def test_skips_pending_review_on_manual_profile(self, mock_run, db_session, tmp_path):
        """Episodes on human-review profiles are skipped while a review is open."""
        ep = Episode(
            episode_id="ep_manual",
            source="youtube_rss",
            title="Manual",
            url="https://youtube.com/watch?v=manual",
            status=EpisodeStatus.ADAPTED,
            pipeline_version=2,
            content_profile="bitcoin_podcast",
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add(ep)
        db_session.commit()

        settings = _make_settings(tmp_path)
        with (
            patch("btcedu.core.reviewer.has_pending_review", return_value=True),
            patch("btcedu.core.pipeline._profile_pipeline_flags", return_value=(False, True)),
        ):
            reports = run_pending(db_session, settings)

        assert reports == []
        mock_run.assert_not_called()

    @patch("btcedu.core.pipeline.run_episode_pipeline")
    def test_resumes_pending_review_on_unattended_profile(self, mock_run, db_session, tmp_path):
        """Unattended profiles resume despite a pending review so the gate can
        auto-adjudicate and supersede a stale review."""
        ep = Episode(
            episode_id="ep_auto",
            source="youtube_rss",
            title="Auto",
            url="https://youtube.com/watch?v=auto",
            status=EpisodeStatus.ADAPTED,
            pipeline_version=2,
            content_profile="tagesschau_tr",
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add(ep)
        db_session.commit()

        mock_run.return_value = PipelineReport(episode_id="ep_auto", title="Auto", success=True)
        settings = _make_settings(tmp_path)
        with (
            patch("btcedu.core.reviewer.has_pending_review", return_value=True),
            patch("btcedu.core.pipeline._profile_pipeline_flags", return_value=(True, True)),
        ):
            reports = run_pending(db_session, settings)

        assert len(reports) == 1
        mock_run.assert_called_once()

    @patch("btcedu.core.pipeline.run_episode_pipeline")
    def test_skips_published_episodes(self, mock_run, db_session, tmp_path):
        ep = Episode(
            episode_id="ep_done",
            source="youtube_rss",
            title="Done",
            url="https://youtube.com/watch?v=done",
            status=EpisodeStatus.PUBLISHED,
            pipeline_version=2,
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add(ep)
        db_session.commit()

        settings = _make_settings(tmp_path)
        reports = run_pending(db_session, settings)

        assert len(reports) == 0
        mock_run.assert_not_called()


# ── RunLatest ────────────────────────────────────────────────────


class TestRunLatest:
    @patch("btcedu.core.pipeline.run_episode_pipeline")
    @patch("btcedu.core.detector.detect_episodes")
    def test_detects_and_processes_newest(self, mock_detect, mock_run, db_session, tmp_path):
        from btcedu.core.detector import DetectResult

        mock_detect.return_value = DetectResult(found=2, new=1, total=2)

        ep_old = Episode(
            episode_id="ep_old",
            source="youtube_rss",
            title="Old",
            url="https://youtube.com/watch?v=old",
            status=EpisodeStatus.NEW,
            published_at=datetime(2025, 1, 1, tzinfo=UTC),
        )
        ep_new = Episode(
            episode_id="ep_newest",
            source="youtube_rss",
            title="Newest",
            url="https://youtube.com/watch?v=newest",
            status=EpisodeStatus.NEW,
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add_all([ep_old, ep_new])
        db_session.commit()

        mock_run.return_value = PipelineReport(
            episode_id="ep_newest",
            title="Newest",
            success=True,
        )
        settings = _make_settings(tmp_path)

        result = run_latest(db_session, settings)

        assert result is not None
        assert result.episode_id == "ep_newest"
        # Should have called detect first
        mock_detect.assert_called_once()
        # Should have run pipeline for newest
        assert mock_run.call_args[0][1].episode_id == "ep_newest"

    @patch("btcedu.core.detector.detect_episodes")
    def test_returns_none_when_nothing_pending(self, mock_detect, db_session, tmp_path):
        from btcedu.core.detector import DetectResult

        mock_detect.return_value = DetectResult(found=0, new=0, total=0)
        settings = _make_settings(tmp_path)

        result = run_latest(db_session, settings)

        assert result is None

    @patch("btcedu.core.pipeline.run_episode_pipeline")
    @patch("btcedu.core.detector.detect_episodes")
    def test_resumes_pending_review_on_unattended_profile(
        self, mock_detect, mock_run, db_session, tmp_path
    ):
        """run-latest resumes an unattended episode with an open review so the
        gate can auto-adjudicate rather than skipping it forever."""
        from btcedu.core.detector import DetectResult

        mock_detect.return_value = DetectResult(found=0, new=0, total=1)
        ep = Episode(
            episode_id="ep_auto",
            source="youtube_rss",
            title="Auto",
            url="https://youtube.com/watch?v=auto",
            status=EpisodeStatus.ADAPTED,
            pipeline_version=2,
            content_profile="tagesschau_tr",
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add(ep)
        db_session.commit()

        mock_run.return_value = PipelineReport(episode_id="ep_auto", title="Auto", success=True)
        settings = _make_settings(tmp_path)
        with (
            patch("btcedu.core.reviewer.has_pending_review", return_value=True),
            patch("btcedu.core.pipeline._profile_pipeline_flags", return_value=(True, True)),
        ):
            result = run_latest(db_session, settings)

        assert result is not None and result.episode_id == "ep_auto"
        mock_run.assert_called_once()

    @patch("btcedu.core.pipeline.run_episode_pipeline")
    @patch("btcedu.core.detector.detect_episodes")
    def test_skips_pending_review_on_manual_profile(
        self, mock_detect, mock_run, db_session, tmp_path
    ):
        from btcedu.core.detector import DetectResult

        mock_detect.return_value = DetectResult(found=0, new=0, total=1)
        ep = Episode(
            episode_id="ep_manual",
            source="youtube_rss",
            title="Manual",
            url="https://youtube.com/watch?v=manual",
            status=EpisodeStatus.ADAPTED,
            pipeline_version=2,
            content_profile="bitcoin_podcast",
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add(ep)
        db_session.commit()

        settings = _make_settings(tmp_path)
        with (
            patch("btcedu.core.reviewer.has_pending_review", return_value=True),
            patch("btcedu.core.pipeline._profile_pipeline_flags", return_value=(False, True)),
        ):
            result = run_latest(db_session, settings)

        assert result is None
        mock_run.assert_not_called()

    @patch("btcedu.core.detector.detect_episodes")
    def test_does_not_automatically_restart_failed_episode(self, mock_detect, db_session, tmp_path):
        from btcedu.core.detector import DetectResult

        mock_detect.return_value = DetectResult(found=1, new=0, total=1)
        episode = Episode(
            episode_id="failed-translate",
            source="youtube_rss",
            title="Failed translation",
            url="https://youtube.com/watch?v=failed",
            status=EpisodeStatus.SEGMENTED,
            published_at=datetime(2026, 7, 21, tzinfo=UTC),
            error_message="Stage 'translate' failed: deterministic validation",
        )
        db_session.add(episode)
        db_session.commit()

        result = run_latest(db_session, _make_settings(tmp_path))

        assert result is None

    @patch("btcedu.core.pipeline.run_episode_pipeline")
    @patch("btcedu.core.detector.detect_episodes")
    def test_resumes_anchor_generated_episode_after_interrupted_render(
        self, mock_detect, mock_run, db_session, tmp_path
    ):
        from btcedu.core.detector import DetectResult

        mock_detect.return_value = DetectResult(found=1, new=0, total=1)
        episode = Episode(
            episode_id="interrupted-render",
            source="youtube_rss",
            title="Interrupted render",
            url="https://youtube.com/watch?v=interrupted",
            status=EpisodeStatus.ANCHOR_GENERATED,
            pipeline_version=2,
            published_at=datetime(2026, 8, 21, tzinfo=UTC),
        )
        db_session.add(episode)
        db_session.commit()
        orphaned = PipelineRun(
            episode_id=episode.id,
            stage=PipelineStage.RENDER,
            status=RunStatus.RUNNING,
        )
        db_session.add(orphaned)
        db_session.commit()
        mock_run.return_value = PipelineReport(
            episode_id=episode.episode_id,
            title=episode.title,
            success=True,
        )

        result = run_latest(db_session, _make_settings(tmp_path))

        assert result is not None
        assert mock_run.call_args.args[1].episode_id == episode.episode_id
        db_session.refresh(orphaned)
        assert orphaned.status == RunStatus.FAILED
        assert orphaned.completed_at is not None
        assert "next scheduled run will resume" in orphaned.error_message


@pytest.mark.parametrize(
    "status",
    [
        EpisodeStatus.SCRIPTED,
        EpisodeStatus.FRAMES_EXTRACTED,
        EpisodeStatus.ANCHOR_GENERATED,
    ],
)
@patch("btcedu.core.pipeline.run_episode_pipeline")
def test_run_pending_includes_every_durable_intermediate_status(
    mock_run, status, db_session, tmp_path
):
    episode = Episode(
        episode_id=f"resume-{status.value}",
        source="youtube_rss",
        title="Resume intermediate status",
        url="https://youtube.com/watch?v=resume",
        status=status,
        pipeline_version=2,
        published_at=datetime(2026, 8, 21, tzinfo=UTC),
    )
    db_session.add(episode)
    db_session.commit()
    mock_run.return_value = PipelineReport(
        episode_id=episode.episode_id,
        title=episode.title,
        success=True,
    )

    reports = run_pending(db_session, _make_settings(tmp_path))

    assert len(reports) == 1
    assert mock_run.call_args.args[1].episode_id == episode.episode_id


def test_orphan_recovery_is_noop_without_running_rows(db_session):
    assert _mark_orphaned_pipeline_runs_interrupted(db_session) == 0


# ── RetryEpisode ─────────────────────────────────────────────────


class TestRetryEpisode:
    @patch("btcedu.core.pipeline._run_stage")
    def test_retries_from_failed_stage(self, mock_stage, db_session, failed_episode, tmp_path):
        """Failed TRANSLATED episode should retry from adapt stage."""
        mock_stage.return_value = StageResult(
            "adapt",
            "success",
            0.5,
            detail="adapted ($0.0375)",
        )
        settings = _make_settings(tmp_path)

        report = retry_episode(db_session, "ep_fail", settings)

        assert report.success is True
        # Only adapt should run (earlier stages skipped)
        assert mock_stage.call_count == 1

        db_session.refresh(failed_episode)
        assert failed_episode.error_message is None

    @patch("btcedu.core.pipeline.run_episode_pipeline")
    def test_cost_limit_resumes_from_failed_stage_without_error_message(
        self, mock_run, db_session, tmp_path
    ):
        episode = Episode(
            episode_id="ep_cost_limit",
            source="youtube_rss",
            title="Cost limited",
            url="https://youtube.com/watch?v=cost",
            status=EpisodeStatus.COST_LIMIT,
            pipeline_version=2,
            content_profile="tagesschau_tr",
            error_message=None,
        )
        db_session.add(episode)
        db_session.flush()
        db_session.add(
            PipelineRun(
                episode_id=episode.id,
                stage=PipelineStage.TRANSCRIPT_VERIFY,
                status=RunStatus.FAILED,
                error_message="[cost_limit] verification plan exceeded",
            )
        )
        db_session.commit()
        settings = _make_settings(tmp_path)
        expected = PipelineReport(
            episode_id=episode.episode_id,
            title=episode.title,
            success=True,
        )
        mock_run.return_value = expected

        report = retry_episode(db_session, episode.episode_id, settings)

        assert report is expected
        db_session.refresh(episode)
        assert episode.status == EpisodeStatus.TRANSCRIBED
        assert episode.error_message is None
        assert mock_run.call_args.args[1] is episode

    def test_rejects_non_failed_episode(self, db_session, tmp_path):
        ep = Episode(
            episode_id="ep_ok",
            source="youtube_rss",
            title="OK",
            url="https://youtube.com/watch?v=ok",
            status=EpisodeStatus.NEW,
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add(ep)
        db_session.commit()

        settings = _make_settings(tmp_path)
        with pytest.raises(ValueError, match="not in a failed state"):
            retry_episode(db_session, "ep_ok", settings)

    def test_rejects_unknown_episode(self, db_session, tmp_path):
        settings = _make_settings(tmp_path)
        with pytest.raises(ValueError, match="Episode not found"):
            retry_episode(db_session, "nonexistent", settings)


# ── WriteReport ──────────────────────────────────────────────────


class TestWriteReport:
    def test_creates_report_json(self, tmp_path):
        report = PipelineReport(
            episode_id="ep001",
            title="Test Episode",
            success=True,
            total_cost_usd=0.038,
            stages=[
                StageResult("download", "success", 1.2, detail="/path/audio.m4a"),
                StageResult("adapt", "success", 5.0, detail="adapted ($0.038)"),
            ],
        )
        report.completed_at = report.started_at

        path = write_report(report, str(tmp_path / "reports"))

        assert Path(path).exists()
        data = json.loads(Path(path).read_text())
        assert data["episode_id"] == "ep001"
        assert data["success"] is True
        assert len(data["stages"]) == 2

    def test_report_contains_required_fields(self, tmp_path):
        report = PipelineReport(
            episode_id="ep002",
            title="Another Episode",
            success=False,
            error="Stage 'download' failed: timeout",
        )
        report.completed_at = report.started_at

        path = write_report(report, str(tmp_path / "reports"))

        data = json.loads(Path(path).read_text())
        required = {
            "episode_id",
            "title",
            "started_at",
            "completed_at",
            "success",
            "error",
            "total_cost_usd",
            "stages",
        }
        assert required.issubset(data.keys())
        assert data["error"] == "Stage 'download' failed: timeout"

    def test_report_dir_created(self, tmp_path):
        """Reports dir is created if it doesn't exist."""
        report = PipelineReport(
            episode_id="ep003",
            title="New Dir Test",
            success=True,
        )
        report.completed_at = report.started_at

        reports_dir = tmp_path / "new_reports"
        path = write_report(report, str(reports_dir))

        assert Path(path).exists()
        assert "ep003" in path


# ── ResolvePipelinePlan ─────────────────────────────────────────


class TestResolvePipelinePlan:
    def test_new_episode_plans_all_stages(self, db_session, new_episode):
        plan = resolve_pipeline_plan(db_session, new_episode)
        assert len(plan) == 22
        assert plan[0] == StagePlan("download", "run", "status=new")
        assert plan[1] == StagePlan("transcribe", "pending", "after prior stages")
        assert plan[2] == StagePlan("transcript_analyze", "pending", "after prior stages")
        assert plan[3] == StagePlan("transcript_verify", "pending", "after prior stages")
        assert plan[4] == StagePlan("correct", "pending", "after prior stages")
        assert plan[-1] == StagePlan("publish", "pending", "after prior stages")

    def test_downloaded_skips_download(self, db_session):
        ep = Episode(
            episode_id="ep_dl",
            source="youtube_rss",
            title="Downloaded",
            url="https://youtube.com/watch?v=dl",
            status=EpisodeStatus.DOWNLOADED,
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add(ep)
        db_session.commit()

        plan = resolve_pipeline_plan(db_session, ep)
        assert plan[0] == StagePlan("download", "skip", "already completed")
        assert plan[1].decision == "run"
        assert plan[2].decision == "pending"
        assert plan[3].decision == "pending"
        assert plan[-1].decision == "pending"

    def test_translated_runs_adapt(self, db_session):
        ep = Episode(
            episode_id="ep_tr",
            source="youtube_rss",
            title="Translated",
            url="https://youtube.com/watch?v=tr",
            status=EpisodeStatus.TRANSLATED,
            pipeline_version=2,
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add(ep)
        db_session.commit()

        plan = resolve_pipeline_plan(db_session, ep)
        skipped = [p for p in plan if p.decision == "skip"]
        assert len(skipped) == 9
        assert plan[9] == StagePlan("adapt", "run", "status=translated")
        assert plan[10] == StagePlan("review_gate_2", "pending", "after prior stages")

    def test_adapted_runs_review_gate_and_chapterize(self, db_session):
        ep = Episode(
            episode_id="ep_adapted",
            source="youtube_rss",
            title="Adapted",
            url="https://youtube.com/watch?v=adapted",
            status=EpisodeStatus.ADAPTED,
            pipeline_version=2,
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add(ep)
        db_session.commit()

        plan = resolve_pipeline_plan(db_session, ep)
        skipped = [p for p in plan if p.decision == "skip"]
        assert len(skipped) == 10
        assert plan[10] == StagePlan("review_gate_2", "run", "status=adapted")
        assert plan[11] == StagePlan("chapterize", "run", "status=adapted")

    def test_published_skips_all(self, db_session):
        ep = Episode(
            episode_id="ep_ref",
            source="youtube_rss",
            title="Refined",
            url="https://youtube.com/watch?v=ref",
            status=EpisodeStatus.PUBLISHED,
            pipeline_version=2,
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add(ep)
        db_session.commit()

        plan = resolve_pipeline_plan(db_session, ep)
        assert all(p.decision == "skip" for p in plan)

    def test_force_does_not_promise_to_redo_completed_stages(self, db_session):
        """The plan must not claim a rewind the run will not perform.

        ``run_episode_pipeline`` skips every stage the episode is already past,
        with or without ``--force``. The plan used to report those stages as
        "run (forced)", which reads as "everything is regenerated" — and on a
        re-cut source that is exactly the wrong thing to believe, because the
        run resumes at the current status and builds on the stale earlier
        artifacts instead.
        """
        ep = Episode(
            episode_id="ep_force",
            source="youtube_rss",
            title="Force",
            url="https://youtube.com/watch?v=force",
            status=EpisodeStatus.PUBLISHED,
            pipeline_version=2,
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add(ep)
        db_session.commit()

        plan = resolve_pipeline_plan(db_session, ep, force=True)

        assert len(plan) == 22
        assert all(p.decision == "skip" for p in plan)
        assert all(p.reason == "already completed" for p in plan)

    def test_force_still_runs_the_stages_ahead_of_the_status(self, db_session):
        """What force is actually for: carrying on past the current stage."""
        ep = Episode(
            episode_id="ep_force_ahead",
            source="youtube_rss",
            title="Force ahead",
            url="https://youtube.com/watch?v=ahead",
            status=EpisodeStatus.ADAPTED,
            pipeline_version=2,
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add(ep)
        db_session.commit()

        plan = resolve_pipeline_plan(db_session, ep, force=True)
        by_stage = {p.stage: p for p in plan}

        assert by_stage["download"].decision == "skip"
        assert by_stage["render"].decision == "run"
        assert by_stage["render"].reason == "forced (ahead of status)"

    def test_the_plan_matches_what_the_run_will_actually_skip(self, db_session):
        """Pin the plan to the executor's own rule, so they cannot drift apart."""
        ep = Episode(
            episode_id="ep_plan_truth",
            source="youtube_rss",
            title="Plan truth",
            url="https://youtube.com/watch?v=truth",
            status=EpisodeStatus.ADAPTED,
            pipeline_version=2,
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add(ep)
        db_session.commit()
        current_order = _STATUS_ORDER[ep.status]

        for force in (False, True):
            plan = resolve_pipeline_plan(db_session, ep, force=force)
            for entry, (_stage, required_status) in zip(plan, _STAGES, strict=True):
                # The executor's condition, verbatim.
                executor_skips = _STATUS_ORDER[required_status] < current_order or (
                    _STATUS_ORDER[required_status] > current_order and not force
                )
                planned_skip = entry.decision != "run"
                assert planned_skip == executor_skips, (entry.stage, force)

    def test_plan_with_error_still_resolves(self, db_session, failed_episode):
        """Pipeline plan ignores error_message — only looks at status."""
        plan = resolve_pipeline_plan(db_session, failed_episode)
        skipped = [p for p in plan if p.decision == "skip"]
        assert len(skipped) == 9
        assert plan[9].decision == "run"
        assert plan[9].stage == "adapt"
        assert plan[10].decision == "pending"
        assert plan[10].stage == "review_gate_2"

    @patch("btcedu.core.pipeline._run_stage")
    def test_stage_callback_invoked(self, mock_stage, db_session, tmp_path):
        """stage_callback is called before each stage that runs."""
        ep = Episode(
            episode_id="ep_cb",
            source="youtube_rss",
            title="Callback",
            url="https://youtube.com/watch?v=cb",
            status=EpisodeStatus.TRANSLATED,
            pipeline_version=2,
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
        )
        db_session.add(ep)
        db_session.commit()

        mock_stage.return_value = StageResult(
            "adapt",
            "success",
            0.5,
            detail="adapted ($0.0375)",
        )
        settings = _make_settings(tmp_path)
        called_stages = []
        run_episode_pipeline(
            db_session,
            ep,
            settings,
            stage_callback=lambda s: called_stages.append(s),
        )
        assert called_stages == ["adapt"]


# ── V2 Pipeline End-to-End ───────────────────────────────────────


class TestV2PipelineE2E:
    """End-to-end test for the v2 pipeline including review gates.

    Simulates a full NEW → PUBLISHED flow by mocking _run_stage to
    advance episode status at each stage, with review gates pausing
    the pipeline until manually approved.
    """

    @pytest.fixture
    def v2_settings(self, tmp_path):
        """Settings for v2 pipeline tests."""
        s = _make_settings(tmp_path)
        s.pipeline_version = 2
        return s

    @pytest.fixture
    def v2_episode(self, db_session):
        ep = Episode(
            episode_id="ep_v2_e2e",
            source="youtube_rss",
            title="V2 E2E Test Episode",
            url="https://youtube.com/watch?v=v2e2e",
            status=EpisodeStatus.NEW,
            published_at=datetime(2025, 6, 1, tzinfo=UTC),
            pipeline_version=2,
        )
        db_session.add(ep)
        db_session.commit()
        return ep

    @pytest.fixture
    def v2_files(self, v2_settings, tmp_path):
        """Create required output files for review gates."""
        ep_id = "ep_v2_e2e"
        t_dir = Path(v2_settings.transcripts_dir) / ep_id
        t_dir.mkdir(parents=True, exist_ok=True)
        (t_dir / "transcript.corrected.de.txt").write_text("corrected", encoding="utf-8")

        o_dir = Path(v2_settings.outputs_dir) / ep_id
        review_dir = o_dir / "review"
        review_dir.mkdir(parents=True, exist_ok=True)
        render_dir = o_dir / "render"
        render_dir.mkdir(parents=True, exist_ok=True)

        # Diff with a real word change — should NOT auto-approve
        (review_dir / "correction_diff.json").write_text(
            json.dumps(
                {
                    "changes": [
                        {"type": "replace", "original": "Bitcon", "corrected": "Bitcoin"},
                    ],
                    "summary": {"total_changes": 1},
                }
            ),
            encoding="utf-8",
        )
        transcript_dir = o_dir / "transcript"
        transcript_dir.mkdir(parents=True, exist_ok=True)
        (transcript_dir / "transcript_qa.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "episode_id": ep_id,
                    "generated_at": datetime.now(UTC).isoformat(),
                    "status": "green",
                    "blocked": False,
                    "findings": [],
                    "summary": {
                        "info_count": 0,
                        "minor_count": 0,
                        "major_count": 0,
                        "critical_count": 0,
                        "blocking_count": 0,
                    },
                    "gate_config": {},
                }
            ),
            encoding="utf-8",
        )
        (o_dir / "script.adapted.tr.md").write_text("adapted", encoding="utf-8")
        (render_dir / "draft.mp4").write_bytes(b"video")
        (o_dir / "chapters.json").write_text(json.dumps({"chapters": []}), encoding="utf-8")

    def _make_stage_side_effect(self, db_session):
        """Return a mock side effect that advances episode status like real stages."""
        _STAGE_RESULT_STATUS = {
            "download": EpisodeStatus.DOWNLOADED,
            "transcribe": EpisodeStatus.TRANSCRIBED,
            "correct": EpisodeStatus.CORRECTED,
            "translate": EpisodeStatus.TRANSLATED,
            "adapt": EpisodeStatus.ADAPTED,
            "chapterize": EpisodeStatus.CHAPTERIZED,
            "frameextract": EpisodeStatus.FRAMES_EXTRACTED,
            "imagegen": EpisodeStatus.IMAGES_GENERATED,
            "tts": EpisodeStatus.TTS_DONE,
            "sceneplan": EpisodeStatus.SCENE_PLANNED,
            "anchorgen": EpisodeStatus.ANCHOR_GENERATED,
            "render": EpisodeStatus.RENDERED,
            "publish": EpisodeStatus.PUBLISHED,
        }

        def side_effect(session, episode, settings, stage_name, force=False):
            # Review gates need real logic — delegate to actual _run_stage
            if stage_name.startswith("review_gate"):
                return _run_stage(session, episode, settings, stage_name, force=force)

            # Normal stages: advance status and return success
            new_status = _STAGE_RESULT_STATUS.get(stage_name)
            if new_status:
                episode.status = new_status
                session.commit()
            return StageResult(stage_name, "success", 0.1, detail="mock ($0.0010)")

        return side_effect

    @patch("btcedu.core.pipeline._run_stage")
    def test_pauses_at_review_gate_1(
        self, mock_stage, db_session, v2_episode, v2_settings, v2_files
    ):
        """Pipeline runs through correct, then pauses at review_gate_1."""
        mock_stage.side_effect = self._make_stage_side_effect(db_session)

        report = run_episode_pipeline(db_session, v2_episode, v2_settings)

        assert report.success is True  # review_pending is not a failure
        # Should have run: download, transcribe, correct, then paused at review_gate_1
        stage_names = [s.stage for s in report.stages if s.status != "skipped"]
        assert "download" in stage_names
        assert "transcribe" in stage_names
        assert "correct" in stage_names
        assert "review_gate_1" in stage_names

        # Episode stays at CORRECTED
        db_session.refresh(v2_episode)
        assert v2_episode.status == EpisodeStatus.CORRECTED

        # Review pending — should not have processed translate
        gate_result = next(s for s in report.stages if s.stage == "review_gate_1")
        assert gate_result.status == "review_pending"

    @patch("btcedu.core.pipeline._run_stage")
    def test_resumes_after_gate_1_approval(
        self, mock_stage, db_session, v2_episode, v2_settings, v2_files
    ):
        """After approving gate 1, pipeline continues to gate 2."""
        from btcedu.core.reviewer import approve_review
        from btcedu.models.review import ReviewTask

        mock_stage.side_effect = self._make_stage_side_effect(db_session)

        # First run: pauses at gate 1
        run_episode_pipeline(db_session, v2_episode, v2_settings)

        # Approve the review
        task = (
            db_session.query(ReviewTask)
            .filter(ReviewTask.episode_id == "ep_v2_e2e", ReviewTask.stage == "correct")
            .first()
        )
        assert task is not None
        approve_review(db_session, task.id)

        # Second run: should get past gate 1 and pause at gate 2
        db_session.refresh(v2_episode)
        report2 = run_episode_pipeline(db_session, v2_episode, v2_settings)

        assert report2.success is True
        gate1_result = next(s for s in report2.stages if s.stage == "review_gate_1")
        assert gate1_result.status == "success"

        # Should have translated + adapted, then paused at gate 2
        stage_statuses = {s.stage: s.status for s in report2.stages}
        assert stage_statuses.get("translate") == "success"
        assert stage_statuses.get("adapt") == "success"
        assert stage_statuses.get("review_gate_2") == "review_pending"

    @patch("btcedu.core.final_review.run_weather_video_checks")
    @patch("btcedu.core.pipeline._run_stage")
    def test_full_pipeline_new_to_published(
        self,
        mock_stage,
        mock_final_review,
        db_session,
        v2_episode,
        v2_settings,
        v2_files,
    ):
        """Full pipeline: NEW → review_gate_1 → review_gate_2 → review_gate_3 → PUBLISHED."""
        from btcedu.core.final_review import FinalReviewResult
        from btcedu.core.reviewer import approve_review
        from btcedu.models.review import ReviewTask

        mock_stage.side_effect = self._make_stage_side_effect(db_session)
        mock_final_review.return_value = FinalReviewResult()

        # Run 1: pauses at gate 1
        run_episode_pipeline(db_session, v2_episode, v2_settings)
        db_session.refresh(v2_episode)
        assert v2_episode.status == EpisodeStatus.CORRECTED

        # Approve gate 1
        task1 = (
            db_session.query(ReviewTask)
            .filter(ReviewTask.episode_id == "ep_v2_e2e", ReviewTask.stage == "correct")
            .first()
        )
        approve_review(db_session, task1.id)

        # Run 2: pauses at gate 2
        db_session.refresh(v2_episode)
        run_episode_pipeline(db_session, v2_episode, v2_settings)
        db_session.refresh(v2_episode)
        assert v2_episode.status == EpisodeStatus.ADAPTED

        # Approve gate 2
        task2 = (
            db_session.query(ReviewTask)
            .filter(ReviewTask.episode_id == "ep_v2_e2e", ReviewTask.stage == "adapt")
            .first()
        )
        approve_review(db_session, task2.id)

        # Run 3: pauses at gate 3
        db_session.refresh(v2_episode)
        run_episode_pipeline(db_session, v2_episode, v2_settings)
        db_session.refresh(v2_episode)
        assert v2_episode.status == EpisodeStatus.RENDERED

        # Approve gate 3
        task3 = (
            db_session.query(ReviewTask)
            .filter(ReviewTask.episode_id == "ep_v2_e2e", ReviewTask.stage == "render")
            .first()
        )
        approve_review(db_session, task3.id)

        # Run 4: publishes
        db_session.refresh(v2_episode)
        report = run_episode_pipeline(db_session, v2_episode, v2_settings)
        db_session.refresh(v2_episode)

        assert report.success is True
        assert v2_episode.status == EpisodeStatus.PUBLISHED

        # Verify all 13 stages were reached across the 4 runs
        stage_statuses = {s.stage: s.status for s in report.stages}
        assert stage_statuses.get("review_gate_3") == "success"
        assert stage_statuses.get("publish") == "success"

    @patch("btcedu.core.pipeline._run_stage")
    def test_v2_plan_shows_all_22_stages(self, mock_stage, db_session, v2_episode, v2_settings):
        """resolve_pipeline_plan returns all 22 v2 stages."""
        plan = resolve_pipeline_plan(db_session, v2_episode, settings=v2_settings)
        assert len(plan) == 22
        stage_names = [p.stage for p in plan]
        assert stage_names == [
            "download",
            "transcribe",
            "transcript_analyze",
            "transcript_verify",
            "correct",
            "transcript_qa",
            "review_gate_transcript_qa",
            "review_gate_1",
            "translate",
            "adapt",
            "review_gate_2",
            "chapterize",
            "frameextract",
            "imagegen",
            "review_gate_stock",
            "tts",
            "sceneplan",
            "anchorgen",
            "review_gate_anchor",
            "render",
            "review_gate_3",
            "publish",
        ]

    def test_v1_plan_is_unchanged_by_transcript_stages(
        self,
        db_session,
        v2_settings,
    ):
        episode = Episode(
            episode_id="ep_v1_compat",
            source="youtube_rss",
            title="Legacy",
            url="https://example.com/v1",
            status=EpisodeStatus.TRANSCRIBED,
            pipeline_version=1,
        )
        db_session.add(episode)
        db_session.commit()

        plan = resolve_pipeline_plan(
            db_session,
            episode,
            settings=v2_settings,
        )

        assert "transcript_analyze" not in [item.stage for item in plan]
        assert "transcript_verify" not in [item.stage for item in plan]
        assert "transcript_qa" not in [item.stage for item in plan]
        assert "review_gate_transcript_qa" not in [item.stage for item in plan]
        correct = next(item for item in plan if item.stage == "correct")
        assert correct.decision == "run"

    @patch("btcedu.core.pipeline._run_stage")
    def test_v2_cost_accumulation(self, mock_stage, db_session, v2_settings, tmp_path):
        """Costs from v2 stages are accumulated in PipelineReport."""
        ep = Episode(
            episode_id="ep_cost",
            source="youtube_rss",
            title="Cost Test",
            url="https://youtube.com/watch?v=cost",
            status=EpisodeStatus.TRANSLATED,
            pipeline_version=2,
        )
        db_session.add(ep)
        db_session.commit()

        # Simulate adapt returning with a cost (TRANSLATED → runs adapt)
        mock_stage.return_value = StageResult(
            "adapt", "success", 0.5, detail="3 adaptations (T1:2, T2:1, $0.0250)"
        )
        report = run_episode_pipeline(db_session, ep, v2_settings)

        assert report.total_cost_usd == pytest.approx(0.025, abs=0.001)


# ── imagegen stage dispatch (generative vs stock) ────────────────


class TestImagegenDispatch:
    """The imagegen stage routes by the profile's imagegen.provider:
    tagesschau_tr calls generate_images; stock profiles use Pexels."""

    def _v2_episode(self, db_session, profile):
        ep = Episode(
            episode_id=f"ep_img_{profile}",
            source="youtube_rss",
            title="Imagegen dispatch test",
            url="https://youtube.com/watch?v=img",
            status=EpisodeStatus.FRAMES_EXTRACTED,
            pipeline_version=2,
            content_profile=profile,
        )
        db_session.add(ep)
        db_session.commit()
        return ep

    def test_generative_profile_calls_generate_images(self, db_session, tmp_path):
        settings = _make_settings(tmp_path)
        settings.pipeline_version = 2
        ep = self._v2_episode(db_session, "tagesschau_tr")

        fake_result = MagicMock(
            skipped=False,
            generated_count=8,
            template_count=0,
            failed_count=0,
            cost_usd=0.12,
        )
        with (
            patch(
                "btcedu.core.image_generator.generate_images", return_value=fake_result
            ) as mock_gen,
            patch("btcedu.core.stock_images.search_stock_images") as mock_stock,
        ):
            result = _run_stage(db_session, ep, settings, "imagegen")

        mock_gen.assert_called_once()
        mock_stock.assert_not_called()
        assert result.status == "success"

    def test_default_profile_uses_stock_path(self, db_session, tmp_path):
        settings = _make_settings(tmp_path)
        settings.pipeline_version = 2
        ep = self._v2_episode(db_session, "bitcoin_podcast")

        rank_result = MagicMock(chapters_ranked=3, chapters_skipped=0, total_cost_usd=0.0)
        with (
            patch("btcedu.core.image_generator.generate_images") as mock_gen,
            patch("btcedu.core.stock_images.search_stock_images") as mock_search,
            patch(
                "btcedu.core.stock_images.rank_candidates", return_value=rank_result
            ) as mock_rank,
        ):
            result = _run_stage(db_session, ep, settings, "imagegen")

        mock_gen.assert_not_called()
        mock_search.assert_called_once()
        mock_rank.assert_called_once()
        assert result.status == "success"
