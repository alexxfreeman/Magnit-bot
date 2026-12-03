"""
Клиент внутреннего API сайта magnit.ru (webgate).

Используются публичные (без авторизации) методы, которые вызывает сам сайт:
  - POST /webgate/v2/goods/search          — поиск товаров в конкретном магазине
  - POST /webgate/v2/goods/multisearch     — поиск товара сразу в нескольких магазинах
  - POST /webgate/v1/stores-facade/search/detail — поиск магазинов по гео-рамке/запросу

ВНИМАНИЕ: API неофициальный, может измениться. Используйте умеренно.
"""
from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field
from typing import Any

import aiohttp

BASE = "https://magnit.ru/webgate"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Content-Type": "application/json",
    "Accept": "application/json",
    "X-Device-Platform": "Web",
    "X-Client-Name": "magnit",
    "X-App-Version": "2026.11.27-18.23",
    "Origin": "https://magnit.ru",
    "Referer": "https://magnit.ru/",
}

# Магазин по умолчанию (используется как «витрина» для поиска кандидатов)
FALLBACK_STORE = "992301"

# Форматы продуктовых магазинов Магнит
GROCERY_TYPES_V2 = ["MM", "GM", "ME", "MC", "MM_MINI", "MA"]
STORE_TYPE_NAMES = {
    "MM": "Магнит", "GM": "Магнит Семейный", "ME": "Магнит Экстра",
    "MC": "Моя цена", "MM_MINI": "Магнит Мини", "MA": "Магнит Аптека",
    "STORE_TYPE_MM": "Магнит", "STORE_TYPE_GM": "Магнит Семейный",
    "STORE_TYPE_ME": "Магнит Экстра", "STORE_TYPE_MC": "Моя цена",
    "STORE_TYPE_MM_MINI": "Магнит Мини",
}

BATCH_SIZE = 25       # магазинов в одном multisearch-запросе
MAX_STORES = 100      # максимум магазинов для проверки наличия


class MagnitError(Exception):
    pass


@dataclass
class Store:
    code: str
    store_type: str          # STORE_TYPE_MM и т.п.
    type_v2: str             # MM / GM / ME ...
    address: str
    lat: float
    lon: float
    distance_km: float = 0.0

    @property
    def type_name(self) -> str:
        return STORE_TYPE_NAMES.get(self.type_v2, self.type_v2)


@dataclass
class Product:
    id: str
    name: str
    price: float             # текущая цена, руб
    old_price: float | None  # цена до скидки, руб
    discount: int            # % скидки
    promo_end: str | None
    quantity: int | None
    image: str | None
    store_code: str = ""
    url: str = ""
    badges: list[str] = field(default_factory=list)

    @property
    def has_discount(self) -> bool:
        return self.discount > 0 or (self.old_price is not None and self.old_price > self.price)


def _parse_item(it: dict[str, Any]) -> Product:
    promo = it.get("promotion") or {}
    price = (it.get("price") or 0) / 100
    old = promo.get("oldPrice")
    old_price = old / 100 if old else None
    disc = promo.get("discountPercent") or 0
    if not disc and old_price and old_price > price:
        disc = round((1 - price / old_price) * 100)
    gallery = it.get("gallery") or []
    image = next((g.get("url") for g in gallery if g.get("type") == "IMAGE"), None)
    badges = [b.get("text", "") for b in (it.get("badges") or []) if b.get("text")]
    seo = it.get("seoCode") or ""
    pid = str(it.get("id") or it.get("productId") or "")
    return Product(
        id=pid,
        name=it.get("name") or "",
        price=price,
        old_price=old_price,
        discount=disc,
        promo_end=promo.get("endDate"),
        quantity=it.get("quantity"),
        image=image,
        store_code=str(it.get("storeCode") or ""),
        url=f"https://magnit.ru/product/{pid}-{seo}" if pid else "",
        badges=badges,
    )


def haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


class MagnitAPI:
    def __init__(self, session: aiohttp.ClientSession | None = None):
        self._session = session
        self._own_session = session is None

    async def __aenter__(self):
        if self._session is None:
            self._session = aiohttp.ClientSession(
                headers=HEADERS, timeout=aiohttp.ClientTimeout(total=30)
            )
        return self

    async def __aexit__(self, *exc):
        if self._own_session and self._session:
            await self._session.close()

    async def _post(self, path: str, body: dict) -> dict:
        assert self._session is not None
        async with self._session.post(BASE + path, json=body) as resp:
            if resp.status != 200:
                text = (await resp.text())[:200]
                raise MagnitError(f"HTTP {resp.status}: {text}")
            return await resp.json(content_type=None)

    # ---------- магазины ----------

    async def stores_near(self, lat: float, lon: float, radius_km: float) -> list[Store]:
        """Магазины в радиусе (км) от точки, отсортированы по расстоянию."""
        dlat = radius_km / 111.0
        dlon = radius_km / (111.0 * max(math.cos(math.radians(lat)), 0.01))
        body = {
            "filters": {
                "geo": {
                    "typeName": "box",
                    "leftTopPoint": {"latitude": lat + dlat, "longitude": lon - dlon},
                    "rightBottomPoint": {"latitude": lat - dlat, "longitude": lon + dlon},
                },
                "storeTypeListV2": GROCERY_TYPES_V2,
            },
            "pagination": {"offset": 0, "size": MAX_STORES},
            "sorting": {"sortBy": "SORT_BY_GEO", "sortType": "SORT_TYPE_ASC"},
        }
        data = await self._post("/v1/stores-facade/search/detail", body)
        stores: list[Store] = []
        for s in data.get("data") or []:
            c = s.get("coordinates") or {}
            ext = s.get("externalId") or {}
            if not ext.get("storeCode") or not c:
                continue
            slat, slon = c.get("latitude", 0), c.get("longitude", 0)
            dist = haversine(lat, lon, slat, slon)
            if dist > radius_km:
                continue
            stores.append(Store(
                code=str(ext["storeCode"]),
                store_type=s.get("storeType") or "STORE_TYPE_MM",
                type_v2=s.get("storeTypeV2") or "MM",
                address=s.get("address") or "",
                lat=slat, lon=slon, distance_km=dist,
            ))
        stores.sort(key=lambda s: s.distance_km)
        return stores

    # ---------- товары ----------

    async def search_products(self, term: str, store_code: str = FALLBACK_STORE,
                              limit: int = 6, only_discount: bool = False) -> list[Product]:
        """Поиск товаров по названию/артикулу в магазине-витрине."""
        body = {
            "term": term,
            "storeCode": store_code,
            "storeType": "1",
            "catalogType": "1",
            "includeAdultGoods": True,
            "pagination": {"limit": limit, "offset": 0},
            "sort": {"type": "discount" if only_discount else "popularity", "order": "desc"},
        }
        data = await self._post("/v2/goods/search", body)
        products = [_parse_item(it) for it in data.get("items") or []]
        if only_discount:
            products = [p for p in products if p.has_discount]
        return products

    async def availability(self, term: str, stores: list[Store],
                           only_discount: bool = False) -> list[tuple[Store, Product]]:
        """Наличие товара (по названию или артикулу) в списке магазинов."""
        results: list[tuple[Store, Product]] = []
        by_code = {s.code: s for s in stores}
        batches = [stores[i:i + BATCH_SIZE] for i in range(0, len(stores), BATCH_SIZE)]

        async def run_batch(batch: list[Store]):
            body = {
                "term": term,
                "limit": 1,
                "deliveryType": "DELIVERY_TYPE_OFFLINE",
                "stores": [
                    {"storeType": s.store_type,
                     "storeExternalIDs": [{"owner": "OWNER_MAGNIT", "storeCode": s.code}]}
                    for s in batch
                ],
            }
            data = await self._post("/v2/goods/multisearch", body)
            out = []
            for st in data.get("stores") or []:
                code = str((st.get("storeExternalID") or {}).get("storeCode") or "")
                store = by_code.get(code)
                if not store:
                    continue
                for it in st.get("items") or []:
                    p = _parse_item(it)
                    if term.isdigit() and p.id != term:
                        continue
                    if p.quantity is not None and p.quantity <= 0:
                        continue
                    if only_discount and not p.has_discount:
                        continue
                    out.append((store, p))
            return out

        for batch_result in await asyncio.gather(*(run_batch(b) for b in batches),
                                                 return_exceptions=True):
            if isinstance(batch_result, Exception):
                continue  # один сбойный батч не рушит весь поиск
            results.extend(batch_result)

        # сначала со скидкой (по убыванию %), затем по цене
        results.sort(key=lambda sp: (-sp[1].discount, sp[1].price, sp[0].distance_km))
        return results


# ---------- геокодинг ----------

async def geocode_city(session: aiohttp.ClientSession, city: str) -> tuple[float, float, str] | None:
    """Геокодинг города через Nominatim (OpenStreetMap) или fallback на известный список."""
    
    # Fallback список с координатами популярных городов
    KNOWN_CITIES = {
        "москва": (55.7558, 37.6173, "Москва"),
        "санкт-петербург": (59.9343, 30.3351, "Санкт-Петербург"),
        "спб": (59.9343, 30.3351, "Санкт-Петербург"),
        "петербург": (59.9343, 30.3351, "Санкт-Петербург"),
        "казань": (55.7887, 49.1221, "Казань"),
        "екатеринбург": (56.8389, 60.6057, "Екатеринбург"),
        "новосибирск": (55.0084, 82.9357, "Новосибирск"),
        "краснодар": (45.0355, 38.9753, "Краснодар"),
        "нижний новгород": (56.2965, 43.9361, "Нижний Новгород"),
        "ростов-на-дону": (47.2357, 39.7015, "Ростов-на-Дону"),
        "ярославль": (57.6264, 39.8934, "Ярославль"),
        "самара": (53.2001, 50.15, "Самара"),
        "уфа": (54.7388, 55.9721, "Уфа"),
        "красноярск": (56.0153, 92.8932, "Красноярск"),
        "пермь": (58.0105, 56.2502, "Пермь"),
        "воронеж": (51.672, 39.1843, "Воронеж"),
        "волгоград": (48.708, 44.5133, "Волгоград"),
        "саратов": (51.5406, 46.0086, "Саратов"),
        "тюмень": (57.1553, 65.5339, "Тюмень"),
        "тольятти": (53.5303, 49.3461, "Тольятти"),
        "омск": (54.9885, 73.3242, "Омск"),
        "челябинск": (55.1644, 61.4368, "Челябинск"),
    }
    
    # Сначала проверяем в известном списке
    city_lower = city.lower().strip()
    if city_lower in KNOWN_CITIES:
        lat, lon, name = KNOWN_CITIES[city_lower]
        print(f"[geocode_city] Найдён в списке: {name} ({lat}, {lon})")
        return lat, lon, name
    
    # Если не нашли - пробуем Nominatim
    url = "https://nominatim.openstreetmap.org/search"
    params = {"q": city, "format": "json", "limit": 1, "countrycodes": "ru",
              "accept-language": "ru"}
    try:
        print(f"[geocode_city] Запрос к Nominatim: {city}")
        async with session.get(url, params=params,
                               headers={"User-Agent": "MagnitDiscountBot/1.0 (Telegram bot)"},
                               timeout=aiohttp.ClientTimeout(total=60)) as resp:
            print(f"[geocode_city] HTTP статус: {resp.status}")
            if resp.status != 200:
                print(f"[geocode_city] Ошибка HTTP {resp.status}")
                return None
            data = await resp.json(content_type=None)
            if not data:
                print(f"[geocode_city] Пустой ответ от Nominatim")
                return None
            d = data[0]
            name = d.get("name") or city
            lat, lon = float(d["lat"]), float(d["lon"])
            print(f"[geocode_city] Nominatim вернул: {name} ({lat}, {lon})")
            return lat, lon, name
    except Exception as e:
        print(f"[geocode_city] Исключение: {type(e).__name__}: {e}")
        return None
