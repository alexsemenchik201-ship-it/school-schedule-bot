from datetime import datetime, timezone

from work_schedule import build_work_ics_events, validate_work_schedule


def test_validate_multiple_employees_and_empty_cells():
    employees, errors = validate_work_schedule({
        "employees": [
            {"name": "Саша", "shifts": [{"date": "2026-12-11", "start": "11:00", "end": "23:00"}]},
            {"name": "Маша", "shifts": []},
        ],
        "missing_info": [],
    })
    assert errors == []
    assert [item["name"] for item in employees] == ["Саша"]
    assert employees[0]["shifts"][0]["date"] == "2026-12-11"


def test_rejects_uncertain_or_invalid_shift_data():
    employees, errors = validate_work_schedule({
        "employees": [{"name": "Саша", "shifts": [
            {"date": "2026-12-11", "start": "11:00", "end": "11:00"},
            {"date": "2026-12-12", "start": "25:00", "end": "08:00"},
        ]}],
        "missing_info": ["Не удалось прочитать одну из ячеек."],
    })
    assert employees == []
    assert len(errors) == 3


def test_overnight_shift_ends_on_following_calendar_day():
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
    assert "DTSTART:20261211T200000Z" in lines
    assert "DTEND:20261212T080000Z" in lines
    assert "SUMMARY:Работа" in lines
    assert any(line.startswith("DESCRIPTION:Саша") for line in lines)
