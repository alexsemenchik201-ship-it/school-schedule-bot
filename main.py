import re
import logging
from datetime import datetime, date, time, timedelta
from io import BytesIO

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiogram.types import BufferedInputFile
from aiogram.enums import ParseMode

# ================== НАСТРОЙКИ ==================
BOT_TOKEN = "9002275236:AAHORyBxoXedM-i3bxRCQkDg5lTGT-vth6Y"  # твой токен
# ===============================================

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

def parse_schedule(text: str):
    """Парсит текст расписания и возвращает (date, list of lessons)"""
    text = text.replace("–", "-").replace("—", "-").replace("·", "·")
    
    # Ищем дату
    date_match = re.search(
        r'(?:Пн|Вт|Ср|Чт|Пт|Сб|Вс)[а-я]*[.,]?\s*(\d{1,2})[./](\d{1,2})[./](\d{4})',
        text, re.IGNORECASE
    )
    if not date_match:
        date_match = re.search(r'(\d{1,2})[./](\d{1,2})[./](\d{4})', text)
    
    if not date_match:
        return None, []
    
    day, month, year = map(int, date_match.groups())
    try:
        schedule_date = date(year, month, day)
    except:
        return None, []
    
    lessons = []
    
    # Разбиваем на блоки уроков
    lesson_blocks = re.split(r'(?=\d+-й урок)', text)
    
    for block in lesson_blocks:
        if not re.search(r'\d+-й урок', block):
            continue
            
        # Время
        time_match = re.search(
            r'(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})',
            block
        )
        if not time_match:
            continue
            
        h1, m1, h2, m2 = map(int, time_match.groups())
        start_t = time(h1, m1)
        end_t = time(h2, m2)
        
        # Проверяем подгруппы
        if "Подгруппы" in block or "подгруппы" in block:
            # Ищем все предметы в подгруппах
            # Паттерн: Название предмета \n Учитель · каб. XX
            sub_matches = re.findall(
                r'(?:🇬🇧|🇺🇸|🇬🇧)?\s*([А-Яа-яЁёA-Za-z\s\-]+?)\n\s*([А-Яа-яЁёA-Za-z\.\s]+?)\s*[·.]\s*каб\.?\s*([^\n]+)',
                block
            )
            
            if not sub_matches:
                # запасной вариант
                sub_matches = re.findall(
                    r'([А-Яа-яЁё\s]{3,40}?)\n\s*([А-Яа-яЁёA-Za-z\.\s]+?)\s*[·.]\s*каб\.?\s*([^\n,]+)',
                    block
                )
            
            for subj, teacher, room in sub_matches:
                subj = subj.strip()
                teacher = teacher.strip()
                room = room.strip().rstrip(".")
                if len(subj) > 2:
                    lessons.append({
                        "start": start_t,
                        "end": end_t,
                        "subject": subj,
                        "teacher": teacher,
                        "room": room
                    })
        else:
            # Обычный урок
            # Ищем предмет
            subject_match = re.search(
                r'(?:урок\s*[·.]\s*\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2}\s*\n)(.*?)(?:\n|$)',
                block, re.DOTALL
            )
            
            # Более простой способ
            lines = [l.strip() for l in block.split("\n") if l.strip()]
            
            subject = None
            teacher = ""
            room = ""
            
            for i, line in enumerate(lines):
                if re.search(r'\d+-й урок', line):
                    continue
                if "каб" in line.lower() or "·" in line:
                    # Это строка с учителем и кабинетом
                    t_match = re.search(r'(.+?)\s*[·.]\s*каб\.?\s*(.+)', line, re.IGNORECASE)
                    if t_match:
                        teacher = t_match.group(1).strip()
                        room = t_match.group(2).strip().rstrip(".")
                elif not subject and len(line) > 2 and not line.startswith("Подгрупп"):
                    # Вероятно предмет
                    clean = re.sub(r'[🇬🇧🇺🇸🔬🧮📐]', '', line).strip()
                    if clean and not re.match(r'^\d', clean):
                        subject = clean
            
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
    """Создаёт .ics файл"""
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
        "Привет! Я помогу добавить школьное расписание в календарь.\n\n"
        "Просто <b>скопируй текст</b> расписания из школьного бота и отправь мне.\n\n"
        "Я разберу уроки и пришлю файл .ics — открой его на iPhone, и уроки добавятся в календарь.",
        parse_mode=ParseMode.HTML
    )

@dp.message(F.text)
async def handle_schedule(message: types.Message):
    text = message.text
    
    schedule_date, lessons = parse_schedule(text)
    
    if not schedule_date or not lessons:
        await message.answer(
            "Не удалось разобрать расписание.\n\n"
            "Убедись, что в тексте есть дата (например 14.12.2026) и уроки с временем.\n"
            "Лучше всего просто скопировать сообщение из школьного бота целиком."
        )
        return
    
    # Показываем, что распознали
    preview = f"<b>Дата:</b> {schedule_date.strftime('%d.%m.%Y')}\n\n"
    preview += f"<b>Найдено уроков:</b> {len(lessons)}\n\n"
    
    for les in lessons:
        preview += f"• {les['start'].strftime('%H:%M')}–{les['end'].strftime('%H:%M')}  <b>{les['subject']}</b>\n"
        if les['teacher'] or les['room']:
            preview += f"  {les['teacher']} · каб. {les['room']}\n"
        preview += "\n"
    
    await message.answer(preview, parse_mode=ParseMode.HTML)
    
    # Создаём и отправляем ics
    ics_data = create_ics(schedule_date, lessons)
    file = BufferedInputFile(ics_data, filename=f"raspisanie_{schedule_date.strftime('%d_%m_%Y')}.ics")
    
    await message.answer_document(
        file,
        caption="Готово! Открой этот файл на iPhone → «Добавить» → уроки появятся в календаре."
    )

async def main():
    await dp.start_polling(bot)

if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
