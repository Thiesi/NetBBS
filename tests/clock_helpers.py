"""Dates for tests whose subject depends on today (issue #1635)."""

from __future__ import annotations

import datetime


def birthdate_for_age(years: int) -> datetime.date:
    """The birthdate of somebody who is `years` old on whatever day this runs.
    A fixed one makes a minor who comes of age and fails the suite."""
    return datetime.date(datetime.date.today().year - years, 1, 1)
