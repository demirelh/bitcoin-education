# ALMANYA24 Studio Assets

This directory holds one *version* of the ALMANYA24 studio: the wall the
presenter stands in front of, the monitor that carries the evening's topic
media, the desk in front of her, and the geometry that says where all of it is.

`manifest.json` here tells the pipeline that the studio exists, and its files
are part of every tagesschau render fingerprint — even with the presenter
switched off. Changing it (or adding/removing it) therefore asks every rendered
but unpublished episode for a re-render before it can be uploaded.

The studio is an LED wall studio built from one generated studio photo
(`src/studio_photo.jpg`) by `src/build_studio.py`. The builder writes the
medium-shot plate and wall layer, the cut-out `plate/world.webp` for the opening
camera move, and `manifest.json` with every asset's `sha256`. It passes the
readiness check and has been active since the presenter pilot (2026-12-05).

## Making the studio real

1. Produce the assets listed in `manifest.example.json` at 1920×1080.
2. Copy the example to `manifest.json`.
3. Replace every `"placeholder": true` with the real value (or drop the flag).
4. Set `studio_version` and `asset_version` to something that is not `0.0.0-…`.
   Bump `studio_version` whenever the geometry changes and `asset_version`
   whenever only the artwork changes — the first invalidates compositing for
   every episode, the second only for episodes that get re-rendered.
5. Record each asset's `sha256`. The digest is what makes "the wall artwork was
   swapped" visible to the idempotency check.
6. Run the readiness check; it prints every remaining problem at once.

Until step 6 passes, `require_studio_ready()` raises and no studio render can
start. That is the intended behaviour.

## Fields

| Field | Meaning |
|---|---|
| `schema_version` | Manifest format. This build understands `1` only. |
| `studio_version` / `asset_version` | Feed the compositing hash; see above. |
| `width`, `height`, `fps` | The frame every scene is composited into. |
| `alpha_mode` | `alpha_webm` (transparent presenter over the plate) or `opaque_mp4` (the provider already baked in a studio). |
| `background` | The studio plate. Image or video. |
| `intro_asset` | Optional swing-in shot used by the opening template. |
| `loop_asset` | Optional moving plate for scenes that should not be a freeze frame. |
| `display_zone` | The monitor: `rect`, `fit_mode`, `focus_point`, optional four `corners` for a perspective fit, `presenter_free`. |
| `presenter` | `anchor_x`/`anchor_y` is the point the avatar clip's **bottom centre** is placed on, plus `scale`. |
| `shadow_layer` | Optional contact shadow drawn under the presenter. |
| `foreground_layer` | Optional desk or foreground drawn over the presenter. |
| `occlusion_mask` | Required in `opaque_mp4` mode when the display zone is *not* presenter-free. |
| `opening_display_media` | Optional fixed wall picture for the opening shot, for a title sequence that ends on a wall it cannot change. ALMANYA24 leaves it unset: its title sequence shows the day's picture on the wall (`intro_wall_*` in the profile, `btcedu/core/intro_wall.py`). |
| `fallback_display_media` | Shown when a scene has no topic medium. Without it the studio is not ready. |
| `logo_zone` | Where the channel logo sits. |
| `safe_areas` | `lower_third`, `ticker`, `subtitle`. The display zone may not overlap any of them. |
| `cameras` | Optional virtual cameras keyed by scene template: a `crop` of the frame, a slow `push`, `display` false for an empty wall, `background_blur` (0–8) to soften the studio behind the presenter. `pull` (0–0.5) opens the shot that much closer around `pull_focus` and eases back over `pull_seconds`; it cannot be combined with `push`. |
| `moves` | Optional camera moves keyed by scene template (see below). |
| `provenance` | Free-form record of where the assets came from and what the rights situation is. |

## The opening camera move

`moves.studio_opening_wide` flies from the wide studio onto the medium shot
while the presenter waits, then holds the medium shot for the rest of the scene.
All rectangles are pixels of `world`, the whole studio with the wall cut out
(alpha); `end` is where the manifest frame sits in it and `wall` is the area the
topic picture fills behind the cut-out. `seconds` is the length of the move,
`parallax` how much faster the presenter grows than the wall (she stands in
front of it), `focus_blur` the background softness reached on arrival.
`lead_in` is the silence before her first word: `anchorgen` puts it in front of
the opening clip's audio sent to HeyGen (she stands and waits), the renderer in
front of the chapter audio, and the chapter, its captions and the YouTube
chapter marks start that much later. `travel: false` keeps that lead-in but
skips the flight: the scene opens on the plain medium shot, because the title
sequence already ends with its own camera move into the studio.

ALMANYA24's `cameras.studio_opening_wide` opens 25 % closer on the presenter's
head and shoulders and eases back to the medium shot over 1.6 s. The title
sequence (the stored one and every rebuild) pushes into that same framing in
its last seconds and the renderer dissolves it into the opening's first frame,
so the presenter's pose (her hands are out of frame there) never jumps at the cut.

The compositor renders this scene frame by frame with Pillow (sub-pixel
camera, eased) and encodes it with the narration as the only audio. An ffmpeg
graph of per-frame perspective filters needs minutes and gigabytes on the Pi.
A scene whose wall medium is a video keeps the plain medium shot.

## Rules the loader enforces

- Asset paths are relative and must resolve **inside this directory**. Absolute
  paths, `..` and symlinks pointing outside are refused.
- The display zone must lie inside the frame and must not overlap the lower
  third, the ticker or the subtitle band.
- In `opaque_mp4` mode the display zone must be `presenter_free`, or an
  `occlusion_mask` must be present. The opaque clip *is* the camera, so we do
  not know where the presenter is; drawing a monitor over her is the failure
  this rule exists to prevent.
- `corners`, if given, must be exactly four points in top-left, top-right,
  bottom-right, bottom-left order and inside the frame. They are only used when
  the local ffmpeg has the `perspective` filter; otherwise the monitor is filled
  as a plain rectangle and the result records that it fell back.

## What never happens here

No image or video is generated for the studio. The topic medium in the monitor
is always a file the existing pipeline already produced for that chapter — the
same file the reporter's blocks show full-frame. Compositing rearranges the
programme's media; it never adds to it.
