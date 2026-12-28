"""The prospects' demo workspace (the "showroom"): "Paris Running", a Shopify running store whose
console is full - catalog, the LIKYLY app's five blocks, 90 days of recommendations, clicks, carts
and orders, a trained model - for anyone given the demo sign-in to look around. The workspace is
read-only (clients.read_only, app.py's read_only_workspace_middleware): nobody can change it.

The store is real: paris-running.myshopify.com, a Shopify development store holding the products
below (filled by scripts/demo_showroom_shopify.py), with the LIKYLY app for Shopify installed and
connected to this workspace. The app sends the catalog (item id = the Shopify product id, catalog
named after the shop) and creates its blocks, as for any shop; this module finds each product's
Shopify id by its handle and writes the made-up traffic on those ids and blocks. Without the store
(tests, a fresh database) it writes the same products itself, under their demo ids.

Not the same account as demo@likyly.com (scripts/demo_traffic.py), which the Claude and ChatGPT
directory reviewers sign in with and write to.

The traffic is generated hour by hour, deterministically (each hour's random generator is seeded
with the hour), and written straight into the tables the console reads - the same rows the API
writes for a real shop. The refresh fills in every hour of the last 90 days still missing, and
writes the last few hours again up to now (every row has an id, so nothing is written twice): the
dashboard always ends now, and each placement's health sees calls minutes old. It runs at setup and,
with LIKYLY_DEMO_SHOWROOM=on, every 10 minutes from the API process (start_hourly_refresh). Off
since 2026-12-07: the demo workspace starts from zero and shows the real visits to its store. Older demo rows are deleted, so
the demo stays light. Visits to the real store add their own rows, as on any shop.

    # creates (or repairs) the account and its workspace; the password is read from the environment
    docker exec -e DEMO_SHOWROOM_PASSWORD='...' -e PYTHONPATH=/srv/application/utils:/srv/application/api \
        recsys-api python /srv/application/api/demo_showroom.py setup --email demo-shop@likyly.com
    # fills in the missing hours now (the API also does it every 10 minutes)
    docker exec -e PYTHONPATH=/srv/application/utils:/srv/application/api recsys-api \
        python /srv/application/api/demo_showroom.py refresh
"""
from __future__ import annotations

import logging
import math
import os
import random
import re
import sys
import threading
import time
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

current_dir = os.path.dirname(os.path.abspath(__file__))
_utils_dir = os.path.abspath(os.path.join(current_dir, "../utils"))
if _utils_dir not in sys.path:
    sys.path.insert(0, _utils_dir)

from sqlalchemy import text  # noqa: E402
from sqlalchemy.dialects.postgresql import insert as pg_insert  # noqa: E402

import db  # noqa: E402

logger = logging.getLogger(__name__)

SHOPIFY_SHOP = "paris-running.myshopify.com"
# The catalog the LIKYLY app for Shopify names after the shop (catalogNameOf in likyly-shopify).
CATALOG = "paris-running"
CATALOG_LABEL = "Paris Running"
DISPLAY_NAME = "Paris Running"
PIXEL_KEY_NAME = "Pixel Shopify"  # the key the console's purchase-tracking panel puts in the pixel
RECENT_HOURS = 6  # written again on every refresh, up to now
CURRENCY = "EUR"
HISTORY_DAYS = 90
KEEP_DAYS = 100  # demo rows older than this are deleted
IMAGE_BASE = "https://www.likyly.com/demo-data/running"
_LOCK_KEY = 7_270_150_090  # one refresh at a time, across processes
_TRAIN_LOCK_KEY = 7_270_150_093
# What the showroom held before the real store: two made-up catalogs and four blocks of its own.
_OLD_CATALOGS = ("running", "shorts")
_OLD_PLACEMENTS = ("pdp-vous-aimerez-aussi", "panier-complementaire", "accueil-pour-vous", "apres-achat")

# (id, title, category, brand, price, description). Made-up brands and models.
PRODUCTS: list[tuple[str, str, str, str, float, str]] = [
    ("RUN-001", "Aerolune Swift Elite 3", "Compétition", "Aerolune", 259.0, "Chaussure de course à plaque carbone, pensée pour battre son record sur marathon."),
    ("RUN-002", "Aerolune Cloudhaven", "Neutre", "Aerolune", 179.0, "Amorti maximal et semelle à bascule pour les sorties longues et les footings de récupération."),
    ("RUN-003", "Kestrow Pulse Light", "Neutre", "Kestrow", 189.0, "Chaussure polyvalente légère et dynamique, de l'entraînement quotidien aux séances de seuil."),
    ("RUN-004", "Kestrow Steadline", "Stabilité", "Kestrow", 138.9, "Soutien doux de la voûte plantaire pour les coureurs qui pronent, sans perdre en souplesse."),
    ("RUN-005", "Norvane Rebound 4", "Neutre", "Norvane", 139.0, "Mousse réactive et tige respirante : la chaussure d'entraînement qui fait tout bien."),
    ("RUN-006", "Norvane Softpath 26", "Neutre", "Norvane", 169.0, "Un classique très amorti, stable et confortable, pour enchaîner les kilomètres."),
    ("RUN-007", "Tidemere Daybreak 16", "Neutre", "Tidemere", 139.0, "Chaussure souple au drop moyen, idéale pour débuter ou reprendre la course."),
    ("RUN-008", "Tidemere Plush 21", "Neutre", "Tidemere", 163.9, "Amorti moelleux sur toute la longueur pour les longues distances sur route."),
    ("RUN-009", "Velarro Tempo Plate 4", "Compétition", "Velarro", 169.0, "Plaque en nylon et mousse légère pour les séances rapides et le 10 km."),
    ("RUN-010", "Velarro Featherline 14", "Neutre", "Velarro", 114.0, "Légère et accessible, pour courir vite sans se ruiner."),
    ("RUN-011", "Norvane Guideway 27", "Stabilité", "Norvane", 144.0, "Rails de guidage et amorti ferme pour les coureurs qui cherchent du maintien."),
    ("RUN-012", "Aerolune Maxhaven", "Neutre", "Aerolune", 179.0, "Le maximum d'amorti de la gamme Aerolune, pour protéger les jambes sur la distance."),
    ("RUN-013", "Tidemere Coastline 9", "Neutre", "Tidemere", 149.0, "Semelle à crampons légers pour passer de la route aux chemins sans changer de chaussure."),
    ("RUN-014", "Tidemere Anchor 7", "Stabilité", "Tidemere", 149.0, "Base large et talon renforcé, pour une foulée stable même fatigué."),
    ("RUN-015", "Aerolune Swift Ultra 3", "Compétition", "Aerolune", 285.0, "Plaque carbone et amorti épais pour aller au bout du marathon et au-delà."),
    ("RUN-016", "Aerolune Keel 25", "Stabilité", "Aerolune", 139.0, "Stabilité discrète et amorti équilibré pour l'entraînement de tous les jours."),
    ("RUN-017", "Kestrow Racer Pro 3", "Compétition", "Kestrow", 249.0, "Chaussure de compétition nerveuse, du 5 km au semi-marathon."),
    ("RUN-018", "Kestrow Glidepath 6", "Stabilité", "Kestrow", 129.0, "Maintien léger et transition fluide, à un prix accessible."),
    ("RUN-019", "Norvane Skystride Elite", "Compétition", "Norvane", 249.0, "Plaque carbone et mousse très légère pour les courses sur route."),
    ("RUN-020", "Norvane Balance 12", "Stabilité", "Norvane", 139.0, "Amorti équilibré et soutien médial pour les coureurs réguliers."),
]
# The store's sport shorts, in the same catalog (the app sends the whole shop): mostly browsed and
# bought on their own, put forward next to the shoes by "bought together" and the cart.
SHORTS_IMAGE_BASE = "https://www.likyly.com/demo-data/shorts"
SHORTS: list[tuple[str, str, str, str, float, str]] = [
    ("SHO-001", "Aerolune Split Short", "Compétition", "Aerolune", 55.0, "Short fendu ultra-léger pour les courses rapides et les séances sur piste."),
    ("SHO-002", "Aerolune Daily Short", "Entraînement", "Aerolune", 45.0, "Short d'entraînement polyvalent avec slip intégré et poche zippée."),
    ("SHO-003", "Kestrow Tempo Short", "Entraînement", "Kestrow", 40.0, "Tissu respirant et ceinture plate, pour les footings du quotidien."),
    ("SHO-004", "Kestrow Trail Short 2 en 1", "Trail", "Kestrow", 65.0, "Cuissard intégré et poches pour les gels, pensé pour les sorties nature."),
    ("SHO-005", "Norvane Breeze Short", "Entraînement", "Norvane", 35.0, "Léger et sans couture gênante, un basique qui sèche vite."),
    ("SHO-006", "Norvane Long Run Short", "Longue distance", "Norvane", 50.0, "Coupe plus longue et poches multiples pour emporter de quoi tenir sur la distance."),
    ("SHO-007", "Tidemere Cuissard Court", "Longue distance", "Tidemere", 45.0, "Cuissard compressif qui évite les frottements sur marathon."),
    ("SHO-008", "Tidemere Hybrid Short", "Trail", "Tidemere", 60.0, "Short ample sur cuissard, robuste pour les chemins."),
    ("SHO-009", "Velarro Race Short", "Compétition", "Velarro", 50.0, "Short de compétition minimaliste, coupe fendue et ceinture fine."),
    ("SHO-010", "Velarro Essential Short", "Entraînement", "Velarro", 30.0, "Le short simple et abordable pour courir toute l'année."),
    ("SHO-011", "Aerolune Trail Cargo Short", "Trail", "Aerolune", 70.0, "Poches cargo et tissu déperlant pour les longues sorties en montagne."),
    ("SHO-012", "Norvane Night Short", "Longue distance", "Norvane", 48.0, "Détails réfléchissants pour courir en sécurité tôt le matin ou le soir."),
]
_SHORT = {p[0]: p for p in SHORTS}
_BASE_SHORTS_VIEWS_PER_DAY = 70

_PRODUCT = {p[0]: p for p in PRODUCTS + SHORTS}
_BY_CATEGORY: dict[str, list[str]] = {}  # the shoes, by category: the visitors' tastes
for _p in PRODUCTS:
    _BY_CATEGORY.setdefault(_p[2], []).append(_p[0])
_SHORTS_BY_CATEGORY: dict[str, list[str]] = {}
for _p in SHORTS:
    _SHORTS_BY_CATEGORY.setdefault(_p[2], []).append(_p[0])
# The shorts a runner of each taste goes for first.
_SHORTS_FOR_TASTE = {
    "Compétition": ["Compétition", "Entraînement"],
    "Neutre": ["Entraînement", "Longue distance", "Trail"],
    "Stabilité": ["Entraînement", "Longue distance"],
}
_SHOES = [p[0] for p in PRODUCTS]
_SHORTS_IDS = [p[0] for p in SHORTS]


def handle_of(title: str) -> str:
    """The product's handle in the Shopify store: its title, lower case, dashes for the rest."""
    plain = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")


# The LIKYLY app for Shopify's blocks (likyly-shopify app/likyly/blocks.ts), as it creates them at
# connection: slug -> placement. Written here too for a workspace without the store (tests).
_PRODUCTS_ONLY = {"in_stock_only": True, "include_attributes": [{"attribute": "type", "values": ["product"]}]}
APP_BLOCKS: dict[str, dict] = {
    "shopify-product-similar": {
        "name": "You may also like (Shopify product page)", "context_type": "product_page", "strategy": "content",
        "fallback_strategy": "popular", "limit": 4, "signals": {"required": ["current_item_id"], "optional": []},
        "business_rules": {"exclude_current_item": True, "one_per_group": True, "closest_color": True}, "filters": _PRODUCTS_ONLY,
    },
    "shopify-bought-together": {
        "name": "Frequently bought together (Shopify product page)", "context_type": "product_page", "strategy": "also_bought",
        "fallback_strategy": "content", "limit": 2, "signals": {"required": ["current_item_id"], "optional": ["session_id", "user_id"]},
        "business_rules": {"exclude_current_item": True, "one_per_group": True}, "filters": _PRODUCTS_ONLY,
    },
    "shopify-for-you": {
        "name": "Recommended for you (Shopify)", "context_type": "product_page", "strategy": "personalized",
        "fallback_strategy": "popular", "limit": 4, "signals": {"required": [], "optional": ["current_item_id", "user_id", "session_id"]},
        "business_rules": {"exclude_current_item": True, "one_per_group": True, "closest_color": True}, "filters": _PRODUCTS_ONLY,
    },
    "shopify-trending": {
        "name": "Trending now (Shopify home and collections)", "context_type": "listing_page", "strategy": "popular",
        "limit": 4, "signals": {"required": [], "optional": ["session_id", "user_id"]},
        "business_rules": {"one_per_group": True}, "filters": _PRODUCTS_ONLY,
    },
    "shopify-cart-complete": {
        "name": "Complete your cart (Shopify cart page)", "context_type": "cart", "strategy": "auto",
        "fallback_strategy": "popular", "limit": 4, "signals": {"required": [], "optional": ["cart_item_ids", "session_id", "user_id"]},
        "business_rules": {"exclude_cart_items": True, "one_per_group": True}, "filters": _PRODUCTS_ONLY,
    },
}

# slug, share of the traffic, CTR per item shown, carts per click, orders per cart.
PLACEMENTS = [
    ("shopify-product-similar", 0.34, 0.046, 0.30, 0.52),
    ("shopify-bought-together", 0.14, 0.060, 0.40, 0.55),
    ("shopify-for-you", 0.16, 0.030, 0.25, 0.45),
    ("shopify-trending", 0.22, 0.028, 0.22, 0.42),
    ("shopify-cart-complete", 0.14, 0.050, 0.38, 0.60),
]
_ON_PRODUCT_PAGE = {"shopify-product-similar", "shopify-bought-together", "shopify-for-you"}

# Relative traffic per hour of the day (Paris time is UTC+1 in winter: close enough for a demo).
_HOURLY = [0.15, 0.08, 0.05, 0.04, 0.05, 0.1, 0.25, 0.5, 0.75, 0.85, 0.9, 1.0,
           1.15, 1.1, 0.9, 0.85, 0.9, 1.0, 1.2, 1.4, 1.45, 1.25, 0.8, 0.4]
# Sized so the orders stay well within the Pro plan's monthly cap (60 % or so, 80 % at most).
_BASE_SERVED_PER_DAY = 190
_USERS = 650
# The strategy that "produced" each placement's items, as the recommendations table records it.
_STRATEGY_USED = {
    "shopify-product-similar": "content", "shopify-bought-together": "also_bought",
    "shopify-for-you": "collaborative", "shopify-trending": "popular", "shopify-cart-complete": "also_bought",
}
# Traffic grows from this date on, fast at first, then more slowly (never jumps from one day to
# the next: an hour once written is never generated again).
_TREND_ORIGIN = datetime(2026, 9, 1, tzinfo=timezone.utc)


def _users() -> list[tuple[str, str]]:
    """(user id, favourite category) for each known customer - fixed, so the model has a story."""
    rng = random.Random("showroom-users")
    categories = list(_BY_CATEGORY)
    return [(f"client-{n:04d}", rng.choices(categories, weights=[0.25, 0.5, 0.25])[0]) for n in range(1, _USERS + 1)]


USERS = _users()


def _popularity(item_id: str) -> float:
    n = int(item_id[-3:])
    return 1.0 / (1 + 0.12 * ((n * 7) % 20))


def _pick(rng: random.Random, pool: list[str], k: int, exclude: set[str]) -> list[str]:
    candidates = [i for i in pool if i not in exclude]
    chosen: list[str] = []
    while candidates and len(chosen) < k:
        item = rng.choices(candidates, weights=[_popularity(i) for i in candidates])[0]
        chosen.append(item)
        candidates.remove(item)
    return chosen


def _shorts_for(taste: str) -> list[str]:
    return [i for c in _SHORTS_FOR_TASTE[taste] for i in _SHORTS_BY_CATEGORY[c]]


def _recommended(rng: random.Random, placement: str, anchor: Optional[str], taste: str, limit: int) -> list[str]:
    """Plausible items for a block: the anchor's own kind and category for "similar", the other
    kind (shorts with shoes, shoes with shorts) for "bought together" and the cart, the visitor's
    taste for "for you", the best sellers for "trending"."""
    exclude = {anchor} if anchor else set()
    is_short = anchor in _SHORT if anchor else False
    if placement == "shopify-product-similar" and anchor:
        own = _SHORTS_BY_CATEGORY if is_short else _BY_CATEGORY
        first = _pick(rng, own[_PRODUCT[anchor][2]], 3, exclude)
        return first + _pick(rng, _SHORTS_IDS if is_short else _SHOES, limit - len(first), exclude | set(first))
    if placement in ("shopify-bought-together", "shopify-cart-complete") and anchor:
        other = _SHOES if is_short else _shorts_for(_PRODUCT[anchor][2])
        first = _pick(rng, other, max(1, limit // 2), exclude)
        same = _SHORTS_IDS if is_short else _BY_CATEGORY[_PRODUCT[anchor][2]]
        return first + _pick(rng, same, limit - len(first), exclude | set(first))
    if placement == "shopify-trending":
        return _pick(rng, _SHOES + _SHORTS_IDS[:6], limit, exclude)
    first = _pick(rng, _BY_CATEGORY[taste], limit // 2 + 1, exclude)
    return first + _pick(rng, _shorts_for(taste) + _SHOES, limit - len(first), exclude | set(first))


def _day_factor(day_index: int, weekday: int) -> float:
    """Growth since _TREND_ORIGIN, busier weekends, a little noise."""
    growth = 0.6 + 0.8 * (1 - math.exp(-day_index / 200))
    weekend = 1.25 if weekday in (5, 6) else (0.92 if weekday == 0 else 1.0)
    return growth * weekend * (1 + 0.06 * math.sin(day_index * 1.7))


def generate_hour(hour_start: datetime, client_id: int = 0) -> tuple[list[dict], list[dict]]:
    """The recommendations and events of one hour (UTC), under the demo item ids (RUN-001...):
    (recommendation rows, event rows with external ids). Deterministic: the same hour always gives
    the same rows. The workspace's id is part of the recommendation ids, which are unique across
    every workspace."""
    rng = random.Random(f"showroom-{hour_start.isoformat()}")
    day_index = (hour_start.date() - _TREND_ORIGIN.date()).days
    expected = _BASE_SERVED_PER_DAY * _day_factor(day_index, hour_start.weekday()) * _HOURLY[hour_start.hour] / sum(_HOURLY)
    served = max(0, round(rng.gauss(expected, math.sqrt(expected) + 0.5)))
    stamp = hour_start.strftime("%Y%m%d%H")
    recs: list[dict] = []
    events: list[dict] = []
    for n in range(served):
        slug, _share, ctr, cart_rate, order_rate = rng.choices(PLACEMENTS, weights=[p[1] for p in PLACEMENTS])[0]
        limit = APP_BLOCKS[slug]["limit"]
        at = hour_start + timedelta(seconds=rng.randrange(3300))
        identified = rng.random() < (0.6 if slug == "shopify-for-you" else 0.38)
        user, taste = rng.choice(USERS) if identified else (None, rng.choice(list(_BY_CATEGORY)))
        session = f"sess-{stamp}-{n:03d}"
        who = {"user_id": user, "session_id": session}
        anchor = None
        if slug in _ON_PRODUCT_PAGE or slug == "shopify-cart-complete":
            # Mostly shoes, of the visitor's taste more often than not; a short now and then.
            anchor = rng.choice(_SHORTS_IDS) if rng.random() < 0.18 else (
                rng.choice(_BY_CATEGORY[taste]) if rng.random() < 0.6 else rng.choice(_SHOES))
        if slug in _ON_PRODUCT_PAGE:
            events.append({"type": db.VIEW, "item_id": anchor, "at": at - timedelta(seconds=5), **who})
        items = _recommended(rng, slug, anchor, taste, limit)
        rec_id = f"rec_demo{client_id}_{stamp}_{n:03d}"
        recs.append({
            "recommendation_id": rec_id, "product_type": CATALOG, "user_id": user, "session_id": session,
            "item_id": anchor, "placement": slug, "strategy": _STRATEGY_USED[slug],
            "origin": "auto", "item_ids": items, "created_at": at,
        })
        seen = items if rng.random() < 0.82 else items[: max(1, len(items) // 2)]
        attributed = {"recommendation_id": rec_id, "placement": slug}
        for item in seen:
            events.append({"type": db.IMPRESSION, "item_id": item, "at": at + timedelta(seconds=2), **who, **attributed})
        for position, item in enumerate(seen):
            # The first slots are clicked more, the visitor's favourite category too.
            boost = (1.5 - 0.15 * position) * (1.3 if _PRODUCT[item][2] == taste else 0.85)
            if rng.random() >= ctr * boost:
                continue
            clicked_at = at + timedelta(seconds=rng.randrange(8, 240))
            events.append({"type": db.CLICK, "item_id": item, "at": clicked_at, **who, **attributed})
            events.append({"type": db.VIEW, "item_id": item, "at": clicked_at + timedelta(seconds=1), **who, **attributed})
            if rng.random() >= cart_rate:
                continue
            carted_at = clicked_at + timedelta(seconds=rng.randrange(30, 600))
            events.append({"type": db.ADD_TO_CART, "item_id": item, "at": carted_at, **who, **attributed})
            if rng.random() >= order_rate:
                continue
            ordered_at = carted_at + timedelta(seconds=rng.randrange(60, 900))
            if ordered_at >= hour_start + timedelta(hours=1):
                ordered_at = hour_start + timedelta(minutes=59, seconds=59)
            order_id = f"PR-{stamp}-{n:03d}-{position}"
            events.append({
                "type": db.PURCHASE, "item_id": item, "at": ordered_at, **who, **attributed,
                "quantity": 2 if rng.random() < 0.04 else 1, "event_id": f"demo-{order_id}",
                "properties": {"price": _PRODUCT[item][4], "currency": CURRENCY, "order_id": order_id},
            })
    # Orders that did not come from a recommendation - every shop has them, and the order count
    # (what the plans are sized by) includes them.
    for n in range(rng.choices([0, 1, 2], weights=[0.82, 0.16, 0.02])[0] if _HOURLY[hour_start.hour] > 0.3 else 0):
        user, taste = rng.choice(USERS)
        item = rng.choice(_BY_CATEGORY[taste])
        order_id = f"PR-{stamp}-direct-{n}"
        events.append({
            "type": db.PURCHASE, "item_id": item, "at": hour_start + timedelta(seconds=rng.randrange(3600)),
            "user_id": user, "session_id": f"sess-{stamp}-direct-{n}", "event_id": f"demo-{order_id}",
            "properties": {"price": _PRODUCT[item][4], "currency": CURRENCY, "order_id": order_id},
        })
    # Every event gets an id, so the hours written again are never written twice.
    for index, event in enumerate(events):
        event.setdefault("event_id", f"demo{client_id}-{stamp}-{index:05d}")
    return recs, events + _shorts_browsing(hour_start, client_id)


def _shorts_browsing(hour_start: datetime, client_id: int) -> list[dict]:
    """Visitors browsing and buying shorts on their own (views, add to cart, purchases), the shoe
    buyers' tastes carrying over. Deterministic, like generate_hour (a generator of its own)."""
    rng = random.Random(f"showroom-shorts-{hour_start.isoformat()}")
    day_index = (hour_start.date() - _TREND_ORIGIN.date()).days
    expected = _BASE_SHORTS_VIEWS_PER_DAY * _day_factor(day_index, hour_start.weekday()) * _HOURLY[hour_start.hour] / sum(_HOURLY)
    visits = max(0, round(rng.gauss(expected, math.sqrt(expected) + 0.5)))
    stamp = hour_start.strftime("%Y%m%d%H")
    events: list[dict] = []
    for n in range(visits):
        identified = rng.random() < 0.45
        user = rng.choice(USERS)[0] if identified else None
        who = {"user_id": user, "session_id": f"sess-{stamp}-short-{n:03d}"}
        pool = _SHORTS_BY_CATEGORY[rng.choice(list(_SHORTS_BY_CATEGORY))]
        at = hour_start + timedelta(seconds=rng.randrange(3300))
        for step, item in enumerate(_pick(rng, pool, min(len(pool), rng.choice([1, 2, 3])), set())):
            seen_at = at + timedelta(seconds=40 * step)
            events.append({"type": db.VIEW, "item_id": item, "at": seen_at, **who})
            # About 50 orders a month: with the shoes, the store stays near 70 % of the Pro plan's cap.
            if rng.random() < 0.035:
                events.append({"type": db.ADD_TO_CART, "item_id": item, "at": seen_at + timedelta(seconds=20), **who})
                if rng.random() < 0.35:
                    order_id = f"PR-{stamp}-short-{n:03d}-{step}"
                    events.append({
                        "type": db.PURCHASE, "item_id": item, "at": seen_at + timedelta(seconds=200), **who,
                        "event_id": f"demo-{order_id}",
                        "properties": {"price": _SHORT[item][4], "currency": CURRENCY, "order_id": order_id},
                    })
    for index, event in enumerate(events):
        event.setdefault("event_id", f"demo{client_id}-short-{stamp}-{index:05d}")
    return events


def shop_item_ids(client_id: int) -> dict[str, str]:
    """Each demo product's item id in the workspace: the Shopify product id the app sent, found by
    the product's handle; the demo id itself when the store did not send it (no store)."""
    handles = {handle_of(p[1]): p[0] for p in PRODUCTS + SHORTS}
    with db.SessionLocal() as session:
        rows = session.execute(text(
            "SELECT m.external_id, p.properties->>'handle' FROM products p JOIN id_map m"
            " ON m.client_id = p.client_id AND m.product_type = p.product_type AND m.internal_id = p.work_id AND m.kind = :kind"
            " WHERE p.client_id = :c AND p.product_type = :catalog AND p.properties->>'handle' = ANY(:handles)"
        ), {"kind": db.KIND_ITEM, "c": client_id, "catalog": CATALOG, "handles": list(handles)}).all()
    found: dict[str, str] = {}
    for external, handle in rows:
        pid = handles[handle]
        if external != pid or pid not in found:  # the store's own id wins over a demo copy
            found[pid] = external
    return {pid: found.get(pid, pid) for pid in handles.values()}


def _write_hour(client_id: int, recs: list[dict], events: list[dict], ids: Optional[dict[str, str]] = None) -> None:
    ids = ids or {}
    shop = lambda item: ids.get(item, item) if item else item  # noqa: E731
    recs = [{**r, "item_id": shop(r["item_id"]), "item_ids": [shop(i) for i in r["item_ids"]]} for r in recs]
    events = [{**e, "item_id": shop(e["item_id"])} for e in events]
    items = db.resolve_internal_ids(client_id, CATALOG, db.KIND_ITEM, [e["item_id"] for e in events], create=True)
    users = db.resolve_internal_ids(client_id, CATALOG, db.KIND_USER, [e["user_id"] for e in events if e.get("user_id")], create=True)
    rows = [{
        "client_id": client_id, "product_type": CATALOG, "event_type": e["type"], "work_id": items[e["item_id"]],
        "user_id": users[e["user_id"]] if e.get("user_id") else None, "session_id": e.get("session_id"),
        "quantity": e.get("quantity", 1), "occurred_at": e["at"], "event_id": e.get("event_id"),
        "recommendation_id": e.get("recommendation_id"), "placement": e.get("placement"),
        "properties": e.get("properties"),
    } for e in events]
    with db.SessionLocal() as session:
        if recs:
            session.execute(
                pg_insert(db.RecommendationModel).values([{**r, "client_id": client_id} for r in recs])
                .on_conflict_do_nothing(index_elements=[db.RecommendationModel.recommendation_id])
            )
        session.commit()
    for start in range(0, len(rows), 2000):
        db.insert_interactions(rows[start:start + 2000])


def showroom_client_id() -> Optional[int]:
    """The read-only workspace holding the demo store's catalog, if it exists."""
    with db.SessionLocal() as session:
        row = session.execute(text(
            "SELECT c.id FROM clients c WHERE c.read_only AND EXISTS ("
            " SELECT 1 FROM placements p WHERE p.client_id = c.id AND p.product_type = :catalog)"
            " ORDER BY c.id LIMIT 1"
        ), {"catalog": CATALOG}).first()
    return row[0] if row else None


def _hours_done(client_id: int, since: datetime) -> set[datetime]:
    """The hours that already have demo traffic (visits to the real store do not count)."""
    with db.SessionLocal() as session:
        rows = session.execute(text(
            "SELECT date_trunc('hour', created_at) FROM recommendations"
            " WHERE client_id = :client_id AND created_at >= :since AND recommendation_id LIKE 'rec_demo%'"
            " UNION SELECT date_trunc('hour', occurred_at) FROM interactions"
            " WHERE client_id = :client_id AND occurred_at >= :since AND event_id LIKE 'demo%'"
        ), {"client_id": client_id, "since": since}).all()
    return {row[0].astimezone(timezone.utc) for row in rows}


def refresh(client_id: int, now: Optional[datetime] = None) -> Optional[int]:
    """Writes every hour of the last HISTORY_DAYS days that has no demo traffic yet, and the last
    RECENT_HOURS again, each up to `now` (rows already there are skipped: every recommendation and
    event has an id); deletes demo rows older than KEEP_DAYS. Returns how many hours had no traffic
    before, None when another refresh is under way (the model must not be trained on half a
    history). An hour that came out empty is generated again next time - it stays empty."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    last = now.replace(minute=0, second=0, microsecond=0)
    recent = last - timedelta(hours=RECENT_HOURS)
    origin = (last - timedelta(days=HISTORY_DAYS)).replace(hour=0)
    # A session-level lock, on a connection of its own held for the whole run.
    with db.engine.connect() as lock:
        if not lock.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": _LOCK_KEY}).scalar():
            return None
        try:
            done = _hours_done(client_id, origin)
            ids = shop_item_ids(client_id)
            written = 0
            hour = origin
            while hour <= last:
                if hour not in done or hour >= recent:
                    recs, events = generate_hour(hour, client_id)
                    recs = [r for r in recs if r["created_at"] <= now]
                    events = [e for e in events if e["at"] <= now]
                    if recs or events:
                        _write_hour(client_id, recs, events, ids)
                        written += hour not in done
                hour += timedelta(hours=1)
            cutoff = now - timedelta(days=KEEP_DAYS)
            with db.SessionLocal() as session:
                session.execute(text("DELETE FROM interactions WHERE client_id = :c AND occurred_at < :cutoff"), {"c": client_id, "cutoff": cutoff})
                session.execute(text("DELETE FROM recommendations WHERE client_id = :c AND created_at < :cutoff"), {"c": client_id, "cutoff": cutoff})
                session.commit()
            return written
        finally:
            lock.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": _LOCK_KEY})


def retrain_if_due(client_id: int, now: Optional[datetime] = None) -> bool:
    """One automatic training a day, as a busy shop gets - the model page shows a living history.
    True when the model was trained."""
    now = now or datetime.now(timezone.utc)
    latest = db.get_latest_model_version(client_id, CATALOG)
    trained_at = (latest or {}).get("trained_at")
    if trained_at and now - trained_at < timedelta(hours=23):
        return False
    from modelData import train_and_maybe_promote_model
    # The first training searches its settings (a few minutes); the daily ones reuse the live
    # version's, which takes seconds.
    active = db.get_active_model_version(client_id, CATALOG)
    settings = {key: active[key] for key in ("factors", "regularization", "iterations")} if active else {}
    try:
        train_and_maybe_promote_model(CATALOG, client_id=client_id, triggered_by=db.AUTO, **settings)
        return True
    except Exception:
        logger.exception("demo showroom: training %s failed", CATALOG)
        return False


def seed_catalog(client_id: int) -> None:
    """The store's products as the app sends them, under their demo ids, when the store sent none
    (no store: tests, a fresh database). Once the store is connected, the app's full sync has them
    all, under their Shopify ids, and removes these copies."""
    import ingestion
    from schemas import ItemImportEntry
    if any(pid != item_id for pid, item_id in shop_item_ids(client_id).items()):
        db.save_catalog(client_id, CATALOG, CATALOG_LABEL)
        return
    entries = [
        ItemImportEntry(item_id=pid, title=title, description=description, properties={
            "type": "product", "handle": handle_of(title), "url": f"https://{SHOPIFY_SHOP}/products/{handle_of(title)}",
            "category": category, "categories": [category], "vendor": brand, "tags": ["shorts" if pid in _SHORT else "chaussures", category],
            "price": price, "currency": CURRENCY, "in_stock": True, "group_id": handle_of(title),
            "image": f"{SHORTS_IMAGE_BASE if pid in _SHORT else IMAGE_BASE}/{pid}.jpg",
        })
        for pid, title, category, brand, price, description in PRODUCTS + SHORTS
    ]
    ingestion.upsert_items_batch(client_id, CATALOG, entries)
    db.save_catalog(client_id, CATALOG, CATALOG_LABEL)


# The order the console lists the blocks in (newest first): the home page's "Recommended for you"
# first - the block a prospect understands at once - then the app's order.
_DISPLAY_ORDER = ["shopify-for-you"] + [slug for slug in APP_BLOCKS if slug != "shopify-for-you"]


def seed_placements(client_id: int) -> None:
    """The app's blocks (created by the app at connection; created here when it is not
    connected), dated from the start of the store's history, in the app's order."""
    import placement_service
    from schemas import PlacementCreate
    for slug, block in APP_BLOCKS.items():
        if db.get_placement(client_id, slug) is None:
            placement_service.create_placement(client_id, PlacementCreate.model_validate({"slug": slug, "product_type": CATALOG, **block}))
    with db.SessionLocal() as session:
        for rank, slug in enumerate(_DISPLAY_ORDER):
            session.execute(text("UPDATE placements SET created_at = :at WHERE client_id = :c AND slug = :slug"),
                            {"at": _TREND_ORIGIN - timedelta(minutes=rank), "c": client_id, "slug": slug})
        session.commit()


def drop_made_up_store(client_id: int) -> None:
    """What the showroom held before the real store: its two catalogs (items, people, traffic,
    models) and its four blocks."""
    for slug in _OLD_PLACEMENTS:
        db.delete_placement(client_id, slug)
    for catalog in _OLD_CATALOGS:
        db.erase_catalog_data(client_id, catalog)
        db.forget_catalog(client_id, catalog)
        with db.SessionLocal() as session:
            session.execute(text("DELETE FROM model_versions WHERE client_id = :c AND product_type = :p"), {"c": client_id, "p": catalog})
            session.commit()


def seed_shopify(client_id: int) -> None:
    """Tied to its Shopify store (the app does it at connection), with the public key of the
    console's purchase-tracking panel."""
    db.link_platform_shop(client_id, "shopify", SHOPIFY_SHOP)
    if not any(k["name"] == PIXEL_KEY_NAME and not k.get("revoked_at") for k in db.list_site_public_keys(client_id)):
        db.create_site_public_key(client_id, PIXEL_KEY_NAME)


def backdate_workspace(client_id: int) -> None:
    """The workspace and its keys date from the start of the store's history, as a shop's would:
    a key "issued" after the last call of a quiet placement made its health say the site no longer
    showed the block. Run again after the app connects (it gets keys made for the shop)."""
    with db.SessionLocal() as session:
        session.execute(text(
            "UPDATE clients SET created_at = :at, public_key_rotated_at = :at, secret_key_rotated_at = :at WHERE id = :c"
        ), {"at": _TREND_ORIGIN, "c": client_id})
        session.execute(text("UPDATE public_keys SET created_at = :at WHERE client_id = :c"), {"at": _TREND_ORIGIN, "c": client_id})
        session.commit()


def reset_traffic(client_id: int) -> None:
    """Deletes every recommendation and event of the demo workspace (the model history stays)."""
    with db.SessionLocal() as session:
        session.execute(text("DELETE FROM interactions WHERE client_id = :c"), {"c": client_id})
        session.execute(text("DELETE FROM recommendations WHERE client_id = :c"), {"c": client_id})
        session.commit()


def prepare_workspace(client_id: int) -> None:
    """Everything but the account: plan, name, catalog, blocks, history, model."""
    db.set_client_plan(client_id, db.PLAN_PRO)
    db.set_client_display_name(client_id, DISPLAY_NAME)
    db.set_client_read_only(client_id, True)
    drop_made_up_store(client_id)
    seed_catalog(client_id)
    seed_placements(client_id)
    seed_shopify(client_id)
    backdate_workspace(client_id)
    if refresh(client_id) is not None:
        retrain_if_due(client_id)


# --- the account (Supabase Auth) -------------------------------------------------------------

def _supabase() -> tuple[str, dict]:
    url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    key = os.environ.get("SUPABASE_SECRET_KEY", "").strip()
    if not url or not key:
        sys.exit("SUPABASE_URL and SUPABASE_SECRET_KEY are needed to create the demo account")
    headers = {"apikey": key, "Content-Type": "application/json"}
    if key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {key}"
    return url, headers


def ensure_account(email: str, password: str) -> str:
    """Creates the sign-in (e-mail confirmed, no second factor) or puts it back as it should be:
    this password, no MFA factor. Returns its Supabase user id."""
    import httpx
    url, headers = _supabase()
    user_id = None
    page = 1
    while user_id is None:
        listing = httpx.get(f"{url}/auth/v1/admin/users", headers=headers, params={"page": page, "per_page": 200}, timeout=20)
        listing.raise_for_status()
        users = listing.json().get("users", [])
        user_id = next((u["id"] for u in users if (u.get("email") or "").lower() == email.lower()), None)
        if len(users) < 200:
            break
        page += 1
    attributes = {"password": password, "email_confirm": True,
                  "user_metadata": {"locale": "fr", "demo": True, "first_name": "Paris", "last_name": "Running"}}
    if user_id is None:
        created = httpx.post(f"{url}/auth/v1/admin/users", headers=headers, json={"email": email, **attributes}, timeout=20)
        created.raise_for_status()
        return created.json()["id"]
    httpx.put(f"{url}/auth/v1/admin/users/{user_id}", headers=headers, json=attributes, timeout=20).raise_for_status()
    factors = httpx.get(f"{url}/auth/v1/admin/users/{user_id}/factors", headers=headers, timeout=20)
    if factors.status_code == 200:
        for factor in factors.json() or []:
            httpx.delete(f"{url}/auth/v1/admin/users/{user_id}/factors/{factor['id']}", headers=headers, timeout=20)
    return user_id


def ensure_workspace(supabase_user_id: str, email: str) -> int:
    owned = db.list_clients_by_supabase_user_id(supabase_user_id)
    if owned:
        return owned[0]["id"]
    client_id, _secret, _public = db.create_client_for_supabase_user(
        name=f"li_{uuid.uuid4().hex[:16]}", supabase_user_id=supabase_user_id, email=email,
    )
    return client_id


# --- the hourly refresh, from the API process ------------------------------------------------

_FIRST_DELAY_SECONDS = 90
_EVERY_SECONDS = 600


def _hourly_loop() -> None:
    time.sleep(_FIRST_DELAY_SECONDS)
    while True:
        try:
            client_id = showroom_client_id()
            if client_id is not None and refresh(client_id) is not None:
                with db.one_process_at_a_time(_TRAIN_LOCK_KEY) as ours:
                    if ours:
                        retrain_if_due(client_id)
        except Exception:  # never let the thread die: the next run tries again
            logger.exception("demo showroom refresh failed")
        time.sleep(_EVERY_SECONDS)


def start_hourly_refresh() -> Optional[threading.Thread]:
    """Off unless LIKYLY_DEMO_SHOWROOM=on: since 2026-12-07 the demo workspace starts from zero
    and only counts real visits to its store (the made-up history weighed 77k rows)."""
    if os.environ.get("LIKYLY_DEMO_SHOWROOM", "off").lower() != "on":
        return None
    thread = threading.Thread(target=_hourly_loop, name="demo-showroom", daemon=True)
    thread.start()
    return thread


if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description="The prospects' read-only demo workspace.")
    sub = parser.add_subparsers(dest="command", required=True)
    setup = sub.add_parser("setup", help="create or repair the account, its workspace and its data")
    setup.add_argument("--email", required=True)
    setup.add_argument("--reset-traffic", action="store_true", help="delete the demo traffic and generate it again")
    sub.add_parser("refresh", help="fill in the missing hours of traffic")
    args = parser.parse_args()
    db.init_db()
    if args.command == "setup":
        password = os.environ.get("DEMO_SHOWROOM_PASSWORD", "")
        if len(password) < 8:
            sys.exit("Set DEMO_SHOWROOM_PASSWORD (8 characters or more)")
        user_id = ensure_account(args.email, password)
        client_id = ensure_workspace(user_id, args.email)
        if args.reset_traffic:
            reset_traffic(client_id)
        prepare_workspace(client_id)
        print({"supabase_user_id": user_id, "client_id": client_id})
    else:
        showroom = showroom_client_id()
        if showroom is None:
            sys.exit("No demo showroom workspace yet: run setup first")
        written = refresh(showroom)
        print({"client_id": showroom, "hours_written": written, "retrained": written is not None and retrain_if_due(showroom)})
