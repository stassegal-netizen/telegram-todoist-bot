"""
Telegram → Todoist Task Bot
============================
Отправь сообщение боту — оно станет задачей в Todoist.

Форматы:
  Просто текст          → задача в Inbox
  ОСИ: текст задачи     → задача в проекте "ОСИ"
  Тиин: текст задачи    → задача в проекте "Тиин"
  /projects             → список всех проектов
  /help                 → помощь
"""

import logging
import os
import requests
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

# ─── Настройки ────────────────────────────────────────────────────────────────
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
TODOIST_API_KEY = os.environ["TODOIST_API_KEY"]
ALLOWED_USER_ID = int(os.environ.get("ALLOWED_USER_ID", "0"))  # твой Telegram user ID

TODOIST_API = "https://api.todoist.com/rest/v2"
HEADERS = {"Authorization": f"Bearer {TODOIST_API_KEY}"}

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)


# ─── Todoist helpers ───────────────────────────────────────────────────────────

def get_projects() -> dict[str, str]:
    """Возвращает словарь {название_нижний_регистр: project_id}"""
    resp = requests.get(f"{TODOIST_API}/projects", headers=HEADERS, timeout=10)
    resp.raise_for_status()
    return {p["name"].lower(): p["id"] for p in resp.json()}


def add_task(content: str, project_id: str | None = None) -> dict:
    """Создаёт задачу в Todoist и возвращает объект задачи."""
    payload = {"content": content}
    if project_id:
        payload["project_id"] = project_id
    resp = requests.post(f"{TODOIST_API}/tasks", headers=HEADERS, json=payload, timeout=10)
    resp.raise_for_status()
    return resp.json()


# ─── Telegram handlers ─────────────────────────────────────────────────────────

def is_allowed(update: Update) -> bool:
    if ALLOWED_USER_ID == 0:
        return True  # если не задан — пускаем всех (не рекомендуется)
    return update.effective_user.id == ALLOWED_USER_ID


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    await update.message.reply_text(
        "👋 Привет! Я добавляю твои сообщения как задачи в Todoist.\n\n"
        "Просто напиши задачу — она попадёт в Inbox.\n"
        "Чтобы добавить в конкретный проект: напиши *Название проекта: задача*\n\n"
        "Например:\n"
        "  `ОСИ: Позвонить в управляющую компанию`\n"
        "  `Тиин: Подготовить отчёт за май`\n\n"
        "/projects — список проектов\n"
        "/help — помощь",
        parse_mode="Markdown"
    )


async def cmd_projects(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    try:
        projects = get_projects()
        names = "\n".join(f"• {name.title()}" for name in projects)
        await update.message.reply_text(f"📂 Твои проекты:\n\n{names}")
    except Exception as e:
        logger.error(f"Ошибка получения проектов: {e}")
        await update.message.reply_text("❌ Не удалось загрузить проекты.")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    await update.message.reply_text(
        "📖 *Как пользоваться ботом:*\n\n"
        "*В Inbox (по умолчанию):*\n"
        "  Просто напиши текст задачи\n\n"
        "*В конкретный проект:*\n"
        "  `Название проекта: текст задачи`\n\n"
        "*Примеры:*\n"
        "  `Купить молоко`\n"
        "  `ОСИ: Починить лифт`\n"
        "  `Тиин: Встреча с командой в среду`\n\n"
        "/projects — посмотреть список проектов",
        parse_mode="Markdown"
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        await update.message.reply_text("⛔ У вас нет доступа к этому боту.")
        return

    text = update.message.text.strip()
    if not text:
        return

    try:
        projects = get_projects()
        project_id = None
        task_text = text

        # Проверяем формат "Проект: задача"
        if ":" in text:
            parts = text.split(":", 1)
            potential_project = parts[0].strip().lower()
            if potential_project in projects:
                project_id = projects[potential_project]
                task_text = parts[1].strip()
                project_name = parts[0].strip()
            # если проект не найден — добавляем всё в Inbox как есть

        task = add_task(task_text, project_id)
        task_url = task.get("url", "")

        if project_id:
            msg = f"✅ Задача добавлена в *{project_name}*:\n_{task_text}_"
        else:
            msg = f"✅ Задача добавлена в *Inbox*:\n_{task_text}_"

        if task_url:
            msg += f"\n\n[Открыть в Todoist]({task_url})"

        await update.message.reply_text(msg, parse_mode="Markdown")

    except requests.HTTPError as e:
        logger.error(f"Todoist API error: {e}")
        await update.message.reply_text("❌ Ошибка Todoist. Проверь API ключ.")
    except Exception as e:
        logger.error(f"Unexpected error: {e}")
        await update.message.reply_text("❌ Что-то пошло не так. Попробуй ещё раз.")


# ─── Main ──────────────────────────────────────────────────────────────────────

def main():
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("projects", cmd_projects))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info("Бот запущен...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
