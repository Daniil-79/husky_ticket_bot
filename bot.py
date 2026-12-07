"""Telegram notifier for two available Husky dance-floor tickets.

This bot only alerts. It never adds tickets to a cart or purchases anything.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import json
from pathlib import Path
from dataclasses import dataclass
from typing import Any

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError
from telegram import Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
)

EVENT_URL = os.getenv(
    "EVENT_URL",
    "https://redkassa.ru/events/bilety_na_concert_haski_yubileyniy_spb/14-12-2026/20-00",
)
CHECK_INTERVAL_SECONDS = max(60, int(os.getenv("CHECK_INTERVAL_SECONDS", "60")))
SUBSCRIBERS_FILE = Path(os.getenv("SUBSCRIBERS_FILE", "subscribers.json"))

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("husky-ticket-bot")


@dataclass
class Availability:
    confirmed: bool
    details: str
    price: str | None = None


def load_subscribers() -> set[int]:
    try:
        raw = json.loads(SUBSCRIBERS_FILE.read_text(encoding="utf-8"))
        return {int(chat_id) for chat_id in raw}
    except (OSError, ValueError, TypeError):
        return set()


def save_subscribers(subscribers: set[int]) -> None:
    try:
        SUBSCRIBERS_FILE.write_text(
            json.dumps(sorted(subscribers), ensure_ascii=False), encoding="utf-8"
        )
    except OSError:
        log.exception("Could not persist subscriber list")


async def inspect_redkassa() -> Availability:
    """Look for a real ticket offer, not just the word in the seating-map image.

    This is deliberately conservative: the bot only reports availability when
    a visible dance-floor offer contains an explicit quantity >= 2. If the
    ticket site's frontend changes, it returns an unconfirmed state instead
    of guessing.
    """
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page(
                locale="ru-RU",
                user_agent=(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
                ),
            )
            await page.goto(EVENT_URL, wait_until="domcontentloaded", timeout=45000)
            try:
                await page.get_by_text(re.compile(r"^\s*Списком\s*$", re.I)).first.click(timeout=4500)
            except PlaywrightTimeoutError:
                pass
            await page.wait_for_timeout(4500)

            result: dict[str, Any] = await page.evaluate(
                r"""() => {
                  const visible = (el) => {
                    const s = getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    return s.display !== 'none' && s.visibility !== 'hidden' &&
                           Number(s.opacity || 1) > 0 && r.width > 0 && r.height > 0;
                  };
                  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
                  const leaves = [...document.querySelectorAll('body *')].filter(el => {
                    if (!visible(el) || ['SCRIPT','STYLE','SVG','IMG','NOSCRIPT'].includes(el.tagName)) return false;
                    if (el.children.length > 0) return false;
                    return /танцпол/i.test(clean(el.innerText || el.textContent));
                  });
                  const offers = [];
                  for (const leaf of leaves.slice(0, 30)) {
                    let node = leaf;
                    for (let depth = 0; depth < 7 && node; depth++, node = node.parentElement) {
                      if (!visible(node)) continue;
                      const text = clean(node.innerText || '');
                      if (!text || text.length > 1000) continue;
                      if (!/₽|руб|руб\./i.test(text)) continue;
                      const selects = [...node.querySelectorAll('select')].filter(visible).map(sel => {
                        const opts = [...sel.options].filter(o => !o.disabled).map(o => ({
                          value: clean(o.value), label: clean(o.textContent)
                        }));
                        const nearby = clean(sel.parentElement?.innerText || '') + ' ' + clean(sel.getAttribute('aria-label'));
                        const nums = opts.map(o => Number(o.value || o.label)).filter(n => Number.isInteger(n) && n >= 0 && n <= 50);
                        return {opts, max: nums.length ? Math.max(...nums) : 0,
                                quantityHint: /колич|билет|мест|шт/i.test(nearby)};
                      });
                      const explicitCounts = [...text.matchAll(/(?:доступно|в наличии|осталось|свободно)\D{0,12}(\d{1,2})/ig)]
                        .map(m => Number(m[1]));
                      const explicitTicketCounts = [...text.matchAll(/\b(\d{1,2})\s*(?:билета|билетов|места|мест)\b/ig)]
                        .map(m => Number(m[1]));
                      const quantitySelects = selects.filter(s => s.quantityHint && s.max >= 2);
                      const count = Math.max(0, ...explicitCounts, ...explicitTicketCounts,
                                             ...quantitySelects.map(s => s.max));
                      if (count >= 2) {
                        const price = (text.match(/\d[\d\s]*\s*₽/) || [])[0] || null;
                        offers.push({text: text.slice(0, 350), count, price});
                      }
                    }
                  }
                  return {offers, title: clean(document.title)};
                }"""
            )
            offers = result.get("offers") or []
            if offers:
                best = offers[0]
                return Availability(
                    confirmed=True,
                    details=f"В блоке танцпола обнаружено минимум {best['count']} билета(ов). {best['text']}",
                    price=best.get("price"),
                )
            return Availability(
                confirmed=False,
                details=(
                    "Не удалось подтвердить 2 доступных билета на танцпол. "
                    "Сайт мог изменить интерфейс или не показать список мест; ложное уведомление не отправлено."
                ),
            )
        finally:
            await browser.close()


async def run_check(context: ContextTypes.DEFAULT_TYPE, chat_id: int | None = None) -> str:
    try:
        availability = await inspect_redkassa()
    except Exception as exc:  # Fail closed: never turn a fetch error into a positive alert.
        log.exception("Ticket check failed")
        return f"Проверка не завершилась: {type(exc).__name__}. Наличие не подтверждено."

    context.application.bot_data["last_check"] = availability.details
    context.application.bot_data["last_check_at"] = asyncio.get_running_loop().time()

    if availability.confirmed:
        if not context.application.bot_data.get("already_alerted", False):
            context.application.bot_data["already_alerted"] = True
            message = (
                "🎟️ ПОХОЖЕ, ПОЯВИЛИСЬ 2 БИЛЕТА НА ТАНЦПОЛ!\n\n"
                f"{availability.details}\n"
                + (f"Цена в карточке: {availability.price}\n" if availability.price else "")
                + f"\nОткрой и перепроверь перед оплатой: {EVENT_URL}"
            )
            targets = [chat_id] if chat_id else list(context.application.bot_data.get("subscribers", set()))
            for target in targets:
                if target:
                    await context.bot.send_message(chat_id=target, text=message, disable_web_page_preview=True)
        return availability.details

    context.application.bot_data["already_alerted"] = False
    return availability.details


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.message:
        return
    subscribers = context.application.bot_data.setdefault("subscribers", set())
    subscribers.add(update.effective_chat.id)
    save_subscribers(subscribers)
    await update.message.reply_text(
        "Я на посту по Хаски. Проверяю RedKassa примерно раз в минуту.\n"
        "Ищу именно предложение танцпола, где явно доступно минимум 2 билета.\n\n"
        "Команды: /check — проверить сейчас, /status — статус, /stop — выключить уведомления."
    )


async def check_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text("Проверяю билетную страницу…")
    result = await run_check(context, update.effective_chat.id if update.effective_chat else None)
    await update.message.reply_text(result[:3500], disable_web_page_preview=True)


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    active = bool(update.effective_chat and update.effective_chat.id in context.application.bot_data.get("subscribers", set()))
    last = context.application.bot_data.get("last_check", "Проверок пока не было.")
    await update.message.reply_text(
        f"Уведомления: {'включены' if active else 'выключены'}\n"
        f"Интервал: {CHECK_INTERVAL_SECONDS} сек.\n"
        f"Последний результат: {last}",
        disable_web_page_preview=True,
    )


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    subscribers = context.application.bot_data.setdefault("subscribers", set())
    subscribers.discard(update.effective_chat.id)
    save_subscribers(subscribers)
    await update.message.reply_text("Остановил уведомления для этого чата.")


async def scheduled_check(context: ContextTypes.DEFAULT_TYPE) -> None:
    await run_check(context)


def main() -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN in your hosting Secrets / environment variables.")

    app: Application = ApplicationBuilder().token(token).build()
    app.bot_data["subscribers"] = load_subscribers()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("check", check_command))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("stop", stop))
    app.job_queue.run_repeating(scheduled_check, interval=CHECK_INTERVAL_SECONDS, first=20)
    log.info("Starting Husky ticket watcher; interval=%s sec", CHECK_INTERVAL_SECONDS)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
