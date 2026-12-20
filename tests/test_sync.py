from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

from neatsprint_task.api.router import _sync_since


def test_sync_cursor_is_normalised_to_utc() -> None:
    assert _sync_since(None) is None
    naive = datetime(2026, 12, 20, 9, 30)
    assert _sync_since(naive) == naive.replace(tzinfo=UTC)
    colombo = datetime(2026, 12, 20, 15, 0, tzinfo=UTC).astimezone(
        timezone(timedelta(hours=5, minutes=30))
    )
    assert _sync_since(colombo) == datetime(2026, 12, 20, 15, 0, tzinfo=UTC)
    assert _sync_since(datetime.now(UTC) - timedelta(seconds=1)).tzinfo is UTC
