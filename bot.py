"""
Telegram Scanner + Todoist Bot
=================================
Каждые N часов делает полный дайджест:
  1. 📋 Задачи на подтверждение
  2. 👋 Упущенные упоминания тебя в группах
  3. ❓ Твои вопросы без ответа
  4. 📌 Важные моменты из чатов

Также принимает задачи вручную.
"""

import asyncio
import logging
import os
import re
from datetime import datetime, timedelta, timezone

import requests
from telegram import Update, Bot
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

# ─── Конфигурация ─────────────────────────────────────────────────────────────
TELEGRAM_TOKEN      = os.environ["TELEGRAM_TOKEN"]
TODOIST_API_KEY     = os.environ["TODOIST_API_KEY"]
ALLOWED_USER_ID     = int(os.environ["ALLOWED_USER_ID"])
SCAN_INTERVAL_HOURS = int(os.environ.get("SCAN_INTERVAL_HOURS", "4"))

TELEGRAM_API_ID   = os.environ.get("TELEGRAM_API_ID")
TELEGRAM_API_HASH = os.environ.get("TELEGRAM_API_HASH")
TELEGRAM_SESSION  = os.environ.get("TELEGRAM_SESSION")
SCANNING_ENABLED  = all([TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_SESSION])

TODOIST_API = "https://api.todoist.com/rest/v2"
HEADERS = {"Authorization": f"Bearer {TODOIST_API_KEY}"}

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

# ─── Состояние ────────────────────────────────────────────────────────────────
pending_tasks: dict = {}

# ─── Паттерны для поиска задач ────────────────────────────────────────────────
TASK_REGEX = re.compile(
    r'\b(нужно|надо|сделать|позвонить|отправить|купить|встреча|не забудь|напомни|срочно|'
    r'согласовать|проверить|уточнить|договориться|подготовить|оплатить|перезвони|'
    r'до (понедельника|вторника|среды|четверга|пятницы|субботы|воскресенья)|до \d|'
    r'завтра|сегодня вечером|в течение дня|'
    r'need to|must|call|send|meeting|don\'t forget|remind|urgent|deadline|asap)\b',
    re.IGNORECASE
)

# Важные моменты — решения, деньги, договорённости
IMPORTANT_REGEX = re.compile(
    r'\b(договорились|решили|утвердили|согласовали|подписали|оплатили|перевели|'
    r'₸|тенге|тыс|млн|\$|€|сумма|бюджет|контракт|договор|соглашение|'
    r'confirmed|approved|agreed|signed|paid|contract|budget)\b',
    re.IGNORECASE
)

def looks_like_task(text: str) -> bool:
    return bool(text and 8 < len(text) < 400 and TASK_REGEX.search(text))

def looks_important(text: str) -> bool:
    return bool(text and len(text) < 500 and IMPORTANT_REGEX.search(text))

# ─── Todoist ──────────────────────────────────────────────────────────────────
def get_projects() -> dict:
    resp = requests.get(f"{TODOIST_API}/projects", headers=HEADERS, timeout=10)
    resp.raise_for_status()
    return {p["name"].lower(): p["id"] for p in resp.json()}

def add_task(content: str, project_id: str = None) -> dict:
    payload = {"content": content}
    if project_id:
        payload["project_id"] = project_id
    resp = requests.post(f"{TODOIST_API}/tasks", headers=HEADERS, json=payload, timeout=10)
    resp.raise_for_status()
    return resp.json()

# ─── Основной сканер ──────────────────────────────────────────────────────────
async def scan_chats(bot: Bot):
    if not SCANNING_ENABLED:
        await bot.send_message(ALLOWED_USER_ID,
            "⚠️ Сканирование не настроено. Добавь TELEGRAM_API_ID, TELEGRAM_API_HASH и TELEGRAM_SESSION в Railway.")
        return

    from telethon import TelegramClient
    from telethon.sessions import StringSession
    from telethon.tl.types import User

    logger.info("Начинаю сканирование...")
    cutoff = datetime.now(timezone.utc) - timedelta(hours=SCAN_INTERVAL_HOURS)

    found_tasks     = []  # задачи на подтверждение
    missed_mentions = []  # упоминания без ответа
    open_questions  = []  # мои вопросы без ответа
    highlights      = []  # важные моменты

    try:
        async with TelegramClient(StringSession(TELEGRAM_SESSION), int(TELEGRAM_API_ID), TELEGRAM_API_HASH) as client:

            # Получаем свой профиль
            me = await client.get_me()
            my_id = me.id
            my_username = (me.username or "").lower()
            my_first_name = (me.first_name or "").lower()

            async for dialog in client.iter_dialogs(limit=35):
                if dialog.is_channel:
                    continue

                is_group = dialog.is_group
                chat_name = dialog.name or "?"

                # Собираем сообщения диалога за нужный период
                messages = []
                try:
                    async for msg in client.iter_messages(dialog, limit=60):
                        if not msg.date:
                            continue
                        msg_date = msg.date if msg.date.tzinfo else msg.date.replace(tzinfo=timezone.utc)
                        if msg_date < cutoff:
                            break
                        messages.append(msg)
                except Exception as e:
                    logger.warning(f"Ошибка чтения {chat_name}: {e}")
                    continue

                if not messages:
                    continue

                # ID всех кто написал после каждого сообщения (для проверки ответов)
                responders_after = {}
                for i, msg in enumerate(messages):
                    responders_after[msg.id] = set(
                        m.sender_id for m in messages[:i] if m.sender_id
                    )

                for msg in messages:
                    text = msg.text or ""
                    from_me = msg.sender_id == my_id

                    # 1. ЗАДАЧИ — любые сообщения с ключевыми словами
                    if looks_like_task(text) and len(found_tasks) < 15:
                        found_tasks.append({
                            "text": text[:180].replace("\n", " "),
                            "source": chat_name
                        })

                    # 2. УПОМИНАНИЯ — тебя @тегнули или назвали по имени в группе, но ты не ответил
                    if is_group and not from_me:
                        mentioned = (
                            msg.mentioned or
                            (my_username and f"@{my_username}" in text.lower()) or
                            (my_first_name and my_first_name in text.lower() and len(text) < 300)
                        )
                        if mentioned:
                            # Проверяем — ответил ли я после этого
                            i_replied = my_id in responders_after.get(msg.id, set())
                            if not i_replied and len(missed_mentions) < 8:
                                missed_mentions.append({
                                    "text": text[:160].replace("\n", " "),
                                    "source": chat_name
                                })

                    # 3. МОИ ВОПРОСЫ — я задал вопрос, но ответа нет
                    if from_me and text.strip().endswith("?") and len(text) < 250:
                        i_got_reply = bool(responders_after.get(msg.id, set()) - {my_id})
                        if not i_got_reply and len(open_questions) < 8:
                            open_questions.append({
                                "text": text[:160].replace("\n", " "),
                                "source": chat_name
                            })

                    # 4. ВАЖНЫЕ МОМЕНТЫ — решения, деньги, договорённости
                    if looks_important(text) and not from_me and len(highlights) < 8:
                        highlights.append({
                            "text": text[:180].replace("\n", " "),
                            "source": chat_name
                        })

    except Exception as e:
        logger.error(f"Ошибка сканера: {e}")
        await bot.send_message(ALLOWED_USER_ID, f"❌ Ошибка сканирования: {e}")
        return

    # Ничего не нашли
    if not any([found_tasks, missed_mentions, open_questions, highlights]):
        logger.info("Дайджест пуст — ничего не найдено")
        return

    # Убираем дубликаты в задачах
    seen, unique_tasks = set(), []
    for t in found_tasks:
        key = t["text"][:50]
        if key not in seen:
            seen.add(key)
            unique_tasks.append(t)
    found_tasks = unique_tasks[:15]

    # ─── Формируем дайджест ───────────────────────────────────────────────────
    parts = [f"📊 *ДАЙДЖЕСТ ЗА ПОСЛЕДНИЕ {SCAN_INTERVAL_HOURS}Ч*\n"]

    # Раздел 1: задачи
    if found_tasks:
        pending_tasks[ALLOWED_USER_ID] = found_tasks
        parts.append("─────────────────")
        parts.append("📋 *ЗАДАЧИ — добавить в Todoist?*\n")
        for i, t in enumerate(found_tasks, 1):
            parts.append(f"*{i}.* _{t['source']}_\n{t['text'][:150]}\n")
        parts.append("Напиши номера `1 3`, `все` или `пропустить`\n")

    # Раздел 2: упущенные упоминания
    if missed_mentions:
        parts.append("─────────────────")
        parts.append("👋 *ТЕБЯ УПОМЯНУЛИ — ты не ответил:*\n")
        for m in missed_mentions:
            parts.append(f"• _{m['source']}_: {m['text'][:130]}\n")

    # Раздел 3: вопросы без ответа
    if open_questions:
        parts.append("─────────────────")
        parts.append("❓ *ТВОИ ВОПРОСЫ БЕЗ ОТВЕТА:*\n")
        for q in open_questions:
            parts.append(f"• _{q['source']}_: {q['text'][:130]}\n")

    # Раздел 4: важные моменты
    if highlights:
        parts.append("─────────────────")
        parts.append("📌 *ВАЖНЫЕ МОМЕНТЫ:*\n")
        for h in highlights:
            parts.append(f"• _{h['source']}_: {h['text'][:150]}\n")

    # Отправляем (разбиваем если слишком длинно)
    full_msg = "\n".join(parts)
    if len(full_msg) <= 4000:
        await bot.send_message(ALLOWED_USER_ID, full_msg, parse_mode="Markdown")
    else:
        # Отправляем по разделам
        chunk = ""
        for part in parts:
            if len(chunk) + len(part) > 3800:
                await bot.send_message(ALLOWED_USER_ID, chunk, parse_mode="Markdown")
                chunk = part
            else:
                chunk += "\n" + part
        if chunk:
            await bot.send_message(ALLOWED_USER_ID, chunk, parse_mode="Markdown")

    logger.info("Дайджест отправлен")

async def scanner_loop(bot: Bot):
    await asyncio.sleep(15)
    while True:
        try:
            await scan_chats(bot)
        except Exception as e:
            logger.error(f"Ошибка в цикле сканера: {e}")
        await asyncio.sleep(SCAN_INTERVAL_HOURS * 3600)

# ─── Обработчики бота ─────────────────────────────────────────────────────────
def is_allowed(update: Update) -> bool:
    return update.effective_user.id == ALLOWED_USER_ID

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update): return
    scan_status = f"каждые {SCAN_INTERVAL_HOURS}ч" if SCANNING_ENABLED else "не настроено"
    await update.message.reply_text(
        "👋 Привет! Я твой персональный ассистент задач.\n\n"
        "📝 *Добавить задачу вручную:*\n"
        "Просто напиши текст → в Inbox\n"
        "`ОСИ: текст` → в проект ОСИ\n\n"
        f"📊 *Автодайджест:* {scan_status}\n"
        "• Задачи из чатов\n"
        "• Упущенные упоминания\n"
        "• Твои вопросы без ответа\n"
        "• Важные моменты\n\n"
        "/scan — дайджест прямо сейчас\n"
        "/projects — список проектов",
        parse_mode="Markdown"
    )

async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update): return
    await update.message.reply_text("🔍 Сканирую чаты... подожди 15-30 секунд")
    asyncio.create_task(scan_chats(context.bot))

async def cmd_projects(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update): return
    try:
        projects = get_projects()
        names = "\n".join(f"• {name.title()}" for name in projects)
        await update.message.reply_text(f"📂 Твои проекты:\n\n{names}")
    except Exception:
        await update.message.reply_text("❌ Не удалось загрузить проекты.")

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        await update.message.reply_text("⛔ Нет доступа.")
        return

    text = update.message.text.strip()
    user_id = update.effective_user.id

    # Подтверждение задач из дайджеста
    if user_id in pending_tasks and pending_tasks[user_id]:
        tasks = pending_tasks[user_id]

        if text.lower() in ['пропустить', 'нет', 'skip', 'no', 'отмена', 'cancel']:
            del pending_tasks[user_id]
            await update.message.reply_text("✅ Пропустил, ничего не добавил.")
            return

        indices = []
        if text.lower() in ['все', 'all', 'всё', 'всех']:
            indices = list(range(len(tasks)))
        else:
            for part in text.split():
                try:
                    idx = int(part) - 1
                    if 0 <= idx < len(tasks):
                        indices.append(idx)
                except ValueError:
                    pass

        if indices:
            added = []
            for idx in sorted(set(indices)):
                task = tasks[idx]
                add_task(task["text"])
                added.append(f"• {task['text'][:100]}")
            del pending_tasks[user_id]
            await update.message.reply_text(
                "✅ Добавлено в Todoist:\n\n" + "\n".join(added),
                parse_mode="Markdown"
            )
            return

    # Обычная задача вручную
    try:
        projects = get_projects()
        project_id = None
        task_text = text
        project_name = None

        if ":" in text:
            parts = text.split(":", 1)
            potential = parts[0].strip().lower()
            if potential in projects:
                project_id = projects[potential]
                task_text = parts[1].strip()
                project_name = parts[0].strip()

        task = add_task(task_text, project_id)
        task_url = task.get("url", "")

        if project_name:
            msg = f"✅ Задача в *{project_name}*:\n_{task_text}_"
        else:
            msg = f"✅ Задача в *Inbox*:\n_{task_text}_"

        if task_url:
            msg += f"\n\n[Открыть]({task_url})"

        await update.message.reply_text(msg, parse_mode="Markdown")

    except Exception as e:
        logger.error(f"Ошибка: {e}")
        await update.message.reply_text("❌ Что-то пошло не так. Попробуй ещё раз.")

# ─── Запуск ───────────────────────────────────────────────────────────────────
async def post_init(app: Application) -> None:
    if SCANNING_ENABLED:
        asyncio.create_task(scanner_loop(app.bot))
        logger.info(f"Сканер включён — каждые {SCAN_INTERVAL_HOURS}ч")
    else:
        logger.info("Сканер выключен (нет TELEGRAM_API_ID/HASH/SESSION)")

def main():
    app = (Application.builder()
           .token(TELEGRAM_TOKEN)
           .post_init(post_init)
           .build())
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("scan", cmd_scan))
    app.add_handler(CommandHandler("projects", cmd_projects))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    logger.info("Бот запущен!")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
