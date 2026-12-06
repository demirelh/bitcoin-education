"""Vision relevance check for stock photos (btcedu/core/image_relevance.py)."""

import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from btcedu.config import Settings
from btcedu.core.image_relevance import VisionCheckConfig, judge_candidates, prepare_image
from btcedu.models.chapter_schema import ChapterDocument
from btcedu.services.claude_service import ClaudeResponse
from btcedu.services.claude_service import call_claude_vision as real_call_claude_vision

ENABLED = VisionCheckConfig(enabled=True, provider="anthropic", max_candidates=4)


def _jpeg(size=(1600, 900), color=(30, 90, 160)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, format="JPEG")
    return out.getvalue()


def _answer(*verdicts) -> ClaudeResponse:
    payload = {
        "verdicts": [
            {"image": i, "fit": fit, "reason": reason}
            for i, (fit, reason) in enumerate(verdicts, start=1)
        ]
    }
    return ClaudeResponse(
        text=json.dumps(payload),
        input_tokens=2000,
        output_tokens=80,
        cost_usd=0.0072,
        model="claude-test",
    )


def _chapter():
    return ChapterDocument(
        **{
            "schema_version": "1.0",
            "episode_id": "ep",
            "title": "Ep",
            "total_chapters": 1,
            "estimated_duration_seconds": 5,
            "chapters": [
                {
                    "chapter_id": "ch02",
                    "title": "YEŞİLLERİN EKONOMİ ÇİZGİSİ",
                    "order": 1,
                    "narration": {
                        "text": "Yeşiller parti kongresinde ekonomi çizgisini belirledi.",
                        "word_count": 7,
                        "estimated_duration_seconds": 5,
                    },
                    "visual": {
                        "type": "b_roll",
                        "description": "Party congress in Germany",
                        "image_prompt": "Delegates at a German party congress",
                    },
                    "overlays": [],
                    "transitions": {"in": "cut", "out": "cut"},
                }
            ],
        }
    ).chapters[0]


def _photo(photo_id, alt="photo"):
    return SimpleNamespace(
        id=photo_id,
        width=1920,
        height=1080,
        photographer="Photographer",
        photographer_url="https://example.com/p",
        url=f"https://example.com/{photo_id}",
        alt=alt,
        src_large=f"https://images.example.com/{photo_id}.jpg",
    )


def _pexels(photos_by_query):
    service = MagicMock()
    service.search.side_effect = lambda **kw: SimpleNamespace(
        photos=photos_by_query(kw["query"]) if callable(photos_by_query) else photos_by_query
    )
    service.download_photo.side_effect = lambda photo, path, size: path.write_bytes(
        f"full-{photo.id}".encode()
    )
    return service


def _run_fallback(tmp_path, service, vision, vision_mock, **kwargs):
    from btcedu.core.image_generator import _generate_pexels_fallback

    with (
        patch("btcedu.services.pexels_service.PexelsService", return_value=service),
        patch("btcedu.core.image_generator._pexels_preview_bytes", return_value=_jpeg()),
        patch("btcedu.services.claude_service.call_claude_vision", vision_mock),
    ):
        return _generate_pexels_fallback(
            _chapter(),
            tmp_path,
            Settings(pexels_api_key="k", anthropic_api_key="a"),
            vision=vision,
            **kwargs,
        )


def test_prepare_image_downscales_to_768px_jpeg():
    data = prepare_image(_jpeg((4000, 2000)))
    with Image.open(io.BytesIO(data)) as image:
        assert image.format == "JPEG"
        assert max(image.size) == 768


def test_judge_candidates_one_call_for_all_candidates():
    vision = MagicMock(return_value=_answer((False, "US VOTE sticker"), (True, "German congress")))
    with patch("btcedu.services.claude_service.call_claude_vision", vision):
        result = judge_candidates(
            [(1, _jpeg()), (2, _jpeg())], "Title: X", Settings(anthropic_api_key="a"), ENABLED
        )
    vision.assert_called_once()
    assert len(vision.call_args.args[2]) == 2
    assert result.is_rejected(1) and not result.is_rejected(2)
    assert result.verdicts[1].reason == "US VOTE sticker"
    assert result.cost_usd == pytest.approx(0.0072)


def test_judge_candidates_uses_profile_template():
    vision = MagicMock(return_value=_answer((True, "ok")))
    config = VisionCheckConfig(enabled=True, prompt_namespace="tagesschau_tr")
    with patch("btcedu.services.claude_service.call_claude_vision", vision):
        judge_candidates([(1, _jpeg())], "Title: X", Settings(anthropic_api_key="a"), config)
    assert "ALMANYA24" in vision.call_args.args[0]
    assert "VOTE" in vision.call_args.args[0]


def test_mismatched_candidate_rejected_and_next_used(tmp_path):
    service = _pexels([_photo(1, "vote ballot"), _photo(2, "party congress"), _photo(3)])
    vision = MagicMock(
        return_value=_answer((False, "US VOTE sticker"), (True, "fits"), (True, "fits"))
    )
    entry = _run_fallback(
        tmp_path, service, ENABLED, vision, beat_index=1, query="green voting card"
    )

    vision.assert_called_once()
    assert entry.metadata["pexels_id"] == 2
    assert service.download_photo.call_args.args[0].id == 2
    check = entry.metadata["relevance_check"]
    assert check["status"] == "fit"
    assert check["rejected"] == [
        {
            "pexels_id": 1,
            "alt_text": "vote ballot",
            "search_query": "green voting card",
            "reason": "US VOTE sticker",
        }
    ]
    assert entry.metadata["cost_usd"] == pytest.approx(0.0072)
    assert service.search.call_args.kwargs["per_page"] == 4


def test_all_rejected_tries_shorter_query_then_keeps_first_pick(tmp_path):
    service = _pexels(lambda q: [_photo(10), _photo(11)] if len(q.split()) > 2 else [_photo(12)])
    vision = MagicMock(
        side_effect=[_answer((False, "rubble"), (False, "rubble")), _answer((False, "road"))]
    )
    entry = _run_fallback(
        tmp_path, service, ENABLED, vision, query="plane crash wreckage sea coast"
    )

    assert vision.call_count == 2
    assert entry.metadata["pexels_id"] == 10
    check = entry.metadata["relevance_check"]
    assert check["status"] == "all_rejected"
    assert [r["pexels_id"] for r in check["rejected"]] == [10, 11, 12]


def test_api_error_fails_open(tmp_path):
    service = _pexels([_photo(1), _photo(2)])
    vision = MagicMock(side_effect=RuntimeError("anthropic 529 overloaded"))
    entry = _run_fallback(tmp_path, service, ENABLED, vision, query="party congress")

    assert entry.metadata["pexels_id"] == 1
    assert entry.metadata["relevance_check"]["status"] == "error"
    assert "overloaded" in entry.metadata["relevance_check"]["error"]


def test_unparseable_answer_fails_open(tmp_path):
    service = _pexels([_photo(1), _photo(2)])
    vision = MagicMock(return_value=ClaudeResponse("I cannot", 1, 1, 0.0, "m"))
    entry = _run_fallback(tmp_path, service, ENABLED, vision, query="party congress")
    assert entry.metadata["pexels_id"] == 1
    assert entry.metadata["relevance_check"]["status"] == "error"


def test_switch_off_makes_no_call(tmp_path):
    service = _pexels([_photo(1), _photo(2)])
    vision = MagicMock()
    with patch("btcedu.core.image_generator._pexels_preview_bytes") as preview:
        entry = _run_fallback(
            tmp_path, service, VisionCheckConfig(enabled=False), vision, query="party congress"
        )
        preview.assert_not_called()
    vision.assert_not_called()
    assert entry.metadata["pexels_id"] == 1
    assert "relevance_check" not in entry.metadata
    assert service.search.call_args.kwargs["per_page"] == 1


def test_dry_run_makes_no_call():
    vision = MagicMock()
    with patch("btcedu.services.claude_service.call_claude_vision", vision):
        result = judge_candidates(
            [(1, _jpeg())], "ctx", Settings(dry_run=True, anthropic_api_key="a"), ENABLED
        )
    vision.assert_not_called()
    assert result.error == "dry_run" and not result.verdicts


def test_profile_switch_only_on_for_tagesschau_tr():
    from btcedu.profiles import get_registry

    registry = get_registry(Settings())
    tagesschau = registry.get("tagesschau_tr")
    config = VisionCheckConfig.from_profile(
        tagesschau.stage_config.get("imagegen"), tagesschau.prompt_namespace
    )
    assert config.enabled and config.prompt_namespace == "tagesschau_tr"
    bitcoin = registry.get("bitcoin_podcast")
    assert not VisionCheckConfig.from_profile(bitcoin.stage_config.get("imagegen")).enabled


def test_stock_ranking_selection_moves_off_rejected_photo(tmp_path):
    from btcedu.core.stock_images import _vision_adjust_selection

    folder = tmp_path / "images" / "candidates" / "ch02"
    folder.mkdir(parents=True)
    candidates = []
    for rank, pid in enumerate([101, 102, 103], start=1):
        (folder / f"{pid}.jpg").write_bytes(_jpeg())
        candidates.append(
            {
                "pexels_id": pid,
                "asset_type": "photo",
                "local_path": f"images/candidates/ch02/{pid}.jpg",
                "rank": rank,
                "selected": rank == 1,
            }
        )
    vision = MagicMock(return_value=_answer((False, "US flag"), (True, "fits"), (True, "fits")))
    with patch("btcedu.services.claude_service.call_claude_vision", vision):
        cost = _vision_adjust_selection(
            candidates, _chapter(), tmp_path, Settings(anthropic_api_key="a"), ENABLED, set()
        )
    vision.assert_called_once()
    assert cost == pytest.approx(0.0072)
    assert [c["selected"] for c in candidates] == [False, True, False]
    assert candidates[0]["vision_reason"] == "US flag"


def test_stock_ranking_keeps_selection_on_api_error(tmp_path):
    from btcedu.core.stock_images import _vision_adjust_selection

    (tmp_path / "a.jpg").write_bytes(_jpeg())
    (tmp_path / "b.jpg").write_bytes(_jpeg())
    candidates = [
        {"pexels_id": 1, "local_path": "a.jpg", "rank": 1, "selected": True},
        {"pexels_id": 2, "local_path": "b.jpg", "rank": 2, "selected": False},
    ]
    with patch(
        "btcedu.services.claude_service.call_claude_vision", side_effect=RuntimeError("down")
    ):
        _vision_adjust_selection(
            candidates, _chapter(), tmp_path, Settings(anthropic_api_key="a"), ENABLED, set()
        )
    assert candidates[0]["selected"] and not candidates[1]["selected"]


def test_call_claude_vision_sends_base64_images_to_anthropic():
    client = MagicMock()
    client.messages.create.return_value = SimpleNamespace(
        content=[SimpleNamespace(type="text", text='{"verdicts": []}')],
        usage=SimpleNamespace(input_tokens=1000, output_tokens=50),
    )
    settings = Settings(anthropic_api_key="a", llm_provider="github_models")
    with patch("anthropic.Anthropic", return_value=client):
        response = real_call_claude_vision("sys", "judge", [b"img1", b"img2"], settings)

    request = client.messages.create.call_args.kwargs
    images = [b for b in request["messages"][0]["content"] if b["type"] == "image"]
    assert len(images) == 2
    assert images[0]["source"] == {
        "type": "base64",
        "media_type": "image/jpeg",
        "data": "aW1nMQ==",
    }
    assert request["system"] == "sys"
    assert response.cost_usd == pytest.approx(0.00375)


def test_call_claude_vision_copilot_route_hands_over_image_files():
    from pathlib import Path

    seen = {}

    def fake_cli(system_prompt, task, settings, json_mode, model_override):
        paths = [
            Path(line.split(": ", 1)[1]) for line in task.splitlines() if line.startswith("Image ")
        ]
        seen["bytes"] = [path.read_bytes() for path in paths]
        seen["json_mode"] = json_mode
        seen["model"] = model_override
        return ClaudeResponse('{"verdicts": []}', 10, 5, 0.0, "copilot/m")

    settings = Settings(llm_provider="copilot_cli")
    with patch("btcedu.services.claude_service._call_copilot_cli", side_effect=fake_cli):
        real_call_claude_vision(
            "sys", "judge", [b"a", b"b"], settings, model_override="claude-sonnet-5.5"
        )
    assert seen == {"bytes": [b"a", b"b"], "json_mode": True, "model": "claude-sonnet-5.5"}
