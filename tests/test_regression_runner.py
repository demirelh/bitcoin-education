import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from btcedu.config import Settings
from btcedu.core.pipeline import StageResult
from btcedu.core.regression_runner import (
    _rebind_review_artifacts,
    _recent_episode_ids,
    run_recent_episode_regression,
)
from btcedu.core.reviewer import _compute_artifact_hash, has_approved_review_for_artifacts
from btcedu.db import get_session_factory, init_db
from btcedu.models.episode import Episode, EpisodeStatus
from btcedu.models.review import ReviewStatus, ReviewTask


def test_regression_run_is_stage_major_and_isolated(tmp_path):
    database_url = f"sqlite:///{tmp_path / 'production.db'}"
    init_db(database_url)
    session = get_session_factory(database_url)()
    outputs = tmp_path / "outputs"
    transcripts = tmp_path / "transcripts"
    raw = tmp_path / "raw"
    reports = tmp_path / "reports"
    now = datetime.now(UTC)

    episode_ids = ["ep-new", "ep-middle", "ep-old"]
    for index, episode_id in enumerate(episode_ids):
        session.add(
            Episode(
                episode_id=episode_id,
                source="youtube_rss",
                title=episode_id,
                url=f"https://example.com/{episode_id}",
                published_at=now - timedelta(days=index),
                status=EpisodeStatus.ADAPTED,
                pipeline_version=2,
                content_profile="tagesschau_tr",
            )
        )
        episode_dir = outputs / episode_id
        episode_dir.mkdir(parents=True)
        (episode_dir / "marker.txt").write_text("production", encoding="utf-8")
        gate_path = episode_dir / "translation_quality_gate.json"
        narration_path = episode_dir / "script.adapted.tr.md"
        gate_path.write_text('{"status":"red"}', encoding="utf-8")
        narration_path.write_text("Onaylı anlatım.", encoding="utf-8")
        artifacts = [str(gate_path), str(narration_path)]
        session.add(
            ReviewTask(
                episode_id=episode_id,
                stage="translation_qa",
                status=ReviewStatus.APPROVED.value,
                artifact_paths=json.dumps(artifacts),
                artifact_hash=_compute_artifact_hash(artifacts),
            )
        )
    session.commit()

    settings = Settings(
        database_url=database_url,
        outputs_dir=str(outputs),
        transcripts_dir=str(transcripts),
        raw_data_dir=str(raw),
        reports_dir=str(reports),
    )
    calls: list[tuple[str, str]] = []

    def fake_run_stage(isolated_session, episode, isolated_settings, stage_name, force=False):
        assert isolated_settings.outputs_dir != str(outputs)
        assert force is True
        isolated_artifacts = [
            str(
                Path(isolated_settings.outputs_dir)
                / episode.episode_id
                / "translation_quality_gate.json"
            ),
            str(Path(isolated_settings.outputs_dir) / episode.episode_id / "script.adapted.tr.md"),
        ]
        assert has_approved_review_for_artifacts(
            isolated_session,
            episode.episode_id,
            "translation_qa",
            isolated_artifacts,
        )
        calls.append((stage_name, episode.episode_id))
        return StageResult(stage_name, "success", 0.0, detail="ok")

    with patch("btcedu.core.pipeline._run_stage", side_effect=fake_run_stage):
        result = run_recent_episode_regression(
            session,
            settings,
            from_stage="render",
            only_stage=True,
        )

    assert result.episode_ids == episode_ids
    assert result.stages == ["render"]
    assert calls == [("render", episode_id) for episode_id in episode_ids]
    for episode_id in episode_ids:
        assert (outputs / episode_id / "marker.txt").read_text(encoding="utf-8") == "production"
    session.close()


def test_regression_run_can_target_one_stage_after_chapterize(tmp_path):
    database_url = f"sqlite:///{tmp_path / 'production.db'}"
    init_db(database_url)
    session = get_session_factory(database_url)()
    now = datetime.now(UTC)
    episode_ids = ["ep-new", "ep-middle", "ep-old"]

    for index, episode_id in enumerate(episode_ids):
        session.add(
            Episode(
                episode_id=episode_id,
                source="youtube_rss",
                title=episode_id,
                url=f"https://example.com/{episode_id}",
                published_at=now - timedelta(days=index),
                status=EpisodeStatus.RENDERED,
                pipeline_version=2,
                content_profile="tagesschau_tr",
            )
        )
    session.commit()

    settings = Settings(
        database_url=database_url,
        outputs_dir=str(tmp_path / "outputs"),
        transcripts_dir=str(tmp_path / "transcripts"),
        raw_data_dir=str(tmp_path / "raw"),
        reports_dir=str(tmp_path / "reports"),
    )
    calls: list[tuple[str, str]] = []

    def fake_run_stage(isolated_session, episode, isolated_settings, stage_name, force=False):
        calls.append((stage_name, episode.episode_id))
        return StageResult(stage_name, "success", 0.0, detail="ok")

    with patch("btcedu.core.pipeline._run_stage", side_effect=fake_run_stage):
        result = run_recent_episode_regression(
            session,
            settings,
            from_stage="render",
            only_stage=True,
        )

    assert result.stages == ["render"]
    assert calls == [("render", episode_id) for episode_id in episode_ids]
    session.close()


def test_publish_only_regression_forces_dry_run(tmp_path):
    database_url = f"sqlite:///{tmp_path / 'production.db'}"
    init_db(database_url)
    session = get_session_factory(database_url)()
    now = datetime.now(UTC)

    for index in range(3):
        episode_id = f"ep-{index}"
        session.add(
            Episode(
                episode_id=episode_id,
                source="youtube_rss",
                title=episode_id,
                url=f"https://example.com/{episode_id}",
                published_at=now - timedelta(days=index),
                status=EpisodeStatus.PUBLISHED,
                pipeline_version=2,
                content_profile="tagesschau_tr",
            )
        )
    session.commit()

    settings = Settings(
        database_url=database_url,
        outputs_dir=str(tmp_path / "outputs"),
        transcripts_dir=str(tmp_path / "transcripts"),
        raw_data_dir=str(tmp_path / "raw"),
        reports_dir=str(tmp_path / "reports"),
        dry_run=False,
    )

    def fake_run_stage(isolated_session, episode, isolated_settings, stage_name, force=False):
        assert isolated_settings.dry_run is True
        assert episode.status == EpisodeStatus.APPROVED
        return StageResult(stage_name, "success", 0.0, detail="dry-run")

    with patch("btcedu.core.pipeline._run_stage", side_effect=fake_run_stage):
        result = run_recent_episode_regression(
            session,
            settings,
            from_stage="publish",
            only_stage=True,
        )

    assert result.stages == ["publish"]
    session.expire_all()
    assert all(episode.status == EpisodeStatus.PUBLISHED for episode in session.query(Episode))
    session.close()


def test_rebinding_does_not_approve_changed_render(db_session, tmp_path):
    source = tmp_path / "source"
    isolated = tmp_path / "isolated"
    source.mkdir()
    isolated.mkdir()
    draft = source / "draft.mp4"
    copy = isolated / "draft.mp4"
    draft.write_bytes(b"approved render")
    original_hash = _compute_artifact_hash([str(draft)])
    task = ReviewTask(
        episode_id="ep-rerendered",
        stage="render",
        status=ReviewStatus.APPROVED.value,
        artifact_paths=json.dumps([str(draft)]),
        artifact_hash=original_hash,
    )
    db_session.add(task)
    db_session.commit()
    draft.write_bytes(b"changed render")
    copy.write_bytes(draft.read_bytes())

    _rebind_review_artifacts(
        db_session,
        Settings(outputs_dir=str(source)),
        Settings(outputs_dir=str(isolated)),
    )

    assert json.loads(task.artifact_paths) == [str(copy)]
    assert task.artifact_hash == original_hash
    assert not has_approved_review_for_artifacts(db_session, task.episode_id, "render", [str(copy)])


def test_imagegen_regression_selects_recent_episodes_with_chapters(tmp_path):
    database_url = f"sqlite:///{tmp_path / 'production.db'}"
    init_db(database_url)
    session = get_session_factory(database_url)()
    outputs = tmp_path / "outputs"
    now = datetime.now(UTC)

    for index, episode_id in enumerate(("new-ready", "new-incomplete", "middle", "old")):
        session.add(
            Episode(
                episode_id=episode_id,
                source="youtube_rss",
                title=episode_id,
                url=f"https://example.com/{episode_id}",
                published_at=now - timedelta(days=index),
                status=EpisodeStatus.FRAMES_EXTRACTED,
                pipeline_version=2,
                content_profile="tagesschau_tr",
            )
        )
        if episode_id != "new-incomplete":
            episode_dir = outputs / episode_id
            episode_dir.mkdir(parents=True)
            (episode_dir / "chapters.json").write_text("{}", encoding="utf-8")
    session.commit()

    selected = _recent_episode_ids(
        session,
        profile="tagesschau_tr",
        count=3,
        outputs_dir=str(outputs),
        required_artifact="chapters.json",
    )

    assert selected == ["new-ready", "middle", "old"]
    session.close()
