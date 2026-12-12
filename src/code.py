import os
import re
import difflib
import hashlib
import secrets
from html import escape as html_escape
import datetime
import requests
import telebot
import sqlite3
import json
import threading
import time
import logging
from pathlib import Path
from openai import OpenAI
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton, BotCommand
from icalendar import Calendar, Event
from flask import Flask, Response, abort

# === ЛОГИРОВАНИЕ ===
logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s - %(levelname)s - %(message)s',
                    handlers=[logging.FileHandler("bot.log", encoding='utf-8'), logging.StreamHandler()])
logger = logging.getLogger(__name__)

# === КОНФИГУРАЦИЯ ===
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_IDS_RAW = os.getenv("ADMIN_IDS", "1362280774")
ADMIN_IDS = [x.strip() for x in ADMIN_IDS_RAW.split(",") if x.strip()]
LAB_IDS_RAW = os.getenv("LAB_IDS", "")
LAB_IDS = [x.strip() for x in LAB_IDS_RAW.split(",") if x.strip()]
AI_API_KEY = os.getenv("AI_API_KEY")
AI_BASE_URL = os.getenv("AI_BASE_URL", "https://routerai.ru/api/v1")
AI_MODEL = os.getenv("AI_MODEL", "google/gemini-3.1-flash-lite-preview")

if AI_API_KEY:
    ai_client = OpenAI(api_key=AI_API_KEY, base_url=AI_BASE_URL)
else:
    ai_client = None
    logger.warning("AI_API_KEY не найден. ИИ-функции отключены.")

if not BOT_TOKEN:
    raise ValueError("Токен бота не найден!")

class CrashHandler(telebot.ExceptionHandler):
    def handle(self, exception):
        logger.error(f"Ошибка: {exception}")
        return True

bot = telebot.TeleBot(BOT_TOKEN, exception_handler=CrashHandler())

def _wrap_md_fallback(orig_func):
    def wrapper(*args, **kwargs):
        try:
            return orig_func(*args, **kwargs)
        except Exception as e:
            if "can't parse entities" in str(e) and kwargs.get('parse_mode'):
                kwargs['parse_mode'] = None
                try:
                    return orig_func(*args, **kwargs)
                except Exception as e2:
                    logger.error(f"Fallback не удался: {e2}")
                    raise
            raise
    return wrapper

bot.edit_message_text = _wrap_md_fallback(bot.edit_message_text)
bot.send_message = _wrap_md_fallback(bot.send_message)
bot.reply_to = _wrap_md_fallback(bot.reply_to)

def edit_or_send(cid, mid, text, **kwargs):
    if mid:
        try:
            bot.edit_message_text(text, cid, mid, **kwargs)
            return
        except Exception:
            pass
    bot.send_message(cid, text, **kwargs)

PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip('/')
if not PUBLIC_BASE_URL:
    logger.warning("PUBLIC_BASE_URL не задан. Ссылки на календарь будут недоступны.")
app = Flask(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
SCRIPTS_DIR = BASE_DIR / "scripts"
DOCS_DIR = BASE_DIR / "docs"

PERSISTENT_DIR = os.getenv("PERSISTENT_DIR", "/data")
if os.path.exists(PERSISTENT_DIR):
    DB_FILE = os.path.join(PERSISTENT_DIR, "users.db")
else:
    DB_FILE = str(BASE_DIR / "users.db")

TYPE_EMOJI = {
    "LECTURE": "🔴", "PRACTICE": "🔵", "LABORATORY": "🔵",
    "SEMINAR": "🟡", "EXAM": "🎓", "CONTROL_WORK": "📝", "CONSULTATION": "🟣"
}
TYPE_RU = {
    "LECTURE": "Лекция", "PRACTICE": "Практика", "LABORATORY": "Лабораторная работа",
    "SEMINAR": "Семинар", "EXAM": "Экзамен", "CONTROL_WORK": "Контрольная работа",
    "CONSULTATION": "Консультация"
}
TYPE_RU_SHORT = {
    "LECTURE": "Лекция", "PRACTICE": "Практика", "LABORATORY": "Практика",
    "SEMINAR": "Семинар", "EXAM": "Экзамен", "CONTROL_WORK": "К/Р", "CONSULTATION": "Консульт."
}

# Порядковые номера пар → время
PAIR_TIMES = {
    1: ("08:45", "10:20"), 2: ("10:35", "12:10"), 3: ("12:25", "14:00"),
    4: ("14:15", "15:50"), 5: ("16:05", "17:40"), 6: ("18:00", "19:35"),
    7: ("19:45", "21:20"),
}
PAIR_ALIASES = {
    "первая": 1, "1": 1, "вторая": 2, "2": 2, "третья": 3, "3": 3,
    "четвертая": 4, "четвёртая": 4, "4": 4, "пятая": 5, "5": 5,
    "шестая": 6, "6": 6, "седьмая": 7, "7": 7,
}

BUILDING_ALIASES = {
    # Длинные ключи первыми, чтобы "13" не матчился как "1" через подстроку
    "ниибб": "13 корпус", "13": "13 корпус",
    "гк": "1 корпус", "главный": "1 корпус", "первый": "1 корпус", "1": "1 корпус",
    "химкорпус": "6 корпус", "химический": "6 корпус", "шестой": "6 корпус", "6": "6 корпус",
    "философский": "4 корпус", "юристы": "4 корпус", "четвертый": "4 корпус", "4": "4 корпус",
}

# ID кафедральных групп (биофак, 3-4 курс, группы *02*)
DEPT_GROUP_SUFFIXES = ["02"]

SESSION_TYPES = ("EXAM", "CONTROL_WORK")
TOMSK_UTC_OFFSET_HOURS = 7
TOMSK_OFFSET = datetime.timedelta(hours=TOMSK_UTC_OFFSET_HOURS)

user_data = {}
user_state = {}

ALL_GROUPS, GROUP_NAMES, ALL_TEACHERS, TEACHER_NAMES, DEPT_TEACHERS = {}, {}, {}, {}, {}

def load_databases():
    global ALL_GROUPS, GROUP_NAMES, ALL_TEACHERS, TEACHER_NAMES
    try:
        with open(DATA_DIR / "all_groups.json", "r", encoding="utf-8") as f:
            ALL_GROUPS = json.load(f)
            GROUP_NAMES = {v: k for k, v in ALL_GROUPS.items()}
    except: pass
    try:
        with open(DATA_DIR / "all_teachers.json", "r", encoding="utf-8") as f:
            ALL_TEACHERS = json.load(f)
            TEACHER_NAMES = {v: k for k, v in ALL_TEACHERS.items()}
    except: pass

def load_dept_teachers():
    global DEPT_TEACHERS
    try:
        with open(DATA_DIR / "dept_teachers.json", "r", encoding="utf-8") as f:
            DEPT_TEACHERS = json.load(f)
    except Exception as e:
        logger.warning(f"dept_teachers.json ?? ????????: {e}")
        DEPT_TEACHERS = {}

def is_dept_group(group_name):
    """Является ли группа кафедральной (биофак, 3-4 курс, *02*)."""
    for suffix in DEPT_GROUP_SUFFIXES:
        if group_name.endswith(suffix):
            return True
    return False

def get_entity_info(entity_id):
    if entity_id in GROUP_NAMES: return "group", GROUP_NAMES[entity_id]
    if entity_id in TEACHER_NAMES: return "teacher", TEACHER_NAMES[entity_id]
    if entity_id in DEPT_TEACHERS.values():
        for k, v in DEPT_TEACHERS.items():
            if v == entity_id: return "teacher", k
    return "group", "Неизвестно"

def shorten_name(name):
    if not name:
        return ""
    parts = str(name).strip().split()
    if len(parts) >= 3:
        return f"{parts[0]} {parts[1][0]}.{parts[2][0]}."
    if len(parts) == 2:
        return f"{parts[0]} {parts[1][0]}."
    return str(name).strip()

def stable_id(text):
    return hashlib.md5(str(text).encode('utf-8')).hexdigest()[:12]

def safe_md(text):
    if text is None: return ""
    text = str(text)
    for ch in ['_', '*', '`', '[']:
        text = text.replace(ch, '\\' + ch)
    return text

def parse_room_number(name):
    if not name:
        return ""
    sname = str(name).strip()
    # Prefer explicit room number like "ауд. 208" / "208" / "208а"
    m = re.search(r'(?:\b\u0430\u0443\u0434\.?\s*)?(\d+[A-Za-z\u0410-\u042f\u0430-\u044f\u0401\u0451]?(?:[\/\-]\d+[A-Za-z\u0410-\u042f\u0430-\u044f\u0401\u0451]?)?)', sname, flags=re.IGNORECASE)
    if m:
        return m.group(1)
    m = re.match(r'^(\S+)', sname)
    return m.group(1) if m else sname

def parse_pair_time(text):
    """Распознать время из строки: '14:00-16:00', '14:00 16:00', 'первая пара' и др."""
    if not text:
        return None
    raw = str(text).strip().lower()
    # Сначала явный диапазон/два времени, чтобы "14:30-16:05" не матчило алиас "1"
    m = re.search(r'(\d{1,2}:\d{2})\s*[-\u2013\u2014]\s*(\d{1,2}:\d{2})', raw)
    if m:
        return m.group(1), m.group(2)
    times = re.findall(r'\d{1,2}:\d{2}', raw)
    if len(times) >= 2:
        return times[0], times[1]
    # Названные номера пар / цифра пары
    for alias, num in PAIR_ALIASES.items():
        alias_l = str(alias).lower().strip()
        if not alias_l:
            continue
        if alias_l.isdigit():
            # "1 пара", "пара 1", или просто "1"
            if re.search(rf'(?:\b\u043f\u0430\u0440\u0430\s*{re.escape(alias_l)}\b|\b{re.escape(alias_l)}\s*(?:-?\s*(?:\u044f|\u0439)?\s*)\u043f\u0430\u0440\u0430\b)', raw):
                return PAIR_TIMES.get(num)
            if raw == alias_l:
                return PAIR_TIMES.get(num)
        else:
            if alias_l in raw:
                return PAIR_TIMES.get(num)
    # Одна цифра 1-7 как номер пары только в контексте слова "пара"
    m = re.search(r'\b([1-7])\b', raw)
    if m and ('\u043f\u0430\u0440' in raw or len(raw) <= 2):
        return PAIR_TIMES.get(int(m.group(1)))
    return None

def init_db():
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute("PRAGMA journal_mode=WAL")

        conn.execute('''CREATE TABLE IF NOT EXISTS users (
                        user_id INTEGER PRIMARY KEY,
                        group_id TEXT, subgroup TEXT, excluded TEXT)''')
        for col, col_type, default in [
            ("short_fio", "INTEGER", "0"), ("reminder", "INTEGER", "0"),
            ("auto_day", "INTEGER", "6"), ("auto_time", "INTEGER", "13"),
            ("digest_enabled", "INTEGER", "0"), ("digest_time", "INTEGER", "8"),
            ("calendar_token", "TEXT", "NULL")
        ]:
            try: conn.execute(f"ALTER TABLE users ADD COLUMN {col} {col_type} DEFAULT {default}")
            except: pass

        conn.execute('''CREATE TABLE IF NOT EXISTS overrides (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER,
                        target_date TEXT, action TEXT, old_subject TEXT,
                        new_subject TEXT, new_time TEXT, new_loc TEXT,
                        new_type TEXT, new_teacher TEXT, old_time TEXT,
                        week_end TEXT)''')
        for col in ["new_type", "new_teacher", "old_time", "week_end"]:
            try: conn.execute(f"ALTER TABLE overrides ADD COLUMN {col} TEXT")
            except: pass

        conn.execute('''CREATE TABLE IF NOT EXISTS snapshots (
                        user_id INTEGER, ev_key TEXT, title TEXT,
                        ev_date TEXT, ev_time TEXT, loc TEXT, type TEXT,
                        PRIMARY KEY (user_id, ev_key))''')
        try: conn.execute("ALTER TABLE snapshots ADD COLUMN type TEXT")
        except: pass

        conn.execute('''CREATE TABLE IF NOT EXISTS extra_sources (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER, source_entity_id TEXT,
                        source_label TEXT, subject TEXT)''')

        conn.execute('''CREATE TABLE IF NOT EXISTS roles (
                        user_id     INTEGER PRIMARY KEY,
                        role        TEXT    NOT NULL DEFAULT 'student',
                        verified    INTEGER NOT NULL DEFAULT 0,
                        verified_by INTEGER,
                        full_name   TEXT,
                        dept        TEXT,
                        group_id    TEXT,
                        created_at  TEXT    DEFAULT (datetime('now'))
                    )''')
        try: conn.execute("ALTER TABLE roles ADD COLUMN group_id TEXT")
        except: pass

        conn.execute('''INSERT OR IGNORE INTO roles (user_id, role, verified)
                        SELECT user_id, 'student', 1 FROM users''')
        for lab_id in LAB_IDS:
            try:
                conn.execute('''INSERT OR REPLACE INTO roles (user_id, role, verified, verified_by)
                                VALUES (?, 'lab_staff', 1, ?)''', (int(lab_id), int(lab_id)))
            except: pass
        for adm_id in ADMIN_IDS:
            try:
                aid = int(adm_id)
                conn.execute('''INSERT INTO roles (user_id, role, verified, verified_by)
                                VALUES (?, 'admin', 1, ?)
                                ON CONFLICT(user_id) DO UPDATE SET
                                    role='admin',
                                    verified=1,
                                    verified_by=COALESCE(roles.verified_by, excluded.verified_by)''', (aid, aid))
            except: pass

        conn.execute('''CREATE TABLE IF NOT EXISTS group_overrides (
                        id          INTEGER PRIMARY KEY AUTOINCREMENT,
                        created_by  INTEGER,
                        group_id    TEXT,
                        target_date TEXT,
                        action      TEXT,
                        old_subject TEXT,
                        old_time    TEXT,
                        new_subject TEXT,
                        new_time    TEXT,
                        new_loc     TEXT,
                        new_type    TEXT,
                        new_teacher TEXT,
                        week_end    TEXT,
                        created_at  TEXT DEFAULT (datetime('now'))
                    )''')
        # Миграция: добавляем week_end в существующие таблицы
        try:
            conn.execute("ALTER TABLE group_overrides ADD COLUMN week_end TEXT")
        except: pass

        conn.execute('''CREATE TABLE IF NOT EXISTS lab_schedule (
                        id          INTEGER PRIMARY KEY AUTOINCREMENT,
                        lab_user_id INTEGER,
                        week_start  TEXT,
                        day_of_week INTEGER,
                        time_from   TEXT,
                        time_to     TEXT,
                        is_absent   INTEGER DEFAULT 0,
                        note        TEXT
                    )''')

        conn.execute('''CREATE TABLE IF NOT EXISTS rooms (
                        room_id       TEXT PRIMARY KEY,
                        room_name     TEXT,
                        building_id   TEXT,
                        building_name TEXT
                    )''')

        conn.execute('''CREATE TABLE IF NOT EXISTS dept_todo (
                        id          INTEGER PRIMARY KEY AUTOINCREMENT,
                        created_by  INTEGER,
                        text        TEXT,
                        done        INTEGER DEFAULT 0,
                        created_at  TEXT DEFAULT (datetime('now')),
                        done_at     TEXT,
                        done_by     INTEGER
                    )''')

        conn.execute('''CREATE TABLE IF NOT EXISTS lab_bookings (
                        id          INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id     INTEGER,
                        group_id    TEXT,
                        date        TEXT,
                        time_from   TEXT,
                        time_to     TEXT,
                        note        TEXT,
                        created_at  TEXT DEFAULT (datetime('now'))
                    )''')

# === РОЛИ ===
def get_role(user_id):
    with sqlite3.connect(DB_FILE) as conn:
        row = conn.execute(
            "SELECT role, verified, group_id FROM roles WHERE user_id=?", (user_id,)
        ).fetchone()
    if not row: return None, False, None
    return row[0], bool(row[1]), row[2]

def set_role(user_id, role, verified=False, verified_by=None, full_name=None, dept=None, group_id=None):
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute('''INSERT OR REPLACE INTO roles
                        (user_id, role, verified, verified_by, full_name, dept, group_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?)''',
                     (user_id, role, int(verified), verified_by, full_name, dept, group_id))

def is_lab_or_admin(user_id):
    role, verified, _ = get_role(user_id)
    return role in ('lab_staff', 'admin') and verified

def is_verified_teacher(user_id):
    role, verified, _ = get_role(user_id)
    return role == 'teacher' and verified

def can_make_group_override(user_id):
    role, verified, _ = get_role(user_id)
    return role in ('lab_staff', 'admin', 'teacher', 'headman') and verified

def get_pending_verifications():
    with sqlite3.connect(DB_FILE) as conn:
        return conn.execute(
            '''SELECT user_id, role, full_name, group_id, created_at
               FROM roles WHERE verified=0 AND role IN ('teacher','headman')
               ORDER BY created_at'''
        ).fetchall()

def notify_labs_about_verification(uid, role, full_name, group_id=None):
    try:
        chat = bot.get_chat(uid)
        tg_name = f"@{chat.username}" if chat.username else f"ID: {uid}"
    except: tg_name = f"ID: {uid}"
    role_ru = "преподавателя" if role == "teacher" else "старосты"
    extra = f"\nГруппа: {GROUP_NAMES.get(group_id, group_id)}" if group_id else ""
    text = f"Новая заявка {role_ru}:\n\n{full_name}\n{tg_name}{extra}"
    kb = InlineKeyboardMarkup()
    kb.row(
        InlineKeyboardButton("Подтвердить", callback_data=f"verif_ok_{uid}"),
        InlineKeyboardButton("Отклонить",   callback_data=f"verif_no_{uid}")
    )
    with sqlite3.connect(DB_FILE) as conn:
        verifiers = conn.execute(
            "SELECT user_id FROM roles WHERE role IN ('lab_staff','admin') AND verified=1"
        ).fetchall()
    for (vid,) in verifiers:
        try: bot.send_message(vid, text, reply_markup=kb)
        except Exception as e: logger.warning(f"Не удалось уведомить верификатора {vid}: {e}")

def notify_group_students(group_id, text):
    with sqlite3.connect(DB_FILE) as conn:
        rows = conn.execute("SELECT user_id FROM users WHERE group_id=?", (group_id,)).fetchall()
    for (uid,) in rows:
        try: bot.send_message(uid, text); time.sleep(0.05)
        except: pass

# === ПОЛЬЗОВАТЕЛЬСКИЕ ДАННЫЕ ===
def get_user_settings(user_id):
    with sqlite3.connect(DB_FILE) as conn:
        row = conn.execute('''SELECT group_id, subgroup, excluded, short_fio,
                               auto_day, auto_time, digest_enabled, digest_time
                               FROM users WHERE user_id=?''', (user_id,)).fetchone()
    if row:
        raw_sub = row[1]
        try:
            subs = json.loads(raw_sub) if raw_sub else []
            if not isinstance(subs, list): subs = [str(raw_sub)]
        except: subs = [str(raw_sub)] if raw_sub else []
        return {
            "entity_id": row[0], "subgroups": subs,
            "excluded": set(json.loads(row[2])) if row[2] else set(),
            "short_fio": bool(row[3]),
            "auto_day": int(row[4] if row[4] is not None else 6),
            "auto_time": int(row[5] if row[5] is not None else 13),
            "digest_enabled": int(row[6] if row[6] is not None else 0),
            "digest_time": int(row[7] if row[7] is not None else 8),
        }
    return None

def save_user_settings(user_id, settings):
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute('''INSERT OR REPLACE INTO users
                        (user_id, group_id, subgroup, excluded, short_fio, reminder,
                         auto_day, auto_time, digest_enabled, digest_time)
                        VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?)''',
                     (user_id, settings['entity_id'], json.dumps(settings.get('subgroups', [])),
                      json.dumps(list(settings['excluded'])),
                      int(settings.get('short_fio', False)),
                      settings.get('auto_day', 6), settings.get('auto_time', 13),
                      int(settings.get('digest_enabled', 0)), settings.get('digest_time', 8)))
        conn.execute('''INSERT OR IGNORE INTO roles (user_id, role, verified)
                        VALUES (?, 'student', 1)''', (user_id,))

def get_calendar_token(cid):
    with sqlite3.connect(DB_FILE) as conn:
        row = conn.execute("SELECT calendar_token FROM users WHERE user_id=?", (cid,)).fetchone()
    return row[0] if row and row[0] else None

def get_user_by_calendar_token(token):
    with sqlite3.connect(DB_FILE) as conn:
        row = conn.execute("SELECT user_id FROM users WHERE calendar_token=?", (token,)).fetchone()
    return row[0] if row else None

def get_or_create_calendar_token(cid):
    token = get_calendar_token(cid)
    if not token:
        token = secrets.token_urlsafe(24)
        with sqlite3.connect(DB_FILE) as conn:
            conn.execute("UPDATE users SET calendar_token=? WHERE user_id=?", (token, cid))
    return token

def regenerate_calendar_token(cid):
    token = secrets.token_urlsafe(24)
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute("UPDATE users SET calendar_token=? WHERE user_id=?", (token, cid))
    return token

def db_add_extra_source(cid, entity_id, label, subject):
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute("INSERT INTO extra_sources (user_id, source_entity_id, source_label, subject) VALUES (?,?,?,?)",
                      (cid, entity_id, label, subject))

def db_get_extra_sources(cid):
    with sqlite3.connect(DB_FILE) as conn:
        return conn.execute("SELECT id, source_entity_id, source_label, subject FROM extra_sources WHERE user_id=? ORDER BY source_label, subject", (cid,)).fetchall()

def db_delete_extra_source(row_id, cid):
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute("DELETE FROM extra_sources WHERE id=? AND user_id=?", (row_id, cid))

def fetch_extra_events(cid, df, dt):
    sources = db_get_extra_sources(cid)
    if not sources: return []
    by_entity = {}
    for _id, src_eid, label, subj in sources:
        by_entity.setdefault(src_eid, {'label': label, 'subjects': set()})
        by_entity[src_eid]['subjects'].add(subj.lower())
    extra = []
    for src_eid, info in by_entity.items():
        e_type, _ = get_entity_info(src_eid)
        raw = cached_fetch_json(src_eid, df, dt, e_type)
        if not raw: continue
        for ev in ScheduleCore.parse_events(raw):
            if ev['clean_title'].lower() in info['subjects']:
                ev = dict(ev)
                ev['groups_data'] = [{'name': 'Все', 'isSubgroup': False}]
                ev['is_extra'] = True
                ev['clean_title'] = f"* {ev['clean_title']}"
                ev['uid'] = f"extra-{ev['uid']}"
                extra.append(ev)
    return extra

def cleanup_old_overrides():
    """Удалить личные изменения расписания, чья неделя уже прошла."""
    today = datetime.date.today().strftime("%Y-%m-%d")
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute("DELETE FROM overrides WHERE week_end IS NOT NULL AND week_end < ?", (today,))

# === ЯДРО РАСПИСАНИЯ ===
class ScheduleCore:
    @staticmethod
    def extract_room(aud):
        if not isinstance(aud, dict): return "", None, None
        room_id = aud.get('id')
        building = aud.get('building')
        building_name = building.get('name') if isinstance(building, dict) else None
        short = aud.get('shortName') or ""
        if not short and aud.get('name'):
            m = re.match(r'^(\S+)', aud['name'].strip())
            short = m.group(1) if m else aud['name']
        return short, room_id, building_name

    @staticmethod
    def clean_discipline_name(text):
        if not text: return text
        text = text.strip()
        if ',' in text: text = text.split(',')[0].strip()
        while True:
            last = text.rfind(')')
            if last != -1:
                first = text.rfind('(', 0, last)
                if first != -1:
                    if last == len(text) - 1: text = text[:first].strip()
                    else: break
                else: text = text[:last].strip()
            else: break
        if len(text) > 2 and text[-1].upper() in ['А','Б','В','Г','A','B','C','D'] and text[-2].isspace():
            text = text[:-1].strip()
        m = re.search(r'(\d{6})$', text)
        if m: text = text[:-6].strip()
        return re.sub(r'\(+\)+', '', text).strip()

    @staticmethod
    def fetch_json(entity_id, date_from, date_to, entity_type):
        url = "https://intime.tsu.ru/api/web/v1/schedule/professor" if entity_type == "teacher" else "https://intime.tsu.ru/api/web/v1/schedule/group"
        try:
            r = requests.get(url, params={"id": entity_id, "dateFrom": date_from, "dateTo": date_to}, timeout=10)
            return r.json() if r.status_code == 200 else None
        except: return None

    @staticmethod
    def extract_dynamic_subgroups(raw_data):
        subgroups = set()
        if not raw_data or not raw_data.get('grid'): return ['а', 'б', 'в', 'г']
        for day in raw_data['grid']:
            for lesson in day.get('lessons', []):
                for g in lesson.get('groups', []):
                    if g.get('isSubgroup'):
                        m = re.search(r'\((.*?)\)', g.get('name', ''))
                        if m: subgroups.add(m.group(1).lower())
        res = sorted(list(subgroups))
        return res if res else ['а', 'б', 'в', 'г']

    @classmethod
    def parse_events(cls, raw_data):
        events = []
        if not raw_data or not raw_data.get('grid'): return events
        shift = TOMSK_UTC_OFFSET_HOURS * 3600
        for day in raw_data.get('grid') or []:
            lessons = day.get('lessons') or []
            if not lessons: continue
            base_date = datetime.datetime.strptime(day['date'], "%Y-%m-%d")
            for lesson in lessons:
                if lesson.get('type') == 'EMPTY': continue
                clean_title = cls.clean_discipline_name(lesson.get('title') or 'Без названия')
                groups_data = lesson.get("groups") or []
                short_loc, room_id, building_name = cls.extract_room(lesson.get('audience'))
                teachs = []
                for k in ['teachers', 'lecturers']:
                    for t in (lesson.get(k) or []):
                        if isinstance(t, dict):
                            val = t.get('shortName') or t.get('fullName') or t.get('name') or ""
                            if val: teachs.append(str(val))
                prof = lesson.get('professor')
                if isinstance(prof, dict):
                    val = prof.get('fullName') or prof.get('shortName') or prof.get('name') or ""
                    if val: teachs.append(str(val))
                starts = lesson.get('starts') or 0
                ends = lesson.get('ends') or 0
                dtstart = base_date + datetime.timedelta(seconds=starts + shift)
                dtend = base_date + datetime.timedelta(seconds=ends + shift)
                events.append({
                    'uid': f"tsu-{dtstart.strftime('%Y%m%d%H%M')}-{stable_id(clean_title)}@calbot",
                    'type': lesson.get('type') or '',
                    'lesson_type': lesson.get('lessonType') or '',
                    'clean_title': clean_title, 'groups_data': groups_data,
                    'short_loc': short_loc, 'teachers': ", ".join(teachs),
                    'dtstart': dtstart, 'dtend': dtend,
                    'room_id': room_id, 'building_name': building_name
                })
        return events

    @staticmethod
    def generate_ics(events, settings, entity_type, calname=None):
        settings = settings or {}
        if 'excluded' not in settings:
            settings = {**settings, 'excluded': set()}
        cal = Calendar()
        cal.add('prodid', '-//TSU Smart Calendar//')
        cal.add('version', '2.0')
        cal.add('calscale', 'GREGORIAN')
        cal.add('method', 'PUBLISH')
        if calname:
            cal.add('X-WR-CALNAME', calname)
            cal.add('X-PUBLISHED-TTL', 'PT1H')
        count = 0
        user_subgroups = [s.lower() for s in settings.get('subgroups', [])]
        for ev in events:
            if ev['clean_title'].lower() in settings['excluded'] and not ev.get('is_override'):
                continue
            if entity_type == "group" and ev['type'] == "LESSON":
                keep = False
                for g in ev['groups_data']:
                    g_name = g.get("name", "").lower()
                    if not g.get("isSubgroup"): keep = True; break
                    for sub in user_subgroups:
                        if f"({sub})" in g_name: keep = True; break
                    if keep: break
                if not keep: continue
            e = Event()
            summary = ev['clean_title']
            if entity_type == "teacher" and ev.get('teacher_label'):
                summary = f"{ev['teacher_label']} — {summary}"
            e.add('summary', f"{TYPE_EMOJI.get(ev['lesson_type'], '◻️')} {summary}")
            if ev['short_loc']: e.add('location', ev['short_loc'])
            if ev.get('is_extra'): e.add('description', "Дополнительный предмет")
            elif entity_type == "teacher":
                groups_list = [g.get("name", "").strip() for g in ev.get('groups_data', []) if g.get("name")]
                e.add('description', "Группы: " + ', '.join(groups_list) if groups_list else "Группы")
            else:
                teachers_str = ev['teachers'] if ev['teachers'] else "Не назначен"
                if settings.get('short_fio') and ev['teachers']:
                    teachers_str = ", ".join(shorten_name(t.strip()) for t in ev['teachers'].split(','))
                e.add('description', teachers_str)
            dtstart_utc = (ev['dtstart'] - TOMSK_OFFSET).replace(tzinfo=datetime.timezone.utc)
            dtend_utc = (ev['dtend'] - TOMSK_OFFSET).replace(tzinfo=datetime.timezone.utc)
            e.add('dtstart', dtstart_utc)
            e.add('dtend', dtend_utc)
            e.add('dtstamp', datetime.datetime.now(datetime.timezone.utc))
            e.add('uid', ev['uid'])
            cal.add_component(e)
            count += 1
        return cal.to_ical(), count

SCHEDULE_CACHE_TTL = int(os.getenv("SCHEDULE_CACHE_TTL_SECONDS", "300"))
_schedule_cache = {}
_schedule_cache_lock = threading.Lock()

def cached_fetch_json(entity_id, date_from, date_to, entity_type):
    key = (entity_id, date_from, date_to, entity_type)
    now = time.time()
    with _schedule_cache_lock:
        cached = _schedule_cache.get(key)
        if cached and (now - cached[0]) < SCHEDULE_CACHE_TTL:
            return cached[1]
    data = ScheduleCore.fetch_json(entity_id, date_from, date_to, entity_type)
    with _schedule_cache_lock:
        _schedule_cache[key] = (now, data)
        stale = [k for k, (ts, _) in _schedule_cache.items() if (now - ts) > SCHEDULE_CACHE_TTL * 3]
        for k in stale: _schedule_cache.pop(k, None)
    return data

def filter_visible_events(events, settings, e_type):
    visible = []
    user_subs = [s.lower() for s in settings.get('subgroups', [])]
    for ev in events:
        if ev['clean_title'].lower() in settings.get('excluded', set()) and not ev.get('is_override') and not ev.get('is_extra'):
            continue
        if e_type == "group" and ev['type'] == "LESSON":
            keep = False
            for g in ev.get('groups_data', []):
                g_name = g.get("name", "").lower()
                if not g.get("isSubgroup"): keep = True; break
                for sub in user_subs:
                    if f"({sub})" in g_name: keep = True; break
                if keep: break
            if not keep: continue
        visible.append(ev)
    return visible

def build_event_key(ev):
    return f"{ev['dtstart'].strftime('%Y-%m-%d')}|{ev['clean_title'].lower()}|{ev.get('lesson_type','')}"

def diff_and_update_snapshot(cid, df, dt, events, settings, e_type):
    visible = filter_visible_events(events, settings, e_type)
    with sqlite3.connect(DB_FILE) as conn:
        try:
            rows = conn.execute("SELECT ev_key, title, ev_time, loc, type FROM snapshots WHERE user_id=? AND ev_date>=? AND ev_date<=?", (cid, df, dt)).fetchall()
        except:
            rows = conn.execute("SELECT ev_key, title, ev_time, loc FROM snapshots WHERE user_id=? AND ev_date>=? AND ev_date<=?", (cid, df, dt)).fetchall()
            rows = [(r[0], r[1], r[2], r[3], 'LECTURE') for r in rows]
    old_map = {r[0]: {'title': r[1], 'time': r[2], 'loc': r[3], 'type': r[4]} for r in rows}
    new_map = {}
    for ev in visible:
        k = build_event_key(ev)
        new_map[k] = {
            'title': ev['clean_title'], 'date': ev['dtstart'].strftime('%Y-%m-%d'),
            'time': ev['dtstart'].strftime('%H:%M'), 'loc': ev.get('short_loc') or '',
            'type': ev.get('lesson_type', 'LECTURE')
        }
    changes = []
    if old_map:
        for k, nv in new_map.items():
            ov = old_map.get(k)
            t_ru = TYPE_RU_SHORT.get(nv['type'], 'Пара')
            if not ov:
                changes.append(f"Добавлено: {nv['title']} ({t_ru}) — {nv['date']} в {nv['time']}")
            elif ov['time'] != nv['time']:
                changes.append(f"Перенос {ov['time']} → {nv['time']}: {nv['title']} ({t_ru}), {nv['date']}")
            elif (ov['loc'] or '') != (nv['loc'] or ''):
                changes.append(f"Смена ауд. {ov['loc'] or '—'} → {nv['loc'] or '—'}: {nv['title']}, {nv['date']}")
        for k, ov in old_map.items():
            if k not in new_map:
                t_ru = TYPE_RU_SHORT.get(ov['type'], 'Пара')
                changes.append(f"Отменено: {ov['title']} ({t_ru}) — {ov['time']}")
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute("DELETE FROM snapshots WHERE user_id=? AND ev_date>=? AND ev_date<=?", (cid, df, dt))
        conn.executemany("INSERT OR REPLACE INTO snapshots (user_id, ev_key, title, ev_date, ev_time, loc, type) VALUES (?,?,?,?,?,?,?)",
                          [(cid, k, v['title'], v['date'], v['time'], v['loc'], v['type']) for k, v in new_map.items()])
    return changes

def make_override_event(t_date, new_sub, n_time, n_loc, n_type, n_teacher):
    try:
        base_dt = datetime.datetime.strptime(t_date, "%Y-%m-%d")
        if n_time and ":" in n_time:
            h, m = map(int, n_time.split(":"))
            dtstart = base_dt.replace(hour=h, minute=m)
        else: dtstart = base_dt.replace(hour=9, minute=0)
        dtend = dtstart + datetime.timedelta(minutes=90)
        loc_str = (n_loc.strip() + " (неофициально)") if n_loc else "Не указано"
        clean_title = new_sub.strip()
        if clean_title: clean_title = clean_title[0].upper() + clean_title[1:]
        valid_types = ["LECTURE", "PRACTICE", "LABORATORY", "SEMINAR", "EXAM", "CONTROL_WORK", "CONSULTATION"]
        l_type = n_type if n_type in valid_types else "LECTURE"
        return {
            'uid': f"override-{stable_id(new_sub + t_date)}@calbot",
            'type': 'LESSON', 'lesson_type': l_type,
            'clean_title': clean_title,
            'groups_data': [{'name': 'Все', 'isSubgroup': False}],
            'short_loc': loc_str, 'teachers': n_teacher or "",
            'dtstart': dtstart, 'dtend': dtend,
            'is_override': True, 'room_id': None, 'building_name': None
        }
    except: return None

def apply_personal_overrides(events, user_id, df_str, dt_str):
    with sqlite3.connect(DB_FILE) as conn:
        rows = conn.execute("SELECT * FROM overrides WHERE user_id=?", (user_id,)).fetchall()
        cols = [d[0] for d in conn.execute("SELECT * FROM overrides LIMIT 0").description]
    overrides = [dict(zip(cols, r)) for r in rows]
    if not overrides: return events
    final = []
    for ev in events:
        ev_date = ev['dtstart'].strftime("%Y-%m-%d")
        ev_time = ev['dtstart'].strftime("%H:%M")
        skip = False
        for ov in overrides:
            if ov['target_date'] == ev_date and ov.get('old_subject') and ov['old_subject'].lower() == ev['clean_title'].lower():
                if ov.get('old_time') and ov['old_time'] != ev_time: continue
                if ov['action'] in ["cancel", "replace"]: skip = True
        if not skip: final.append(ev)
    for ov in overrides:
        if ov['action'] in ["replace", "add"] and ov.get('new_subject'):
            if not (df_str <= ov['target_date'] <= dt_str): continue
            ev = make_override_event(ov['target_date'], ov['new_subject'], ov.get('new_time'),
                                     ov.get('new_loc'), ov.get('new_type'), ov.get('new_teacher'))
            if ev: final.append(ev)
    final.sort(key=lambda x: x['dtstart'])
    return final

def apply_group_overrides(events, group_id, df_str, dt_str):
    with sqlite3.connect(DB_FILE) as conn:
        rows = conn.execute(
            "SELECT target_date, action, old_subject, old_time, new_subject, new_time, new_loc, new_type, new_teacher FROM group_overrides WHERE group_id=?",
            (group_id,)
        ).fetchall()
    if not rows: return events
    final = []
    for ev in events:
        ev_date = ev['dtstart'].strftime("%Y-%m-%d")
        ev_time = ev['dtstart'].strftime("%H:%M")
        skip = False
        for t_date, action, old_sub, old_time, *_ in rows:
            if t_date == ev_date and old_sub and old_sub.lower() == ev['clean_title'].lower():
                if old_time and old_time != ev_time: continue
                if action in ["cancel", "replace"]: skip = True
        if not skip: final.append(ev)
    for t_date, action, old_sub, old_time, new_sub, n_time, n_loc, n_type, n_teacher in rows:
        if action in ["replace", "add"] and new_sub:
            if not (df_str <= t_date <= dt_str): continue
            ev = make_override_event(t_date, new_sub, n_time, n_loc, n_type, n_teacher)
            if ev: final.append(ev)
    final.sort(key=lambda x: x['dtstart'])
    return final

def update_disciplines_for_subgroup(cid, raw, e_type):
    if not raw: return
    if e_type == "teacher":
        user_data[cid]['all_disc'] = sorted(set(e['clean_title'] for e in ScheduleCore.parse_events(raw)))
        return
    user_subs = [s.lower() for s in user_data[cid].get('subgroups', [])]
    events = ScheduleCore.parse_events(raw)
    filtered = set()
    for ev in events:
        groups_data = ev.get('groups_data', [])
        if groups_data:
            keep = False
            for g in groups_data:
                g_name = g.get("name", "").lower()
                if not g.get("isSubgroup"): keep = True; break
                for sub in user_subs:
                    if f"({sub})" in g_name: keep = True; break
                if keep: break
            if keep: filtered.add(ev['clean_title'])
        else:
            filtered.add(ev['clean_title'])
    user_data[cid]['all_disc'] = sorted(filtered)

# === КАФЕДРА ===
def get_dept_period_events(date_from, date_to):
    df = date_from.strftime("%Y-%m-%d")
    dt = date_to.strftime("%Y-%m-%d")
    all_events = []
    for full_name, tid in DEPT_TEACHERS.items():
        raw = cached_fetch_json(tid, df, dt, "teacher")
        if not raw: continue
        for ev in ScheduleCore.parse_events(raw):
            ev_copy = dict(ev)
            ev_copy['teacher_label'] = shorten_name(full_name)
            ev_copy['uid'] = f"dept-{stable_id(full_name)}-{ev['uid']}"
            all_events.append(ev_copy)
    all_events.sort(key=lambda x: (x['dtstart'], x.get('teacher_label', '')))
    return all_events

def format_dept_day_text(target_date):
    weekdays = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    day_label = f"{target_date.strftime('%d.%m.%Y')} ({weekdays[target_date.weekday()]})"
    lessons = get_dept_period_events(target_date, target_date)
    if not lessons:
        return f"Кафедра ЗПиЭ — {day_label}\n\nПар нет."
    lines = [f"Кафедра ЗПиЭ — {day_label}\n"]
    current_slot = None
    for item in lessons:
        slot = f"{item['dtstart'].strftime('%H:%M')} – {item['dtend'].strftime('%H:%M')}"
        if slot != current_slot:
            current_slot = slot
            lines.append(f"{slot}")
        t_ru = TYPE_RU_SHORT.get(item.get('lesson_type'), 'Пара')
        lines.append(f"  {safe_md(item.get('teacher_label', ''))} — {safe_md(item['clean_title'])} ({t_ru}) | {safe_md(item.get('short_loc') or '—')}")
    return "\n".join(lines)

def send_dept_ics(cid, date_from, date_to, filename_prefix, mid=None):
    text = "Формирую файл расписания кафедры..."
    if mid:
        try: bot.edit_message_text(text, cid, mid)
        except: pass
    else:
        msg = bot.send_message(cid, text)
        mid = msg.message_id
    try:
        events = get_dept_period_events(date_from, date_to)
        if not events:
            bot.edit_message_text("За выбранный период пар не найдено.", cid, mid, reply_markup=markup_dept_menu()); return
        dept_settings = {'subgroups': [], 'excluded': set(), 'short_fio': True}
        calname = f"Кафедра ЗПиЭ ({date_from.strftime('%d.%m')}–{date_to.strftime('%d.%m')})"
        f_ical, count = ScheduleCore.generate_ics(events, dept_settings, "teacher", calname=calname)
        fname = f"TSU_Dept_{filename_prefix}_{date_from.strftime('%Y-%m-%d')}.ics"
        try: bot.delete_message(cid, mid)
        except: pass
        caption = f"Расписание кафедры ЗПиЭ, {date_from.strftime('%d.%m.%Y')} – {date_to.strftime('%d.%m.%Y')}. Занятий: {count}"
        bot.send_document(cid, (fname, f_ical), caption=caption, reply_markup=markup_dept_menu())
    except Exception as e:
        logger.error(f"Ошибка .ics кафедры: {e}")
        bot.edit_message_text("Ошибка при формировании файла.", cid, mid, reply_markup=markup_dept_menu())

# === РАСПИСАНИЕ ЛАБОРАНТОВ ===
def get_lab_schedule_text(week_start=None):
    if not week_start:
        today = datetime.date.today()
        week_start = today - datetime.timedelta(days=today.weekday())
    week_start_str = week_start.strftime("%Y-%m-%d")
    with sqlite3.connect(DB_FILE) as conn:
        rows = conn.execute(
            '''SELECT COALESCE(r.full_name, 'Пользователь ' || s.lab_user_id), s.day_of_week, s.time_from, s.time_to, s.is_absent, s.note
               FROM lab_schedule s
               LEFT JOIN roles r ON s.lab_user_id = r.user_id
               WHERE s.week_start = ?
               ORDER BY s.day_of_week, s.time_from''',
            (week_start_str,)
        ).fetchall()
    if not rows:
        return "\u0420\u0430\u0441\u043f\u0438\u0441\u0430\u043d\u0438\u0435 \u043b\u0430\u0431\u043e\u0440\u0430\u0442\u043e\u0440\u0438\u044f \u043d\u0430 \u044d\u0442\u0443 \u043d\u0435\u0434\u0435\u043b\u044e \u0435\u0449\u0435 \u043d\u0435 \u0437\u0430\u0434\u0430\u043d."
    weekdays = ["\u041f\u043e\u043d\u0435\u0434\u0435\u043b\u044c\u043d\u0438\u043a", "\u0412\u0442\u043e\u0440\u043d\u0438\u043a", "\u0421\u0440\u0435\u0434\u0430", "\u0427\u0435\u0442\u0432\u0435\u0440\u0433", "\u041f\u044f\u0442\u043d\u0438\u0446\u0430"]
    by_day = {}
    for full_name, dow, t_from, t_to, is_absent, note in rows:
        by_day.setdefault(dow, []).append((full_name, t_from, t_to, is_absent, note))
    lines = ["\U0001F4CA \u0420\u0430\u0441\u043f\u0438\u0441\u0438\u0430\u043d\u0438\u0435 \u043b\u0430\u0431\u043e\u0440\u0430\u0442\u043e\u0440\u0438\u044f (\u043d\u0435\u0434\u0435\u043b\u044f \u0441 " + week_start.strftime('%d.%m') + ")\n"]
    for dow in sorted(by_day.keys()):
        lines.append(weekdays[dow] + ":")
        for full_name, t_from, t_to, is_absent, note in by_day[dow]:
            short = shorten_name(full_name)
            if is_absent:
                lines.append(f"  {short} \u2014 \u043e\u0442\u0441\u0443\u0442\u0441\u0442\u0432\u0443\u0435\u0442{(' (' + note + ')') if note else ''}")
            else:
                lines.append(f"  {short}: {t_from}\u2013{t_to}{(' (' + note + ')') if note else ''}")
    return "\n".join(lines)

def save_lab_day(lab_user_id, week_start, day_of_week, time_from, time_to, is_absent=False, note=None):
    with sqlite3.connect(DB_FILE) as conn:
        row = conn.execute(
            "SELECT id, is_absent, note FROM lab_schedule WHERE lab_user_id=? AND week_start=? AND day_of_week=? AND time_from=?",
            (lab_user_id, week_start, day_of_week, time_from)
        ).fetchone()
        if row:
            # При обновлении существующей записи сохраняем старые is_absent/note, если не переданы явно
            existing_absent = row[1]
            existing_note = row[2]
            new_absent = int(is_absent) if time_from or time_to else existing_absent
            new_note = note if note is not None else existing_note
            conn.execute(
                "UPDATE lab_schedule SET time_to=?, is_absent=?, note=? WHERE id=?",
                (time_to, new_absent, new_note, row[0])
            )
        else:
            conn.execute(
                '''INSERT INTO lab_schedule (lab_user_id, week_start, day_of_week, time_from, time_to, is_absent, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?)''',
                (lab_user_id, week_start, day_of_week, time_from, time_to, int(is_absent), note if note is not None else None)
            )

def set_lab_absent_period(lab_user_id, week_start_str, end_date_str=None, note=None):
    with sqlite3.connect(DB_FILE) as conn:
        end = datetime.date.fromisoformat(end_date_str) if end_date_str else datetime.date.fromisoformat(week_start_str) + datetime.timedelta(days=4)
        start = datetime.date.fromisoformat(week_start_str)
        current = start
        while current <= end:
            ws = current.strftime("%Y-%m-%d")
            for dow in range(5):
                conn.execute(
                    '''INSERT OR REPLACE INTO lab_schedule (lab_user_id, week_start, day_of_week, time_from, time_to, is_absent, note)
                       VALUES (?, ?, ?, '', '', 1, ?)''',
                    (lab_user_id, ws, dow, note)
                )
            current += datetime.timedelta(weeks=1)

# === ПОИСК АУДИТОРИЙ ===
def update_rooms_cache():
    logger.info("Обновление кэша аудиторий...")
    today = datetime.date.today()
    df = today.strftime("%Y-%m-%d")
    dt = (today + datetime.timedelta(days=14)).strftime("%Y-%m-%d")
    rooms = {}
    for name, gid in ALL_GROUPS.items():
        try:
            raw = ScheduleCore.fetch_json(gid, df, dt, "group")
            if not raw: continue
            for ev in ScheduleCore.parse_events(raw):
                rid = ev.get('room_id')
                bname = ev.get('building_name')
                sloc = ev.get('short_loc')
                if rid and bname and sloc:
                    rooms[rid] = (sloc, bname)
            time.sleep(0.1)
        except: pass
    if rooms:
        with sqlite3.connect(DB_FILE) as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO rooms (room_id, room_name, building_id, building_name) VALUES (?, ?, '', ?)",
                [(rid, rname, bname) for rid, (rname, bname) in rooms.items()]
            )
        logger.info(f"Кэш аудиторий: {len(rooms)} аудиторий.")

def find_free_rooms(building_name, date_str, time_from, time_to):
    with sqlite3.connect(DB_FILE) as conn:
        all_rooms = conn.execute(
            "SELECT room_id, room_name FROM rooms WHERE building_name=?", (building_name,)
        ).fetchall()
    if not all_rooms:
        return None, f"Аудитории корпуса «{building_name}» не найдены. Попробуйте после обновления кэша (/updaterooms)."
    try:
        h_from, m_from = map(int, time_from.split(":"))
        h_to, m_to = map(int, time_to.split(":"))
        slot_start = datetime.datetime.strptime(date_str, "%Y-%m-%d").replace(hour=h_from, minute=m_from)
        slot_end = datetime.datetime.strptime(date_str, "%Y-%m-%d").replace(hour=h_to, minute=m_to)
    except:
        return None, "Неверный формат времени."
    busy = set()
    for name, gid in ALL_GROUPS.items():
        try:
            raw = cached_fetch_json(gid, date_str, date_str, "group")
            if not raw: continue
            for ev in ScheduleCore.parse_events(raw):
                if ev.get('room_id') and ev['dtstart'] < slot_end and ev['dtend'] > slot_start:
                    busy.add(ev['room_id'])
        except: pass
    free = [(rid, rname) for rid, rname in all_rooms if rid not in busy]
    return free, None

# === TODO КАФЕДРЫ ===
def get_dept_todo_text():
    with sqlite3.connect(DB_FILE) as conn:
        rows = conn.execute(
            '''SELECT t.id, t.text, t.done, r.full_name, t.created_at
               FROM dept_todo t
               LEFT JOIN roles r ON t.created_by = r.user_id
               ORDER BY t.done ASC, t.created_at ASC'''
        ).fetchall()
    if not rows: return "Список дел пуст."
    lines = ["Список дел\n"]
    for tid, text, done, creator, _ in rows:
        status = "✓" if done else "○"
        short = shorten_name(creator) if creator else "?"
        lines.append(f"{status} [{tid}] {text}  ({short})")
    return "\n".join(lines)

def markup_dept_todo():
    with sqlite3.connect(DB_FILE) as conn:
        rows = conn.execute(
            "SELECT id, text, done FROM dept_todo ORDER BY done ASC, created_at ASC"
        ).fetchall()
    m = InlineKeyboardMarkup(row_width=1)
    for tid, text, done in rows:
        status = "✓" if done else "○"
        label = f"{status} {text[:35]}{'…' if len(text) > 35 else ''}"
        m.add(InlineKeyboardButton(label, callback_data=f"todo_toggle_{tid}"))
    m.add(InlineKeyboardButton("Добавить задачу", callback_data="todo_add"))
    m.add(InlineKeyboardButton("Удалить выполненные", callback_data="todo_clear_done"))
    m.add(InlineKeyboardButton("Назад", callback_data="menu_lab_section"))
    return m

# === ЗАПИСЬ В ЛАБОРАТОРИЮ ===
def get_lab_bookings_text(week_start=None):
    if not week_start:
        today = datetime.date.today()
        week_start = today - datetime.timedelta(days=today.weekday())
    elif isinstance(week_start, str):
        week_start = datetime.date.fromisoformat(week_start)
    week_start_str = week_start.strftime("%Y-%m-%d")
    week_end = (week_start + datetime.timedelta(days=6)).strftime("%Y-%m-%d")
    weekdays = ["\u041f\u043e\u043d\u0435\u0434\u0435\u043b\u044c\u043d\u0438\u043a", "\u0412\u0442\u043e\u0440\u043d\u0438\u043a", "\u0421\u0440\u0435\u0434\u0430", "\u0427\u0435\u0442\u0432\u0435\u0440\u0433", "\u041f\u044f\u0442\u043d\u0438\u0446\u0430", "\u0421\u0443\u0431\u0431\u043e\u0442\u0430", "\u0412\u043e\u0441\u043a\u0440\u0435\u0441\u044c\u0435"]
    with sqlite3.connect(DB_FILE) as conn:
        rows = conn.execute(
            '''SELECT b.date, b.time_from, b.time_to, b.note, u.group_id
               FROM lab_bookings b
               LEFT JOIN users u ON b.user_id = u.user_id
               WHERE b.date >= ? AND b.date <= ?
               ORDER BY b.date, b.time_from''',
            (week_start_str, week_end)
        ).fetchall()
    if not rows:
        return "\u0417\u0430\u043f\u0438\u0441\u0435\u0439 \u0432 \u043b\u0430\u0431\u043e\u0440\u0430\u0442\u043e\u0440\u0438\u044e \u043d\u0430 \u044d\u0442\u0443 \u043d\u0435\u0434\u0435\u043b\u044e \u043d\u0435\u0442."
    by_date = {}
    for d, t_from, t_to, note, group_id in rows:
        by_date.setdefault(d, []).append((t_from, t_to, note, group_id))
    lines = ["\U0001F4DD \u0417\u0430\u043f\u0438\u0441\u0438 \u0432 \u043b\u0430\u0431\u043e\u0440\u0430\u0442\u043e\u0440\u0438\u044e (\u043d\u0435\u0434\u0435\u043b\u044f \u0441 " + week_start.strftime('%d.%m') + ")\n"]
    for d in sorted(by_date.keys()):
        dd = datetime.date.fromisoformat(d)
        lines.append(f"{dd.strftime('%d.%m')} ({weekdays[dd.weekday()]}):")
        for t_from, t_to, note, group_id in by_date[d]:
            group = GROUP_NAMES.get(group_id, group_id or "?")
            lines.append(f"  {t_from}\u2013{t_to} | {group}{(': ' + note) if note else ''}")
    return "\n".join(lines)

@app.route("/")
def _root(): return "TSU calendar bot is running.", 200

@app.route("/health")
def _health(): return "ok", 200

@app.route("/calendar/<token>.ics")
def _calendar_feed(token):
    uid = get_user_by_calendar_token(token)
    if not uid: abort(404)
    settings = get_user_settings(uid)
    if not settings or not settings.get('entity_id'): abort(404)
    e_type, e_name = get_entity_info(settings['entity_id'])
    today = datetime.date.today()
    df = (today - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
    dt = (today + datetime.timedelta(days=60)).strftime("%Y-%m-%d")
    try:
        raw = cached_fetch_json(settings['entity_id'], df, dt, e_type)
        events = apply_personal_overrides(ScheduleCore.parse_events(raw), uid, df, dt) if raw else []
        if e_type == "group":
            events = apply_group_overrides(events, settings['entity_id'], df, dt)
        events += fetch_extra_events(uid, df, dt)
        ics_bytes, _ = ScheduleCore.generate_ics(events, settings, e_type, calname=f"ТГУ: {e_name}")
    except Exception as e:
        logger.error(f"Ошибка живого календаря {uid}: {e}")
        abort(500)
    return Response(ics_bytes, mimetype="text/calendar; charset=utf-8",
                     headers={"Content-Disposition": f'inline; filename="{e_name}.ics"'})

@app.route("/calendar/group/<entity_id>.ics")
def _public_calendar_feed(entity_id):
    e_type, e_name = get_entity_info(entity_id)
    if e_name == "Неизвестно": abort(404)
    today = datetime.date.today()
    df = (today - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
    dt = (today + datetime.timedelta(days=60)).strftime("%Y-%m-%d")
    try:
        raw = cached_fetch_json(entity_id, df, dt, e_type)
        events = ScheduleCore.parse_events(raw) if raw else []
        if e_type == "group":
            events = apply_group_overrides(events, entity_id, df, dt)
        all_subs = ScheduleCore.extract_dynamic_subgroups(raw) if e_type == "group" else []
        public_settings = {'subgroups': all_subs, 'excluded': set(), 'short_fio': False}
        ics_bytes, _ = ScheduleCore.generate_ics(events, public_settings, e_type, calname=f"ТГУ: {e_name}")
    except Exception as e:
        logger.error(f"Ошибка публичного календаря {entity_id}: {e}")
        abort(500)
    return Response(ics_bytes, mimetype="text/calendar; charset=utf-8",
                     headers={"Content-Disposition": f'inline; filename="{e_name}.ics"'})

def run_calendar_server():
    try: app.run(host="0.0.0.0", port=8080, debug=False, use_reloader=False, threaded=True)
    except Exception as e: logger.error(f"Веб-сервер не запустился: {e}")

def build_subscribe_url(cid):
    if not PUBLIC_BASE_URL or not cid: return None
    try:
        token = get_or_create_calendar_token(cid)
        return f"{PUBLIC_BASE_URL}/calendar/{token}.ics"
    except: return None

# === КЛАВИАТУРЫ ===
def markup_role_select():
    m = InlineKeyboardMarkup(row_width=1)
    m.add(InlineKeyboardButton("Студент", callback_data="newrole_student"))
    m.add(InlineKeyboardButton("Преподаватель кафедры", callback_data="newrole_teacher"))
    return m

def markup_roles():
    m = InlineKeyboardMarkup()
    m.row(InlineKeyboardButton("Студент", callback_data="role_student"),
          InlineKeyboardButton("Преподаватель", callback_data="role_teacher"))
    return m

def markup_roles_extra():
    m = InlineKeyboardMarkup()
    m.row(InlineKeyboardButton("Группа", callback_data="role_student_extra"),
          InlineKeyboardButton("Преподаватель", callback_data="role_teacher_extra"))
    return m

def markup_main_menu(cid):
    role, verified, _ = get_role(cid)
    settings = user_data.get(cid) or get_user_settings(cid)
    e_type = "group"
    if settings and settings.get('entity_id'):
        e_type, _ = get_entity_info(settings['entity_id'])

    is_dept = False
    if settings and settings.get('entity_id') and e_type == "group":
        _, g_name = get_entity_info(settings['entity_id'])
        is_dept = is_dept_group(g_name)

    m = InlineKeyboardMarkup(row_width=1)
    m.add(InlineKeyboardButton("\U0001F4C5 \u0421\u0444\u043e\u0440\u043c\u0438\u0440\u043e\u0432\u0430\u0442\u044c \u0440\u0430\u0441\u043f\u0438\u0441\u0438\u044f", callback_data="menu_dates"))

    if role in ('lab_staff', 'admin'):
        m.add(InlineKeyboardButton("\U0001F9EA \u041b\u0430\u0431\u043e\u0440\u0430\u0442\u043e\u0440\u0438\u044f", callback_data="menu_lab_section"))
        m.add(InlineKeyboardButton("\u041a\u0430\u0444\u0435\u0434\u0440\u0430", callback_data="menu_dept"))
        m.add(InlineKeyboardButton("\u0418\u0437\u043c\u0435\u043d\u0438\u0442\u044c \u0440\u0430\u0441\u043f\u0438\u0441\u0438\u0435 \u0441\u0442\u0443\u0434\u0435\u043d\u0442\u043e\u0432", callback_data="menu_group_override"))
        m.add(InlineKeyboardButton("\u041d\u0430\u0439\u0442\u0438 \u0441\u0432\u043e\u0431\u043e\u0434\u043d\u0443\u044e \u0430\u0443\u0434\u0438\u0442\u043e\u0440\u0438\u044e", callback_data="menu_find_room"))
    elif role == 'teacher' and verified:
        m.add(InlineKeyboardButton("\U0001F9EA \u0420\u0430\u0441\u043f\u0438\u0441\u0438\u044f \u043b\u0430\u0431\u043e\u0440\u0430\u0442\u043e\u0440\u0438\u044f", callback_data="menu_lab_view"))
        m.add(InlineKeyboardButton("\u0418\u0437\u043c\u0435\u043d\u0438\u0442\u044c \u0440\u0430\u0441\u043f\u0438\u0441\u0438\u0435 \u0441\u0442\u0443\u0434\u0435\u043d\u0442\u043e\u0432", callback_data="menu_group_override"))
        m.add(InlineKeyboardButton("\u041d\u0430\u0439\u0442\u0438 \u0441\u0432\u043e\u0431\u043e\u0434\u043d\u0443\u044e \u0430\u0443\u0434\u0438\u0442\u043e\u0440\u0438\u044e", callback_data="menu_find_room"))
    elif role == 'headman' and verified:
        if is_dept:
            m.add(InlineKeyboardButton("\U0001F9EA \u0420\u0430\u0441\u043f\u0438\u0441\u0438\u044f \u043b\u0430\u0431\u043e\u0440\u0430\u0442\u043e\u0440\u0438\u044f", callback_data="menu_lab_view"))
        m.add(InlineKeyboardButton("\u0418\u0437\u043c\u0435\u043d\u0438\u0442\u044c \u0440\u0430\u0441\u043f\u0438\u0441\u0438\u0435 \u0441\u0442\u0443\u0434\u0435\u043d\u0442\u043e\u0432", callback_data="menu_group_override"))
    else:
        # \u041e\u0431\u044b\u0447\u043d\u044b\u0439 \u0441\u0442\u0443\u0434\u0435\u043d\u0442
        if is_dept:
            m.add(InlineKeyboardButton("\U0001F9EA \u0420\u0430\u0441\u043f\u0438\u0441\u0438\u044f \u043b\u0430\u0431\u043e\u0440\u0430\u0442\u043e\u0440\u0438\u044f", callback_data="menu_lab_view"))

    m.add(InlineKeyboardButton("\u041d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438", callback_data="menu_settings_hub"))
    m.add(InlineKeyboardButton("\u041e\u0431\u0440\u0430\u0442\u043d\u0430\u044f \u0441\u0432\u044f\u0437\u044c", callback_data="menu_feedback"))
    return m

def markup_settings_hub(cid):
    m = InlineKeyboardMarkup(row_width=1)
    m.add(InlineKeyboardButton("\U0001F464 \u041f\u0440\u043e\u0444\u0438\u043b\u044c \u0438 \u0433\u0440\u0443\u043f\u043f\u0430", callback_data="menu_profile"))
    m.add(InlineKeyboardButton("\U0001F4DA \u041f\u0440\u0435\u0434\u043c\u0435\u0442\u044b \u0438 \u0438\u0441\u043a\u043b\u044e\u0447\u0435\u043d\u0438\u044f", callback_data="menu_disc"))
    m.add(InlineKeyboardButton("\u23F0 \u0423\u0432\u0435\u0434\u043e\u043c\u043b\u0435\u043d\u0438\u044f \u0438 \u0430\u0432\u0442\u043e\u0440\u0430\u0441\u0430\u043b\u043a\u0430", callback_data="menu_prefs"))
    m.add(InlineKeyboardButton("\U0001F4BE \u0421\u043a\u0430\u0447\u0430\u0442\u044c \u0440\u0430\u0441\u043f\u0438\u0441\u0438\u0435 (.ics)", callback_data="menu_download"))
    role, _, _ = get_role(cid)
    if role in ('lab_staff', 'admin'):
        m.add(InlineKeyboardButton("\U0001F4DE \u0414\u0430\u0439\u0434\u0436\u0435\u0441\u0442 \u043b\u0430\u0431\u043e\u0440\u0430\u043d\u0442\u043e\u0432", callback_data="menu_lab_digest_prefs"))
    m.add(InlineKeyboardButton("\U0001F519 \u041d\u0430\u0437\u0430\u0434", callback_data="back_to_main"))
    return m

def markup_lab_section(cid):
    m = InlineKeyboardMarkup(row_width=1)
    m.add(InlineKeyboardButton("\U0001F4CA \u0420\u0430\u0441\u043f\u0438\u0441\u0438\u0435 \u043b\u0430\u0431\u043e\u0440\u0430\u0442\u043e\u0440\u0438\u044f", callback_data="menu_lab_view"))
    m.add(InlineKeyboardButton("\u270F \u0412\u043d\u0435\u0441\u0442\u0438 \u0440\u0430\u0441\u043f\u0438\u0441\u0438\u044f", callback_data="menu_lab_input"))
    m.add(InlineKeyboardButton("\U0001F4DD \u0417\u0430\u043f\u0438\u0441\u0430\u0442\u044c\u0441\u044f \u0432 \u043b\u0430\u0431\u043e\u0440\u0430\u0442\u043e\u0440\u0438\u044e", callback_data="menu_lab_bookings"))
    m.add(InlineKeyboardButton("\U0001F4CB \u0421\u043f\u0438\u0441\u043e\u043a \u0434\u0435\u043b", callback_data="menu_dept_todo"))
    m.add(InlineKeyboardButton("\U0001F519 \u041d\u0430\u0437\u0430\u0434", callback_data="back_to_main"))
    return m

def markup_dept_menu():
    m = InlineKeyboardMarkup(row_width=1)
    m.row(InlineKeyboardButton("\U0001F4C5 \u0421\u0435\u0433\u043e\u0434\u043d\u044f", callback_data="dept_day_0"),
          InlineKeyboardButton("\U0001F4C5 \u0417\u0430\u0432\u0442\u0440\u0430", callback_data="dept_day_1"))
    m.add(InlineKeyboardButton("\U0001F4C5 \u041d\u0430 \u043d\u0435\u0434\u0435\u043b\u044e (.ics)", callback_data="dept_ics_week"))
    m.add(InlineKeyboardButton("\U0001F517 \u0421\u0441\u044b\u043b\u043a\u0430 \u043d\u0430 \u0440\u0430\u0441\u043f\u0438\u0441\u0430\u043d\u0438\u0435", callback_data="dept_link"))
    m.add(InlineKeyboardButton("\U0001F519 \u041d\u0430\u0437\u0430\u0434", callback_data="back_to_main"))
    return m

def markup_lab_schedule_input():
    weekdays = ["Пн", "Вт", "Ср", "Чт", "Пт"]
    m = InlineKeyboardMarkup(row_width=5)
    buttons = [InlineKeyboardButton(d, callback_data=f"lab_day_{i}") for i, d in enumerate(weekdays)]
    m.add(*buttons)
    m.add(InlineKeyboardButton("На этой неделе не работаю", callback_data="lab_absent_week"))
    m.add(InlineKeyboardButton("Назад", callback_data="menu_lab_section"))
    return m

def markup_profile(cid, e_type):
    m = InlineKeyboardMarkup(row_width=1)
    if e_type == "group":
        m.add(InlineKeyboardButton("Изменить подгруппу", callback_data="menu_subgroups"))
    m.add(InlineKeyboardButton("Перенастроить профиль", callback_data="reset_profile"))
    m.add(InlineKeyboardButton("Назад", callback_data="menu_settings_hub"))
    return m

def markup_subgroups(cid, mode="onboard"):
    s = user_data.get(cid, {})
    m = InlineKeyboardMarkup(row_width=2)
    avail_subs = s.get('subgroups_list', ['а', 'б', 'в', 'г'])
    chosen_subs = s.get('subgroups', [])
    buttons = [InlineKeyboardButton(
        f"{'✓ ' if sub in chosen_subs else ''}Подгруппа {sub.upper()}",
        callback_data=f"tsub_{sub}_{mode}") for sub in avail_subs]
    m.add(*buttons)
    if mode == "onboard": m.add(InlineKeyboardButton("Продолжить", callback_data="onb_step_disc"))
    elif mode == "sw": m.add(InlineKeyboardButton("Готово", callback_data="sw_finish"))
    else: m.add(InlineKeyboardButton("Назад", callback_data="menu_profile"))
    return m

def markup_disc_hub():
    m = InlineKeyboardMarkup(row_width=1)
    m.add(InlineKeyboardButton("Исключить предметы", callback_data="menu_disc_list"))
    m.add(InlineKeyboardButton("Добавить предметы с другой группы", callback_data="menu_extra"))
    m.add(InlineKeyboardButton("Мои изменения расписания", callback_data="menu_overrides"))
    m.add(InlineKeyboardButton("Назад", callback_data="menu_settings_hub"))
    return m

def markup_disc(cid, is_onboarding=False):
    s = user_data.get(cid)
    if not s:
        settings = get_user_settings(cid) or {}
        s = {
            'entity_id': settings.get('entity_id'),
            'excluded': set(settings.get('excluded', [])),
            'last_disciplines': [],
            'subgroups': settings.get('subgroups', []),
            'subgroups_list': ['а', 'б', 'в', 'г'],
        }
        user_data[cid] = s
    m = InlineKeyboardMarkup(row_width=1)
    if is_onboarding: m.add(InlineKeyboardButton("Продолжить", callback_data="onboard_finish"))
    else: m.add(InlineKeyboardButton("Назад", callback_data="menu_disc"))
    for i, d in enumerate(s.get('all_disc', [])):
        st = "✕ " if d.lower() in s['excluded'] else ""
        m.add(InlineKeyboardButton(f"{st}{d[:40]}", callback_data=f"do_{i}" if is_onboarding else f"d_{i}"))
    return m

def markup_prefs(cid):
    s = user_data.get(cid)
    if not s:
        settings = get_user_settings(cid) or {}
        s = {
            'auto_day': settings.get('auto_day', 6),
            'auto_time': settings.get('auto_time', 13),
            'digest_enabled': settings.get('digest_enabled', 0),
            'digest_time': settings.get('digest_time', 8),
            'entity_id': settings.get('entity_id'),
            'excluded': set(settings.get('excluded', [])),
            'subgroups': settings.get('subgroups', []),
            'subgroups_list': ['?', '?', '?', '?'],
            'last_disciplines': [],
        }
        user_data[cid] = s
    m = InlineKeyboardMarkup(row_width=1)
    day_map = {-1: "Выключена", 5: "Суббота", 6: "Воскресенье"}
    time_map = {8: "08:00", 13: "13:00", 19: "19:00"}
    d_val = s.get('auto_day', 6)
    m.add(InlineKeyboardButton(f"Авторассылка: {day_map.get(d_val, str(d_val))}", callback_data="toggle_aday"))
    if d_val != -1:
        m.add(InlineKeyboardButton(f"Время рассылки: {time_map.get(s.get('auto_time', 13))}", callback_data="toggle_atime"))
    dig_val = s.get('digest_enabled', 0)
    m.add(InlineKeyboardButton(f"Утренний дайджест: {'включён' if dig_val else 'выключен'}", callback_data="toggle_digest"))
    if dig_val:
        m.add(InlineKeyboardButton(f"Время дайджеста: {time_map.get(s.get('digest_time', 8))}", callback_data="toggle_dtime"))
    m.add(InlineKeyboardButton("Назад", callback_data="menu_settings_hub"))
    return m

def markup_dates(entity_id):
    m = InlineKeyboardMarkup(row_width=1)
    m.add(InlineKeyboardButton("\U0001F4C5 \u0422\u0435\u043a\u0443\u0449\u0430\u044f \u043d\u0435\u0434\u0435\u043b\u044f", callback_data=f"date_curr_{entity_id}"))
    m.add(InlineKeyboardButton("\U0001F4C5 \u0421\u043b\u0435\u0434\u0443\u044e\u0449\u0430\u044f \u043d\u0435\u0434\u0435\u043b\u044f", callback_data=f"date_next_{entity_id}"))
    m.add(InlineKeyboardButton("\U0001F4C5 \u0423\u043a\u0430\u0437\u0430\u0442\u044c \u0434\u0430\u0442\u044b \u0432\u0440\u0443\u0447\u043d\u0443\u044e", callback_data=f"date_manual_{entity_id}"))
    m.add(InlineKeyboardButton("\U0001F517 \u0421\u0441\u044b\u043b\u043a\u0430 \u043d\u0430 \u0440\u0430\u0441\u043f\u0438\u0441\u0430\u043d\u0438\u0435 (.ics)", callback_data="copy_cal_link"))
    m.add(InlineKeyboardButton("\U0001F519 \u041d\u0430\u0437\u0430\u0434", callback_data="back_to_main"))
    return m

def markup_download(cid=None):
    m = InlineKeyboardMarkup(row_width=1)
    sub_url = build_subscribe_url(cid)
    if sub_url:
        kb_copy = InlineKeyboardButton("Скопировать ссылку на календарь", callback_data="copy_cal_link")
        m.add(kb_copy)
        m.add(InlineKeyboardButton("Обновить токен календаря", callback_data="regen_cal_token"))
    m.add(InlineKeyboardButton("Поддержать автора", url="https://pay.cloudtips.ru/p/8e989559"))
    m.row(InlineKeyboardButton("Помощь", callback_data="help_save"),
          InlineKeyboardButton("Главное меню", callback_data="back_to_main"))
    return m

def markup_overrides(cid):
    m = InlineKeyboardMarkup(row_width=1)
    with sqlite3.connect(DB_FILE) as conn:
        rows = conn.execute("SELECT id, target_date, action, old_subject, new_subject FROM overrides WHERE user_id=? ORDER BY target_date", (cid,)).fetchall()
    if not rows:
        m.add(InlineKeyboardButton("Изменений нет", callback_data="menu_overrides"))
    else:
        label_map = {"cancel": "Отмена", "replace": "Замена", "add": "Добавление"}
        for oid, date, action, old_sub, new_sub in rows:
            subj = (new_sub or old_sub or "?")[:30]
            m.add(InlineKeyboardButton(f"{label_map.get(action, action)}: {date} — {subj}", callback_data=f"delov_{oid}"))
        m.add(InlineKeyboardButton("Удалить все изменения", callback_data="clear_all_overrides"))
    m.add(InlineKeyboardButton("Назад", callback_data="menu_disc"))
    return m

def markup_extra_pick(cid):
    t = user_data[cid].get('extra_temp', {})
    m = InlineKeyboardMarkup(row_width=1)
    for i, d in enumerate(t.get('all_disc', [])):
        st = "✓ " if d in t.get('selected', set()) else ""
        m.add(InlineKeyboardButton(f"{st}{d[:40]}", callback_data=f"extp_{i}"))
    if not t.get('all_disc'):
        m.add(InlineKeyboardButton("Предметы не найдены", callback_data="menu_extra"))
    m.add(InlineKeyboardButton("Сохранить", callback_data="extra_save"))
    m.add(InlineKeyboardButton("Отмена", callback_data="menu_extra"))
    return m

def markup_extra_list(cid):
    m = InlineKeyboardMarkup(row_width=1)
    rows = db_get_extra_sources(cid)
    if not rows:
        m.add(InlineKeyboardButton("Ничего не добавлено", callback_data="menu_extra"))
    for rid, src_eid, label, subj in rows:
        m.add(InlineKeyboardButton(f"Удалить: {subj[:25]} ({label})", callback_data=f"delext_{rid}"))
    m.add(InlineKeyboardButton("Добавить предметы", callback_data="extra_add_role"))
    m.add(InlineKeyboardButton("Назад", callback_data="menu_disc"))
    return m

def show_main_menu(cid, message_id=None):
    settings = user_data.get(cid) or get_user_settings(cid)
    if not settings or not settings.get('entity_id'): return
    e_type, e_name = get_entity_info(settings['entity_id'])
    role, verified, _ = get_role(cid)
    role_labels = {
        'student': 'Студент', 'headman': 'Студент (Староста)',
        'teacher': 'Преподаватель', 'lab_staff': 'Лаборант', 'admin': 'Администратор'
    }
    role_label = role_labels.get(role, 'Студент')
    if e_type == "group":
        subs_str = ", ".join(s.upper() for s in settings.get('subgroups', []))
        profile_text = f"{role_label} | Группа {e_name} ({subs_str})"
    else:
        profile_text = f"{role_label} | {e_name}"
    text = f"Главное меню\n{profile_text}"
    if message_id:
        try: bot.edit_message_text(text, cid, message_id, reply_markup=markup_main_menu(cid))
        except: pass
    else:
        bot.send_message(cid, text, reply_markup=markup_main_menu(cid))

def begin_entity_selected(cid, e_type, eid, mode, edit_msg_id):
    today = datetime.date.today()
    raw = None
    try:
        raw = cached_fetch_json(eid,
            (today - datetime.timedelta(days=7)).strftime("%Y-%m-%d"),
            (today + datetime.timedelta(days=21)).strftime("%Y-%m-%d"), e_type)
    except: pass
    if mode == "reset":
        user_data[cid] = {'entity_id': eid, 'subgroups': [], 'excluded': set(), 'short_fio': False,
                           'auto_day': 6, 'auto_time': 13, 'digest_enabled': 0, 'digest_time': 8}
    else:
        old = user_data.get(cid) or get_user_settings(cid) or {}
        user_data[cid] = {**old, 'entity_id': eid, 'subgroups': [], 'excluded': set()}
    if e_type == "group":
        user_data[cid]['raw_temp'] = raw
        user_data[cid]['subgroups_list'] = ScheduleCore.extract_dynamic_subgroups(raw)
        if user_data[cid]['subgroups_list']: user_data[cid]['subgroups'] = [user_data[cid]['subgroups_list'][0]]
        save_user_settings(cid, user_data[cid])
        sub_mode = "onboard" if mode == "reset" else "sw"
        edit_or_send(cid, edit_msg_id, "Выберите подгруппу:", reply_markup=markup_subgroups(cid, sub_mode))
    else:
        if raw: user_data[cid]['all_disc'] = sorted(set(e['clean_title'] for e in ScheduleCore.parse_events(raw)))
        save_user_settings(cid, user_data[cid])
        if mode == "reset":
            edit_or_send(cid, edit_msg_id,
                "Выберите предметы, которые хотите исключить из расписания.\nЭто можно изменить позже в настройках.",
                reply_markup=markup_disc(cid, True))
        else:
            if edit_msg_id:
                try: bot.delete_message(cid, edit_msg_id)
                except: pass
            bot.send_message(cid, f"Расписание обновлено: {get_entity_info(eid)[1]}")
            show_main_menu(cid)

def begin_extra_source_pick(cid, e_type, eid, edit_msg_id):
    today = datetime.date.today()
    raw = None
    try:
        raw = cached_fetch_json(eid,
            (today - datetime.timedelta(days=7)).strftime("%Y-%m-%d"),
            (today + datetime.timedelta(days=60)).strftime("%Y-%m-%d"), e_type)
    except: pass
    disc = sorted(set(e['clean_title'] for e in ScheduleCore.parse_events(raw))) if raw else []
    _, label = get_entity_info(eid)
    user_data.setdefault(cid, {})
    user_data[cid]['extra_temp'] = {'entity_id': eid, 'e_type': e_type, 'label': label, 'all_disc': disc, 'selected': set()}
    edit_or_send(cid, edit_msg_id, f"Предметы из «{label}»:", reply_markup=markup_extra_pick(cid))

# === ИИ-ОБРАБОТЧИК ===
_ai_last_call = {}
_ai_call_lock = threading.Lock()
AI_COOLDOWN_SECONDS = int(os.getenv("AI_COOLDOWN_SECONDS", "8"))

def ai_rate_limited(cid):
    now = time.time()
    with _ai_call_lock:
        last = _ai_last_call.get(cid, 0)
        if now - last < AI_COOLDOWN_SECONDS:
            return True  # Не обновляем timestamp — иначе 쿨даун тянется бесконечно
        _ai_last_call[cid] = now
        return False

def parse_schedule_change_with_ai(cid, user_text, schedule_context):
    """Универсальный ИИ-разбор изменения расписания."""
    today = datetime.date.today()
    system_prompt = f"""Ты помощник для изменений в расписании ТГУ. Сегодня {today.strftime('%d.%m.%Y')}.

{schedule_context}

Задача: разобрать сообщение пользователя о переносе или отмене занятий.
Пользователь может писать о своих парах (если студент), о парах у своей группы (если преподаватель или лаборант), или произвольно.

Верни СТРОГО JSON (ничего кроме JSON):
{{
    "status": "success" | "clarify" | "not_schedule",
    "message": "уточняющий вопрос если clarify, иначе null",
    "action": "cancel" | "replace" | "add",
    "date": "YYYY-MM-DD",
    "date_ru": "ДД.ММ.ГГГГ (день недели)",
    "old_subject": "точное название предмета из расписания или null",
    "old_time": "HH:MM или null",
    "new_subject": "название новой пары или null",
    "new_type": "LECTURE|PRACTICE|LABORATORY|SEMINAR|EXAM|CONTROL_WORK|CONSULTATION или null",
    "new_teacher": "ФИО или null",
    "new_time": "HH:MM или null",
    "new_loc": "аудитория или null",
    "affects_all": true | false
}}

affects_all=true если изменение касается всей группы (преподаватель переносит пару, отменяет лекцию и т.п.)
affects_all=false если это личное изменение конкретного студента.

Правила:
- Если не хватает данных для точной идентификации пары — status=clarify
- Если сообщение вообще не о расписании — status=not_schedule  
- old_time ОБЯЗАТЕЛЬНО скопируй из расписания для правильного удаления пары
- Для cancel: new_subject=null, new_time=null
- Если "пар не будет", "уезжаю", "заболел" на весь день — action=cancel для каждой пары того дня"""

    try:
        response = ai_client.chat.completions.create(
            model=AI_MODEL,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_text}
            ],
            temperature=0.1
        )
        raw_text = response.choices[0].message.content or ""
        m = re.search(r'\{.*\}', raw_text, re.DOTALL)
        clean_json = m.group(0) if m else raw_text.replace('```json', '').replace('```', '').strip()
        return json.loads(clean_json)
    except Exception as e:
        logger.error(f"ИИ ошибка: {e}")
        return None

# === ФОНОВЫЕ ПРОЦЕССЫ ===
def auto_mailing_loop():
    last_run_hour = -1
    while True:
        now_tomsk = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=7)
        if now_tomsk.minute == 0 and now_tomsk.hour != last_run_hour:
            last_run_hour = now_tomsk.hour
            try:
                with sqlite3.connect(DB_FILE) as conn:
                    rows = conn.execute("SELECT user_id FROM users WHERE auto_day=? AND auto_time=?",
                                        (now_tomsk.weekday(), now_tomsk.hour)).fetchall()
                for row in rows:
                    uid = row[0]
                    s = get_user_settings(uid)
                    if not s or not s['entity_id']: continue
                    e_type, _ = get_entity_info(s['entity_id'])
                    df = (now_tomsk.date() - datetime.timedelta(days=now_tomsk.weekday()) + datetime.timedelta(days=7)).strftime("%Y-%m-%d")
                    dt = (now_tomsk.date() - datetime.timedelta(days=now_tomsk.weekday()) + datetime.timedelta(days=13)).strftime("%Y-%m-%d")
                    raw = cached_fetch_json(s['entity_id'], df, dt, e_type)
                    if raw and raw.get('grid'):
                        evs = apply_personal_overrides(ScheduleCore.parse_events(raw), uid, df, dt)
                        evs += fetch_extra_events(uid, df, dt)
                        f_ical, count = ScheduleCore.generate_ics(evs, s, e_type)
                        sub_url = build_subscribe_url(uid)
                        caption = f"Расписание на следующую неделю, {count} занятий."
                        if sub_url: caption += f"\nСсылка на календарь: {sub_url}"
                        bot.send_document(uid, (f"TSU_{df}.ics", f_ical), caption=caption)
            except Exception as e: logger.error(f"Ошибка рассылки: {e}")
        # Очистка устаревших изменений раз в день
        if now_tomsk.hour == 2 and now_tomsk.minute == 0:
            cleanup_old_overrides()
        time.sleep(40)

def daily_digest_loop():
    last_hour = -1
    while True:
        now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=7)
        if now.minute == 0 and now.hour != last_hour:
            last_hour = now.hour
            try:
                with sqlite3.connect(DB_FILE) as conn:
                    rows = conn.execute("SELECT user_id FROM users WHERE digest_enabled=1 AND digest_time=?",
                                        (now.hour,)).fetchall()
                today_str = now.strftime("%Y-%m-%d")
                for row in rows:
                    uid = row[0]
                    s = get_user_settings(uid)
                    if not s or not s.get('entity_id'): continue
                    e_type, _ = get_entity_info(s['entity_id'])
                    raw = cached_fetch_json(s['entity_id'], today_str, today_str, e_type)
                    events = apply_personal_overrides(ScheduleCore.parse_events(raw), uid, today_str, today_str) if raw else []
                    events += fetch_extra_events(uid, today_str, today_str)
                    visible = sorted(filter_visible_events(events, s, e_type), key=lambda x: x['dtstart'])
                    if not visible: continue  # Нет пар — не отправляем
                    lines = ["Расписание на сегодня:\n"]
                    for ev in visible:
                        emoji = TYPE_EMOJI.get(ev.get('lesson_type'), '◻️')
                        loc = ev.get('short_loc') or '—'
                        lines.append(f"{ev['dtstart'].strftime('%H:%M')} — {emoji} {ev['clean_title']} | {loc}")
                    try: bot.send_message(uid, "\n".join(lines))
                    except: pass
            except Exception as e: logger.error(f"Ошибка дайджеста: {e}")
        time.sleep(40)

def lab_reminder_loop():
    """Воскресенье 18:00 — напоминание лаборантам ввести расписание."""
    last_sent_week = None
    while True:
        now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=7)
        if now.weekday() == 6 and now.hour == 18 and now.minute == 0:
            week_key = now.strftime("%Y-W%W")
            if week_key != last_sent_week:
                last_sent_week = week_key
                today = now.date()
                next_monday = today + datetime.timedelta(days=7 - today.weekday())
                with sqlite3.connect(DB_FILE) as conn:
                    labs = conn.execute(
                        "SELECT user_id FROM roles WHERE role='lab_staff' AND verified=1"
                    ).fetchall()
                for (uid,) in labs:
                    try:
                        bot.send_message(uid,
                            f"Напоминание: введи расписание на неделю с {next_monday.strftime('%d.%m')}.\n"
                            "Главное меню → Лаборанты → Внести своё расписание")
                    except: pass
        time.sleep(50)

def rooms_cache_loop():
    while True:
        now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=7)
        if now.hour == 3 and now.minute == 0:
            update_rooms_cache()
            time.sleep(3600)
        time.sleep(50)

# === КОМАНДЫ АДМИНА ===
@bot.message_handler(commands=['ahelp'])
def admin_help(m):
    if str(m.chat.id) not in ADMIN_IDS: return
    bot.send_message(m.chat.id,
        "Команды администратора:\n\n"
        "/stats — статистика пользователей\n"
        "/broadcast [текст] — рассылка всем\n"
        "/addlab [user_id] [Имя Фамилия] — добавить лаборанта\n"
        "/addheadman [user_id] [group_id] — добавить старосту\n"
        "/pending — список заявок на верификацию\n"
        "/updaterooms — обновить кэш аудиторий")

@bot.message_handler(commands=['stats'])
def stats_cmd(m):
    if str(m.chat.id) not in ADMIN_IDS: return
    with sqlite3.connect(DB_FILE) as conn:
        total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        by_role = conn.execute("SELECT role, COUNT(*) FROM roles GROUP BY role").fetchall()
    role_lines = "\n".join(f"  {r}: {c}" for r, c in by_role)
    bot.send_message(m.chat.id, f"Пользователей всего: {total}\n\nПо ролям:\n{role_lines}")

@bot.message_handler(commands=['broadcast'])
def broadcast_cmd(m):
    if str(m.chat.id) not in ADMIN_IDS: return
    text = m.text.replace("/broadcast", "").strip()
    if not text: return
    with sqlite3.connect(DB_FILE) as conn:
        users = conn.execute("SELECT user_id FROM users").fetchall()
    for u in users:
        try: bot.send_message(u[0], text)
        except: pass
        time.sleep(0.05)
    bot.send_message(m.chat.id, "Рассылка завершена.")

@bot.message_handler(commands=['addlab'])
def add_lab(m):
    if str(m.chat.id) not in ADMIN_IDS: return
    parts = m.text.split()
    if len(parts) < 3:
        bot.reply_to(m, "Использование: /addlab <user_id> <Имя Фамилия>"); return
    try: target_id = int(parts[1])
    except: bot.reply_to(m, "Неверный user_id"); return
    full_name = " ".join(parts[2:])
    set_role(target_id, 'lab_staff', verified=True, verified_by=m.chat.id, full_name=full_name, dept="ЗПиЭ")
    bot.reply_to(m, f"Лаборант добавлен: {full_name} (ID: {target_id})")
    try: bot.send_message(target_id, "Вам открыт доступ лаборанта кафедры. Нажмите /start")
    except: pass

@bot.message_handler(commands=['addheadman'])
def add_headman(m):
    if not is_lab_or_admin(m.chat.id): return
    parts = m.text.split()
    if len(parts) < 3:
        bot.reply_to(m, "Использование: /addheadman <user_id> <group_id>"); return
    try: target_id = int(parts[1])
    except: bot.reply_to(m, "Неверный user_id"); return
    group_id = parts[2]
    group_name = GROUP_NAMES.get(group_id, group_id)
    set_role(target_id, 'headman', verified=True, verified_by=m.chat.id, group_id=group_id)
    bot.reply_to(m, f"Добавлен староста группы {group_name}: ID {target_id}")
    try: bot.send_message(target_id, f"Вам открыт доступ старосты группы {group_name}. Нажмите /start")
    except: pass

@bot.message_handler(commands=['pending'])
def pending_cmd(m):
    if not is_lab_or_admin(m.chat.id): return
    rows = get_pending_verifications()
    if not rows:
        bot.reply_to(m, "Заявок на верификацию нет."); return
    text = "Ожидают подтверждения:\n\n"
    kb = InlineKeyboardMarkup(row_width=2)
    for uid, role, name, group_id, _ in rows:
        role_ru = "преподаватель" if role == "teacher" else f"староста ({GROUP_NAMES.get(group_id, group_id)})"
        text += f"• {name} — {role_ru} (ID: {uid})\n"
        kb.row(
            InlineKeyboardButton(f"Принять: {name.split()[0]}", callback_data=f"verif_ok_{uid}"),
            InlineKeyboardButton("Отклонить", callback_data=f"verif_no_{uid}")
        )
    bot.reply_to(m, text, reply_markup=kb)

@bot.message_handler(commands=['updaterooms'])
def updaterooms_cmd(m):
    if not is_lab_or_admin(m.chat.id): return
    msg = bot.reply_to(m, "Обновляю кэш аудиторий...")
    def do_update():
        update_rooms_cache()
        try: bot.edit_message_text("Кэш аудиторий обновлён.", m.chat.id, msg.message_id)
        except: pass
    threading.Thread(target=do_update, daemon=True).start()

# === ОБРАБОТЧИКИ ПОЛЬЗОВАТЕЛЯ ===
@bot.message_handler(commands=['start'])
def start(m):
    cid = m.chat.id
    role, verified, group_id = get_role(cid)
    if role in ('teacher', 'headman') and not verified:
        bot.send_message(cid, "Ваша заявка ожидает подтверждения лаборантом кафедры.")
        return
    if role and verified:
        settings = get_user_settings(cid)
        if settings and settings.get('entity_id'):
            user_data[cid] = settings
            show_main_menu(cid)
            return
    bot.send_message(cid, "Добро пожаловать! Это бот расписания ТГУ.\n\nВыберите вашу роль:", reply_markup=markup_role_select())

@bot.message_handler(commands=['about'])
def about_cmd(m):
    bot.reply_to(m,
        "Бот расписания ТГУ\n\n"
        "Формирует файлы расписания (.ics) для подписки в Google Календаре, Apple Календаре и других приложениях. "
        "Отслеживает изменения в расписании и поддерживает внесение неофициальных переносов.\n\n"
        "Дополнительные возможности для студентов кафедры зоологии позвоночных и экологии: "
        "расписание лаборантов, запись в лабораторию.\n\n"
        "Хранятся только: номер группы, подгруппа, настройки уведомлений. Личные данные не запрашиваются.")

@bot.message_handler(commands=['about_calendar'])
def about_calendar_cmd(m):
    bot.reply_to(m,
        "Как добавить расписание в календарь\n\n"
        "После формирования расписания вы получаете .ics файл и ссылку на него.\n\n"
        "Ссылка удобнее файла: она автоматически обновляется при изменениях в расписании.\n\n"
        "Google Календарь (Android и веб):\n"
        "1. Откройте calendar.google.com\n"
        "2. Раздел «Другие календари» — нажмите «+» — «По URL»\n"
        "3. Вставьте ссылку — нажмите «Добавить календарь»\n\n"
        "Apple Календарь (iPhone, iPad, Mac):\n"
        "Нажмите кнопку «Скопировать ссылку» под расписанием, затем:\n"
        "iPhone/iPad: Настройки — Почта — Аккаунты — Добавить аккаунт — Другой — Добавить подписной календарь\n"
        "Mac: Файл — Новая подписка на календарь\n\n"
        "Outlook:\n"
        "Файл — Параметры учётной записи — Internet Calendars — Создать — вставьте ссылку")

# === ОБРАБОТЧИКИ СОСТОЯНИЙ ===
@bot.message_handler(func=lambda m: user_state.get(m.chat.id) == "wait_teacher_name")
def handle_teacher_name(m):
    cid = m.chat.id
    full_name = m.text.strip()
    if len(full_name) < 5:
        bot.reply_to(m, "Введите полное имя, например: Иванов Иван Иванович"); return
    user_state[cid] = None
    set_role(cid, 'teacher', verified=False, full_name=full_name, dept="ЗПиЭ")
    bot.send_message(cid, f"Заявка отправлена.\n\nИмя: {full_name}\nКафедра: Зоологии позвоночных и экологии\n\nЛаборант кафедры проверит вашу заявку.")
    notify_labs_about_verification(cid, 'teacher', full_name)

@bot.message_handler(func=lambda m: user_state.get(m.chat.id) == "wait_feedback")
def handle_feedback(m):
    user_state[m.chat.id] = None
    info = f"От: {m.from_user.first_name} (@{m.from_user.username} / ID: {m.chat.id})"
    for admin_id in ADMIN_IDS:
        try: bot.send_message(admin_id, f"Обратная связь:\n{info}\n\n{m.text}")
        except: pass
    bot.reply_to(m, "Сообщение отправлено.",
        reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Главное меню", callback_data="back_to_main")))

@bot.message_handler(func=lambda m: user_state.get(m.chat.id) == "wait_todo_text")
def handle_todo_text(m):
    cid = m.chat.id
    # Поддержка нескольких задач через Ctrl+Enter (несколько строк)
    tasks = [line.strip() for line in m.text.split('\n') if line.strip()]
    if not tasks:
        bot.reply_to(m, "Введите текст задачи."); return
    user_state[cid] = None
    with sqlite3.connect(DB_FILE) as conn:
        for task in tasks:
            if len(task) > 300: task = task[:300]
            conn.execute("INSERT INTO dept_todo (created_by, text) VALUES (?, ?)", (cid, task))
    bot.reply_to(m, f"Добавлено задач: {len(tasks)}.",
        reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("К списку дел", callback_data="menu_dept_todo")))

@bot.message_handler(func=lambda m: user_state.get(m.chat.id) == "wait_find_room")
def handle_find_room(m):
    cid = m.chat.id
    text = m.text.strip().lower()
    # Парсим корпус
    building_name = None
    for alias, bname in BUILDING_ALIASES.items():
        if alias in text:
            building_name = bname
            break
    if not building_name:
        bot.reply_to(m, "Корпус не распознан.\nДоступные: 1 (гк), 6 (химкорпус), 4, 13 (НИИББ)"); return
    # Парсим время
    time_result = parse_pair_time(text)
    if not time_result:
        bot.reply_to(m, "Время не распознано.\nФормат: «8:45-10:20» или «первая пара»"); return
    time_from, time_to = time_result
    # Дата — сегодня по умолчанию
    date_str = datetime.date.today().strftime("%Y-%m-%d")
    date_m = re.search(r'\b(\d{1,2}\.\d{1,2}\.?\d{0,4})\b', text)
    if date_m:
        try:
            d_str = date_m.group(1).rstrip('.')
            if d_str.count('.') == 1: d_str += f".{datetime.date.today().year}"
            date_str = datetime.datetime.strptime(d_str, "%d.%m.%Y").strftime("%Y-%m-%d")
        except: pass
    user_state[cid] = None
    msg = bot.reply_to(m, "Ищу свободные аудитории...")
    free_rooms, error = find_free_rooms(building_name, date_str, time_from, time_to)
    if error:
        bot.edit_message_text(error, cid, msg.message_id); return
    if not free_rooms:
        bot.edit_message_text(
            f"Свободных аудиторий в {building_name} с {time_from} до {time_to} нет.", cid, msg.message_id); return
    rooms_text = "\n".join(f"  {rname}" for _, rname in sorted(free_rooms, key=lambda x: x[1]))
    d_ru = datetime.datetime.strptime(date_str, "%Y-%m-%d").strftime("%d.%m.%Y")
    bot.edit_message_text(
        f"Свободные аудитории в {building_name}\n{d_ru}, {time_from}–{time_to}:\n\n{rooms_text}",
        cid, msg.message_id,
        reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Назад", callback_data="back_to_main")))

@bot.message_handler(func=lambda m: user_state.get(m.chat.id) == "wait_lab_time")
def handle_lab_time(m):
    cid = m.chat.id
    state_data = user_state.get(f"lab_data_{cid}", {})
    text = m.text.strip()
    if text.lower() in ["\u043d\u0435\u0442", "\u043d\u0435 \u0440\u0430\u0431\u043e\u0442\u0430\u044e", "-", "\u043e\u0442\u0441\u0443\u0442\u0441\u0442\u0432\u0443\u0435"]:
        dow = state_data.get('day')
        week_start = state_data.get('week_start')
        lab_user_id = state_data.get('lab_user_id', cid)
        save_lab_day(lab_user_id, week_start, dow, '', '', is_absent=True)
        user_state[cid] = None
        user_state.pop(f"lab_data_{cid}", None)
        weekdays = ["\u041f\u043e\u043d\u0435\u0434\u0435\u043b\u044c\u043d\u0438\u043a", "\u0412\u0442\u043e\u0440\u043d\u0438\u043a", "\u0421\u0440\u0435\u0434\u0430", "\u0427\u0435\u0442\u0432\u0435\u0440\u0433", "\u041f\u044f\u0442\u043d\u0438\u0446\u0430"]
        bot.reply_to(m, f"\u041e\u0442\u043c\u0435\u0447\u0435\u043d\u043e: {weekdays[dow]} \u2014 \u043d\u0435 \u0440\u0430\u0431\u043e\u0442\u0430\u0435\u0442.",
            reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("\u0412\u0432\u0435\u0441\u0442\u0438 \u0435\u0449\u0435 \u0434\u0435\u043d\u044c", callback_data="menu_lab_input")))
        return
    tm = re.search(r'(\d{1,2}:\d{2})\s*[-–—]\s*(\d{1,2}:\d{2})', text)
    name_part = None
    if tm:
        t_from, t_to = tm.group(1), tm.group(2)
        name_part = (text[:tm.start()] + text[tm.end():]).strip()
    else:
        result = parse_pair_time(text)
        if not result:
            bot.reply_to(m, "\u041d\u0435 \u043c\u043e\u0433\u0443 \u0440\u0430\u0441\u043f\u043e\u0437\u043d\u0430\u0442\u044c \u0432\u0440\u0435\u043c\u044f.\n\u0424\u043e\u0440\u043c\u0430\u0442: \u00ab10:00-14:00\u00bb [\u0424\u0430\u043c\u0438\u043b\u0438\u044f \u0418\u043c\u044f]")
            return
        t_from, t_to = result
    lab_user_id = state_data.get('lab_user_id', cid)
    if name_part:
        name_l = name_part.lower()
        with sqlite3.connect(DB_FILE) as conn:
            rows = conn.execute(
                "SELECT user_id, full_name FROM roles WHERE verified=1 AND role IN ('lab_staff','admin','teacher','headman') "
                "AND full_name IS NOT NULL"
            ).fetchall()
        for uid, fn in rows:
            if fn and fn.lower() == name_l:
                lab_user_id = uid
                break
            if fn and fn.lower().startswith(name_l):
                lab_user_id = uid
                break
        # Сохраняем выбранного лаборанта в состоянии для последующих действий
        state_data['lab_user_id'] = lab_user_id
        user_state[f"lab_data_{cid}"] = state_data
    dow = state_data.get('day')
    week_start = state_data.get('week_start')
    save_lab_day(lab_user_id, week_start, dow, t_from, t_to)
    user_state[cid] = None
    user_state.pop(f"lab_data_{cid}", None)
    weekdays = ["\u041f\u043e\u043d\u0435\u0434\u0435\u043b\u044c\u043d\u0438\u043a", "\u0412\u0442\u043e\u0440\u043d\u0438\u043a", "\u0421\u0440\u0435\u0434\u0430", "\u0427\u0435\u0442\u0432\u0435\u0440\u0433", "\u041f\u044f\u0442\u043d\u0438\u0446\u0430"]
    with sqlite3.connect(DB_FILE) as conn:
        fn = conn.execute("SELECT full_name FROM roles WHERE user_id=?", (lab_user_id,)).fetchone()
    who = (fn[0] if fn and fn[0] else f"ID {lab_user_id}") if lab_user_id != cid else "себя"
    bot.reply_to(m, f"\u0420\u0430\u0441\u043f\u0438\u0441\u0438\u0430\u043d\u0438\u0435 \u0434\u043b\u044f {who}: {weekdays[dow]} {t_from}\u2013{t_to} \u0441\u043e\u0445\u0440\u0430\u043d\u0435\u043d\u043e.",
        reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("\u0412\u0432\u0435\u0441\u0442\u0438 \u0435\u0449\u0435 \u0434\u0435\u043d\u044c", callback_data="menu_lab_input")))
@bot.message_handler(func=lambda m: user_state.get(m.chat.id) == "wait_lab_booking")
def handle_lab_booking(m):
    cid = m.chat.id
    text = m.text.strip()
    result = parse_pair_time(text)
    if not result:
        bot.reply_to(m, "Не могу распознать время.\nФормат: «10:00-12:00» или «вторая пара»"); return
    t_from, t_to = result
    today = datetime.date.today()
    settings = user_data.get(cid) or get_user_settings(cid)
    group_id = settings.get('entity_id') if settings else None
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute(
            "INSERT INTO lab_bookings (user_id, group_id, date, time_from, time_to) VALUES (?, ?, ?, ?, ?)",
            (cid, group_id, today.strftime("%Y-%m-%d"), t_from, t_to)
        )
    user_state[cid] = None
    # Уведомить лаборантов
    group_name = GROUP_NAMES.get(group_id, group_id or "?")
    notify_text = f"Новая запись в лабораторию:\nГруппа {group_name}\n{today.strftime('%d.%m.%Y')}, {t_from}–{t_to}"
    with sqlite3.connect(DB_FILE) as conn:
        labs = conn.execute("SELECT user_id FROM roles WHERE role='lab_staff' AND verified=1").fetchall()
    for (uid,) in labs:
        try: bot.send_message(uid, notify_text)
        except: pass
    # Проверка на пересечение с рабочим временем лаборантов
    week_start = (today - datetime.timedelta(days=today.weekday())).strftime("%Y-%m-%d")
    dow = today.weekday()
    with sqlite3.connect(DB_FILE) as conn:
        lab_times = conn.execute(
            "SELECT time_from, time_to, is_absent FROM lab_schedule WHERE week_start=? AND day_of_week=?",
            (week_start, dow)
        ).fetchall()
    # Проверяем пересечение
    has_overlap = False
    for lf, lt, is_absent in lab_times:
        if is_absent or not lf or not lt: continue
        try:
            lf_dt = datetime.datetime.strptime(lf, "%H:%M")
            lt_dt = datetime.datetime.strptime(lt, "%H:%M")
            bf_dt = datetime.datetime.strptime(t_from, "%H:%M")
            bt_dt = datetime.datetime.strptime(t_to, "%H:%M")
            if bf_dt < lt_dt and bt_dt > lf_dt:
                has_overlap = True; break
        except: pass
    response = f"Запись в лабораторию принята на {today.strftime('%d.%m')}, {t_from}–{t_to}."
    if not has_overlap:
        response += "\n\nОбратите внимание: выбранное время не совпадает с рабочим временем лаборантов. Ключи от лаборатории можно взять у сотрудников Зоологического музея."
    bot.reply_to(m, response,
        reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Главное меню", callback_data="back_to_main")))

@bot.message_handler(func=lambda m: user_state.get(m.chat.id) == "wait_group_override_text")
def handle_group_override_text(m):
    cid = m.chat.id
    if not ai_client:
        bot.reply_to(m, "ИИ-разбор недоступен. Проверьте настройки сервера."); return
    if ai_rate_limited(cid):
        bot.reply_to(m, "Подождите несколько секунд и попробуйте снова."); return

    state = user_state.get(f"govr_{cid}", {})
    target_group_id = state.get('group_id')

    # Получаем расписание целевой группы для контекста ИИ
    today = datetime.date.today()
    df = today.strftime("%Y-%m-%d")
    dt = (today + datetime.timedelta(days=14)).strftime("%Y-%m-%d")

    schedule_context = ""
    if target_group_id:
        e_type, _ = get_entity_info(target_group_id)
        raw = cached_fetch_json(target_group_id, df, dt, e_type)
        if raw:
            evs = ScheduleCore.parse_events(raw)
            lines = [f"Расписание группы {GROUP_NAMES.get(target_group_id, target_group_id)}:"]
            for ev in evs[:20]:
                lines.append(f"- {ev['dtstart'].strftime('%d.%m.%Y')} {ev['dtstart'].strftime('%H:%M')} | {ev['clean_title']} | {ev.get('short_loc','')}")
            schedule_context = "\n".join(lines)

    msg = bot.reply_to(m, "Анализирую...")
    data = parse_schedule_change_with_ai(cid, m.text, schedule_context)

    if not data:
        bot.edit_message_text("Не удалось разобрать сообщение. Попробуйте переформулировать.", cid, msg.message_id); return
    if data.get('status') == 'not_schedule':
        bot.edit_message_text("Это не похоже на изменение расписания.", cid, msg.message_id); return
    if data.get('status') == 'clarify':
        user_state[f"ai_history_{cid}"] = m.text + f"\nВопрос: {data.get('message')}"
        bot.edit_message_text(f"Уточнение:\n{safe_md(data.get('message'))}", cid, msg.message_id, parse_mode="Markdown"); return

    user_state.pop(f"ai_history_{cid}", None)
    user_state[f"pending_govr_{cid}"] = {**data, 'group_id': target_group_id}

    # Формируем подтверждение
    action_ru = {"cancel": "Отмена пары", "replace": "Перенос пары", "add": "Добавление пары"}
    text = f"{action_ru.get(data.get('action'), 'Изменение')}\n"
    text += f"Дата: {data.get('date_ru', data.get('date', '?'))}\n"
    if data.get('old_subject'):
        text += f"Пара: {data['old_subject']}"
        if data.get('old_time'): text += f" в {data['old_time']}"
        text += "\n"
    if data.get('action') in ('replace', 'add') and data.get('new_subject'):
        text += f"Новая пара: {data['new_subject']}"
        if data.get('new_time'): text += f" в {data['new_time']}"
        if data.get('new_loc'): text += f" | {data['new_loc']}"
        text += "\n"
    if target_group_id:
        text += f"Группа: {GROUP_NAMES.get(target_group_id, target_group_id)}\n"
    text += "\nИзменение коснётся всех студентов группы."

    kb = InlineKeyboardMarkup()
    kb.row(
        InlineKeyboardButton("Сохранить", callback_data="govr_confirm"),
        InlineKeyboardButton("Отмена", callback_data="back_to_main")
    )
    bot.edit_message_text(text, cid, msg.message_id, reply_markup=kb)

@bot.message_handler(func=lambda m: str(user_state.get(m.chat.id, "")).startswith("wait_group") or
                                     str(user_state.get(m.chat.id, "")).startswith("wait_teacher"))
def search_entity_handler(m):
    raw_state = user_state[m.chat.id]
    if raw_state in ("wait_teacher_name",): return
    base = "wait_group" if raw_state.startswith("wait_group") else "wait_teacher"
    mode_map = {
        "wait_group": "reset", "wait_group_sw": "sw", "wait_group_extra": "extra",
        "wait_group_for_override": "override",
        "wait_teacher": "reset", "wait_teacher_sw": "sw", "wait_teacher_extra": "extra",
    }
    mode = mode_map.get(raw_state, "reset")
    query = m.text.strip().lower()
    matches = []
    if base == "wait_group":
        for name, eid in ALL_GROUPS.items():
            if query in name.lower(): matches.append(('group', name, eid))
    else:
        for name, eid in ALL_TEACHERS.items():
            if query in name.lower(): matches.append(('teacher', name, eid))

    if not matches:
        pool = ALL_GROUPS if base == "wait_group" else ALL_TEACHERS
        suggestions = difflib.get_close_matches(query, [n.lower() for n in pool.keys()], n=3, cutoff=0.5)
        if suggestions:
            bot.reply_to(m, "Не найдено. Возможно, вы имели в виду:\n" + "\n".join(f"• {s}" for s in suggestions))
        else:
            bot.reply_to(m, "Не найдено. Попробуйте ещё раз.")
        return

    cid = m.chat.id
    if mode == "override":
        # Выбор группы для группового переноса
        if len(matches) == 1:
            user_state[cid] = "wait_group_override_text"
            user_state[f"govr_{cid}"] = {'group_id': matches[0][2]}
            user_state[cid] = "wait_group_override_text"
            group_name = matches[0][1]
            bot.send_message(cid,
                f"Группа: {group_name}\n\nОпишите изменение расписания. Можно просто переслать сообщение преподавателя или написать своими словами:")
        else:
            markup = InlineKeyboardMarkup(row_width=1)
            for et, en, ei in matches[:10]:
                markup.add(InlineKeyboardButton(en, callback_data=f"govr_grp_{ei}"))
            bot.send_message(cid, "Выберите группу:", reply_markup=markup)
        return

    if len(matches) == 1:
        user_state[cid] = None
        e_type, e_name, e_id = matches[0]
        if mode == "extra": begin_extra_source_pick(cid, e_type, e_id, None)
        else:
            msg = bot.send_message(cid, "Загружаю данные...")
            begin_entity_selected(cid, e_type, e_id, mode, msg.message_id)
    elif len(matches) <= 15:
        suffix = {"reset": "", "sw": "_sw", "extra": "_extra"}.get(mode, "")
        markup = InlineKeyboardMarkup(row_width=1)
        for et, en, ei in matches:
            markup.add(InlineKeyboardButton(en, callback_data=f"sel_{'g' if et == 'group' else 't'}_{ei}{suffix}"))
        bot.send_message(cid, "Выберите:", reply_markup=markup)
    else:
        bot.reply_to(m, "Слишком много совпадений. Уточните запрос.")

@bot.message_handler(func=lambda m: str(user_state.get(m.chat.id, "")).startswith("wait_date_"))
def handle_manual_date(m):
    eid = user_state[m.chat.id].replace("wait_date_", "")
    try:
        p = m.text.replace(" ", "").split("-")
        df = datetime.datetime.strptime(p[0], "%d.%m.%Y").strftime("%Y-%m-%d")
        dt = datetime.datetime.strptime(p[1], "%d.%m.%Y").strftime("%Y-%m-%d")
        user_state[m.chat.id] = None
        load_schedule(m.chat.id, eid, df, dt)
    except: bot.reply_to(m, "Ожидается формат: ДД.ММ.ГГГГ - ДД.ММ.ГГГГ")

# Личные изменения через ИИ (для студентов)
@bot.message_handler(func=lambda m: m.text and not m.text.startswith('/') and
                     user_state.get(m.chat.id) not in [
                         "wait_group", "wait_teacher", "wait_feedback", "wait_teacher_name",
                         "wait_todo_text", "wait_find_room", "wait_lab_time",
                         "wait_lab_booking", "wait_group_override_text", "wait_group_for_override"
                     ] and not str(user_state.get(m.chat.id, "")).startswith("wait_date_"))
def handle_smart_message(m):
    cid = m.chat.id
    if not ai_client: return
    if cid not in user_data:
        s = get_user_settings(cid)
        if s: user_data[cid] = s
        else: return
    if ai_rate_limited(cid):
        bot.reply_to(m, "Подождите несколько секунд."); return

    settings = user_data[cid]
    e_type, _ = get_entity_info(settings['entity_id'])
    today = datetime.date.today()
    df = today.strftime("%Y-%m-%d")
    dt = (today + datetime.timedelta(days=7)).strftime("%Y-%m-%d")
    raw = cached_fetch_json(settings['entity_id'], df, dt, e_type)
    events = ScheduleCore.parse_events(raw) if raw else []
    schedule_lines = ["Расписание пользователя:"]
    for ev in filter_visible_events(events, settings, e_type)[:20]:
        schedule_lines.append(f"- {ev['dtstart'].strftime('%d.%m.%Y')} {ev['dtstart'].strftime('%H:%M')} | {ev['clean_title']} ({ev.get('lesson_type','')}) | {ev.get('short_loc','')}")
    schedule_context = "\n".join(schedule_lines)

    msg = bot.reply_to(m, "Анализирую...")
    data = parse_schedule_change_with_ai(cid, m.text, schedule_context)

    if not data or data.get('status') == 'not_schedule':
        bot.edit_message_text("Не понял. Если хотите изменить расписание — напишите, например: «Зоология в пятницу отменена».", cid, msg.message_id); return
    if data.get('status') == 'clarify':
        bot.edit_message_text(f"Уточнение:\n{safe_md(data.get('message'))}", cid, msg.message_id, parse_mode="Markdown"); return

    role, verified, _ = get_role(cid)

    # Если affects_all и пользователь — старста/препод/лаборант, предлагаем сохранить для группы
    if data.get('affects_all') and can_make_group_override(cid) and e_type == "group":
        user_state[f"pending_govr_{cid}"] = {**data, 'group_id': settings['entity_id']}
        kb = InlineKeyboardMarkup()
        kb.row(
            InlineKeyboardButton("Для всей группы", callback_data="govr_confirm"),
            InlineKeyboardButton("Только для меня", callback_data="ai_save_personal"),
        )
        kb.add(InlineKeyboardButton("Отмена", callback_data="back_to_main"))
        action_ru = {"cancel": "Отмена", "replace": "Перенос", "add": "Добавление"}
        text = f"{action_ru.get(data.get('action'), 'Изменение')}: {data.get('date_ru', '')}\n"
        if data.get('old_subject'): text += f"Пара: {data['old_subject']}\n"
        text += "\nЭто изменение касается всей группы или только вас?"
        user_state[f"ai_{cid}"] = data
        bot.edit_message_text(text, cid, msg.message_id, reply_markup=kb)
        return

    user_state[f"ai_{cid}"] = data
    action_ru = {"cancel": "Отмена пары", "replace": "Перенос пары", "add": "Добавление пары"}
    text = f"{action_ru.get(data.get('action'), 'Изменение')}\n{data.get('date_ru', data.get('date', ''))}\n"
    if data.get('old_subject'):
        text += f"Пара: {data['old_subject']}"
        if data.get('old_time'): text += f" в {data['old_time']}"
        text += "\n"
    if data.get('action') in ('replace', 'add') and data.get('new_subject'):
        text += f"Новая пара: {data['new_subject']}"
        if data.get('new_time'): text += f" в {data['new_time']}"
        if data.get('new_loc'): text += f" | {data['new_loc']}"
    kb = InlineKeyboardMarkup().add(
        InlineKeyboardButton("Сохранить", callback_data="ai_save_personal"),
        InlineKeyboardButton("Отмена", callback_data="back_to_main"))
    bot.edit_message_text(text, cid, msg.message_id, reply_markup=kb)

def load_schedule(cid, eid, df, dt, mid=None):
    if mid: bot.edit_message_text("Загружаю расписание...", cid, mid)
    else: msg = bot.send_message(cid, "Загружаю расписание..."); mid = msg.message_id
    e_type, e_name = get_entity_info(eid)
    try:
        raw = cached_fetch_json(eid, df, dt, e_type)
        if not raw or not raw.get('grid'):
            bot.edit_message_text("Расписание на этот период пустое.", cid, mid,
                reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Назад", callback_data="back_to_main"))); return
        events = apply_personal_overrides(ScheduleCore.parse_events(raw), cid, df, dt)
        if e_type == "group":
            events = apply_group_overrides(events, eid, df, dt)
        extra_events = fetch_extra_events(cid, df, dt)
        if extra_events:
            events = sorted(events + extra_events, key=lambda x: x['dtstart'])
        if events:
            if cid not in user_data:
                _s = get_user_settings(cid) or {}
                user_data[cid] = {
                    'entity_id': _s.get('entity_id'),
                    'subgroups': _s.get('subgroups', []),
                    'excluded': set(_s.get('excluded', [])),
                    'short_fio': _s.get('short_fio', False),
                    'reminder': 0,
                    'auto_day': _s.get('auto_day', 6),
                    'auto_time': _s.get('auto_time', 13),
                    'digest_enabled': _s.get('digest_enabled', 0),
                    'digest_time': _s.get('digest_time', 8),
                }
            if not user_data[cid].get('entity_id'):
                bot.edit_message_text("Не задана группа или преподаватель. Настройте профиль через /start.", cid, mid,
                    reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Назад", callback_data="back_to_main"))); return
            diff_and_update_snapshot(cid, df, dt, events, user_data.get(cid, {}), e_type)
            user_data[cid]['name'] = f"TSU_{e_name}_{df}.ics"
            f_ical, count = ScheduleCore.generate_ics(events, user_data.get(cid, {}), e_type)
            bot.delete_message(cid, mid)
            caption = f"Расписание: {count} занятий."
            bot.send_document(cid, (user_data[cid]['name'], f_ical), caption=caption, reply_markup=markup_download(cid))
        else:
            bot.edit_message_text("Расписание на этот период пустое.", cid, mid,
                reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Назад", callback_data="back_to_main")))
    except Exception as e:
        logger.error(f"Ошибка загрузки расписания: {e}")
        bot.edit_message_text("Не удалось загрузить расписание. Проверьте подключение к серверу расписания или попробуйте позже.", cid, mid,
            reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Назад", callback_data="back_to_main")))

# === CALLBACK-ОБРАБОТЧИК ===
@bot.callback_query_handler(func=lambda c: True)
def cb(c):
    cid = c.message.chat.id
    if cid not in user_data and get_user_settings(cid):
        user_data[cid] = get_user_settings(cid)

    # --- ВЕРИФИКАЦИЯ ---
    if c.data.startswith("verif_ok_"):
        if not is_lab_or_admin(cid): return
        uid = int(c.data.split("_")[2])
        role, _, group_id = get_role(uid)
        if role not in ('teacher', 'headman'):
            bot.answer_callback_query(c.id, "Пользователь не найден.", show_alert=True); return
        set_role(uid, role, verified=True, verified_by=cid)
        with sqlite3.connect(DB_FILE) as conn:
            row = conn.execute("SELECT full_name FROM roles WHERE user_id=?", (uid,)).fetchone()
        name = row[0] if row else "Пользователь"
        try: bot.edit_message_text(f"Подтверждён: {name}", cid, c.message.message_id)
        except: pass
        bot.send_message(uid, "Доступ подтверждён. Нажмите /start")

    elif c.data.startswith("verif_no_"):
        if not is_lab_or_admin(cid): return
        uid = int(c.data.split("_")[2])
        with sqlite3.connect(DB_FILE) as conn:
            conn.execute("DELETE FROM roles WHERE user_id=? AND verified=0", (uid,))
        try: bot.edit_message_text("Заявка отклонена.", cid, c.message.message_id)
        except: pass
        bot.send_message(uid, "Ваша заявка отклонена. По вопросам обратитесь к лаборанту кафедры.")

    # --- ВЫБОР РОЛИ ---
    elif c.data == "newrole_student":
        set_role(cid, 'student', verified=True)
        bot.edit_message_text("Вы студент. Выберите тип вашего расписания:", cid, c.message.message_id, reply_markup=markup_roles())

    elif c.data == "newrole_teacher":
        user_state[cid] = "wait_teacher_name"
        bot.edit_message_text("Введите ваше полное имя (как в расписании ТГУ):", cid, c.message.message_id)

    elif c.data == "role_student":
        user_state[cid] = "wait_group"
        bot.edit_message_text("Введите номер своей учебной группы (например: 012345):", cid, c.message.message_id)

    elif c.data == "role_teacher":
        user_state[cid] = "wait_teacher"
        bot.edit_message_text("Введите вашу фамилию:", cid, c.message.message_id)

    # --- ГЛАВНОЕ МЕНЮ ---
    elif c.data == "back_to_main":
        user_state[cid] = None
        if c.message.content_type == 'document':
            try: bot.delete_message(cid, c.message.message_id)
            except: pass
            show_main_menu(cid)
        else: show_main_menu(cid, c.message.message_id)

    # --- РАСПИСАНИЕ ---
    elif c.data == "menu_dates":
        if cid not in user_data or not user_data[cid].get('entity_id'):
            s = get_user_settings(cid)
            if s: user_data[cid] = s
        if user_data.get(cid, {}).get('entity_id'):
            bot.edit_message_text("Выберите период:", cid, c.message.message_id,
                reply_markup=markup_dates(user_data[cid]['entity_id']))

    elif c.data.startswith("date_"):
        _, p, eid = c.data.split("_", 2)
        if p == "manual":
            user_state[cid] = f"wait_date_{eid}"
            bot.send_message(cid, "Введите период в формате ДД.ММ.ГГГГ - ДД.ММ.ГГГГ:")
        else:
            mon = datetime.date.today() - datetime.timedelta(days=datetime.date.today().weekday())
            if p == "next": mon += datetime.timedelta(days=7)
            load_schedule(cid, eid, mon.strftime("%Y-%m-%d"), (mon + datetime.timedelta(days=6)).strftime("%Y-%m-%d"), c.message.message_id)

    elif c.data == "copy_cal_link":
        sub_url = build_subscribe_url(cid)
        if sub_url:
            bot.answer_callback_query(c.id, "Ссылка готова", show_alert=False)
            bot.send_message(cid, f"Ссылка на календарь (скопируйте вручную):\n{sub_url}\n\nДобавьте её в Google Календарь (По URL) или Apple Календарь. Подробнее: /about_calendar")
        else:
            bot.answer_callback_query(c.id, "Ссылка недоступна", show_alert=True)

    elif c.data == "regen_cal_token":
        if not PUBLIC_BASE_URL:
            bot.answer_callback_query(c.id, "PUBLIC_BASE_URL не задан", show_alert=True); return
        new_token = regenerate_calendar_token(cid)
        sub_url = f"{PUBLIC_BASE_URL}/calendar/{new_token}.ics"
        bot.answer_callback_query(c.id, "Токен обновлён", show_alert=False)
        bot.send_message(cid, f"Новая ссылка на календарь:\n{sub_url}\n\nСтарая ссылка больше не действует.")

    # --- НАСТРОЙКИ ---
    elif c.data == "menu_settings_hub":
        bot.edit_message_text("Настройки:", cid, c.message.message_id, reply_markup=markup_settings_hub(cid))

    elif c.data == "menu_profile":
        if cid not in user_data:
            s = get_user_settings(cid)
            if s: user_data[cid] = s
        e_type = get_entity_info(user_data[cid]['entity_id'])[0] if user_data.get(cid, {}).get('entity_id') else "group"
        bot.edit_message_text("Профиль:", cid, c.message.message_id, reply_markup=markup_profile(cid, e_type))

    elif c.data == "menu_disc":
        bot.edit_message_text("Предметы:", cid, c.message.message_id, reply_markup=markup_disc_hub())

    elif c.data == "menu_prefs":
        if cid not in user_data:
            s = get_user_settings(cid)
            if s: user_data[cid] = s
        if user_data.get(cid):
            bot.edit_message_text("Уведомления и рассылка:", cid, c.message.message_id, reply_markup=markup_prefs(cid))

    elif c.data == "menu_subgroups":
        bot.edit_message_text("Выберите подгруппу:", cid, c.message.message_id, reply_markup=markup_subgroups(cid, "edit"))

    elif c.data == "menu_feedback":
        user_state[cid] = "wait_feedback"
        bot.edit_message_text("Напишите ваше сообщение — мы его получим:", cid, c.message.message_id,
            reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Отмена", callback_data="back_to_main")))

    elif c.data == "reset_profile":
        with sqlite3.connect(DB_FILE) as conn:
            conn.execute("DELETE FROM users WHERE user_id=?", (cid,))
            conn.execute("DELETE FROM roles WHERE user_id=?", (cid,))
        user_data.pop(cid, None)
        bot.edit_message_text("Выберите тип вашего расписания:", cid, c.message.message_id, reply_markup=markup_roles())

    elif c.data.startswith("toggle_"):
        s = user_data[cid]
        if c.data == "toggle_aday": s['auto_day'] = 5 if s.get('auto_day',6)==-1 else (6 if s.get('auto_day',6)==5 else -1)
        elif c.data == "toggle_atime": s['auto_time'] = 13 if s.get('auto_time',13)==8 else (19 if s.get('auto_time',13)==13 else 8)
        elif c.data == "toggle_digest": s['digest_enabled'] = 0 if s.get('digest_enabled',0) else 1
        elif c.data == "toggle_dtime": s['digest_time'] = 13 if s.get('digest_time',8)==8 else (19 if s.get('digest_time',8)==13 else 8)
        save_user_settings(cid, s)
        bot.edit_message_reply_markup(cid, c.message.message_id, reply_markup=markup_prefs(cid))

    elif c.data.startswith("tsub_"):
        _, sub, mode = c.data.split("_", 2)
        subs = user_data[cid].get('subgroups', [])
        if sub in subs: subs.remove(sub)
        else: subs.append(sub)
        user_data[cid]['subgroups'] = subs
        save_user_settings(cid, user_data[cid])
        bot.edit_message_reply_markup(cid, c.message.message_id, reply_markup=markup_subgroups(cid, mode))

    elif c.data == "sw_finish":
        raw = user_data[cid].pop('raw_temp', None)
        update_disciplines_for_subgroup(cid, raw, "group")
        save_user_settings(cid, user_data[cid])
        subs_str = ", ".join(s.upper() for s in user_data[cid].get('subgroups', []))
        try:
            bot.edit_message_text(f"Готово. Подгруппа(ы): {subs_str}", cid, c.message.message_id)
        except: pass
        show_main_menu(cid)

    elif c.data == "onb_step_disc":
        raw = user_data[cid].pop('raw_temp', None)
        update_disciplines_for_subgroup(cid, raw, "group")
        save_user_settings(cid, user_data[cid])
        bot.edit_message_text(
            "Выберите предметы, которые хотите исключить из расписания.\nОбычно это предметы другой подгруппы или предметы по выбору, которые вы не посещаете.",
            cid, c.message.message_id, reply_markup=markup_disc(cid, True))

    elif c.data == "onboard_finish":
        save_user_settings(cid, user_data[cid])
        bot.edit_message_text("Настройка завершена. Выберите период:", cid, c.message.message_id,
            reply_markup=markup_dates(user_data[cid]['entity_id']))

    # --- ПРЕДМЕТЫ ---
    elif c.data == "menu_disc_list":
        try: bot.edit_message_text("Обновляю список предметов...", cid, c.message.message_id)
        except: pass
        try:
            e_type = get_entity_info(user_data[cid]['entity_id'])[0]
            raw = cached_fetch_json(user_data[cid]['entity_id'],
                (datetime.date.today()-datetime.timedelta(days=7)).strftime("%Y-%m-%d"),
                (datetime.date.today()+datetime.timedelta(days=21)).strftime("%Y-%m-%d"), e_type)
            update_disciplines_for_subgroup(cid, raw, e_type)
        except: pass
        try: bot.edit_message_text("Выберите предметы для исключения:", cid, c.message.message_id, reply_markup=markup_disc(cid, False))
        except: pass

    elif c.data == "menu_overrides":
        bot.edit_message_text("Мои изменения расписания (нажмите для удаления):", cid, c.message.message_id, reply_markup=markup_overrides(cid))

    elif c.data.startswith("delov_"):
        oid = int(c.data.split("_")[1])
        with sqlite3.connect(DB_FILE) as conn:
            conn.execute("DELETE FROM overrides WHERE id=? AND user_id=?", (oid, cid))
        bot.answer_callback_query(c.id, "Удалено")
        try: bot.edit_message_reply_markup(cid, c.message.message_id, reply_markup=markup_overrides(cid))
        except: pass

    elif c.data == "clear_all_overrides":
        with sqlite3.connect(DB_FILE) as conn:
            conn.execute("DELETE FROM overrides WHERE user_id=?", (cid,))
        bot.answer_callback_query(c.id, "Все изменения удалены")
        try: bot.edit_message_text("Все личные изменения расписания удалены.", cid, c.message.message_id,
            reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Назад", callback_data="menu_disc")))
        except: pass

    elif c.data.startswith("d_") or c.data.startswith("do_"):
        is_onb = c.data.startswith("do_")
        idx = int(c.data.split('_')[1])
        if 'all_disc' not in user_data[cid] or idx >= len(user_data[cid]['all_disc']):
            bot.answer_callback_query(c.id, "Ошибка. Вернитесь в меню.", show_alert=True); return
        name = user_data[cid]['all_disc'][idx].lower()
        if name in user_data[cid]['excluded']: user_data[cid]['excluded'].remove(name)
        else: user_data[cid]['excluded'].add(name)
        save_user_settings(cid, user_data[cid])
        bot.edit_message_reply_markup(cid, c.message.message_id, reply_markup=markup_disc(cid, is_onb))

    # --- ДОПОЛНИТЕЛЬНЫЕ ПРЕДМЕТЫ ---
    elif c.data == "menu_extra":
        bot.edit_message_text("Дополнительные предметы:", cid, c.message.message_id, reply_markup=markup_extra_list(cid))

    elif c.data == "extra_add_role":
        bot.edit_message_text("Откуда добавить предметы?", cid, c.message.message_id, reply_markup=markup_roles_extra())

    elif c.data == "role_student_extra":
        user_state[cid] = "wait_group_extra"
        bot.edit_message_text("Введите номер группы:", cid, c.message.message_id)

    elif c.data == "role_teacher_extra":
        user_state[cid] = "wait_teacher_extra"
        bot.edit_message_text("Введите фамилию преподавателя:", cid, c.message.message_id)

    elif c.data.startswith("extp_"):
        idx = int(c.data.split("_")[1])
        t = user_data.get(cid, {}).get('extra_temp')
        if not t or idx >= len(t['all_disc']):
            bot.answer_callback_query(c.id, "Ошибка, начните заново.", show_alert=True)
        else:
            name = t['all_disc'][idx]
            if name in t['selected']: t['selected'].remove(name)
            else: t['selected'].add(name)
            bot.edit_message_reply_markup(cid, c.message.message_id, reply_markup=markup_extra_pick(cid))

    elif c.data == "extra_save":
        t = user_data.get(cid, {}).pop('extra_temp', None)
        if t and t.get('selected'):
            for subj in t['selected']:
                db_add_extra_source(cid, t['entity_id'], t['label'], subj)
            bot.answer_callback_query(c.id, f"Добавлено предметов: {len(t['selected'])}")
        else: bot.answer_callback_query(c.id, "Ничего не выбрано.")
        bot.edit_message_text("Дополнительные предметы:", cid, c.message.message_id, reply_markup=markup_extra_list(cid))

    elif c.data.startswith("delext_"):
        rid = int(c.data.split("_")[1])
        db_delete_extra_source(rid, cid)
        bot.answer_callback_query(c.id, "Удалено")
        try: bot.edit_message_reply_markup(cid, c.message.message_id, reply_markup=markup_extra_list(cid))
        except: pass

    # --- ВЫБОР ГРУППЫ/ПРЕПОДАВАТЕЛЯ ---
    elif c.data.startswith("sel_g_") or c.data.startswith("sel_t_"):
        raw_id = c.data[6:]
        e_type = 'group' if c.data.startswith("sel_g_") else 'teacher'
        if raw_id.endswith("_sw"): mode, eid = "sw", raw_id[:-3]
        elif raw_id.endswith("_extra"): mode, eid = "extra", raw_id[:-6]
        else: mode, eid = "reset", raw_id
        if mode == "extra": begin_extra_source_pick(cid, e_type, eid, c.message.message_id)
        else: begin_entity_selected(cid, e_type, eid, mode, c.message.message_id)

    # --- ЛАБОРАНТЫ ---
    elif c.data == "menu_lab_view":
        today = datetime.date.today()
        week_start = today - datetime.timedelta(days=today.weekday())
        text = get_lab_schedule_text(week_start)
        kb = InlineKeyboardMarkup(row_width=1)
        # Кнопка записи только для студентов кафедры
        role, verified, _ = get_role(cid)
        settings = user_data.get(cid) or get_user_settings(cid)
        if settings and settings.get('entity_id'):
            _, g_name = get_entity_info(settings['entity_id'])
            if is_dept_group(g_name) or role in ('lab_staff', 'admin', 'teacher', 'headman'):
                kb.add(InlineKeyboardButton("Записаться в лабораторию", callback_data="menu_lab_book"))
        kb.add(InlineKeyboardButton("Назад", callback_data="back_to_main"))
        bot.edit_message_text(text, cid, c.message.message_id, reply_markup=kb)

    elif c.data == "menu_lab_book":
        user_state[cid] = "wait_lab_booking"
        bot.edit_message_text(
            "Введите время, когда хотите прийти в лабораторию:\n\n"
            "Формат: «10:00-12:00» или «вторая пара»\n"
            "Запись на сегодня.",
            cid, c.message.message_id,
            reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Отмена", callback_data="back_to_main")))

    elif c.data == "menu_lab_section":
        if not is_lab_or_admin(cid): return
        bot.edit_message_text("🧪 Лаборатория:", cid, c.message.message_id, reply_markup=markup_lab_section(cid))

    elif c.data == "menu_lab_input":
        if not is_lab_or_admin(cid): return
        today = datetime.date.today()
        week_start = today - datetime.timedelta(days=today.weekday())
        user_state[f"lab_data_{cid}"] = {'week_start': week_start.strftime("%Y-%m-%d")}
        bot.edit_message_text(
            f"Ввод расписания на неделю с {week_start.strftime('%d.%m')}.\nВыберите день:",
            cid, c.message.message_id, reply_markup=markup_lab_schedule_input())

    elif c.data.startswith("lab_day_"):
        if not is_lab_or_admin(cid): return
        dow = int(c.data.split("_")[2])
        weekdays = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница"]
        state_data = user_state.get(f"lab_data_{cid}", {})
        state_data['day'] = dow
        user_state[f"lab_data_{cid}"] = state_data
        user_state[cid] = "wait_lab_time"
        bot.edit_message_text(
            f"Введите время для {weekdays[dow]}:\n\n"
            "Формат: «10:00-14:00» или порядковый номер пары («первая пара»)\n"
            "Если в этот день не работаете — напишите «нет»",
            cid, c.message.message_id,
            reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Отмена", callback_data="menu_lab_input")))

    elif c.data == "lab_absent_week":
        if not is_lab_or_admin(cid): return
        state_data = user_state.get(f"lab_data_{cid}", {})
        week_start = state_data.get('week_start')
        if week_start:
            set_lab_absent_period(cid, week_start, note="Отсутствует")
        bot.edit_message_text("На этой неделе вы отмечены как отсутствующий.", cid, c.message.message_id,
            reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Назад", callback_data="menu_lab_section")))

    elif c.data == "menu_lab_bookings":
        if not is_lab_or_admin(cid): return
        today = datetime.date.today()
        week_start = today - datetime.timedelta(days=today.weekday())
        text = get_lab_bookings_text(week_start)
        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(InlineKeyboardButton("🔙 Назад", callback_data="menu_lab_section"))
        bot.edit_message_text(text, cid, c.message.message_id, reply_markup=kb)

    # --- КАФЕДРА ---
    elif c.data == "menu_dept":
        if not is_lab_or_admin(cid): return
        bot.edit_message_text("Кафедра зоологии позвоночных и экологии:", cid, c.message.message_id, reply_markup=markup_dept_menu())

    elif c.data.startswith("dept_day_"):
        if not is_lab_or_admin(cid): return
        offset = int(c.data.split("_")[2])
        bot.edit_message_text("Загружаю расписание кафедры...", cid, c.message.message_id)
        now_tomsk = (datetime.datetime.now(datetime.timezone.utc) + TOMSK_OFFSET).date()
        target = now_tomsk + datetime.timedelta(days=offset)
        bot.edit_message_text(format_dept_day_text(target), cid, c.message.message_id, reply_markup=markup_dept_menu())

    elif c.data == "dept_ics_week":
        if not is_lab_or_admin(cid): return
        today = (datetime.datetime.now(datetime.timezone.utc) + TOMSK_OFFSET).date()
        mon = today - datetime.timedelta(days=today.weekday())
        send_dept_ics(cid, mon, mon + datetime.timedelta(days=6), "week", c.message.message_id)

    elif c.data == "dept_link":
        if not PUBLIC_BASE_URL:
            bot.answer_callback_query(c.id, "Ссылка недоступна (нет PUBLIC_BASE_URL)", show_alert=True)
            return
        # Ссылка на календарь кафедры — через первого преподавателя кафедры
        dept_entity_id = None
        if DEPT_TEACHERS:
            dept_entity_id = list(DEPT_TEACHERS.values())[0]
        if dept_entity_id:
            sub_url = f"{PUBLIC_BASE_URL}/calendar/group/{dept_entity_id}.ics"
            bot.answer_callback_query(c.id, "Ссылка готова", show_alert=False)
            bot.send_message(cid, f"Ссылка на календарь кафедры:\n{sub_url}\n\nДобавьте её в Google Календарь (По URL) или Apple Календарь.")
        else:
            bot.answer_callback_query(c.id, "Нет данных о преподавателях кафедры", show_alert=True)

    # --- ПОИСК АУДИТОРИИ ---
    elif c.data == "menu_find_room":
        role, verified, _ = get_role(cid)
        if not (is_lab_or_admin(cid) or is_verified_teacher(cid)):
            bot.answer_callback_query(c.id, "Доступно только для верифицированных преподавателей и лаборантов.", show_alert=True); return
        user_state[cid] = "wait_find_room"
        bot.edit_message_text(
            "Поиск свободной аудитории\n\n"
            "Введите корпус и время:\n"
            "Корпус: «1», «первый», «гк», «6», «химкорпус», «4», «13», «ниибб»\n"
            "Время: «8:45-10:20» или «первая пара»\n\n"
            "Пример: химкорпус первая пара\n"
            "Пример: гк 14:15-15:50",
            cid, c.message.message_id,
            reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Отмена", callback_data="back_to_main")))

    # --- ГРУППОВЫЕ ПЕРЕНОСЫ ---
    elif c.data == "menu_group_override":
        if not can_make_group_override(cid): return
        role, verified, group_id = get_role(cid)
        if role == 'headman' and group_id:
            group_name = GROUP_NAMES.get(group_id, group_id)
            user_state[f"govr_{cid}"] = {'group_id': group_id}
            user_state[cid] = "wait_group_override_text"
            bot.edit_message_text(
                f"Изменение расписания для группы {group_name}\n\n"
                "Опишите изменение или перешлите сообщение преподавателя:",
                cid, c.message.message_id,
                reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Отмена", callback_data="back_to_main")))
        elif role in ('lab_staff', 'admin', 'teacher'):
            user_state[cid] = "wait_group_for_override"
            bot.edit_message_text("Введите номер группы, для которой хотите внести изменение:", cid, c.message.message_id,
                reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Отмена", callback_data="back_to_main")))

    elif c.data.startswith("govr_grp_"):
        group_id = c.data.replace("govr_grp_", "")
        group_name = GROUP_NAMES.get(group_id, group_id)
        user_state[f"govr_{cid}"] = {'group_id': group_id}
        user_state[cid] = "wait_group_override_text"
        bot.edit_message_text(
            f"Изменение расписания для группы {group_name}\n\nОпишите изменение:",
            cid, c.message.message_id,
            reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Отмена", callback_data="back_to_main")))

    elif c.data == "govr_confirm":
        data = user_state.pop(f"pending_govr_{cid}", None)
        if not data:
            bot.answer_callback_query(c.id, "Данные устарели.", show_alert=True); return
        group_id = data.get('group_id')
        if not group_id:
            bot.edit_message_text("Группа не указана.", cid, c.message.message_id,
                reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Назад", callback_data="back_to_main"))); return

        # Вычисляем конец недели для автоочистки
        if data.get('date'):
            try:
                ev_date = datetime.date.fromisoformat(data['date'])
                week_end = (ev_date + datetime.timedelta(days=6 - ev_date.weekday())).strftime("%Y-%m-%d")
            except: week_end = None
        else: week_end = None

        with sqlite3.connect(DB_FILE) as conn:
            conn.execute(
                "INSERT INTO group_overrides (created_by, group_id, target_date, action, old_subject, old_time, new_subject, new_time, new_loc, new_type, new_teacher) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (cid, group_id, data.get('date'), data.get('action'), data.get('old_subject'), data.get('old_time'),
                 data.get('new_subject'), data.get('new_time'), data.get('new_loc'), data.get('new_type'), data.get('new_teacher'))
            )

        # Уведомить студентов
        group_name = GROUP_NAMES.get(group_id, group_id)
        action_ru = {"cancel": "Отмена пары", "replace": "Перенос пары", "add": "Добавление пары"}
        notif = f"{action_ru.get(data.get('action'), 'Изменение')} | {group_name} | {data.get('date_ru', data.get('date', ''))}"
        if data.get('old_subject'):
            notif += f"\n{data['old_subject']}"
            if data.get('old_time'): notif += f" в {data['old_time']}"
        if data.get('action') in ('replace', 'add') and data.get('new_subject'):
            notif += f"\nНовая пара: {data['new_subject']}"
            if data.get('new_time'): notif += f" в {data['new_time']}"
            if data.get('new_loc'): notif += f" | {data['new_loc']}"
        threading.Thread(target=notify_group_students, args=(group_id, notif), daemon=True).start()
        bot.edit_message_text(
            f"Изменение сохранено. Студенты группы {group_name} получат уведомление.",
            cid, c.message.message_id,
            reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Главное меню", callback_data="back_to_main")))

    # --- ИИ-ИЗМЕНЕНИЯ (личные) ---
    elif c.data == "ai_save_personal":
        data = user_state.get(f"ai_{cid}")
        if not data:
            bot.answer_callback_query(c.id, "Данные устарели.", show_alert=True); return
        if not make_override_event(data.get('date',''), data.get('new_subject',''),
                                   data.get('new_time'), data.get('new_loc'),
                                   data.get('new_type'), data.get('new_teacher')) and data.get('action') in ('replace','add'):
            bot.edit_message_text("Не удалось разобрать дату или время. Переформулируйте запрос.", cid, c.message.message_id,
                reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Назад", callback_data="back_to_main")))
            user_state.pop(f"ai_{cid}", None); return
        # Вычисляем конец недели
        week_end = None
        if data.get('date'):
            try:
                ev_date = datetime.date.fromisoformat(data['date'])
                week_end = (ev_date + datetime.timedelta(days=6 - ev_date.weekday())).strftime("%Y-%m-%d")
            except: pass
        with sqlite3.connect(DB_FILE) as conn:
            conn.execute(
                "INSERT INTO overrides (user_id, target_date, action, old_subject, new_subject, new_time, new_loc, new_type, new_teacher, old_time, week_end) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (cid, data.get('date'), data.get('action'), data.get('old_subject'), data.get('new_subject'),
                 data.get('new_time'), data.get('new_loc'), data.get('new_type'), data.get('new_teacher'),
                 data.get('old_time'), week_end))
        user_state.pop(f"ai_{cid}", None)
        bot.edit_message_text(
            "Изменение сохранено. Оно применится при следующем формировании расписания и исчезнет автоматически после окончания недели.",
            cid, c.message.message_id,
            reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Главное меню", callback_data="back_to_main")))

    # --- TODO ---
    elif c.data == "menu_dept_todo":
        if not (is_lab_or_admin(cid) or is_verified_teacher(cid)): return
        bot.edit_message_text(get_dept_todo_text(), cid, c.message.message_id, reply_markup=markup_dept_todo())

    elif c.data == "todo_add":
        user_state[cid] = "wait_todo_text"
        bot.edit_message_text(
            "Введите задачу или несколько задач (каждая с новой строки):",
            cid, c.message.message_id,
            reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Отмена", callback_data="menu_dept_todo")))

    elif c.data.startswith("todo_toggle_"):
        tid = int(c.data.split("_")[2])
        with sqlite3.connect(DB_FILE) as conn:
            row = conn.execute("SELECT done FROM dept_todo WHERE id=?", (tid,)).fetchone()
            if row:
                new_done = 0 if row[0] else 1
                done_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M") if new_done else None
                conn.execute("UPDATE dept_todo SET done=?, done_at=?, done_by=? WHERE id=?",
                             (new_done, done_at, cid if new_done else None, tid))
        try: bot.edit_message_reply_markup(cid, c.message.message_id, reply_markup=markup_dept_todo())
        except: pass

    elif c.data == "todo_clear_done":
        with sqlite3.connect(DB_FILE) as conn:
            conn.execute("DELETE FROM dept_todo WHERE done=1")
        bot.answer_callback_query(c.id, "Выполненные задачи удалены.")
        try: bot.edit_message_text(get_dept_todo_text(), cid, c.message.message_id, reply_markup=markup_dept_todo())
        except: pass

    # --- ПОМОЩЬ ПО КАЛЕНДАРЮ ---
    elif c.data == "help_save":
        bot.edit_message_text(
            "Как добавить расписание в календарь:\n\n"
            "Нажмите «Скопировать ссылку на календарь» и добавьте её в своё приложение.\n\n"
            "Подробные инструкции: /about_calendar",
            cid, c.message.message_id,
            reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("Назад", callback_data="back_to_main")))

    bot.answer_callback_query(c.id)


# === ЗАПУСК ===
if __name__ == "__main__":
    init_db()
    load_databases()
    load_dept_teachers()
    try:
        commands = [
            BotCommand("start",          "Открыть главное меню"),
            BotCommand("about",          "О боте"),
            BotCommand("about_calendar", "Как добавить расписание в календарь"),
            BotCommand("ahelp",          "Команды администратора"),
            BotCommand("pending",        "Заявки на верификацию"),
            BotCommand("addlab",         "Добавить лаборанта"),
            BotCommand("addheadman",     "Добавить старосту"),
            BotCommand("updaterooms",    "Обновить кэш аудиторий"),
        ]
        bot.set_my_commands(commands)
    except Exception as e: logger.error(f"Команды не зарегистрированы: {e}")

    threading.Thread(target=auto_mailing_loop,   daemon=True).start()
    threading.Thread(target=daily_digest_loop,   daemon=True).start()
    threading.Thread(target=lab_reminder_loop,   daemon=True).start()
    threading.Thread(target=rooms_cache_loop,    daemon=True).start()
    threading.Thread(target=run_calendar_server, daemon=True).start()
    bot.infinity_polling(timeout=10, long_polling_timeout=5)