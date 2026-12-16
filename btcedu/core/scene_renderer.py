"""Cutting a news chapter into scenes, without touching a single sample of audio.

The pieces this module joins already exist. ``scene_plan.json`` says who speaks
when, the anchor manifest says which avatar clip was bought for which scene, the
image and video manifests say which picture belongs to the story, and TTS has
already produced both the per-speaker parts and the finished chapter MP3. What
was missing was the renderer's ability to cut *inside* a chapter along those
lines instead of showing one still for the whole thing.

The timing contract
-------------------

There is exactly one authority for how long a chapter is: the chapter MP3 that
TTS produced. Every scene duration is a share of that number, so the shares
always add up to it. Concretely:

1. A scene's weight is the measured length of its own ``speaker_parts`` when TTS
   recorded them, and its planned duration otherwise.
2. The weights are scaled onto the chapter's measured audio duration.
3. Any rounding difference lands on the **last** scene of the chapter, and only
   there. That keeps the sum exact and the arithmetic deterministic.
4. The pauses between speakers are already inside the chapter MP3. They are
   therefore never inserted again -- the picture cuts, the sound runs on.

The pictures are rendered **silent**, one file per scene, joined in plan order,
and only then does the untouched chapter MP3 become the single audio track, in
exactly the way :func:`btcedu.core.renderer._render_beat_chapter` has always
done it. Doing it this way is what makes the audio guarantees cheap to keep:
an intermediate cannot leak a HeyGen voice into the master if the intermediate
has no sound at all, and the final track cannot drift from the approved
narration if it is copied rather than rebuilt.

The last shot gets a few frames of headroom so that laying the audio over the
joined picture can never clip the final word.
"""

import hashlib
import json
import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path

from btcedu.config import Settings
from btcedu.core import key_facts
from btcedu.core.anchor_fallback import PRESENTATION_AVATAR, PRESENTATION_VOICE_OVER
from btcedu.core.avatar_integrity import require_intact
from btcedu.core.scene_planner import (
    CAMERA_ANCHOR_CLOSE,
    ROLE_ANCHOR,
    SCENE_PLAN_FILENAME,
    TEMPLATE_ANCHOR,
    TEMPLATE_ANCHOR_RETURN,
    TEMPLATE_CLOSING,
    TEMPLATE_OPENING,
    TEMPLATE_WEATHER,
    VISUAL_MODE_STUDIO,
    Scene,
    scene_audio_parts,
    scenes_from_plan,
)
from btcedu.core.studio_manifest import (
    ALPHA_MODE_OPAQUE,
    ALPHA_MODE_WEBM,
    ASSET_KIND_IMAGE,
    StudioManifest,
    StudioManifestError,
    load_studio_manifest,
    studio_content_hash,
    studio_readiness_problems,
)
from btcedu.core.studio_media import (
    DisplayMediaUnavailableError,
    ResolvedMedia,
    classify_media,
    composite_content_hash,
    media_digest,
    resolve_scene_media,
)

logger = logging.getLogger(__name__)

# Bumped whenever the way a scene is cut or composited changes, so an upgrade
# invalidates the cached scene segments rather than mixing two renderer
# generations inside one episode.
SCENE_RENDERER_VERSION = "1.2.0"

# Matches the headroom the beat path uses. The audio is laid over the joined
# picture, so the picture must never be the shorter of the two.
SCENE_TAIL_HEADROOM_SECONDS = 0.15

# The visual segment of a scene is silent by design; this is the tolerance the
# final chapter is checked against.
DURATION_TOLERANCE_SECONDS = 0.35

# A cut to the close camera is only made on a real pause and never so close to
# either end of the shot that one of the two halves flashes by.
CUTAWAY_MIN_HALF_SECONDS = 5.0

_STUDIO_TEMPLATES = (
    TEMPLATE_OPENING,
    TEMPLATE_ANCHOR,
    TEMPLATE_ANCHOR_RETURN,
    TEMPLATE_WEATHER,
    TEMPLATE_CLOSING,
)

# Which studio plate each template stands in front of. Opening and closing use
# the wide intro plate when the studio package ships one; everything else is the
# ordinary presenter background.
_TEMPLATE_BACKGROUND = {
    TEMPLATE_OPENING: "intro_asset",
    TEMPLATE_CLOSING: "loop_asset",
    TEMPLATE_WEATHER: "loop_asset",
}


class SceneRenderError(RuntimeError):
    """A scene cannot be rendered from what is on disk. Always fail closed."""


@dataclass
class SceneRenderEntry:
    """One rendered scene, as recorded in the render manifest."""

    scene_id: str
    chapter_id: str
    order: int
    speaker_role: str
    template_id: str
    visual_mode: str
    avatar_look_id: str
    avatar_clip: str
    display_media: str
    display_media_hash: str
    studio_version: str
    studio_content_hash: str
    segment_path: str
    start_seconds_in_chapter: float
    start_seconds_in_episode: float
    duration_seconds: float
    audio_source: str
    audio_parts: list[str]
    compositing_mode: str
    content_hash: str
    size_bytes: int
    reused: bool = False
    used_perspective: bool = False
    used_fallback_media: bool = False


@dataclass
class SceneRenderContext:
    """Everything the renderer needs to cut by scene, resolved once."""

    base_dir: Path
    plan: dict
    scenes: list[Scene]
    plan_hash: str
    presenter_look_id: str
    anchor_clips: dict = field(default_factory=dict)
    anchor_look_id: str = ""
    anchor_schema_version: str = ""
    studio: StudioManifest | None = None
    studio_hash: str = ""
    studio_problems: list = field(default_factory=list)
    manifests: dict = field(default_factory=dict)
    #: ``avatar`` or ``voice_over_override``. Not a renderer preference: it is
    #: read from the operator's recorded decision and only ever reported.
    presentation_mode: str = PRESENTATION_AVATAR
    #: ``{"required": bool, "text": str}`` from the anchor manifest: the AI
    #: notice every presenter shot carries.
    ai_disclosure: dict = field(default_factory=dict)

    def scenes_for(self, chapter_id: str) -> list[Scene]:
        selected = [s for s in self.scenes if s.chapter_id == chapter_id]
        selected.sort(key=lambda s: (s.order, s.beat_index))
        return selected


def scene_plan_file(base_dir: Path) -> Path:
    return Path(base_dir) / SCENE_PLAN_FILENAME


#: Half the presenter's body width in clip pixels (1080p HeyGen clip, measured
#: 242-276 on the front and side looks), with a margin for gestures.
PRESENTER_HALF_WIDTH = 300


def presenter_left_edge(studio: StudioManifest, template_id: str) -> float:
    """Where the presenter's body starts, in output pixels, at its widest framing.

    A camera crop magnifies the studio around its centre, and a push-in keeps
    magnifying until the end of the shot, so the end of the push is used.
    """
    placement = studio.presenter
    left = placement.anchor_x - PRESENTER_HALF_WIDTH * placement.scale
    camera = studio.cameras.get(template_id)
    if camera is None:
        return left
    crop = camera.crop
    centre = crop.x + crop.width / 2
    zoom = studio.width / crop.width * (1 + camera.push)
    return studio.width / 2 + (left - centre) * zoom


def studio_directory(settings: Settings, episode) -> str:
    """Where the profile keeps its studio package, or ``""``.

    Read through the anchor configuration so that a profile without a studio --
    the Bitcoin podcast, or any D-ID setup -- resolves to nothing and never
    causes a studio to be looked for.
    """
    try:
        from btcedu.core.anchor_config import load_profile_anchor_config, parse_studio

        profile_name = getattr(episode, "content_profile", "") or "bitcoin_podcast"
        raw = load_profile_anchor_config(profile_name, settings)
        return parse_studio(raw.get("studio")).asset_dir
    except Exception as exc:  # noqa: BLE001 - a missing profile is not a studio
        logger.debug("No studio configured: %s", exc)
        return ""


def load_scene_context(
    base_dir: Path,
    settings: Settings,
    episode,
    *,
    manifests: dict | None = None,
    session=None,
) -> SceneRenderContext | None:
    """Assemble the scene context, or ``None`` when this episode has no plan.

    Returning ``None`` is the backward-compatible answer: every episode
    rendered before the scene planner existed, every D-ID episode and every
    Bitcoin-podcast episode takes that branch and the renderer behaves exactly
    as it always has.
    """
    base_dir = Path(base_dir)
    plan_path = scene_plan_file(base_dir)
    if not plan_path.exists():
        return None

    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        scenes = scenes_from_plan(plan)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        logger.warning("Scene plan %s is unreadable, falling back to chapters: %s", plan_path, exc)
        return None
    if not scenes:
        return None

    anchor_manifest: dict = {}
    anchor_path = base_dir / "anchor" / "manifest.json"
    if anchor_path.exists():
        try:
            anchor_manifest = json.loads(anchor_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            logger.warning("Anchor manifest %s is unreadable", anchor_path)

    mode = _presentation_mode(session, episode)

    if mode == PRESENTATION_VOICE_OVER:
        # The presenter is not in this bulletin, so her clips are neither
        # measured nor carried: a corrupt clip must not block the very render
        # that was chosen because the clips were unusable.
        clips: dict = {}
    else:
        # Last check before the bytes become a broadcast. The review looked at
        # specific footage; between that signature and this encode the files sat
        # on a disk that other processes can write to, so they are measured once
        # more here — for the local render and, since the runner calls the same
        # function, for the remote one as well.
        require_intact(anchor_manifest, base_dir=base_dir, context="scene render")

        clips = {
            str(entry.get("scene_id")): entry
            for entry in anchor_manifest.get("scenes", [])
            if entry.get("scene_id")
        }

    studio, studio_hash, problems = _load_studio(settings, episode)

    return SceneRenderContext(
        base_dir=base_dir,
        plan=plan,
        scenes=scenes,
        plan_hash=str(plan.get("content_hash") or ""),
        presenter_look_id=str(plan.get("presenter_look_id") or ""),
        anchor_clips=clips,
        anchor_look_id=str(anchor_manifest.get("avatar_look_id") or ""),
        anchor_schema_version=str(anchor_manifest.get("schema_version") or ""),
        ai_disclosure=dict(anchor_manifest.get("ai_disclosure") or {}),
        studio=studio,
        studio_hash=studio_hash,
        studio_problems=problems,
        manifests=manifests or {},
        presentation_mode=mode,
    )


def _presentation_mode(session, episode) -> str:
    """How this episode is presented, according to the operator's record.

    The session is optional because the renderer is also driven by tooling that
    holds no ORM session; without one the answer is the normal avatar path,
    which is the fail-closed direction — an override is an exception that has to
    be found, never assumed.
    """
    from sqlalchemy.orm import object_session

    from btcedu.core.anchor_fallback import presentation_mode

    session = session or object_session(episode) if episode is not None else session
    episode_id = str(getattr(episode, "episode_id", "") or "")
    if session is None or not episode_id:
        return PRESENTATION_AVATAR
    try:
        return presentation_mode(session, episode_id)
    except Exception as exc:  # noqa: BLE001 - an unreadable record is not an override
        logger.warning("Could not read the presentation mode of %s: %s", episode_id, exc)
        return PRESENTATION_AVATAR


def _load_studio(settings: Settings, episode) -> tuple[StudioManifest | None, str, list]:
    asset_dir = studio_directory(settings, episode)
    if not asset_dir:
        return None, "", []
    manifest_path = Path(asset_dir) / "manifest.json"
    if not manifest_path.exists():
        return None, "", [f"Studio manifest not found: {manifest_path}"]
    try:
        manifest = load_studio_manifest(manifest_path)
    except StudioManifestError as exc:
        return None, "", [f"Studio manifest is invalid: {exc}"]
    return manifest, studio_content_hash(manifest), list(studio_readiness_problems(manifest))


def scene_durations(
    scenes: list[Scene],
    parts: list[dict],
    total_duration: float,
) -> list[float]:
    """Share the chapter's measured audio duration across its scenes.

    The weights come from the per-speaker parts TTS measured, because those are
    the only numbers that describe the real recording. The planned durations are
    the fallback for an episode whose TTS manifest predates speaker parts.
    """
    if not scenes:
        return []
    weights: list[float] = []
    for scene in scenes:
        measured = 0.0
        for index in scene.segment_indices or []:
            if 0 <= int(index) < len(parts):
                measured += float(parts[int(index)].get("duration_seconds") or 0.0)
        if measured > 0:
            weights.append(measured)
        else:
            weights.append(max(float(scene.expected_duration_seconds or 0.0), 0.1))

    total_weight = sum(weights)
    if total_weight <= 0:
        share = total_duration / len(scenes)
        return [round(share, 3)] * len(scenes)

    durations = [round(total_duration * w / total_weight, 3) for w in weights]
    # The rounding difference is settled once, on the last scene, so the shares
    # add up to the chapter exactly and do so the same way on every machine.
    durations[-1] = round(total_duration - sum(durations[:-1]), 3)
    return durations


def template_background(manifest: StudioManifest, template_id: str) -> str | None:
    """Absolute path of the plate this template stands in front of, or None."""
    attribute = _TEMPLATE_BACKGROUND.get(template_id)
    if not attribute:
        return None
    asset = getattr(manifest, attribute, None)
    if asset is None:
        return None
    return str(manifest.asset_path(asset))


def is_studio_scene(scene: Scene) -> bool:
    return scene.visual_mode == VISUAL_MODE_STUDIO and scene.template_id in _STUDIO_TEMPLATES


def shows_presenter(ctx: SceneRenderContext, scene: Scene) -> bool:
    """Is this shot the presenter in her studio, or a full-frame medium?

    One place decides it. Under a voice-over override every scene — including
    the presenter's — is cut like a reporter scene: the same narration over the
    editorial medium that was already assigned to it.
    """
    return ctx.presentation_mode != PRESENTATION_VOICE_OVER and is_studio_scene(scene)


def resolve_avatar_clip(ctx: SceneRenderContext, scene: Scene) -> tuple[Path, str]:
    """The already-bought clip for a scene, or a fail-closed error.

    Rendering must never be a reason to contact HeyGen. If the clip is not on
    disk the honest answer is to stop, not to order one, because a render is
    allowed to cost nothing.
    """
    entry = ctx.anchor_clips.get(scene.scene_id)
    if not entry:
        raise SceneRenderError(
            f"Scene {scene.scene_id} needs an avatar clip but the anchor manifest has "
            "no entry for it. Run the anchorgen stage; the renderer never orders one."
        )
    status = str(entry.get("status") or "")
    if status in {"failed", "reserved", "reconcile_required", ""}:
        raise SceneRenderError(
            f"Scene {scene.scene_id} has an avatar job in state {status!r}, which is not a "
            "finished clip. Resolve it before rendering."
        )
    look_id = str(entry.get("avatar_look_id") or "")
    expected = ctx.presenter_look_id or ctx.anchor_look_id
    if expected and look_id and look_id != expected:
        raise SceneRenderError(
            f"Scene {scene.scene_id} was generated with look {look_id!r} but this episode is "
            f"assigned look {expected!r}. One outfit per episode -- refusing to mix them."
        )
    relative = str(entry.get("video_path") or "")
    if not relative:
        raise SceneRenderError(f"Scene {scene.scene_id} has no avatar clip path")
    clip = (ctx.base_dir / relative).resolve()
    if not clip.is_relative_to(ctx.base_dir.resolve()):
        raise SceneRenderError(f"Avatar clip escapes the episode directory: {relative}")
    if not clip.exists():
        raise SceneRenderError(f"Avatar clip for scene {scene.scene_id} is missing: {relative}")
    return clip, look_id or expected


def chapter_lead_in(ctx: SceneRenderContext | None, chapter_id: str) -> float:
    """Silence this chapter starts with while the opening camera moves in."""
    from btcedu.core.scene_planner import opening_lead_in

    if ctx is None or ctx.studio is None:
        return 0.0
    scenes = ctx.scenes_for(chapter_id)
    if not scenes or not shows_presenter(ctx, scenes[0]):
        return 0.0
    return opening_lead_in(ctx.studio, scenes[0].template_id)


def ai_notice_text(ctx: SceneRenderContext) -> str:
    """The AI notice a presenter shot carries, or a fail-closed error."""
    text = str(ctx.ai_disclosure.get("text") or "").strip()
    if not text and ctx.ai_disclosure.get("required"):
        raise SceneRenderError(
            "The presenter is AI-generated and the profile requires an on-screen notice, "
            "but the release record has no ai_disclosure_text"
        )
    return text


def require_studio(ctx: SceneRenderContext) -> StudioManifest:
    if ctx.studio is None:
        raise SceneRenderError(
            "This episode has studio scenes but no usable studio manifest: "
            + "; ".join(str(p) for p in ctx.studio_problems or ["none configured"])
        )
    if ctx.studio_problems:
        raise SceneRenderError(
            "The studio package is not ready: " + "; ".join(str(p) for p in ctx.studio_problems)
        )
    return ctx.studio


def scene_content_hash(
    ctx: SceneRenderContext,
    scene: Scene,
    *,
    avatar_clip_hash: str,
    display_media_hash: str,
    audio_hash: str,
    duration: float,
    overlay_fingerprint: dict,
    camera_cut: float = 0.0,
) -> str:
    """Fingerprint of one rendered scene.

    Deliberately routed through :func:`composite_content_hash` so the studio,
    the topic medium, the avatar clip, the narration and the overlays each sit
    in their own slot. That separation is what lets a repainted studio
    invalidate the picture without ever looking like a reason to buy a clip.
    """
    return composite_content_hash(
        studio_hash=ctx.studio_hash,
        scene_id=scene.scene_id,
        scene_plan_hash=ctx.plan_hash,
        display_media_hash=display_media_hash,
        avatar_clip_hash=avatar_clip_hash,
        avatar_look_id=ctx.presenter_look_id,
        audio_hash=audio_hash,
        compositing_params={
            "template_id": scene.template_id,
            "visual_mode": scene.visual_mode,
            "speaker_role": scene.speaker_role,
            "duration": round(float(duration), 3),
            "fit_mode": scene.display_fit_mode,
            "focus_point": scene.focus_point,
            "overlays": overlay_fingerprint,
            "presentation_mode": ctx.presentation_mode,
            "camera_cut": round(float(camera_cut), 3),
        },
        renderer_version=SCENE_RENDERER_VERSION,
    )


def scene_hash_inputs(ctx: SceneRenderContext | None) -> dict | None:
    """The scene-level part of the render content hash.

    Returned as its own block so an episode without a plan produces ``None``
    and therefore exactly the hash it produced before this module existed --
    which is what keeps every already-rendered episode from re-rendering.
    """
    if ctx is None:
        return None
    return {
        "renderer_version": SCENE_RENDERER_VERSION,
        "scene_plan_hash": ctx.plan_hash,
        "presenter_look_id": ctx.presenter_look_id,
        "anchor_look_id": ctx.anchor_look_id,
        "anchor_schema_version": ctx.anchor_schema_version,
        "studio_content_hash": ctx.studio_hash,
        "studio_version": ctx.studio.studio_version if ctx.studio else "",
        "presentation_mode": ctx.presentation_mode,
        **(
            {"ai_disclosure_text": ctx.ai_disclosure.get("text")}
            if ctx.ai_disclosure.get("text")
            else {}
        ),
        "clips": sorted(
            (
                str(entry.get("scene_id")),
                str(entry.get("content_hash") or ""),
                str(entry.get("video_path") or ""),
                str(entry.get("avatar_look_id") or ""),
            )
            for entry in ctx.anchor_clips.values()
        ),
        "scenes": [
            {
                "scene_id": s.scene_id,
                "chapter_id": s.chapter_id,
                "order": s.order,
                "role": s.speaker_role,
                "template_id": s.template_id,
                "visual_mode": s.visual_mode,
                "background_asset": s.background_asset,
                "text_hash": s.text_hash,
                "audio_file": s.audio_file,
            }
            for s in ctx.scenes
        ],
    }


def _file_digest(path: Path) -> str:
    return media_digest(path)


def _overlay_type(spec) -> str:
    raw = getattr(spec, "overlay_type", "") or getattr(spec, "type", "")
    return str(getattr(raw, "value", raw))


def _overlay_timing(spec) -> dict:
    """What decides when an overlay shows; part of the scene hash."""
    return {
        "position": getattr(spec, "position", ""),
        "start": round(float(getattr(spec, "start", 0.0) or 0.0), 3),
        "end": round(float(getattr(spec, "end", 0.0) or 0.0), 3),
        "items": [[str(text), round(float(at), 3)] for text, at in getattr(spec, "items", [])],
    }


def render_scene_chapter(
    *,
    ctx: SceneRenderContext,
    chapter,
    scenes: list[Scene],
    parts: list[dict],
    audio_path,
    output_path,
    duration: float,
    overlays,
    fade_in_duration: float,
    fade_out_duration: float,
    settings: Settings,
    font: str,
    enhancement_kwargs,
    episode_offset_seconds: float = 0.0,
    lead_in_seconds: float = 0.0,
    dissolve_seconds: float = 0.0,
    previous_segment=None,
    cutaway_min_seconds: float = 0.0,
) -> tuple[object, list[SceneRenderEntry]]:
    """Render one chapter scene by scene, then lay the original audio over it.

    Mirrors the beat path deliberately: silent shots, one concat, one
    ``replace_audio_track``. The only new thing is what a shot may contain --
    a presenter composited into the studio instead of only a still.
    """
    from btcedu.services.ffmpeg_service import (
        concatenate_segments,
        create_segment,
        create_video_segment,
        extract_last_frame,
        generate_silent_audio,
        join_with_dissolves,
        prepend_silence,
        probe_media,
        replace_audio_track,
    )

    output_path = Path(output_path)
    scenes_dir = output_path.parent / "scenes"
    scenes_dir.mkdir(parents=True, exist_ok=True)

    # ``duration`` already includes the lead-in; the narration itself is shorter.
    durations = scene_durations(scenes, parts, duration - lead_in_seconds)
    durations[0] = round(durations[0] + lead_in_seconds, 3)
    durations[-1] = round(durations[-1] + SCENE_TAIL_HEADROOM_SECONDS, 3)

    # The previous chapter's last picture dissolves into this one instead of
    # the chapter fading up from black: the presenter hands over, nothing ends.
    lead_frame: Path | None = None
    if dissolve_seconds > 0 and previous_segment and Path(previous_segment).exists():
        lead_frame = scenes_dir / f"{chapter.chapter_id}_lead.png"
        try:
            extract_last_frame(str(previous_segment), str(lead_frame))
            fade_in_duration = 0.0
        except RuntimeError as exc:
            logger.warning("No dissolve into %s: %s", chapter.chapter_id, exc)
            lead_frame = None

    audio_hash = _file_digest(Path(audio_path))
    notice = ""
    if any(shows_presenter(ctx, scene) for scene in scenes):
        notice = ai_notice_text(ctx)
    overlay_fingerprint = {
        "ai_notice": notice,
        "count": len(overlays or []),
        "fade_in": round(float(fade_in_duration), 3),
        "fade_out": round(float(fade_out_duration), 3),
        "specs": [
            {
                "type": _overlay_type(spec),
                "text": getattr(spec, "text", ""),
                **_overlay_timing(spec),
            }
            for spec in (overlays or [])
        ],
    }

    shot_paths: list[str] = []
    entries: list[SceneRenderEntry] = []
    cursor = 0.0

    for index, (scene, shot_duration) in enumerate(zip(scenes, durations, strict=True)):
        shot_path = scenes_dir / f"{chapter.chapter_id}_{scene.scene_id}.mp4"
        # The lower third belongs to the story, so it is drawn once, on the
        # chapter's first shot. A speaker change is a cut, not a new caption.
        shot_overlays = key_facts.shot_overlays(overlays, index, cursor, cursor + shot_duration)
        fade_in = fade_in_duration if index == 0 else 0.0
        fade_out = fade_out_duration if index == len(scenes) - 1 else 0.0

        media = _resolve_display_media(ctx, scene)
        display_media_hash = _file_digest(media.path) if media else ""

        avatar_clip: Path | None = None
        avatar_window = (0.0, 0.0)
        look_id = ""
        avatar_clip_hash = ""
        studio: StudioManifest | None = None
        if shows_presenter(ctx, scene):
            studio = require_studio(ctx)
            avatar_clip, look_id = resolve_avatar_clip(ctx, scene)
            clip_entry = ctx.anchor_clips.get(scene.scene_id) or {}
            avatar_clip_hash = str(clip_entry.get("content_hash") or "") or _file_digest(
                avatar_clip
            )
            avatar_window = (
                float(clip_entry.get("clip_offset_seconds") or 0.0),
                float(clip_entry.get("clip_duration_seconds") or 0.0),
            )
            if avatar_window[1] > 0:
                # Scenes of one batch clip share its hash; the window tells them apart.
                avatar_clip_hash += f"@{avatar_window[0]:.3f}+{avatar_window[1]:.3f}"

        camera_cut = 0.0
        if (
            studio is not None
            and avatar_clip is not None
            and cutaway_min_seconds > 0
            and scene.template_id == TEMPLATE_ANCHOR
            and CAMERA_ANCHOR_CLOSE in studio.cameras
        ):
            camera_cut = pick_camera_cut(
                str(audio_path),
                cursor - lead_in_seconds,
                shot_duration,
                cutaway_min_seconds,
                lead=max(lead_in_seconds - cursor, 0.0),
            )

        content_hash = scene_content_hash(
            ctx,
            scene,
            avatar_clip_hash=avatar_clip_hash,
            display_media_hash=display_media_hash,
            audio_hash=audio_hash,
            duration=shot_duration,
            overlay_fingerprint=overlay_fingerprint,
            camera_cut=camera_cut,
        )

        reused = _reuse_shot(shot_path, content_hash, probe_media)
        used_perspective = False
        used_fallback = bool(media and media.is_fallback)

        if not reused:
            silent_audio = scenes_dir / f"{chapter.chapter_id}_{scene.scene_id}.m4a"
            generate_silent_audio(str(silent_audio), duration=shot_duration)
            if studio is not None and avatar_clip is not None:
                edges = [presenter_left_edge(studio, scene.template_id)]
                if camera_cut:
                    edges.append(presenter_left_edge(studio, CAMERA_ANCHOR_CLOSE))
                shot_overlays = key_facts.beside_presenter(shot_overlays, min(edges))
            if studio is not None and avatar_clip is not None and notice:
                shot_overlays = [*shot_overlays, _ai_notice_overlay(notice, font, shot_duration)]
            if studio is not None:
                used_perspective = _render_studio_shot(
                    ctx=ctx,
                    studio=studio,
                    scene=scene,
                    avatar_clip=avatar_clip,
                    avatar_window=avatar_window,
                    camera_cut=camera_cut,
                    media=media,
                    silent_audio=silent_audio,
                    shot_path=shot_path,
                    shot_duration=shot_duration,
                    overlays=shot_overlays,
                    fade_in=fade_in,
                    fade_out=fade_out,
                    settings=settings,
                    font=font,
                    enhancement_kwargs=enhancement_kwargs,
                    chapter=chapter,
                    index=index,
                    create_segment=create_segment,
                    create_video_segment=create_video_segment,
                )
            else:
                _render_fullscreen_shot(
                    media=media,
                    silent_audio=silent_audio,
                    shot_path=shot_path,
                    shot_duration=shot_duration,
                    overlays=shot_overlays,
                    fade_in=fade_in,
                    fade_out=fade_out,
                    settings=settings,
                    font=font,
                    enhancement_kwargs=enhancement_kwargs,
                    chapter=chapter,
                    index=index,
                    create_segment=create_segment,
                    create_video_segment=create_video_segment,
                )
            _write_shot_marker(shot_path, content_hash)

        shot_paths.append(str(shot_path))
        entries.append(
            SceneRenderEntry(
                scene_id=scene.scene_id,
                chapter_id=scene.chapter_id,
                order=scene.order,
                speaker_role=scene.speaker_role,
                template_id=scene.template_id,
                visual_mode=scene.visual_mode,
                avatar_look_id=look_id,
                avatar_clip=_relative(ctx.base_dir, avatar_clip),
                display_media=_relative(ctx.base_dir, media.path if media else None),
                display_media_hash=display_media_hash,
                studio_version=studio.studio_version if studio else "",
                studio_content_hash=ctx.studio_hash if studio else "",
                segment_path=_relative(ctx.base_dir, shot_path),
                start_seconds_in_chapter=round(cursor, 3),
                start_seconds_in_episode=round(episode_offset_seconds + cursor, 3),
                duration_seconds=shot_duration,
                # Named, not embedded: the picture is silent and the chapter's
                # own MP3 becomes the one and only track further down.
                audio_source=_relative(ctx.base_dir, Path(audio_path)),
                audio_parts=scene_audio_parts(scene, parts),
                compositing_mode=(studio.alpha_mode if studio else "fullscreen_media"),
                content_hash=content_hash,
                size_bytes=shot_path.stat().st_size if shot_path.exists() else 0,
                reused=reused,
                used_perspective=used_perspective,
                used_fallback_media=used_fallback,
            )
        )
        cursor += shot_duration
        logger.info(
            "  scene %d/%d of %s: %s %s, %.2fs%s",
            index + 1,
            len(scenes),
            chapter.chapter_id,
            scene.speaker_role,
            scene.template_id,
            shot_duration,
            " (reused)" if reused else "",
        )

    silent_chapter = scenes_dir / f"{chapter.chapter_id}_silent.mp4"
    dissolve_before = [False] + [
        dissolve_seconds > 0 and shows_presenter(ctx, a) != shows_presenter(ctx, b)
        for a, b in zip(scenes, scenes[1:])
    ]
    if lead_frame is not None or any(dissolve_before):
        join_with_dissolves(
            list(zip(shot_paths, durations)),
            dissolve_before,
            str(silent_chapter),
            dissolve_seconds=dissolve_seconds,
            fps=settings.render_fps,
            crf=settings.render_crf,
            preset=settings.render_preset,
            lead_frame=str(lead_frame) if lead_frame is not None else None,
            timeout_seconds=settings.render_timeout_segment,
        )
    else:
        concatenate_segments(shot_paths, str(silent_chapter))
    narration = Path(audio_path)
    if lead_in_seconds > 0:
        narration = scenes_dir / f"{chapter.chapter_id}_lead_in.wav"
        prepend_silence(str(audio_path), str(narration), lead_in_seconds)
    result = replace_audio_track(
        video_path=str(silent_chapter),
        audio_path=str(narration),
        output_path=str(output_path),
        audio_bitrate=settings.render_audio_bitrate,
        timeout_seconds=settings.render_timeout_segment,
    )
    _verify_chapter_output(output_path, duration, probe_media)
    return result, entries


def pick_camera_cut(
    audio_path: str,
    audio_start: float,
    shot_duration: float,
    min_seconds: float,
    *,
    lead: float = 0.0,
) -> float:
    """Seconds into a long presenter shot to cut to the close camera, or 0.

    The cut lands on the speech pause nearest the middle, so the picture changes
    between sentences the way a director would cut, never mid-word.
    """
    from btcedu.services.ffmpeg_service import detect_pauses

    if shot_duration < max(min_seconds, 2 * CUTAWAY_MIN_HALF_SECONDS):
        return 0.0
    speech = shot_duration - lead
    pauses = [lead + p for p in detect_pauses(audio_path, max(audio_start, 0.0), speech)]
    usable = [
        p
        for p in pauses
        if CUTAWAY_MIN_HALF_SECONDS <= p <= shot_duration - CUTAWAY_MIN_HALF_SECONDS
    ]
    if not usable:
        return 0.0
    middle = shot_duration / 2
    return round(min(usable, key=lambda p: abs(p - middle)), 3)


def _ai_notice_overlay(text: str, font: str, duration: float):
    from btcedu.services.ffmpeg_service import OverlaySpec

    return OverlaySpec(
        text=text,
        overlay_type="ai_notice",
        fontsize=28,
        fontcolor="white",
        font=font,
        position="top_left_label",
        start=0.0,
        end=round(duration, 3),
        boxcolor="black@0.45",
        boxborderw=8,
    )


def _relative(base_dir: Path, path: Path | None) -> str:
    if path is None:
        return ""
    candidate = Path(path)
    try:
        return str(candidate.resolve().relative_to(Path(base_dir).resolve()))
    except ValueError:
        return str(candidate)


def _resolve_display_media(ctx: SceneRenderContext, scene: Scene):
    """The editorial medium for a scene, or ``None`` when there cannot be one."""
    if (
        ctx.studio is None
        and scene.speaker_role == ROLE_ANCHOR
        and ctx.presentation_mode != PRESENTATION_VOICE_OVER
    ):
        return None
    opening = ctx.studio.opening_display_media if ctx.studio is not None else None
    if (
        opening is not None
        and scene.template_id == TEMPLATE_OPENING
        and shows_presenter(ctx, scene)
    ):
        # The title sequence hands over on this exact wall picture.
        return ResolvedMedia(
            path=ctx.studio.asset_path(opening), kind=opening.kind, relative_path=opening.path
        )
    try:
        return resolve_scene_media(
            scene,
            ctx.base_dir,
            ctx.studio,
            manifests=ctx.manifests,
        )
    except (DisplayMediaUnavailableError, AttributeError) as exc:
        raise SceneRenderError(
            f"Scene {scene.scene_id} has no topic medium to show: {exc}"
        ) from exc


def opening_wall_picture(ctx: SceneRenderContext | None) -> tuple | None:
    """The opening shot's wall picture as framed there (``DisplayMedia``) and its still plate."""
    if ctx is None or ctx.studio is None:
        return None
    for scene in ctx.scenes:
        if scene.template_id != TEMPLATE_OPENING or not shows_presenter(ctx, scene):
            continue
        try:
            media = _resolve_display_media(ctx, scene)
        except SceneRenderError:
            return None
        plate = template_background(ctx.studio, scene.template_id) or str(
            ctx.studio.asset_path(ctx.studio.background)
        )
        try:
            still = classify_media(plate) == ASSET_KIND_IMAGE
        except DisplayMediaUnavailableError:
            still = False
        if media is None or media.kind != ASSET_KIND_IMAGE or not still:
            return None
        return media.for_monitor(ctx.studio, scene.display_fit_mode), Path(plate)
    return None


def _marker_path(shot_path: Path) -> Path:
    return shot_path.with_suffix(".hash")


def _write_shot_marker(shot_path: Path, content_hash: str) -> None:
    _marker_path(shot_path).write_text(content_hash, encoding="utf-8")


def _reuse_shot(shot_path: Path, content_hash: str, probe) -> bool:
    """Is the shot on disk the shot these inputs describe, and is it playable?

    Both halves matter. The hash decides whether the inputs still agree; the
    probe decides whether the file survived the last interruption. A shot that
    fails either is re-rendered on its own, without disturbing its neighbours.
    """
    marker = _marker_path(shot_path)
    if not shot_path.exists() or not marker.exists():
        return False
    try:
        if marker.read_text(encoding="utf-8").strip() != content_hash:
            return False
    except OSError:
        return False
    if shot_path.stat().st_size == 0:
        return False
    try:
        probe(str(shot_path))
    except Exception:  # noqa: BLE001 - a broken shot is simply re-rendered
        logger.warning("Scene shot %s is unreadable, re-rendering it", shot_path.name)
        shot_path.unlink(missing_ok=True)
        return False
    return True


def _render_studio_shot(
    *,
    ctx: SceneRenderContext,
    studio: StudioManifest,
    scene: Scene,
    avatar_clip: Path | None,
    media,
    silent_audio: Path,
    shot_path: Path,
    shot_duration: float,
    overlays,
    fade_in: float,
    fade_out: float,
    settings: Settings,
    font: str,
    enhancement_kwargs,
    chapter,
    index: int,
    create_segment,
    create_video_segment,
    avatar_window: tuple[float, float] = (0.0, 0.0),
    camera_cut: float = 0.0,
) -> bool:
    """Composite the presenter into the studio, then apply chapter overlays.

    Two passes on purpose. The compositor owns the studio and knows nothing
    about lower thirds; the existing segment builders own the overlays, the
    ticker and the fades and know nothing about alpha. Keeping them apart is
    what stops this from becoming a second render pipeline.
    """
    from btcedu.services.studio_compositor import (
        StudioCompositeError,
        StudioCompositeRequest,
        composite_studio_scene,
    )

    raw_path = shot_path.with_name(f"{shot_path.stem}_studio.mp4")
    request = StudioCompositeRequest(
        manifest=studio,
        audio_path=str(silent_audio),
        output_path=str(raw_path),
        scene_id=scene.scene_id,
        avatar_clip=str(avatar_clip) if avatar_clip else None,
        display_media=media.for_monitor(studio, scene.display_fit_mode) if media else None,
        background_override=template_background(studio, scene.template_id),
        duration_seconds=shot_duration,
        template_id=scene.template_id,
        avatar_offset_seconds=avatar_window[0],
        avatar_duration_seconds=avatar_window[1],
        camera_cut_seconds=camera_cut,
        cut_camera_id=CAMERA_ANCHOR_CLOSE if camera_cut else "",
    )
    try:
        composite = composite_studio_scene(
            request,
            dry_run=settings.dry_run,
            timeout_seconds=settings.render_timeout_segment,
        )
    except StudioCompositeError as exc:
        raise SceneRenderError(f"Scene {scene.scene_id} could not be composited: {exc}") from exc

    if studio.alpha_mode == ALPHA_MODE_OPAQUE:
        logger.info("Scene %s used the opaque studio fallback", scene.scene_id)
    elif studio.alpha_mode == ALPHA_MODE_WEBM:
        logger.debug("Scene %s composited from an alpha clip", scene.scene_id)

    create_video_segment(
        video_path=str(raw_path),
        audio_path=str(silent_audio),
        output_path=str(shot_path),
        duration=shot_duration,
        overlays=overlays,
        resolution=settings.render_resolution,
        fps=settings.render_fps,
        crf=settings.render_crf,
        preset=settings.render_preset,
        audio_bitrate=settings.render_audio_bitrate,
        font=font,
        fade_in_duration=fade_in,
        fade_out_duration=fade_out,
        timeout_seconds=settings.render_timeout_segment,
        dry_run=settings.dry_run,
        **enhancement_kwargs("video", chapter.order - 1 + index),
    )
    del create_segment
    return bool(composite.used_perspective)


def _render_fullscreen_shot(
    *,
    media,
    silent_audio: Path,
    shot_path: Path,
    shot_duration: float,
    overlays,
    fade_in: float,
    fade_out: float,
    settings: Settings,
    font: str,
    enhancement_kwargs,
    chapter,
    index: int,
    create_segment,
    create_video_segment,
) -> None:
    """A reporter block: the story's own picture, full frame, no studio."""
    if media is None:
        raise SceneRenderError("A full-frame scene needs a topic medium")
    common = {
        "audio_path": str(silent_audio),
        "output_path": str(shot_path),
        "duration": shot_duration,
        "overlays": overlays,
        "resolution": settings.render_resolution,
        "fps": settings.render_fps,
        "crf": settings.render_crf,
        "preset": settings.render_preset,
        "audio_bitrate": settings.render_audio_bitrate,
        "font": font,
        "fade_in_duration": fade_in,
        "fade_out_duration": fade_out,
        "timeout_seconds": settings.render_timeout_segment,
        "dry_run": settings.dry_run,
    }
    if media.kind == "video":
        create_video_segment(
            video_path=str(media.path),
            **common,
            **enhancement_kwargs("video", chapter.order - 1 + index),
        )
    else:
        create_segment(
            image_path=str(media.path),
            **common,
            **enhancement_kwargs("photo", chapter.order - 1 + index),
        )


def _verify_chapter_output(output_path: Path, expected_duration: float, probe) -> None:
    """ffprobe has the last word on duration and on the number of audio tracks."""
    if not output_path.exists() or output_path.stat().st_size == 0:
        raise SceneRenderError(f"Chapter render produced nothing usable: {output_path}")
    try:
        info = probe(str(output_path))
    except Exception as exc:  # noqa: BLE001 - an unreadable chapter is fatal
        raise SceneRenderError(f"Chapter render is unreadable: {output_path}: {exc}") from exc

    actual = float(getattr(info, "duration_seconds", 0.0) or 0.0)
    if actual > 0 and abs(actual - expected_duration) > DURATION_TOLERANCE_SECONDS:
        raise SceneRenderError(
            f"Chapter {output_path.name} is {actual:.2f}s but its narration is "
            f"{expected_duration:.2f}s. Refusing a render that would cut the audio."
        )
    if getattr(info, "codec_audio", "aac") is None:
        raise SceneRenderError(f"Chapter {output_path.name} has no audio track")


def scene_manifest_block(ctx: SceneRenderContext, entries: list[SceneRenderEntry]) -> dict:
    """The scene section of the render manifest.

    Added alongside the existing keys rather than in place of them, so a reader
    that only knows ``segments`` and ``timeline`` keeps working unchanged.
    """
    return {
        "scene_plan_hash": ctx.plan_hash,
        "presenter_look_id": ctx.presenter_look_id,
        "studio_version": ctx.studio.studio_version if ctx.studio else "",
        "studio_content_hash": ctx.studio_hash,
        "scene_renderer_version": SCENE_RENDERER_VERSION,
        "presentation_mode": ctx.presentation_mode,
        "scenes": [asdict(entry) for entry in entries],
    }


def digest_of(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()
