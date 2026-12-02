"""The prospects' demo workspace (the "showroom"): "Paris Running", a made-up Shopify running store
whose console is full - catalog, four placements, 90 days of recommendations, clicks, carts and
orders, a trained model -
for anyone given the demo sign-in to look around. The workspace is read-only (clients.read_only,
app.py's read_only_workspace_middleware): nobody can change it.

Not the same account as demo@likyly.com (scripts/demo_traffic.py), which the Claude and ChatGPT
directory reviewers sign in with and write to.

The traffic is generated hour by hour, deterministically (each hour's random generator is seeded
with the hour), and written straight into the tables the console reads - the same rows the API
writes for a real shop. The refresh fills in every hour of the last 90 days still missing, and
writes the last few hours again up to now (every row has an id, so nothing is written twice): the
dashboard always ends now, and each placement's health sees calls minutes old. It runs at setup and
then every 10 minutes from the API process (start_hourly_refresh). Older demo rows are deleted, so
the demo stays light.

    # creates (or repairs) the account and its workspace; the password is read from the environment
    docker exec -e DEMO_SHOWROOM_PASSWORD='...' -e PYTHONPATH=/srv/application/utils:/srv/application/api \
        recsys-api python /srv/application/api/demo_showroom.py setup --email demo-shop@likyly.com
    # fills in the missing hours now (the API also does it every hour)
    docker exec -e PYTHONPATH=/srv/application/utils:/srv/application/api recsys-api \
        python /srv/application/api/demo_showroom.py refresh
"""
from __future__ import annotations

import logging
import math
import os
import random
import sys
import threading
import time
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

CATALOG = "running"
CATALOG_LABEL = "Chaussures de running"
DISPLAY_NAME = "Paris Running"
# The made-up Shopify store the workspace is tied to, as the LIKYLY app for Shopify ties a real one.
SHOPIFY_SHOP = "paris-running.myshopify.com"
PIXEL_KEY_NAME = "Pixel Shopify"  # the key the console's purchase-tracking panel puts in the pixel
RECENT_HOURS = 6  # written again on every refresh, up to now
CURRENCY = "EUR"
HISTORY_DAYS = 90
KEEP_DAYS = 100  # demo rows older than this are deleted
IMAGE_BASE = "https://www.likyly.com/demo-data/running"
_LOCK_KEY = 7_270_150_090  # one refresh at a time, across processes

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
# The same store's second catalog, sent by the same Shopify app: sport shorts. Browsed and bought on
# their own (no recommendation block yet), enough for its model to train.
SHORTS_CATALOG = "shorts"
SHORTS_LABEL = "Shorts de sport"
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

_PRODUCT = {p[0]: p for p in PRODUCTS}
_BY_CATEGORY: dict[str, list[str]] = {}
for _p in PRODUCTS:
    _BY_CATEGORY.setdefault(_p[2], []).append(_p[0])

# slug, name, context, strategy, limit, share of the traffic, CTR per item shown, carts per click,
# orders per cart.
PLACEMENTS = [
    ("pdp-vous-aimerez-aussi", "Vous aimerez aussi (fiche produit)", "product_page", "auto", 4, 0.42, 0.046, 0.30, 0.52),
    ("panier-complementaire", "Complétez votre panier", "cart", "also_bought", 4, 0.20, 0.052, 0.38, 0.60),
    ("accueil-pour-vous", "Recommandé pour vous (accueil)", "homepage", "personalized", 8, 0.26, 0.021, 0.22, 0.42),
    ("apres-achat", "Après l'achat (e-mail et compte)", "account", "collaborative", 4, 0.12, 0.031, 0.26, 0.46),
]

# Relative traffic per hour of the day (Paris time is UTC+1 in winter: close enough for a demo).
_HOURLY = [0.15, 0.08, 0.05, 0.04, 0.05, 0.1, 0.25, 0.5, 0.75, 0.85, 0.9, 1.0,
           1.15, 1.1, 0.9, 0.85, 0.9, 1.0, 1.2, 1.4, 1.45, 1.25, 0.8, 0.4]
# Sized so the orders stay well within the Pro plan's monthly cap (60 % or so, 80 % at most).
_BASE_SERVED_PER_DAY = 190
_USERS = 650
# The strategy that "produced" each placement's items, as the recommendations table records it.
_STRATEGY_USED = {
    "pdp-vous-aimerez-aussi": "content", "panier-complementaire": "also_bought",
    "accueil-pour-vous": "collaborative", "apres-achat": "collaborative",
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


def _recommended(rng: random.Random, placement: str, anchor: Optional[str], taste: str, limit: int) -> list[str]:
    """Plausible items for a placement: the anchor's category first on a product page, the
    visitor's favourite category at home, other categories next to what is in the cart."""
    exclude = {anchor} if anchor else set()
    if placement == "panier-complementaire" and anchor:
        own = _PRODUCT[anchor][2]
        others = [i for c, items in _BY_CATEGORY.items() if c != own for i in items]
        first = _pick(rng, others, limit - 1, exclude)
        return first + _pick(rng, _BY_CATEGORY[own], limit - len(first), exclude | set(first))
    category = _PRODUCT[anchor][2] if anchor else taste
    first = _pick(rng, _BY_CATEGORY[category], min(limit, 3 if anchor else limit // 2 + 1), exclude)
    every = [p[0] for p in PRODUCTS]
    return first + _pick(rng, every, limit - len(first), exclude | set(first))


def _day_factor(day_index: int, weekday: int) -> float:
    """Growth since _TREND_ORIGIN, busier weekends, a little noise."""
    growth = 0.6 + 0.8 * (1 - math.exp(-day_index / 200))
    weekend = 1.25 if weekday in (5, 6) else (0.92 if weekday == 0 else 1.0)
    return growth * weekend * (1 + 0.06 * math.sin(day_index * 1.7))


def generate_hour(hour_start: datetime, client_id: int = 0) -> tuple[list[dict], list[dict]]:
    """The recommendations and events of one hour (UTC): (recommendation rows, event rows with
    external ids). Deterministic: the same hour always gives the same rows. The workspace's id is
    part of the recommendation ids, which are unique across every workspace."""
    rng = random.Random(f"showroom-{hour_start.isoformat()}")
    day_index = (hour_start.date() - _TREND_ORIGIN.date()).days
    expected = _BASE_SERVED_PER_DAY * _day_factor(day_index, hour_start.weekday()) * _HOURLY[hour_start.hour] / sum(_HOURLY)
    served = max(0, round(rng.gauss(expected, math.sqrt(expected) + 0.5)))
    stamp = hour_start.strftime("%Y%m%d%H")
    recs: list[dict] = []
    events: list[dict] = []
    for n in range(served):
        slug, _name, _context, _strategy, limit, *_ = rng.choices(PLACEMENTS, weights=[p[5] for p in PLACEMENTS])[0]
        ctr, cart_rate, order_rate = next(p[6:] for p in PLACEMENTS if p[0] == slug)
        at = hour_start + timedelta(seconds=rng.randrange(3300))
        identified = slug == "apres-achat" or rng.random() < 0.38
        user, taste = rng.choice(USERS) if identified else (None, rng.choice(list(_BY_CATEGORY)))
        session = f"sess-{stamp}-{n:03d}"
        who = {"user_id": user, "session_id": session}
        anchor = rng.choice(PRODUCTS)[0] if slug in ("pdp-vous-aimerez-aussi", "panier-complementaire") else None
        if anchor and slug == "pdp-vous-aimerez-aussi":
            anchor = rng.choice(_BY_CATEGORY[taste]) if rng.random() < 0.6 else anchor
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
    return recs, events


def generate_shorts_hour(hour_start: datetime, client_id: int = 0) -> list[dict]:
    """The shorts catalog's events of one hour: visitors browsing and buying shorts (views, add to
    cart, purchases), the shoe buyers' tastes carrying over. Deterministic, like generate_hour."""
    rng = random.Random(f"showroom-shorts-{hour_start.isoformat()}")
    day_index = (hour_start.date() - _TREND_ORIGIN.date()).days
    expected = _BASE_SHORTS_VIEWS_PER_DAY * _day_factor(day_index, hour_start.weekday()) * _HOURLY[hour_start.hour] / sum(_HOURLY)
    visits = max(0, round(rng.gauss(expected, math.sqrt(expected) + 0.5)))
    stamp = hour_start.strftime("%Y%m%d%H")
    by_category: dict[str, list[str]] = {}
    for short in SHORTS:
        by_category.setdefault(short[2], []).append(short[0])
    events: list[dict] = []
    for n in range(visits):
        identified = rng.random() < 0.45
        user = rng.choice(USERS)[0] if identified else None
        who = {"user_id": user, "session_id": f"sess-{stamp}-short-{n:03d}"}
        category = rng.choice(list(by_category))
        at = hour_start + timedelta(seconds=rng.randrange(3300))
        for step, item in enumerate(_pick(rng, by_category[category], min(len(by_category[category]), rng.choice([1, 2, 3])), set())):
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


def _write_hour(client_id: int, recs: list[dict], events: list[dict], catalog: str = CATALOG) -> None:
    items = db.resolve_internal_ids(client_id, catalog, db.KIND_ITEM, [e["item_id"] for e in events], create=True)
    users = db.resolve_internal_ids(client_id, catalog, db.KIND_USER, [e["user_id"] for e in events if e.get("user_id")], create=True)
    rows = [{
        "client_id": client_id, "product_type": catalog, "event_type": e["type"], "work_id": items[e["item_id"]],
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
    """The read-only workspace holding the demo running catalog, if it exists."""
    with db.SessionLocal() as session:
        row = session.execute(text(
            "SELECT c.id FROM clients c WHERE c.read_only AND EXISTS ("
            " SELECT 1 FROM placements p WHERE p.client_id = c.id AND p.product_type = :catalog)"
            " ORDER BY c.id LIMIT 1"
        ), {"catalog": CATALOG}).first()
    return row[0] if row else None


def _hours_done(client_id: int, since: datetime) -> set[datetime]:
    with db.SessionLocal() as session:
        rows = session.execute(text(
            "SELECT DISTINCT date_trunc('hour', created_at) FROM recommendations"
            " WHERE client_id = :client_id AND created_at >= :since"
        ), {"client_id": client_id, "since": since}).all()
    return {row[0].astimezone(timezone.utc) for row in rows}


def _shorts_hours_done(client_id: int, since: datetime) -> set[datetime]:
    with db.SessionLocal() as session:
        rows = session.execute(text(
            "SELECT DISTINCT date_trunc('hour', occurred_at) FROM interactions"
            " WHERE client_id = :client_id AND product_type = :catalog AND occurred_at >= :since"
        ), {"client_id": client_id, "catalog": SHORTS_CATALOG, "since": since}).all()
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
            shorts_done = _shorts_hours_done(client_id, origin)
            written = 0
            hour = origin
            while hour <= last:
                if hour not in done or hour >= recent:
                    recs, events = generate_hour(hour, client_id)
                    recs = [r for r in recs if r["created_at"] <= now]
                    events = [e for e in events if e["at"] <= now]
                    if recs or events:
                        _write_hour(client_id, recs, events)
                        written += hour not in done
                if hour not in shorts_done or hour >= recent:
                    shorts = [e for e in generate_shorts_hour(hour, client_id) if e["at"] <= now]
                    if shorts:
                        _write_hour(client_id, [], shorts, catalog=SHORTS_CATALOG)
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
    """One automatic training a day per catalog, as a busy shop gets - the model page shows a
    living history. True when at least one catalog was trained."""
    now = now or datetime.now(timezone.utc)
    trained = False
    for catalog in (CATALOG, SHORTS_CATALOG):
        latest = db.get_latest_model_version(client_id, catalog)
        trained_at = (latest or {}).get("trained_at")
        if trained_at and now - trained_at < timedelta(hours=23):
            continue
        from modelData import train_and_maybe_promote_model
        # The first training searches its settings (a few minutes); the daily ones reuse the live
        # version's, which takes seconds.
        active = db.get_active_model_version(client_id, catalog)
        settings = {key: active[key] for key in ("factors", "regularization", "iterations")} if active else {}
        try:
            train_and_maybe_promote_model(catalog, client_id=client_id, triggered_by=db.AUTO, **settings)
            trained = True
        except Exception:
            logger.exception("demo showroom: training %s failed", catalog)
    return trained


def seed_catalog(client_id: int) -> None:
    import ingestion
    from schemas import ItemImportEntry
    entries = [
        ItemImportEntry(item_id=pid, title=title, description=description, properties={
            "category": category, "brand": brand, "price": price, "currency": CURRENCY,
            "image": f"{IMAGE_BASE}/{pid}.jpg", "url": f"https://{SHOPIFY_SHOP}/products/{pid.lower()}",
        })
        for pid, title, category, brand, price, description in PRODUCTS
    ]
    ingestion.upsert_items_batch(client_id, CATALOG, entries)
    db.save_catalog(client_id, CATALOG, CATALOG_LABEL)
    shorts = [
        ItemImportEntry(item_id=pid, title=title, description=description, properties={
            "category": category, "brand": brand, "price": price, "currency": CURRENCY,
            "image": f"{SHORTS_IMAGE_BASE}/{pid}.svg", "url": f"https://{SHOPIFY_SHOP}/products/{pid.lower()}",
        })
        for pid, title, category, brand, price, description in SHORTS
    ]
    ingestion.upsert_items_batch(client_id, SHORTS_CATALOG, shorts)
    db.save_catalog(client_id, SHORTS_CATALOG, SHORTS_LABEL)


# The order the console lists the placements in (newest first): the product page, the home page,
# the cart, after the purchase.
_DISPLAY_ORDER = ["pdp-vous-aimerez-aussi", "accueil-pour-vous", "panier-complementaire", "apres-achat"]
PINNED_ON_PRODUCT_PAGES = ["RUN-015", "RUN-003"]  # the new carbon racer, the best-selling trainer


def seed_placements(client_id: int) -> None:
    import placement_service
    from schemas import PlacementCreate
    for slug, name, context, strategy, limit, *_ in PLACEMENTS:
        if db.get_placement(client_id, slug) is not None:
            continue
        signals = {"required": ["current_item_id"], "optional": ["session_id", "user_id"]} if context == "product_page" else (
            {"required": ["cart_item_ids"], "optional": ["session_id", "user_id"]} if context == "cart" else
            {"required": [], "optional": ["session_id", "user_id"]})
        placement_service.create_placement(client_id, PlacementCreate.model_validate({
            "slug": slug, "name": name, "context_type": context, "product_type": CATALOG, "limit": limit,
            "strategy": strategy, "signals": signals, "business_rules": {"exclude_current_item": context == "product_page"},
        }))
    # The product page block puts two products forward, so the console shows what that looks like.
    from schemas import PlacementUpdate
    pdp = db.get_placement(client_id, "pdp-vous-aimerez-aussi")
    rules = (pdp or {}).get("business_rules") or {}
    if pdp is not None and not rules.get("pinned_item_ids"):
        placement_service.update_placement(client_id, "pdp-vous-aimerez-aussi", PlacementUpdate.model_validate(
            {"business_rules": {**rules, "pinned_item_ids": PINNED_ON_PRODUCT_PAGES}}
        ))
    base = datetime(2026, 9, 1, tzinfo=timezone.utc)
    with db.SessionLocal() as session:
        for rank, slug in enumerate(_DISPLAY_ORDER):
            session.execute(text("UPDATE placements SET created_at = :at WHERE client_id = :c AND slug = :slug"),
                            {"at": base - timedelta(minutes=rank), "c": client_id, "slug": slug})
        session.commit()


def seed_shopify(client_id: int) -> None:
    """Tied to its made-up Shopify store, with the public key of the store's purchase pixel - what
    the LIKYLY app for Shopify and the console's purchase-tracking panel set up on a real one."""
    db.link_platform_shop(client_id, "shopify", SHOPIFY_SHOP)
    if not any(k["name"] == PIXEL_KEY_NAME and not k.get("revoked_at") for k in db.list_site_public_keys(client_id)):
        db.create_site_public_key(client_id, PIXEL_KEY_NAME)


def backdate_workspace(client_id: int) -> None:
    """The workspace and its keys date from the start of the made-up history, as a shop's would:
    a key "issued" after the last call of a quiet placement made its health say the site no longer
    showed the block."""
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
    """Everything but the account: plan, name, catalog, placements, history, model."""
    db.set_client_plan(client_id, db.PLAN_PRO)
    db.set_client_display_name(client_id, DISPLAY_NAME)
    db.set_client_read_only(client_id, True)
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
                retrain_if_due(client_id)
        except Exception:  # never let the thread die: the next run tries again
            logger.exception("demo showroom refresh failed")
        time.sleep(_EVERY_SECONDS)


def start_hourly_refresh() -> Optional[threading.Thread]:
    if os.environ.get("LIKYLY_DEMO_SHOWROOM", "on").lower() == "off":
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
