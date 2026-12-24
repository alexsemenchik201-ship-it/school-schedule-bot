"""Regression tests for the pure timetable and iCalendar functions.

Run with: python -m unittest discover -s tests -v

The functions are compiled from main.py's AST so importing the live bot,
requiring Telegram credentials, or opening its production database is avoided.
"""
import ast
import re
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from work_schedule import build_work_ics_events
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "main.py"


def load_pure_functions():
    source = SOURCE.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(SOURCE))
    wanted = {"parse_week_schedule", "expand_weekday_template", "normalize_ai_schedule_text_result", "schedule_text_has_explicit_date", "looks_like_ai_schedule_text", "ics_escape", "fold_ics_line", "create_ics", "_sqlite_snapshot_metrics", "device_calendar_instructions", "schedule_validation_errors"}
    nodes = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in wanted
    ]
    found = {node.name for node in nodes}
    if found != wanted:
        raise RuntimeError(f"Could not find expected functions: {wanted - found}")
    namespace = {
        "re": re,
        "date": date,
        "datetime": datetime,
        "time": time,
        "timedelta": timedelta,
        "timezone": timezone,
        "sqlite3": sqlite3,
        "Path": Path,
        "ZoneInfo": ZoneInfo,
        "build_work_ics_events": build_work_ics_events,
        "ZoneInfo": ZoneInfo,
    }
    module = ast.Module(body=nodes, type_ignores=[])
    exec(compile(module, str(SOURCE), "exec"), namespace)
    return namespace


FUNCTIONS = load_pure_functions()
parse_week_schedule = FUNCTIONS["parse_week_schedule"]
expand_weekday_template = FUNCTIONS["expand_weekday_template"]
normalize_ai_schedule_text_result = FUNCTIONS["normalize_ai_schedule_text_result"]
schedule_text_has_explicit_date = FUNCTIONS["schedule_text_has_explicit_date"]
looks_like_ai_schedule_text = FUNCTIONS["looks_like_ai_schedule_text"]
ics_escape = FUNCTIONS["ics_escape"]
fold_ics_line = FUNCTIONS["fold_ics_line"]
create_ics = FUNCTIONS["create_ics"]
sqlite_snapshot_metrics = FUNCTIONS["_sqlite_snapshot_metrics"]
device_calendar_instructions = FUNCTIONS["device_calendar_instructions"]
schedule_validation_errors = FUNCTIONS["schedule_validation_errors"]




class AiTextScheduleNormalizationTests(unittest.TestCase):


    def test_ai_route_detects_inline_weekday_abbreviations(self):
        self.assertTrue(looks_like_ai_schedule_text(
            "Пн: 08:00 математика; Вт: 09:00 история"
        ))

    def test_ai_route_detects_dated_multiday_text_without_day_headers(self):
        self.assertTrue(looks_like_ai_schedule_text(
            "28.12–31.12\\n08:00 математика\\n09:00 русский"
        ))

    def test_ai_route_ignores_ordinary_chat(self):
        self.assertFalse(looks_like_ai_schedule_text(
            "Привет! Как дела? Сегодня хорошая погода."
        ))

    def test_explicit_date_detector_covers_numeric_and_russian_month_formats(self):
        examples = [
            "28.12-31.12",
            "28/12/2026–31/12/2026",
            "с 28 декабря по 31 декабря",
            "28–31 дек. 2026",
            "с 28 по 31 декабря",
        ]
        for value in examples:
            with self.subTest(value=value):
                self.assertTrue(schedule_text_has_explicit_date(value))

    def test_weekday_only_template_has_no_explicit_date_hint(self):
        self.assertFalse(schedule_text_has_explicit_date(
            "Понедельник\\n08:00 Математика\\nВторник\\n09:00 История"
        ))

    def test_weekday_template_uses_current_local_week(self):
        reference = date(2026, 12, 24)  # Thursday
        data = {
            "days": [
                {"date": "", "weekday": "Понедельник", "lessons": []},
                {"date": "", "weekday": "ВТ", "lessons": []},
                {"date": "", "weekday": "среда", "lessons": []},
            ],
            "missing_info": [],
            "uncertain_fields": [],
        }
        normalized = normalize_ai_schedule_text_result(data, reference)
        self.assertEqual(
            [day["date"] for day in normalized["days"]],
            ["2026-12-21", "2026-12-22", "2026-12-23"],
        )
        self.assertEqual(normalized["missing_info"], [])

    def test_explicit_dates_are_preserved_and_weekends_are_excluded(self):
        reference = date(2026, 12, 24)
        data = {
            "days": [
                {"date": "2026-12-28", "weekday": "ПН", "lessons": []},
                {"date": "2027-01-02", "weekday": "СБ", "lessons": []},
            ],
            "missing_info": [],
            "uncertain_fields": [],
        }
        normalized = normalize_ai_schedule_text_result(data, reference)
        self.assertEqual([day["date"] for day in normalized["days"]], ["2026-12-28"])

    def test_mismatched_weekday_is_reported_instead_of_silently_corrected(self):
        data = {
            "days": [{"date": "2026-12-28", "weekday": "ВТ", "lessons": []}],
            "missing_info": [],
            "uncertain_fields": [],
        }
        normalized = normalize_ai_schedule_text_result(data, date(2026, 12, 24))
        self.assertTrue(any("не совпадает" in item for item in normalized["missing_info"]))

    def test_invalid_date_is_reported(self):
        data = {
            "days": [{"date": "2026-02-31", "weekday": "ПН", "lessons": []}],
            "missing_info": [],
            "uncertain_fields": [],
        }
        normalized = normalize_ai_schedule_text_result(data, date(2026, 2, 1))
        self.assertEqual(normalized["days"], [])
        self.assertTrue(any("Не удалось определить дату" in item for item in normalized["missing_info"]))

    def test_missing_date_and_weekday_is_not_guessed(self):
        data = {
            "days": [{"date": "", "weekday": "", "lessons": []}],
            "missing_info": [],
            "uncertain_fields": [],
        }
        normalized = normalize_ai_schedule_text_result(data, date(2026, 12, 24))
        self.assertEqual(normalized["days"], [])
        self.assertTrue(any("ни дату, ни день недели" in item for item in normalized["missing_info"]))


class AndroidCalendarInstructionTests(unittest.TestCase):
    def test_android_is_explicitly_unavailable_while_iphone_is_supported(self):
        android = device_calendar_instructions("android")
        self.assertIn("Android временно не поддерживается", android)
        self.assertIn("iPhone", android)
        iphone = device_calendar_instructions("iphone")
        self.assertIn("iPhone", iphone)
        self.assertNotIn("calendar.google.com", iphone)



class WeekdayTemplateTests(unittest.TestCase):
    def test_weekly_template_never_generates_saturday_or_sunday(self):
        monday = date(2026, 12, 21)
        lessons = [{"start": "08:00", "end": "08:40", "subject": "Математика"}]
        template = {str(index): lessons for index in range(6)}
        generated = expand_weekday_template(monday, monday + timedelta(days=6), template)
        self.assertEqual(
            list(generated),
            ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25"],
        )
        self.assertEqual(len(generated), 5)


class ScheduleValidationTests(unittest.TestCase):
    def test_rejects_invalid_times_and_non_positive_intervals(self):
        lessons = [
            {"start": "25:10", "end": "", "subject": "Математика"},
            {"start": "09:30", "end": "09:30", "subject": "История"},
            {"start": "9:40", "end": "10:20", "subject": "Физика"},
        ]
        errors = schedule_validation_errors(lessons)
        self.assertTrue(any("ЧЧ:ММ" in error for error in errors))
        self.assertTrue(any("позже начала" in error for error in errors))

    def test_rejects_overlapping_and_duplicate_lessons(self):
        lessons = [
            {"start": "08:00", "end": "08:40", "subject": "Математика"},
            {"start": "08:20", "end": "09:00", "subject": "История"},
            {"start": "08:00", "end": "08:40", "subject": "Математика"},
        ]
        errors = schedule_validation_errors(lessons)
        self.assertTrue(any("Пересекаются" in error for error in errors))
        self.assertTrue(any("повторяется" in error for error in errors))

    def test_allows_adjacent_lessons_and_valid_distant_block(self):
        lessons = [
            {"start": "08:00", "end": "08:40", "subject": "Математика"},
            {"start": "08:40", "end": "09:20", "subject": "Русский язык"},
        ]
        self.assertEqual(schedule_validation_errors(lessons), [])
        distant = [{"start": "08:00", "end": "12:00", "subject": "Дистант"}]
        self.assertEqual(schedule_validation_errors(distant), [])

    def test_week_parser_keeps_invalid_time_for_blocking_validation(self):
        source = """Неделя: 21.12 — 25.12.2026
ПН 21.12
1. 25:30 Математика
"""
        _, parsed = parse_week_schedule(source)
        lessons = parsed[date(2026, 12, 21)]
        self.assertEqual(len(lessons), 1)
        self.assertTrue(schedule_validation_errors(lessons))


class TimetableParserTests(unittest.TestCase):
    def test_parses_weekdays_only_and_skips_weekend_without_leaking_lessons(self):
        source = """Неделя: 14.12 — 20.12.2026
ПН 14.12 — обычный
1. 08:30 Математика
ВТ 15.12 — обычный
1. 09:20 История
ПТ 18.12 — обычный
1. 10:10 Физика
СБ 19.12 — обычный
1. 08:30 Субботний урок
ВС 20.12 — обычный
1. 08:30 Воскресный урок
"""
        monday, parsed = parse_week_schedule(source)
        self.assertEqual(monday, date(2026, 12, 14))
        self.assertEqual(list(parsed), [date(2026, 12, 14), date(2026, 12, 15), date(2026, 12, 18)])
        self.assertEqual(parsed[date(2026, 12, 14)][0]["subject"], "Математика")
        self.assertEqual(parsed[date(2026, 12, 14)][0]["end"], "09:10")
        self.assertEqual([x["subject"] for x in parsed[date(2026, 12, 18)]], ["Физика"])

    def test_accepts_day_headers_without_dash_and_full_weekday_names(self):
        source = """📅 Неделя: 21.12 — 26.12.2026
Понедельник 21.12
12:40 Математика
ВТОРНИК 22.12.2026 — базовое
13:40 История
"""
        week_start, parsed = parse_week_schedule(source)
        self.assertEqual(week_start, date(2026, 12, 21))
        self.assertEqual(list(parsed), [date(2026, 12, 21), date(2026, 12, 22)])
        self.assertEqual(parsed[date(2026, 12, 21)][0]["subject"], "Математика")
        self.assertEqual(parsed[date(2026, 12, 22)][0]["subject"], "[Базовое] История")

    def test_parses_max_plain_text_after_format_reset_and_ignores_saturday(self):
        source = """📅 Неделя: 21.12 — 26.12.2026
📚 Класс: 7Б
⚠️ Дни с пометкой «базовое» — предварительное расписание без учёта замен; дневное расписание ещё не загружено.
▶ ПН 21.12 — 7 ур.
─────────────────
12:40 Разговоры о важ (10)
13:40 Биология (21)
14:40 Практикум по гр (20а) / Практикум по гр (5)
15:40 Изобразительное (10)
16:30 Алгебра (30)
17:20 Физическая куль (сп/зал)
18:10 Русский язык (6)
ВТ 22.12 — 7 ур. · базовое
─────────────────
12:40 География (23)
13:40 Вероятность и с (32)
14:40 Английский язык (20а) / Английский язык (33)
15:40 Литература (6)
16:30 Русская словесн (6)
17:20 Геометрия (30)
18:10 Русский язык (6)
СР 23.12 — 2 ур.
─────────────────
12:40 Физика (12)
13:40 Алгебра (30)
ЧТ 24.12 — 7 ур.
─────────────────
12:40 Музыка (5)
13:40 Русский язык (6)
14:40 География (23)
15:40 Геометрия (30)
16:30 История (28)
17:20 Физика (12)
18:10 Литература (6)
ПТ 25.12 — 4 ур.
─────────────────
12:40 История (28)
13:40 Английский язык (20а) / Английский язык (4)
14:40 Русский язык (6)
15:40 Алгебра (30)
СБ 26.12 — 5 ур. · базовое
─────────────────
13:40 Занимательная м
14:40 Занимательная м
15:40 Занимательный р (6)
16:30 Китайский язык (33)
17:20 Труд (технологи
Итого: 32 уроков за неделю
"""
        week_start, parsed = parse_week_schedule(source)
        self.assertEqual(week_start, date(2026, 12, 21))
        self.assertEqual(
            list(parsed),
            [date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 23),
             date(2026, 12, 24), date(2026, 12, 25)],
        )
        self.assertEqual(sum(len(lessons) for lessons in parsed.values()), 27)
        self.assertEqual(parsed[date(2026, 12, 21)][0]["start"], "12:40")
        self.assertEqual(parsed[date(2026, 12, 21)][0]["end"], "13:20")
        self.assertEqual(parsed[date(2026, 12, 22)][0]["subject"], "[Базовое] География (23)")
        self.assertNotIn(date(2026, 12, 26), parsed)

    def test_marks_remote_day(self):
        source = """Неделя: 14.12 — 20.12.2026
ПН 14.12 — дистант
"""
        _, parsed = parse_week_schedule(source)
        lesson = parsed[date(2026, 12, 14)][0]
        self.assertEqual(lesson["subject"], "Дистант")
        self.assertEqual(lesson["start"], "08:00")
        self.assertEqual(lesson["end"], "12:00")

    def test_parses_weekday_only_schedule_without_dates(self):
        source = """Расписание
Понедельник
08:00 Математика
08:40 Русский язык
Вторник
09:00 История
Пятница
10:00 Физика
Суббота
11:00 Не добавлять
"""
        week_start, parsed = parse_week_schedule(source, reference_date=date(2026, 12, 24))
        self.assertEqual(week_start, date(2026, 12, 21))
        self.assertEqual(
            list(parsed),
            [date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 25)],
        )
        self.assertEqual(parsed[date(2026, 12, 21)][0]["subject"], "Математика")
        self.assertEqual(parsed[date(2026, 12, 21)][0]["end"], "08:40")
        self.assertEqual(parsed[date(2026, 12, 21)][1]["start"], "08:40")
        self.assertNotIn(date(2026, 12, 26), parsed)

    def test_infers_week_from_day_dates_without_week_header(self):
        source = """Понедельник 21.12
08:00 Математика
Вторник 22.12.2026
08:40 Русский язык
"""
        week_start, parsed = parse_week_schedule(source, reference_date=date(2026, 12, 24))
        self.assertEqual(week_start, date(2026, 12, 21))
        self.assertEqual(list(parsed), [date(2026, 12, 21), date(2026, 12, 22)])
        self.assertEqual(parsed[date(2026, 12, 22)][0]["subject"], "Русский язык")

    def test_parses_explicit_time_ranges_and_detects_overlap(self):
        source = """Понедельник
08:00–08:40 Математика
08:30–09:10 Русский язык
09:10 История
"""
        _, parsed = parse_week_schedule(source, reference_date=date(2026, 12, 24))
        lessons = parsed[date(2026, 12, 21)]
        self.assertEqual(lessons[0]["start"], "08:00")
        self.assertEqual(lessons[0]["end"], "08:40")
        self.assertEqual(lessons[1]["start"], "08:30")
        self.assertEqual(lessons[1]["end"], "09:10")
        self.assertEqual(lessons[2]["start"], "09:10")
        self.assertEqual(lessons[2]["end"], "09:50")
        self.assertTrue(any("Пересекаются" in error for error in schedule_validation_errors(lessons)))

    def test_invalid_header_returns_empty_result(self):
        self.assertEqual(parse_week_schedule("расписание без даты"), (None, {}))

    def test_ignores_weekday_date_mismatches_and_all_weekend_days(self):
        source = """Неделя: 14.12 — 20.12.2026
ПН 20.12 — ошибочная дата для понедельника
1. 08:30 Не добавлять
СБ 19.12 — суббота
1. 09:20 Субботний урок
ВС 20.12 — воскресенье
1. 10:10 Воскресный урок
"""
        week_start, parsed = parse_week_schedule(source)
        self.assertEqual(week_start, date(2026, 12, 14))
        self.assertEqual(parsed, {})

    def test_week_crossing_new_year_uses_correct_calendar_year(self):
        source = """Неделя: 28.12 — 03.01.2027
ПН 28.12 — обычный
1. 08:30 Математика
ПТ 01.01 — обычный
1. 09:20 История
"""
        week_start, parsed = parse_week_schedule(source)
        self.assertEqual(week_start, date(2026, 12, 28))
        self.assertIn(date(2026, 12, 28), parsed)
        self.assertIn(date(2027, 1, 1), parsed)
        self.assertEqual(parsed[date(2027, 1, 1)][0]["subject"], "История")



class PhotoQueueWorkerStructureTests(unittest.TestCase):
    def test_child_task_cancellation_is_handled_without_duplicate_except(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"), filename=str(SOURCE))
        worker = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "photo_queue_worker"
        )
        cancellation_handlers = [
            handler for handler in ast.walk(worker)
            if isinstance(handler, ast.ExceptHandler)
            and isinstance(handler.type, ast.Attribute)
            and isinstance(handler.type.value, ast.Name)
            and handler.type.value.id == "asyncio"
            and handler.type.attr == "CancelledError"
        ]
        self.assertEqual(len(cancellation_handlers), 1)
        handler_source = ast.unparse(cancellation_handlers[0])
        self.assertIn("current_task.cancelling()", handler_source)
        self.assertIn("release_photo_quota", handler_source)
        self.assertIn("DELETE FROM photo_queue", handler_source)


class CallbackIdentityTests(unittest.TestCase):
    def test_cabinet_callback_uses_clicking_user_not_bot_message_author(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"), filename=str(SOURCE))
        handler = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "cabinet_open_callback"
        )
        calls = [
            node for node in ast.walk(handler)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "show_cabinet"
        ]
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            ast.unparse(calls[0].args[1]),
            "callback.from_user.id",
        )


class ScheduleConfirmationConcurrencyTests(unittest.TestCase):
    def test_single_day_and_week_confirmation_lock_before_reading_drafts(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"), filename=str(SOURCE))
        handlers = {
            node.name: node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name in {"confirm_schedule", "confirm_week"}
        }
        self.assertEqual(set(handlers), {"confirm_schedule", "confirm_week"})
        for name, handler in handlers.items():
            calls = [
                node for node in ast.walk(handler)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "execute"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "BEGIN IMMEDIATE"
            ]
            self.assertEqual(len(calls), 1, f"{name} must acquire a write lock")


class BackupSnapshotTests(unittest.TestCase):
    def test_snapshot_metrics_count_application_tables_and_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "snapshot.sqlite3"
            connection = sqlite3.connect(database_path)
            try:
                connection.execute("CREATE TABLE users (user_id INTEGER PRIMARY KEY)")
                connection.execute("CREATE TABLE schedules (user_id INTEGER, day TEXT)")
                connection.executemany(
                    "INSERT INTO users (user_id) VALUES (?)", [(10,), (20,)]
                )
                connection.executemany(
                    "INSERT INTO schedules (user_id, day) VALUES (?, ?)",
                    [(10, "2026-12-18"), (20, "2026-12-19"), (20, "2026-12-20")],
                )
                connection.commit()
            finally:
                connection.close()

            self.assertEqual(
                sqlite_snapshot_metrics(database_path),
                {"schedules": 3, "users": 2},
            )


class ICalendarTests(unittest.TestCase):
    def test_text_escaping(self):
        self.assertEqual(ics_escape("Математика, алгебра; тест\\x\nещё"), "Математика\\, алгебра\\; тест\\\\x\\nещё")

    def test_long_utf8_line_is_folded_within_limit(self):
        folded = fold_ics_line("SUMMARY:" + "Расписание очень длинное " * 8)
        for physical_line in folded.split("\r\n"):
            self.assertLessEqual(len(physical_line.encode("utf-8")), 75)
        self.assertIn("\r\n ", folded)

    def test_feed_contains_stable_uid_and_revision_metadata(self):
        schedules = [(
            "2026-12-14",
            [{"start": "08:30", "end": "09:10", "subject": "Математика", "teacher": "И.И. Иванов", "room": "12"}],
            "2026-12-13T10:00:00+00:00",
        )]
        feed = create_ics(schedules).decode("utf-8")
        self.assertIn("UID:school-2026-12-14-083000-0@helpingrasp", feed)
        self.assertIn("DTSTAMP:20261213T100000Z", feed)
        self.assertIn("LAST-MODIFIED:20261213T100000Z", feed)
        self.assertIn("SEQUENCE:", feed)
        self.assertIn("SUMMARY:Математика · каб. 12", feed)
        self.assertIn("DESCRIPTION:И.И. Иванов", feed)
        self.assertTrue(feed.endswith("END:VCALENDAR\r\n"))

    def test_updated_schedule_changes_revision_but_keeps_uid(self):
        lesson = [{"start": "08:30", "end": "09:10", "subject": "Математика", "teacher": "", "room": ""}]
        old = create_ics([("2026-12-14", lesson, "2026-12-13T10:00:00+00:00")]).decode()
        new = create_ics([("2026-12-14", lesson, "2026-12-13T11:00:00+00:00")]).decode()
        self.assertIn("UID:school-2026-12-14-083000-0@helpingrasp", old)
        self.assertIn("UID:school-2026-12-14-083000-0@helpingrasp", new)
        self.assertNotEqual(
            next(line for line in old.splitlines() if line.startswith("SEQUENCE:")),
            next(line for line in new.splitlines() if line.startswith("SEQUENCE:")),
        )
        self.assertNotEqual(
            next(line for line in old.splitlines() if line.startswith("LAST-MODIFIED:")),
            next(line for line in new.splitlines() if line.startswith("LAST-MODIFIED:")),
        )

    def test_inserting_earlier_lesson_does_not_change_existing_event_uid(self):
        old_lessons = [
            {"start": "09:10", "end": "09:50", "subject": "Математика", "teacher": "", "room": ""},
            {"start": "10:00", "end": "10:40", "subject": "Физика", "teacher": "", "room": ""},
        ]
        new_lessons = [
            {"start": "08:00", "end": "08:40", "subject": "История", "teacher": "", "room": ""},
            *old_lessons,
        ]
        old_feed = create_ics([("2026-12-14", old_lessons, "2026-12-13T10:00:00+00:00")]).decode()
        new_feed = create_ics([("2026-12-14", new_lessons, "2026-12-13T11:00:00+00:00")]).decode()
        for start in ("091000", "100000"):
            uid = f"UID:school-2026-12-14-{start}-0@helpingrasp"
            self.assertIn(uid, old_feed)
            self.assertIn(uid, new_feed)

    def test_removed_lesson_is_absent_from_the_next_full_feed_snapshot(self):
        lessons_before = [
            {"start": "08:30", "end": "09:10", "subject": "Математика", "teacher": "", "room": ""},
            {"start": "09:20", "end": "10:00", "subject": "Физика", "teacher": "", "room": ""},
        ]
        lessons_after = [lessons_before[1]]
        before = create_ics([("2026-12-14", lessons_before, "2026-12-13T10:00:00+00:00")]).decode()
        after = create_ics([("2026-12-14", lessons_after, "2026-12-13T11:00:00+00:00")]).decode()
        removed_uid = "UID:school-2026-12-14-083000-0@helpingrasp"
        retained_uid = "UID:school-2026-12-14-092000-0@helpingrasp"
        self.assertIn(removed_uid, before)
        self.assertNotIn(removed_uid, after)
        self.assertIn(retained_uid, before)
        self.assertIn(retained_uid, after)

    def test_duplicate_start_times_receive_distinct_uids(self):
        lessons = [
            {"start": "08:30", "end": "09:10", "subject": "Математика", "teacher": "", "room": ""},
            {"start": "08:30", "end": "09:10", "subject": "Физика", "teacher": "", "room": ""},
        ]
        feed = create_ics([("2026-12-14", lessons, "2026-12-13T10:00:00+00:00")]).decode()
        self.assertIn("UID:school-2026-12-14-083000-0@helpingrasp", feed)
        self.assertIn("UID:school-2026-12-14-083000-1@helpingrasp", feed)

    def test_work_shifts_and_school_lessons_share_one_feed(self):
        feed = create_ics(
            [("2026-12-11", [{"start": "08:30", "end": "09:10", "subject": "Математика", "teacher": "", "room": ""}])],
            timezone_name="UTC",
            work_shifts=[{"shift_date": "2026-12-11", "employee_name": "Саша", "start_time": "11:00", "end_time": "23:00"}],
        ).decode("utf-8")
        self.assertIn("SUMMARY:Математика", feed)
        self.assertIn("SUMMARY:Работа · Саша", feed)

    def test_legacy_two_field_schedule_input_remains_supported(self):
        feed = create_ics([(
            "2026-12-14",
            [{"start": "08:30", "end": "09:10", "subject": "Физика", "teacher": "", "room": ""}],
        )]).decode("utf-8")
        self.assertIn("UID:school-2026-12-14-083000-0@helpingrasp", feed)
        self.assertIn("SEQUENCE:", feed)


class ArchivedPhotoRetrySafetyTests(unittest.TestCase):
    def test_retry_claim_is_atomic_and_archive_is_deleted_only_after_enqueue(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SOURCE))
        handlers = {
            node.name: node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name in {"retry_archived_photo", "handle_recognized_photo_batch"}
        }
        self.assertEqual(
            set(handlers),
            {"retry_archived_photo", "handle_recognized_photo_batch"},
        )
        retry_source = ast.get_source_segment(source, handlers["retry_archived_photo"])
        enqueue_source = ast.get_source_segment(source, handlers["handle_recognized_photo_batch"])
        self.assertIn('await db.execute("BEGIN IMMEDIATE")', retry_source)
        self.assertIn("retry_claimed_at", retry_source)
        self.assertIn("wait_for_start=False", retry_source)
        self.assertIn("if queued:", retry_source)
        self.assertIn("DELETE FROM photo_archive", retry_source)
        self.assertIn("UPDATE photo_archive SET retry_claimed_at = NULL", retry_source)
        self.assertIn("retry_claimed_at TEXT", source)
        self.assertIn("ALTER TABLE photo_archive ADD COLUMN retry_claimed_at TEXT", source)
        self.assertIn("return False", enqueue_source)
        self.assertIn("return True", enqueue_source)
        self.assertIn("if not wait_for_start:", enqueue_source)

    def test_all_early_returns_from_enqueue_helper_report_failure(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"), filename=str(SOURCE))
        handler = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "handle_recognized_photo_batch"
        )
        returns = [node for node in ast.walk(handler) if isinstance(node, ast.Return)]
        self.assertTrue(returns)
        self.assertTrue(
            all(isinstance(node.value, ast.Constant) and node.value.value is False
                or isinstance(node.value, ast.Constant) and node.value.value is True
                for node in returns),
            "queue helper must never return implicit None",
        )


class PhotoQueueConcurrencyTests(unittest.TestCase):
    def test_worker_claim_and_user_cancel_are_serialized(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SOURCE))
        handlers = {
            node.name: node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name in {"photo_queue_worker", "cancel_queued_photo"}
        }
        self.assertEqual(set(handlers), {"photo_queue_worker", "cancel_queued_photo"})
        worker_source = ast.get_source_segment(source, handlers["photo_queue_worker"])
        cancel_source = ast.get_source_segment(source, handlers["cancel_queued_photo"])
        self.assertIn('await db.execute("BEGIN IMMEDIATE")', worker_source)
        self.assertIn("cursor.rowcount != 1", worker_source)
        self.assertIn('await db.execute("BEGIN IMMEDIATE")', cancel_source)
        self.assertIn("cursor.rowcount != 1", cancel_source)
        self.assertIn("status = 'processing'", worker_source)
        self.assertIn("status = 'queued'", cancel_source)


class PhotoQueueRecoveryTests(unittest.TestCase):
    def test_startup_validates_persisted_photo_payload_before_requeue(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SOURCE))
        restore = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "restore_photo_queue"
        )
        restore_source = ast.get_source_segment(source, restore)
        self.assertIn("json.loads(file_ids_json)", restore_source)
        self.assertIn("json.loads(sizes_json)", restore_source)
        self.assertIn("datetime.fromisoformat(expires_at)", restore_source)
        self.assertIn("parsed_expiry.astimezone(timezone.utc)", restore_source)
        self.assertIn('"expires_at": parsed_expiry.astimezone(timezone.utc).isoformat()', restore_source)
        self.assertIn("len(file_ids) != len(file_sizes)", restore_source)
        self.assertIn("len(file_ids) > MAX_ALBUM_PHOTOS", restore_source)
        self.assertIn("release_photo_quota(request_id)", restore_source)
        self.assertIn("DELETE FROM photo_queue WHERE request_id = ?", restore_source)
        self.assertIn("continue", restore_source)


if __name__ == "__main__":
    unittest.main()


class AccountDeletionPhotoQueueRaceTests(unittest.TestCase):
    def test_queue_persistence_checks_deletion_guard_inside_write_transaction(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SOURCE))
        nodes = {
            node.name: node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name in {"persist_photo_queue_item", "handle_recognized_photo_batch"}
        }
        self.assertEqual(set(nodes), {"persist_photo_queue_item", "handle_recognized_photo_batch"})
        persist_source = ast.get_source_segment(source, nodes["persist_photo_queue_item"])
        enqueue_source = ast.get_source_segment(source, nodes["handle_recognized_photo_batch"])
        self.assertLess(persist_source.index('await db.execute("BEGIN IMMEDIATE")'), persist_source.index("in _deleting_users"))
        self.assertIn("raise PhotoQueueDeletionInProgress()", persist_source)
        self.assertIn("except PhotoQueueDeletionInProgress:", enqueue_source)
        self.assertIn("release_photo_quota(request_id)", enqueue_source)
        self.assertIn("if message.from_user.id in _deleting_users:", enqueue_source)


class CalendarTokenSecurityTests(unittest.TestCase):
    def test_calendar_endpoint_treats_token_as_bearer_secret_without_app_access_logs(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SOURCE))
        endpoint = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "calendar_feed"
        )
        endpoint_source = ast.get_source_segment(source, endpoint)
        self.assertIn('"SELECT users.user_id, user_settings.timezone_name, user_settings.timezone_updated_at "', endpoint_source)
        self.assertIn('"FROM users LEFT JOIN user_settings ON user_settings.user_id = users.user_id "', endpoint_source)
        self.assertIn("\"WHERE users.feed_token = ?\"", endpoint_source)
        self.assertIn('"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"', endpoint_source)
        self.assertIn('"Referrer-Policy": "no-referrer"', endpoint_source)
        self.assertIn('token = request.match_info.get("token") or request.query.get("token", "")', endpoint_source)
        self.assertIn('app = web.Application()', source)
        self.assertIn('web.AppRunner(app, access_log=None)', source)

    def test_new_calendar_tokens_use_cryptographic_randomness_and_rotation_revokes_old_token(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn('token = secrets.token_urlsafe(32)', source)
        self.assertIn('new_token = secrets.token_urlsafe(32)', source)
        tree = ast.parse(source, filename=str(SOURCE))
        endpoint = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "confirm_calendar_link_rotation"
        )
        endpoint_source = ast.get_source_segment(source, endpoint)
        self.assertIn('UPDATE users SET feed_token = ?', endpoint_source)
        self.assertIn('DELETE FROM calendar_link_rotations', endpoint_source)
        self.assertIn('secrets.compare_digest', endpoint_source)


    def test_new_calendar_urls_keep_bearer_token_out_of_the_logged_path(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn('return f"{PUBLIC_BASE_URL}/calendar.ics?token={token}"', source)
        self.assertIn('app.router.add_get("/calendar.ics", calendar_feed)', source)
        self.assertIn('app.router.add_get("/calendar/{token}.ics", calendar_feed)', source)
        self.assertNotIn('f"{PUBLIC_BASE_URL}/calendar/{token}.ics"', source)
        self.assertNotIn('f"{PUBLIC_BASE_URL}/calendar/{new_token}.ics"', source)
        self.assertIn("Если календарь уже подключён по старой ссылке", source)


class AdminAccessControlTests(unittest.TestCase):
    def test_role_management_is_owner_only_and_main_owner_is_protected(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SOURCE))
        handlers = {
            node.name: node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name in {"cmd_admin_add", "cmd_admin_remove", "cmd_admin_list"}
        }
        self.assertEqual(set(handlers), {"cmd_admin_add", "cmd_admin_remove", "cmd_admin_list"})
        add_source = ast.get_source_segment(source, handlers["cmd_admin_add"])
        remove_source = ast.get_source_segment(source, handlers["cmd_admin_remove"])
        list_source = ast.get_source_segment(source, handlers["cmd_admin_list"])
        for handler_source in (add_source, remove_source):
            self.assertIn('await db.execute("BEGIN IMMEDIATE")', handler_source)
            self.assertIn('actor_row[0] != "owner"', handler_source)
            self.assertIn('target_id == int(ADMIN_USER_ID)', handler_source)
        self.assertIn('get_admin_role(message.from_user.id) != "owner"', list_source)
        self.assertIn('existing_row[0] == "owner"', add_source)

    def test_admin_callback_rechecks_current_role_and_uses_signed_short_lived_payload(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SOURCE))
        callback = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "admin_panel_callback"
        )
        callback_source = ast.get_source_segment(source, callback)
        self.assertIn("role = await get_admin_role(callback.from_user.id)", callback_source)
        self.assertIn("verify_admin_callback(callback.from_user.id, callback.data)", callback_source)
        self.assertIn('role not in ("owner", "admin")', callback_source)
        self.assertIn('role != "owner"', callback_source)
        self.assertIn("hmac.new(BOT_TOKEN.encode", source)
        self.assertIn("hmac.compare_digest(signature, expected)", source)
        self.assertIn("ADMIN_CALLBACK_TTL_SECONDS = 15 * 60", source)

    def test_health_endpoint_returns_only_generic_dependency_status(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SOURCE))
        health = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "health"
        )
        health_source = ast.get_source_segment(source, health)
        self.assertIn("status = await get_health_status(check_telegram=False)", health_source)
        self.assertIn('web.json_response(status, status=200 if status["status"] == "ok" else 503)', health_source)
        self.assertIn('status["status"] == "ok"', health_source)
        health_check = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "get_health_status"
        )
        health_check_source = ast.get_source_segment(source, health_check)
        self.assertIn("elif check_telegram:", health_check_source)
        monitor = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "health_monitor_worker"
        )
        self.assertIn("status = await get_health_status(check_telegram=False)", ast.get_source_segment(source, monitor))
        for secret_name in ("BOT_TOKEN", "GROQ_API_KEY", "BACKUP_S3_SECRET_KEY"):
            self.assertNotIn(secret_name, health_source)


class CalendarFeedRateLimitTests(unittest.TestCase):
    def test_calendar_feed_has_bounded_per_token_and_global_rate_limits(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SOURCE))
        limiter = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_calendar_feed_rate_limited"
        )
        limiter_source = ast.get_source_segment(source, limiter)
        endpoint = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "calendar_feed"
        )
        endpoint_source = ast.get_source_segment(source, endpoint)
        self.assertIn("_CALENDAR_RATE_PER_TOKEN = 60", source)
        self.assertIn("_CALENDAR_RATE_GLOBAL = 1200", source)
        self.assertIn("_CALENDAR_RATE_MAX_KEYS = 4096", source)
        self.assertIn("hashlib.sha256(token.encode(\"ascii\"))", limiter_source)
        self.assertIn("_calendar_global_requests", limiter_source)
        self.assertIn("_CALENDAR_RATE_PER_TOKEN", limiter_source)
        self.assertIn("_CALENDAR_RATE_MAX_KEYS", limiter_source)
        self.assertIn("web.HTTPTooManyRequests", endpoint_source)
        self.assertIn('"Retry-After": "60"', endpoint_source)
        self.assertIn("_calendar_feed_rate_limited(token)", endpoint_source)


class SupportPrivacyRetentionTests(unittest.TestCase):
    def test_support_forwarding_logs_only_error_type_not_exception_details(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SOURCE))
        handler = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "handle_schedule"
        )
        handler_source = ast.get_source_segment(source, handler)
        self.assertIn('except Exception as exc:', handler_source)
        self.assertIn('type(exc).__name__', handler_source)
        self.assertNotIn('logger.exception("Could not forward support message', handler_source)

    def test_admin_audit_log_uses_existing_180_day_retention_window(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SOURCE))
        cleanup = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "cleanup_old_data"
        )
        cleanup_source = ast.get_source_segment(source, cleanup)
        self.assertIn('timedelta(days=180)', cleanup_source)
        self.assertIn('DELETE FROM admin_audit_log WHERE created_at < ?', cleanup_source)
        for statement in (
            'DELETE FROM timetable_period_clarifications WHERE expires_at < ?',
            'DELETE FROM pending_period_imports WHERE expires_at < ?',
            'DELETE FROM edit_sessions WHERE expires_at < ?',
            'DELETE FROM delete_confirmations WHERE created_at < ?',
            'DELETE FROM calendar_link_rotations WHERE created_at < ?',
            'DELETE FROM support_sessions WHERE started_at < ?',
        ):
            self.assertIn(statement, cleanup_source)
        self.assertIn('timedelta(hours=24)', cleanup_source)


class AccountErasureAdminDataTests(unittest.TestCase):
    def test_account_erasure_removes_audit_identity_and_revokes_non_primary_staff_role(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SOURCE))
        handler = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "delete_data_confirm"
        )
        handler_source = ast.get_source_segment(source, handler)
        self.assertIn('DELETE FROM admin_audit_log WHERE actor_id = ? OR target_user_id = ?', handler_source)
        self.assertIn('DELETE FROM admin_users WHERE user_id = ? AND user_id != ?', handler_source)
        self.assertIn('admin_access_removed = admin_cursor.rowcount > 0', handler_source)
        self.assertIn('await sync_user_command_menu(owner_id, None)', handler_source)


class BackupRetentionScopeTests(unittest.TestCase):
    def test_remote_retention_only_matches_exact_prefix_and_generated_snapshot_names(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SOURCE))
        helper = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_is_managed_backup_object"
        )
        helper_source = ast.get_source_segment(source, helper)
        self.assertIn('parent == prefix', helper_source)
        self.assertIn(r're.fullmatch(r"schedules-\d{8}T\d{6}Z\.sqlite3", name)', helper_source)
        self.assertIn(
            r'if re.fullmatch(r"schedules-\d{8}T\d{6}Z\.sqlite3", path.name) is not None',
            source,
        )
        self.assertIn('_is_managed_backup_object(object_key, prefix)', source)
        self.assertIn('os.environ.get("BACKUP_RETENTION_DAYS", "30")', source)
        self.assertIn('min(30, int(os.environ.get("BACKUP_RETENTION_DAYS", "30")))', source)
        self.assertIn('os.environ.get("BACKUP_S3_RETENTION_DAYS", "30")', source)
        self.assertIn('min(30, int(os.environ.get("BACKUP_S3_RETENTION_DAYS", "30")))', source)





class UserMessageFormattingTests(unittest.TestCase):
    def test_support_forward_and_reply_use_real_line_break_escapes(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn(r"Обращение в поддержку</b>\n", source)
        self.assertNotIn(r"Обращение в поддержку</b>\\n", source)
        self.assertIn(r"Username: @{html.escape(user.username or 'нет')}\n\n", source)
        self.assertNotIn(r"Username: @{html.escape(user.username or 'нет')}\\n\\n", source)
        self.assertIn(r"Ответ поддержки:</b>\n", source)
        self.assertNotIn(r"Ответ поддержки:</b>\\n", source)

    def test_week_import_confirmation_uses_real_line_break_escape(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn(r"дистант — 08:00–12:00.\n", source)
        self.assertNotIn(r"дистант — 08:00–12:00.\\n", source)

    def test_welcome_distinguishes_getting_a_link_from_connecting_calendar(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn("Получи ссылку на календарь", source)
        self.assertIn("Подключи календарь", source)


class DependencyLockConsistencyTests(unittest.TestCase):
    def test_runtime_requirements_match_the_resolved_lock(self):
        root = Path(__file__).resolve().parents[1]
        direct = (root / "requirements.in").read_text(encoding="utf-8")
        lock = (root / "requirements.lock").read_text(encoding="utf-8")
        runtime = (root / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn("aiosqlite==0.22.1", direct)
        self.assertIn("aiosqlite==0.22.1", lock)
        self.assertEqual(lock, runtime)


class RepositorySecretHygieneTests(unittest.TestCase):
    def test_current_source_tree_contains_no_hardcoded_credential_patterns(self):
        candidates = [
            ROOT / "main.py",
            ROOT / "restore_backup.py",
            ROOT / "requirements.in",
            ROOT / "requirements.lock",
            ROOT / "requirements.txt",
            # Test fixtures may intentionally use dummy token-shaped strings.
            *sorted((ROOT / ".github" / "workflows").glob("*.yml")),
        ]
        patterns = {
            "Telegram bot token": re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b"),
            "AWS access key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
            "GitHub token": re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{30,}\b"),
            "Groq API key": re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b"),
            "Google API key": re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
            "OpenAI API key": re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
            "Slack token": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b"),
            "private key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
        }
        for path in candidates:
            if not path.exists():
                continue
            content = path.read_text(encoding="utf-8")
            for label, pattern in patterns.items():
                self.assertIsNone(pattern.search(content), f"Possible {label} in {path.relative_to(ROOT)}")
