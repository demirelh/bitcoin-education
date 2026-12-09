"""Upload through YouTube Studio in a browser instead of the Data API.

Stopgap while the API project has no quota. It drives the system Chromium with a
persistent profile in which the operator signed in once (``btcedu
youtube-studio-login``) and implements the same ``upload_video`` contract as
``YouTubeDataAPIService``, so the publisher's safety checks, PublishJob records
and reconciliation apply unchanged.

The operator accepted that automating Studio is outside YouTube's terms
(decision of 2026-11-30); switch ``youtube.upload_method`` back to ``api`` once
the quota is granted. Selectors use Studio's language-independent names and ids.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from pathlib import Path

from btcedu.services.youtube_service import (
    YouTubeAuthError,
    YouTubeUploadError,
    YouTubeUploadIndeterminateError,
    YouTubeUploadRequest,
    YouTubeUploadResponse,
)

logger = logging.getLogger(__name__)

STUDIO = "https://studio.youtube.com"
_VIDEO_ID = re.compile(r"(?:youtu\.be/|/video/)([A-Za-z0-9_-]{11})")
_PERCENT = re.compile(r"\d+\s*%")
_VISIBILITY = {"private": "PRIVATE", "unlisted": "UNLISTED", "public": "PUBLIC"}
_THUMB_TIMEOUT_MS = 10_000
_TRUST_DIALOG = "yt-trust-tiers-wizard-dialog tp-yt-paper-dialog:visible"
_SHARE_DIALOG = "ytcp-video-share-dialog tp-yt-paper-dialog"
_PRECHECK_DIALOG = "ytcp-prechecks-warning-dialog tp-yt-paper-dialog"
_PRECHECK_WAIT_MS = 20_000
_PRECHECK_ATTEMPTS = 45


class _ThumbnailLocked(Exception):
    """Studio asked for phone verification instead of opening the file picker."""


def _desktop_user_agent(chromium_path: str) -> str:
    """The agent this Chromium sends when it runs with a window (Pi builds report CrOS)."""
    import subprocess

    out = subprocess.run([chromium_path, "--version"], capture_output=True, text=True).stdout
    match = re.search(r"(\d+)\.", out)
    major = match.group(1) if match else "149"
    return (
        "Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{major}.0.0.0 Safari/537.36"
    )


class YouTubeStudioService:
    """``YouTubeService`` implementation that uploads through Studio's web UI."""

    def __init__(
        self,
        profile_dir: str | Path,
        *,
        expected_channel_id: str = "",
        chromium_path: str = "/usr/bin/chromium",
        headless: bool = True,
        upload_timeout_s: int = 3600,
    ) -> None:
        self.profile_dir = Path(profile_dir)
        self.expected_channel_id = expected_channel_id
        self.chromium_path = chromium_path
        self.headless = headless
        self.upload_timeout_s = upload_timeout_s

    def _launch(self, playwright):
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.profile_dir.chmod(0o700)
        return playwright.chromium.launch_persistent_context(
            str(self.profile_dir),
            executable_path=self.chromium_path,
            headless=self.headless,
            args=["--password-store=basic", "--disable-blink-features=AutomationControlled"],
            # The sign-in happened in the normal browser; a "HeadlessChrome" agent on the
            # same session invites Google's re-verification.
            user_agent=_desktop_user_agent(self.chromium_path) if self.headless else None,
            viewport={"width": 1400, "height": 1000},
        )

    def _channel_id(self, page) -> str:
        page.goto(STUDIO, wait_until="domcontentloaded", timeout=90_000)
        try:
            page.wait_for_url(re.compile(r"/channel/UC[\w-]+"), timeout=60_000)
        except Exception as exc:
            if "accounts.google.com" in page.url:
                raise YouTubeAuthError(
                    "YouTube Studio session is not signed in or has expired. "
                    "Run `btcedu youtube-studio-login` on the Pi desktop."
                ) from exc
            raise YouTubeUploadError(f"YouTube Studio did not open a channel: {page.url}") from exc
        channel = re.search(r"/channel/(UC[\w-]+)", page.url).group(1)
        if self.expected_channel_id and channel != self.expected_channel_id:
            raise YouTubeAuthError(
                f"Studio is signed in to channel {channel}, expected {self.expected_channel_id}."
            )
        return channel

    def check_session(self) -> str:
        """Return the signed-in channel id, raising YouTubeAuthError if signed out."""
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            context = self._launch(p)
            try:
                return self._channel_id(context.new_page())
            finally:
                context.close()

    def upload_video(
        self,
        req: YouTubeUploadRequest,
        progress_callback: Callable[[int, int], None] | None = None,
        accepted_callback: Callable[[str], None] | None = None,
    ) -> YouTubeUploadResponse:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise YouTubeUploadError("playwright not installed (pip install playwright).") from exc
        if not req.video_path.exists():
            raise YouTubeUploadError(f"Video file not found: {req.video_path}")
        visibility = _VISIBILITY.get(req.privacy_status)
        if visibility is None:
            raise YouTubeUploadError(f"Unsupported privacy status: {req.privacy_status}")

        with sync_playwright() as p:
            context = self._launch(p)
            page = context.new_page()
            file_sent = False
            thumbnail_set = False
            try:
                channel = self._channel_id(page)
                page.goto(
                    f"{STUDIO}/channel/{channel}/videos/upload?d=ud",
                    wait_until="domcontentloaded",
                    timeout=90_000,
                )
                page.locator("ytcp-uploads-dialog input[type=file]").set_input_files(
                    str(req.video_path), timeout=60_000
                )
                file_sent = True
                video_id = self._fill_details(page, req)
                thumbnail_set = self._set_thumbnail(page, req.thumbnail_path)
                self._add_subtitles(page, req.subtitle_path)
                self._wait_for_upload(page, req, progress_callback)
                self._publish(page, visibility)
            except (YouTubeAuthError, YouTubeUploadError):
                if file_sent:
                    raise YouTubeUploadIndeterminateError(
                        "Studio upload stopped after the file was handed over; check the "
                        "channel's videos before retrying."
                    ) from None
                raise
            except Exception as exc:
                if file_sent:
                    raise YouTubeUploadIndeterminateError(
                        f"Studio upload interrupted after the file was handed over: {exc}"
                    ) from exc
                raise YouTubeUploadError(f"Studio upload failed before sending: {exc}") from exc
            finally:
                context.close()

        if accepted_callback is not None:
            accepted_callback(video_id)
        return YouTubeUploadResponse(
            video_id=video_id,
            video_url=f"https://youtu.be/{video_id}",
            status="uploaded",
            privacy_status=req.privacy_status,
            channel_id=channel,
            thumbnail_set=thumbnail_set if req.thumbnail_path else None,
        )

    def _fill_details(self, page, req: YouTubeUploadRequest) -> str:
        title = page.locator("#title-textarea #textbox").first
        title.wait_for(timeout=120_000)
        for box, text in (
            (title, req.title[:100]),
            (page.locator("#description-textarea #textbox").first, req.description[:5000]),
        ):
            box.click()
            page.keyboard.press("Control+A")
            page.keyboard.press("Delete")
            page.keyboard.insert_text(text)
        page.locator('tp-yt-paper-radio-button[name="VIDEO_MADE_FOR_KIDS_NOT_MFK"]').click()
        page.locator("ytcp-uploads-dialog #toggle-button").first.click()
        altered = "YES" if req.contains_synthetic_media else "NO"
        page.locator(
            f'tp-yt-paper-radio-button[name="VIDEO_HAS_ALTERED_CONTENT_{altered}"]'
        ).click()
        self._choose(page, "#language-input", f'tp-yt-paper-item[test-id="{req.default_language}"]')
        if req.category_id == "25":
            self._choose(
                page, "#category", 'tp-yt-paper-item[test-id="CREATOR_VIDEO_CATEGORY_NEWS"]'
            )
        link = page.locator('ytcp-uploads-dialog a[href*="youtu.be/"]').first
        link.wait_for(timeout=180_000)
        match = _VIDEO_ID.search(link.get_attribute("href") or "")
        if not match:
            raise YouTubeUploadError("Studio did not show a video link")
        return match.group(1)

    @staticmethod
    def _choose(page, dropdown: str, item: str) -> None:
        page.locator(f"ytcp-uploads-dialog {dropdown} ytcp-dropdown-trigger").first.click()
        page.locator(item).first.click()

    def _set_thumbnail(
        self, page, thumbnail_path: Path | None, scope: str = "ytcp-uploads-dialog"
    ) -> bool:
        """Set the custom thumbnail on the details step; False when skipped.

        Channels without a verified phone number get a trust-tier dialog instead of
        the file picker (the button itself looks enabled, and a file put straight
        into ``input#file-loader`` is silently ignored). The video never depends on
        the thumbnail, so every failure is a warning with short timeouts.
        """
        if not thumbnail_path or not Path(thumbnail_path).exists():
            return False
        uploader = page.locator(
            f"{scope} ytcp-thumbnail-uploader, {scope} ytcp-thumbnails-compact-editor-uploader"
        ).first
        trust = page.locator(_TRUST_DIALOG)
        try:
            button = uploader.locator("#select-button, button").first
            with page.expect_file_chooser(timeout=_THUMB_TIMEOUT_MS) as chooser:
                button.click(timeout=_THUMB_TIMEOUT_MS)
                # The verification dialog replaces the picker; stop waiting at once.
                for _ in range(_THUMB_TIMEOUT_MS // 500):
                    if chooser.is_done():
                        break
                    if trust.count():
                        raise _ThumbnailLocked
                    page.wait_for_timeout(500)
            chooser.value.set_files(str(thumbnail_path))
            uploader.locator(".preview:not([hidden]), #preview-button:visible").first.wait_for(
                timeout=20_000
            )
            logger.info("Studio upload: custom thumbnail set")
            return True
        except _ThumbnailLocked:
            logger.warning(
                "Studio upload: custom thumbnail skipped - the channel must verify its "
                "phone number before it may set custom thumbnails"
            )
        except Exception as exc:  # the video itself does not depend on the thumbnail
            logger.warning("Studio upload: custom thumbnail skipped (%s)", exc)
        # Its backdrop would block the wizard; a failed close propagates (indeterminate).
        if trust.count():
            trust.locator("#cancel-button").first.click(timeout=_THUMB_TIMEOUT_MS)
            trust.first.wait_for(state="hidden", timeout=_THUMB_TIMEOUT_MS)
        return False

    def _add_subtitles(self, page, subtitle_path: Path | None) -> None:
        page.locator("ytcp-uploads-dialog #next-button").click()
        if not subtitle_path or not Path(subtitle_path).exists():
            return
        upload_dialog = page.locator("ytve-captions-editor-upload-dialog tp-yt-paper-dialog")
        try:
            page.locator("ytcp-uploads-dialog #subtitles-button").click(timeout=15_000)
            page.locator(
                '#choose-upload-file, ytcp-button:has-text("Datei hochladen"), '
                'ytcp-button:has-text("Upload file")'
            ).first.click(timeout=15_000)
            # The file-type dialog preselects "with timing"; confirming opens the picker.
            with page.expect_file_chooser(timeout=15_000) as chooser:
                upload_dialog.locator('ytcp-button[type="filled"]').click(timeout=15_000)
            chooser.value.set_files(str(subtitle_path))
            page.locator("#publish-button:visible").last.click(timeout=60_000)
            page.locator("#publish-button:visible").last.wait_for(state="hidden", timeout=60_000)
            logger.info("Studio upload: subtitles added")
        except Exception as exc:  # the video itself does not depend on captions
            logger.warning("Studio upload: subtitles skipped (%s)", exc)
            # The nested file-type dialog's backdrop blocks the editor's close button.
            if upload_dialog.is_visible():
                upload_dialog.locator('ytcp-button[type="tonal"]').click(timeout=15_000)
                upload_dialog.wait_for(state="hidden", timeout=15_000)
            # Studio's modal caption editor ignores Escape and keeps its backdrop.
            editor = page.locator("ytve-captions-editor-modal")
            close = editor.locator("#close-button")
            if close.is_visible():
                close.click(timeout=15_000)
            editor.locator(":scope > ytcp-dialog > tp-yt-paper-dialog").wait_for(
                state="hidden", timeout=15_000
            )
            page.locator("ytcp-uploads-dialog #next-button").click(trial=True, timeout=15_000)

    def _wait_for_upload(self, page, req, progress_callback) -> None:
        """Block until the bytes are on YouTube; closing the browser earlier aborts the upload."""
        total = req.video_path.stat().st_size
        deadline = time.monotonic() + self.upload_timeout_s
        label = page.locator("ytcp-uploads-dialog .progress-label").first
        seen_label = False
        quiet_checks = 0
        while time.monotonic() < deadline:
            text = label.inner_text() if label.count() else ""
            seen_label = seen_label or bool(text.strip())
            percent = _PERCENT.search(text)
            if percent:
                quiet_checks = 0
                if progress_callback:
                    done = int(percent.group(0).rstrip("% "))
                    progress_callback(int(total * done / 100), total)
            elif seen_label:
                # Processing labels carry no percentage; require it to hold, not flicker.
                quiet_checks += 1
                if quiet_checks >= 3:
                    break
            page.wait_for_timeout(5_000)
        else:
            raise YouTubeUploadError("Studio upload did not finish in time")
        if progress_callback:
            progress_callback(total, total)

    @staticmethod
    def _publish(page, visibility: str) -> None:
        radio = page.locator(f'tp-yt-paper-radio-button[name="{visibility}"]')
        # The radios exist (hidden) before the visibility step is reached.
        for _ in range(4):
            if radio.count() and radio.is_visible():
                break
            page.locator("ytcp-uploads-dialog #next-button").click()
            page.wait_for_timeout(1_500)
        # Saving without a selected visibility would leave a private draft.
        for _ in range(3):
            radio.click()
            page.wait_for_timeout(500)
            if radio.get_attribute("aria-checked") == "true":
                break
        else:
            raise YouTubeUploadError(f"Studio did not select the {visibility} visibility")
        # Saving while YouTube's pre-checks still run opens a warning. Dismissing it any
        # other way than "OK" left a private draft (03., 07. and 08.12.); "publish anyway"
        # risks a restricted video. So: OK, wait, save again until Studio confirms.
        share = page.locator(_SHARE_DIALOG).first
        precheck = page.locator(_PRECHECK_DIALOG).first
        for _ in range(_PRECHECK_ATTEMPTS):
            page.locator("ytcp-uploads-dialog #done-button").click()
            outcome = None
            for _ in range(30):
                if share.is_visible():
                    outcome = "published"
                    break
                if precheck.is_visible():
                    outcome = "checks_running"
                    break
                page.wait_for_timeout(1_000)
            if outcome == "published":
                break
            if outcome is None:
                raise YouTubeUploadError(
                    "Studio confirmed neither the publication nor running checks"
                )
            page.locator("ytcp-prechecks-warning-dialog #primary-action-button").first.click()
            page.wait_for_timeout(_PRECHECK_WAIT_MS)
        else:
            raise YouTubeUploadError(
                "YouTube's pre-checks did not finish; the video is still a draft"
            )
        for _ in range(2):
            close = page.locator(
                "tp-yt-paper-dialog:visible #close-button, ytcp-dialog:visible #close-button"
            )
            if close.count():
                close.first.click()
            else:
                page.keyboard.press("Escape")
            page.wait_for_timeout(1_000)
