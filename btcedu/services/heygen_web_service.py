"""HeyGen presenter clips ordered through the HeyGen web app (AI Studio).

Same contract as ``HeyGenService``; only the billable order goes through a
browser so it is paid from the web plan's credits instead of the API wallet.
Status and download still use the read-only v3 API, which costs nothing.

The order clones a *template video* the operator prepared once in AI Studio
(avatar, engine, 16:9, background) via "Neue Überarbeitung in AI Studio",
swaps in the episode's ElevenLabs audio and submits it. The clone's draft id is
the id of the resulting video.
"""

from __future__ import annotations

import fcntl
import logging
import os
import re
from contextlib import contextmanager
from pathlib import Path

from btcedu.services.anchor_service import AnchorAPIError, HeyGenService
from btcedu.services.youtube_studio_service import _desktop_user_agent

logger = logging.getLogger(__name__)

APP = "https://app.heygen.com"
_DRAFT_ID = re.compile(r"/create-v4/([0-9a-f]{32})")
_ENGINE_LABELS = {
    "avatar_iii": "Avatar III",
    "avatar_iv": "Avatar IV",
    "avatar_v": "Avatar V",
    "avatar_6_pro": "Pro",
    "avatar_6_standard": "Standard",
    "avatar_6_lipsync": "Lippensynchronisation",
}
_FILE_ASSET = "file:"
_ENGINE_LABEL = re.compile(
    r"^\s*(?:Avatar (?:III|IV|V)|Pro|Standard|Lippensynchronisation)\s*$"
)
_FORMAT_LABELS = {"mp4": "MP4", "webm": "WebM (transparenter Hintergrund)"}


def _button(page, name: str):
    # Icon buttons carry their name only in aria-label.
    return page.locator(f'button[aria-label="{name}"], button:has-text("{name}")').first


class HeyGenWebService(HeyGenService):
    """HeyGen avatar clips: ordered in the web app, collected through the API."""

    _VALID_ENGINES: frozenset[str] = frozenset(_ENGINE_LABELS)

    def __init__(
        self,
        *,
        api_key: str,
        output_dir: str,
        template_video_id: str,
        profile_dir: str,
        chromium_path: str = "/usr/bin/chromium",
        engine: str = "avatar_iii",
        avatar_type: str = "digital_twin",
        output_format: str = "mp4",
        resolution: str = "1080p",
        aspect_ratio: str = "16:9",
        cost_per_second_usd: float | None = None,
        request_timeout_seconds: float = 120.0,
        poll_interval_seconds: float = 5.0,
        step_timeout_ms: int = 90_000,
    ):
        if not re.fullmatch(r"[0-9a-f]{32}", template_video_id or ""):
            raise ValueError(
                "HeyGen web ordering needs the 32-character id of a template video "
                f"made in AI Studio, got {template_video_id!r}"
            )
        super().__init__(
            api_key=api_key,
            output_dir=output_dir,
            avatar_id=template_video_id,
            engine=engine,
            avatar_type=avatar_type,
            output_format=output_format,
            resolution=resolution,
            aspect_ratio=aspect_ratio,
            cost_per_second_usd=cost_per_second_usd,
            request_timeout_seconds=request_timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )
        self.template_video_id = template_video_id
        self.profile_dir = Path(profile_dir).expanduser()
        self.chromium_path = chromium_path
        self.step_timeout_ms = step_timeout_ms

    # -- HeyGenService hooks --------------------------------------------------

    def _upload_audio(self, audio_path: str) -> str:
        # The web app takes the file itself in the order step; nothing to upload yet.
        path = Path(audio_path).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Presenter audio not found: {path}")
        return _FILE_ASSET + str(path)

    def _create_video(self, audio_asset_id: str, title: str, idempotency_key: str = "") -> str:
        if not audio_asset_id.startswith(_FILE_ASSET):
            raise ValueError(f"Not a local audio asset: {audio_asset_id!r}")
        audio = Path(audio_asset_id[len(_FILE_ASSET) :])
        with self._profile_lock():
            return self._order_in_studio(audio, title[:100] or audio.stem)

    # -- Browser --------------------------------------------------------------

    @contextmanager
    def _profile_lock(self):
        # Chromium refuses a second instance on one profile, and the coordinator may
        # order several clips at once.
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.profile_dir, 0o700)
        with open(self.profile_dir.parent / f".{self.profile_dir.name}.lock", "w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _launch(self, playwright):
        return playwright.chromium.launch_persistent_context(
            str(self.profile_dir),
            executable_path=self.chromium_path,
            headless=True,
            # The AI Studio editor needs WebGL; the Pi has no display, so software GL.
            args=[
                "--password-store=basic",
                "--disable-blink-features=AutomationControlled",
                "--use-angle=swiftshader",
                "--enable-unsafe-swiftshader",
            ],
            user_agent=_desktop_user_agent(self.chromium_path),
            viewport={"width": 1440, "height": 1000},
            locale="de-DE",
        )

    def _refuse(self, page, step: str, exc: BaseException | None = None) -> AnchorAPIError:
        """A failure before "Absenden": nothing was ordered, so nothing was billed."""
        self._save_debug(page, step)
        if "auth.heygen.com" in page.url or "/login" in page.url:
            return AnchorAPIError(
                "HeyGen web",
                401,
                "web session signed out; run `btcedu heygen-web-login` on the Pi",
            )
        reason = type(exc).__name__ if exc else "unexpected state"
        return AnchorAPIError("HeyGen web", 422, f"{step} failed before ordering ({reason})")

    def _save_debug(self, page, step: str) -> None:
        # The web app changes without notice; keep what the page looked like.
        from datetime import datetime

        folder = self.profile_dir.parent / "debug"
        stem = folder / f"{datetime.now():%Y%m%d-%H%M%S}-{step.replace(' ', '-')}"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            stem.with_suffix(".txt").write_text(
                f"{page.url}\n\n{page.evaluate('() => document.body.innerText')}"
            )
            page.screenshot(path=str(stem.with_suffix(".png")), timeout=15_000)
        except Exception:  # noqa: BLE001 - diagnostics must not hide the real error
            logger.warning("HeyGen web: could not save debug capture for %s", step)
        else:
            logger.warning("HeyGen web: %s failed, capture in %s.*", step, stem)

    def _order_in_studio(self, audio: Path, title: str) -> str:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright

        timeout = self.step_timeout_ms
        with sync_playwright() as playwright:
            context = self._launch(playwright)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.set_default_timeout(timeout)
                # This promotion can appear late and block any editor action.
                # Decline it without changing the configured template's engine.
                keep_models = page.get_by_role(
                    "button", name="Aktuelle Modelle beibehalten", exact=True
                )
                page.add_locator_handler(keep_models, lambda locator: locator.click())
                step = "open template"
                try:
                    page.goto(
                        f"{APP}/videos/{self.template_video_id}", wait_until="domcontentloaded"
                    )
                    page.get_by_text("Neue Überarbeitung in AI Studio").first.click(force=True)
                    page.wait_for_url(_DRAFT_ID)
                    draft_id = _DRAFT_ID.search(page.url).group(1)

                    step = "check template"
                    engine = _ENGINE_LABELS.get(self.engine, "")
                    avatar_panel = page.get_by_text("Avatar & Stimme").first
                    shown = page.locator("button:visible").filter(has_text=_ENGINE_LABEL).last
                    for attempt in range(2):
                        try:
                            avatar_panel.wait_for()
                            shown.wait_for()
                            break
                        except PlaywrightTimeoutError:
                            if attempt or (
                                page.locator("body").inner_text().strip()
                                and not avatar_panel.is_visible()
                            ):
                                raise
                            logger.warning(
                                "HeyGen web: cloned editor controls not ready; "
                                "reloading the same draft"
                            )
                            page.reload(wait_until="domcontentloaded")
                    if not engine or shown.inner_text().strip() != engine:
                        raise RuntimeError(f"template is not set to {engine or self.engine}")

                    step = "replace audio"
                    remove = _button(page, "Audio löschen")
                    remove.wait_for(state="attached")
                    confirm = page.locator('[role=dialog] button:has-text("Bestätigen")').last
                    upload = _button(page, "Audio hochladen")
                    # The editor ignores clicks until it has finished loading; removing
                    # the template's audio asks to discard the rendered preview first.
                    for _ in range(12):
                        if not remove.count():
                            break
                        remove.evaluate("button => button.click()")
                        page.wait_for_timeout(2500)
                        if confirm.count() and confirm.is_visible():
                            confirm.click()
                            break
                    upload.wait_for(state="attached")
                    upload.evaluate("button => button.click()")

                    step = "upload audio"
                    upload_input = page.locator('input[type=file][accept*="audio/mpeg"]').first
                    upload_input.wait_for(state="attached")
                    upload_input.set_input_files(str(audio))
                    page.locator('[role=dialog] button:has-text("Add audio")').last.click()
                    page.locator(f'text="{audio.name}"').first.wait_for()

                    step = "fill order"
                    page.locator('button:has-text("Erstellen")').first.click()
                    dialog = page.locator("[role=dialog]:visible").last
                    dialog.locator("input:visible").first.fill(title)

                    step = "choose format"
                    wanted = _FORMAT_LABELS[self.output_format]
                    if wanted not in dialog.inner_text():
                        dialog.get_by_text(re.compile(r"^(MP4|WebM.*)$")).first.click()
                        page.locator("[role=option]:visible", has_text=wanted).first.click()
                    if wanted not in dialog.inner_text():
                        raise RuntimeError(f"export format is not {wanted}")
                    submit = dialog.locator('button:has-text("Absenden")')
                    submit.wait_for()
                except Exception as exc:
                    raise self._refuse(page, step, exc) from exc

                # From here on HeyGen may have accepted the order; any failure is left
                # ambiguous for the ledger rather than reported as a clean refusal.
                submit.click()
                page.wait_for_url(re.compile(r"/projects"))
                logger.info("HeyGen web: ordered %s as %s (%s)", audio.name, draft_id, title)
                return draft_id
            finally:
                context.close()

    def check_session(self) -> str:
        """Return the remaining web credits; raise if the profile is signed out."""
        from playwright.sync_api import sync_playwright

        with self._profile_lock(), sync_playwright() as playwright:
            context = self._launch(playwright)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(f"{APP}/projects", wait_until="domcontentloaded")
                menu = page.locator("button[aria-label=Kontomenü]")
                try:
                    menu.wait_for(timeout=self.step_timeout_ms)
                except Exception as exc:
                    raise self._refuse(page, "open projects", exc) from exc
                for _ in range(10):
                    menu.evaluate("button => button.click()")
                    page.wait_for_timeout(2500)
                    popover = page.locator("[data-radix-popper-content-wrapper]").first
                    text = popover.inner_text() if popover.count() else ""
                    page.keyboard.press("Escape")
                    match = re.search(r"([\d.,]+)\s*übrig", text)
                    if match:
                        return match.group(1)
                    page.wait_for_timeout(3000)
                raise AnchorAPIError("HeyGen web", 422, "credit balance not shown")
            finally:
                context.close()
