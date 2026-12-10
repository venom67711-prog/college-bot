import asyncio
import html
import logging
import os
import secrets
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    User,
)

# --- Настройки ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "PASTE_YOUR_BOT_TOKEN_HERE")
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
GROUP_CHAT_ID = os.getenv("GROUP_CHAT_ID", "")
TZ_OFFSET = int(os.getenv("TZ_OFFSET", "3"))
DB_PATH = os.getenv("DB_PATH", "college_bot.db")
WEB_PORT = int(os.getenv("PORT", "8080"))
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")

DEFAULT_BELLS = (
    "🔔 Расписание звонков:\n"
    "1 пара: 08:30 – 10:00\n"
    "2 пара: 10:10 – 11:40\n"
    "3 пара: 12:10 – 13:40\n"
    "4 пара: 13:50 – 15:20\n"
    "5 пара: 15:30 – 17:00"
)

logging.basicConfig(level=logging.INFO)
router = Router()


def local_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=TZ_OFFSET)))


def local_today() -> date:
    return local_now().date()


# --- База данных (SQLite) ---
def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schedules (
                day TEXT PRIMARY KEY,
                text TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS roster (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                full_name TEXT UNIQUE NOT NULL,
                tg_user_id INTEGER UNIQUE,
                tg_username TEXT DEFAULT '',
                tg_display_name TEXT DEFAULT '',
                joined_at TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS attendance (
                day TEXT NOT NULL,
                roster_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                reason TEXT DEFAULT '',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (day, roster_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS curators (
                user_id INTEGER PRIMARY KEY,
                full_name TEXT DEFAULT '',
                added_at TEXT NOT NULL
            )
            """
        )

        att_cols = [r[1] for r in conn.execute("PRAGMA table_info(attendance)").fetchall()]
        if "reason" not in att_cols:
            conn.execute("ALTER TABLE attendance ADD COLUMN reason TEXT DEFAULT ''")

        roster_cols = [r[1] for r in conn.execute("PRAGMA table_info(roster)").fetchall()]
        if "tg_username" not in roster_cols:
            conn.execute("ALTER TABLE roster ADD COLUMN tg_username TEXT DEFAULT ''")
        if "tg_display_name" not in roster_cols:
            conn.execute("ALTER TABLE roster ADD COLUMN tg_display_name TEXT DEFAULT ''")
        if "joined_at" not in roster_cols:
            conn.execute("ALTER TABLE roster ADD COLUMN joined_at TEXT DEFAULT ''")

        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('bells', ?)",
            (DEFAULT_BELLS,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('autopost_time', '07:30')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('last_autopost_day', '')"
        )
        default_key = os.getenv("REPORT_KEY") or secrets.token_urlsafe(8)
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('report_key', ?)",
            (default_key,),
        )
        conn.commit()


def is_super_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def is_curator(user_id: int) -> bool:
    if user_id in ADMIN_IDS:
        return True
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT 1 FROM curators WHERE user_id = ?", (user_id,)
        ).fetchone()
    return row is not None


def add_curator(user_id: int, full_name: str) -> None:
    now = local_now().strftime("%d.%m %H:%M")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO curators (user_id, full_name, added_at) VALUES (?, ?, ?)",
            (user_id, full_name, now),
        )
        conn.commit()


def list_curators() -> list[tuple[int, str, str]]:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT user_id, full_name, added_at FROM curators ORDER BY added_at"
        ).fetchall()


def remove_curator(user_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM curators WHERE user_id = ?", (user_id,))
        conn.commit()


def get_setting(key: str, default: str = "") -> str:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
    return row[0] if row else default


def set_setting(key: str, value: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (key, value),
        )
        conn.commit()


def get_schedule(day: str) -> Optional[str]:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT text FROM schedules WHERE day = ?", (day,)
        ).fetchone()
    return row[0] if row else None


def set_schedule(day: str, text: str) -> None:
    now = local_now().isoformat(timespec="seconds")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO schedules (day, text, updated_at) VALUES (?, ?, ?)",
            (day, text, now),
        )
        conn.commit()


def get_roster_by_tg(user_id: int) -> Optional[tuple[int, str]]:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT id, full_name FROM roster WHERE tg_user_id = ?", (user_id,)
        ).fetchone()
    return (row[0], row[1]) if row else None


def get_unclaimed_roster() -> list[tuple[int, str]]:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT id, full_name FROM roster WHERE tg_user_id IS NULL ORDER BY full_name"
        ).fetchall()


def claim_roster_entry(roster_id: int, tg_user: User) -> Optional[str]:
    now = local_now().strftime("%d.%m %H:%M")
    uname = f"@{tg_user.username}" if tg_user.username else "без @username"
    dname = tg_user.full_name or "без имени"
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE roster
            SET tg_user_id = NULL, tg_username = '', tg_display_name = '', joined_at = ''
            WHERE tg_user_id = ?
            """,
            (tg_user.id,),
        )
        conn.execute(
            """
            UPDATE roster
            SET tg_user_id = ?, tg_username = ?, tg_display_name = ?, joined_at = ?
            WHERE id = ?
            """,
            (tg_user.id, uname, dname, now, roster_id),
        )
        row = conn.execute(
            "SELECT full_name FROM roster WHERE id = ?", (roster_id,)
        ).fetchone()
        conn.commit()
    return row[0] if row else None


def update_tg_meta(tg_user: User) -> None:
    uname = f"@{tg_user.username}" if tg_user.username else "без @username"
    dname = tg_user.full_name or "без имени"
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE roster
            SET tg_username = ?, tg_display_name = ?
            WHERE tg_user_id = ?
            """,
            (uname, dname, tg_user.id),
        )
        conn.commit()


def ensure_roster_by_tg(tg_user: User) -> int:
    existing = get_roster_by_tg(tg_user.id)
    if existing:
        update_tg_meta(tg_user)
        return existing[0]
    now = local_now().strftime("%d.%m %H:%M")
    uname = f"@{tg_user.username}" if tg_user.username else "без @username"
    dname = tg_user.full_name or "без имени"
    with sqlite3.connect(DB_PATH) as conn:
        row_name = conn.execute(
            "SELECT id FROM roster WHERE full_name = ?", (dname,)
        ).fetchone()
        if row_name:
            conn.execute(
                """
                UPDATE roster
                SET tg_user_id = ?, tg_username = ?, tg_display_name = ?, joined_at = ?
                WHERE id = ?
                """,
                (tg_user.id, uname, dname, now, row_name[0]),
            )
            conn.commit()
            return row_name[0]
        cur = conn.execute(
            """
            INSERT INTO roster (full_name, tg_user_id, tg_username, tg_display_name, joined_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (dname, tg_user.id, uname, dname, now),
        )
        conn.commit()
        return int(cur.lastrowid)


def add_roster_names(names: list[str]) -> int:
    clean = [n.strip() for n in names if n.strip()]
    with sqlite3.connect(DB_PATH) as conn:
        for name in clean:
            conn.execute(
                "INSERT OR IGNORE INTO roster (full_name) VALUES (?)",
                (name,),
            )
        conn.commit()
    return len(clean)


def clear_roster() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM attendance")
        conn.execute("DELETE FROM roster")
        conn.commit()


def delete_roster_entry(roster_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM attendance WHERE roster_id = ?", (roster_id,))
        conn.execute("DELETE FROM roster WHERE id = ?", (roster_id,))
        conn.commit()


def get_roster() -> list[tuple[int, str, Optional[int]]]:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT id, full_name, tg_user_id FROM roster ORDER BY full_name"
        ).fetchall()


def get_roster_detailed() -> list[tuple[str, Optional[int], str, str, str]]:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            """
            SELECT full_name, tg_user_id,
                   COALESCE(tg_username, ''),
                   COALESCE(tg_display_name, ''),
                   COALESCE(joined_at, '')
            FROM roster
            ORDER BY (tg_user_id IS NULL), full_name
            """
        ).fetchall()


def set_attendance(day: str, roster_id: int, status: str, reason: str = "") -> None:
    now = local_now().isoformat(timespec="seconds")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO attendance (day, roster_id, status, reason, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (day, roster_id, status, reason, now),
        )
        conn.commit()


def get_day_marks(day: str) -> dict[int, tuple[str, str]]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT roster_id, status, COALESCE(reason, '') FROM attendance WHERE day = ?",
            (day,),
        ).fetchall()
    return {rid: (status, reason) for rid, status, reason in rows}


def get_attendance_buckets(day: str) -> tuple[list[str], list[str], list[str], list[str]]:
    roster = get_roster()
    marks = get_day_marks(day)
    present, late, absent, unmarked = [], [], [], []
    for rid, name, _ in roster:
        st, reason = marks.get(rid, (None, ""))
        if st == "present":
            present.append(name)
        elif st == "late":
            late.append(name)
        elif st == "absent":
            absent.append(f"{name} — {reason}" if reason else name)
        else:
            unmarked.append(name)
    return present, late, absent, unmarked


def format_attendance_report(day: str) -> str:
    present, late, absent, unmarked = get_attendance_buckets(day)
    lines = [f"📊 Посещаемость на {day}:"]
    lines.append(f"\n✅ Будут ({len(present)}):")
    lines.extend(f"  • {n}" for n in present) if present else lines.append("  —")

    lines.append(f"\n⏰ Опоздают ({len(late)}):")
    lines.extend(f"  • {n}" for n in late) if late else lines.append("  —")

    lines.append(f"\n❌ Не будут ({len(absent)}):")
    lines.extend(f"  • {n}" for n in absent) if absent else lines.append("  —")

    if unmarked:
        lines.append(f"\n❔ Не отметились ({len(unmarked)}):")
        lines.extend(f"  • {n}" for n in unmarked)

    return "\n".join(lines)


async def notify_admins(bot: Bot, text: str) -> None:
    targets = set(ADMIN_IDS) | {uid for uid, _, _ in list_curators()}
    for aid in targets:
        try:
            await bot.send_message(chat_id=aid, text=text)
        except Exception:
            pass


# --- Веб-страница отчёта для куратора ---
def render_report_html(day: str) -> str:
    present, late, absent, unmarked = get_attendance_buckets(day)
    sched = get_schedule(day)
    updated = local_now().strftime("%H:%M:%S")

    def ul(items: list[str], empty_text: str = "Пока никого") -> str:
        if not items:
            return f"<div class='empty'>{html.escape(empty_text)}</div>"
        lis = "".join(f"<li>{html.escape(i)}</li>" for i in items)
        return f"<ul>{lis}</ul>"

    sched_block = (
        f"<div class='card'><h3>📅 Пары на сегодня</h3><pre>{html.escape(sched)}</pre></div>"
        if sched
        else ""
    )

    return f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="30">
<title>Посещаемость {html.escape(day)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
         background: #f3f5f9; color: #1a1d21; margin: 0; padding: 16px; }}
  .wrap {{ max-width: 600px; margin: 0 auto; }}
  .top {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }}
  h1 {{ font-size: 20px; margin: 0; }}
  .meta {{ font-size: 13px; color: #667085; margin-bottom: 14px; }}
  .btn {{ background: #2563eb; color: #fff; border: 0; padding: 8px 14px;
          border-radius: 10px; font-size: 14px; text-decoration: none; }}
  .stats {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin-bottom: 14px; }}
  .stat {{ background: #fff; border-radius: 12px; padding: 10px 6px; text-align: center;
           box-shadow: 0 1px 3px rgba(0,0,0,.06); }}
  .stat b {{ display: block; font-size: 20px; }}
  .stat span {{ font-size: 12px; color: #667085; }}
  .card {{ background: #fff; border-radius: 14px; padding: 14px 16px; margin-bottom: 12px;
           box-shadow: 0 1px 3px rgba(0,0,0,.06); }}
  .card h3 {{ margin: 0 0 8px; font-size: 16px; }}
  ul {{ margin: 0; padding-left: 18px; }}
  li {{ margin: 4px 0; font-size: 15px; }}
  pre {{ margin: 0; white-space: pre-wrap; font-family: inherit; font-size: 14px; line-height: 1.45; }}
  .empty {{ color: #98a2b3; font-size: 14px; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <h1>📊 Посещаемость: {html.escape(day)}</h1>
    <a class="btn" href="javascript:location.reload()">Обновить</a>
  </div>
  <div class="meta">Обновлено в {updated} (автообновление каждые 30 сек)</div>
  <div class="stats">
    <div class="stat"><b>{len(present)}</b><span>✅ Будут</span></div>
    <div class="stat"><b>{len(late)}</b><span>⏰ Опоздают</span></div>
    <div class="stat"><b>{len(absent)}</b><span>❌ Нет</span></div>
    <div class="stat"><b>{len(unmarked)}</b><span>❔ Ждём</span></div>
  </div>
  <div class="card"><h3>❌ Не будут ({len(absent)})</h3>{ul(absent)}</div>
  <div class="card"><h3>⏰ Опоздают ({len(late)})</h3>{ul(late)}</div>
  <div class="card"><h3>✅ Будут ({len(present)})</h3>{ul(present)}</div>
  <div class="card"><h3>❔ Не отметились ({len(unmarked)})</h3>{ul(unmarked, "Все отметились")}</div>
  {sched_block}
</div>
</body>
</html>"""


async def handle_web_report(request: web.Request) -> web.Response:
    expected = get_setting("report_key", "")
    got = request.query.get("key", "")
    if not expected or got != expected:
        return web.Response(text="Доступ запрещён: неверный ключ (?key=...)", status=403)
    day = request.query.get("day", local_today().isoformat())
    return web.Response(text=render_report_html(day), content_type="text/html", charset="utf-8")


async def start_web_server() -> None:
    app = web.Application()
    app.router.add_get("/", handle_web_report)
    app.router.add_get("/report", handle_web_report)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", WEB_PORT)
    await site.start()
    logging.info("Web report server started on port %s", WEB_PORT)


# --- Клавиатуры ---
def main_menu(user_id: int) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="📅 Расписание"), KeyboardButton(text="🔔 Звонки")],
        [KeyboardButton(text="✋ Отметиться"), KeyboardButton(text="📊 Посещаемость")],
    ]
    if is_curator(user_id):
        rows.append(
            [
                KeyboardButton(text="✏️ Выложить / изменить пары"),
                KeyboardButton(text="⚙️ Изменить звонки"),
            ]
        )
        rows.append(
            [
                KeyboardButton(text="👥 Список группы"),
                KeyboardButton(text="👀 Кто в боте"),
            ]
        )
        rows.append(
            [
                KeyboardButton(text="📝 Отметить группу"),
                KeyboardButton(text="📣 Перекличка"),
            ]
        )
        bottom = [KeyboardButton(text="⏰ Авторассылка")]
        if is_super_admin(user_id):
            bottom.append(KeyboardButton(text="🔑 Доступ куратору"))
        rows.append(bottom)
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def attendance_inline_kb(day: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Буду", callback_data=f"att:{day}:present"),
                InlineKeyboardButton(text="⏰ Опоздаю", callback_data=f"att:{day}:late"),
                InlineKeyboardButton(text="❌ Не буду", callback_data=f"att:{day}:absent"),
            ]
        ]
    )


def absent_reason_kb(day: str, uid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🤒 Болею", callback_data=f"rsn:{day}:{uid}:Болею"
                ),
                InlineKeyboardButton(
                    text="🏠 Семейные", callback_data=f"rsn:{day}:{uid}:Семейные"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="📄 Справка / Заявление",
                    callback_data=f"rsn:{day}:{uid}:Справка/заявление",
                ),
                InlineKeyboardButton(
                    text="😴 Проспал / Личное",
                    callback_data=f"rsn:{day}:{uid}:Личные дела",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="✍️ Написать свою причину",
                    callback_data=f"rsn_custom:{day}:{uid}",
                )
            ],
        ]
    )


def curator_panel_kb() -> InlineKeyboardMarkup:
    buttons = [
        [
            InlineKeyboardButton(
                text="🎫 Создать одноразовый код", callback_data="cur:gen_code"
            ),
            InlineKeyboardButton(
                text="🔗 Ссылка для MAX", callback_data="cur:link"
            ),
        ],
        [
            InlineKeyboardButton(
                text="🔄 Сменить ключ ссылки", callback_data="cur:rot_key"
            )
        ],
    ]
    for uid, name, _ in list_curators():
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"❌ Убрать куратора: {name or uid}",
                    callback_data=f"cur:del:{uid}",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def claim_name_kb() -> Optional[InlineKeyboardMarkup]:
    unclaimed = get_unclaimed_roster()
    if not unclaimed:
        return None
    buttons = [
        [InlineKeyboardButton(text=name, callback_data=f"claim:{rid}")]
        for rid, name in unclaimed[:30]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def roster_manage_kb() -> InlineKeyboardMarkup:
    roster = get_roster()
    buttons = [
        [
            InlineKeyboardButton(
                text="➕ Добавить фамилии", callback_data="roster:add"
            ),
            InlineKeyboardButton(
                text="🗑 Очистить весь список", callback_data="roster:clear"
            ),
        ]
    ]
    for rid, name, tg_id in roster:
        tag = "✅" if tg_id else "⏳"
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"❌ Удалить: {tag} {name}", callback_data=f"roster:del:{rid}"
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def choose_day_inline_kb() -> InlineKeyboardMarkup:
    today = local_today().isoformat()
    tomorrow = (local_today() + timedelta(days=1)).isoformat()
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"Сегодня ({today})", callback_data=f"setday:{today}"
                ),
                InlineKeyboardButton(
                    text=f"Завтра ({tomorrow})", callback_data=f"setday:{tomorrow}"
                ),
            ]
        ]
    )


def roster_marking_kb(day: str) -> InlineKeyboardMarkup:
    roster = get_roster()
    marks = get_day_marks(day)
    cycle_icons = {
        None: "❔",
        "present": "✅",
        "absent": "❌",
        "late": "⏰",
    }
    buttons = []
    for rid, name, _ in roster:
        st, _ = marks.get(rid, (None, ""))
        icon = cycle_icons.get(st, "❔")
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"{icon} {name}", callback_data=f"mark:{day}:{rid}"
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


class UserStates(StatesGroup):
    waiting_absent_reason = State()


class AdminStates(StatesGroup):
    waiting_schedule_text = State()
    waiting_bells_text = State()
    waiting_roster_text = State()
    waiting_autopost_time = State()


# --- Общие команды ---
@router.message(CommandStart())
async def cmd_start(message: Message, bot: Bot) -> None:
    is_private = message.chat.type == "private"
    uid = message.from_user.id if message.from_user else 0
    kb = main_menu(uid) if is_private else None

    if is_private and message.from_user and not is_curator(uid):
        linked = get_roster_by_tg(uid)
        if linked:
            update_tg_meta(message.from_user)
        else:
            claim_kb = claim_name_kb()
            if claim_kb:
                await message.answer(
                    "Привет! Выбери свою фамилию из списка группы, чтобы я тебя запомнил:",
                    reply_markup=claim_kb,
                )
                return
            ensure_roster_by_tg(message.from_user)
            uname = f"@{message.from_user.username}" if message.from_user.username else "без @username"
            await notify_admins(
                bot,
                f"🔔 В бота зашёл новый пользователь:\n"
                f"• Имя: {message.from_user.full_name}\n"
                f"• Аккаунт: {uname} (ID: {uid})",
            )

    await message.answer(
        "Привет! Я бот колледжа.\n"
        "Команды:\n"
        "• /raspisanie (или /расписание) — пары на сегодня\n"
        "• /zvonki (или /звонки) — расписание звонков\n"
        "• /pereklichka (или /перекличка) — отметиться, будешь ли сегодня\n"
        "• /kto (или /кто) — кто будет, а кого нет и почему",
        reply_markup=kb,
    )


@router.message(Command("curator"))
async def cmd_curator_redeem(message: Message, bot: Bot) -> None:
    if not message.from_user or not message.text:
        return
    parts = message.text.strip().split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Отправь команду вместе с кодом, например: `/curator 4829`", parse_mode="Markdown")
        return
    code = parts[1].strip()
    saved = get_setting("curator_invite_code", "")
    if not saved or code != saved:
        await message.answer("❌ Код неверный или уже использован.")
        return
    set_setting("curator_invite_code", "")
    add_curator(message.from_user.id, message.from_user.full_name)
    await message.answer(
        "✅ Права куратора выданы! Теперь у тебя открыты отчёты, перекличка и просмотр группы.",
        reply_markup=main_menu(message.from_user.id),
    )
    await notify_admins(
        bot,
        f"🔑 Права куратора активированы: {message.from_user.full_name} (ID: {message.from_user.id})",
    )


@router.callback_query(F.data.startswith("claim:"))
async def on_claim_name(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.from_user or not callback.data:
        return
    rid = int(callback.data.split(":", 1)[1])
    name = claim_roster_entry(rid, callback.from_user)
    await callback.answer(f"Выбрано: {name}")

    uname = f"@{callback.from_user.username}" if callback.from_user.username else "без @username"
    await notify_admins(
        bot,
        f"🔔 Студент зашёл в бота:\n"
        f"• Выбрал в списке: {name}\n"
        f"• Имя в ТГ: {callback.from_user.full_name}\n"
        f"• Аккаунт: {uname} (ID: {callback.from_user.id})",
    )

    if callback.message:
        try:
            await callback.message.edit_text(f"✅ Отлично, я запомнил тебя как: {name}")
        except Exception:
            pass
        await callback.message.answer(
            "Теперь пользуйся меню снизу:",
            reply_markup=main_menu(callback.from_user.id),
        )


@router.message(Command("id"))
async def cmd_id(message: Message) -> None:
    uid = message.from_user.id if message.from_user else "unknown"
    await message.answer(
        f"Твой Telegram ID: `{uid}`\nID этого чата: `{message.chat.id}`",
        parse_mode="Markdown",
    )


@router.message(Command("raspisanie", "schedule"))
@router.message(
    F.text.lower().in_({"📅 расписание", "📅 пары сегодня", "/расписание", "расписание"})
)
async def show_today_schedule(message: Message) -> None:
    day = local_today().isoformat()
    text = get_schedule(day)
    if text:
        await message.answer(f"📅 Расписание на сегодня ({day}):\n\n{text}")
    else:
        await message.answer(f"На сегодня ({day}) расписание ещё не выложено.")


@router.message(Command("zvonki", "bells"))
@router.message(F.text.lower().in_({"🔔 звонки", "/звонки", "звонки"}))
async def show_bells(message: Message) -> None:
    await message.answer(get_setting("bells", DEFAULT_BELLS))


@router.message(Command("pereklichka"))
@router.message(F.text.lower().in_({"✋ отметиться", "/перекличка", "перекличка"}))
async def mark_self(message: Message) -> None:
    day = local_today().isoformat()
    await message.answer(
        f"📣 Перекличка на {day}! Ты сегодня будешь на парах?",
        reply_markup=attendance_inline_kb(day),
    )


@router.message(Command("kto"))
@router.message(F.text.lower().in_({"📊 посещаемость", "/кто", "посещаемость"}))
async def show_attendance(message: Message) -> None:
    day = local_today().isoformat()
    await message.answer(format_attendance_report(day))


@router.callback_query(F.data.startswith("att:"))
async def on_attendance_click(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.data:
        return
    _, day, status = callback.data.split(":", 2)
    uid = callback.from_user.id
    linked = get_roster_by_tg(uid)
    if linked:
        update_tg_meta(callback.from_user)
        rid = linked[0]
    else:
        unclaimed = get_unclaimed_roster()
        if unclaimed and callback.message and callback.message.chat.type == "private":
            await callback.answer("Сначала выбери свою фамилию из списка!", show_alert=True)
            await callback.message.answer(
                "Выбери свою фамилию из списка группы:", reply_markup=claim_name_kb()
            )
            return
        rid = ensure_roster_by_tg(callback.from_user)

    if status == "absent":
        set_attendance(day=day, roster_id=rid, status="absent", reason="причина не указана")
        await callback.answer("Укажи причину отсутствия", show_alert=False)
        if callback.message:
            await callback.message.answer(
                f"{callback.from_user.first_name}, почему тебя сегодня не будет?",
                reply_markup=absent_reason_kb(day, uid),
            )
    else:
        set_attendance(day=day, roster_id=rid, status=status, reason="")
        labels = {
            "present": "✅ Отмечено: будешь на парах",
            "late": "⏰ Отмечено: опоздаешь",
        }
        await callback.answer(labels.get(status, "Отмечено"), show_alert=False)

    if callback.message and callback.message.chat.type != "private":
        try:
            await callback.message.edit_text(
                f"📣 Перекличка на {day}\n\n{format_attendance_report(day)}",
                reply_markup=attendance_inline_kb(day),
            )
        except Exception:
            pass


@router.callback_query(F.data.startswith("rsn:"))
async def on_reason_button(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.data:
        return
    _, day, uid_str, reason = callback.data.split(":", 3)
    if callback.from_user.id != int(uid_str) and not is_curator(callback.from_user.id):
        await callback.answer("Это вопрос для другого студента", show_alert=True)
        return
    linked = get_roster_by_tg(int(uid_str))
    rid = linked[0] if linked else ensure_roster_by_tg(callback.from_user)
    set_attendance(day=day, roster_id=rid, status="absent", reason=reason)
    await callback.answer(f"Причина сохранена: {reason}")
    if callback.message:
        try:
            await callback.message.edit_text(
                f"❌ Отмечено: не будешь ({reason})"
            )
        except Exception:
            pass


@router.callback_query(F.data.startswith("rsn_custom:"))
async def on_reason_custom(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not callback.data:
        return
    _, day, uid_str = callback.data.split(":", 2)
    if callback.from_user.id != int(uid_str):
        await callback.answer("Это вопрос для другого студента", show_alert=True)
        return
    await state.update_data(absent_day=day)
    await state.set_state(UserStates.waiting_absent_reason)
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            f"{callback.from_user.first_name}, напиши причину одним сообщением:"
        )


@router.message(UserStates.waiting_absent_reason)
async def save_custom_reason(message: Message, state: FSMContext) -> None:
    if not message.from_user or not message.text:
        return
    data = await state.get_data()
    day = data.get("absent_day", local_today().isoformat())
    reason = message.text.strip()[:120]
    rid = ensure_roster_by_tg(message.from_user)
    set_attendance(day=day, roster_id=rid, status="absent", reason=reason)
    await state.clear()
    await message.answer(f"✅ Записал: не будешь ({reason})")


# --- Админ-функции ---
@router.message(F.text == "🔑 Доступ куратору")
async def admin_curator_menu(message: Message) -> None:
    if not message.from_user or not is_super_admin(message.from_user.id):
        await message.answer("Доступно только главному админу.")
        return
    await message.answer(
        "Управление доступом куратора:\n"
        "• «🎫 Одноразовый код» — для входа куратора в Telegram-бота\n"
        "• «🔗 Ссылка для MAX» — страница живого отчёта (открывается прямо из MAX)",
        reply_markup=curator_panel_kb(),
    )


@router.callback_query(F.data == "cur:gen_code")
async def admin_gen_curator_code(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_super_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    code = f"{secrets.randbelow(9000) + 1000}"
    set_setting("curator_invite_code", code)
    await callback.answer("Код создан")
    if callback.message:
        await callback.message.answer(
            f"🎫 Одноразовый код для куратора:\n`/curator {code}`\n\n"
            "Перешли эту строчку куратору в Telegram — после отправки боту она сразу получит права.",
            parse_mode="Markdown",
        )


@router.callback_query(F.data == "cur:link")
async def admin_show_report_link(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_super_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    key = get_setting("report_key", "")
    await callback.answer()
    if callback.message:
        if PUBLIC_URL:
            url = f"{PUBLIC_URL}/report?key={key}"
            await callback.message.answer(
                f"🔗 Постоянная ссылка на отчёт для куратора (отправь ей в MAX):\n`{url}`",
                parse_mode="Markdown",
            )
        else:
            await callback.message.answer(
                f"🔑 Секретный ключ отчёта: `{key}`\n\n"
                f"Включи домен во вкладке **«Домен»** на BotHost и добавь в конце адреса:\n"
                f"`/report?key={key}`\n\n"
                "Эту ссылку можно один раз скинуть куратору в MAX — она будет открывать живой отчёт в реальном времени.",
                parse_mode="Markdown",
            )


@router.callback_query(F.data == "cur:rot_key")
async def admin_rotate_report_key(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_super_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    new_key = secrets.token_urlsafe(8)
    set_setting("report_key", new_key)
    await callback.answer("Ключ обновлён")
    if callback.message:
        await callback.message.answer(
            f"🔄 Новый секретный ключ отчёта: `{new_key}`\n"
            f"Хвост ссылки: `/report?key={new_key}`",
            parse_mode="Markdown",
        )


@router.callback_query(F.data.startswith("cur:del:"))
async def admin_del_curator(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_super_admin(callback.from_user.id) or not callback.data:
        await callback.answer("Нет доступа", show_alert=True)
        return
    uid = int(callback.data.split(":", 2)[2])
    remove_curator(uid)
    await callback.answer("Куратор удалён")
    if callback.message:
        try:
            await callback.message.edit_reply_markup(reply_markup=curator_panel_kb())
        except Exception:
            pass


@router.message(F.text == "👀 Кто в боте")
async def admin_who_in_bot(message: Message) -> None:
    if not message.from_user or not is_curator(message.from_user.id):
        await message.answer("Эта кнопка доступна только старосте/куратору.")
        return
    rows = get_roster_detailed()
    if not rows:
        await message.answer("Пока никого нет в списке и в боте.")
        return

    joined_lines = []
    waiting_lines = []
    for full_name, tg_id, uname, dname, joined_at in rows:
        if tg_id:
            when = f", {joined_at}" if joined_at else ""
            joined_lines.append(
                f"✅ {full_name}\n"
                f"   Имя в ТГ: {dname or '—'} | {uname or 'без @username'} | ID: `{tg_id}`{when}"
            )
        else:
            waiting_lines.append(f"⏳ {full_name}")

    parts = [f"👀 Зашли в бота ({len(joined_lines)} чел.):"]
    if joined_lines:
        parts.extend(joined_lines)
    else:
        parts.append("Пока никто не зашёл.")

    if waiting_lines:
        parts.append(f"\n⏳ Ещё не зашли ({len(waiting_lines)} чел.):")
        parts.extend(waiting_lines)

    await message.answer("\n".join(parts), parse_mode="Markdown")


@router.message(F.text.in_({"✏️ Выложить / изменить пары", "✏️ Выложить пары"}))
async def admin_start_schedule(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_curator(message.from_user.id):
        await message.answer("Эта кнопка доступна только старосте/куратору.")
        return
    await state.clear()
    await message.answer(
        "На какой день выложить или изменить расписание?",
        reply_markup=choose_day_inline_kb(),
    )


@router.callback_query(F.data.startswith("setday:"))
async def admin_choose_day(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_curator(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    day = callback.data.split(":", 1)[1]
    await state.update_data(day=day)
    await state.set_state(AdminStates.waiting_schedule_text)
    if callback.message:
        current = get_schedule(day)
        extra = f"\n\nСейчас на {day} стоит:\n{current}" if current else ""
        await callback.message.answer(
            f"Отправь новое расписание на {day}.\n"
            "Например:\n"
            "1. Математика (каб. 204)\n"
            "2. Программирование (каб. 310)\n"
            "3. Физкультура (спортзал)" + extra
        )
    await callback.answer()


@router.message(AdminStates.waiting_schedule_text)
async def admin_save_schedule(message: Message, state: FSMContext, bot: Bot) -> None:
    if not message.text:
        await message.answer("Отправь расписание обычным текстом.")
        return
    data = await state.get_data()
    day = data.get("day", local_today().isoformat())
    set_schedule(day, message.text)
    await state.clear()

    await message.answer(f"✅ Расписание на {day} сохранено!")
    if GROUP_CHAT_ID:
        try:
            await bot.send_message(
                chat_id=int(GROUP_CHAT_ID),
                text=f"📅 Расписание пар на {day}:\n\n{message.text}",
            )
        except Exception as e:
            await message.answer(f"Не удалось отправить в общий чат: {e}")


@router.message(F.text == "⚙️ Изменить звонки")
async def admin_start_bells(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_curator(message.from_user.id):
        await message.answer("Эта кнопка доступна только старосте/куратору.")
        return
    await state.set_state(AdminStates.waiting_bells_text)
    await message.answer(
        f"Текущие звонки:\n\n{get_setting('bells', DEFAULT_BELLS)}\n\n"
        "Отправь новый текст расписания звонков:"
    )


@router.message(AdminStates.waiting_bells_text)
async def admin_save_bells(message: Message, state: FSMContext) -> None:
    if not message.text:
        await message.answer("Отправь звонки обычным текстом.")
        return
    set_setting("bells", message.text)
    await state.clear()
    await message.answer("✅ Расписание звонков обновлено!")


@router.message(F.text == "👥 Список группы")
async def admin_start_roster(message: Message) -> None:
    if not message.from_user or not is_curator(message.from_user.id):
        await message.answer("Эта кнопка доступна только старосте/куратору.")
        return
    roster = get_roster()
    info = (
        f"👥 В списке сейчас {len(roster)} чел. "
        "(✅ — привязал Telegram, ⏳ — ещё не заходил в бота):"
    )
    await message.answer(info, reply_markup=roster_manage_kb())


@router.callback_query(F.data == "roster:add")
async def admin_roster_add_prompt(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_curator(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_roster_text)
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            "Отправь фамилии и имена студентов (каждый с новой строки):"
        )


@router.callback_query(F.data == "roster:clear")
async def admin_roster_clear(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_curator(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    clear_roster()
    await callback.answer("Список полностью очищен!")
    if callback.message:
        try:
            await callback.message.edit_text(
                "👥 Список группы очищен. Нажми «➕ Добавить фамилии», чтобы загрузить заново.",
                reply_markup=roster_manage_kb(),
            )
        except Exception:
            pass


@router.callback_query(F.data.startswith("roster:del:"))
async def admin_roster_delete_one(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_curator(callback.from_user.id) or not callback.data:
        await callback.answer("Нет доступа", show_alert=True)
        return
    rid = int(callback.data.split(":", 2)[2])
    delete_roster_entry(rid)
    await callback.answer("Удалено")
    if callback.message:
        try:
            await callback.message.edit_reply_markup(reply_markup=roster_manage_kb())
        except Exception:
            pass


@router.message(AdminStates.waiting_roster_text)
async def admin_save_roster(message: Message, state: FSMContext) -> None:
    if not message.text:
        await message.answer("Отправь список текстом, по одному человеку на строке.")
        return
    added = add_roster_names(message.text.splitlines())
    await state.clear()
    await message.answer(
        f"✅ Добавлено строк: {added}.", reply_markup=roster_manage_kb()
    )


@router.message(F.text == "📝 Отметить группу")
async def admin_mark_group(message: Message) -> None:
    if not message.from_user or not is_curator(message.from_user.id):
        await message.answer("Эта кнопка доступна только старосте/куратору.")
        return
    roster = get_roster()
    if not roster:
        await message.answer(
            "Список группы пуст. Сначала добавь студентов через «👥 Список группы»."
        )
        return
    day = local_today().isoformat()
    await message.answer(
        f"Нажимай на студента, чтобы переключить статус (❔ → ✅ → ❌ → ⏰) на {day}:",
        reply_markup=roster_marking_kb(day),
    )


@router.callback_query(F.data.startswith("mark:"))
async def admin_toggle_student(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_curator(callback.from_user.id) or not callback.data:
        await callback.answer("Нет доступа", show_alert=True)
        return
    _, day, rid_str = callback.data.split(":", 2)
    rid = int(rid_str)
    marks = get_day_marks(day)
    order = [None, "present", "absent", "late"]
    cur, _ = marks.get(rid, (None, ""))
    nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else "present"
    if nxt is None:
        nxt = "present"
    set_attendance(day, rid, nxt, "")
    await callback.answer()
    if callback.message:
        try:
            await callback.message.edit_reply_markup(reply_markup=roster_marking_kb(day))
        except Exception:
            pass


async def broadcast_rollcall(bot: Bot, day: str, include_schedule: bool = False) -> tuple[int, int]:
    sched = get_schedule(day) if include_schedule else None
    if include_schedule:
        text = (
            f"☀️ Доброе утро! Пары на сегодня ({day}):\n\n{sched}\n\n"
            "Придёшь сегодня в колледж?"
            if sched
            else f"☀️ Доброе утро! Расписание на {day} пока не выложено.\n\nПридёшь сегодня в колледж?"
        )
    else:
        text = f"📣 Перекличка на {day}! Придёшь сегодня в колледж?"

    sent_dm = 0
    failed_dm = 0
    for _, _, tg_id in get_roster():
        if tg_id:
            try:
                await bot.send_message(
                    chat_id=tg_id,
                    text=text,
                    reply_markup=attendance_inline_kb(day),
                )
                sent_dm += 1
            except Exception:
                failed_dm += 1

    if GROUP_CHAT_ID:
        try:
            await bot.send_message(
                chat_id=int(GROUP_CHAT_ID),
                text=text,
                reply_markup=attendance_inline_kb(day),
            )
        except Exception:
            pass

    return sent_dm, failed_dm


@router.message(F.text == "📣 Перекличка")
async def admin_launch_rollcall(message: Message, bot: Bot) -> None:
    if not message.from_user or not is_curator(message.from_user.id):
        await message.answer("Эта кнопка доступна только старосте/куратору.")
        return
    day = local_today().isoformat()
    sent_dm, failed_dm = await broadcast_rollcall(bot, day, include_schedule=False)
    await message.answer(
        f"✅ Перекличка разослана в личку: {sent_dm} чел."
        + (f" (не доставлено: {failed_dm})" if failed_dm else "")
        + ("\nЕсли кто-то не получил — он ещё не нажал /start в боте." if sent_dm == 0 else "")
    )


@router.message(F.text == "⏰ Авторассылка")
async def admin_autopost_menu(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_curator(message.from_user.id):
        await message.answer("Эта кнопка доступна только старосте/куратору.")
        return
    cur_time = get_setting("autopost_time", "07:30")
    await state.set_state(AdminStates.waiting_autopost_time)
    await message.answer(
        f"Сейчас утренняя авторассылка стоит на: `{cur_time or 'выкл'}` (UTC+{TZ_OFFSET}).\n"
        "В это время бот сам отправит расписание и опрос всем в личку (и в группу, если подключена).\n\n"
        "Отправь новое время в формате `ЧЧ:ММ` (например `07:45`), `сейчас` (чтобы разослать прямо сейчас) или `выкл`:",
        parse_mode="Markdown",
    )


@router.message(AdminStates.waiting_autopost_time)
async def admin_save_autopost_time(message: Message, state: FSMContext, bot: Bot) -> None:
    txt = (message.text or "").strip().lower()
    if txt in {"сейчас", "now"}:
        await state.clear()
        sent_dm, _ = await broadcast_rollcall(
            bot, local_today().isoformat(), include_schedule=True
        )
        await message.answer(f"✅ Разослано прямо сейчас в личку: {sent_dm} чел.")
        return
    if txt in {"выкл", "off", "нет"}:
        set_setting("autopost_time", "")
        await state.clear()
        await message.answer("✅ Утренняя авторассылка отключена.")
        return
    try:
        datetime.strptime(txt, "%H:%M")
    except ValueError:
        await message.answer("Неверный формат. Напиши время как `07:30`, `сейчас` или `выкл`.")
        return
    set_setting("autopost_time", txt)
    await state.clear()
    await message.answer(f"✅ Время утренней авторассылки обновлено: {txt}")


async def autopost_worker(bot: Bot) -> None:
    while True:
        try:
            target_time = get_setting("autopost_time", "")
            if target_time:
                now = local_now()
                today_str = now.date().isoformat()
                if (
                    now.strftime("%H:%M") == target_time
                    and get_setting("last_autopost_day", "") != today_str
                ):
                    set_setting("last_autopost_day", today_str)
                    await broadcast_rollcall(bot, today_str, include_schedule=True)
        except Exception as e:
            logging.warning("Autopost error: %s", e)
        await asyncio.sleep(30)


async def main() -> None:
    if BOT_TOKEN == "PASTE_YOUR_BOT_TOKEN_HERE":
        raise RuntimeError(
            "Укажи токен бота в переменной окружения BOT_TOKEN или в файле main.py"
        )
    init_db()
    try:
        await start_web_server()
    except Exception as e:
        logging.warning("Web report server failed to start: %s", e)

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    asyncio.create_task(autopost_worker(bot))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
