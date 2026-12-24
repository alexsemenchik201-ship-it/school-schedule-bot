import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from reminders import due_reminders


class DueReminderTests(unittest.TestCase):
    def test_selects_only_lessons_inside_reminder_window(self):
        now = datetime(2026, 12, 24, 8, 50, tzinfo=ZoneInfo('Europe/Moscow'))
        lessons = [{'start': '09:00', 'end': '09:40', 'subject': 'Математика'}, {'start': '09:40', 'end': '10:20', 'subject': 'Русский язык'}]
        self.assertEqual(due_reminders('2026-12-24', lessons, now, 10), [lessons[0]])

    def test_does_not_repeat_after_delivery_window(self):
        now = datetime(2026, 12, 24, 8, 52, tzinfo=ZoneInfo('Europe/Moscow'))
        lessons = [{'start': '09:00', 'end': '09:40', 'subject': 'Математика'}]
        self.assertEqual(due_reminders('2026-12-24', lessons, now, 10), [])

    def test_supports_configured_intervals(self):
        now = datetime(2026, 12, 24, 8, 45, tzinfo=ZoneInfo('Europe/Moscow'))
        lessons = [{'start': '09:00', 'end': '09:40', 'subject': 'Математика'}]
        self.assertEqual(due_reminders('2026-12-24', lessons, now, 15), lessons)

    def test_never_sends_weekend_reminders(self):
        now = datetime(2026, 12, 26, 8, 50, tzinfo=ZoneInfo('Europe/Moscow'))
        lessons = [{'start': '09:00', 'end': '09:40', 'subject': 'Субботний урок'}]
        self.assertEqual(due_reminders('2026-12-26', lessons, now, 10), [])

    def test_ignores_invalid_dates_times_and_intervals(self):
        lessons = [{'start': '25:00', 'end': '25:40', 'subject': 'Bad time'}, {'start': '09:00', 'end': '09:40', 'subject': 'Good'}]
        now = datetime(2026, 12, 24, 8, 50, tzinfo=ZoneInfo('Europe/Moscow'))
        self.assertEqual(due_reminders('not-a-date', lessons, now, 10), [])
        self.assertEqual(due_reminders('2026-12-24', lessons, now, 7), [])
        self.assertEqual(due_reminders('2026-12-24', lessons, now, 10), [lessons[1]])


if __name__ == '__main__':
    unittest.main()
