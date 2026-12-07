"""Rundown items appear with their teaser, also behind the studio opening's lead-in.

2026-12-06: the opening waited 2.5 s for the camera, the captions moved with it,
the rundown did not — "Pearl Harbor" appeared while the presenter was still on
the Le Pen sentence.
"""

from btcedu.core.renderer import _after_lead_in, _chapter_to_overlay_specs
from btcedu.models.chapter_schema import Chapter, Narration, Overlay, Transitions, Visual
from btcedu.services.ffmpeg_service import OverlaySpec

OPENING = (
    "İyi akşamlar, hoş geldiniz. Bülteni açan başlıklar şöyle. "
    "Le Pen ve Meloni yakınlaşırken AfD temsilcileri Roma'daki etkinlikte yer almıyor. "
    "Pearl Harbor'daki anma alanını her yıl 1,6 milyondan fazla kişi ziyaret ediyor. "
    "Yaklaşık 20.000 hane soğuk ve kar altında ısıtmasız kaldı."
)
ANCHORS = [
    "Le Pen ve Meloni yakınlaşırken AfD temsilcileri Roma'daki etkinlikte yer almıyor",
    "Pearl Harbor'daki anma alanını her yıl 1,6 milyondan fazla kişi ziyaret ediyor",
    "Yaklaşık 20.000 hane soğuk ve kar altında ısıtmasız kaldı",
]


def _timings() -> list[dict]:
    words = OPENING.split()
    return [{"w": w, "s": i * 0.5, "e": i * 0.5 + 0.4} for i, w in enumerate(words)]


def _opening() -> Chapter:
    return Chapter(
        chapter_id="ch01",
        title="Açılış",
        order=1,
        narration=Narration(
            text=OPENING, word_count=len(OPENING.split()), estimated_duration_seconds=25
        ),
        visual=Visual(type="title_card", description="Almanya'nın nabzı burada atıyor."),
        transitions=Transitions(**{"in": "fade", "out": "cut"}),
        overlays=[
            Overlay(
                type="rundown",
                text="BUGÜN",
                start_offset_seconds=0.0,
                duration_seconds=20.0,
                items=[
                    "AVRUPA SAĞINDA YAKINLAŞMA",
                    "PEARL HARBOR'DA SAVAŞIN İZLERİ",
                    "SOFYA'DA ISINMA KRİZİ",
                ],
                anchors=ANCHORS,
            )
        ],
    )


def _spoken_at(anchor: str) -> float:
    return OPENING.split().index(anchor.split()[0]) * 0.5


def test_rundown_items_follow_their_teasers_after_the_lead_in():
    narration_seconds = len(OPENING.split()) * 0.5
    specs = _chapter_to_overlay_specs(
        _opening(),
        "Roboto",
        key_facts_enabled=True,
        word_timings=_timings(),
        duration=narration_seconds,
    )

    shifted = _after_lead_in(specs, 2.5)

    (card,) = shifted
    assert [at for _, at in card.items] == [_spoken_at(a) + 2.5 for a in ANCHORS]
    assert card.start == _spoken_at(ANCHORS[0]) + 2.5
    assert card.end <= narration_seconds + 2.5


def test_without_a_lead_in_nothing_moves():
    spec = OverlaySpec(
        text="BUGÜN",
        overlay_type="key_facts",
        fontsize=46,
        fontcolor="white",
        font="Roboto",
        position="center_panel",
        start=10.04,
        end=30.67,
        items=[("A", 10.04), ("B", 15.22)],
    )

    assert _after_lead_in([spec], 0.0) == [spec]


def test_a_moved_overlay_invalidates_the_cached_scene():
    from dataclasses import replace

    from btcedu.core.scene_renderer import _overlay_timing, _overlay_type

    spec = OverlaySpec(
        text="BUGÜN",
        overlay_type="key_facts",
        fontsize=46,
        fontcolor="white",
        font="Roboto",
        position="center_panel",
        start=10.04,
        end=30.67,
        items=[("A", 10.04), ("B", 15.22)],
    )
    moved = _after_lead_in([spec], 2.5)[0]

    assert _overlay_type(spec) == "key_facts"
    assert _overlay_timing(moved) != _overlay_timing(spec)
    assert _overlay_timing(replace(spec, items=[("A", 10.04), ("B", 16.0)])) != _overlay_timing(
        spec
    )
