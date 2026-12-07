"""HeyGen web credits: stored reading, daily low-credit alert, dashboard row."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from btcedu.services.credits_service import (
    _query_heygen,
    parse_heygen_credits,
    record_heygen_credits,
    to_dict,
)

NOW = datetime(2026, 12, 7, 12, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    ("shown", "credits"),
    [("933", 933), ("1.234", 1234), ("1,234", 1234), ("12,5", 12), (" 87 ", 87)],
)
def test_the_shown_balance_is_read_as_whole_credits(shown, credits):
    assert parse_heygen_credits(shown) == credits


def test_an_unreadable_balance_is_refused():
    with pytest.raises(ValueError):
        parse_heygen_credits("viele")


def test_a_healthy_reading_is_stored_without_alert(db_session):
    with patch("btcedu.services.notify_service.send_alert") as alert:
        snapshot = record_heygen_credits(db_session, MagicMock(), "933", now=NOW)

    alert.assert_not_called()
    assert snapshot["credits"] == 933
    status = _query_heygen(db_session, now=NOW)
    assert status.status == "ok"
    assert to_dict(status)["credits_remaining"] == 933
    assert status.credit_snapshot_at == NOW.isoformat()


def test_a_low_reading_alerts_once_a_day(db_session):
    with patch("btcedu.services.notify_service.send_alert", return_value=True) as alert:
        record_heygen_credits(db_session, MagicMock(), "140", now=NOW)
        record_heygen_credits(db_session, MagicMock(), "120", now=NOW + timedelta(hours=3))
        record_heygen_credits(db_session, MagicMock(), "100", now=NOW + timedelta(days=1))

    assert alert.call_count == 2
    assert "140 Credits" in alert.call_args_list[0].args[1]
    assert _query_heygen(db_session, now=NOW + timedelta(days=1)).status == "warn"


def test_an_undelivered_alert_is_tried_again(db_session):
    with patch("btcedu.services.notify_service.send_alert", return_value=False) as alert:
        record_heygen_credits(db_session, MagicMock(), "140", now=NOW)
        record_heygen_credits(db_session, MagicMock(), "140", now=NOW + timedelta(hours=1))

    assert alert.call_count == 2


def test_very_few_credits_are_critical(db_session):
    with patch("btcedu.services.notify_service.send_alert", return_value=True):
        record_heygen_credits(db_session, MagicMock(), "40", now=NOW)

    assert _query_heygen(db_session, now=NOW).status == "critical"


def test_a_stale_reading_is_flagged(db_session):
    with patch("btcedu.services.notify_service.send_alert"):
        record_heygen_credits(db_session, MagicMock(), "933", now=NOW)

    status = _query_heygen(db_session, now=NOW + timedelta(days=3))

    assert status.credits_remaining == 933
    assert "veraltet" in status.error


def test_without_a_reading_the_row_says_how_to_get_one(db_session):
    status = _query_heygen(db_session, now=NOW)

    assert status.status == "unknown"
    assert status.credits_remaining is None
    assert "heygen-web-check" in status.note


def test_the_check_command_records_the_reading(db_session):
    from click.testing import CliRunner

    from btcedu.cli import cli

    service = MagicMock()
    service.check_session.return_value = "120"
    with (
        patch("btcedu.cli._heygen_web_service", return_value=service),
        patch("btcedu.services.notify_service.send_alert", return_value=True) as alert,
    ):
        result = CliRunner().invoke(
            cli,
            ["heygen-web-check"],
            obj={"settings": MagicMock(), "session_factory": lambda: db_session},
        )

    assert result.exit_code == 0, result.output
    assert "120 credits left" in result.output
    assert "[WARN]" in result.output
    alert.assert_called_once()
    assert _query_heygen(db_session).credits_remaining == 120
