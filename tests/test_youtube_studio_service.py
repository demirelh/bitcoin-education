from unittest.mock import MagicMock, call

import pytest

from btcedu.services.youtube_studio_service import YouTubeStudioService


@pytest.fixture
def subtitle_page(tmp_path):
    subtitle = tmp_path / "subtitles.tr.srt"
    subtitle.write_text("1\n00:00:00,000 --> 00:00:01,000\nHaberler\n")
    page = MagicMock()
    locators = {}

    def locator(selector):
        if selector not in locators:
            locators[selector] = MagicMock()
            locators[selector].locator.side_effect = lambda child: locator(f"{selector} {child}")
        return locators[selector]

    page.locator.side_effect = locator
    page.locator(
        "ytve-captions-editor-upload-dialog tp-yt-paper-dialog"
    ).is_visible.return_value = False
    return page, subtitle


def test_subtitle_failure_closes_modal_before_continuing(subtitle_page, tmp_path, caplog):
    page, subtitle = subtitle_page
    upload = page.locator(
        '#choose-upload-file, ytcp-button:has-text("Datei hochladen"), '
        'ytcp-button:has-text("Upload file")'
    ).first
    upload.click.side_effect = TimeoutError("subtitle file chooser timed out")
    editor = page.locator("ytve-captions-editor-modal")
    close = editor.locator("#close-button")
    dialog = editor.locator(":scope > ytcp-dialog > tp-yt-paper-dialog")
    next_button = page.locator("ytcp-uploads-dialog #next-button")
    events = MagicMock()
    events.attach_mock(close.click, "close")
    events.attach_mock(dialog.wait_for, "wait")
    events.attach_mock(next_button.click, "next")

    YouTubeStudioService(tmp_path)._add_subtitles(page, subtitle)

    assert events.mock_calls == [
        call.next(),
        call.close(timeout=15_000),
        call.wait(state="hidden", timeout=15_000),
        call.next(trial=True, timeout=15_000),
    ]
    assert "subtitles skipped" in caplog.text
    page.keyboard.press.assert_not_called()


def test_subtitle_cleanup_failure_does_not_continue(subtitle_page, tmp_path):
    page, subtitle = subtitle_page
    page.locator("ytcp-uploads-dialog #subtitles-button").click.side_effect = TimeoutError(
        "subtitle editor did not open"
    )
    page.locator("ytve-captions-editor-modal").locator(
        "#close-button"
    ).click.side_effect = TimeoutError("caption dialog could not close")

    with pytest.raises(TimeoutError, match="caption dialog could not close"):
        YouTubeStudioService(tmp_path)._add_subtitles(page, subtitle)

    page.locator("ytcp-uploads-dialog #next-button").click.assert_called_once_with()


def test_successful_subtitles_do_not_close_editor_again(subtitle_page, tmp_path):
    page, subtitle = subtitle_page

    YouTubeStudioService(tmp_path)._add_subtitles(page, subtitle)

    page.expect_file_chooser.return_value.__enter__.return_value.value.set_files.assert_called_once_with(
        str(subtitle)
    )
    page.locator("#publish-button:visible").last.wait_for.assert_called_once_with(
        state="hidden", timeout=60_000
    )
    page.locator("ytve-captions-editor-upload-dialog tp-yt-paper-dialog").locator(
        'ytcp-button[type="filled"]'
    ).click.assert_called_once_with(timeout=15_000)
    page.locator("#confirm-button:visible").last.click.assert_not_called()
    page.locator("ytve-captions-editor-modal").locator("#close-button").click.assert_not_called()


def test_file_chooser_failure_cancels_nested_dialog_before_editor(subtitle_page, tmp_path):
    page, subtitle = subtitle_page
    page.expect_file_chooser.return_value.__exit__.side_effect = TimeoutError(
        "subtitle file chooser timed out"
    )
    upload_dialog = page.locator("ytve-captions-editor-upload-dialog tp-yt-paper-dialog")
    upload_dialog.is_visible.return_value = True
    editor = page.locator("ytve-captions-editor-modal")
    events = MagicMock()
    events.attach_mock(upload_dialog.locator('ytcp-button[type="tonal"]').click, "cancel")
    events.attach_mock(upload_dialog.wait_for, "wait_upload")
    events.attach_mock(editor.locator("#close-button").click, "close")
    events.attach_mock(
        editor.locator(":scope > ytcp-dialog > tp-yt-paper-dialog").wait_for, "wait_editor"
    )
    events.attach_mock(page.locator("ytcp-uploads-dialog #next-button").click, "next")

    YouTubeStudioService(tmp_path)._add_subtitles(page, subtitle)

    assert events.mock_calls == [
        call.next(),
        call.cancel(timeout=15_000),
        call.wait_upload(state="hidden", timeout=15_000),
        call.close(timeout=15_000),
        call.wait_editor(state="hidden", timeout=15_000),
        call.next(trial=True, timeout=15_000),
    ]
    page.keyboard.press.assert_not_called()


def test_nested_dialog_cleanup_failure_does_not_close_editor(subtitle_page, tmp_path):
    page, subtitle = subtitle_page
    page.expect_file_chooser.return_value.__exit__.side_effect = TimeoutError("no file chooser")
    upload_dialog = page.locator("ytve-captions-editor-upload-dialog tp-yt-paper-dialog")
    upload_dialog.is_visible.return_value = True
    upload_dialog.wait_for.side_effect = TimeoutError("file-type dialog could not close")

    with pytest.raises(TimeoutError, match="file-type dialog could not close"):
        YouTubeStudioService(tmp_path)._add_subtitles(page, subtitle)

    page.locator("ytve-captions-editor-modal").locator("#close-button").click.assert_not_called()
    page.locator("ytcp-uploads-dialog #next-button").click.assert_called_once_with()


@pytest.fixture
def thumbnail_page(tmp_path):
    thumb = tmp_path / "thumbnail.jpg"
    thumb.write_bytes(b"jpg")
    page = MagicMock()
    locators = {}

    def locator(selector):
        if selector not in locators:
            locators[selector] = MagicMock()
            locators[selector].locator.side_effect = lambda child: locator(f"{selector} {child}")
            locators[selector].first = locators[selector]
        return locators[selector]

    page.locator.side_effect = locator
    return page, thumb, locator


def test_thumbnail_skipped_when_channel_needs_phone_verification(thumbnail_page, tmp_path, caplog):
    from btcedu.services.youtube_studio_service import _TRUST_DIALOG

    page, thumb, locator = thumbnail_page
    trust = locator(_TRUST_DIALOG)
    trust.count.return_value = 1
    page.expect_file_chooser.return_value.__enter__.return_value.is_done.return_value = False

    assert YouTubeStudioService(tmp_path)._set_thumbnail(page, thumb) is False

    assert "verify its phone number" in caplog.text
    trust.locator("#cancel-button").click.assert_called_once()
    trust.wait_for.assert_called_once_with(state="hidden", timeout=10_000)
    page.expect_file_chooser.return_value.__enter__.return_value.value.set_files.assert_not_called()


def test_thumbnail_failure_is_only_a_warning(thumbnail_page, tmp_path, caplog):
    page, thumb, locator = thumbnail_page
    page.expect_file_chooser.side_effect = TimeoutError("no picker")
    locator("yt-trust-tiers-wizard-dialog tp-yt-paper-dialog:visible").count.return_value = 0

    assert YouTubeStudioService(tmp_path)._set_thumbnail(page, thumb) is False
    assert "custom thumbnail skipped (no picker)" in caplog.text


def test_thumbnail_set_through_file_picker(thumbnail_page, tmp_path):
    from btcedu.services.youtube_studio_service import _TRUST_DIALOG

    page, thumb, locator = thumbnail_page
    locator(_TRUST_DIALOG).count.return_value = 0

    assert YouTubeStudioService(tmp_path)._set_thumbnail(page, thumb) is True
    chooser = page.expect_file_chooser.return_value.__enter__.return_value
    chooser.value.set_files.assert_called_once_with(str(thumb))


def test_no_thumbnail_requested_touches_nothing(tmp_path):
    page = MagicMock()
    assert YouTubeStudioService(tmp_path)._set_thumbnail(page, None) is False
    assert YouTubeStudioService(tmp_path)._set_thumbnail(page, tmp_path / "missing.jpg") is False
    page.locator.assert_not_called()
