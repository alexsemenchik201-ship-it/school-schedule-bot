import unittest
from datetime import datetime, timezone

from work_schedule import build_work_ics_events, validate_work_schedule


class WorkScheduleTests(unittest.TestCase):
    def test_validate_multiple_employees_and_empty_cells(self):
        employees, errors = validate_work_schedule({
            "employees": [
                {"name": "Саша", "shifts": [{"date": "2026-12-11", "start": "11:00", "end": "23:00"}]},
                {"name": "Маша", "shifts": []},
            ],
            "missing_info": [],
        })
        self.assertEqual(errors, [])
        self.assertEqual([item["name"] for item in employees], ["Саша"])
        self.assertEqual(employees[0]["shifts"][0]["date"], "2026-12-11")

    def test_rejects_uncertain_or_invalid_shift_data(self):
        employees, errors = validate_work_schedule({
            "employees": [{"name": "Саша", "shifts": [
                {"date": "2026-12-11", "start": "11:00", "end": "11:00"},
                {"date": "2026-12-12", "start": "25:00", "end": "08:00"},
            ]}],
            "missing_info": ["Не удалось прочитать одну из ячеек."],
        })
        self.assertEqual(employees, [])
        self.assertEqual(len(errors), 3)

    def test_rejects_employee_overflow_without_silent_truncation(self):
        employees, errors = validate_work_schedule({
            "employees": [{"name": f"Сотрудник {i}", "shifts": [{"date": "2026-12-11", "start": "11:00", "end": "23:00"}]} for i in range(31)],
            "missing_info": [],
        })
        self.assertEqual(len(employees), 30)
        self.assertTrue(any("больше 30 сотрудников" in error for error in errors))

    def test_rejects_conflicting_shifts_with_same_start(self):
        employees, errors = validate_work_schedule({
            "employees": [{"name": "Саша", "shifts": [
                {"date": "2026-12-11", "start": "11:00", "end": "23:00"},
                {"date": "2026-12-11", "start": "11:00", "end": "20:00"},
            ]}],
            "missing_info": [],
        })
        self.assertTrue(any("Конфликт времени смены" in error for error in errors))

    def test_overnight_shift_ends_on_following_calendar_day(self):
        lines = build_work_ics_events(
            [{
                "shift_date": "2026-12-11",
                "employee_name": "Саша",
                "start_time": "20:00",
                "end_time": "08:00",
            }],
            "UTC",
            datetime(2026, 12, 1, tzinfo=timezone.utc),
        )
        self.assertIn("DTSTART:20261211T200000Z", lines)
        self.assertIn("DTEND:20261212T080000Z", lines)
        self.assertIn("SUMMARY:Работа · Саша", lines)
        self.assertTrue(any(line.startswith("DESCRIPTION:Саша") for line in lines))


if __name__ == "__main__":
    unittest.main()
