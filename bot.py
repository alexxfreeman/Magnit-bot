"""
Telegram-бот: поиск товаров и скидок в «Магните» рядом.
Управление через inline-кнопки, FSM, избранное и список покупок.

Новое:
  • Категории: вместо «вино / крепкий алкоголь / пиво» — одна категория «алкоголь».
  • Карта: бот сам РИСУЕТ карту (PNG) со всеми магазинами-номерами и вашей точкой,
    а не кидает ссылку на один маркер в «средних координатах».
  • Геолокация: кнопка «📍 Геолокация» прямо в главном меню — можно отправить точку
    и сохранить её под своим именем («Дом», «Работа», «Дача»…), переключаться и удалять.

Запуск: BOT_TOKEN=... python bot.py
Зависимости: pip install staticmap  (рисование карты; без него работает fallback со ссылками)
На Render: health-сервер поднимается на PORT.
"""
from __future__ import annotations

import asyncio
import html
import io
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
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from magnit_api import MagnitAPI, MagnitError, Product, Store, geocode_city

# --- Необязательная зависимость для рисования карты -------------------------
try:
    from staticmap import CircleMarker, IconMarker, StaticMap
    from PIL import Image, ImageDraw, ImageFont
    HAS_STATICMAP = True
except ImportError:  # бот работает и без staticmap — карта будет ссылками
    HAS_STATICMAP = False

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("magnit-bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DATA_FILE = Path(os.getenv("DATA_FILE", str(Path(__file__).parent / "users.json")))
DEFAULT_CITY = ("Москва", 55.7558, 37.6173)
DEFAULT_RADIUS = 3.0
MAX_RESULTS = 12
PAGE_SIZE = 15
WATCH_INTERVAL_MIN = int(os.getenv("WATCH_INTERVAL_MIN", "180"))
MAP_MAX_MARKERS = 40          # сколько магазинов рисуем на одной карте
TILE_HEADERS = {"User-Agent": "magnit-deals-tg-bot/1.0"}

router = Router()
users: dict[str, dict] = {}

Q: dict[str, dict] = {}
PICK: dict[str, dict] = {}
_qc = 0
_pc = 0

POPULAR_CITIES = ["Москва", "Санкт-Петербург", "Казань", "Екатеринбург",
                  "Новосибирск", "Краснодар", "Нижний Новгород", "Ростов-на-Дону"]

# ИСПРАВЛЕНО: вино / крепкий алкоголь / пиво объединены в одну категорию «алкоголь»
CATEGORIES = [
    "кофе", "молоко", "сыр", "шоколад", "чай", "печенье",
    "сок", "масло сливочное", "курица", "яйца",
    "алкоголь",
]

RADII = [1, 3, 5, 10, 15, 30]
SORTS = {"discount": "🔥 скидка", "price": "💰 цена", "distance": "📏 ближе"}


class S(StatesGroup):
    search = State()
    city = State()
    list_add = State()
    place_geo = State()    # ждём, пока пользователь пришлёт точку
    place_name = State()   # ждём имя для сохранённой точки


# ---------------- персистентность ----------------

def load_users():
    global users
    if DATA_FILE.exists():
        try:
            users = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        except Exception:
            users = {}


_save_task: asyncio.Task | None = None


async def _save_soon():
    await asyncio.sleep(1.5)
    try:
        DATA_FILE.write_text(json.dumps(users, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log.warning("save_users failed: %s", e)


def save_users():
    global _save_task
    if _save_task and not _save_task.done():
        _save_task.cancel()
    _save_task = asyncio.create_task(_save_soon())


def get_user(uid: int) -> dict:
    key = str(uid)
    u = users.setdefault(key, {})
    u.setdefault("city", DEFAULT_CITY[0])
    u.setdefault("lat", DEFAULT_CITY[1])
    u.setdefault("lon", DEFAULT_CITY[2])
    u.setdefault("radius", DEFAULT_RADIUS)
    u.setdefault("only_discount", False)
    u.setdefault("sort", "discount")
    u.setdefault("fav", [])
    u.setdefault("list", [])
    u.setdefault("watch", True)
    u.setdefault("seen", {})
    # НОВОЕ: сохранённые точки
    u.setdefault("places", [])     # [{"name","lat","lon","city"}, ...]
    u.setdefault("place", None)    # имя активной точки
    return u


# ---------------- утилиты ----------------

def esc(s: str) -> str:
    return html.escape(str(s), quote=False)


def new_q(**kw) -> str:
    global _qc
    _qc += 1
    k = str(_qc)
    Q[k] = kw
    if len(Q) > 3000:
        for old in list(Q)[:1000]:
            Q.pop(old, None)
    return k


def new_pick(pid: str, name: str, only_discount: bool) -> str:
    global _pc
    _pc += 1
    k = str(_pc)
    PICK[k] = {"id": pid, "name": name, "od": only_discount}
    if len(PICK) > 3000:
        for old in list(PICK)[:1000]:
            PICK.pop(old, None)
    return k


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def kb(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def safe_edit(msg: Message, text: str, markup: InlineKeyboardMarkup | None = None):
    try:
        await msg.edit_text(text[:4000], reply_markup=markup, disable_web_page_preview=True)
    except TelegramBadRequest as e:
        if "message is not modified" in str(e):
            return
        try:
            await msg.answer(text[:4000], reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass


def fmt_price(p: Product) -> str:
    if p.has_discount and p.old_price:
        return f"🔥 <b>{p.price:.2f} ₽</b> <s>{p.old_price:.2f} ₽</s> −{p.discount}%"
    return f"<b>{p.price:.2f} ₽</b>"


def fmt_stock(q: int | None) -> str:
    if q is None:
        return "в наличии"
    if q <= 5:
        return f"осталось {q} шт ⚠️"
    return f"{q} шт"


def short(name: str, n: int = 40) -> str:
    return name if len(name) <= n else name[:n - 1] + "…"


URL_RE = re.compile(r"magnit\.ru/product/(\d{6,})", re.I)


def parse_query(text: str) -> str | None:
    m = URL_RE.search(text)
    if m:
        return m.group(1)
    return text.strip() or None


def sort_results(res: list[tuple[Store, Product]], mode: str):
    if mode == "price":
        res.sort(key=lambda sp: (sp[1].price, sp[0].distance_km))
    elif mode == "distance":
        res.sort(key=lambda sp: (sp[0].distance_km, sp[1].price))
    else:
        res.sort(key=lambda sp: (-sp[1].discount, sp[1].price, sp[0].distance_km))


def in_fav(u: dict, pid: str) -> bool:
    return any(x["id"] == pid for x in u["fav"])


def in_list(u: dict, pid: str) -> bool:
    return any(x["id"] == pid for x in u["list"])


def store_map_url(s: Store) -> str:
    """Ссылка на OSM с маркером конкретного магазина (используется в fallback)."""
    return f"https://www.openstreetmap.org/?mlat={s.lat}&mlon={s.lon}&zoom=17&layers=M"


# ---------------- рисование карты (staticmap + Pillow) ----------------

_FONT_CACHE: dict[int, object] = {}


def _pin_font(size: int):
    if size in _FONT_CACHE:
        return _FONT_CACHE[size]
    font = None
    for path in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                 "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                 "/Library/Fonts/Arial Bold.ttf",
                 "C:/Windows/arialbd.ttf"):
        try:
            font = ImageFont.truetype(path, size)
            break
        except Exception:
            continue
    if font is None:
        font = ImageFont.load_default()
    _FONT_CACHE[size] = font
    return font


def make_pin(n: int):
    """Красный пин с номером магазина (как в тексте результата)."""
    W, H = 40, 52
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    cx, cy, r = 20, 18, 15
    d.polygon([(cx - 6, cy + 9), (cx, H - 2), (cx + 6, cy + 9)], fill=(214, 40, 40, 255))
    d.ellipse([cx - r, cy - r, cx + r, cy + r],
              fill=(214, 40, 40, 255), outline=(255, 255, 255, 255), width=3)
    txt = str(n)
    font = _pin_font(19 if len(txt) == 1 else 15 if len(txt) == 2 else 12)
    bb = d.textbbox((0, 0), txt, font=font)
    d.text((cx - (bb[2] - bb[0]) / 2 - bb[0], cy - (bb[3] - bb[1]) / 2 - bb[1]),
           txt, font=font, fill=(255, 255, 255, 255))
    return img


def render_stores_map(stores: list[Store], ulat: float, ulon: float):
    """
    Рисует PNG: все магазины — нумерованные красные пины,
    пользователь — синяя точка. Zoom подбирается автоматически.
    """
    m = StaticMap(1000, 750,
                  url_format="https://tile.openstreetmap.org/{z}/{x}/{y}.png",
                  headers=TILE_HEADERS, zoom_max=18)
    shown = stores[:MAP_MAX_MARKERS]
    for i, s in enumerate(shown, 1):
        m.add_marker(IconMarker((s.lon, s.lat), make_pin(i), 20, 50))
    # синяя точка — пользователь
    m.add_marker(CircleMarker((ulon, ulat), "#ffffff", 18))
    m.add_marker(CircleMarker((ulon, ulat), "#1a73e8", 12))
    return m.render()


def map_caption(stores: list[Store]) -> str:
    """Подпись к карте: номера совпадают с пинами."""
    lines = [f"🗺 <b>Магазины на карте</b> ({len(stores)}) · 🔵 — вы\n"]
    for i, s in enumerate(stores[:15], 1):
        lines.append(f"{i}. {esc(short(s.address, 34))} · {s.distance_km:.1f} км")
    if len(stores) > 15:
        lines.append(f"…и ещё {len(stores) - 15}")
    if len(stores) > MAP_MAX_MARKERS:
        lines.append(f"\nНа карте показаны ближайшие {MAP_MAX_MARKERS}.")
    lines.append("\nНомера пинов = номера в списке выше.")
    return "\n".join(lines)[:1024]


async def send_stores_map(target: Message, stores: list[Store], u: dict):
    """Отправляет нарисованную карту; при ошибке — fallback со ссылками на точки."""
    if HAS_STATICMAP:
        wait = None
        try:
            wait = await target.answer("🗺 Рисую карту…")
            loop = asyncio.get_running_loop()
            img = await asyncio.wait_for(
                loop.run_in_executor(None, render_stores_map, stores, u["lat"], u["lon"]),
                timeout=60,
            )
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            buf.seek(0)
            await target.answer_photo(buf, caption=map_caption(stores))
            if wait:
                try:
                    await wait.delete()
                except Exception:
                    pass
            return
        except Exception as e:
            log.warning("map render failed: %s", e)
            if wait:
                try:
                    await wait.delete()
                except Exception:
                    pass
    # fallback: ссылки на конкретные магазины (не «средняя точка»!)
    lines = [f"🗺 <b>Магазины рядом</b> ({len(stores)}) — нажмите на адрес, чтобы открыть точку на карте:\n"]
    for i, s in enumerate(stores[:10], 1):
        lines.append(f'{i}. <a href="{store_map_url(s)}">{esc(short(s.address, 45))}</a> · {s.distance_km:.1f} км')
    if len(stores) > 10:
        lines.append(f"…и ещё {len(stores) - 10}")
    await target.answer("\n".join(lines), disable_web_page_preview=True)


# ---------------- геолокация / сохранённые точки ----------------

async def reverse_city(lat: float, lon: float) -> str:
    """Определяет город по координатам (Nominatim). Пустая строка при неудаче."""
    try:
        async with aiohttp.ClientSession(headers=TILE_HEADERS) as s:
            async with s.get(
                "https://nominatim.openstreetmap.org/reverse",
                params={"lat": lat, "lon": lon, "format": "json",
                        "accept-language": "ru", "zoom": 10},
                timeout=aiohttp.ClientTimeout(total=8),
            ) as r:
                if r.status == 200:
                    a = (await r.json()).get("address", {})
                    return (a.get("city") or a.get("town") or a.get("village")
                            or a.get("county") or a.get("state") or "")
    except Exception:
        pass
    return ""


def unique_place_name(u: dict, base: str) -> str:
    names = {p["name"].lower() for p in u["places"]}
    if base.lower() not in names:
        return base
    n = 2
    while f"{base} {n}".lower() in names:
        n += 1
    return f"{base} {n}"


async def save_place(u: dict, name: str, lat: float, lon: float) -> str:
    """Сохраняет/обновляет точку и делает её активной. Возвращает отображаемое имя."""
    name = name.strip()[:30] or "Моя точка"
    city = await reverse_city(lat, lon)
    existing = next((p for p in u["places"] if p["name"].lower() == name.lower()), None)
    if existing:
        existing.update(lat=lat, lon=lon, city=city or existing.get("city", ""))
        final_name = existing["name"]
    else:
        final_name = unique_place_name(u, name)
        u["places"].append({"name": final_name, "lat": lat, "lon": lon, "city": city})
    activate_place(u, final_name)
    save_users()
    return final_name


def activate_place(u: dict, name: str):
    p = next((x for x in u["places"] if x["name"] == name), None)
    if not p:
        return
    u["place"] = p["name"]
    u["lat"], u["lon"] = p["lat"], p["lon"]
    u["city"] = p.get("city") or p["name"]



# ---------------- главное меню ----------------

def loc_line(u: dict) -> str:
    if u.get("place"):
        city = f" · {esc(u['city'])}" if u.get("city") and u["city"] != u["place"] else ""
        return f"📍 Место: <b>{esc(u['place'])}</b>{city}"
    return f"🏙 <b>{esc(u['city'])}</b>"


def menu_text(u: dict) -> str:
    mode = "🔥 только скидки" if u["only_discount"] else "все товары"
    return (f"🛒 <b>Магнит · скидки рядом</b>\n"
            f"{loc_line(u)} · радиус <b>{u['radius']:g} км</b> · {mode}\n\n"
            f"Выберите действие кнопкой ниже 👇\n"
            f"Или просто напишите название товара.")


def menu_kb(u: dict) -> InlineKeyboardMarkup:
    return kb([
        [btn("🔎 Найти товар", "menu:search")],
        [btn("🔥 Скидки рядом", "menu:deals")],
        [btn(f"⭐ Избранное ({len(u['fav'])})", "fav:list"),
         btn(f"🛒 Список ({len(u['list'])})", "list:view")],
        # НОВОЕ: геолокация видна прямо в главном меню
        [btn("📍 Геолокация", "pl:list"), btn("⚙️ Настройки", "set:main")],
        [btn("ℹ️ Помощь", "menu:help")],
    ])


def reply_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📍 Отправить геолокацию", request_location=True)],
                  [KeyboardButton(text="🏠 Меню")]],
        resize_keyboard=True, input_field_placeholder="Название товара или ссылка…",
    )


async def show_menu(m: Message, u: dict):
    await m.answer(menu_text(u), reply_markup=menu_kb(u))


# ---------------- рендер результата ----------------

def render_result(u: dict, term: str, stores_n: int,
                  res: list[tuple[Store, Product]], od: bool,
                  page: int = 0) -> tuple[str, InlineKeyboardMarkup, str | None]:
    sort_results(res, u["sort"])

    if page == 0:
        shown = res[:MAX_RESULTS]
    else:
        start = MAX_RESULTS + (page - 1) * PAGE_SIZE
        shown = res[start:start + PAGE_SIZE]

    first = res[0][1] if res else None
    if not first:
        return "😔 Нет результатов.", kb([[btn("◀️ Меню", "menu:main")]]), None

    lines = [f"🛒 <b>{esc(first.name)}</b>"]
    if first.url:
        lines.append(f'<a href="{first.url}">Карточка на magnit.ru</a>')

    total = len(res)
    if page == 0:
        lines.append(f"Найдено в <b>{total}</b> магазинах (проверено {stores_n}, показано {len(shown)})")
    else:
        lines.append(f"Магазины {start + 1}–{start + len(shown)} из <b>{total}</b>")

    lines.append(f"Сортировка: {SORTS[u['sort']]}\n")

    for i, (s, p) in enumerate(shown, 1):
        badge = " · " + ", ".join(p.badges[:2]) if p.badges else ""
        end = f" · акция до {esc(p.promo_end[:10])}" if p.promo_end else ""
        lines.append(f"<b>{i}. {esc(s.type_name)}</b> — {esc(s.address)}\n"
                     f"    {fmt_price(p)} · {fmt_stock(p.quantity)} · 📏 {s.distance_km:.1f} км{badge}{end}")

    lines.append("\n⚠️ Данные с magnit.ru, касса может отличаться.")

    qk = new_q(kind="avail", term=term, od=od, pid=first.id, name=first.name,
               res=res, stores_n=stores_n)

    rows = []
    if res:
        rows.append([btn("🗺 Все магазины на карте", f"map:{qk}")])

    rows.append([
        btn("⭐ В избранное" if not in_fav(u, first.id) else "💔 Убрать из избранного", f"fav:add:{qk}"),
        btn("🛒 В список" if not in_list(u, first.id) else "➖ Убрать из списка", f"list:add:{qk}"),
    ])
    rows.append([btn("↕️ Сортировка", f"sort:{qk}"), btn("🔄 Обновить", f"again:{qk}")])

    if total > MAX_RESULTS and page == 0:
        rows.append([btn(f"📋 Все {total} магазинов", f"all:{qk}:1")])
    elif page > 0:
        nav_row = []
        if page > 1:
            nav_row.append(btn("◀️ Назад", f"all:{qk}:{page - 1}"))
        next_start = MAX_RESULTS + page * PAGE_SIZE
        if next_start < total:
            nav_row.append(btn("Вперёд ▶️", f"all:{qk}:{page + 1}"))
        if nav_row:
            rows.append(nav_row)
        rows.append([btn("◀️ К первым результатам", f"all:{qk}:0")])

    rows.append([btn("🔎 Новый поиск", "menu:search"), btn("◀️ Меню", "menu:main")])

    return "\n".join(lines), kb(rows), first.image


# ---------------- поиск ----------------

async def run_availability(target: Message, uid: int, term: str, od: bool, edit: bool = True):
    u = get_user(uid)
    status = target if edit else await target.answer("⏳ Ищу…")
    if edit:
        await safe_edit(status, f"🏪 Ищу магазины в радиусе {u['radius']:g} км…")
    try:
        async with MagnitAPI() as api:
            stores = await api.stores_near(u["lat"], u["lon"], u["radius"])
            if not stores:
                await safe_edit(status, "😔 Рядом нет магазинов «Магнит».\n"
                                        "Проверьте геолокацию (📍 в меню) или увеличьте радиус.",
                                kb([[btn("📍 Геолокация", "pl:list")],
                                    [btn("⚙️ Изменить радиус", "set:radius")],
                                    [btn("◀️ Меню", "menu:main")]]))
                return
            if edit:
                await safe_edit(status, f"🏪 Магазинов: {len(stores)}. Проверяю наличие…")
            res = await api.availability(term, stores, only_discount=od)
    except MagnitError as e:
        log.error("API: %s", e)
        await safe_edit(status, "😔 Магнит временно не отвечает. Попробуйте позже.",
                        kb([[btn("🔄 Повторить", "menu:search")], [btn("◀️ Меню", "menu:main")]]))
        return
    if not res:
        await safe_edit(status, f"😔 Не найдено{' со скидкой' if od else ''} в {len(stores)} магазинах рядом.",
                        kb([[btn("⚙️ Увеличить радиус", "set:radius")],
                            [btn("🔎 Новый поиск", "menu:search")], [btn("◀️ Меню", "menu:main")]]))
        return
    text, markup, _ = render_result(u, term, len(stores), res, od, page=0)
    await safe_edit(status, text, markup)


async def handle_query(m: Message, term: str, od: bool | None = None):
    u = get_user(m.from_user.id)
    od = u["only_discount"] if od is None else od
    if term.isdigit():
        await run_availability(m, m.from_user.id, term, od, edit=False)
        return
    status = await m.answer(f"🔎 Ищу «{esc(term)}» в каталоге…")
    try:
        async with MagnitAPI() as api:
            stores = await api.stores_near(u["lat"], u["lon"], u["radius"])
            code = stores[0].code if stores else "992301"
            products = await api.search_products(term, store_code=code, limit=6, only_discount=od)
    except MagnitError as e:
        log.error("API: %s", e)
        await safe_edit(status, "😔 Магнит временно не отвечает.", kb([[btn("◀️ Меню", "menu:main")]]))
        return
    if not products:
        await safe_edit(status, f"😔 Ничего не нашёл по «{esc(term)}».",
                        kb([[btn("🔎 Искать снова", "menu:search")], [btn("◀️ Меню", "menu:main")]]))
        return
    if len(products) == 1 or term.lower() in products[0].name.lower():
        await run_availability(status, m.from_user.id, products[0].id, od, edit=True)
        return
    rows = []
    for p in products[:6]:
        price = f"🔥{p.price:.0f}₽ −{p.discount}%" if p.has_discount else f"{p.price:.0f}₽"
        rows.append([btn(f"{short(p.name, 42)} · {price}", f"pick:{new_pick(p.id, p.name, od)}")])
    rows.append([btn("🔎 Другой запрос", "menu:search"), btn("◀️ Меню", "menu:main")])
    await safe_edit(status, f"Нашёл несколько товаров по «{esc(term)}». Выберите 👇", kb(rows))


# ---------------- хендлеры меню ----------------

@router.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    u = get_user(m.from_user.id)
    await m.answer("Привет! 👋 Всё управление — кнопками.", reply_markup=reply_kb())
    await show_menu(m, u)
    # НОВОЕ: у нового пользователя нет своей точки — сразу предлагаем
    if not u["places"] and u["city"] == DEFAULT_CITY[0] and abs(u["lat"] - DEFAULT_CITY[1]) < 1e-6:
        await m.answer("💡 Совет: нажмите <b>📍 Геолокация</b> в меню и пришлите свою точку — "
                       "поиск будет по магазинам рядом с вами, а не по центру Москвы.",
                       reply_markup=kb([[btn("📍 Геолокация", "pl:list")]]))


@router.message(Command("menu"))
@router.message(F.text == "🏠 Меню")
async def cmd_menu(m: Message, state: FSMContext):
    await state.clear()
    await show_menu(m, get_user(m.from_user.id))


@router.callback_query(F.data == "menu:main")
async def cb_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer()
    u = get_user(cb.from_user.id)
    await safe_edit(cb.message, menu_text(u), menu_kb(u))


@router.callback_query(F.data == "menu:help")
async def cb_help(cb: CallbackQuery):
    await cb.answer()
    txt = ("ℹ️ <b>Как пользоваться</b>\n\n"
           "• 🔎 <b>Найти товар</b> — название, артикул или ссылка magnit.ru\n"
           "• 🔥 <b>Скидки рядом</b> — категории или свой запрос\n"
           "• 📍 <b>Геолокация</b> — пришлите свою точку и сохраните её под именем "
           "(«Дом», «Работа»…); между точками можно переключаться\n"
           "• 🗺 <b>Карта</b> — в результатах есть кнопка «Все магазины на карте»: "
           "пришлю картинку с нумерованными точками\n"
           "• ⭐ <b>Избранное</b> — сохранённые товары и уведомления о снижении цены\n"
           "• 🛒 <b>Список покупок</b> — проверка всего списка разом\n"
           "• ⚙️ <b>Настройки</b> — город, радиус, сортировка\n\n"
           "Текст можно писать в любой момент — это поиск.\n"
           "⚠️ Цены и остатки с сайта, могут отличаться от кассы.")
    await safe_edit(cb.message, txt, kb([[btn("◀️ Меню", "menu:main")]]))


@router.callback_query(F.data == "menu:search")
async def cb_search(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.set_state(S.search)
    await safe_edit(cb.message, "🔎 Напишите <b>название товара</b>, артикул или ссылку с magnit.ru:",
                    kb([[btn("✖️ Отмена", "menu:main")]]))


@router.message(StateFilter(S.search), F.text)
async def on_search_text(m: Message, state: FSMContext):
    term = parse_query(m.text or "")
    await state.clear()
    if term:
        await handle_query(m, term)


@router.callback_query(F.data.startswith("pick:"))
async def cb_pick(cb: CallbackQuery):
    info = PICK.get(cb.data.split(":", 1)[1])
    await cb.answer()
    if not info:
        await safe_edit(cb.message, "Запрос устарел 🙏", kb([[btn("🔎 Новый поиск", "menu:search")]]))
        return
    await run_availability(cb.message, cb.from_user.id, info["id"], info["od"], edit=True)


# ---------------- скидки рядом ----------------

@router.callback_query(F.data == "menu:deals")
async def cb_deals(cb: CallbackQuery):
    await cb.answer()
    rows = [[btn(c.capitalize(), f"deal:{new_pick(c, c, True)}")] for c in CATEGORIES]
    pairs = [rows[i] + rows[i + 1] for i in range(0, len(rows) - 1, 2)]
    if len(rows) % 2 == 1:
        pairs.append([rows[-1][0]])
    pairs.append([btn("✏️ Свой запрос", "menu:search")])
    pairs.append([btn("◀️ Меню", "menu:main")])
    await safe_edit(cb.message, "🔥 <b>Что ищем со скидкой?</b>", kb(pairs))


@router.callback_query(F.data.startswith("deal:"))
async def cb_deal_pick(cb: CallbackQuery):
    info = PICK.get(cb.data.split(":", 1)[1])
    await cb.answer()
    if not info:
        await safe_edit(cb.message, "Устарело 🙏", kb([[btn("🔥 Скидки", "menu:deals")]]))
        return
    await handle_query(cb.message, info["name"], od=True)


# ---------------- геолокация: экран и сохранённые точки ----------------

@router.callback_query(F.data == "pl:list")
async def cb_places(cb: CallbackQuery, state: FSMContext | None = None):
    await cb.answer()
    if state is not None:
        await state.clear()
    u = get_user(cb.from_user.id)
    lines = ["📍 <b>Геолокация</b>\n",
             f"Сейчас активна: {loc_line(u)}",
             f"Координаты: {u['lat']:.5f}, {u['lon']:.5f}\n"]
    rows: list[list[InlineKeyboardButton]] = []
    if u["places"]:
        lines.append("<b>Сохранённые места</b> (нажмите, чтобы включить):")
        for i, p in enumerate(u["places"][:10]):
            mark = "✅ " if p["name"] == u.get("place") else ""
            rows.append([btn(f"{mark}{short(p['name'], 22)}", f"pl:sel:{i}"),
                         btn("🗑", f"pl:del:{i}")])
        lines.append("")
    else:
        lines.append("Сохранённых мест пока нет — добавьте первое 👇\n")
    rows.append([btn("➕ Добавить место", "pl:add")])
    rows.append([btn("◀️ Настройки", "set:main"), btn("🏠 Меню", "menu:main")])
    await safe_edit(cb.message, "\n".join(lines), kb(rows))


@router.callback_query(F.data == "pl:add")
async def cb_place_add(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.set_state(S.place_geo)
    await safe_edit(
        cb.message,
        "➕ <b>Новое место</b>\n\n"
        "Пришлите точку одним из способов:\n"
        "• нажмите <b>«📍 Отправить геолокацию»</b> на клавиатуре под полем ввода;\n"
        "• в Telegram: скрепка 📎 → «Геопозиция» (метку можно перетащить).\n\n"
        "После этого спрошу, как назвать место — например «Дом» или «Работа».",
        kb([[btn("✖️ Отмена", "pl:cancel")]]),
    )
    # на всякий случай показываем клавиатуру с кнопкой геолокации
    try:
        await cb.message.answer("👇 Кнопка геолокации здесь", reply_markup=reply_kb())
    except Exception:
        pass


@router.callback_query(F.data == "pl:cancel")
async def cb_place_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer("Отменено")
    u = get_user(cb.from_user.id)
    await safe_edit(cb.message, menu_text(u), menu_kb(u))


@router.message(StateFilter(S.place_geo), F.text)
async def on_place_geo_text(m: Message, state: FSMContext):
    await m.answer("📍 Жду геолокацию: нажмите «📍 Отправить геолокацию» на клавиатуре "
                   "или скрепка 📎 → «Геопозиция».",
                   reply_markup=kb([[btn("✖️ Отмена", "pl:cancel")]]))


@router.message(F.location)
async def on_location(m: Message, state: FSMContext):
    """Любая присланная точка → спрашиваем имя → сохраняем."""
    lat, lon = m.location.latitude, m.location.longitude
    await state.update_data(p_lat=lat, p_lon=lon)
    await state.set_state(S.place_name)
    await m.answer(
        f"👌 Точка получена: {lat:.5f}, {lon:.5f}\n\n"
        "Как её назвать? Напишите имя, например: <b>Дом</b>, <b>Работа</b>, <b>Дача</b>.",
        reply_markup=kb([[btn("🆗 Без имени", "pl:noname")]]),
    )


@router.callback_query(StateFilter(S.place_name), F.data == "pl:noname")
async def cb_place_noname(cb: CallbackQuery, state: FSMContext):
    await _finish_place(cb.from_user.id, "Моя точка", state, cb.message, edit=True)


@router.message(StateFilter(S.place_name), F.text)
async def on_place_name(m: Message, state: FSMContext):
    await _finish_place(m.from_user.id, (m.text or "").strip(), state, m)


async def _finish_place(uid: int, name: str, state: FSMContext, msg: Message, edit: bool = False):
    data = await state.get_data()
    lat, lon = data.get("p_lat"), data.get("p_lon")
    await state.clear()
    u = get_user(uid)
    if lat is None:
        await msg.answer("😔 Точка не получена — начнём заново.",
                         reply_markup=kb([[btn("📍 Геолокация", "pl:list")]]))
        return
    wait = await msg.answer("💾 Сохраняю…")
    final_name = await save_place(u, name or "Моя точка", lat, lon)
    try:
        await wait.delete()
    except Exception:
        pass
    text = (f"✅ Место <b>«{esc(final_name)}»</b> сохранено и включено.\n"
            f"{loc_line(u)} · радиус {u['radius']:g} км")
    if edit:
        await safe_edit(msg, text, kb([[btn("📍 Геолокация", "pl:list")], [btn("🏠 Меню", "menu:main")]]))
    else:
        await msg.answer(text, reply_markup=reply_kb())
        await msg.answer(menu_text(u), reply_markup=menu_kb(u))


@router.callback_query(F.data.startswith("pl:sel:"))
async def cb_place_sel(cb: CallbackQuery):
    u = get_user(cb.from_user.id)
    i = int(cb.data.split(":")[2])
    if i < len(u["places"]):
        activate_place(u, u["places"][i]["name"])
        save_users()
        await cb.answer(f"Включено: {u['places'][i]['name']}")
    else:
        await cb.answer("Устарело 🙏")
    await cb_places(cb)  # перерисуем экран


@router.callback_query(F.data.startswith("pl:del:"))
async def cb_place_del(cb: CallbackQuery):
    u = get_user(cb.from_user.id)
    i = int(cb.data.split(":")[2])
    if i < len(u["places"]):
        removed = u["places"].pop(i)
        if u.get("place") == removed["name"]:
            u["place"] = None
            if u["places"]:
                activate_place(u, u["places"][0]["name"])
            else:
                u.update(city=DEFAULT_CITY[0], lat=DEFAULT_CITY[1], lon=DEFAULT_CITY[2])
        save_users()
        await cb.answer(f"Удалено: {removed['name']}")
    else:
        await cb.answer("Устарело 🙏")
    await cb_places(cb)


# ---------------- настройки ----------------

@router.callback_query(F.data == "set:main")
async def cb_settings(cb: CallbackQuery):
    await cb.answer()
    u = get_user(cb.from_user.id)
    txt = (f"⚙️ <b>Настройки</b>\n\n"
           f"{loc_line(u)}\n"
           f"📍 {u['lat']:.4f}, {u['lon']:.4f}\n"
           f"📏 Радиус: <b>{u['radius']:g} км</b>\n"
           f"↕️ Сортировка: <b>{SORTS[u['sort']]}</b>\n"
           f"🔥 Только скидки: <b>{'да' if u['only_discount'] else 'нет'}</b>\n"
           f"🔔 Автопроверка избранного: <b>{'вкл' if u['watch'] else 'выкл'}</b>")
    rows = [
        [btn("📍 Геолокация", "pl:list")],
        [btn("🏙 Город", "set:city"), btn("📏 Радиус", "set:radius")],
        [btn(f"↕️ Сортировка: {SORTS[u['sort']]}", "set:sort")],
        [btn(f"🔥 Только скидки: {'✅' if u['only_discount'] else '⬜️'}", "set:od")],
        [btn(f"🔔 Уведомления: {'✅' if u['watch'] else '⬜️'}", "set:watch")],
        [btn("◀️ Меню", "menu:main")],
    ]
    await safe_edit(cb.message, txt, kb(rows))


@router.callback_query(F.data == "set:od")
async def cb_od(cb: CallbackQuery):
    u = get_user(cb.from_user.id)
    u["only_discount"] = not u["only_discount"]
    save_users()
    await cb.answer("Только скидки: " + ("вкл" if u["only_discount"] else "выкл"))
    await cb_settings(cb)


@router.callback_query(F.data == "set:watch")
async def cb_watch(cb: CallbackQuery):
    u = get_user(cb.from_user.id)
    u["watch"] = not u["watch"]
    save_users()
    await cb.answer("Уведомления: " + ("вкл" if u["watch"] else "выкл"))
    await cb_settings(cb)


@router.callback_query(F.data == "set:sort")
async def cb_sort_setting(cb: CallbackQuery):
    u = get_user(cb.from_user.id)
    order = list(SORTS)
    u["sort"] = order[(order.index(u["sort"]) + 1) % len(order)]
    save_users()
    await cb.answer("Сортировка: " + SORTS[u["sort"]])
    await cb_settings(cb)


@router.callback_query(F.data == "set:radius")
async def cb_radius(cb: CallbackQuery):
    await cb.answer()
    u = get_user(cb.from_user.id)
    row = [btn(f"{'✅ ' if abs(u['radius'] - r) < 0.01 else ''}{r} км", f"rad:{r}") for r in RADII]
    await safe_edit(cb.message, f"📏 Радиус поиска (сейчас {u['radius']:g} км):",
                    kb([row[:3], row[3:], [btn("◀️ Настройки", "set:main")]]))


@router.callback_query(F.data.startswith("rad:"))
async def cb_rad_set(cb: CallbackQuery):
    u = get_user(cb.from_user.id)
    u["radius"] = float(cb.data.split(":")[1])
    save_users()
    await cb.answer(f"Радиус: {u['radius']:g} км")
    await cb_settings(cb)


@router.callback_query(F.data == "set:city")
async def cb_city(cb: CallbackQuery):
    await cb.answer()
    rows = [[btn(c, f"city:{new_pick(c, c, False)}")] for c in POPULAR_CITIES[:6]]
    pairs = [rows[i] + rows[i + 1] for i in range(0, len(rows) - 1, 2)]
    pairs.append([btn("✏️ Ввести свой город", "city:manual")])
    pairs.append([btn("📍 Отправить геолокацию", "pl:add")])
    pairs.append([btn("◀️ Настройки", "set:main")])
    await safe_edit(cb.message, "🏙 Выберите город\n(или пришлите свою точку — 📍):", kb(pairs))


@router.callback_query(F.data == "city:manual")
async def cb_city_manual(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.set_state(S.city)
    await safe_edit(cb.message, "✏️ Напишите название города:", kb([[btn("✖️ Отмена", "set:city")]]))


@router.message(StateFilter(S.city), F.text)
async def on_city_text(m: Message, state: FSMContext):
    name = (m.text or "").strip()
    await state.clear()
    msg = await m.answer(f"🔎 Ищу «{esc(name)}»…")
    async with aiohttp.ClientSession() as s:
        geo = await geocode_city(s, name)
    if not geo:
        await safe_edit(msg, "😔 Не нашёл такой город.", kb([[btn("🏙 Выбрать город", "set:city")]]))
        return
    lat, lon, found = geo
    u = get_user(m.from_user.id)
    u.update(city=found, lat=lat, lon=lon, place=None)
    save_users()
    await safe_edit(msg, f"✅ Город: <b>{esc(found)}</b>", kb([[btn("◀️ Меню", "menu:main")]]))


@router.callback_query(F.data.startswith("city:"))
async def cb_city_pick(cb: CallbackQuery):
    info = PICK.get(cb.data.split(":", 1)[1])
    await cb.answer()
    if not info:
        await safe_edit(cb.message, "Устарело 🙏", kb([[btn("🏙 Город", "set:city")]]))
        return
    async with aiohttp.ClientSession() as s:
        geo = await geocode_city(s, info["name"])
    if not geo:
        await safe_edit(cb.message, "😔 Не удалось найти город.", kb([[btn("🏙 Город", "set:city")]]))
        return
    lat, lon, found = geo
    u = get_user(cb.from_user.id)
    u.update(city=found, lat=lat, lon=lon, place=None)
    save_users()
    await cb_settings(cb)


# ---------------- действия с результатом ----------------

@router.callback_query(F.data.startswith("sort:"))
async def cb_sort_res(cb: CallbackQuery):
    q = Q.get(cb.data.split(":", 1)[1])
    u = get_user(cb.from_user.id)
    order = list(SORTS)
    u["sort"] = order[(order.index(u["sort"]) + 1) % len(order)]
    save_users()
    await cb.answer("Сортировка: " + SORTS[u["sort"]])
    if q and "res" in q:
        text, markup, _ = render_result(u, q["term"], q["stores_n"], q["res"], q["od"], page=0)
        await safe_edit(cb.message, text, markup)
    else:
        await cb_again(cb)


@router.callback_query(F.data.startswith("again:"))
async def cb_again(cb: CallbackQuery):
    q = Q.get(cb.data.split(":", 1)[1])
    await cb.answer("Обновляю…")
    if not q:
        await safe_edit(cb.message, "Устарело 🙏", kb([[btn("◀️ Меню", "menu:main")]]))
        return
    await run_availability(cb.message, cb.from_user.id, q["term"], q["od"], edit=True)


# ИСПРАВЛЕНО: карта — рисуем PNG со ВСЕМИ магазинами (нумерованные пины + ваша точка)
@router.callback_query(F.data.startswith("map:"))
async def cb_map(cb: CallbackQuery):
    q = Q.get(cb.data.split(":", 1)[1])
    u = get_user(cb.from_user.id)
    await cb.answer()
    if not q or "res" not in q:
        await cb.message.answer("😔 Данные устарели, повторите поиск.")
        return
    stores = [s for s, _ in q["res"]]
    if not stores:
        await cb.message.answer("😔 Нет магазинов для показа.")
        return
    await send_stores_map(cb.message, stores, u)


@router.callback_query(F.data.startswith("all:"))
async def cb_all_stores(cb: CallbackQuery):
    parts = cb.data.split(":")
    qk, page = parts[1], int(parts[2])
    q = Q.get(qk)
    await cb.answer()
    if not q or "res" not in q:
        await safe_edit(cb.message, "Устарело 🙏", kb([[btn("◀️ Меню", "menu:main")]]))
        return
    u = get_user(cb.from_user.id)
    text, markup, _ = render_result(u, q["term"], q["stores_n"], q["res"], q["od"], page=page)
    await safe_edit(cb.message, text, markup)


# ---------------- избранное ----------------

@router.callback_query(F.data.startswith("fav:add:"))
async def cb_fav_add(cb: CallbackQuery):
    q = Q.get(cb.data.split(":", 1)[1])
    u = get_user(cb.from_user.id)
    if not q or not q.get("pid"):
        await cb.answer("Устарело", show_alert=True)
        return
    pid, name = q["pid"], q.get("name", pid)
    if in_fav(u, pid):
        u["fav"] = [x for x in u["fav"] if x["id"] != pid]
        await cb.answer("Убрано из избранного")
    else:
        u["fav"].append({"id": pid, "name": name})
        await cb.answer("⭐ Добавлено в избранное")
    save_users()
    if "res" in q:
        text, markup, _ = render_result(u, q["term"], q["stores_n"], q["res"], q["od"], page=0)
        await safe_edit(cb.message, text, markup)


@router.callback_query(F.data == "fav:list")
async def cb_fav_list(cb: CallbackQuery):
    await cb.answer()
    u = get_user(cb.from_user.id)
    if not u["fav"]:
        await safe_edit(cb.message, "⭐ Избранное пусто.\nНайдите товар и нажмите «⭐ В избранное».",
                        kb([[btn("🔎 Найти товар", "menu:search")], [btn("◀️ Меню", "menu:main")]]))
        return
    rows = []
    for x in u["fav"][:15]:
        k = new_pick(x["id"], x["name"], False)
        rows.append([btn(f"🔎 {short(x['name'], 34)}", f"pick:{k}"), btn("🗑", f"fav:del:{k}")])
    rows.append([btn("🔎 Проверить всё", "fav:check")])
    rows.append([btn("◀️ Меню", "menu:main")])
    await safe_edit(cb.message, f"⭐ <b>Избранное</b> ({len(u['fav'])})", kb(rows))


@router.callback_query(F.data.startswith("fav:del:"))
async def cb_fav_del(cb: CallbackQuery):
    info = PICK.get(cb.data.split(":", 1)[2])
    u = get_user(cb.from_user.id)
    if info:
        u["fav"] = [x for x in u["fav"] if x["id"] != info["id"]]
        save_users()
    await cb.answer("Удалено")
    await cb_fav_list(cb)


@router.callback_query(F.data == "fav:check")
async def cb_fav_check(cb: CallbackQuery):
    await cb.answer("Проверяю…")
    u = get_user(cb.from_user.id)
    await safe_edit(cb.message, "⏳ Проверяю избранное…")
    lines = ["⭐ <b>Избранное рядом</b>\n"]
    async with MagnitAPI() as api:
        stores = await api.stores_near(u["lat"], u["lon"], u["radius"])
        for x in u["fav"][:10]:
            try:
                res = await api.availability(x["id"], stores)
            except MagnitError:
                res = []
            if res:
                sort_results(res, u["sort"])
                s, p = res[0]
                lines.append(f"✅ <b>{esc(short(x['name'], 45))}</b>\n"
                             f"    {fmt_price(p)} · {esc(s.address)} · {s.distance_km:.1f} км")
            else:
                lines.append(f"❌ <b>{esc(short(x['name'], 45))}</b> — нет рядом")
    await safe_edit(cb.message, "\n".join(lines),
                    kb([[btn("⭐ К избранному", "fav:list")], [btn("◀️ Меню", "menu:main")]]))


# ---------------- список покупок ----------------

@router.callback_query(F.data.startswith("list:add:"))
async def cb_list_add(cb: CallbackQuery):
    q = Q.get(cb.data.split(":", 1)[1])
    u = get_user(cb.from_user.id)
    if not q or not q.get("pid"):
        await cb.answer("Устарело", show_alert=True)
        return
    pid, name = q["pid"], q.get("name", pid)
    if in_list(u, pid):
        u["list"] = [x for x in u["list"] if x["id"] != pid]
        await cb.answer("Убрано из списка")
    else:
        u["list"].append({"id": pid, "name": name})
        await cb.answer("🛒 Добавлено в список")
    save_users()
    if "res" in q:
        text, markup, _ = render_result(u, q["term"], q["stores_n"], q["res"], q["od"], page=0)
        await safe_edit(cb.message, text, markup)


@router.callback_query(F.data == "list:view")
async def cb_list_view(cb: CallbackQuery):
    await cb.answer()
    u = get_user(cb.from_user.id)
    rows = []
    for x in u["list"][:15]:
        k = new_pick(x["id"], x["name"], False)
        rows.append([btn(f"🛒 {short(x['name'], 34)}", f"pick:{k}"), btn("🗑", f"list:del:{k}")])
    rows.append([btn("➕ Добавить товар", "list:new")])
    if u["list"]:
        rows.append([btn("🔎 Проверить всё", "list:check"), btn("🧹 Очистить", "list:clear")])
    rows.append([btn("◀️ Меню", "menu:main")])
    txt = f"🛒 <b>Список покупок</b> ({len(u['list'])})" if u["list"] else "🛒 Список пуст. Добавьте товары."
    await safe_edit(cb.message, txt, kb(rows))


@router.callback_query(F.data == "list:new")
async def cb_list_new(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.set_state(S.list_add)
    await safe_edit(cb.message, "➕ Напишите название товара для списка:",
                    kb([[btn("✖️ Отмена", "list:view")]]))


@router.message(StateFilter(S.list_add), F.text)
async def on_list_add(m: Message, state: FSMContext):
    term = parse_query(m.text or "")
    await state.clear()
    u = get_user(m.from_user.id)
    if not term:
        return
    msg = await m.answer("🔎 Ищу товар…")
    try:
        async with MagnitAPI() as api:
            stores = await api.stores_near(u["lat"], u["lon"], u["radius"])
            prods = await api.search_products(term, store_code=stores[0].code if stores else "992301", limit=1)
    except MagnitError:
        prods = []
    if not prods:
        await safe_edit(msg, "😔 Не нашёл такой товар.", kb([[btn("🛒 К списку", "list:view")]]))
        return
    p = prods[0]
    if not in_list(u, p.id):
        u["list"].append({"id": p.id, "name": p.name})
        save_users()
    await safe_edit(msg, f"✅ Добавлено: <b>{esc(p.name)}</b>",
                    kb([[btn("➕ Ещё", "list:new")], [btn("🛒 К списку", "list:view")]]))


@router.callback_query(F.data.startswith("list:del:"))
async def cb_list_del(cb: CallbackQuery):
    info = PICK.get(cb.data.split(":", 1)[2])
    u = get_user(cb.from_user.id)
    if info:
        u["list"] = [x for x in u["list"] if x["id"] != info["id"]]
        save_users()
    await cb.answer("Удалено")
    await cb_list_view(cb)


@router.callback_query(F.data == "list:clear")
async def cb_list_clear(cb: CallbackQuery):
    u = get_user(cb.from_user.id)
    u["list"] = []
    save_users()
    await cb.answer("Список очищен")
    await cb_list_view(cb)


@router.callback_query(F.data == "list:check")
async def cb_list_check(cb: CallbackQuery):
    await cb.answer("Проверяю…")
    u = get_user(cb.from_user.id)
    await safe_edit(cb.message, "⏳ Проверяю список по магазинам рядом…")
    async with MagnitAPI() as api:
        stores = await api.stores_near(u["lat"], u["lon"], u["radius"])
        found: dict[str, dict] = {}
        for x in u["list"][:12]:
            try:
                res = await api.availability(x["id"], stores)
            except MagnitError:
                continue
            for s, p in res:
                d = found.setdefault(s.code, {"store": s, "items": [], "sum": 0.0})
                if any(i["id"] == x["id"] for i in d["items"]):
                    continue
                d["items"].append({"id": x["id"], "name": p.name, "price": p.price})
                d["sum"] += p.price
    if not found:
        await safe_edit(cb.message, "😔 Ничего из списка не найдено рядом.",
                        kb([[btn("⚙️ Радиус", "set:radius")], [btn("◀️ Меню", "menu:main")]]))
        return
    best = sorted(found.values(), key=lambda d: (-len(d["items"]), d["sum"]))[:5]
    total = len(u["list"])
    lines = [f"🛒 <b>Список покупок</b> · {total} поз. · проверено {len(stores)} магазинов\n"]
    for i, d in enumerate(best, 1):
        s = d["store"]
        lines.append(f"<b>{i}. {esc(s.type_name)}</b> — {esc(s.address)} · {s.distance_km:.1f} км")
        lines.append(f"    Собрано <b>{len(d['items'])}/{total}</b> на <b>{d['sum']:.2f} ₽</b>")
        miss = [x["name"] for x in u["list"] if x["id"] not in {i2["id"] for i2 in d["items"]}]
        if miss:
            lines.append("    Нет: " + esc(", ".join(short(m, 22) for m in miss[:4])))
        lines.append("")
    lines.append("")
    await safe_edit(cb.message, "\n".join(lines),
                    kb([[btn("🔄 Обновить", "list:check")], [btn("🛒 К списку", "list:view")],
                        [btn("◀️ Меню", "menu:main")]]))


# ---------------- свободный текст = поиск ----------------

@router.message(F.text)
async def on_text(m: Message, state: FSMContext):
    await state.clear()
    term = parse_query(m.text or "")
    if term:
        await handle_query(m, term)


# ---------------- фоновая проверка избранного ----------------

async def watch_loop(bot: Bot):
    while True:
        await asyncio.sleep(WATCH_INTERVAL_MIN * 60)
        for uid, u in list(users.items()):
            if not u.get("watch") or not u.get("fav"):
                continue
            try:
                async with MagnitAPI() as api:
                    stores = await api.stores_near(u["lat"], u["lon"], u["radius"])
                    if not stores:
                        continue
                    msgs = []
                    for x in u["fav"][:8]:
                        res = await api.availability(x["id"], stores)
                        if not res:
                            continue
                        res.sort(key=lambda sp: sp[1].price)
                        s, p = res[0]
                        prev = u.get("seen", {}).get(x["id"])
                        if prev and (p.price < prev["price"] or p.discount > prev["disc"]):
                            msgs.append(f"🔻 <b>{esc(short(p.name, 45))}</b>\n"
                                        f"    {fmt_price(p)} · {esc(s.address)} · {s.distance_km:.1f} км")
                        u.setdefault("seen", {})[x["id"]] = {"price": p.price, "disc": p.discount}
                    if msgs:
                        await bot.send_message(int(uid), "🔔 <b>Избранное подешевело!</b>\n\n" + "\n".join(msgs),
                                               reply_markup=kb([[btn("⭐ Избранное", "fav:list")]]))
                save_users()
                await asyncio.sleep(2)
            except Exception as e:
                log.warning("watch %s: %s", uid, e)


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
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("Health server on :%s", port)
    return runner


async def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN не задан!")
    if not HAS_STATICMAP:
        log.warning("staticmap не установлен — карта будет ссылками. pip install staticmap")
    load_users()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    await run_health_server()
    asyncio.create_task(watch_loop(bot))
    await bot.delete_webhook(drop_pending_updates=True)
    log.info("Bot starting (long polling)…")
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("Stopped")
