"""YouTube downloads require the installed EJS solver and an enabled JS runtime."""

from unittest.mock import Mock, patch

import pytest

from btcedu.services.download_service import download_audio, download_video
from btcedu.services.errors import PipelineError


@pytest.mark.parametrize(
    ("download", "filename"),
    [(download_audio, "audio.m4a"), (download_video, "video.mp4")],
)
def test_download_enables_node_for_youtube_challenges(download, filename, tmp_path):
    media = tmp_path / filename
    media.write_bytes(b"media")
    with (
        patch("btcedu.services.download_service._find_ytdlp", return_value="/bin/yt-dlp"),
        patch(
            "btcedu.services.download_service.subprocess.run",
            return_value=Mock(returncode=0),
        ) as run,
    ):
        assert download("https://www.youtube.com/watch?v=5wng0FyLCAQ", str(tmp_path)) == str(media)

    cmd = run.call_args.args[0]
    assert cmd[cmd.index("--js-runtimes") + 1] == "node"
    assert cmd[-1] == "https://www.youtube.com/watch?v=5wng0FyLCAQ"


@pytest.mark.parametrize(
    ("download", "exception"),
    [(download_audio, PipelineError), (download_video, RuntimeError)],
)
def test_download_still_reports_forbidden_media(download, exception, tmp_path):
    error = "ERROR: unable to download video data: HTTP Error 403: Forbidden"
    with (
        patch("btcedu.services.download_service._find_ytdlp", return_value="/bin/yt-dlp"),
        patch(
            "btcedu.services.download_service.subprocess.run",
            return_value=Mock(returncode=1, stderr=error),
        ) as run,
        pytest.raises(exception, match="HTTP Error 403: Forbidden"),
    ):
        download("https://www.youtube.com/watch?v=5wng0FyLCAQ", str(tmp_path))

    assert run.call_count == 1
