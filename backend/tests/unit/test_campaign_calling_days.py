"""calling_days restricts a campaign whether or not calling hours are set.

``_is_within_calling_hours`` used to return True before looking at the days when
either hour was unset, so a weekdays-only campaign with no hours dialled on
Saturday and Sunday. ``None`` and ``[]`` both mean every day.
"""

from __future__ import annotations

from datetime import UTC, datetime, time
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.campaign_worker import CampaignWorker


def _campaign(**fields: Any) -> Any:
    base: dict[str, Any] = {
        "calling_days": None,
        "calling_hours_start": None,
        "calling_hours_end": None,
        "timezone": "UTC",
    }
    return SimpleNamespace(**{**base, **fields})


def _allowed(campaign: Any) -> bool:
    return CampaignWorker("https://example.test")._is_within_calling_hours(campaign)


TODAY = datetime.now(UTC).weekday()
OTHER_DAYS = [d for d in range(7) if d != TODAY]


def test_no_hours_and_today_not_in_days_does_not_dial() -> None:
    assert _allowed(_campaign(calling_days=OTHER_DAYS)) is False


def test_only_one_hour_set_and_today_not_in_days_does_not_dial() -> None:
    assert _allowed(_campaign(calling_days=OTHER_DAYS, calling_hours_start=time(0, 0))) is False


def test_no_hours_and_today_in_days_dials() -> None:
    assert _allowed(_campaign(calling_days=[TODAY])) is True


@pytest.mark.parametrize("days", [None, []], ids=["null", "empty-list"])
def test_null_and_empty_days_mean_every_day(days: list[int] | None) -> None:
    assert _allowed(_campaign(calling_days=days)) is True


def test_hours_still_checked_on_an_allowed_day() -> None:
    all_day = _campaign(
        calling_days=[TODAY], calling_hours_start=time(0, 0), calling_hours_end=time(23, 59, 59)
    )
    assert _allowed(all_day) is True


def test_hours_and_days_both_apply() -> None:
    wrong_day = _campaign(
        calling_days=OTHER_DAYS, calling_hours_start=time(0, 0), calling_hours_end=time(23, 59, 59)
    )
    assert _allowed(wrong_day) is False
