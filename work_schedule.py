"""Work-shift timetable parsing and calendar helpers.

This module deliberately keeps work shifts separate from school lessons.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo


_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_MAX_EMPLOYEES = 30
_MAX_SHIFTS_PER_EMPLOYEE = 180


def validate_work_schedule(data: object) -> tuple[list[dict], list[str]]:
    """Validate OCR output; never infer or repair missing dates/times."""
    errors: list[str] = []
    if not isinstance(data, dict) or not isinstance(data.get("employees"), list):
        return [], ["Не удалось распознать таблицу сотрудников и смен."]
    for issue in data.get("missing_info", []) if isinstance(data.get("missing_info", []), list) else ["В ответе распознавания некорректный список уточнений."]:
        if str(issue).strip():
            errors.append(str(issue).strip()[:180])
    employees: list[dict] = []
    seen_names: set[str] = set()
    if len(data["employees"]) > _MAX_EMPLOYEES:
        errors.append(f"В таблице больше {_MAX_EMPLOYEES} сотрудников. Отправь фото частями.")
    for raw_employee in data["employees"][:_MAX_EMPLOYEES]:
        if not isinstance(raw_employee, dict):
            errors.append("Одна из строк сотрудников распознана некорректно.")
            continue
        name = " ".join(str(raw_employee.get("name", "")).split())[:100]
        if not name:
            errors.append("У одной из строк не удалось прочитать имя сотрудника.")
            continue
        name_key = name.casefold()
        if name_key in seen_names:
            errors.append(f"Имя сотрудника «{name}» повторяется — проверь таблицу.")
            continue
        seen_names.add(name_key)
        raw_shifts = raw_employee.get("shifts", [])
        if not isinstance(raw_shifts, list):
            errors.append(f"Не удалось прочитать смены сотрудника «{name}».")
            continue
        shifts: list[dict] = []
        starts_seen: dict[tuple[str, str], str] = {}
        if len(raw_shifts) > _MAX_SHIFTS_PER_EMPLOYEE:
            errors.append(f"У сотрудника «{name}» слишком много смен в одной таблице. Отправь фото частями.")
        for raw_shift in raw_shifts[:_MAX_SHIFTS_PER_EMPLOYEE]:
            if not isinstance(raw_shift, dict):
                continue
            raw_date = str(raw_shift.get("date", "")).strip()
            start = str(raw_shift.get("start", "")).strip()
            end = str(raw_shift.get("end", "")).strip()
            try:
                shift_date = date.fromisoformat(raw_date)
            except (TypeError, ValueError):
                errors.append(f"Не удалось точно прочитать дату смены сотрудника «{name}».")
                continue
            if not _TIME_RE.fullmatch(start) or not _TIME_RE.fullmatch(end):
                errors.append(f"Не удалось точно прочитать время смены {shift_date:%d.%m.%Y} ({name}).")
                continue
            if start == end:
                errors.append(f"Начало и конец смены совпадают: {shift_date:%d.%m.%Y} ({name}).")
                continue
            shift_key = (shift_date.isoformat(), start)
            if shift_key in starts_seen and starts_seen[shift_key] != end:
                errors.append(f"Конфликт времени смены: {shift_date:%d.%m.%Y} {start} ({name}).")
                continue
            starts_seen[shift_key] = end
            shifts.append({"date": shift_date.isoformat(), "start": start, "end": end})
        if shifts:
            # Stable ordering and duplicate removal.
            unique = {(s["date"], s["start"], s["end"]): s for s in shifts}
            employees.append({"name": name, "shifts": sorted(unique.values(), key=lambda s: (s["date"], s["start"]))})
    if not employees and not errors:
        errors.append("В таблице не найдено ни одной смены.")
    return employees, errors


def build_work_ics_events(shifts: list[dict], timezone_name: str | None, stamp: datetime) -> list[str]:
    """Build VEVENT lines for validated shifts, including overnight end times."""
    try:
        tz = ZoneInfo(timezone_name) if timezone_name else None
    except (TypeError, ValueError):
        tz = None
    stamp = stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    stamp_text = stamp.strftime("%Y%m%dT%H%M%SZ")
    sequence = max(0, int(stamp.timestamp() * 1_000_000))
    lines: list[str] = []
    for shift in shifts:
        day = date.fromisoformat(shift["shift_date"])
        start_time = time.fromisoformat(shift["start_time"])
        end_time = time.fromisoformat(shift["end_time"])
        start_dt = datetime.combine(day, start_time)
        end_day = day + timedelta(days=1) if end_time <= start_time else day
        end_dt = datetime.combine(end_day, end_time)
        if tz:
            start_dt = start_dt.replace(tzinfo=tz).astimezone(timezone.utc)
            end_dt = end_dt.replace(tzinfo=tz).astimezone(timezone.utc)
            start_text = start_dt.strftime("%Y%m%dT%H%M%SZ")
            end_text = end_dt.strftime("%Y%m%dT%H%M%SZ")
        else:
            start_text = start_dt.strftime("%Y%m%dT%H%M%S")
            end_text = end_dt.strftime("%Y%m%dT%H%M%S")
        employee = str(shift["employee_name"])
        uid_source = f'{day.isoformat()}|{employee.casefold()}|{start_time.strftime("%H%M")}'
        import hashlib
        uid = hashlib.sha256(uid_source.encode("utf-8")).hexdigest()[:24]
        # Escaping follows RFC 5545 text-value rules.
        summary = "Работа · " + employee.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
        description = employee.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
        lines.extend([
            "BEGIN:VEVENT",
            f"UID:work-{uid}@helpingrasp",
            f"DTSTAMP:{stamp_text}",
            f"LAST-MODIFIED:{stamp_text}",
            f"SEQUENCE:{sequence}",
            f"DTSTART:{start_text}",
            f"DTEND:{end_text}",
            f"SUMMARY:{summary}",
            f"DESCRIPTION:{description}",
            "END:VEVENT",
        ])
    return lines
