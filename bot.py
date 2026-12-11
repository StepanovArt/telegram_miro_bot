import asyncio
import datetime
import logging
import os
import re
import tempfile
import time
import urllib.parse
from collections import defaultdict, deque
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

load_dotenv()

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s %(message)s", level=logging.INFO)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Конфиг — падаем сразу, если что-то не задано
# ---------------------------------------------------------------------------

def _require(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise SystemExit(f"[FATAL] {name} не задан в .env")
    return val


TG_TOKEN       = _require("TG_TOKEN")
MIRO_TOKEN     = _require("MIRO_TOKEN")
MIRO_BOARD_ID  = _require("MIRO_BOARD_ID")
GEMINI_API_KEY = _require("GEMINI_API_KEY")
GEMINI_MODEL   = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash").strip()
# Время пользователя, а не сервера: VPS обычно живёт в UTC
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Dubai").strip())

_raw_ids = os.environ.get("ALLOWED_USER_IDS", "").strip()
if not _raw_ids:
    raise SystemExit("[FATAL] ALLOWED_USER_IDS не задан — бот не стартует")
try:
    ALLOWED_USER_IDS = [int(x.strip()) for x in _raw_ids.split(",") if x.strip()]
except ValueError:
    raise SystemExit("[FATAL] ALLOWED_USER_IDS содержит невалидные значения (нужны числа через запятую)")
if not ALLOWED_USER_IDS:
    raise SystemExit("[FATAL] ALLOWED_USER_IDS пуст — бот не стартует")

# ---------------------------------------------------------------------------
# Rate limiting: не более 60 сообщений в час
# ---------------------------------------------------------------------------

_RATE_LIMIT = 60
_message_times: dict[int, deque] = defaultdict(deque)


def _check_rate(user_id: int) -> bool:
    now = time.monotonic()
    dq = _message_times[user_id]
    while dq and now - dq[0] > 3600:
        dq.popleft()
    if len(dq) >= _RATE_LIMIT:
        return False
    dq.append(now)
    return True

# ---------------------------------------------------------------------------
# Дата из начала сообщения — правилами, без LLM
# ---------------------------------------------------------------------------

_RELATIVE = {"сегодня": 0, "today": 0, "завтра": 1, "tomorrow": 1, "послезавтра": 2}
_WEEKDAYS = {
    "пн": 0, "понедельник": 0, "mon": 0, "monday": 0,
    "вт": 1, "вторник": 1, "tue": 1, "tuesday": 1,
    "ср": 2, "среда": 2, "среду": 2, "wed": 2, "wednesday": 2,
    "чт": 3, "четверг": 3, "thu": 3, "thursday": 3,
    "пт": 4, "пятница": 4, "пятницу": 4, "fri": 4, "friday": 4,
    "сб": 5, "суббота": 5, "субботу": 5, "sat": 5, "saturday": 5,
    "вс": 6, "воскресенье": 6, "sun": 6, "sunday": 6,
}
_DDMM = re.compile(r"^\s*(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?\s*[:,—-]?\s*(.+)$", re.S)


def parse_date(text: str, today: datetime.date) -> tuple[datetime.date, str]:
    """«завтра: купить X», «пт купить X», «15.12 сдать X» → (дата, текст без даты). Иначе сегодня."""
    m = _DDMM.match(text)
    if m:
        day, month, year, rest = int(m[1]), int(m[2]), m[3], m[4].strip()
        y = int(year) + (2000 if year and len(year) == 2 else 0) if year else today.year
        try:
            d = datetime.date(y, month, day)
            if not year and d < today - datetime.timedelta(days=60):
                d = d.replace(year=y + 1)  # «05.01» в декабре — это следующий январь
            return d, rest
        except ValueError:
            return today, text
    parts = text.strip().split(maxsplit=1)
    if len(parts) == 2:
        word = parts[0].lower().strip(":,.—-")
        if word in _RELATIVE:
            return today + datetime.timedelta(days=_RELATIVE[word]), parts[1].strip()
        if word in _WEEKDAYS:
            ahead = (_WEEKDAYS[word] - today.weekday()) % 7  # тот же день недели = сегодня
            return today + datetime.timedelta(days=ahead), parts[1].strip()
    return today, text

# ---------------------------------------------------------------------------
# Miro: календарь — фрейм «Календарь · Декабрь 2026», день — прямоугольник с числом
# ---------------------------------------------------------------------------

_MONTHS = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
           "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
_API = f"https://api.miro.com/v2/boards/{urllib.parse.quote(MIRO_BOARD_ID, safe='')}"
_HEADERS = {"Authorization": f"Bearer {MIRO_TOKEN}", "Content-Type": "application/json"}
_CACHE_TTL = 300  # сетку месяца перечитываем раз в 5 минут
_calendar_cache: dict[tuple, tuple] = {}


def _miro(method: str, path: str, **kwargs) -> dict:
    resp = requests.request(method, _API + path, headers=_HEADERS, timeout=10, **kwargs)
    if not resp.ok:
        raise RuntimeError(f"Miro вернул {resp.status_code}: {resp.text[:300]}")
    return resp.json()


def _list_items(params: dict) -> list:
    items, cursor = [], None
    while True:
        page = _miro("GET", "/items", params={**params, "limit": 50, **({"cursor": cursor} if cursor else {})})
        items += page.get("data", [])
        cursor = page.get("cursor")
        if not cursor:
            return items


def _calendar(d: datetime.date):
    """(frame_id, {день: (left, top, w, h)}) или None, если календаря на месяц нет."""
    key = (d.year, d.month)
    cached = _calendar_cache.get(key)
    if cached and time.monotonic() - cached[0] < _CACHE_TTL:
        return cached[1]
    title = f"Календарь · {_MONTHS[d.month - 1]} {d.year}"
    frame = next((f for f in _list_items({"type": "frame"})
                  if (f.get("data", {}).get("title") or "").strip() == title), None)
    result = None
    if frame:
        cells = {}
        for s in _list_items({"type": "shape", "parent_item_id": frame["id"]}):
            text = re.sub(r"<[^>]+>", " ", s.get("data", {}).get("content") or "")
            m = re.match(r"\s*(\d{1,2})\b", text)
            if m:
                w, h = s["geometry"]["width"], s["geometry"]["height"]
                # позиция ребёнка фрейма — центр относительно левого верхнего угла фрейма
                cells[int(m[1])] = (s["position"]["x"] - w / 2, s["position"]["y"] - h / 2, w, h)
        result = (frame["id"], cells)
    _calendar_cache[key] = (time.monotonic(), result)
    return result


def _slot(left: float, top: float, n: int) -> tuple[float, float]:
    """Центр n-го стикера в ячейке: 3 в ряд, 2 ряда; седьмой и дальше — лесенкой поверх."""
    k, r, extra = n % 3, (n // 3) % 2, (n // 6) * 16
    return left + 78 + k * 132 + extra, top + 139 + r * 150 + extra


def _sticky(text: str, position: dict, parent_id: str = None) -> None:
    body = {
        "data": {"content": text, "shape": "square"},
        "style": {"fillColor": "light_yellow"},
        "position": position,
        "geometry": {"width": 120},
    }
    if parent_id:
        body["parent"] = {"id": parent_id}
    _miro("POST", "/sticky_notes", json=body)


def place(text: str) -> str:
    """Ставит стикер в ячейку дня; без календаря — во входящие. Возвращает ответ для чата."""
    now = datetime.datetime.now(TZ)
    day, text = parse_date(text, now.date())
    cal = _calendar(day)
    if cal and day.day in cal[1]:
        frame_id, cells = cal
        left, top, w, h = cells[day.day]
        inside = [s for s in _list_items({"type": "sticky_note", "parent_item_id": frame_id})
                  if left <= s["position"]["x"] <= left + w and top <= s["position"]["y"] <= top + h]
        x, y = _slot(left, top, len(inside))
        _sticky(text, {"x": x, "y": y}, frame_id)
        return f"📌 {day:%d.%m}" + (" (ячейка полная, положил сверху)" if len(inside) >= 6 else "")
    # Запасной путь: зона высадки слева, утренние выше, вечерние ниже
    seconds = now.hour * 3600 + now.minute * 60 + now.second
    _sticky(text, {"x": -2000 + (now.second - 30) * 5, "y": seconds / 30})
    return f"📌 Во входящие: нет календаря «{_MONTHS[day.month - 1]} {day.year}»"

# ---------------------------------------------------------------------------
# Gemini — транскрипция аудио
# ---------------------------------------------------------------------------

def _transcribe(audio_path: str) -> str:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=GEMINI_API_KEY)
    with open(audio_path, "rb") as f:
        audio_bytes = f.read()
    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=[
            types.Part.from_bytes(data=audio_bytes, mime_type="audio/ogg"),
            (
                "Transcribe this audio. Return ONLY the transcription as a single "
                "short line suitable for a sticky note. No preamble, no quotes, "
                "no formatting. If the audio contains a task, phrase it as a task. "
                "If the audio starts with a day (today, tomorrow, a weekday or a date), keep it at the start."
            ),
        ],
    )
    return response.text.strip()


async def _download_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str:
    # Два шага: getFile → скачивание по file_path (делает download_to_drive)
    tg_file = await context.bot.get_file(update.message.voice.file_id)
    tmp = tempfile.NamedTemporaryFile(suffix=".ogg", delete=False)
    tmp.close()
    await tg_file.download_to_drive(tmp.name)
    return tmp.name

# ---------------------------------------------------------------------------
# Хендлеры
# ---------------------------------------------------------------------------

async def handle_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Пиши или говори задачу — поставлю её в календарь на сегодня.\n"
        "Другой день: «завтра …», «пт …», «15.12 …»."
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not _check_rate(user.id):
        await update.message.reply_text("⚠️ Не долетело: слишком много сообщений, подожди немного (лимит 60/час)")
        return
    try:
        if update.message.voice:
            audio_path = await _download_voice(update, context)
            try:
                text = await asyncio.to_thread(_transcribe, audio_path)
                log.info("voice transcribed user=%s: %.80s", user.id, text)
            except Exception as e:
                log.warning("transcription failed user=%s: %s", user.id, e)
                text = "🎤 голосовое, транскрипция не удалась"
            finally:
                os.unlink(audio_path)
        else:
            text = update.message.text

        reply = await asyncio.to_thread(place, text)
        await update.message.reply_text(reply)
        log.info("sticky created user=%s %s: %.80s", user.id, reply, text)
    except Exception as e:
        log.exception("sticky creation failed user=%s", user.id)
        await update.message.reply_text(f"⚠️ Не долетело: {e}")

# ---------------------------------------------------------------------------
# Запуск
# ---------------------------------------------------------------------------

def main() -> None:
    app = Application.builder().token(TG_TOKEN).build()
    user_filter = filters.User(user_id=ALLOWED_USER_IDS)
    app.add_handler(CommandHandler("start", handle_start, filters=user_filter))
    app.add_handler(MessageHandler(
        (filters.TEXT & ~filters.COMMAND | filters.VOICE) & user_filter,
        handle_message,
    ))
    log.info("bot starting, allowed_users=%s tz=%s", ALLOWED_USER_IDS, TZ)
    app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
