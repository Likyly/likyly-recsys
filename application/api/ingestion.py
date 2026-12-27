"""Business logic behind the public items / users / events endpoints.

The route handlers in app.py stay thin (auth, params, HTTP status); everything that decides
what an upsert or an event *means* lives here, so the legacy endpoints (/products,
/events/view, ...) and the new ones (/items, /events/{event_type}, /events/batch) share one
implementation instead of two that drift apart.

Public ids (any string) become the engine's dense integers through db.id_map - see
db.resolve_internal_ids.
"""
import json
import os
import sys
import time
from dataclasses import dataclass
from typing import Any, Optional

current_dir = os.path.dirname(os.path.abspath(__file__))
_utils_dir = os.path.abspath(os.path.join(current_dir, "../utils"))
if _utils_dir not in sys.path:
    sys.path.insert(0, _utils_dir)


from db import (  # noqa: E402
    ADD_TO_CART, DEFAULT_EVENT_TIER, DEFAULT_EVENT_TYPES, DEFAULT_ITEM_SORT, EVENT_TYPE_ALIASES, PURCHASE, VIEW, last_clicks_for, list_catalogs_for_client, utcnow, KIND_ITEM, KIND_USER, count_products_for_client,
    delete_product_profile, delete_user_data, fetch_products, fetch_user_rows,
    get_client_event_type_weights, get_client_limits, get_client_plan, get_plan_limits, get_platform_link, insert_interactions,
    list_catalog_names, catalogs_named_by_setup, plan_limit_message, product_exists, resolve_external_ids, resolve_internal_ids, upsert_client_event_type,
    upsert_product_profile, upsert_user, update_product_embedding, fetch_item_properties, write_waiting_events,
)
from ids import numeric_alias  # noqa: E402
import event_queue  # noqa: E402
import hot_cache  # noqa: E402
import rec_cache  # noqa: E402
import session_history  # noqa: E402
import shared_store  # noqa: E402
from schemas import Event, ItemUpsert, UserUpsert  # noqa: E402


class PlanLimitError(Exception):
    """The account's plan doesn't allow this write (its catalog cap), or the product guard
    (the same on every plan) is reached."""


# ---------------------------------------------------------------------------
# Items
# ---------------------------------------------------------------------------

_LEGACY_ITEM_FIELDS = (("genre_1", "category"), ("author", "author"), ("year", "year"), ("url", "url"), ("price", "price"))


def build_item_properties(payload: ItemUpsert) -> dict[str, Any]:
    """`properties` as stored: what the integrator sent, plus any deprecated top-level field
    folded in (genre_1 -> category) unless properties already says something for that key."""
    properties = dict(payload.properties)
    for legacy_name, property_name in _LEGACY_ITEM_FIELDS:
        value = getattr(payload, legacy_name)
        if value is not None and property_name not in properties:
            properties[property_name] = value
    return properties


def _first_present(properties: dict, *keys: str) -> Any:
    for key in keys:
        value = properties.get(key)
        if value not in (None, ""):
            return value
    return None


def derive_item_columns(properties: dict[str, Any]) -> dict[str, Any]:
    """The few structured columns the engine itself reads (genre_1 for diversification,
    author/year for the similarity text, url/price for display), derived from the free-form
    properties. A value of the wrong type (year: "n/a") is ignored rather than failing the
    upsert - `properties` keeps it verbatim either way."""
    def as_int(value):
        try:
            return None if isinstance(value, bool) or value is None else int(float(value))
        except (TypeError, ValueError):
            return None

    def as_float(value):
        try:
            return None if isinstance(value, bool) or value is None else float(value)
        except (TypeError, ValueError):
            return None

    def as_str(value):
        return None if value is None else str(value)

    return {
        "genre_1": as_str(_first_present(properties, "category", "genre", "genre_1")),
        "author": as_str(_first_present(properties, "author")),
        "year": as_int(_first_present(properties, "year")),
        "url": as_str(_first_present(properties, "url")),
        "price": as_float(_first_present(properties, "price")),
    }


def product_limit_message(client_id: int, plan: str, limit: int) -> str:
    """Why a new item is refused. The Shopify app shows this text to the merchant as it is, and an
    app can't send its merchants to an offer billed outside Shopify: no plan, no link there."""
    if get_platform_link(client_id, "shopify"):
        return f"LIKYLY recommends up to {limit:,} products of this store. To choose which ones, send a collection rather than the whole store."
    return plan_limit_message(plan, f"{limit:,} products max")


def _check_plan_limit(client_id: int, new_items: int) -> None:
    """Only brand-new items count against the plan's product limit - updating an existing one's
    profile must stay possible even once it is reached."""
    if new_items <= 0:
        return
    product_limit = get_client_limits(client_id)["product_limit"]
    if product_limit is not None and count_products_for_client(client_id) + new_items > product_limit:
        raise PlanLimitError(product_limit_message(client_id, get_client_plan(client_id), product_limit))


def _check_index_limit(client_id: int, product_type: str) -> None:
    """An index is a catalog namespace (product_type) holding items - it comes into being with its
    first item. Writing into an index the workspace already has is always fine; opening one more
    than the plan allows is refused, so the free plan's single index can't be sidestepped by
    pushing items straight into a differently named catalog instead of through a data source."""
    plan = get_client_plan(client_id)
    index_limit = get_plan_limits(plan)["index_limit"]
    if index_limit is None:
        return
    existing = set(list_catalog_names(client_id))
    if product_type not in existing and len(existing) >= index_limit:
        raise PlanLimitError(plan_limit_message(plan, f"{index_limit} catalog{'' if index_limit == 1 else 's'} max"))


def upsert_item(client_id: int, product_type: str, item_id: str, payload: ItemUpsert) -> bool:
    """Create or replace an item (PUT semantics: idempotent, the payload is the whole item).
    Returns True if it was created."""
    internal = resolve_internal_ids(client_id, product_type, KIND_ITEM, [item_id], create=True)[item_id]
    is_new = not product_exists(client_id, product_type, internal)
    if is_new:
        _check_index_limit(client_id, product_type)
        _check_plan_limit(client_id, 1)

    properties = build_item_properties(payload)
    columns = derive_item_columns(properties)
    created = upsert_product_profile(
        product_type=product_type, work_id=internal, title=payload.title,
        description=payload.description, client_id=client_id, properties=properties, **columns,
    )
    _store_embedding(client_id, product_type, internal, payload.title, payload.description, columns["genre_1"])
    rec_cache.bump_catalog(client_id, product_type)
    return created


def _embedding_text(title: str, description: Optional[str], genre_1: Optional[str]) -> str:
    return " ".join(filter(None, [title, description, genre_1]))


def _store_embedding(client_id: int, product_type: str, work_id: int, title: str, description: Optional[str], genre_1: Optional[str]) -> None:
    try:
        from modelData import compute_embedding
        update_product_embedding(client_id, product_type, work_id, compute_embedding(_embedding_text(title, description, genre_1)))
    except Exception as error:
        # The profile itself is already saved and content-based (TF-IDF) recs work fine
        # without an embedding - a failure here shouldn't fail the whole upsert.
        print(f"Embedding computation skipped (non-fatal): {error}")


@dataclass
class BatchOutcome:
    received: int
    succeeded: int
    errors: list[dict[str, Any]]


def upsert_items_batch(client_id: int, product_type: str, entries: list) -> BatchOutcome:
    """Each entry behaves like PUT /items/{item_id}; a plan-limit refusal is reported on that
    entry (later entries that are updates of existing items still go through)."""
    external_ids = [e.item_id for e in entries]
    mapping = resolve_internal_ids(client_id, product_type, KIND_ITEM, external_ids, create=True)

    errors: list[dict[str, Any]] = []
    to_embed: list[tuple[int, str, str, Optional[str], Optional[str]]] = []
    plan = get_client_plan(client_id)
    limits = get_client_limits(client_id)
    product_limit = limits["product_limit"]
    current_count = count_products_for_client(client_id) if product_limit is not None else 0
    index_limit = limits["index_limit"]
    known_indexes = set(list_catalog_names(client_id)) if index_limit is not None else set()

    succeeded = 0
    for index, entry in enumerate(entries):
        internal = mapping[entry.item_id]
        is_new = not product_exists(client_id, product_type, internal)
        if is_new and index_limit is not None and product_type not in known_indexes and len(known_indexes) >= index_limit:
            errors.append({"index": index, "id": entry.item_id, "message": plan_limit_message(plan, f"{index_limit} catalog{'' if index_limit == 1 else 's'} max")})
            continue
        if is_new and product_limit is not None and current_count >= product_limit:
            errors.append({"index": index, "id": entry.item_id, "message": product_limit_message(client_id, plan, product_limit)})
            continue
        properties = build_item_properties(entry)
        columns = derive_item_columns(properties)
        upsert_product_profile(
            product_type=product_type, work_id=internal, title=entry.title, description=entry.description,
            client_id=client_id, properties=properties, **columns,
        )
        if is_new:
            current_count += 1
            known_indexes.add(product_type)
        succeeded += 1
        to_embed.append((internal, entry.title, _embedding_text(entry.title, entry.description, columns["genre_1"]), entry.description, columns["genre_1"]))

    if to_embed:
        try:
            from modelData import compute_embeddings
            vectors = compute_embeddings([text for _, _, text, _, _ in to_embed])
            for (internal, *_), vector in zip(to_embed, vectors):
                update_product_embedding(client_id, product_type, internal, vector)
        except Exception as error:
            print(f"Embedding computation skipped (non-fatal): {error}")
    if succeeded:
        rec_cache.bump_catalog(client_id, product_type)
    return BatchOutcome(len(entries), succeeded, errors)


def delete_items(client_id: int, product_type: str, item_ids: list[str]) -> list[str]:
    """Returns the item_ids that did not exist. Only the catalog profile is removed - the
    interactions recorded for the item stay (they are still valid collaborative signal, and
    the item may come back)."""
    mapping = resolve_internal_ids(client_id, product_type, KIND_ITEM, item_ids)
    missing = []
    for item_id in item_ids:
        internal = mapping.get(item_id)
        if internal is None or not delete_product_profile(product_type=product_type, work_id=internal, client_id=client_id):
            missing.append(item_id)
    if len(missing) < len(item_ids):
        rec_cache.bump_catalog(client_id, product_type)
    return missing


def fetch_items(
    client_id: int, product_type: str, *, item_id: Optional[str] = None,
    limit: Optional[int] = None, offset: Optional[int] = None,
    search: Optional[str] = None, sort: str = DEFAULT_ITEM_SORT,
) -> list[dict[str, Any]]:
    """Catalog rows as dicts: item_id (external), the structured columns, and `properties` -
    stored, or synthesized from the columns for rows written before the column existed.
    An unknown item_id yields []. `search`/`sort` are ignored when `item_id` is given (a
    single-row lookup has nothing to search or sort)."""
    work_id = None
    if item_id is not None:
        work_id = resolve_internal_ids(client_id, product_type, KIND_ITEM, [item_id]).get(item_id)
        if work_id is None:
            return []

    df = fetch_products(
        product_type, work_id=work_id, count=limit, client_id=client_id, offset=offset,
        search=search if work_id is None else None, sort=sort,
    )
    if df.empty:
        return []
    records = json.loads(df.to_json(orient="records"))
    external = resolve_external_ids(client_id, product_type, KIND_ITEM, [r["work_id"] for r in records])
    stored = fetch_item_properties(client_id, product_type, [r["work_id"] for r in records])

    from recommender import item_properties_for
    items = []
    for record in records:
        ext = external.get(record["work_id"], str(record["work_id"]))
        year = record.get("year")
        items.append({
            "item_id": ext, "work_id": numeric_alias(ext), "title": record["title"],
            "description": record.get("description"), "genre_1": record.get("genre_1"),
            "author": record.get("author"), "year": int(year) if year is not None else None,
            "url": record.get("url"), "price": record.get("price"),
            "properties": item_properties_for(record, stored.get(record["work_id"])),
        })
    return items


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

_USER_LEGACY_TO_PROPERTY = {
    "user_gender": "gender", "user_age": "age", "user_zip": "zip",
    "user_firstname": "firstname", "user_lastname": "lastname",
}


def build_user_properties(payload: UserUpsert) -> dict[str, Any]:
    properties = dict(payload.properties)
    for legacy_name, property_name in _USER_LEGACY_TO_PROPERTY.items():
        value = getattr(payload, legacy_name)
        if value is not None and property_name not in properties:
            properties[property_name] = value
    return properties


def derive_user_columns(properties: dict[str, Any]) -> dict[str, Any]:
    """Legacy profile columns, derived from `properties` - only used for display (a
    similar-user's name) and by the Solara demo pages."""
    def as_int(value):
        try:
            return None if isinstance(value, bool) or value is None else int(float(value))
        except (TypeError, ValueError):
            return None

    def as_str(value):
        return None if value is None else str(value)

    return {
        "user_gender": as_str(_first_present(properties, "gender")),
        "user_age": as_int(_first_present(properties, "age")),
        "user_zip": as_int(_first_present(properties, "zip")),
        "user_firstname": as_str(_first_present(properties, "firstname", "first_name")),
        "user_lastname": as_str(_first_present(properties, "lastname", "last_name")),
    }


def upsert_user_profile(client_id: int, product_type: str, user_id: str, payload: UserUpsert) -> bool:
    """PUT semantics - the payload replaces the whole profile. True if newly created."""
    internal = resolve_internal_ids(client_id, product_type, KIND_USER, [user_id], create=True)[user_id]
    properties = build_user_properties(payload)
    return upsert_user(
        product_type=product_type, user_id=internal, client_id=client_id,
        properties=properties, **derive_user_columns(properties),
    )


def upsert_users_batch(client_id: int, product_type: str, entries: list) -> BatchOutcome:
    mapping = resolve_internal_ids(client_id, product_type, KIND_USER, [e.user_id for e in entries], create=True)
    errors: list[dict[str, Any]] = []
    succeeded = 0
    for index, entry in enumerate(entries):
        try:
            properties = build_user_properties(entry)
            upsert_user(
                product_type=product_type, user_id=mapping[entry.user_id], client_id=client_id,
                properties=properties, **derive_user_columns(properties),
            )
            succeeded += 1
        except Exception as error:
            errors.append({"index": index, "id": entry.user_id, "message": str(error)})
    return BatchOutcome(len(entries), succeeded, errors)


def _user_row_to_public(row: dict[str, Any], external_id: str) -> dict[str, Any]:
    properties = row["properties"]
    if properties is None:
        synthesized = {prop: row[legacy] for legacy, prop in _USER_LEGACY_TO_PROPERTY.items()}
        properties = {k: v for k, v in synthesized.items() if v is not None}
    first, last = row["user_firstname"], row["user_lastname"]
    return {
        "user_id": external_id, "properties": properties,
        "user_gender": row["user_gender"], "user_age": row["user_age"], "user_zip": row["user_zip"],
        "user_firstname": first, "user_lastname": last,
        "user_firstlastname": f"{first} {last}" if first and last else None,
    }


def fetch_users(
    client_id: int, product_type: str, *, user_id: Optional[str] = None,
    limit: Optional[int] = None, offset: Optional[int] = None,
) -> list[dict[str, Any]]:
    internal = None
    if user_id is not None:
        internal = resolve_internal_ids(client_id, product_type, KIND_USER, [user_id]).get(user_id)
        if internal is None:
            return []
    rows = fetch_user_rows(client_id, product_type, user_id=internal, limit=limit, offset=offset)
    external = resolve_external_ids(client_id, product_type, KIND_USER, [r["user_id"] for r in rows])
    return [_user_row_to_public(r, external.get(r["user_id"], str(r["user_id"]))) for r in rows]


def delete_user(client_id: int, product_type: str, user_id: str) -> bool:
    internal = resolve_internal_ids(client_id, product_type, KIND_USER, [user_id]).get(user_id)
    if internal is None:
        return False
    return delete_user_data(client_id, product_type, internal)


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

# --- What the public key may write ------------------------------------------------------------
# The public key is in every page of a site: anyone can read it and send events with it. It keeps
# doing what a site needs (views, clicks, add to cart, purchases), within bounds: no event type and
# no catalog it would be the first to create, small batches, and a ceiling on the purchases it can
# declare - per visitor and per workspace, per hour. Events sent with the secret key (the store's
# server) are never limited here.

BROWSER = "browser"
SERVER = "server"
BROWSER_BATCH_LIMIT = 100
BROWSER_PURCHASES_PER_VISITOR_HOUR = 50
BROWSER_PURCHASES_PER_WORKSPACE_HOUR = 2000


class BrowserEventError(Exception):
    """An event the public key may not send (422)."""


class BrowserRateLimitError(Exception):
    """The public key's purchase ceiling for this hour is reached (429)."""


class _HourlyCounter:
    """Counts over the last hour, in memory (one API process; a restart forgives the hour)."""

    def __init__(self):
        self.hits: dict[Any, list[float]] = {}

    def add(self, key: Any, n: int, limit: int) -> bool:
        now = time.monotonic()
        recent = [t for t in self.hits.get(key, []) if now - t < 3600]
        if len(recent) + n > limit:
            self.hits[key] = recent
            return False
        recent.extend([now] * n)
        self.hits[key] = recent
        if len(self.hits) > 50_000:
            self.hits = {k: v for k, v in self.hits.items() if v and now - v[-1] < 3600}
        return True

    def reset(self) -> None:
        self.hits.clear()


browser_purchases_by_visitor = _HourlyCounter()
browser_purchases_by_workspace = _HourlyCounter()
_OFFICIAL_EVENT_TYPES = {event_type for event_type, _, _ in DEFAULT_EVENT_TYPES}


def _check_browser_catalog(client_id: int, product_type: str) -> None:
    """The catalogs the workspace's owner made: holding items or events, created in the console,
    or named by a data source (before its first sync). Only a name nobody chose is refused - and
    the very first catalog of a brand-new workspace may come from the browser. A catalog found
    once is not looked for again for a minute: this is asked for every event."""
    kept = ("catalog-open", client_id, product_type)
    if hot_cache.peek(kept):
        return
    catalogs = set(list_catalogs_for_client(client_id)) | set(list_catalog_names(client_id))
    if catalogs and product_type not in catalogs:
        catalogs |= catalogs_named_by_setup(client_id)
    if product_type in catalogs:
        hot_cache.get_or_load(kept, lambda: True)
    elif catalogs:
        raise BrowserEventError(f"Unknown catalog '{product_type}': the public key only writes into this workspace's existing catalogs")


def _check_browser_events(client_id: int, product_type: str, event_types: set[str], purchases: int, count: int, visitor: Optional[str]) -> None:
    if count > BROWSER_BATCH_LIMIT:
        raise BrowserEventError(f"At most {BROWSER_BATCH_LIMIT} events per request with the public key - send bigger batches from your server, with the secret key")
    unknown = sorted(event_types - _OFFICIAL_EVENT_TYPES - set(get_client_event_type_weights(client_id)))
    if unknown:
        raise BrowserEventError(
            f"Unknown event type {', '.join(repr(t) for t in unknown)}: the public key only sends the event types this "
            "workspace already has - add it in the console (Events) or send it once with the secret key"
        )
    _check_browser_catalog(client_id, product_type)
    if purchases:
        if visitor and not browser_purchases_by_visitor.add((client_id, visitor), purchases, BROWSER_PURCHASES_PER_VISITOR_HOUR):
            raise BrowserRateLimitError("Too many purchases sent from this browser in the last hour - send purchases from your server, with the secret key")
        if not browser_purchases_by_workspace.add(client_id, purchases, BROWSER_PURCHASES_PER_WORKSPACE_HOUR):
            raise BrowserRateLimitError(
                f"More than {BROWSER_PURCHASES_PER_WORKSPACE_HOUR} purchases sent with the public key in the last hour - "
                "send purchases from your server, with the secret key (never limited)"
            )


@dataclass
class EventOutcome:
    accepted: int
    duplicates: int
    # True if at least one event of a weighted (signal-carrying) type, from an identified user
    # (the model learns from no other), was accepted - the caller uses it to decide whether an
    # auto-retrain check is worth doing.
    carries_signal: bool
    # Written within a few seconds, not yet (event_queue.py).
    queued: bool = False


def ensure_event_types(client_id: int, event_types: set[str]) -> dict[str, float]:
    """type -> training weight for every type in the set, auto-registering any this tenant
    hasn't used before (default tier; the tenant can retune label/tier from the dashboard)."""
    weights = get_client_event_type_weights(client_id)
    for event_type in sorted(event_types - weights.keys()):
        upsert_client_event_type(client_id, event_type, event_type.replace("_", " ").title(), DEFAULT_EVENT_TIER)
        weights = get_client_event_type_weights(client_id)
    return weights


# The events a click on a recommendation leads to.
_ATTRIBUTED_TYPES = {ADD_TO_CART, PURCHASE}


def _attribute_to_last_click(client_id: int, product_type: str, rows: list[dict[str, Any]]) -> None:
    """An add to cart or a purchase sent without a recommendation_id gets the one of the last
    click this visitor (same session_id or same user_id) made on this item in the 30 days
    before, if any - LIKYLY already recorded that click, with its recommendation_id. A
    recommendation_id sent with the event is always kept as it is. A row filled here says so:
    properties.attribution = "click"."""
    wanted = [
        {"index": n, "work_id": row["work_id"], "user_id": row["user_id"], "session_id": row["session_id"],
         "occurred_at": row["occurred_at"]}
        for n, row in enumerate(rows)
        if row["event_type"] in _ATTRIBUTED_TYPES and not row["recommendation_id"]
    ]
    if not wanted:
        return
    write_waiting_events()  # the click may be a second old
    for n, (recommendation_id, placement) in last_clicks_for(client_id, product_type, wanted).items():
        row = rows[n]
        row["recommendation_id"] = recommendation_id
        row["placement"] = row["placement"] or placement
        row["properties"] = {**(row["properties"] or {}), "attribution": "click"}


# A view older than this is history (an import), not the visit going on: not added to the
# recently viewed list kept in Redis.
_LIVE_VIEW_SECONDS = session_history.TTL_SECONDS


def _after_events(client_id: int, product_type: str, events: list[tuple[str, Event]], rows: list[dict[str, Any]]) -> None:
    """What the visitors just did reaches what Redis keeps for them (shared_store.py): their
    personal recommendations are computed again, and the products they viewed join their
    recently viewed list. Nothing without Redis."""
    if not shared_store.enabled():
        return
    visitors = {f"u:{event.user_id}" for _, event in events if event.user_id}
    visitors |= {f"s:{event.session_id}" for _, event in events if event.session_id}
    rec_cache.bump_visitors(client_id, visitors)
    now = time.time()
    live = [
        row for row in sorted(rows, key=lambda r: r["occurred_at"].timestamp())
        if row["event_type"] == VIEW and now - row["occurred_at"].timestamp() < _LIVE_VIEW_SECONDS
    ]
    views = [(session_history.session(row["session_id"]), row["work_id"]) for row in live if row["session_id"]]
    views += [(session_history.user(row["user_id"]), row["work_id"]) for row in live if row["user_id"] is not None]
    session_history.add_views(client_id, product_type, views)


def record_events(client_id: int, product_type: str, events: list[tuple[str, Event]], via: str = SERVER, visitor: Optional[str] = None) -> EventOutcome:
    """The one path every event takes - purchase/view routes, the generic route, the batch
    route, the CSV import. Resolves public ids to internal ones (creating the mapping for an
    id seen for the first time), then writes all rows in one statement, or leaves views,
    impressions and clicks to event_queue.py, which writes them in groups; a row whose event_id
    was already recorded is skipped, which is what makes a retried purchase harmless."""
    if not events:
        return EventOutcome(0, 0, False)

    # Clearer public names (product_view, recommendation_impression, recommendation_click)
    # normalize to their canonical, already-weighted type here - the earliest point any event
    # enters the system - so every caller (raw API, MCP, the SDK) lands on the same tuned
    # training weight regardless of which name it used; see db.EVENT_TYPE_ALIASES.
    events = [(EVENT_TYPE_ALIASES.get(event_type, event_type), event) for event_type, event in events]
    if via == BROWSER:
        _check_browser_events(
            client_id, product_type, {event_type for event_type, _ in events},
            sum(1 for event_type, _ in events if event_type == PURCHASE), len(events), visitor,
        )

    weights = ensure_event_types(client_id, {event_type for event_type, _ in events})
    items = resolve_internal_ids(client_id, product_type, KIND_ITEM, [e.item_id for _, e in events if e.item_id], create=True)
    users = resolve_internal_ids(client_id, product_type, KIND_USER, [e.user_id for _, e in events if e.user_id], create=True)

    # Event's own validator guarantees item_id (and user_id or session_id) - restated here for
    # the type checker and as a guard for a caller that builds an Event with model_construct.
    assert all(event.item_id is not None for _, event in events), "events must carry an item_id"
    now = utcnow()
    rows = [
        {
            "client_id": client_id, "product_type": product_type, "event_type": event_type,
            "work_id": items[event.item_id],  # type: ignore[index]
            "user_id": users[event.user_id] if event.user_id else None,
            "session_id": event.session_id, "quantity": event.quantity,
            "occurred_at": event.occurred_at or now, "event_id": event.event_id,
            "recommendation_id": event.recommendation_id, "placement": event.placement,
            "properties": event.properties or None, "via": via,
        }
        for event_type, event in events
    ]
    queued = event_queue.push(rows)
    if queued:
        accepted = len(rows) - event_queue.count_replays(rows)
    else:
        _attribute_to_last_click(client_id, product_type, rows)
        accepted = insert_interactions(rows)
    _after_events(client_id, product_type, events, rows)
    carries_signal = accepted > 0 and any(weights.get(event_type, 0) > 0 and event.user_id for event_type, event in events)
    return EventOutcome(accepted, len(events) - accepted, carries_signal, queued)
