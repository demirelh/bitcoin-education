"""A render that shows the AI presenter never publishes itself."""

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from btcedu.config import Settings
from btcedu.core.pipeline import _render_shows_presenter, _run_stage
from btcedu.models.episode import Episode, EpisodeStatus

EPISODE_ID = "ep_presenter"


@pytest.fixture
def settings(tmp_path):
    return Settings(
        anthropic_api_key="sk-ant-test",
        openai_api_key="sk-test",
        outputs_dir=str(tmp_path / "outputs"),
        reports_dir=str(tmp_path / "reports"),
        raw_data_dir=str(tmp_path / "raw"),
        transcripts_dir=str(tmp_path / "transcripts"),
        database_url=f"sqlite:///{tmp_path / 'pipeline.db'}",
        dry_run=True,
        pipeline_version=2,
    )


@pytest.fixture
def episode(db_session):
    ep = Episode(
        episode_id=EPISODE_ID,
        source="youtube_rss",
        title="tagesschau 20:00 Uhr, 02.12.2026",
        url="https://youtube.com/watch?v=presenter",
        status=EpisodeStatus.APPROVED,
        published_at=datetime.now(UTC),
        pipeline_version=2,
    )
    db_session.add(ep)
    db_session.commit()
    return ep


def _write_manifest(settings: Settings, scenes: list[dict] | None) -> None:
    render_dir = Path(settings.outputs_dir) / EPISODE_ID / "render"
    render_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict = {"episode_id": EPISODE_ID, "segments": []}
    if scenes is not None:
        manifest["scenes"] = scenes
    (render_dir / "render_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


class TestRenderShowsPresenter:
    def test_no_manifest(self, settings, episode):
        assert _render_shows_presenter(settings, episode) is False

    def test_plain_bulletin(self, settings, episode):
        _write_manifest(settings, None)
        assert _render_shows_presenter(settings, episode) is False

    def test_scene_render_without_presenter_clip(self, settings, episode):
        _write_manifest(settings, [{"scene_id": "s1", "avatar_clip": ""}])
        assert _render_shows_presenter(settings, episode) is False

    def test_scene_render_with_presenter_clip(self, settings, episode):
        _write_manifest(settings, [{"scene_id": "s1", "avatar_clip": "anchor/s1.webm"}])
        assert _render_shows_presenter(settings, episode) is True

    def test_unreadable_manifest(self, settings, episode):
        render_dir = Path(settings.outputs_dir) / EPISODE_ID / "render"
        render_dir.mkdir(parents=True)
        (render_dir / "render_manifest.json").write_text("{", encoding="utf-8")
        assert _render_shows_presenter(settings, episode) is False


class TestPublishStage:
    def _run(self, db_session, episode, settings):
        publish = MagicMock(return_value=MagicMock(skipped=False, youtube_url="https://y/1"))
        review = MagicMock()
        with (
            patch("btcedu.core.pipeline._profile_pipeline_flags", return_value=(True, True)),
            patch("btcedu.core.publisher.publish_video", publish),
            patch("btcedu.core.publisher.request_publish_review", review),
            patch("btcedu.core.publisher._publish_artifact_paths", return_value=[]),
            patch(
                "btcedu.core.reviewer.has_approved_review_for_artifacts",
                side_effect=lambda _s, _e, stage, _a: stage == "render",
            ),
        ):
            result = _run_stage(db_session, episode, settings, "publish")
        return result, publish, review

    def test_presenter_render_waits_for_a_person(self, db_session, episode, settings):
        _write_manifest(settings, [{"scene_id": "s1", "avatar_clip": "anchor/s1.webm"}])

        result, publish, review = self._run(db_session, episode, settings)

        assert result.status == "review_pending"
        publish.assert_not_called()
        review.assert_called_once()

    def test_plain_bulletin_still_publishes_itself(self, db_session, episode, settings):
        _write_manifest(settings, None)

        result, publish, review = self._run(db_session, episode, settings)

        assert result.status == "success"
        publish.assert_called_once()
        review.assert_not_called()

    def test_an_adjudication_hold_waits_for_a_person(self, db_session, episode, settings):
        _write_manifest(settings, None)

        with patch(
            "btcedu.core.qa_reviewer.adjudication_publish_hold",
            return_value="translation adjudication hold: wrong institution",
        ):
            result, publish, review = self._run(db_session, episode, settings)

        assert result.status == "review_pending"
        assert "wrong institution" in result.detail
        publish.assert_not_called()
        review.assert_called_once()

    def test_a_profile_may_let_the_presenter_publish_itself(self, db_session, episode, settings):
        _write_manifest(settings, [{"scene_id": "s1", "avatar_clip": "anchor/s1.webm"}])

        with patch("btcedu.core.pipeline._presenter_publish_unattended", return_value=True):
            result, publish, review = self._run(db_session, episode, settings)

        assert result.status == "success"
        publish.assert_called_once()
        review.assert_not_called()
