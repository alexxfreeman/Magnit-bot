"""
Telegram-бот: поиск товаров со скидкой в магазинах «Магнит» рядом с вами.

Возможности:
  • поиск по названию, артикулу или ссылке на товар с magnit.ru
  • выбор города (/city) или отправка геолокации
  • настройка радиуса поиска (/radius)
  • проверка наличия и цены в магазинах рядом, скидки подсвечиваются
  • режим «только скидки» (/sale <запрос>)

Запуск: BOT_TOKEN=... python bot.py
На Render добавляется health-сервер на PORT (чтобы бесплатный web service жил).
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
from pathlib import Path

import aiohttp
from aiohttp import web
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from magnit_api import MagnitAPI, MagnitError, geocode_city, Store, Product

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("magnit-bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DATA_FILE = Path(os.getenv("DATA_FILE", str(Path(__file__).parent / "users.json")))
DEFAULT_CITY = ("Москва", 55.7558, 37.6173)
DEFAULT_RADIUS = 3.0
MAX_RESULTS = 15

router = Router()
users: dict[str, dict] = {}
# временное хранилище кандидатов: cb_token -> {"term": ..., "only_discount": ...}
pending: dict[str, dict] = {}
_cb_counter = 0


# ---------------- персистентность ----------------

def load_users():
    global users
    if DATA_FILE.exists():
        try:
            users = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        except Exception:
            users = {}


def save_users():
    try:
        DATA_FILE.write_text(json.dumps(users, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log.warning("save_users failed: %s", e)


def get_user(uid: int) -> dict:
    key = str(uid)
    if key not in users:
        users[key] = {"city": DEFAULT_CITY[0], "lat": DEFAULT_CITY[1],
                      "lon": DEFAULT_CITY[2], "radius": DEFAULT_RADIUS}
    return users[key]


# ---------------- форматирование ----------------

def esc(s: str) -> str:
    return html.escape(s, quote=False)


def fmt_price(p: Product) -> str:
    if p.has_discount and p.old_price:
        return (f"🔥 <b>{p.price:.2f} ₽</b>  <s>{p.old_price:.2f} ₽</s>  "
                f"−{p.discount}%")
    return f"<b>{p.price:.2f} ₽</b>"


def fmt_stock(q: int | None) -> str:
    if q is None:
        return "в наличии"
    if q <= 5:
        return f"осталось {q} шт ⚠️"
    return f"в наличии ({q} шт)"


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📍 Отправить геолокацию", request_location=True)],
            [KeyboardButton(text="🏙 Мой город"), KeyboardButton(text="ℹ️ Помощь")],
        ],
        resize_keyboard=True,
        input_field_placeholder="Название товара, артикул или ссылка…",
    )


HELP = (
    "🛒 <b>Бот поиска скидок в «Магните»</b>\n\n"
    "Просто отправьте:\n"
    "• <b>название товара</b> — например, <i>молоко сгущенное</i>\n"
    "• <b>артикул</b> — например, <i>1000014681</i>\n"
    "• <b>ссылку</b> с magnit.ru — <i>https://magnit.ru/product/…</i>\n\n"
    "Бот найдёт товар и покажет, в каких магазинах рядом он есть, "
    "по какой цене и со какой скидкой. 🔥\n\n"
    "<b>Команды:</b>\n"
    "/city Казань — установить город\n"
    "/radius 5 — радиус поиска в км (1–30)\n"
    "/sale кофе — искать только товары со скидкой\n"
    "/settings — текущие настройки\n\n"
    "📍 Ещё точнее: отправьте свою геолокацию кнопкой ниже.\n\n"
    "⚠️ Цены и наличие — с сайта magnit.ru, могут отличаться от кассы. "
    "Скидки «по карте» требуют карту лояльности «Магнит»."
)


# ---------------- хендлеры ----------------

@router.message(CommandStart())
async def cmd_start(m: Message):
    u = get_user(m.from_user.id)
    await m.answer(
        f"Привет! 👋\n\n{HELP}\n\n"
        f"Текущий город: <b>{esc(u['city'])}</b>, радиус: <b>{u['radius']:g} км</b>.",
        reply_markup=main_keyboard(),
    )


@router.message(Command("help"))
@router.message(F.text == "ℹ️ Помощь")
async def cmd_help(m: Message):
    await m.answer(HELP, reply_markup=main_keyboard())


@router.message(Command("settings"))
@router.message(F.text == "🏙 Мой город")
async def cmd_settings(m: Message):
    u = get_user(m.from_user.id)
    await m.answer(
        f"⚙️ <b>Настройки</b>\n"
        f"Город: <b>{esc(u['city'])}</b>\n"
        f"Координаты: {u['lat']:.4f}, {u['lon']:.4f}\n"
        f"Радиус: <b>{u['radius']:g} км</b>\n\n"
        f"Изменить: /city Название, /radius Число, или отправьте 📍 геолокацию.",
        reply_markup=main_keyboard(),
    )


@router.message(Command("city"))
async def cmd_city(m: Message):
    name = (m.text or "").partition(" ")[2].strip()
    if not name:
        await m.answer("Укажите город: <code>/city Казань</code>")
        return
    msg = await m.answer(f"🔎 Ищу город «{esc(name)}»…")
    async with aiohttp.ClientSession() as session:
        geo = await geocode_city(session, name)
    if not geo:
        await msg.edit_text("Не нашёл такой город 😔 Попробуйте уточнить название или отправьте 📍 геолокацию.")
        return
    lat, lon, found = geo
    u = get_user(m.from_user.id)
    u.update(city=found, lat=lat, lon=lon)
    save_users()
    await msg.edit_text(f"✅ Город установлен: <b>{esc(found)}</b>\nРадиус: {u['radius']:g} км. Теперь отправьте название товара!")


@router.message(Command("radius"))
async def cmd_radius(m: Message):
    arg = (m.text or "").partition(" ")[2].strip().replace(",", ".")
    try:
        r = float(arg)
        if not 0.5 <= r <= 30:
            raise ValueError
    except ValueError:
        await m.answer("Укажите радиус от 0.5 до 30 км: <code>/radius 5</code>")
        return
    u = get_user(m.from_user.id)
    u["radius"] = r
    save_users()
    await m.answer(f"✅ Радиус поиска: <b>{r:g} км</b>")


@router.message(F.location)
async def on_location(m: Message):
    u = get_user(m.from_user.id)
    u.update(lat=m.location.latitude, lon=m.location.longitude, city="📍 моя геолокация")
    save_users()
    await m.answer(
        f"✅ Геолокация сохранена! Буду искать в радиусе <b>{u['radius']:g} км</b> от вас.\n"
        "Отправьте название товара, артикул или ссылку.",
        reply_markup=main_keyboard(),
    )


URL_RE = re.compile(r"magnit\.ru/product/(\d{6,})", re.I)


def parse_query(text: str) -> str | None:
    """Извлекает артикул из ссылки или возвращает текст как есть."""
    m = URL_RE.search(text)
    if m:
        return m.group(1)
    return text.strip() or None


def next_cb(term: str, only_discount: bool) -> str:
    global _cb_counter
    _cb_counter += 1
    token = str(_cb_counter)
    pending[token] = {"term": term, "only_discount": only_discount}
    if len(pending) > 5000:
        for k in list(pending)[:1000]:
            pending.pop(k, None)
    return token


async def do_availability(m: Message, term: str, only_discount: bool):
    u = get_user(m.from_user.id)
    status = await m.answer(
        f"🏪 Ищу магазины в радиусе {u['radius']:g} км ({esc(u['city'])})…"
    )
    try:
        async with MagnitAPI() as api:
            stores = await api.stores_near(u["lat"], u["lon"], u["radius"])
            if not stores:
                await status.edit_text(
                    "😔 В этом радиусе магазинов «Магнит» не найдено.\n"
                    "Увеличьте радиус (/radius 10) или смените город (/city)."
                )
                return
            await status.edit_text(
                f"🏪 Магазинов рядом: {len(stores)}. Проверяю наличие товара…"
            )
            results = await api.availability(term, stores, only_discount=only_discount)
    except MagnitError as e:
        log.error("API error: %s", e)
        await status.edit_text("😔 Сайт Магнита временно не отвечает. Попробуйте позже.")
        return

    if not results:
        extra = " со скидкой" if only_discount else ""
        await status.edit_text(
            f"😔 Товар{extra} не найден в магазинах рядом ({len(stores)} шт проверено).\n"
            "Попробуйте увеличить радиус или изменить запрос."
        )
        return

    shown = results[:MAX_RESULTS]
    first = shown[0][1]
    lines = [f"🛒 <b>{esc(first.name)}</b>"]
    if first.url:
        lines.append(f'<a href="{first.url}">Карточка товара на magnit.ru</a>')
    lines.append(f"Найдено в {len(results)} магазинах рядом (показано {len(shown)}):\n")
    for i, (s, p) in enumerate(shown, 1):
        lines.append(
            f"<b>{i}. {esc(s.type_name)}</b> — {esc(s.address)}\n"
            f"    {fmt_price(p)} · {fmt_stock(p.quantity)} · 📏 {s.distance_km:.1f} км"
        )
    lines.append("\n⚠️ Наличие и цены с сайта magnit.ru и могут меняться в течение дня.")
    text = "\n".join(lines)
    await status.edit_text(text[:4000], disable_web_page_preview=True)


@router.message(Command("sale"))
async def cmd_sale(m: Message):
    term = (m.text or "").partition(" ")[2].strip()
    if not term:
        await m.answer("Что ищем со скидкой? Например: <code>/sale кофе</code>")
        return
    await handle_query(m, term, only_discount=True)


@router.callback_query(F.data.startswith("pick:"))
async def on_pick(cb: CallbackQuery):
    token = cb.data.split(":", 1)[1]
    info = pending.pop(token, None)
    await cb.answer()
    if not info:
        await cb.message.answer("Запрос устарел, отправьте его ещё раз 🙏")
        return
    await cb.message.edit_text(f"🔎 Выбрано: <b>{esc(info['term'])}</b>")
    await do_availability(cb.message, info["term"], info["only_discount"])


@router.message(F.text)
async def on_text(m: Message):
    term = parse_query(m.text or "")
    if not term:
        return
    await handle_query(m, term, only_discount=False)


async def handle_query(m: Message, term: str, only_discount: bool):
    # артикул или ссылка — сразу проверяем наличие
    if term.isdigit():
        await do_availability(m, term, only_discount)
        return

    u = get_user(m.from_user.id)
    status = await m.answer(f"🔎 Ищу «{esc(term)}» в каталоге Магнита…")
    try:
        async with MagnitAPI() as api:
            # ищем в ближайшем магазине, чтобы каталог был локальным
            stores = await api.stores_near(u["lat"], u["lon"], u["radius"])
            store_code = stores[0].code if stores else None
            products = await api.search_products(
                term, store_code=store_code or "992301", limit=6, only_discount=only_discount
            )
    except MagnitError as e:
        log.error("API error: %s", e)
        await status.edit_text("😔 Сайт Магнита временно не отвечает. Попробуйте позже.")
        return

    if not products:
        extra = " со скидкой" if only_discount else ""
        await status.edit_text(f"😔 Ничего не нашёл по запросу «{esc(term)}»{extra}. Попробуйте другое название.")
        return

    if len(products) == 1 or term.lower() in products[0].name.lower():
        # достаточно точное совпадение — сразу наличие
        await status.edit_text(f"🔎 Нашёл: <b>{esc(products[0].name)}</b>")
        await do_availability(m, products[0].id, only_discount)
        return

    buttons = []
    for p in products[:6]:
        price = f"🔥{p.price:.0f}₽ −{p.discount}%" if p.has_discount else f"{p.price:.0f}₽"
        label = f"{p.name[:48]} · {price}"
        buttons.append([InlineKeyboardButton(
            text=label, callback_data=f"pick:{next_cb(p.id, only_discount)}"
        )])
    await status.edit_text(
        f"Нашёл несколько товаров по запросу «{esc(term)}». Выберите нужный 👇",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


# ---------------- запуск ----------------

async def health_handler(request):
    return web.Response(text="Magnit bot is running 🛒")


async def run_health_server():
    port = int(os.getenv("PORT", "0"))
    if not port:
        return None
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log.info("Health server on :%s", port)
    return runner


async def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN не задан! Получите токен у @BotFather и задайте переменную окружения BOT_TOKEN.")
    load_users()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    await run_health_server()
    log.info("Bot starting (long polling)…")
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit) as e:
        log.info("Stopped: %s", e)
