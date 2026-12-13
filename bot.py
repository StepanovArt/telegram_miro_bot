import asyncio
import datetime
import html
import json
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
from telegram import ReplyKeyboardRemove, Update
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
# Miro: календарь — фрейм «Календарь · Декабрь 2026», день — прямоугольник с числом,
# задача — текстовый пункт «• …» в ячейке дня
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


_FONT = 18          # кегль пункта
_LINE_H = 26        # высота строки при таком кегле
_CHARS_PER_LINE = 34
_GAP = 8            # зазор между пунктами
_PAD = 20           # отступ от края ячейки
_FIRST_TOP = 60     # первый пункт — под числом дня


def _height(text: str) -> float:
    """Оценка высоты текста до того, как Miro его отрисует."""
    lines = sum(max(1, -(-len(part) // _CHARS_PER_LINE)) for part in text.split("\n"))
    return lines * _LINE_H + 10


def _bullet(text: str, left: float, top: float, width: float, parent_id: str = None) -> None:
    """Пункт «• текст»: левый верхний угол в (left, top). Miro ставит по центру, поэтому
    сначала оцениваем высоту, а после создания подвигаем на реальную."""
    content = "• " + html.escape(text.strip())
    est = _height(content)
    body = {
        "data": {"content": f"<p>{content}</p>"},
        "style": {"fontSize": str(_FONT), "textAlign": "left", "color": "#1a1a1a"},
        "position": {"x": left + width / 2, "y": top + est / 2},
        "geometry": {"width": width},
    }
    if parent_id:
        body["parent"] = {"id": parent_id}
    item = _miro("POST", "/texts", json=body)
    real = (item.get("geometry") or {}).get("height")
    if real and abs(real - est) > 2:
        _miro("PATCH", f"/texts/{item['id']}", json={"position": {"x": left + width / 2, "y": top + real / 2}})


def _bottom(item: dict) -> float:
    g = item.get("geometry") or {}
    h = g.get("height") or _height(re.sub(r"<[^>]+>", "", item.get("data", {}).get("content") or ""))
    return item["position"]["y"] + h / 2


def place(text: str, now: datetime.datetime) -> str:
    """Ставит пункт в ячейку дня под последним; без календаря — во входящие. Возвращает строку для чата."""
    day, text = parse_date(text, now.date())
    cal = _calendar(day)
    if cal and day.day in cal[1]:
        frame_id, cells = cal
        left, top, w, h = cells[day.day]
        # Журнал дня от бота-коуча («✓ …», «↻ …», «✎ …») прижат к низу ячейки — его не считаем
        inside = [t for t in _list_items({"type": "text", "parent_item_id": frame_id})
                  if left <= t["position"]["x"] <= left + w and top <= t["position"]["y"] <= top + h
                  and not re.sub(r"<[^>]+>", "", t.get("data", {}).get("content") or "").lstrip().startswith(("✓", "↻", "✎"))]
        y = max([top + _FIRST_TOP] + [_bottom(t) + _GAP for t in inside])
        _bullet(text, left + _PAD, y, w - 2 * _PAD, frame_id)
        full = " (ячейка переполнена)" if y + _LINE_H > top + h else ""
        return f"📌 {day:%d.%m} · {text}{full}"
    # Запасной путь: зона высадки слева, утренние выше, вечерние ниже
    seconds = now.hour * 3600 + now.minute * 60 + now.second
    _bullet(text, -2200, seconds / 30, 400)
    return f"📌 Во входящие ({_MONTHS[day.month - 1]} {day.year} без календаря) · {text}"

# ---------------------------------------------------------------------------
# Gemini — транскрипция аудио
# ---------------------------------------------------------------------------

_SPLIT_PROMPT = (
    "This is a voice note in Russian or English with one or more tasks. Return ONLY JSON: "
    "{\"transcript\": \"...\", \"tasks\": [\"...\"]}.\n"
    "transcript: what the speaker said, word for word, without filler words (э, ну, типа, um) "
    "and without false starts: when the speaker breaks off a word and restarts, keep only the finished word. "
    "Change a word only if it was clearly misheard and the context makes the intended word obvious.\n"
    "tasks: one string per task, even if several tasks are in one sentence. Keep the speaker's own words "
    "and the full meaning: what to do, with whom, about what. Drop only lead-ins like «мне надо», «нужно», "
    "\"I need to\". Do not summarize, guess or add anything. If the speaker names a day for a task "
    "(today, tomorrow, a weekday, or a date like 15.12), put that day word at the start of that task, "
    "e.g. \"завтра позвонить Марио\"."
)


def _voice_tasks(audio_path: str) -> tuple[list[str], str]:
    """Голосовое → (задачи, расшифровка). Gemini расшифровывает и делит на пункты."""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=GEMINI_API_KEY)
    with open(audio_path, "rb") as f:
        audio_bytes = f.read()
    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=[types.Part.from_bytes(data=audio_bytes, mime_type="audio/ogg"), _SPLIT_PROMPT],
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    return split_tasks(response.text)


def split_tasks(raw: str) -> tuple[list[str], str]:
    """Ответ модели → (задачи, расшифровка). Не JSON — режем по строкам, чтобы мысль не потерялась."""
    transcript = ""
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            transcript = str(data.get("transcript") or "").strip()
            data = data.get("tasks") or ([transcript] if transcript else [])
        tasks = [str(t).strip() for t in (data if isinstance(data, list) else [data])]
    except (json.JSONDecodeError, TypeError):
        tasks = [line.strip(" -•*\t") for line in raw.splitlines()]
    return [t for t in tasks if t] or [raw.strip()], transcript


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

# Старая версия бота оставила в Telegram клавиатуру «📋 Miro / 📓 Notion».
# Telegram держит её, пока бот сам не пришлёт команду убрать, поэтому убираем в каждом ответе.
_NO_KEYBOARD = ReplyKeyboardRemove()
_OLD_BUTTONS = {"📋 Miro", "📓 Notion"}


async def handle_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Пиши или говори задачи — поставлю их пунктами в календарь на сегодня.\n"
        "В голосовом можно сразу несколько задач.\n"
        "Другой день: «завтра …», «пт …», «15.12 …».",
        reply_markup=_NO_KEYBOARD,
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not _check_rate(user.id):
        await update.message.reply_text("⚠️ Не долетело: слишком много сообщений, подожди немного (лимит 60/час)",
                                        reply_markup=_NO_KEYBOARD)
        return
    if update.message.text in _OLD_BUTTONS:  # нажатие старой кнопки — не задача
        await update.message.reply_text("Кнопки убраны, просто пиши задачу.", reply_markup=_NO_KEYBOARD)
        return
    try:
        transcript = ""
        if update.message.voice:
            audio_path = await _download_voice(update, context)
            try:
                tasks, transcript = await asyncio.to_thread(_voice_tasks, audio_path)
                log.info("voice split user=%s: %d tasks", user.id, len(tasks))
            except Exception as e:
                log.warning("transcription failed user=%s: %s", user.id, e)
                tasks = ["🎤 голосовое, транскрипция не удалась"]
            finally:
                os.unlink(audio_path)
        else:
            tasks = [update.message.text]  # с клавиатуры — как есть, одним пунктом

        now = datetime.datetime.now(TZ)
        lines = []
        for task in tasks:  # по очереди: каждый следующий пункт встаёт под предыдущим
            lines.append(await asyncio.to_thread(place, task, now))
        if transcript:  # видно, что услышала модель: ошибка в расшифровке или в делении на задачи
            lines.append(f"\n🎤 {transcript}")
        await update.message.reply_text("\n".join(lines), reply_markup=_NO_KEYBOARD)
        log.info("bullets created user=%s n=%d", user.id, len(lines))
    except Exception as e:
        log.exception("bullet creation failed user=%s", user.id)
        await update.message.reply_text(f"⚠️ Не долетело: {e}", reply_markup=_NO_KEYBOARD)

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
