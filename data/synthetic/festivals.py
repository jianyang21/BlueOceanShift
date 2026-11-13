"""
Festival days that lift UPI sales, hard-coded (no `holidays` dependency; it lacks some regional festivals).
Dates are the main festival day; the day before also gets a smaller lift. Add years as needed.
"""
from datetime import date

FESTIVALS: dict[str, list[date]] = {
    "Pongal": [date(2025, 1, 14), date(2026, 1, 14), date(2027, 1, 14)],
    "Ganesh Chaturthi": [date(2025, 8, 27), date(2026, 9, 14), date(2027, 9, 4)],
    "Diwali": [date(2025, 10, 20), date(2026, 11, 8), date(2027, 10, 29)],
}

FESTIVAL_DAY_MULTIPLIER = 2.0   # the festival itself
EVE_MULTIPLIER = 1.5            # the day before (shopping for it)


def festival_multiplier(day: date) -> float:
    for days in FESTIVALS.values():
        for d in days:
            if day == d:
                return FESTIVAL_DAY_MULTIPLIER
            if (d - day).days == 1:
                return EVE_MULTIPLIER
    return 1.0
