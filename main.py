import asyncio
import html
import json
import logging
import os
import re
import secrets
from datetime import date, datetime, time, timezone
from pathlib import Path

import aiosqlite
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.types import CallbackQuery
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required")

DATABASE_PATH = os.environ.get("DATABASE_PATH", "./data/schedules.db")
PUBLIC_BASE_URL = os.environ.get(
    "PUBLIC_BASE_URL",
    "https://school-schedule-bot-production-7f694df9.up.railway.app",
).rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4,
    "мая": 5, "июня": 6, "июля": 7, "августа": 8,
    "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}


def parse_date(text: str):
    match = re.search(r"(\d{1,2})[./](\d{1,2})[./](\d{4})", text)
    if match:
        day, month, year = map(int, match.groups())
        try:
            return date(year, month, day)
        except ValueError:
            return None

    match = re.search(r"(\d{1,2})\s+([а-яё]+)\s*(\d{4})?", text.lower())
    if match and match.group(2) in MONTHS:
        day = int(match.group(1))
        year = int(match.group(3)) if match.group(3) else datetime.now().year
        try:
            return date(year, MONTHS[match.group(2)], day)
        except ValueError:
            return None
    return None


def parse_schedule(text: str):
    schedule_date = parse_date(text)
    if not schedule_date:
        return None, []

    lessons = []
    lines = text.splitlines()
    i = 0
    time_pattern = re.compile(
        r"(?<!\d)(\d{1,2}):(\d{2})\s*[–—-]\s*(\d{1,2}):(\d{2})(?!\d)"
    )

    while i < len(lines):
        line = lines[i].strip()
        match = time_pattern.search(line)
        if not match:
            i += 1
            continue

        h1, m1, h2, m2 = map(int, match.groups())
        try:
            start_time = time(h1, m1)
            end_time = time(h2, m2)
        except ValueError:
            i += 1
            continue
        if end_time <= start_time:
            i += 1
            continue

        # Some timetable feeds put the subject and teacher on following lines.
        subject_line = line[match.end():].strip()
        subject_line = re.sub(r"^[\W_]+", "", subject_line, flags=re.UNICODE).strip()
        if not subject_line:
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines) and not time_pattern.search(lines[j]):
                subject_line = lines[j].strip()
                i = j

        subject_line = re.sub(r"^[^\wА-Яа-яЁё]+", "", subject_line).strip()
        subject_line = re.sub(r"^\d+\s*(?:-й|й|ый)?\s*урок\s*[·.]?\s*", "", subject_line, flags=re.IGNORECASE)
        subject_line = re.sub(r"\s+", " ", subject_line).strip()

        room = ""
        room_match = re.search(
            r"(.+?)\s*[·.]?\s*каб\.?\s*(\S+)", subject_line, re.IGNORECASE
        )
        if room_match:
            subject_line = room_match.group(1).strip()
            room = room_match.group(2).strip().rstrip(".")

        teacher = ""
        j = i + 1
        while j < len(lines) and not lines[j].strip():
            j += 1
        if j < len(lines) and not time_pattern.search(lines[j]):
            candidate = lines[j].strip()
            candidate = re.sub(r"^[^\wА-Яа-яЁё]+", "", candidate).strip()
            # Teacher lines commonly contain initials and/or a classroom marker.
            if re.search(r"[А-ЯЁ]\.\s*[А-ЯЁ]\.", candidate) or re.search(
                r"\bкаб\.?\s*\d+", candidate, re.IGNORECASE
            ):
                teacher = candidate
                teacher_room = re.search(r"\bкаб\.?\s*(\S+)", teacher, re.IGNORECASE)
                if teacher_room and not room:
                    room = teacher_room.group(1).rstrip(".")
                teacher = re.sub(r"\s*[·.]?\s*каб\.?\s*\S+", "", teacher, flags=re.IGNORECASE).strip()
                i = j

        if len(subject_line) > 1:
            lessons.append({
                "start": start_time.strftime("%H:%M"),
                "end": end_time.strftime("%H:%M"),
                "subject": subject_line,
                "teacher": teacher,
                "room": room,
            })
        i += 1

    return schedule_date, lessons

def ics_escape(value: str) -> str:
    value = str(value or "")
    value = value.replace("\\", "\\\\").replace("\r\n", "\\n")
    value = value.replace("\n", "\\n").replace("\r", "\\n")
    value = value.replace(";", "\\;").replace(",", "\\,")
    return value


def fold_ics_line(line: str) -> str:
    # RFC 5545: folded lines are continued with one leading space.
    chunks = []
    current = ""
    current_bytes = 0
    for char in line:
        char_bytes = len(char.encode("utf-8"))
        if current_bytes + char_bytes > 73 and current:
            chunks.append(current)
            current = " " + char
            current_bytes = 1 + char_bytes
        else:
            current += char
            current_bytes += char_bytes
    chunks.append(current)
    return "\r\n".join(chunks)


def create_ics(schedules) -> bytes:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//School Schedule Bot//RU",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Школьное расписание",
    ]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    for schedule_date, lessons in schedules:
        for index, lesson in enumerate(lessons):
            start_dt = datetime.combine(
                date.fromisoformat(schedule_date), time.fromisoformat(lesson["start"])
            )
            end_dt = datetime.combine(
                date.fromisoformat(schedule_date), time.fromisoformat(lesson["end"])
            )
            title = lesson["subject"]
            if lesson.get("room"):
                title += f" · каб. {lesson['room']}"
            description = lesson.get("teacher", "")
            lines.extend([
                "BEGIN:VEVENT",
                f"UID:school-{schedule_date}-{index}@helpingrasp",
                f"DTSTAMP:{stamp}",
                f"DTSTART:{start_dt.strftime('%Y%m%dT%H%M%S')}",
                f"DTEND:{end_dt.strftime('%Y%m%dT%H%M%S')}",
                f"SUMMARY:{ics_escape(title)}",
                f"DESCRIPTION:{ics_escape(description)}",
                "END:VEVENT",
            ])

    lines.append("END:VCALENDAR")
    return ("\r\n".join(fold_ics_line(line) for line in lines) + "\r\n").encode("utf-8")


async def init_db():
    Path(DATABASE_PATH).parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                feed_token TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS schedules (
                user_id INTEGER NOT NULL,
                schedule_date TEXT NOT NULL,
                lessons_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (user_id, schedule_date),
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS pending_schedules (
                user_id INTEGER NOT NULL,
                schedule_date TEXT NOT NULL,
                lessons_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (user_id, schedule_date)
            )
        """)
        await db.commit()


async def get_feed_token(user_id: int) -> str:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cursor = await db.execute(
            "SELECT feed_token FROM users WHERE user_id = ?", (user_id,)
        )
        row = await cursor.fetchone()
        if row:
            return row[0]

        token = secrets.token_urlsafe(32)
        await db.execute(
            "INSERT INTO users (user_id, feed_token, created_at) VALUES (?, ?, ?)",
            (user_id, token, datetime.now(timezone.utc).isoformat()),
        )
        await db.commit()
        return token


async def save_schedule(user_id: int, schedule_date: date, lessons: list):
    await get_feed_token(user_id)
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute(
            """INSERT INTO schedules (user_id, schedule_date, lessons_json, updated_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(user_id, schedule_date) DO UPDATE SET
                 lessons_json = excluded.lessons_json,
                 updated_at = excluded.updated_at""",
            (
                user_id,
                schedule_date.isoformat(),
                json.dumps(lessons, ensure_ascii=False),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        await db.commit()


async def get_user_schedules(user_id: int):
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cursor = await db.execute(
            "SELECT schedule_date, lessons_json FROM schedules "
            "WHERE user_id = ? ORDER BY schedule_date",
            (user_id,),
        )
        rows = await cursor.fetchall()
    return [(row[0], json.loads(row[1])) for row in rows]


async def calendar_feed(request: web.Request):
    token = request.match_info["token"]
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cursor = await db.execute(
            "SELECT user_id FROM users WHERE feed_token = ?", (token,)
        )
        row = await cursor.fetchone()

    if not row:
        raise web.HTTPNotFound(text="Calendar feed not found")

    schedules = await get_user_schedules(row[0])
    body = create_ics(schedules)
    return web.Response(
        body=body,
        content_type="text/calendar",
        charset="utf-8",
        headers={
            "Content-Disposition": 'inline; filename="school-schedule.ics"',
            "Cache-Control": "no-cache, no-store, must-revalidate",
        },
    )


async def health(request: web.Request):
    return web.json_response({"status": "ok"})


def subscription_keyboard(url: str):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📅 Открыть подписку календаря", url=url)]
    ])


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer(
        "Привет! Я превращаю школьное расписание в календарь iPhone.\n\n"
        "1. Пришли текст расписания с датой и временем уроков.\n"
        "2. Я сохраню его в твоём личном календаре и пришлю файл .ics.\n"
        "3. Команда /subscribe покажет ссылку для автоматической подписки.\n\n"
        "Расписания разных пользователей хранятся отдельно."
    )


@dp.message(Command("subscribe"))
async def cmd_subscribe(message: types.Message):
    token = await get_feed_token(message.from_user.id)
    url = f"{PUBLIC_BASE_URL}/calendar/{token}.ics"
    schedules = await get_user_schedules(message.from_user.id)
    if not schedules:
        await message.answer(
            "Пока расписание пустое. Сначала пришли мне расписание, затем снова введи /subscribe."
        )
        return
    await message.answer(
        "Это твоя персональная ссылка на календарь. Добавь её на iPhone как "
        "подписной календарь — новые расписания будут появляться автоматически.\n\n"
        f"<code>{html.escape(url)}</code>\n\n"
        "Не пересылай ссылку другим: она даёт доступ к твоему расписанию.",
        parse_mode=ParseMode.HTML,
        reply_markup=subscription_keyboard(url),
    )


def confirmation_keyboard(schedule_date: date):
    date_key = schedule_date.isoformat()
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="✅ Подтвердить и добавить",
                callback_data=f"confirm:{date_key}",
            ),
            InlineKeyboardButton(
                text="❌ Отменить",
                callback_data=f"cancel:{date_key}",
            ),
        ]
    ])


@dp.message(F.text)
async def handle_schedule(message: types.Message):
    schedule_date, lessons = parse_schedule(message.text)
    if not schedule_date:
        await message.answer("Не смог найти дату. Укажи её, например: 15.12.2026.")
        return
    if not lessons:
        await message.answer(
            f"Дата: {schedule_date.strftime('%d.%m.%Y')}\nУроки не найдены. "
            "Проверь, что время указано в формате 08:00–08:45."
        )
        return

    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute(
            """INSERT INTO pending_schedules (user_id, schedule_date, lessons_json, created_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(user_id, schedule_date) DO UPDATE SET
                 lessons_json = excluded.lessons_json,
                 created_at = excluded.created_at""",
            (
                message.from_user.id,
                schedule_date.isoformat(),
                json.dumps(lessons, ensure_ascii=False),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        await db.commit()

    preview = (
        f"<b>Проверь расписание:</b>\n"
        f"<b>Дата:</b> {schedule_date.strftime('%d.%m.%Y')}\n"
        f"<b>Найдено уроков:</b> {len(lessons)}\n\n"
    )
    for lesson in lessons:
        preview += (
            f"• {lesson['start']}–{lesson['end']}  "
            f"<b>{html.escape(lesson['subject'])}</b>\n"
        )
        details = []
        if lesson["teacher"]:
            details.append(html.escape(lesson["teacher"]))
        if lesson["room"]:
            details.append(f"каб. {html.escape(lesson['room'])}")
        if details:
            preview += f"  {' · '.join(details)}\n"
        preview += "\n"

    preview += (
        "Нажми «Подтвердить и добавить», чтобы сохранить этот день "
        "в твоём календаре. До подтверждения расписание не попадёт в подписку."
    )
    await message.answer(
        preview,
        parse_mode=ParseMode.HTML,
        reply_markup=confirmation_keyboard(schedule_date),
    )


@dp.callback_query(F.data.startswith("confirm:"))
async def confirm_schedule(callback: CallbackQuery):
    date_key = callback.data.split(":", 1)[1]
    try:
        schedule_date = date.fromisoformat(date_key)
    except ValueError:
        await callback.answer("Некорректная дата.", show_alert=True)
        return

    async with aiosqlite.connect(DATABASE_PATH) as db:
        cursor = await db.execute(
            "SELECT lessons_json FROM pending_schedules WHERE user_id = ? AND schedule_date = ?",
            (callback.from_user.id, date_key),
        )
        row = await cursor.fetchone()
        if not row:
            await callback.answer("Это расписание уже подтверждено или отменено.", show_alert=True)
            return
        lessons = json.loads(row[0])
        await db.execute(
            """INSERT INTO schedules (user_id, schedule_date, lessons_json, updated_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(user_id, schedule_date) DO UPDATE SET
                 lessons_json = excluded.lessons_json,
                 updated_at = excluded.updated_at""",
            (
                callback.from_user.id,
                date_key,
                json.dumps(lessons, ensure_ascii=False),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        await db.execute(
            "DELETE FROM pending_schedules WHERE user_id = ? AND schedule_date = ?",
            (callback.from_user.id, date_key),
        )
        await db.commit()

    token = await get_feed_token(callback.from_user.id)
    url = f"{PUBLIC_BASE_URL}/calendar/{token}.ics"
    await callback.answer("Расписание добавлено!")
    if callback.message:
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(
            f"✅ Расписание на {schedule_date.strftime('%d.%m.%Y')} добавлено в календарь.\n\n"
            "Если день не появился сразу, подожди обновления подписки Apple Calendar. "
            "Можно также открыть ссылку подписки заново.",
            reply_markup=subscription_keyboard(url),
        )

    all_schedules = await get_user_schedules(callback.from_user.id)
    ics_data = create_ics(all_schedules)
    file = BufferedInputFile(
        ics_data,
        filename=f"raspisanie_{schedule_date.strftime('%d_%m_%Y')}.ics",
    )
    if callback.message:
        await callback.message.answer_document(
            file,
            caption="Резервная копия календаря .ics — все подтверждённые дни.",
        )


@dp.callback_query(F.data.startswith("cancel:"))
async def cancel_schedule(callback: CallbackQuery):
    date_key = callback.data.split(":", 1)[1]
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute(
            "DELETE FROM pending_schedules WHERE user_id = ? AND schedule_date = ?",
            (callback.from_user.id, date_key),
        )
        await db.commit()
    await callback.answer("Добавление отменено.")
    if callback.message:
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer("❌ Расписание не добавлено в календарь.")

async def main():
    await init_db()
    app = web.Application()
    app.router.add_get("/health", health)
    app.router.add_get("/calendar/{token}.ics", calendar_feed)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info("HTTP server started on port %s", PORT)
    try:
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
