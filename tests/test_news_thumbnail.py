import json
import shutil
import subprocess
from datetime import UTC, datetime

import pytest
from PIL import Image, ImageDraw

from btcedu.core import news_thumbnail as nt

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")

FONT = nt._resolve_font(None)


def _episode(tmp_path, chapters=None):
    ep = tmp_path / "ep"
    (ep / "render").mkdir(parents=True)
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
            "testsrc2=size=640x360:rate=5:duration=12", "-pix_fmt", "yuv420p",
            str(ep / "render" / "draft.mp4"),
        ],
        check=True,
    )  # fmt: skip
    (ep / "render" / "render_manifest.json").write_text(
        json.dumps(
            {
                "total_duration_seconds": 12,
                "scenes": [
                    {"template_id": "studio_opening_wide", "chapter_id": "ch01",
                     "start_seconds_in_episode": 0, "duration_seconds": 3},
                    {"template_id": "reporter_fullscreen", "chapter_id": "ch02",
                     "start_seconds_in_episode": 3, "duration_seconds": 3},
                    {"template_id": "studio_anchor_medium", "chapter_id": "ch02",
                     "start_seconds_in_episode": 6, "duration_seconds": 4},
                ],
            }
        )
    )  # fmt: skip
    chapters = chapters or [
        {"chapter_id": "ch01", "order": 1, "title": "ALMANYA24", "visual": {"type": "title_card"}},
        {"chapter_id": "ch02", "order": 2, "title": "Yeşillerin ekonomi çizgisi",
         "visual": {"type": "b_roll"}},
        {"chapter_id": "ch03", "order": 3, "title": "CDU'da yeni lider",
         "visual": {"type": "b_roll"}},
    ]  # fmt: skip
    (ep / "chapters.json").write_text(json.dumps({"chapters": chapters}, ensure_ascii=False))
    return ep


def test_turkish_upper_keeps_dotted_and_dotless_i():
    assert nt.turkish_upper("yeşillerin ışık iddiası") == "YEŞİLLERİN IŞIK İDDİASI"


def test_selects_mid_presenter_scene_of_lead_story():
    manifest = json.loads(
        json.dumps(
            {
                "scenes": [
                    {"template_id": "studio_opening_wide", "chapter_id": "ch01",
                     "start_seconds_in_episode": 0, "duration_seconds": 30},
                    {"template_id": "studio_anchor_medium", "chapter_id": "ch02",
                     "start_seconds_in_episode": 30, "duration_seconds": 20},
                ]
            }
        )
    )  # fmt: skip
    chapters = [
        {"chapter_id": "ch01", "title": "ALMANYA24", "visual": {"type": "title_card"}},
        {"chapter_id": "ch02", "title": "Haber", "visual": {"type": "b_roll"}},
    ]
    assert nt.select_frame(manifest, chapters, "ALMANYA24") == (40.0, "ch02")


def test_builds_1280x720_jpeg_under_2mb(tmp_path):
    ep = _episode(tmp_path)
    out = nt.build_news_thumbnail(ep, broadcast_date=datetime(2026, 12, 5, 19, 51, tzinfo=UTC))

    assert out == ep / "render" / "thumbnail.jpg"
    with Image.open(out) as img:
        assert img.format == "JPEG"
        assert img.size == (1280, 720)
    assert out.stat().st_size < 2 * 1024 * 1024
    meta = json.loads(out.with_suffix(".json").read_text())
    assert meta["headline"] == "Yeşillerin ekonomi çizgisi"
    assert meta["chapter_id"] == "ch02"
    assert meta["frame_seconds"] == 8.0
    # 19:51 UTC is 20:51 in Berlin, same day.
    assert meta["date"] == "05.12.2026"


def test_bottom_right_corner_stays_free_of_text(tmp_path):
    frame = Image.new("RGB", (1920, 1080), (128, 128, 128))
    img = nt.compose(frame, "Çok uzun bir başlık " * 4, "05.12.2026", font_path=FONT)
    corner = img.crop((1280 - 220, 720 - 90, 1280, 720))
    assert corner.getextrema() == ((128, 128), (128, 128), (128, 128))


def test_headline_wraps_within_column_without_dropping_words():
    draw = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    text = nt.turkish_upper("Venezuela'da belirsizlik sürüyor ve muhalefet sokakta")
    width = nt._TEXT_RIGHT - nt._TEXT_LEFT
    font, lines, _ = nt.fit_headline(draw, text, FONT, width, 400)

    assert 2 <= len(lines) <= 4
    assert " ".join(lines) == text  # long titles shrink, words are never dropped
    assert all(draw.textlength(line, font=font) <= width for line in lines)
    assert "İ" in "".join(lines)

    short = nt.turkish_upper("Yeşillerin ekonomi çizgisi")
    font, lines, _ = nt.fit_headline(draw, short, FONT, width, 400)
    assert lines == ["YEŞİLLERİN", "EKONOMİ", "ÇİZGİSİ"]
    assert font.size >= 80


def test_cached_until_inputs_change(tmp_path, monkeypatch):
    ep = _episode(tmp_path)
    first = nt.build_news_thumbnail(ep, broadcast_date=datetime(2026, 12, 5))
    calls = []
    monkeypatch.setattr(nt, "_extract_frame", lambda *a: calls.append(a) or 1 / 0)

    assert nt.build_news_thumbnail(ep, broadcast_date=datetime(2026, 12, 5)) == first
    assert calls == []

    with pytest.raises(ZeroDivisionError):
        nt.build_news_thumbnail(ep, broadcast_date=datetime(2026, 12, 6))
    assert len(calls) == 1


def test_no_video_returns_none(tmp_path):
    assert nt.build_news_thumbnail(tmp_path) is None
