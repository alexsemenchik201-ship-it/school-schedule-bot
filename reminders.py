from datetime import date, datetime, time, timedelta


def due_reminders(schedule_date: str, lessons: list[dict], now_local: datetime, reminder_minutes: int, window_seconds: int = 90) -> list[dict]:
    """Return lessons whose reminder time falls inside the current local delivery window."""
    if not isinstance(lessons, list):
        return []
    try:
        day = date.fromisoformat(schedule_date)
    except (TypeError, ValueError):
        return []
    if day.weekday() >= 5:
        return []
    if not isinstance(reminder_minutes, int) or reminder_minutes not in {5, 10, 15, 30}:
        return []
    local_now = now_local.replace(tzinfo=None)
    due = []
    for lesson in lessons:
        if not isinstance(lesson, dict):
            continue
        try:
            start = datetime.combine(day, time.fromisoformat(str(lesson.get('start', ''))))
        except (TypeError, ValueError):
            continue
        reminder_at = start - timedelta(minutes=reminder_minutes)
        elapsed = (local_now - reminder_at).total_seconds()
        if 0 <= elapsed < window_seconds:
            due.append(lesson)
    return due
