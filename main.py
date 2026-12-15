import re
import logging
from datetime import datetime, date, time
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiogram.types import BufferedInputFile
from aiogram.enums import ParseMode

BOT_TOKEN = "9002275236:AAHORyBxoXedM-i3bxRCQkDg5lTGT-vth6Y"

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4,
    "мая": 5, "июня": 6, "июля": 7, "августа": 8,
    "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12
}

def parse_date(text: str):
    text_lower = text.lower()

    # 1. Формат: 14.12.2026 или 14/12/2026
    m = re.search(r'(\d{1,2})[./](\d{1,2})[./](\d{4})', text)
    if m:
        d, mo, y = map(int, m.groups())
        try:
            return date(y, mo, d)
        except:
            pass

    # 2. Формат: 18 декабря 2026 или 18 декабря
    m = re.search(r'(\d{1,2})\s+([а-яё]+)\s*(\d{4})?', text_lower)
    if m:
        d = int(m.group(1))
        month_name = m.group(2)
        year = int(m.group(3)) if m.group(3) else datetime.now().year

        if month_name in MONTHS:
            try:
                return date(year, MONTHS[month_name], d)
            except:
                pass

    return None

def parse_schedule(text: str):
    schedule_date = parse_date(text)
    if not schedule_date:
        return None, []

    lessons = []

    # Ищем все блоки вида: 9:50–10:30 ... название ... каб. XX
    # Более гибкий подход — ищем время + следующую информацию

    # Находим все времена
    time_pattern = r'(\d{1,2}):(\d{2})\s*[–-]\s*(\d{1,2}):(\d{2})'
    matches = list(re.finditer(time_pattern, text))

    for i, match in enumerate(matches):
        h1, m1, h2, m2 = map(int, match.groups())
        start_t = time(h1, m1)
        end_t = time(h2, m2)

        # Берём текст после этого времени до следующего времени (или конца)
        start_pos = match.end()
        end_pos = matches[i+1].start() if i + 1 < len(matches) else len(text)
        block = text[start_pos:end_pos]

        # Ищем кабинет
        room_match = re.search(r'каб\.?\s*([^\n,]+)', block, re.IGNORECASE)
        room = room_match.group(1).strip().rstrip(".") if room_match else ""

        # Ищем учителя (обычно строка с фамилией)
        teacher = ""
        teacher_match = re.search(r'([А-ЯЁ][а-яё]+\s+[А-ЯЁ]\.[А-ЯЁ]\.?)', block)
        if teacher_match:
            teacher = teacher_match.group(1).strip()

        # Ищем название предмета
        # Убираем эмодзи и лишнее
        clean_block = re.sub(r'[^\w\sа-яА-ЯёЁ·\.\-]', ' ', block)
        lines = [l.strip() for l in clean_block.split('\n') if l.strip()]

        subject = ""
        for line in lines:
            if "каб" in line.lower():
                continue
            if re.match(r'^[А-ЯЁа-яёA-Za-z\s\-]{3,40}$', line) and not re.search(r'\d', line):
                subject = line
                break

        # Запасной вариант — берём первую значимую строку
        if not subject:
            for line in lines:
                if len(line) > 3 and "каб" not in line.lower():
                    subject = re.sub(r'\s+', ' ', line).strip()
                    break

        if subject:
            lessons.append({
                "start": start_t,
                "end": end_t,
                "subject": subject,
                "teacher": teacher,
                "room": room
            })

    return schedule_date, lessons

def create_ics(schedule_date: date, lessons: list) -> bytes:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//School Schedule Bot//RU",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
    ]

    for i, les in enumerate(lessons):
        start_dt = datetime.combine(schedule_date, les["start"])
        end_dt = datetime.combine(schedule_date, les["end"])

        uid = f"school-{schedule_date.isoformat()}-{i}@helpingrasp"
        title = f"{les['subject']} · каб. {les['room']}" if les['room'] else les['subject']
        description = les['teacher'] if les['teacher'] else ""

        lines.extend([
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"DTSTAMP:{datetime.utcnow().strftime('%Y%m%dT%H%M%SZ')}",
            f"DTSTART:{start_dt.strftime('%Y%m%dT%H%M%S')}",
            f"DTEND:{end_dt.strftime('%Y%m%dT%H%M%S')}",
            f"SUMMARY:{title}",
            f"DESCRIPTION:{description}",
            "END:VEVENT",
        ])

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines).encode("utf-8")

@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer(
        "Привет! Пришли мне текст расписания (можно просто скопировать сообщение из школьного бота).\n\n"
        "Я разберу уроки и пришлю файл для календаря.",
        parse_mode=ParseMode.HTML
    )

@dp.message(F.text)
async def handle_schedule(message: types.Message):
    text = message.text

    schedule_date, lessons = parse_schedule(text)

    if not schedule_date:
        await message.answer(
            "Не смог найти дату в сообщении.\n"
            "Поддерживаются форматы:\n"
            "• 14.12.2026\n"
            "• 18 декабря\n"
            "• Пятница, 18 декабря"
        )
        return

    if not lessons:
        await message.answer(
            f"Дата найдена: <b>{schedule_date.strftime('%d.%m.%Y')}</b>\n\n"
            "Но уроки распознать не удалось. Пришли, пожалуйста, текст ещё раз или другой формат.",
            parse_mode=ParseMode.HTML
        )
        return

    # Превью
    preview = f"<b>Дата:</b> {schedule_date.strftime('%d.%m.%Y')}\n"
    preview += f"<b>Уроков:</b> {len(lessons)}\n\n"

    for les in lessons:
        preview += f"• {les['start'].strftime('%H:%M')}–{les['end'].strftime('%H:%M')}  <b>{les['subject']}</b>\n"
        info = []
        if les['teacher']:
            info.append(les['teacher'])
        if les['room']:
            info.append(f"каб. {les['room']}")
        if info:
            preview += f"  {' · '.join(info)}\n"
        preview += "\n"

    await message.answer(preview, parse_mode=ParseMode.HTML)

    ics_data = create_ics(schedule_date, lessons)
    file = BufferedInputFile(ics_data, filename=f"raspisanie_{schedule_date.strftime('%d_%m_%Y')}.ics")

    await message.answer_document(
        file,
        caption="Готово! Открой файл на iPhone → Добавить в календарь."
    )

async def main():
    await dp.start_polling(bot)

if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
