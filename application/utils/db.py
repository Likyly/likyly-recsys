"""Postgres-backed, multi-tenant storage for the product catalog and interaction events.

Every table is scoped by `client_id` in addition to `product_type`: two different
customers can both use a catalog namespace called "shop" without colliding, because
the real partition key is (client_id, product_type), not product_type alone. A
client's API key (hashed) is the only way to resolve a client_id - see
create_client()/get_client_and_scope_by_api_key().

Content profile (title/description/genre_1) is optional: only needed for content-based,
hybrid or session recommendations. Collaborative filtering only needs `interactions`.
"""
import atexit
import contextlib
import copy
import hashlib
import logging
import os
import secrets
import threading
import time
import zlib
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator, Optional

import pandas as pd
from dotenv import load_dotenv

import catalog_copy
import event_queue
import hot_cache
import session_history
import shared_store
from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    case,
    cast,
    create_engine,
    func,
    literal,
    or_,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased, declarative_base, defer, sessionmaker

logger = logging.getLogger(__name__)

# The model behind the semantic content embeddings (see modelData.compute_embedding), and its
# dimension. granite-embedding-107m-multilingual (Apache 2.0) cut down to its French and English
# word pieces (scripts/granite_fr_en: 57,551 of 250,002, same vectors, 129 MB): +11-12 % in
# French over all-MiniLM-L12-v2, which only knew English, English about the same. Built into
# the image (Dockerfile); locally: python scripts/granite_fr_en/build.py.
# Changing it: embedding_refresh.py recomputes the stored vectors at the next start (another
# dimension also needs a migration).
# 2026-12-15: the full model, at 512 tokens, peaked at ~900 MB while it recomputed the catalogs
# and froze the 2 GB droplet. Reduced and at 256 tokens: ~400 MB peak (MiniLM: ~300).
EMBEDDING_MODEL = "granite-embedding-107m-multilingual-fr-en"  # stored with each vector
EMBEDDING_MODEL_PATH = os.environ.get("EMBEDDING_MODEL_PATH") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "embedding-models", "granite-fr-en")
# Longer texts are cut: the memory of one pass grows with the square of the length.
# ~180-200 words, more than title + description + genre of almost every product.
EMBEDDING_MAX_TOKENS = 256
EMBEDDING_DIM = 384

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(dotenv_path=os.path.join(CURRENT_DIR, "..", "api", ".env"))

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL not set (expected in application/api/.env)")

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine)


@contextmanager
def one_process_at_a_time(key: int) -> Iterator[bool]:
    """For the work the API does on its own (follow-up e-mails, the demo's traffic...), when several
    processes run it: yields False when another one is at it. `key`: a number of the caller's own.
    PostgreSQL gives the turn back by itself if this process stops."""
    conn = engine.connect()
    try:
        yield bool(conn.execute(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key}).scalar())
    finally:
        try:
            conn.rollback()
        except SQLAlchemyError:
            logger.warning("The connection holding turn %s was lost", key)
        conn.close()


Base = declarative_base()

PURCHASE = "purchase"
VIEW = "view"
# The other officially supported event types (see DEFAULT_EVENT_TYPES below) - any other
# string is still accepted and auto-registered, these are just the ones every tenant
# starts with.
IMPRESSION = "impression"
CLICK = "click"
ADD_TO_CART = "add_to_cart"
REMOVE_FROM_CART = "remove_from_cart"

MANUAL = "manual"
AUTO = "auto"
# Started by a LIKYLY admin from the back office: on top of the plan, never counted in the
# customer's own daily quotas.
ADMIN = "admin"

# Fixed id for our own demo catalog (movies/books/shoes) and for internal callers
# (Solara pages) that talk to these functions directly, bypassing the HTTP API and its
# per-client API key auth entirely - they always operate as this one client.
DEMO_CLIENT_ID = 1

# Plan names are the only vocabulary PLAN_LIMITS understands. "free" is the only plan a
# self-service signup can reach today (people read it as "Basic" / « Basique »: LIKYLY never says
# "free" of its offers); "pro" is the first paid step up (a bigger catalog, more of them, a real
# sync cadence instead of once/day) - not wired to billing
# yet, so today an admin grants it the same way as "unlimited" (PATCH /admin/clients/{id}),
# but the limits themselves are real and enforced. "unlimited" stays reserved for the demo
# client and pilot customers with no cap at all.
PLAN_FREE = "free"
PLAN_PRO = "pro"
# Pro Max: above Pro on every figure, its support requests answered first, and an hour on a call to
# install LIKYLY together.
PLAN_PRO_MAX = "pro_max"
PLAN_UNLIMITED = "unlimited"
OFFERED_PLANS = (PLAN_FREE, PLAN_PRO, PLAN_PRO_MAX)
VALID_PLANS = {PLAN_FREE, PLAN_PRO, PLAN_PRO_MAX, PLAN_UNLIMITED}

PLAN_LIMITS: dict[str, dict[str, Optional[int]]] = {
    PLAN_FREE: {
        # The size of the shop: its products, all catalogs together (decided 2026-12-20: 50, 2,000,
        # 10,000 - half the Shopify stores have fewer than 50 products, and Pro and Pro Max sit at
        # the tiers of recommendation apps of their price). Accounts opened before that keep the
        # limit they signed up with: read it with get_client_limits, never from here.
        "product_limit": 50,
        # Orders the workspace sent LIKYLY this calendar month (UTC). A soft limit: past it,
        # recommendations keep working and the console says Pro is needed - nothing is cut
        # while there is no billing.
        "monthly_order_limit": 50,
        "index_limit": 1,
        "data_source_limit": 1,
        "manual_training_daily_limit": 1,
        "auto_retrain_daily_limit": 1,
        "manual_sync_daily_limit": 1,
        # One site per account, on every plan: a workspace is a site, in all its languages and
        # currencies (the shop draws the products, LIKYLY only picks them).
        "workspace_limit": 1,
        # The revenue dashboard (daily trend, revenue per block, best products) is free: what
        # most recommendation apps charge for, and the proof LIKYLY pays for itself. Pro keeps
        # the longer history, more products, catalogs, syncs and trainings, and the session mix for
        # anonymous visitors on a product page (SESSION_BLEND_PLANS in placement_service.py).
        "analytics_window_days": 30,
        "analytics_detail": True,
    },
    PLAN_PRO: {
        "product_limit": 2_000,
        "monthly_order_limit": 500,
        # A catalog is fed by one source (data_source_service._check_one_source): as many of each.
        "index_limit": 5,
        "data_source_limit": 5,
        "manual_training_daily_limit": 5,
        "auto_retrain_daily_limit": 5,
        "manual_sync_daily_limit": 24,
        "workspace_limit": 1,
        "analytics_window_days": 90,
        "analytics_detail": True,
    },
    PLAN_PRO_MAX: {
        "product_limit": 10_000,
        "monthly_order_limit": 500,
        "index_limit": 10,
        "data_source_limit": 10,
        "manual_training_daily_limit": 10,
        "auto_retrain_daily_limit": 10,
        "manual_sync_daily_limit": 24,
        "workspace_limit": 1,
        "analytics_window_days": 365,  # visitor data is kept 13 months (retention.py)
        "analytics_detail": True,
    },
    PLAN_UNLIMITED: {
        "product_limit": None,
        "monthly_order_limit": None,
        "index_limit": None,
        "data_source_limit": None,
        "manual_training_daily_limit": None,
        "auto_retrain_daily_limit": None,
        "manual_sync_daily_limit": None,
        "workspace_limit": None,
        "analytics_window_days": 365,
        "analytics_detail": True,
    },
}

# The product limits per plan came in on this day; every account opened before keeps the 50,000 it
# signed up with, whatever its plan (nobody loses room they already had).
PRODUCT_LIMITS_SINCE = datetime(2026, 12, 20, tzinfo=timezone.utc)
EARLIER_PRODUCT_LIMIT = 50_000

# A hard floor between two sync triggers on the *same* data source - unlike the limits above,
# this isn't a plan perk (it's not lifted by "manual_sync_daily_limit": None either) but an
# abuse guard: a full sync re-fetches the whole upstream catalog and re-upserts every product,
# so a caller (or a leaked/compromised developer key) hammering POST /data-sources/{id}/sync
# in a loop can burn through a tenant's own ingestion cost and DB write volume for no reason -
# "on ne peut pas ingérer un catalogue toutes les minutes". Checked in
# data_source_service.trigger_sync against the most recent row in data_source_sync_runs,
# regardless of that run's outcome (even a failed/still-running one counts - the point is
# spacing out *attempts*, not just successes).
SYNC_COOLDOWN_SECONDS = 300


def get_plan_limits(plan: str) -> dict[str, Optional[int]]:
    """Falls back to the free tier's limits for any unrecognized plan string (e.g. a
    typo written directly in Postgres) instead of raising - fails closed to the most
    restrictive tier rather than crashing every quota check across the API."""
    return PLAN_LIMITS.get(plan, PLAN_LIMITS[PLAN_FREE])


# Where a workspace owner asks for more capacity - there is no online payment yet, so an upgrade
# is a request form (see UpgradeRequestModel). Included in every plan-limit message so a coding
# agent that hits a cap can tell the user exactly where to go.
UPGRADE_URL = "https://likyly.com/account/upgrade"

_PLAN_DISPLAY_NAMES = {PLAN_FREE: "Basic", PLAN_PRO: "Pro", PLAN_PRO_MAX: "Pro Max", PLAN_UNLIMITED: "Unlimited"}


def plan_display_name(plan: str) -> str:
    """"Basic", "Pro", "Unlimited" - an unrecognized plan string reads as Basic, like get_plan_limits."""
    return _PLAN_DISPLAY_NAMES.get(plan, "Basic")


def plan_limit_message(plan: str, what: str) -> str:
    """"Basic plan limit reached: 1 catalog max. Request the Pro plan: https://..." - `what` is the
    "1 catalog max" part. The plan name is real (a Pro workspace at its cap isn't told it is on Basic)."""
    name = plan_display_name(plan)
    above = {PLAN_FREE: "Pro", PLAN_PRO: "Pro Max"}.get(plan)
    hint = f"Request the {above} plan to raise it" if above else "Contact us to raise it"
    return f"{name} plan limit reached: {what}. {hint}: {UPGRADE_URL}"


# A tenant's own event types ("purchase", "reservation", "watch", ...) aren't a fixed
# enum - different verticals have different signals of interest (a library's
# reservations, a video platform's watch time, a content site's page views). Instead of
# exposing a raw ALS confidence weight (meaningless to a non-technical tenant), each
# event type is tagged with one of these three tiers - matches the exact weights
# purchase/view already used before this generalization, so existing behavior for those
# two types is unchanged; "moyen" is the new middle tier for anything in between (e.g.
# "add to cart", "favorited").
EVENT_TIER_WEIGHTS = {"aucun": 0.0, "faible": 0.2, "moyen": 1.0, "fort": 3.0}
DEFAULT_EVENT_TIER = "moyen"

# Event types every tenant starts with. "aucun" (weight 0) is for events that are worth
# recording - impressions are the denominator of any CTR, remove_from_cart is a useful
# funnel signal - but that must NOT count as interest: an impression is exposure caused by
# our own recommendation, and feeding it back into training/popularity would create a
# feedback loop (recommend X -> X is "seen" -> X looks more popular). Weight-0 rows are
# excluded from the ALS matrix, from popularity, and from the auto-retrain trigger.
DEFAULT_EVENT_TYPES = [
    (PURCHASE, "Achat", "fort"),
    (VIEW, "Vue", "faible"),
    (IMPRESSION, "Impression", "aucun"),
    (CLICK, "Clic", "faible"),
    (ADD_TO_CART, "Ajout au panier", "moyen"),
    (REMOVE_FROM_CART, "Retrait du panier", "aucun"),
]

# Clearer public names for a coding-agent-facing SDK/MCP vocabulary, mapped onto the existing
# canonical types so their already-tuned training weights (impression=aucun, view=faible,
# click=faible, ...) are never accidentally fragmented by a same-meaning-different-string type
# getting auto-registered at DEFAULT_EVENT_TIER instead. Applied once, at the earliest point an
# event enters the system (ingestion.record_events) - every caller (raw API, MCP, the SDK)
# benefits regardless of which name it used.
EVENT_TYPE_ALIASES = {
    "product_view": VIEW,
    "recommendation_impression": IMPRESSION,
    "recommendation_click": CLICK,
}


def get_event_tier_weight(tier: str) -> float:
    """Falls back to the middle tier for an unrecognized tier string - same fail-safe-
    default reasoning as get_plan_limits, but there's no obviously "safe" direction here
    (unlike quotas), so the fallback is simply the middle of the three tiers."""
    return EVENT_TIER_WEIGHTS.get(tier, EVENT_TIER_WEIGHTS[DEFAULT_EVENT_TIER])


def utcnow():
    return datetime.now(timezone.utc)


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_api_key(prefix: Optional[str] = None) -> str:
    """`prefix` ("sk"/"pk"/"lk") makes a newly-issued key's *kind* visible at a glance - the
    one structural way an SDK can refuse to run with a browser-unsafe key at construction
    time, instead of just documenting "don't do this" (see the TypeScript SDK's LikylyClient guard, Likyly/sdks).
    Purely additive: verification is hash-based and format-agnostic (hash_api_key doesn't
    care what the raw string looks like), so every key issued before this existed keeps
    authenticating exactly as it does today - only newly-generated ones get a prefix."""
    raw = secrets.token_urlsafe(32)
    return f"{prefix}_{raw}" if prefix else raw


def key_hint(raw_key: str) -> str:
    """A non-secret preview for the console - the key's kind and first characters, an ellipsis, its last
    four ("sk_yVzt…gjP0"), the way other API consoles show a key that can no longer be revealed. Stored
    next to the hash at generation time (the raw key is never stored, so it can't be derived later).
    Eight visible characters out of ~40 of randomness leaves the key as unguessable as before."""
    return f"{raw_key[:7]}…{raw_key[-4:]}"


class ClientModel(Base):
    __tablename__ = "clients"

    id = Column(Integer, primary_key=True, autoincrement=True)
    # Technical name: "li_" + a random code for self-service workspaces, fixed at creation. It is the
    # identifier to quote to support and it never changes when the owner renames their workspace.
    name = Column(String, nullable=False)
    # What the owner chose to call the workspace (PATCH /clients/me) - shown in the console in place
    # of the technical name once set. Null until then.
    display_name = Column(String, nullable=True)
    # Full-access key: every endpoint, including PII reads (users/purchases/ratings) and
    # catalog/model writes. Server-to-server only - see app.py's PUBLIC_SCOPE_PATHS for
    # exactly what a "public" key below is restricted from. Nullable so an admin can
    # revoke it outright (see revoke_secret_key) without immediately issuing a
    # replacement - a client with no live secret key just can't authenticate as "secret"
    # scope until they self-serve a new one.
    secret_key_hash = Column(String, nullable=True, unique=True)
    secret_key_hint = Column(String, nullable=True)
    secret_key_rotated_at = Column(DateTime(timezone=True), nullable=True)
    # Restricted key: read-only recommendations + interaction tracking only - safe to
    # embed in client-side JS. Nullable for the same reason as secret_key_hash, and also
    # because clients created before this two-tier split may not have generated one yet.
    public_key_hash = Column(String, nullable=True, unique=True)
    public_key_hint = Column(String, nullable=True)
    public_key_rotated_at = Column(DateTime(timezone=True), nullable=True)
    # The names the owner gave these two keys in the console's list (migration 0022). Null: the
    # console shows "Secret key" / "Public key".
    secret_key_name = Column(String, nullable=True)
    public_key_name = Column(String, nullable=True)
    # See PLAN_LIMITS above - "free" (self-service default), "pro" (granted on request from the
    # console's upgrade form) or "unlimited" (the demo client and pilots). No billing yet.
    plan = Column(String, nullable=False, default=PLAN_FREE, server_default=PLAN_FREE)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    # Set only for clients created through the self-service website (Supabase auth) -
    # null for clients created directly via create_client.py (e.g. this demo's own key).
    # Not unique: one account can own several workspaces (see list_clients_by_supabase_user_id) -
    # every plan caps how many via workspace_limit, enforced at creation time, not here.
    supabase_user_id = Column(String, nullable=True, index=True)
    # Kept in sync from the Supabase session JWT on every self-service /clients/me call
    # (see get_or_create_my_client) - not fetched live via the Supabase Admin API, so no
    # extra service-role secret is needed just to show "whose account is this" in admin.
    contact_email = Column(String, nullable=True)
    # Debounced, not updated on every single request (see touch_client_last_used) - good
    # enough for "is this key even alive" monitoring without a DB write per API call.
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    # A demo workspace anyone may sign in to (see demo_showroom.py): the console shows it, every
    # change made by its account is refused (app.py's read_only_workspace_middleware). Migration 0012.
    read_only = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    # Signed user ids (user_tokens.py, migration 0015): when a valid user_token first came in, and
    # whether the console requires one right away.
    user_tokens_since = Column(DateTime(timezone=True), nullable=True)
    require_user_token = Column(Boolean, nullable=False, default=False, server_default=text("false"))


class ApiUsageDailyModel(Base):
    """One row per (client, day), incremented on every authenticated request. Gives both
    a total-volume figure (sum across rows) and a real usage-over-time trend for the
    admin dashboard, at the cost of one lightweight upsert per request - cheaper than
    per-request logging, far more useful than a single blind counter."""
    __tablename__ = "api_usage_daily"

    client_id = Column(Integer, ForeignKey("clients.id"), primary_key=True)
    date = Column(Date, primary_key=True)
    request_count = Column(Integer, nullable=False, default=0)


class ClientIntegrationModel(Base):
    """Which SDK / CMS plugin / tool a workspace calls the API with - one row per (client, agent),
    from the caller's User-Agent or X-Likyly-Client header ("likyly-wordpress/1.2 WordPress/6.6").
    For the admin back-office only (see record_integration). Migration 0005."""
    __tablename__ = "client_integrations"

    client_id = Column(Integer, ForeignKey("clients.id"), primary_key=True)
    agent = Column(String, primary_key=True)  # typescript, php, laravel, wordpress, wizard, mcp...
    version = Column(String, nullable=True)
    platform = Column(String, nullable=True)  # "WordPress 6.6", "nextjs"... when the caller says
    user_agent = Column(String, nullable=True)
    first_seen_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))
    last_seen_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))


class ProductModel(Base):
    __tablename__ = "products"

    client_id = Column(Integer, ForeignKey("clients.id"), primary_key=True)
    product_type = Column(String, primary_key=True)
    work_id = Column(Integer, primary_key=True)
    title = Column(String, nullable=False)
    description = Column(String, nullable=True)
    genre_1 = Column(String, nullable=True)
    author = Column(String, nullable=True)
    year = Column(Integer, nullable=True)
    url = Column(String, nullable=True)
    price = Column(Float, nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)
    # Semantic embedding of title+description+genre (EMBEDDING_MODEL), computed at
    # ingestion time - nullable because it's only populated once a profile has content.
    embedding = Column(Vector(EMBEDDING_DIM), nullable=True)
    # The model that made it (null: all-MiniLM-L12-v2, before this column existed).
    embedding_model = Column(String, nullable=True)
    # Free-form item attributes as sent by the integrator (category, price, brand, ...) -
    # the public API's `properties`. genre_1/author/year/url/price above are the subset the
    # engine itself reads, derived from these at write time (see ingestion.derive_item_columns).
    # Null on rows written before this column existed: read as synthesized from the columns.
    properties = Column(JSONB, nullable=True)


class UserModel(Base):
    __tablename__ = "users"

    client_id = Column(Integer, ForeignKey("clients.id"), primary_key=True)
    product_type = Column(String, primary_key=True)
    user_id = Column(Integer, primary_key=True)
    user_gender = Column(String, nullable=True)
    user_age = Column(Integer, nullable=True)
    user_zip = Column(Integer, nullable=True)
    user_firstname = Column(String, nullable=True)
    user_lastname = Column(String, nullable=True)
    # Free-form user attributes (country, segment, ...) - the public API's `properties`.
    # The legacy columns above are kept for existing consumers; null on rows written before
    # this column existed (read as synthesized from those columns).
    properties = Column(JSONB, nullable=True)


class IdMapModel(Base):
    """Maps the identifiers a tenant sends (any string: "user_123", "SKU-NIKE-001", a UUID,
    a Shopify gid://...) to the dense per-(client, catalog) integers the engine works with
    internally. The ALS matrix is indexed directly by these integers, so they must stay
    small and dense - hence allocated here per (client_id, product_type, kind) instead of
    hashed. Rows written before this table existed are backfilled by the migration with
    external_id = str(internal_id), so no legacy id changes meaning.

    The primary key is the (tenant, external id) lookup every request does; the unique
    index is the reverse lookup used to translate engine output back to external ids."""
    __tablename__ = "id_map"

    client_id = Column(Integer, ForeignKey("clients.id"), primary_key=True)
    product_type = Column(String, primary_key=True)
    # "item" or "user" - see KIND_ITEM/KIND_USER
    kind = Column(String(8), primary_key=True)
    external_id = Column(String, primary_key=True)
    internal_id = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))

    __table_args__ = (
        Index("uq_id_map_internal", "client_id", "product_type", "kind", "internal_id", unique=True),
    )


class RecommendationModel(Base):
    """Minimal trace of every recommendation call, so later events (impression, click,
    add_to_cart, purchase) that carry a recommendation_id can be attributed to it: CTR,
    conversion, attributed revenue, performance per strategy / per placement. Stores ids and
    context only - never item content, which stays in `products`. item_ids are the tenant's
    own external ids, in rank order, so the trace stays valid even if an item is later deleted."""
    __tablename__ = "recommendations"

    recommendation_id = Column(String, primary_key=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False)
    product_type = Column(String, nullable=False)
    user_id = Column(String, nullable=True)
    session_id = Column(String, nullable=True)
    # The anchor item (page being viewed) the recommendation was requested for, if any.
    item_id = Column(String, nullable=True)
    placement = Column(String, nullable=True)
    # The strategy that actually produced the items (after any fallback).
    strategy = Column(String, nullable=False)
    # "auto" (POST /getRec picked the strategy) or "explicit" (a strategy-specific endpoint).
    origin = Column(String(16), nullable=False, default="auto", server_default="auto")
    item_ids = Column(JSONB, nullable=False)
    request_id = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))

    __table_args__ = (
        Index("ix_recommendations_client_created", "client_id", "created_at"),
        Index("ix_recommendations_client_placement", "client_id", "placement", "created_at"),
        Index("ix_recommendations_created_at", "created_at"),  # retention purge (retention.py)
    )


class InteractionModel(Base):
    __tablename__ = "interactions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False)
    product_type = Column(String, nullable=False)
    work_id = Column(Integer, nullable=False)
    # Internal (id_map) user id - null for an anonymous visitor tracked by session_id only.
    # Collaborative training ignores null-user rows; popularity and session history use them.
    user_id = Column(Integer, nullable=True)
    event_type = Column(String, nullable=False)
    quantity = Column(Integer, nullable=False, default=1)
    occurred_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    # A row can carry both user_id and session_id: that is what lets a later job stitch an
    # anonymous session's history onto the user once they log in (not implemented yet -
    # `UPDATE ... SET user_id = ... WHERE session_id = ... AND user_id IS NULL` is all it takes).
    session_id = Column(String, nullable=True)
    # Client-supplied idempotency key, unique per tenant - see uq_interactions_event_id.
    event_id = Column(String, nullable=True)
    # Attribution to the recommendation call that surfaced the item (recommendations table).
    recommendation_id = Column(String, nullable=True)
    placement = Column(String, nullable=True)
    # "server" (secret key, console import) or "browser" (public key) - see migration 0014.
    # A browser purchase the server sends again under the same event_id becomes "server".
    via = Column(String(8), nullable=True)
    # Free-form event payload (price, currency, order_id, revenue, ...). Not read by the engine.
    properties = Column(JSONB, nullable=True)

    __table_args__ = (
        # No longer a fixed IN ('purchase', 'view') CheckConstraint - event_type is now a
        # tenant-defined vocabulary (see ClientEventTypeModel), open-ended the same way
        # product_type already is. Format validated at the API layer (EventTypePath's
        # regex in app.py), not enforced in the schema.
        Index("ix_interactions_lookup", "client_id", "product_type", "event_type", "user_id", "work_id"),
        Index("ix_interactions_client_event_time", "client_id", "event_type", "occurred_at"),
        Index("ix_interactions_occurred_at", "occurred_at"),  # retention purge (retention.py)
        Index(
            "ix_interactions_session", "client_id", "product_type", "session_id", "occurred_at",
            postgresql_where=text("session_id IS NOT NULL"),
        ),
        Index(
            "ix_interactions_recommendation", "recommendation_id",
            postgresql_where=text("recommendation_id IS NOT NULL"),
        ),
        Index(
            "uq_interactions_event_id", "client_id", "event_id", unique=True,
            postgresql_where=text("event_id IS NOT NULL"),
        ),
    )


class StoredFileModel(Base):
    """A file one process of the API wrote and the others need (shared_files.py): `kind` "model"
    (ref_id: the model version) or "upload" (ref_id: the data source)."""
    __tablename__ = "stored_files"

    kind = Column(String(20), primary_key=True)
    ref_id = Column(Integer, primary_key=True, autoincrement=False)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False)
    digest = Column(String(64), nullable=False)
    content = Column(LargeBinary, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (Index("ix_stored_files_client", "client_id"),)


class ModelVersionModel(Base):
    """One row per trained ALS model artifact, scoped by (client_id, product_type) - the
    same partition key used everywhere else. `is_active` marks which version is actually
    served; a training run is recorded here whether or not it ends up promoted, so a
    rejected candidate (worse precision@k than what's live) stays visible in the history
    instead of silently vanishing."""
    __tablename__ = "model_versions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False)
    product_type = Column(String, nullable=False)
    trained_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    factors = Column(Integer, nullable=False)
    regularization = Column(Float, nullable=False)
    iterations = Column(Integer, nullable=False)
    precision_at_k = Column(Float, nullable=True)
    num_users = Column(Integer, nullable=True)
    num_items = Column(Integer, nullable=True)
    num_interactions = Column(Integer, nullable=True)
    file_path = Column(String, nullable=False)
    is_active = Column(Boolean, nullable=False, default=False)
    # "manual" (client called /generateModel) or "auto" (auto-retrain) - see MANUAL/AUTO
    # above. Recorded per-run so the daily training quotas can be checked per kind, and
    # so the client dashboard can show which kind last updated the served model.
    triggered_by = Column(String(10), nullable=False, default=MANUAL)

    __table_args__ = (
        Index("ix_model_versions_lookup", "client_id", "product_type", "is_active"),
    )


class ClientEventTypeModel(Base):
    """A tenant's own vocabulary of interaction signals - not a fixed enum, since
    different verticals have different meaningful events (a library's "reservation", a
    video platform's "watch", an e-commerce site's "purchase"). `weight` is one of
    EVENT_TIER_WEIGHTS' three values, chosen by the tenant via a `tier` label
    (Faible/Moyen/Fort) rather than exposed as a raw ALS confidence number - see
    get_event_tier_weight(). `event_type` is the string used in interactions.event_type
    and in the POST /events/{event_type} URL."""
    __tablename__ = "client_event_types"

    client_id = Column(Integer, ForeignKey("clients.id"), primary_key=True)
    event_type = Column(String, primary_key=True)
    label = Column(String, nullable=False)
    weight = Column(Float, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)


# The scope vocabulary a developer key's `scopes` column is validated against (see
# create_developer_key). Only "sources:read"/"sources:write" are actually checked by any
# endpoint today (app.py's get_scoped_client_id, used solely by the /data-sources* router) -
# the rest are reserved so a key minted now keeps working once a matching resource (direct
# catalog access, placements) starts checking them, without a schema change.
ALLOWED_SCOPES = {
    "catalog:read", "catalog:write",
    "sources:read", "sources:write",
    "placements:read", "placements:write",
    "integrations:read", "events:read",
    # GET /analytics/* (analytics.py) - read-only performance numbers and the plan's usage,
    # e.g. for a CMS plugin that shows how its recommendation blocks perform.
    "analytics:read",
}


class PublicKeyModel(Base):
    """More public keys for one workspace, one per site or project, next to ClientModel's own
    public key. Same restricted "public" scope; each is created and revoked on its own, so
    giving a new project a key (the wizard) never breaks the sites already running on another
    one - ClientModel.public_key_hash is a single value, and regenerating it did exactly that."""
    __tablename__ = "public_keys"

    id = Column(Integer, primary_key=True, autoincrement=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False)
    key_hash = Column(String, nullable=False, unique=True)
    key_hint = Column(String, nullable=True)
    # The key itself. A public key is public by design (it ships in a site's pages), so unlike a
    # secret or developer key it is kept: the console puts it in the code it hands out (the
    # Shopify pixel, snippets) instead of asking for it. Null for keys made before it was kept.
    key_value = Column(String, nullable=True)
    name = Column(String, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_public_keys_client", "client_id"),
    )


class SecretKeyModel(Base):
    """More secret keys for one workspace, next to ClientModel's own (migration 0022): up to
    MAX_KEYS_PER_KIND in all, each named, created and deleted on its own - one for production,
    one for staging, without regenerating anything. Full "secret" scope. Only the hash is kept:
    the raw key is shown once, at creation."""
    __tablename__ = "secret_keys"

    id = Column(Integer, primary_key=True, autoincrement=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False)
    key_hash = Column(String, nullable=False, unique=True)
    key_hint = Column(String, nullable=True)
    name = Column(String, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_secret_keys_client", "client_id"),
    )


class DeveloperKeyModel(Base):
    """A third credential kind, alongside ClientModel's secret/public keys - narrower and
    revocable independently, meant to be handed to a coding agent (Claude Code, Codex) for
    data-source management rather than to a runtime environment. Never usable for the
    recommendations/events surface (see get_current_client_id / get_current_client_id_public_ok
    in app.py, neither of which this table is wired into) - only for the /data-sources* router
    via app.py's get_scoped_client_id. Like the secret key, it must never be embedded in
    browser JS; unlike the secret key, a leak only exposes catalog-source configuration, not
    full account access."""
    __tablename__ = "developer_keys"

    id = Column(Integer, primary_key=True, autoincrement=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False)
    key_hash = Column(String, nullable=False, unique=True)
    key_hint = Column(String, nullable=True)
    name = Column(String, nullable=False)
    scopes = Column(JSONB, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_developer_keys_client", "client_id"),
    )


class OAuthWorkspaceGrantModel(Base):
    """Which workspace an assistant connected through OAuth (Claude, ChatGPT: Supabase Auth's
    OAuth 2.1 server, the MCP server at mcp.likyly.com) acts on. The account picks it on
    likyly.com's consent page; its access token only carries the account (`sub`) and the OAuth
    client (`client_id`), so this row is the workspace. No row: the account's primary
    workspace. See migration 0009 and scoped_auth.resolve_scoped_client_id."""
    __tablename__ = "oauth_workspace_grants"

    supabase_user_id = Column(String, primary_key=True)
    oauth_client_id = Column(String(64), primary_key=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))
    # Migration 0016: "read" or "write", chosen at consent; when the account removed the assistant.
    access = Column(String(8), nullable=False, default="write", server_default="write")
    revoked_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (Index("ix_oauth_workspace_grants_client", "client_id"),)


class UpgradeRequestModel(Base):
    """A workspace owner's request to move to the Pro plan. There is no billing yet, so this is the
    whole upgrade flow: the form's answers are stored here (never lost, whatever happens to the
    notification email) and emailed to the team. `payload` is the validated form; the email columns
    record whether the notification went out, for follow-up when SMTP was down or unconfigured."""
    __tablename__ = "upgrade_requests"

    id = Column(Integer, primary_key=True, autoincrement=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False)
    payload = Column(JSONB, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    emailed_at = Column(DateTime(timezone=True), nullable=True)
    email_error = Column(String, nullable=True)

    __table_args__ = (
        Index("ix_upgrade_requests_client", "client_id", "created_at"),
    )


class SiteAuditModel(Base):
    """A free recommendation audit run from www.likyly.com/audit (application/utils/site_audit.py).
    Anyone can run one, no account: `token` is the unguessable id the page and the emailed report
    link use. `result` is the full audit; the API hides the explanations until an `email` is given
    (the lead), then emails the report - the email columns record whether it went out. `ip_hash`
    (salted, never the address) only serves the per-visitor rate limits."""
    __tablename__ = "site_audits"

    id = Column(Integer, primary_key=True, autoincrement=True)
    token = Column(String, nullable=False, unique=True)
    url = Column(String, nullable=False)
    host = Column(String, nullable=True)
    score = Column(Integer, nullable=True)
    result = Column(JSONB, nullable=False)
    ip_hash = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    email = Column(String, nullable=True)
    email_submitted_at = Column(DateTime(timezone=True), nullable=True)
    emailed_at = Column(DateTime(timezone=True), nullable=True)
    email_error = Column(String, nullable=True)
    # The account signed in on likyly.com when the audit ran (None for a visitor) - migration 0017.
    run_by_email = Column(String, nullable=True)
    run_by_admin = Column(Boolean, nullable=False, default=False, server_default="false")
    # The follow-up email 48 hours after the full report (application/api/audit_followup.py):
    # "sent" | "skipped_catalog" (the address already has a catalog on LIKYLY) | "skipped" | "failed",
    # and "sending" for the seconds it takes.
    followup_status = Column(String, nullable=True)
    followup_at = Column(DateTime(timezone=True), nullable=True)
    followup_error = Column(String, nullable=True)

    __table_args__ = (
        Index("ix_site_audits_ip", "ip_hash", "created_at"),
        Index("ix_site_audits_email", "email"),
        Index("ix_site_audits_created", "created_at"),
        Index("ix_site_audits_followup_due", "email_submitted_at",
              postgresql_where=text("email IS NOT NULL AND followup_status IS NULL")),
    )


class DataSourceModel(Base):
    """A configured, recurring catalog integration ("this is where my catalog comes from"),
    as opposed to the caller-driven one-off writes of PUT /items - see
    application/utils/connectors for the Connector contract this drives and
    application/utils/sync_engine for what actually runs a sync. `product_type` is the
    existing catalog namespace (ProductModel.product_type) this source writes into - a data
    source doesn't introduce a new partitioning concept, it just targets an existing one.
    `credentials_encrypted` is never stored in plaintext - see crypto.py."""
    __tablename__ = "data_sources"

    id = Column(Integer, primary_key=True, autoincrement=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False)
    name = Column(String, nullable=False)
    type = Column(String, nullable=False)  # registry.py's SOURCE_TYPES key
    product_type = Column(String, nullable=False)
    config = Column(JSONB, nullable=False, default=dict)
    credentials_encrypted = Column(String, nullable=True)
    field_mapping = Column(JSONB, nullable=True)
    sync_mode = Column(String, nullable=False)  # "full" | "incremental" | "push"
    schedule = Column(String, nullable=True)  # e.g. "1h", "1d" - null means manual-only
    status = Column(String, nullable=False, default="draft", server_default="draft")
    last_sync_at = Column(DateTime(timezone=True), nullable=True)
    last_success_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(String, nullable=True)
    cursor = Column(JSONB, nullable=True)
    # Per-source shared secret for inbound pushes (webhook/Shopify-webhook types) - hashed the
    # same way as the tenant API keys, never stored raw. Unused by pull connectors.
    push_secret_hash = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("ix_data_sources_client", "client_id"),
    )


class DataSourceSyncRunModel(Base):
    """One row per sync attempt (full/incremental/push) - the metrics + history that
    get_sync_status reads. Never deleted, so a tenant (or a coding agent debugging a failed
    integration) can see exactly what changed run over run."""
    __tablename__ = "data_source_sync_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    data_source_id = Column(Integer, ForeignKey("data_sources.id"), nullable=False)
    mode = Column(String, nullable=False)  # "full" | "incremental" | "push"
    status = Column(String, nullable=False, default="running")  # running|success|partial|failed
    started_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    items_fetched = Column(Integer, nullable=False, default=0)
    items_upserted = Column(Integer, nullable=False, default=0)
    items_deleted = Column(Integer, nullable=False, default=0)
    items_failed = Column(Integer, nullable=False, default=0)
    error_summary = Column(String, nullable=True)

    __table_args__ = (
        Index("ix_data_source_sync_runs_source", "data_source_id", "started_at"),
    )


class DataSourceSyncChangeModel(Base):
    """The change log of a sync run: one row per product it added, updated (with the fields that
    changed), removed or rejected - what the console shows under each sync. Unchanged products
    leave no row. At most SYNC_CHANGES_PER_RUN rows per run (the run's own counts stay exact) and
    kept SYNC_CHANGES_KEEP_DAYS days. Catalog data only, no personal data. Migration 0019."""
    __tablename__ = "data_source_sync_changes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(Integer, ForeignKey("data_source_sync_runs.id"), nullable=False)
    data_source_id = Column(Integer, ForeignKey("data_sources.id"), nullable=False)
    external_id = Column(String, nullable=False)
    title = Column(String, nullable=True)
    action = Column(String(16), nullable=False)  # added | updated | removed | rejected
    fields = Column(JSONB, nullable=True)  # updated: the fields that changed ("price", "stock"...)
    message = Column(String, nullable=True)  # rejected: why
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        Index("ix_data_source_sync_changes_run", "run_id"),
        Index("ix_data_source_sync_changes_source", "data_source_id", "created_at"),
    )


class ClientSiteModel(Base):
    """The sites that call LIKYLY for a workspace: the Origin of browser calls made with its keys
    (scheme + host + port, nothing else - no path, no IP, no visitor data), first and last seen.
    Written at most every 10 minutes per key and origin (app.py's record_integration_middleware),
    for "Connexion au site". Migration 0019."""
    __tablename__ = "client_sites"

    client_id = Column(Integer, ForeignKey("clients.id"), primary_key=True)
    origin = Column(String(255), primary_key=True)
    first_seen_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    last_seen_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)


class DataSourceItemModel(Base):
    """Sync bookkeeping only - never read by the recommendation/event engine. Lets the sync
    engine (a) skip re-upserting a record whose content hasn't changed since it was last seen
    from this specific source, and (b) detect deletions on a full sync (an external_id that
    was tracked here but isn't in the latest full listing is gone upstream). Deliberately a
    separate table from id_map/products - id_map's dense internal ids are used by the ALS
    matrix and must stay on their existing hot path, unaffected by this feature."""
    __tablename__ = "data_source_items"

    data_source_id = Column(Integer, ForeignKey("data_sources.id"), primary_key=True)
    external_id = Column(String, primary_key=True)
    content_hash = Column(String, nullable=False)
    last_seen_run_id = Column(Integer, ForeignKey("data_source_sync_runs.id"), nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


# Context types a Placement can be tagged with - descriptive/analytics grouping, not itself a
# signal-requirement enforcer (a placement's own `signals` says what it actually needs).
PLACEMENT_CONTEXT_TYPES = {
    "product_page", "listing_page", "category_page", "homepage", "cart", "account",
    "content_page", "custom",
}

# The context a caller may send to /placements/{slug}/recommend or .../preview - every key is
# optional unless a placement's own `signals.required` names it.
PLACEMENT_CONTEXT_SIGNALS = {
    "current_item_id", "category_id", "collection_id", "user_id", "anonymous_id",
    "session_id", "cart_item_ids", "exclude_item_ids", "locale", "custom_context",
}

# What a Placement's `strategy` field may be set to - the five real engines
# (recommender.py's rec_content/rec_session/rec_collaborative/rec_hybrid/rec_popular) plus
# "auto" (recommend_auto's own signal-based selection - not a new ML mode, see
# application/api/placement_engine.py). `fallback_strategy` uses the same vocabulary.
PLACEMENT_STRATEGIES = {"auto", "content", "session", "collaborative", "hybrid", "popular"}

PLACEMENT_AUDIENCES = {"all", "anonymous", "identified"}


class RetentionRunModel(Base):
    """One run of the 13-month retention purge (retention.py) - see migration 0008."""
    __tablename__ = "retention_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    trigger = Column(String(16), nullable=False)  # "daily" or "manual"
    triggered_by = Column(String, nullable=True)  # the admin's account id for a manual run
    status = Column(String(16), nullable=False, default="running", server_default="running")
    started_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))
    finished_at = Column(DateTime(timezone=True), nullable=True)
    interactions = Column(Integer, nullable=True)
    recommendations = Column(Integer, nullable=True)
    users = Column(Integer, nullable=True)
    audits = Column(Integer, nullable=True)  # site audits (www.likyly.com/audit) - migration 0018
    error = Column(String, nullable=True)

    __table_args__ = (Index("ix_retention_runs_started_at", "started_at"),)


class PlatformLinkModel(Base):
    """A shop of a commerce platform tied to a workspace by that platform's LIKYLY app - today the
    Shopify app (PUT /integrations/shopify, called by the app's server with its own secret, after
    Shopify authenticated the shop). One shop belongs to one workspace, one workspace has at most
    one shop per platform. See migrations 0010 and 0011 (key_hash: the secret key the app got by
    one-click connection, valid while the shop stays tied)."""
    __tablename__ = "platform_links"

    id = Column(Integer, primary_key=True, autoincrement=True)
    client_id = Column(Integer, ForeignKey("clients.id", ondelete="CASCADE"), nullable=False)
    platform = Column(String(16), nullable=False)  # "shopify"
    external_id = Column(String, nullable=False)  # the shop: "lola-bags.myshopify.com"
    linked_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))
    key_hash = Column(String, nullable=True)
    key_hint = Column(String, nullable=True)

    __table_args__ = (
        Index("uq_platform_links_shop", "platform", "external_id", unique=True),
        Index("uq_platform_links_client", "client_id", "platform", unique=True),
        Index("uq_platform_links_key", "key_hash", unique=True, postgresql_where=text("key_hash IS NOT NULL")),
    )


class CatalogModel(Base):
    """A catalog's name as people read it, next to its identifier (product_type, never renamed),
    and the catalogs created in the console before anything was put in them (migration 0013).
    A product_type with items is a catalog with or without a row here."""
    __tablename__ = "catalogs"

    client_id = Column(Integer, ForeignKey("clients.id", ondelete="CASCADE"), primary_key=True)
    name = Column(String(64), primary_key=True)
    label = Column(String(120), nullable=True)
    # The characteristics that count in this catalog's similarity, with their weight
    # ({"aircraft": 1}) - see attribute_similarity.py. Null: only the texts are compared.
    similarity = Column(JSONB, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))


class PlatformConnectRequestModel(Base):
    """A merchant's "tie this shop to my workspace", approved on likyly.com and claimed once by
    the platform's LIKYLY app (migration 0011). Keyed by the hash of the app's one-time state."""
    __tablename__ = "platform_connect_requests"

    id = Column(Integer, primary_key=True, autoincrement=True)
    platform = Column(String(16), nullable=False)
    state_hash = Column(String, nullable=False, unique=True)
    external_id = Column(String, nullable=False)
    client_id = Column(Integer, ForeignKey("clients.id", ondelete="CASCADE"), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, server_default=text("now()"))
    claimed_at = Column(DateTime(timezone=True), nullable=True)


class PlacementModel(Base):
    """A named, persistent recommendation configuration ("what to recommend, where, in what
    context, with what constraints") - the abstraction a developer configures once (by hand or
    via the MCP admin tools) and the site then calls by `slug` from
    POST /placements/{slug}/recommend, instead of picking a raw strategy endpoint per spot on
    the site. Composite (client_id, slug) primary key, same shape as ClientEventTypeModel's
    (client_id, event_type) - the whole point of a placement is to be referred to by a stable,
    human-chosen string, not an opaque id.

    Orchestration only: every strategy this resolves to is one of the existing
    recommender.py functions, unchanged - see application/api/placement_engine.py."""
    __tablename__ = "placements"

    client_id = Column(Integer, ForeignKey("clients.id"), primary_key=True)
    slug = Column(String, primary_key=True)
    name = Column(String, nullable=False)
    context_type = Column(String, nullable=False, default="custom", server_default="custom")
    # The catalog namespace this placement recommends from - nullable, same "single catalog ->
    # inferred" convention as the rest of the API (see app.py's resolve_catalog) when omitted.
    product_type = Column(String, nullable=True)
    limit = Column(Integer, nullable=False, default=10, server_default="10")
    audience = Column(String, nullable=False, default="all", server_default="all")
    strategy = Column(String, nullable=False, default="auto", server_default="auto")
    # {"required": [...], "optional": [...]} - subset of PLACEMENT_CONTEXT_SIGNALS.
    signals = Column(JSONB, nullable=False, default=dict)
    fallback_strategy = Column(String, nullable=True)
    # Attribute-based inclusion rules: category_in/category_not_in, in_stock_only,
    # include_attributes/exclude_attributes - see application/api/placement_filters.py.
    filters = Column(JSONB, nullable=False, default=dict)
    # Behavioral rules distinct from attribute filtering - currently just exclude_current_item;
    # kept as its own field (not folded into `filters`) per the brief's field list.
    business_rules = Column(JSONB, nullable=False, default=dict)
    # Reserved for a future placement-level tracking override - {} today.
    tracking_configuration = Column(JSONB, nullable=False, default=dict)
    enabled = Column(Boolean, nullable=False, default=True)
    version = Column(Integer, nullable=False, default=1, server_default="1")
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("ix_placements_client", "client_id"),
    )


def init_db():
    from migrate import MIGRATION_LOCK_KEY
    with engine.begin() as conn:
        # Two servers starting together: the second one finds the tables made.
        conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK_KEY})
        Base.metadata.create_all(conn)
    # create_all only creates missing tables - it never alters an existing one, so columns,
    # indexes and backfills added since a database was first created come from the SQL
    # migrations (idempotent, additive, recorded in schema_migrations).
    from migrate import lock_public_tables, run_migrations
    run_migrations(engine)
    # Every table stays out of reach of Supabase's public Data API, the ones just created included.
    # A failure is reported and retried at the next boot: it must not keep the API down.
    try:
        lock_public_tables(engine)
    except SQLAlchemyError:
        logger.exception("The tables could not be closed to Supabase's Data API")


# ---------------------------------------------------------------------------
# Clients (tenants)
# ---------------------------------------------------------------------------

def create_client(name: str) -> tuple[int, str, str]:
    """Returns (client_id, raw_secret_key, raw_public_key). Raw values are only ever
    available here - only their hashes are stored, so show/save them immediately, they
    can't be recovered later."""
    raw_secret_key, raw_public_key = generate_api_key("sk"), generate_api_key("pk")
    with SessionLocal() as session:
        client = ClientModel(
            name=name,
            secret_key_hash=hash_api_key(raw_secret_key), secret_key_hint=key_hint(raw_secret_key), secret_key_rotated_at=utcnow(),
            public_key_hash=hash_api_key(raw_public_key), public_key_hint=key_hint(raw_public_key), public_key_rotated_at=utcnow(),
        )
        session.add(client)
        session.commit()
        client_id = client.id
    seed_default_event_types(client_id)
    return client_id, raw_secret_key, raw_public_key


def ensure_client_id(client_id: int, name: str, plan: str = PLAN_UNLIMITED) -> None:
    """Used only to seed the fixed DEMO_CLIENT_ID row (id must be stable across runs,
    unlike create_client's autoincrement). Only a placeholder secret key is generated -
    the demo's real keys are provisioned separately via create_client.py so they can be
    printed and wired into the demo frontend. Defaults to the unlimited plan since this
    is meant for the demo/showcase client."""
    with SessionLocal() as session:
        # Until this one commits, another server starting at the same moment waits here.
        session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": 7_270_150_095})
        existing = session.get(ClientModel, client_id)
        if existing is not None:
            return
        session.add(ClientModel(
            id=client_id, name=name, plan=plan,
            secret_key_hash=hash_api_key(secrets.token_urlsafe(32)), secret_key_rotated_at=utcnow(),
        ))
        # An explicit id doesn't advance the serial sequence: on a fresh database the very
        # next create_client() would be handed id 1 again and collide with this row.
        session.flush()
        session.execute(text(
            "SELECT setval(pg_get_serial_sequence('clients', 'id'), (SELECT GREATEST(MAX(id), 1) FROM clients))"
        ))
        session.commit()
    seed_default_event_types(client_id)


# ---------------------------------------------------------------------------
# Tenant-defined event types (see EVENT_TIER_WEIGHTS above)
# ---------------------------------------------------------------------------

def _event_type_row_to_dict(row: "ClientEventTypeModel") -> dict:
    # weight is only ever written via get_event_tier_weight(tier), so it always exactly
    # matches one of the three canonical values - safe to reverse-map for display.
    tier = next((t for t, w in EVENT_TIER_WEIGHTS.items() if w == row.weight), DEFAULT_EVENT_TIER)
    return {
        "event_type": row.event_type, "label": row.label, "tier": tier,
        "weight": row.weight, "created_at": row.created_at,
    }


def seed_default_event_types(client_id: int) -> None:
    """Every client starts with the officially supported event types (DEFAULT_EVENT_TYPES).
    "purchase" (fort) and "view" (faible) are the two this system always had, at their
    pre-existing exact weights, so nothing changes for them. A tenant only needs to touch
    this if their vertical needs something else (a reservation, a watch event, ...)."""
    for event_type, label, tier in DEFAULT_EVENT_TYPES:
        upsert_client_event_type(client_id, event_type, label, tier)


def backfill_missing_default_event_types(client_id: int) -> None:
    """Adds whichever DEFAULT_EVENT_TYPES this client doesn't have yet - insert-only, so a type
    the tenant already customized (a different tier) keeps that customization. Exists because
    seed_default_event_types only runs once, at account creation: a client created before
    DEFAULT_EVENT_TYPES grew from its original (purchase, view) to today's six only ever got
    those two, and has no other way to pick up the new ones. Self-heals every list call (see
    get_client_event_types) - the same pattern set_client_contact_email uses - rather than a
    one-off data migration, so it also covers whatever's added to DEFAULT_EVENT_TYPES next.
    Note: this also means deleting one of these six brings it back on the next load - they're
    the vocabulary's baseline, not meant to be permanently removed (only retuned or ignored)."""
    with SessionLocal() as session:
        existing = {
            row[0] for row in session.query(ClientEventTypeModel.event_type).filter_by(client_id=client_id).all()
        }
    for event_type, label, tier in DEFAULT_EVENT_TYPES:
        if event_type not in existing:
            upsert_client_event_type(client_id, event_type, label, tier)


def get_client_event_types(client_id: int) -> list[dict]:
    return hot_cache.get_or_load(("event_types", client_id), lambda: _load_client_event_types(client_id))


def _load_client_event_types(client_id: int) -> list[dict]:
    backfill_missing_default_event_types(client_id)
    with SessionLocal() as session:
        rows = (
            session.query(ClientEventTypeModel)
            .filter_by(client_id=client_id)
            .order_by(ClientEventTypeModel.created_at)
            .all()
        )
        return [_event_type_row_to_dict(r) for r in rows]


def upsert_client_event_type(client_id: int, event_type: str, label: str, tier: str) -> dict:
    weight = get_event_tier_weight(tier)
    with SessionLocal() as session:
        obj = session.get(ClientEventTypeModel, {"client_id": client_id, "event_type": event_type})
        if obj is None:
            obj = ClientEventTypeModel(client_id=client_id, event_type=event_type)
            session.add(obj)
        obj.label = label
        obj.weight = weight
        session.commit()
        hot_cache.drop("event_types", client_id)
        return _event_type_row_to_dict(obj)


def delete_client_event_type(client_id: int, event_type: str) -> bool:
    with SessionLocal() as session:
        obj = session.get(ClientEventTypeModel, {"client_id": client_id, "event_type": event_type})
        if obj is None:
            return False
        session.delete(obj)
        session.commit()
    hot_cache.drop("event_types", client_id)
    return True


def get_client_event_type_weights(client_id: int) -> dict[str, float]:
    """Used by training/popularity code to weight each interaction row by its event
    type. An event_type present in `interactions` but never registered here shouldn't
    normally happen (ingestion auto-registers on first use - see
    record_interaction_event in app.py), but callers should still use dict.get with the
    default-tier weight as a fallback rather than assume every key exists."""
    return {t["event_type"]: t["weight"] for t in get_client_event_types(client_id)}


def get_dominant_event_type(client_id: int) -> Optional[dict]:
    """This client's strongest-tier event type, used to phrase a generic "Populaire (N
    <label>)" explanation in place of the old hardcoded "achats" text - ties broken by
    whichever was registered first (purchase/view are always seeded first, so a client
    that hasn't customized anything gets "purchase" here, same as before this
    generalization)."""
    types = get_client_event_types(client_id)
    if not types:
        return None
    return max(types, key=lambda t: (t["weight"], -t["created_at"].timestamp()))


def secret_key_hashes_for_client(client_id: int) -> list[str]:
    """Every secret key hash of an active workspace: its own, and the ones its platform links
    (the Shopify app's shop) hold - any of them signs a user_token (user_tokens.py)."""
    with SessionLocal() as session:
        client = session.get(ClientModel, client_id)
        if client is None or not client.is_active:
            return []
        hashes = [client.secret_key_hash] if client.secret_key_hash else []
        hashes += [row[0] for row in session.query(SecretKeyModel.key_hash).filter(
            SecretKeyModel.client_id == client_id, SecretKeyModel.revoked_at.is_(None)).order_by(SecretKeyModel.id).all()]
        hashes += [row[0] for row in session.query(PlatformLinkModel.key_hash).filter(
            PlatformLinkModel.client_id == client_id, PlatformLinkModel.key_hash.isnot(None)).all()]
        return hashes


def get_user_token_policy(client_id: int) -> dict[str, Any]:
    with SessionLocal() as session:
        client = session.get(ClientModel, client_id)
        if client is None:
            return {"required": False, "signed_since": None}
        return {"required": bool(client.require_user_token), "signed_since": client.user_tokens_since}


def mark_user_tokens_seen(client_id: int) -> None:
    with SessionLocal() as session:
        session.execute(text("UPDATE clients SET user_tokens_since = now() WHERE id = :id AND user_tokens_since IS NULL"), {"id": client_id})
        session.commit()


def set_require_user_token(client_id: int, required: bool) -> None:
    with SessionLocal() as session:
        session.execute(text("UPDATE clients SET require_user_token = :r WHERE id = :id"), {"id": client_id, "r": required})
        session.commit()


def get_client_and_scope_by_api_key(raw_key: str) -> Optional[tuple[int, str]]:
    """Resolves a raw X-API-Key to (client_id, scope), scope being "secret" (full
    access) or "public" (restricted - see PUBLIC_SCOPE_PATHS in app.py). Checked as two
    separate lookups rather than one query with an OR, since a client's two keys are
    independent unique values that can each be rotated on their own schedule."""
    key_hash = hash_api_key(raw_key)
    # Read on every call, so kept a minute; whatever stops a key drops them all at once
    # (api_keys_changed). A key that doesn't work is never kept: it may be created next.
    found = hot_cache.get_or_load(("api_key", key_hash), lambda: _load_client_and_scope(key_hash))
    if found is None:
        hot_cache.forget(("api_key", key_hash))
    return found


def api_keys_changed() -> None:
    """After every committed write that stops a key or a workspace: it is refused from the next call."""
    hot_cache.drop("api_key")


def _load_client_and_scope(key_hash: str) -> Optional[tuple[int, str]]:
    with SessionLocal() as session:
        client = session.query(ClientModel).filter_by(secret_key_hash=key_hash, is_active=True).first()
        if client:
            return client.id, "secret"
        client = session.query(ClientModel).filter_by(public_key_hash=key_hash, is_active=True).first()
        if client:
            return client.id, "public"
        site_key = (
            session.query(PublicKeyModel)
            .join(ClientModel, ClientModel.id == PublicKeyModel.client_id)
            .filter(PublicKeyModel.key_hash == key_hash, PublicKeyModel.revoked_at.is_(None), ClientModel.is_active.is_(True))
            .first()
        )
        if site_key:
            _touch_public_key(session, site_key.id)
            return site_key.client_id, "public"
        secret = (
            session.query(SecretKeyModel)
            .join(ClientModel, ClientModel.id == SecretKeyModel.client_id)
            .filter(SecretKeyModel.key_hash == key_hash, SecretKeyModel.revoked_at.is_(None), ClientModel.is_active.is_(True))
            .first()
        )
        if secret:
            _touch_key_row(session, SecretKeyModel, secret.id)
            return secret.client_id, "secret"
        # The secret key a platform's LIKYLY app got for its shop: valid while the shop is tied.
        link = (
            session.query(PlatformLinkModel)
            .join(ClientModel, ClientModel.id == PlatformLinkModel.client_id)
            .filter(PlatformLinkModel.key_hash == key_hash, ClientModel.is_active.is_(True))
            .first()
        )
        if link:
            return link.client_id, "secret"
        return None


# A site key's last_used_at is written at most once a minute per key - it is looked up on
# every storefront request (recommend, each event), the debounce keeps that a read.
_public_key_last_used: dict[tuple[str, int], datetime] = {}


def _touch_public_key(session, key_id: int) -> None:
    _touch_key_row(session, PublicKeyModel, key_id)


def _touch_key_row(session, model, key_id: int) -> None:
    now = utcnow()
    last = _public_key_last_used.get((model.__tablename__, key_id))
    if last is not None and (now - last).total_seconds() < _LAST_USED_DEBOUNCE_SECONDS:
        return
    _public_key_last_used[(model.__tablename__, key_id)] = now
    session.query(model).filter_by(id=key_id).update({"last_used_at": now})
    session.commit()


def get_client_plan(client_id: int) -> str:
    """Used at every quota enforcement site instead of the old `client_id ==
    DEMO_CLIENT_ID` check - falls back to the free plan if the client row is somehow
    gone, same fail-closed reasoning as get_plan_limits()."""
    return hot_cache.get_or_load(("plan", client_id), lambda: _load_client_plan(client_id))


def _load_client_plan(client_id: int) -> str:
    with SessionLocal() as session:
        client = session.get(ClientModel, client_id)
        return client.plan if client else PLAN_FREE


def set_client_plan(client_id: int, plan: str) -> bool:
    with SessionLocal() as session:
        result = session.query(ClientModel).filter_by(id=client_id).update({"plan": plan})
        session.commit()
    hot_cache.drop("plan", client_id)
    return result > 0


def get_client_limits(client_id: int) -> dict[str, Optional[int]]:
    """This account's own limits: its plan's, with the product limit it signed up with when it was
    opened before the plans had one (PRODUCT_LIMITS_SINCE)."""
    limits = dict(get_plan_limits(get_client_plan(client_id)))
    opened = hot_cache.get_or_load(("opened", client_id), lambda: _load_client_created_at(client_id))
    if limits["product_limit"] is not None and opened is not None and opened < PRODUCT_LIMITS_SINCE:
        limits["product_limit"] = max(limits["product_limit"], EARLIER_PRODUCT_LIMIT)
    return channel_limits(limits, is_shopify_client(client_id))


def is_shopify_client(client_id: int) -> bool:
    """Whether the LIKYLY app for Shopify ties a shop to this workspace (kept, dropped when a link
    changes: link_platform_shop / unlink_platform_shop)."""
    return hot_cache.get_or_load(("shopify", client_id), lambda: get_platform_link(client_id, "shopify") is not None)


def channel_limits(limits: dict[str, Optional[int]], shopify: bool) -> dict[str, Optional[int]]:
    """A plan is not measured the same way on every channel (decided 2026-12-31). A shop tied by the
    LIKYLY app for Shopify is measured by its orders a month, as the recommendation apps of the
    Shopify App Store do (Wiser, LimeSpot, Rebuy: none caps the catalog), and keeps its whole catalog:
    the app sends every order. Everywhere else (WordPress, PrestaShop, Magento, SDKs, API) LIKYLY only
    sees the purchases the site chooses to send: the products set the plans apart, no order limit."""
    limits = dict(limits)
    if shopify:
        if limits["product_limit"] is not None:
            limits["product_limit"] = max(limits["product_limit"], EARLIER_PRODUCT_LIMIT)
    else:
        limits["monthly_order_limit"] = None
    return limits


def _load_client_created_at(client_id: int) -> Optional[datetime]:
    with SessionLocal() as session:
        client = session.get(ClientModel, client_id)
        return client.created_at if client else None


# Debounces last_used_at writes so a busy client doesn't cause one on every single
# request - refreshed at most once per this many seconds per client.
_LAST_USED_DEBOUNCE_SECONDS = 60


# Calls counted since the last write, per (workspace, UTC day). Counting each call in PostgreSQL
# was a write per page view; they are added up here and written every USAGE_FLUSH_SECONDS.
USAGE_FLUSH_SECONDS = float(os.environ.get("LIKYLY_USAGE_FLUSH_SECONDS", "30"))
_usage_lock = threading.Lock()
_usage_pending: dict[tuple[int, Any], int] = {}
_usage_written_at = 0.0


def touch_client_usage(client_id: int) -> None:
    """Called (as a background task, off the request's critical path - see
    get_current_client_id) on every authenticated recsys API request: counts it for today, so
    /admin can show real "is this key alive" and volume-over-time signals. Written in groups
    (flush_client_usage), at most USAGE_FLUSH_SECONDS late."""
    with _usage_lock:
        day = (client_id, utcnow().date())
        _usage_pending[day] = _usage_pending.get(day, 0) + 1
        due = time.monotonic() - _usage_written_at >= USAGE_FLUSH_SECONDS
    if due:
        flush_client_usage()


def flush_client_usage() -> None:
    """Writes the calls counted so far, and last_used_at. Also run by usage_flusher and at exit."""
    global _usage_written_at
    with _usage_lock:
        pending = dict(_usage_pending)
        _usage_pending.clear()
        _usage_written_at = time.monotonic()
    if not pending:
        return
    try:
        with SessionLocal() as session:
            for (client_id, day), calls in sorted(pending.items()):
                session.execute(
                    text("""
                        INSERT INTO api_usage_daily (client_id, date, request_count)
                        SELECT :client_id, :date, :calls WHERE EXISTS (SELECT 1 FROM clients WHERE id = :client_id)
                        ON CONFLICT (client_id, date)
                        DO UPDATE SET request_count = api_usage_daily.request_count + :calls
                    """),
                    {"client_id": client_id, "date": day, "calls": calls},
                )
            for client_id in sorted({c for c, _ in pending}):
                session.query(ClientModel).filter_by(id=client_id).update({"last_used_at": utcnow()})
            session.commit()
    except Exception:
        with _usage_lock:  # not written: counted again with the next ones
            for day, calls in pending.items():
                _usage_pending[day] = _usage_pending.get(day, 0) + calls
        raise


def start_usage_flusher() -> threading.Thread:
    """Writes the last calls of a quiet spell, which no later call would (app.py's __main__)."""
    def loop() -> None:
        while True:
            time.sleep(USAGE_FLUSH_SECONDS)
            try:
                flush_client_usage()
            except Exception as error:
                logger.error("API usage not written, kept for the next round: %s", error)
    atexit.register(flush_client_usage)
    thread = threading.Thread(target=loop, name="usage-flusher", daemon=True)
    thread.start()
    return thread


# Extra per-workspace figures for the back-office lists (correlated subqueries: a handful of
# workspaces, and each one hits an index on client_id).
_ADMIN_EXTRA_COLUMNS = """
                c.display_name, c.supabase_user_id,
                COALESCE((SELECT SUM(request_count) FROM api_usage_daily
                          WHERE client_id = c.id AND date >= CURRENT_DATE - 30), 0) AS requests_30d,
                (SELECT COUNT(*) FROM products WHERE client_id = c.id) AS item_count,
                (SELECT COUNT(DISTINCT product_type) FROM products WHERE client_id = c.id) AS catalog_count,
                (SELECT COUNT(*) FROM data_sources WHERE client_id = c.id) AS data_source_count,
                (SELECT COUNT(*) FROM placements WHERE client_id = c.id) AS placement_count,
                COALESCE((SELECT array_agg(agent ORDER BY last_seen_at DESC) FROM client_integrations
                          WHERE client_id = c.id), ARRAY[]::varchar[]) AS integrations,
                (SELECT external_id FROM platform_links
                 WHERE client_id = c.id AND platform = 'shopify') AS shopify_shop"""


def list_all_clients_with_usage() -> list[dict]:
    """Admin-only view: every client, when created, when last used, and total request
    volume (sum across api_usage_daily) - the whole point of tracking any of this."""
    with SessionLocal() as session:
        rows = session.execute(text(f"""
            SELECT
                c.id, c.name, c.contact_email, c.is_active, c.created_at, c.last_used_at, c.plan,
                c.supabase_user_id IS NOT NULL AS is_self_service,
                c.secret_key_hash IS NOT NULL AS has_secret_key, c.secret_key_rotated_at,
                c.public_key_hash IS NOT NULL AS has_public_key, c.public_key_rotated_at,
                COALESCE(SUM(u.request_count), 0) AS total_requests,
                {_ADMIN_EXTRA_COLUMNS}
            FROM clients c
            LEFT JOIN api_usage_daily u ON u.client_id = c.id
            GROUP BY c.id
            ORDER BY c.created_at DESC
        """)).mappings().all()
        return [dict(r) for r in rows]


def get_client_admin_row(client_id: int) -> Optional[dict]:
    """Same shape as one row of list_all_clients_with_usage(), scoped to a single client -
    used by the admin detail panel and by the admin regenerate/rename endpoints, which
    need the freshly-updated row without re-fetching the whole client list."""
    with SessionLocal() as session:
        row = session.execute(text(f"""
            SELECT
                c.id, c.name, c.contact_email, c.is_active, c.created_at, c.last_used_at, c.plan,
                c.supabase_user_id IS NOT NULL AS is_self_service,
                c.secret_key_hash IS NOT NULL AS has_secret_key, c.secret_key_rotated_at,
                c.public_key_hash IS NOT NULL AS has_public_key, c.public_key_rotated_at,
                COALESCE((SELECT SUM(request_count) FROM api_usage_daily WHERE client_id = c.id), 0) AS total_requests,
                {_ADMIN_EXTRA_COLUMNS}
            FROM clients c
            WHERE c.id = :client_id
        """), {"client_id": client_id}).mappings().first()
        return dict(row) if row else None


def set_client_display_name(client_id: int, display_name: str) -> bool:
    with SessionLocal() as session:
        result = session.query(ClientModel).filter_by(id=client_id).update({"display_name": display_name})
        session.commit()
        return result > 0


def rename_client(client_id: int, name: str) -> bool:
    with SessionLocal() as session:
        result = session.query(ClientModel).filter_by(id=client_id).update({"name": name})
        session.commit()
        return result > 0


def get_client_usage_by_day(client_id: int, days: int = 30) -> list[dict]:
    with SessionLocal() as session:
        rows = session.execute(
            text("""
                SELECT date, request_count FROM api_usage_daily
                WHERE client_id = :client_id AND date >= CURRENT_DATE - :days
                ORDER BY date
            """),
            {"client_id": client_id, "days": days},
        ).mappings().all()
        return [dict(r) for r in rows]


def get_client_by_supabase_user_id(supabase_user_id: str) -> Optional[dict]:
    """The account's *primary* workspace - the oldest one, stable regardless of how many
    others it may since have gained (see list_clients_by_supabase_user_id). Used to
    bootstrap a brand-new account (POST /clients/me) and as the default workspace when a
    dashboard call doesn't specify X-Workspace-Id."""
    with SessionLocal() as session:
        client = (
            session.query(ClientModel)
            .filter_by(supabase_user_id=supabase_user_id)
            .order_by(ClientModel.created_at.asc())
            .first()
        )
        if client is None:
            return None
        return {
            "id": client.id, "name": client.name, "display_name": client.display_name,
            "secret_key_hint": client.secret_key_hint, "public_key_hint": client.public_key_hint,
            "has_public_key": client.public_key_hash is not None,
            "secret_key_rotated_at": client.secret_key_rotated_at,
            "public_key_rotated_at": client.public_key_rotated_at,
            "read_only": bool(client.read_only),
        }


def link_platform_shop(client_id: int, platform: str, external_id: str) -> dict:
    """Ties the shop to this workspace: a shop linked to another workspace moves here (the
    merchant reconnected with another account), and this workspace's previous shop on the
    platform, if any, is let go."""
    with SessionLocal() as session:
        same = session.query(PlatformLinkModel).filter_by(client_id=client_id, platform=platform, external_id=external_id).first()
        if same:  # already tied here: kept as it is (with the key the app got by connection)
            return {"shop": same.external_id, "linked_at": same.linked_at}
        session.query(PlatformLinkModel).filter(
            PlatformLinkModel.platform == platform,
            or_(PlatformLinkModel.external_id == external_id, PlatformLinkModel.client_id == client_id),
        ).delete(synchronize_session=False)
        link = PlatformLinkModel(client_id=client_id, platform=platform, external_id=external_id)
        session.add(link)
        session.commit()
        api_keys_changed()
        hot_cache.drop("shopify")  # the shop may have left another workspace
        return {"shop": link.external_id, "linked_at": link.linked_at}


# How long a merchant's approval waits for the app to claim it.
PLATFORM_CONNECT_TTL = timedelta(minutes=30)


def approve_platform_connect(client_id: int, platform: str, external_id: str, state: str) -> None:
    """The signed-in merchant ties `external_id` to this workspace, for the app that made `state`.
    Approving the same state again (another workspace picked) replaces it until it is claimed."""
    state_hash = hash_api_key(state)
    with SessionLocal() as session:
        row = session.query(PlatformConnectRequestModel).filter_by(state_hash=state_hash).first()
        if row and row.claimed_at is not None:
            raise ValueError("This connection was already completed: start it again from the app")
        if row is None:
            row = PlatformConnectRequestModel(platform=platform, state_hash=state_hash, external_id=external_id, client_id=client_id)
            session.add(row)
        else:
            row.client_id, row.external_id, row.created_at = client_id, external_id, utcnow()
        session.commit()


def claim_platform_connect(platform: str, external_id: str, state: str) -> Optional[dict]:
    """The app's side: None while the merchant hasn't approved (or the state is unknown, expired,
    already used, or for another shop); else the shop is tied to the workspace and gets a public
    key and a secret key of its own - {client_id, public_key, secret_key, workspace}. Once."""
    state_hash = hash_api_key(state)
    with SessionLocal() as session:
        row = session.query(PlatformConnectRequestModel).filter_by(state_hash=state_hash, platform=platform).with_for_update().first()
        if (
            row is None or row.claimed_at is not None or row.external_id != external_id
            or row.created_at < utcnow() - PLATFORM_CONNECT_TTL
        ):
            return None
        row.claimed_at = utcnow()
        client_id = row.client_id
        client = session.get(ClientModel, client_id)
        workspace = (client.display_name or client.name) if client else None
        session.commit()
        api_keys_changed()
    name = f"{platform.capitalize()} · {external_id}"
    # The previous keys this shop got by connection make way for the new ones.
    with SessionLocal() as session:
        session.query(PublicKeyModel).filter_by(client_id=client_id, name=name, revoked_at=None).update({"revoked_at": utcnow()})
        session.commit()
        api_keys_changed()
    _, public_key = create_site_public_key(client_id, name, enforce_limit=False)
    secret_key = generate_api_key("sk")
    link_platform_shop(client_id, platform, external_id)
    with SessionLocal() as session:
        session.query(PlatformLinkModel).filter_by(client_id=client_id, platform=platform, external_id=external_id).update(
            {"key_hash": hash_api_key(secret_key), "key_hint": key_hint(secret_key)}
        )
        session.commit()
        api_keys_changed()
    return {
        "client_id": client_id, "public_key": public_key, "secret_key": secret_key,
        "workspace": workspace,
    }


def get_platform_link(client_id: int, platform: str) -> Optional[dict]:
    with SessionLocal() as session:
        link = session.query(PlatformLinkModel).filter_by(client_id=client_id, platform=platform).first()
        return {"shop": link.external_id, "linked_at": link.linked_at} if link else None


def unlink_platform_shop(client_id: int, platform: str) -> bool:
    with SessionLocal() as session:
        deleted = session.query(PlatformLinkModel).filter_by(client_id=client_id, platform=platform).delete()
        session.commit()
        api_keys_changed()
        hot_cache.drop("shopify", client_id)
        return deleted > 0


def get_client_self_by_id(client_id: int) -> Optional[dict]:
    """Same shape as get_client_by_supabase_user_id, keyed by id instead - for every
    self-service route once it has already resolved *which* of the account's workspaces
    a call is about (see app.py's get_my_client_id / _resolve_my_client_id), rather than
    always looking up the primary one again by supabase_user_id."""
    with SessionLocal() as session:
        client = session.get(ClientModel, client_id)
        if client is None:
            return None
        return {
            "id": client.id, "name": client.name, "display_name": client.display_name,
            "secret_key_hint": client.secret_key_hint, "public_key_hint": client.public_key_hint,
            "has_public_key": client.public_key_hash is not None,
            "secret_key_rotated_at": client.secret_key_rotated_at,
            "public_key_rotated_at": client.public_key_rotated_at,
            "created_at": client.created_at,
            "shopify_shop": (get_platform_link(client.id, "shopify") or {}).get("shop"),
            "read_only": bool(client.read_only),
        }


def list_clients_by_supabase_user_id(supabase_user_id: str) -> list[dict]:
    """Every workspace this account owns, oldest first (index [0] is always the primary
    workspace get_client_by_supabase_user_id returns) - GET /clients/me/workspaces, and
    what app.py's get_my_client_id dependency validates X-Workspace-Id against."""
    with SessionLocal() as session:
        clients = (
            session.query(ClientModel)
            .filter_by(supabase_user_id=supabase_user_id)
            .order_by(ClientModel.created_at.asc())
            .all()
        )
        return [
            {
                "id": c.id, "name": c.name, "display_name": c.display_name,
                "plan": c.plan, "is_active": c.is_active, "created_at": c.created_at,
                "read_only": bool(c.read_only),
            }
            for c in clients
        ]


def read_only_supabase_user_ids() -> set[str]:
    """The accounts that own a read-only workspace (the demo): every change they make is refused."""
    with SessionLocal() as session:
        rows = session.query(ClientModel.supabase_user_id).filter(
            ClientModel.read_only.is_(True), ClientModel.supabase_user_id.isnot(None),
        ).distinct().all()
        return {row[0] for row in rows}


def set_client_read_only(client_id: int, read_only: bool) -> bool:
    with SessionLocal() as session:
        result = session.query(ClientModel).filter_by(id=client_id).update({"read_only": read_only})
        session.commit()
        return result > 0


def get_client_contact_email(client_id: int) -> Optional[str]:
    with SessionLocal() as session:
        client = session.get(ClientModel, client_id)
        return client.contact_email if client else None


def set_client_contact_email(client_id: int, email: Optional[str]) -> None:
    """Keeps clients.contact_email in sync with the Supabase account's current email -
    called on every self-service /clients/me call (see get_or_create_my_client), not
    just at creation, so it self-heals for rows created before this field existed and
    stays correct if the account's email ever changes."""
    if not email:
        return
    with SessionLocal() as session:
        session.query(ClientModel).filter_by(id=client_id).update({"contact_email": email})
        session.commit()


def create_client_for_supabase_user(name: str, supabase_user_id: str, email: Optional[str] = None) -> tuple[int, str, str]:
    """Same contract as create_client() - the raw keys are only ever available here."""
    raw_secret_key, raw_public_key = generate_api_key("sk"), generate_api_key("pk")
    with SessionLocal() as session:
        client = ClientModel(
            name=name,
            secret_key_hash=hash_api_key(raw_secret_key), secret_key_hint=key_hint(raw_secret_key), secret_key_rotated_at=utcnow(),
            public_key_hash=hash_api_key(raw_public_key), public_key_hint=key_hint(raw_public_key), public_key_rotated_at=utcnow(),
            supabase_user_id=supabase_user_id, contact_email=email,
        )
        session.add(client)
        session.commit()
        client_id = client.id
    seed_default_event_types(client_id)
    return client_id, raw_secret_key, raw_public_key


def regenerate_secret_key(client_id: int) -> str:
    """Invalidates the current secret key and issues a new one - the only way to recover
    from a lost key, since the raw value is never stored (only its hash)."""
    raw_key = generate_api_key("sk")
    with SessionLocal() as session:
        session.query(ClientModel).filter_by(id=client_id).update({
            "secret_key_hash": hash_api_key(raw_key), "secret_key_hint": key_hint(raw_key), "secret_key_rotated_at": utcnow(),
        })
        session.commit()
        api_keys_changed()
    return raw_key


def regenerate_public_key(client_id: int) -> str:
    """Same as regenerate_secret_key, for the restricted public key - independent
    rotation, since the two keys are meant to live in different places (server env vs.
    client-side JS) with different exposure risk."""
    raw_key = generate_api_key("pk")
    with SessionLocal() as session:
        session.query(ClientModel).filter_by(id=client_id).update({
            "public_key_hash": hash_api_key(raw_key), "public_key_hint": key_hint(raw_key), "public_key_rotated_at": utcnow(),
        })
        session.commit()
        api_keys_changed()
    return raw_key


# ---------------------------------------------------------------------------
# Admin operations: revoke/disable/delete - all destructive and gated behind
# get_current_admin_user_id in app.py, never reachable from the self-service endpoints.
# ---------------------------------------------------------------------------

def revoke_secret_key(client_id: int) -> None:
    """Kills the current secret key with no replacement - unlike regenerate_secret_key,
    there's no raw value to hand back here (this is called by an admin, not the client
    who'd actually use it), so the point is purely to cut off access immediately (e.g.
    incident response on a leaked key). The client can self-serve a new one afterwards
    from their own account page."""
    with SessionLocal() as session:
        session.query(ClientModel).filter_by(id=client_id).update({"secret_key_hash": None, "secret_key_hint": None})
        session.commit()
        api_keys_changed()


def revoke_public_key(client_id: int) -> None:
    """Same as revoke_secret_key, for the restricted public key."""
    with SessionLocal() as session:
        session.query(ClientModel).filter_by(id=client_id).update({"public_key_hash": None, "public_key_hint": None})
        session.commit()
        api_keys_changed()


def set_client_active(client_id: int, is_active: bool) -> bool:
    """Suspends or restores a client - immediately blocks (or restores) both keys at
    once, since get_client_and_scope_by_api_key requires is_active=True regardless of
    which key matched. Returns False if the client doesn't exist."""
    with SessionLocal() as session:
        result = session.query(ClientModel).filter_by(id=client_id).update({"is_active": is_active})
        session.commit()
        api_keys_changed()
        return result > 0


def delete_client(client_id: int) -> bool:
    """Permanently deletes a client and everything scoped to it (catalog, users,
    interactions, id mappings, recommendation traces, model version history, usage counters,
    event type definitions, developer keys, data sources and their sync history, placements) -
    there is no undo. Rows are
    deleted table-by-table in application code rather than via an ON DELETE CASCADE
    constraint, so the full blast radius stays visible here instead of hidden in a
    schema-level constraint. Trained model artifact files on disk (model_versions.
    file_path) are not deleted - orphaned but harmless. Returns False if the client
    doesn't exist."""
    write_waiting_events()
    with SessionLocal() as session:
        client = session.get(ClientModel, client_id)
        if client is None:
            return False
        session.query(ApiUsageDailyModel).filter_by(client_id=client_id).delete()
        session.query(InteractionModel).filter_by(client_id=client_id).delete()
        session.query(ProductModel).filter_by(client_id=client_id).delete()
        session.query(UserModel).filter_by(client_id=client_id).delete()
        session.query(StoredFileModel).filter_by(client_id=client_id).delete()
        session.query(ModelVersionModel).filter_by(client_id=client_id).delete()
        session.query(ClientEventTypeModel).filter_by(client_id=client_id).delete()
        session.query(IdMapModel).filter_by(client_id=client_id).delete()
        session.query(RecommendationModel).filter_by(client_id=client_id).delete()
        session.query(DeveloperKeyModel).filter_by(client_id=client_id).delete()
        session.query(PublicKeyModel).filter_by(client_id=client_id).delete()
        session.query(SecretKeyModel).filter_by(client_id=client_id).delete()
        session.query(OAuthWorkspaceGrantModel).filter_by(client_id=client_id).delete()
        session.query(PlacementModel).filter_by(client_id=client_id).delete()
        session.query(ClientIntegrationModel).filter_by(client_id=client_id).delete()
        session.query(UpgradeRequestModel).filter_by(client_id=client_id).delete()
        session.query(ClientSiteModel).filter_by(client_id=client_id).delete()
        source_ids = [
            row.id for row in session.query(DataSourceModel.id).filter_by(client_id=client_id).all()
        ]
        if source_ids:
            run_ids = [
                row.id for row in session.query(DataSourceSyncRunModel.id)
                .filter(DataSourceSyncRunModel.data_source_id.in_(source_ids)).all()
            ]
            session.query(DataSourceItemModel).filter(DataSourceItemModel.data_source_id.in_(source_ids)).delete(synchronize_session=False)
            session.query(DataSourceSyncChangeModel).filter(DataSourceSyncChangeModel.data_source_id.in_(source_ids)).delete(synchronize_session=False)
            if run_ids:
                session.query(DataSourceSyncRunModel).filter(DataSourceSyncRunModel.id.in_(run_ids)).delete(synchronize_session=False)
            session.query(DataSourceModel).filter(DataSourceModel.id.in_(source_ids)).delete(synchronize_session=False)
        session.delete(client)
        session.commit()
        api_keys_changed()
    hot_cache.drop_client(client_id)
    catalog_copy.forget_client(client_id)
    return True


# ---------------------------------------------------------------------------
# Reads (return plain pandas DataFrames so the rest of the pipeline, written
# against pandas, doesn't need to change)
# ---------------------------------------------------------------------------

# What the dashboard's catalog browser (and any future caller) can sort a page by - a fixed,
# server-side allowlist rather than an arbitrary column name from the query string, so a request
# can never sort by something like `embedding` or reach a column that doesn't exist.
ITEM_SORT_COLUMNS = {
    "updated_at": ProductModel.updated_at, "title": ProductModel.title, "price": ProductModel.price,
}
DEFAULT_ITEM_SORT = "-updated_at"


def _item_sort_clause(sort: str):
    descending = sort.startswith("-")
    column = ITEM_SORT_COLUMNS.get(sort[1:] if descending else sort)
    if column is None:
        column = ITEM_SORT_COLUMNS[DEFAULT_ITEM_SORT.lstrip("-")]
        descending = DEFAULT_ITEM_SORT.startswith("-")
    # NULLS LAST regardless of direction: a row missing the sort field (e.g. no price) reads as
    # "unknown", not as smaller than every priced row - sorting price ascending would otherwise
    # put every unpriced item first.
    ordered = column.desc() if descending else column.asc()
    return ordered.nulls_last(), ProductModel.work_id


def _catalog_version_key(client_id: int, product_type: str) -> str:
    return f"{shared_store.PREFIX}catver:{client_id}:{product_type}"


def catalog_version(client_id: int, product_type: str) -> Optional[str]:
    """A token renewed by every write to this catalog, shared by every process through Redis (one
    local read, well under a millisecond). None without Redis. Random, not a counter: a Redis
    restarted empty must not come back to a value already seen."""
    name = _catalog_version_key(client_id, product_type)
    found = shared_store.run(lambda c: c.get(name), None)
    if found is None and shared_store.enabled():
        def first(c: Any) -> Any:
            c.set(name, secrets.token_hex(8), nx=True)
            return c.get(name)
        found = shared_store.run(first, None)
    return found.decode() if isinstance(found, bytes) else found


def catalog_written(client_id: int, product_type: str) -> None:
    """After every committed write to a catalog: what is kept of it is dropped here, and ignored
    by the other processes."""
    hot_cache.drop("products", client_id, product_type)
    shared_store.run(lambda c: c.set(_catalog_version_key(client_id, product_type), secrets.token_hex(8)), None)


def catalog_cached(client_id: int, product_type: str, name: tuple, load: Any, *, copied: bool = True) -> Any:
    """hot_cache for what only depends on the catalog: kept until the catalog is written. Without
    Redis there is no version to check, so it is kept a minute only."""
    version = catalog_version(client_id, product_type)
    return hot_cache.get_or_load(
        ("products", client_id, product_type, *name), load, version=version, copied=copied,
        ttl=hot_cache.CATALOG_TTL_SECONDS if version is not None else hot_cache.TTL_SECONDS,
    )


class _CatalogIndex:
    """The catalog's ids both ways and its properties: what presenting items needs. Read only."""

    def __init__(self, external: dict[int, str], properties: dict[int, Optional[dict]]):
        self.external = external
        self.internal = {e: i for i, e in external.items()}
        self.properties = properties


@contextlib.contextmanager
def _snapshot():
    """A connection whose reads all see the same moment."""
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
        yield conn


def _catalog(client_id: int, product_type: str) -> catalog_copy.CatalogCopy:
    """The whole catalog, without its vectors. A written product costs that product, not the
    catalog (catalog_copy.py). Shared: only read it."""
    return catalog_cached(
        client_id, product_type, ("copy",), lambda: catalog_copy.refresh(_snapshot, client_id, product_type), copied=False,
    )


def _catalog_index(client_id: int, product_type: str) -> _CatalogIndex:
    def load() -> _CatalogIndex:
        rows = _catalog(client_id, product_type).rows
        return _CatalogIndex(
            {w: r[catalog_copy.EXTERNAL_ID] for w, r in rows.items() if r[catalog_copy.EXTERNAL_ID] is not None},
            {w: r[catalog_copy.PROPERTIES] for w, r in rows.items()},
        )
    return catalog_cached(client_id, product_type, ("index",), load, copied=False)


def _known_catalog_index(client_id: int, product_type: str) -> Optional[_CatalogIndex]:
    """The index if it is already in memory: an event must not load a whole catalog for one id."""
    return hot_cache.peek(("products", client_id, product_type, "index"), version=catalog_version(client_id, product_type))


# Ids already looked up, per catalog: an id never changes meaning while its catalog isn't written.
MAX_SEEN_IDS = 20_000


def _seen_ids(client_id: int, product_type: str, kind: str) -> dict[str, int]:
    seen = catalog_cached(client_id, product_type, ("ids", kind), dict, copied=False)
    if len(seen) > MAX_SEEN_IDS:
        seen.clear()
    return seen


_PRODUCT_COLUMNS = ["work_id", *catalog_copy.FIELDS]


def _all_products(client_id: int, product_type: str) -> pd.DataFrame:
    """_fetch_products' whole catalog, in the same (default) order, from the copy."""
    rows = sorted(_catalog(client_id, product_type).rows.items(), key=lambda kv: (-kv[1][catalog_copy.STAMP], kv[0]))
    first, last = catalog_copy.EXTERNAL_ID + 1, catalog_copy.PROPERTIES
    return pd.DataFrame.from_records([(w, *r[first:last]) for w, r in rows], columns=_PRODUCT_COLUMNS, coerce_float=True)


def fetch_products(
    product_type: str,
    work_id: Optional[int] = None,
    count: Optional[int] = None,
    client_id: int = DEMO_CLIENT_ID,
    offset: Optional[int] = None,
    search: Optional[str] = None,
    sort: str = DEFAULT_ITEM_SORT,
) -> pd.DataFrame:
    if work_id is None and count is None and not offset and not search and sort == DEFAULT_ITEM_SORT:
        # The whole catalog, read several times by every recommendation call: see hot_cache.py.
        return catalog_cached(
            client_id, product_type, (), lambda: _all_products(client_id, product_type),
        )
    return _fetch_products(product_type, work_id, count, client_id, offset, search, sort)


def _fetch_products(
    product_type: str,
    work_id: Optional[int],
    count: Optional[int],
    client_id: int,
    offset: Optional[int],
    search: Optional[str],
    sort: str,
) -> pd.DataFrame:
    # Only the columns returned, never select(ProductModel): the embedding alone is ~4.5 KB a row,
    # and the database's outgoing traffic is metered (Supabase quota exceeded in December 2026).
    columns = _PRODUCT_COLUMNS
    query = select(*(getattr(ProductModel, c) for c in columns)).where(
        ProductModel.client_id == client_id,
        ProductModel.product_type == product_type,
    )
    if work_id is not None:
        query = query.where(ProductModel.work_id == work_id)
    if search:
        needle = f"%{search.strip()}%"
        query = query.where(or_(ProductModel.title.ilike(needle), ProductModel.description.ilike(needle)))
    query = query.order_by(*_item_sort_clause(sort))
    if offset:
        query = query.offset(offset)
    if count is not None:
        query = query.limit(count)

    with engine.connect() as conn:
        df = pd.read_sql(query, conn)

    return df[columns] if not df.empty else pd.DataFrame(columns=columns)


def fetch_users(
    product_type: str,
    user_id: Optional[int] = None,
    count: Optional[int] = None,
    client_id: int = DEMO_CLIENT_ID,
    offset: Optional[int] = None,
) -> pd.DataFrame:
    query = select(UserModel).where(
        UserModel.client_id == client_id,
        UserModel.product_type == product_type,
    )
    if user_id is not None:
        query = query.where(UserModel.user_id == user_id)
    query = query.order_by(UserModel.user_id)
    if offset:
        query = query.offset(offset)
    if count is not None:
        query = query.limit(count)

    with engine.connect() as conn:
        df = pd.read_sql(query, conn)

    columns = ["user_id", "user_gender", "user_age", "user_zip", "user_firstname", "user_lastname"]
    return df[columns] if not df.empty else pd.DataFrame(columns=columns)


def get_purchased_work_ids(client_id: int, product_type: str, user_id: int) -> set[int]:
    """Every item this (internal) user has bought in this catalog - what a placement's
    business_rules.exclude_purchased_items keeps out of their recommendations."""
    with engine.connect() as conn:
        rows = conn.execute(
            select(InteractionModel.work_id).distinct().where(
                InteractionModel.client_id == client_id,
                InteractionModel.product_type == product_type,
                InteractionModel.event_type == PURCHASE,
                InteractionModel.user_id == user_id,
            )
        ).all()
    return {int(row[0]) for row in rows if row[0] is not None}


def co_purchased_work_ids(client_id: int, product_type: str, work_id: int, limit: int = 100) -> list[tuple[int, int]]:
    """"Customers who bought this also bought": the other items bought by the buyers of
    `work_id`, as (work_id, buyers), most buyers first. A buyer is the identified customer, or the
    session of an anonymous purchase."""
    return co_purchased_with_any(client_id, product_type, [work_id], limit)


def co_purchased_with_any(client_id: int, product_type: str, work_ids: list[int], limit: int = 100) -> list[tuple[int, int]]:
    """The items bought by the buyers of any of `work_ids` (a cart), the cart's own items left
    out, as (work_id, buyers), most buyers first."""
    if not work_ids:
        return []
    buyer = case(
        (InteractionModel.user_id.isnot(None), literal("u") + cast(InteractionModel.user_id, String)),
        else_=literal("s") + InteractionModel.session_id,
    )
    scope = (
        InteractionModel.client_id == client_id,
        InteractionModel.product_type == product_type,
        InteractionModel.event_type == PURCHASE,
        or_(InteractionModel.user_id.isnot(None), InteractionModel.session_id.isnot(None)),
    )
    buyers_of_it = select(buyer).where(*scope, InteractionModel.work_id.in_(work_ids))
    buyers = func.count(func.distinct(buyer)).label("buyers")
    query = (
        select(InteractionModel.work_id, buyers)
        .where(*scope, InteractionModel.work_id.notin_(work_ids), buyer.in_(buyers_of_it))
        .group_by(InteractionModel.work_id)
        .order_by(buyers.desc(), InteractionModel.work_id)
        .limit(limit)
    )
    with engine.connect() as conn:
        return [(int(w), int(n)) for w, n in conn.execute(query).all()]


def fetch_interactions(
    product_type: str,
    event_type: str,
    user_id: Optional[int] = None,
    count: Optional[int] = None,
    since_days: Optional[int] = None,
    client_id: int = DEMO_CLIENT_ID,
) -> pd.DataFrame:
    """Per-user rows only: anonymous (session-only) events have no user_id and are left out
    here - every caller (the users/purchases/page-views exports, the "already bought"
    exclusion) is per user. Session history is read by get_recent_viewed_work_ids_for_session."""
    columns = ["user_id", "work_id", "quantity", "occurred_at"]
    query = select(*(getattr(InteractionModel, c) for c in columns)).where(
        InteractionModel.client_id == client_id,
        InteractionModel.product_type == product_type,
        InteractionModel.event_type == event_type,
        InteractionModel.user_id.isnot(None),
    )
    if user_id is not None:
        query = query.where(InteractionModel.user_id == user_id)
    if since_days is not None:
        cutoff = utcnow() - timedelta(days=since_days)
        query = query.where(InteractionModel.occurred_at >= cutoff)
    query = query.order_by(InteractionModel.occurred_at.desc())
    if count is not None:
        query = query.limit(count)

    with engine.connect() as conn:
        df = pd.read_sql(query, conn)

    return df[columns] if not df.empty else pd.DataFrame(columns=columns)


def fetch_all_interactions(product_type: str, client_id: int = DEMO_CLIENT_ID) -> pd.DataFrame:
    """Every interaction row for this client/product_type, across all event types -
    unlike fetch_interactions, which filters to one type the caller already knows, this
    includes `event_type` in the output since callers (training/popularity - see
    modelData.py) need to weight each row by its own type."""
    columns = ["user_id", "work_id", "event_type", "quantity", "occurred_at"]
    query = select(*(getattr(InteractionModel, c) for c in columns)).where(
        InteractionModel.client_id == client_id,
        InteractionModel.product_type == product_type,
    )
    with engine.connect() as conn:
        df = pd.read_sql(query, conn)

    return df[columns] if not df.empty else pd.DataFrame(columns=columns)


def fetch_interaction_totals(product_type: str, client_id: int = DEMO_CLIENT_ID) -> pd.DataFrame:
    """Per (work_id, event_type): how many rows with a positive quantity, and their total
    quantity - what popularity needs, summed by the database instead of loading every row (a
    shop with months of traffic has tens of thousands of rows, most of them impressions, and
    popularity is computed on every recommendation call)."""
    query = (
        select(
            InteractionModel.work_id,
            InteractionModel.event_type,
            func.count().label("row_count"),
            func.sum(InteractionModel.quantity).label("quantity"),
        )
        .where(
            InteractionModel.client_id == client_id,
            InteractionModel.product_type == product_type,
            InteractionModel.quantity > 0,
        )
        .group_by(InteractionModel.work_id, InteractionModel.event_type)
    )
    with engine.connect() as conn:
        df = pd.read_sql(query, conn)
    columns = ["work_id", "event_type", "row_count", "quantity"]
    return df[columns] if not df.empty else pd.DataFrame(columns=columns)


def get_recent_viewed_work_ids(
    client_id: int, product_type: str, user_id: int, limit: int = 10,
) -> list[int]:
    """Most recently viewed work_ids for this user, most recent last - same order the
    client-side SessionTracker (localStorage) keeps for anonymous visitors, but sourced
    from persisted history so a logged-in user's "for you" recs survive across devices
    and sessions instead of living only in one browser. The views of the last seconds, maybe not
    written yet (event_queue.py), come from Redis."""
    return session_history.with_latest(
        client_id, product_type, session_history.user(user_id), limit,
        _recent_viewed_work_ids(client_id, product_type, limit, user_id=user_id),
    )


def get_recent_viewed_work_ids_for_session(
    client_id: int, product_type: str, session_id: str, limit: int = 10,
) -> list[int]:
    """Same as get_recent_viewed_work_ids, for an anonymous visitor identified only by the
    session_id their view events carried - so a visitor's own tracked browsing feeds their
    recommendations without the client having to resend the viewed list on every call.
    Read from Redis when it has the session (session_history.py), else from here."""
    return session_history.recent(
        client_id, product_type, session_id, limit,
        lambda n: _recent_viewed_work_ids(client_id, product_type, n, session_id=session_id),
    )


def _recent_viewed_work_ids(
    client_id: int, product_type: str, limit: int,
    user_id: Optional[int] = None, session_id: Optional[str] = None,
) -> list[int]:
    with SessionLocal() as session:
        query = session.query(InteractionModel.work_id, InteractionModel.occurred_at).filter_by(
            client_id=client_id, product_type=product_type, event_type=VIEW,
        )
        if user_id is not None:
            query = query.filter(InteractionModel.user_id == user_id)
        if session_id is not None:
            query = query.filter(InteractionModel.session_id == session_id)
        rows = (
            query.order_by(InteractionModel.occurred_at.desc())
            .limit(limit * 3)  # over-fetch before de-duping, since repeats collapse
            .all()
        )
        seen = set()
        ordered_recent_first = []
        for r in rows:
            if r.work_id not in seen:
                seen.add(r.work_id)
                ordered_recent_first.append(r.work_id)
            if len(ordered_recent_first) >= limit:
                break
        return list(reversed(ordered_recent_first))


def count_interactions_since(
    client_id: int, product_type: str, since: Optional[datetime] = None,
) -> int:
    """How many signal-carrying interaction rows exist for this client/product_type since a
    given timestamp - used to decide whether enough new signal has accumulated to justify an
    automatic retrain, instead of a blind time-based cron. Rows of zero-weight event types
    (impressions, remove_from_cart) and anonymous rows are not signal for the ALS model, so
    they don't count - otherwise a busy widget's impressions alone would fire a retrain."""
    zero_weight_types = (
        select(ClientEventTypeModel.event_type)
        .where(ClientEventTypeModel.client_id == client_id, ClientEventTypeModel.weight <= 0)
    )
    with SessionLocal() as session:
        query = session.query(InteractionModel).filter(
            InteractionModel.client_id == client_id,
            InteractionModel.product_type == product_type,
            InteractionModel.user_id.isnot(None),
            InteractionModel.event_type.notin_(zero_weight_types),
        )
        if since is not None:
            query = query.filter(InteractionModel.occurred_at >= since)
        return query.count()


def month_start(now: Optional[datetime] = None) -> datetime:
    """First instant of the current calendar month, UTC - where monthly_order_limit counts from."""
    now = now or datetime.now(timezone.utc)
    return datetime(now.year, now.month, 1, tzinfo=timezone.utc)


def count_orders_since(client_id: int, since: datetime) -> int:
    """Orders this workspace sent LIKYLY since `since` - what monthly_order_limit counts. A
    purchase event is one product line, so lines are grouped by properties.order_id (what the
    Shopify app, the WordPress plugin and the SDKs send); a purchase without one counts with the
    other lines of the same visitor in the same minute. A test order (properties.test = true:
    the Shopify app marks the orders paid with Shopify's test gateway) is kept but never counted,
    as the Shopify app counts."""
    sql = text(
        "SELECT COUNT(DISTINCT COALESCE(i.properties->>'order_id', "
        "  COALESCE(i.user_id::text, i.session_id, i.id::text) || '@' || date_trunc('minute', i.occurred_at)::text)) "
        "FROM interactions i WHERE i.client_id = :client_id AND i.event_type = 'purchase' AND i.occurred_at >= :since "
        "AND NOT COALESCE(i.properties @> '{\"test\": true}'::jsonb, false)"
    )
    with SessionLocal() as session:
        return int(session.execute(sql, {"client_id": client_id, "since": since}).scalar() or 0)


def count_confirmed_orders_since(client_id: int, since: datetime) -> int:
    """Of count_orders_since's orders, the ones the store's server sent (via = 'server': the
    Shopify app's order webhook, the WordPress plugin, a backend with the secret key) - the
    others were only declared by a browser, with the public key anyone can read."""
    sql = text(
        "SELECT COUNT(DISTINCT COALESCE(i.properties->>'order_id', "
        "  COALESCE(i.user_id::text, i.session_id, i.id::text) || '@' || date_trunc('minute', i.occurred_at)::text)) "
        "FROM interactions i WHERE i.client_id = :client_id AND i.event_type = 'purchase' AND i.occurred_at >= :since "
        "AND i.via = 'server' AND NOT COALESCE(i.properties @> '{\"test\": true}'::jsonb, false)"
    )
    with SessionLocal() as session:
        return int(session.execute(sql, {"client_id": client_id, "since": since}).scalar() or 0)


def count_products_for_client(client_id: int) -> int:
    """Total catalog size for this client, across all its product_types - the product
    guard (the same on every plan) is an account-wide limit, not a per-catalog one."""
    with SessionLocal() as session:
        return session.query(ProductModel).filter_by(client_id=client_id).count()


def list_product_types_for_client(client_id: int) -> list[str]:
    """Every product_type this client has pushed a catalog profile for - product_type is
    free-form text the client chooses (see ProductType in app.py), not a fixed enum, so
    this is how the self-service dashboard knows which catalog(s) to show a quota card
    for. Scoped to ProductModel only (not InteractionModel) - a client with events but no
    catalog profile yet has nothing model-status-relevant to show."""
    with SessionLocal() as session:
        rows = session.query(ProductModel.product_type).filter_by(client_id=client_id).distinct().all()
        return [r[0] for r in rows]


def list_catalogs_for_client(client_id: int) -> list[str]:
    """Every catalog (product_type) this client has anything in - items OR events - so a request
    that omits data_product_type can tell "one catalog, use it" from "several, be explicit".
    Unlike list_product_types_for_client (items only, for the dashboard), an events-only client
    (collaborative filtering with no catalog pushed) counts too."""
    with SessionLocal() as session:
        rows = session.execute(text(
            "SELECT product_type FROM products WHERE client_id = :c "
            "UNION SELECT product_type FROM interactions WHERE client_id = :c"
        ), {"c": client_id}).all()
        return sorted(r[0] for r in rows)


def product_exists(client_id: int, product_type: str, work_id: int) -> bool:
    with SessionLocal() as session:
        return session.query(ProductModel.work_id).filter_by(
            client_id=client_id, product_type=product_type, work_id=work_id,
        ).first() is not None


def count_trainings_today(client_id: int, product_type: str, triggered_by: str) -> int:
    """How many training runs of this kind (MANUAL/AUTO) were already recorded today for
    this client/product_type - used to enforce the plan's daily training quotas."""
    with SessionLocal() as session:
        start_of_day = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        return session.query(ModelVersionModel).filter(
            ModelVersionModel.client_id == client_id,
            ModelVersionModel.product_type == product_type,
            ModelVersionModel.triggered_by == triggered_by,
            ModelVersionModel.trained_at >= start_of_day,
        ).count()


# ---------------------------------------------------------------------------
# Public <-> internal id mapping (see IdMapModel)
# ---------------------------------------------------------------------------

KIND_ITEM = "item"
KIND_USER = "user"


def _advisory_lock_key(client_id: int, product_type: str, kind: str) -> int:
    """Stable 63-bit key for pg_advisory_xact_lock, one per (client, catalog, kind) - so two
    concurrent requests introducing brand-new ids in the same namespace allocate their
    internal ints one after the other instead of both computing the same MAX+1."""
    digest = zlib.crc32(f"{client_id}:{product_type}:{kind}".encode("utf-8"))
    return (client_id << 32) | digest


def resolve_internal_ids(
    client_id: int, product_type: str, kind: str, external_ids: list[str], create: bool = False,
) -> dict[str, int]:
    """external id -> engine-internal int, for every id in `external_ids` that is known (or,
    with create=True, that could be allocated - so the result then covers all of them).
    Reads never create: a recommendation request mentioning an id we've never seen must not
    leave a mapping behind."""
    wanted = list(dict.fromkeys(external_ids))
    if not wanted:
        return {}
    if kind == KIND_ITEM:
        index = _known_catalog_index(client_id, product_type)
        if index is not None and all(e in index.internal for e in wanted):
            return {e: index.internal[e] for e in wanted}
    seen = _seen_ids(client_id, product_type, kind)
    known = {e: seen.get(e) for e in wanted}
    if None not in known.values():
        return known  # type: ignore[return-value]

    with SessionLocal() as session:
        found = _lookup_internal_ids(session, client_id, product_type, kind, wanted)
        missing = [e for e in wanted if e not in found]
        if not missing or not create:
            seen.update(found)
            return found

        # Serialize allocation for this namespace, then re-read: another transaction may
        # have created some of the "missing" ids between the lookup above and the lock.
        session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _advisory_lock_key(client_id, product_type, kind)})
        found = _lookup_internal_ids(session, client_id, product_type, kind, wanted)
        missing = [e for e in wanted if e not in found]
        if missing:
            highest = session.execute(
                text(
                    "SELECT COALESCE(MAX(internal_id), -1) FROM id_map "
                    "WHERE client_id = :c AND product_type = :p AND kind = :k"
                ),
                {"c": client_id, "p": product_type, "k": kind},
            ).scalar_one()
            for offset, external_id in enumerate(missing, start=1):
                found[external_id] = highest + offset
                session.add(IdMapModel(
                    client_id=client_id, product_type=product_type, kind=kind,
                    external_id=external_id, internal_id=highest + offset,
                ))
            session.commit()
        else:
            session.rollback()  # ends the transaction, releasing the advisory lock
        seen.update(found)
        return found


def _lookup_internal_ids(session, client_id: int, product_type: str, kind: str, external_ids: list[str]) -> dict[str, int]:
    rows = session.query(IdMapModel.external_id, IdMapModel.internal_id).filter(
        IdMapModel.client_id == client_id, IdMapModel.product_type == product_type,
        IdMapModel.kind == kind, IdMapModel.external_id.in_(external_ids),
    ).all()
    return {r.external_id: r.internal_id for r in rows}


def resolve_external_ids(client_id: int, product_type: str, kind: str, internal_ids: list[int]) -> dict[int, str]:
    """engine-internal int -> the id the tenant knows it by. An internal id with no mapping
    (shouldn't happen after the migration's backfill, but a row inserted by a direct-DB
    script could) falls back to str(internal_id) in callers - which is exactly what the
    backfill would have produced."""
    wanted = list({int(i) for i in internal_ids})
    if not wanted:
        return {}
    known: dict[int, str] = {}
    if kind == KIND_ITEM:
        external = _catalog_index(client_id, product_type).external
        known = {i: external[i] for i in wanted if i in external}
        wanted = [i for i in wanted if i not in known]  # an item no longer in the catalog keeps its id
        if not wanted:
            return known
    with SessionLocal() as session:
        rows = session.query(IdMapModel.internal_id, IdMapModel.external_id).filter(
            IdMapModel.client_id == client_id, IdMapModel.product_type == product_type,
            IdMapModel.kind == kind, IdMapModel.internal_id.in_(wanted),
        ).all()
        return {**known, **{r.internal_id: r.external_id for r in rows}}


# ---------------------------------------------------------------------------
# Writes (ingestion)
# ---------------------------------------------------------------------------

# A write reads the product first: not its 4.5 KB vector.
_NO_VECTOR = [defer(ProductModel.embedding)]


def upsert_product_profile(
    product_type: str,
    work_id: int,
    title: str,
    description: Optional[str] = None,
    genre_1: Optional[str] = None,
    author: Optional[str] = None,
    year: Optional[int] = None,
    url: Optional[str] = None,
    price: Optional[float] = None,
    client_id: int = DEMO_CLIENT_ID,
    properties: Optional[dict[str, Any]] = None,
) -> bool:
    """Returns True if the product was newly created, False if an existing one was updated."""
    with SessionLocal() as session:
        obj = session.get(ProductModel, {"client_id": client_id, "product_type": product_type, "work_id": work_id}, options=_NO_VECTOR)
        created = obj is None
        if obj is None:
            obj = ProductModel(client_id=client_id, product_type=product_type, work_id=work_id)
            session.add(obj)

        obj.title = title
        obj.description = description
        obj.genre_1 = genre_1
        obj.author = author
        obj.year = year
        obj.url = url
        obj.price = price
        obj.properties = properties
        obj.updated_at = utcnow()

        session.commit()
    catalog_written(client_id, product_type)
    return created


def delete_product_profile(product_type: str, work_id: int, client_id: int = DEMO_CLIENT_ID) -> bool:
    with SessionLocal() as session:
        obj = session.get(ProductModel, {"client_id": client_id, "product_type": product_type, "work_id": work_id}, options=_NO_VECTOR)
        if obj is None:
            return False
        session.delete(obj)
        session.commit()
    catalog_written(client_id, product_type)
    return True


def fetch_item_properties(client_id: int, product_type: str, work_ids: list[int]) -> dict[int, Optional[dict]]:
    """work_id -> stored `properties` JSON (None for a row written before that column
    existed) - kept out of fetch_products' DataFrame on purpose: the content-based pipeline
    indexes that frame's columns by position (see get_data_similarities)."""
    wanted = list({int(w) for w in work_ids})
    if not wanted:
        return {}
    stored = _catalog_index(client_id, product_type).properties
    return {w: copy.deepcopy(stored[w]) for w in wanted if w in stored}


_PRODUCT_RECORD_COLUMNS = (
    ProductModel.work_id, ProductModel.title, ProductModel.description, ProductModel.genre_1,
    ProductModel.author, ProductModel.year, ProductModel.url, ProductModel.price,
)


def _product_record(row) -> dict:
    return {
        "work_id": row.work_id, "title": row.title, "description": row.description, "genre_1": row.genre_1,
        "author": row.author, "year": row.year, "url": row.url, "price": row.price, "score": None,
    }


def fetch_product_records(client_id: int, product_type: str, work_ids: list[int]) -> list[dict]:
    """Engine-shaped records (what recommender.present_records takes) for these items."""
    wanted = sorted({int(w) for w in work_ids})
    if not wanted:
        return []
    rows = _catalog(client_id, product_type).rows
    first, last = catalog_copy.EXTERNAL_ID + 1, catalog_copy.PROPERTIES
    return [{"work_id": w, **dict(zip(catalog_copy.FIELDS, rows[w][first:last])), "score": None} for w in wanted if w in rows]


def fetch_group_records(client_id: int, product_type: str, group_by: str, groups: list[str], limit: int = 500) -> list[dict]:
    """Every item of these models (placement rule one_per_group): items whose `group_by`
    property - or title, for "title" - matches one of `groups` once lowercased with spaces
    collapsed (placement_filters.normalize_group)."""
    if not groups:
        return []
    if group_by == "title":
        source = ProductModel.title
    else:
        source = ProductModel.properties[group_by].astext
    key = func.lower(func.regexp_replace(func.btrim(source), r"\s+", " ", "g"))
    with SessionLocal() as session:
        rows = session.query(*_PRODUCT_RECORD_COLUMNS).filter(
            ProductModel.client_id == client_id, ProductModel.product_type == product_type,
            key.in_(list(set(groups))),
        ).limit(limit).all()
        return [_product_record(r) for r in rows]


def count_products_in_catalog(client_id: int, product_type: str, search: Optional[str] = None) -> int:
    with SessionLocal() as session:
        query = session.query(ProductModel).filter_by(client_id=client_id, product_type=product_type)
        if search:
            needle = f"%{search.strip()}%"
            query = query.filter(or_(ProductModel.title.ilike(needle), ProductModel.description.ilike(needle)))
        return query.count()


def delete_catalog(client_id: int, product_type: str) -> int:
    """Forgets every item of this catalog - the same thing delete_product_profile does for one
    item (the profile only; interactions recorded against it stay, still valid collaborative
    signal), just for all of them at once. Also clears their id_map rows, so a later re-import
    of the same external_id starts clean rather than reusing a stale internal id. Does NOT touch
    data sources (connectors) configured for this product_type - deleting the catalog's data is a
    separate decision from disconnecting where it came from; see DELETE /data-sources/{id} for
    that. Returns how many items were removed."""
    write_waiting_events()
    with SessionLocal() as session:
        removed = session.query(ProductModel).filter_by(client_id=client_id, product_type=product_type).delete(synchronize_session=False)
        session.query(IdMapModel).filter_by(client_id=client_id, product_type=product_type, kind=KIND_ITEM).delete(synchronize_session=False)
        session.commit()
    catalog_written(client_id, product_type)
    hot_cache.drop("popularity", client_id, product_type)
    hot_cache.drop("catalog-open", client_id)
    session_history.forget(client_id)
    return removed


def list_catalog_names(client_id: int) -> list[str]:
    """Every catalog of the workspace: the product_types holding items, and the ones created in
    the console and still empty."""
    with SessionLocal() as session:
        declared = [r[0] for r in session.query(CatalogModel.name).filter_by(client_id=client_id).all()]
    return sorted(set(list_product_types_for_client(client_id)) | set(declared))


def catalogs_named_by_setup(client_id: int) -> set[str]:
    """The catalogs a data source of the workspace writes into, even before its first sync (made
    with the secret key, the console, the wizard or an assistant). The public key may send events
    into them (ingestion._check_browser_events). Placements need no entry: they only take an
    existing catalog."""
    with SessionLocal() as session:
        return {r[0] for r in session.query(DataSourceModel.product_type).filter_by(client_id=client_id).distinct() if r[0]}


def catalog_labels(client_id: int) -> dict[str, Optional[str]]:
    with SessionLocal() as session:
        return {r.name: r.label for r in session.query(CatalogModel).filter_by(client_id=client_id).all()}


def save_catalog(client_id: int, name: str, label: Optional[str]) -> None:
    """Creates the catalog's row, or renames it (the label only: the identifier never changes)."""
    with SessionLocal() as session:
        session.execute(
            pg_insert(CatalogModel.__table__)
            .values(client_id=client_id, name=name, label=label)
            .on_conflict_do_update(index_elements=["client_id", "name"], set_={"label": label})
        )
        session.commit()


def get_catalog_similarity(client_id: int, name: str) -> dict[str, float]:
    """The characteristics that count in this catalog's similarity: {name: weight}, {} for none."""
    def load() -> dict[str, float]:
        with SessionLocal() as session:
            row = session.query(CatalogModel.similarity).filter_by(client_id=client_id, name=name).first()
            return dict(row[0]) if row and row[0] else {}
    return catalog_cached(client_id, name, ("similarity",), load)


def save_catalog_similarity(client_id: int, name: str, weights: dict[str, float]) -> None:
    value = weights or None
    with SessionLocal() as session:
        session.execute(
            pg_insert(CatalogModel.__table__)
            .values(client_id=client_id, name=name, similarity=value)
            .on_conflict_do_update(index_elements=["client_id", "name"], set_={"similarity": value})
        )
        session.commit()
    catalog_written(client_id, name)


def fetch_catalog_attributes(client_id: int, product_type: str, names: Optional[list[str]] = None) -> tuple[list[int], list[dict]]:
    """Every item's internal id and properties - those of `names` only, when given. Shared with
    the catalog's copy: only read them."""
    rows = sorted(_catalog(client_id, product_type).rows.items())
    values = [r[catalog_copy.PROPERTIES] or {} for _, r in rows]
    if names is not None:
        values = [{n: v.get(n) for n in names} for v in values]
    return [w for w, _ in rows], values


def forget_catalog(client_id: int, name: str) -> None:
    with SessionLocal() as session:
        session.query(CatalogModel).filter_by(client_id=client_id, name=name).delete(synchronize_session=False)
        session.commit()


def erase_catalog_data(client_id: int, product_type: str) -> dict[str, int]:
    """Erases everything this catalog holds about its items and its people: items, user
    profiles, every interaction, every served recommendation (they carry user and session
    ids) and the id mappings. What a shop leaving for good (Shopify's shop/redact, GDPR)
    expects - unlike delete_catalog, which forgets the items only and keeps the interactions
    as collaborative signal. Placements, data sources and trained models are left alone: they
    hold no personal data and are removed (or retrained) on their own. Returns the counts."""
    write_waiting_events()
    with SessionLocal() as session:
        scope = {"client_id": client_id, "product_type": product_type}
        counts = {
            "events": session.query(InteractionModel).filter_by(**scope).delete(synchronize_session=False),
            "recommendations": session.query(RecommendationModel).filter_by(**scope).delete(synchronize_session=False),
            "users": session.query(UserModel).filter_by(**scope).delete(synchronize_session=False),
            "items": session.query(ProductModel).filter_by(**scope).delete(synchronize_session=False),
        }
        session.query(IdMapModel).filter_by(**scope).delete(synchronize_session=False)
        session.commit()
    catalog_written(client_id, product_type)
    hot_cache.drop("popularity", client_id, product_type)
    hot_cache.drop("catalog-open", client_id)
    session_history.forget(client_id)
    return counts


# How far back a click can explain an add to cart or a purchase (the same 30 days as the
# storefront's own memory of clicks, likyly_rec).
CLICK_ATTRIBUTION_WINDOW = timedelta(days=30)


def last_clicks_for(client_id: int, product_type: str, wanted: list[dict[str, Any]]) -> dict[int, tuple[str, Optional[str]]]:
    """For each wanted {index, work_id, user_id, session_id, occurred_at}: the recommendation of
    the last click this visitor (same session or same user) made on this item in the 30 days
    before - {index: (recommendation_id, placement)}. One query, LATERAL per wanted row."""
    found: dict[int, tuple[str, Optional[str]]] = {}
    wanted = [w for w in wanted if w.get("user_id") is not None or w.get("session_id")]
    for start in range(0, len(wanted), 500):
        chunk = wanted[start:start + 500]
        params: dict[str, Any] = {"cid": client_id, "pt": product_type, "click": CLICK, "window": CLICK_ATTRIBUTION_WINDOW}
        rows = []
        for n, w in enumerate(chunk):
            rows.append(f"(CAST(:i{n} AS integer), CAST(:w{n} AS integer), CAST(:u{n} AS integer), CAST(:s{n} AS text), CAST(:t{n} AS timestamptz))")
            params.update({f"i{n}": w["index"], f"w{n}": w["work_id"], f"u{n}": w.get("user_id"), f"s{n}": w.get("session_id"), f"t{n}": w["occurred_at"]})
        statement = text(f"""
            SELECT w.idx, c.recommendation_id, c.placement
            FROM (VALUES {", ".join(rows)}) AS w(idx, work_id, user_id, session_id, at)
            CROSS JOIN LATERAL (
                SELECT i.recommendation_id, i.placement FROM interactions i
                WHERE i.client_id = :cid AND i.product_type = :pt AND i.event_type = :click
                  AND i.work_id = w.work_id AND i.recommendation_id IS NOT NULL
                  AND ((w.session_id IS NOT NULL AND i.session_id = w.session_id)
                       OR (w.user_id IS NOT NULL AND i.user_id = w.user_id))
                  AND i.occurred_at <= w.at AND i.occurred_at > w.at - CAST(:window AS interval)
                ORDER BY i.occurred_at DESC LIMIT 1
            ) c
        """)
        with SessionLocal() as session:
            for idx, recommendation_id, placement in session.execute(statement, params):
                found[idx] = (recommendation_id, placement)
    return found


def insert_interactions(rows: list[dict[str, Any]]) -> int:
    """Bulk insert; returns how many rows were actually written. A row whose (client_id,
    event_id) already exists is skipped silently (ON CONFLICT DO NOTHING against the partial
    unique index) - that is the whole idempotency mechanism, and it also covers the same
    event_id appearing twice inside one batch."""
    if not rows:
        return 0
    now = utcnow()
    values = [{**row, "occurred_at": row.get("occurred_at") or now} for row in rows]
    statement = (
        pg_insert(InteractionModel)
        .values(values)
        .on_conflict_do_nothing(
            index_elements=[InteractionModel.client_id, InteractionModel.event_id],
            index_where=text("event_id IS NOT NULL"),
        )
        .returning(InteractionModel.id)
    )
    # A test order's purchase (properties.test = true) may arrive after the same event_id came
    # unmarked - the Shopify pixel sends a purchase before the app's order webhook, which alone
    # knows the order was a test: the mark is copied onto the row already recorded.
    test_ids = sorted({
        (row["client_id"], row["event_id"]) for row in rows
        if row.get("event_id") and isinstance(row.get("properties"), dict) and row["properties"].get("test") is True
    })
    # The store's server confirming an event the browser already sent (the Shopify pixel's
    # purchase, then the app's order webhook): the row recorded first becomes "server".
    confirmed_ids = sorted({(row["client_id"], row["event_id"]) for row in rows if row.get("event_id") and row.get("via") == "server"})
    with SessionLocal() as session:
        inserted = len(session.execute(statement).all())
        for client_id, event_id in confirmed_ids:
            session.execute(
                text("UPDATE interactions SET via = 'server' WHERE client_id = :client_id AND event_id = :event_id AND via IS DISTINCT FROM 'server'"),
                {"client_id": client_id, "event_id": event_id},
            )
        for client_id, event_id in test_ids:
            session.execute(
                text(
                    "UPDATE interactions SET properties = COALESCE(properties, '{}'::jsonb) || '{\"test\": true}'::jsonb "
                    "WHERE client_id = :client_id AND event_id = :event_id "
                    "AND NOT COALESCE(properties @> '{\"test\": true}'::jsonb, false)"
                ),
                {"client_id": client_id, "event_id": event_id},
            )
        session.commit()
        return inserted


def write_waiting_events() -> None:
    """The views and clicks of the last seconds, still in Redis (event_queue.py), are in the
    database when this returns. For what is about to read them or change them."""
    event_queue.queue.drain(insert_interactions)


def start_event_writer() -> None:
    event_queue.queue.start(insert_interactions)


def insert_interaction(
    product_type: str,
    work_id: int,
    user_id: Optional[int],
    event_type: str,
    quantity: int = 1,
    occurred_at: Optional[datetime] = None,
    client_id: int = DEMO_CLIENT_ID,
    session_id: Optional[str] = None,
    event_id: Optional[str] = None,
    recommendation_id: Optional[str] = None,
    placement: Optional[str] = None,
    properties: Optional[dict[str, Any]] = None,
) -> bool:
    """Returns False if this event_id was already recorded (nothing written)."""
    return insert_interactions([{
        "client_id": client_id, "product_type": product_type, "work_id": work_id,
        "user_id": user_id, "event_type": event_type, "quantity": quantity,
        "occurred_at": occurred_at, "session_id": session_id, "event_id": event_id,
        "recommendation_id": recommendation_id, "placement": placement, "properties": properties,
    }]) == 1


def upsert_user(
    product_type: str,
    user_id: int,
    user_gender: Optional[str] = None,
    user_age: Optional[int] = None,
    user_zip: Optional[int] = None,
    user_firstname: Optional[str] = None,
    user_lastname: Optional[str] = None,
    client_id: int = DEMO_CLIENT_ID,
    properties: Optional[dict[str, Any]] = None,
) -> bool:
    """Returns True if the user row was newly created, False if an existing one was updated."""
    with SessionLocal() as session:
        obj = session.get(UserModel, {"client_id": client_id, "product_type": product_type, "user_id": user_id})
        created = obj is None
        if obj is None:
            obj = UserModel(client_id=client_id, product_type=product_type, user_id=user_id)
            session.add(obj)

        obj.user_gender = user_gender
        obj.user_age = user_age
        obj.user_zip = user_zip
        obj.user_firstname = user_firstname
        obj.user_lastname = user_lastname
        obj.properties = properties

        session.commit()
        return created


def fetch_user_rows(
    client_id: int, product_type: str, user_id: Optional[int] = None,
    limit: Optional[int] = None, offset: Optional[int] = None,
) -> list[dict[str, Any]]:
    """User profile rows (internal user_id + every profile column incl. `properties`), ordered
    by internal id. The public users API translates internal ids back to external ones."""
    with SessionLocal() as session:
        query = session.query(UserModel).filter_by(client_id=client_id, product_type=product_type)
        if user_id is not None:
            query = query.filter(UserModel.user_id == user_id)
        query = query.order_by(UserModel.user_id)
        if offset:
            query = query.offset(offset)
        if limit is not None:
            query = query.limit(limit)
        return [
            {
                "user_id": r.user_id, "user_gender": r.user_gender, "user_age": r.user_age,
                "user_zip": r.user_zip, "user_firstname": r.user_firstname,
                "user_lastname": r.user_lastname, "properties": r.properties,
            }
            for r in query.all()
        ]


def count_users_in_catalog(client_id: int, product_type: str) -> int:
    with SessionLocal() as session:
        return session.query(UserModel).filter_by(client_id=client_id, product_type=product_type).count()


def delete_user_data(client_id: int, product_type: str, user_id: int) -> bool:
    """Erases a user: profile, every interaction they generated, and their id mapping (right
    to erasure - an integrator deleting a user expects them gone, not orphaned events still
    steering recommendations). Returns False if there was nothing at all for this user."""
    write_waiting_events()
    with SessionLocal() as session:
        profile = session.get(UserModel, {"client_id": client_id, "product_type": product_type, "user_id": user_id})
        interactions_deleted = session.query(InteractionModel).filter_by(
            client_id=client_id, product_type=product_type, user_id=user_id,
        ).delete()
        mapping_deleted = session.query(IdMapModel).filter_by(
            client_id=client_id, product_type=product_type, kind=KIND_USER, internal_id=user_id,
        ).delete()
        if profile is not None:
            session.delete(profile)
        session.commit()
    catalog_written(client_id, product_type)  # their id, kept by every process (_seen_ids)
    session_history.forget(client_id, product_type, session_history.user(user_id))
    return profile is not None or interactions_deleted > 0 or mapping_deleted > 0


def count_user_signal_interactions(client_id: int, product_type: str, user_id: int) -> int:
    """How many signal-carrying (non-zero-weight) interactions this user has - what tells the
    automatic strategy selection whether collaborative filtering has anything to work with."""
    zero_weight_types = (
        select(ClientEventTypeModel.event_type)
        .where(ClientEventTypeModel.client_id == client_id, ClientEventTypeModel.weight <= 0)
    )
    with SessionLocal() as session:
        return session.query(InteractionModel).filter(
            InteractionModel.client_id == client_id,
            InteractionModel.product_type == product_type,
            InteractionModel.user_id == user_id,
            InteractionModel.event_type.notin_(zero_weight_types),
        ).count()


# ---------------------------------------------------------------------------
# Recommendation traces (see RecommendationModel)
# ---------------------------------------------------------------------------

def store_recommendation(
    recommendation_id: str, client_id: int, product_type: str, strategy: str, origin: str,
    item_ids: list[str], user_id: Optional[str] = None, session_id: Optional[str] = None,
    item_id: Optional[str] = None, placement: Optional[str] = None, request_id: Optional[str] = None,
) -> None:
    with SessionLocal() as session:
        session.add(RecommendationModel(
            recommendation_id=recommendation_id, client_id=client_id, product_type=product_type,
            user_id=user_id, session_id=session_id, item_id=item_id, placement=placement,
            strategy=strategy, origin=origin, item_ids=item_ids, request_id=request_id,
        ))
        session.commit()


def store_recommendations(rows: list[dict[str, Any]]) -> None:
    """Many traces in one statement (rec_log_queue.py), each with its own created_at. A trace
    already written (a batch tried again) is skipped."""
    if not rows:
        return
    with SessionLocal() as session:
        session.execute(
            pg_insert(RecommendationModel).values(rows)
            .on_conflict_do_nothing(index_elements=[RecommendationModel.recommendation_id])
        )
        session.commit()


def get_recommendation(client_id: int, recommendation_id: str) -> Optional[dict[str, Any]]:
    with SessionLocal() as session:
        row = session.query(RecommendationModel).filter_by(
            client_id=client_id, recommendation_id=recommendation_id,
        ).first()
        if row is None:
            return None
        return {
            "recommendation_id": row.recommendation_id, "product_type": row.product_type,
            "user_id": row.user_id, "session_id": row.session_id, "item_id": row.item_id,
            "placement": row.placement, "strategy": row.strategy, "origin": row.origin,
            "item_ids": row.item_ids, "created_at": row.created_at,
        }


# ---------------------------------------------------------------------------
# Model version registry (governance: which trained model is actually served)
# ---------------------------------------------------------------------------

def record_model_version(
    client_id: int,
    product_type: str,
    file_path: str,
    factors: int,
    regularization: float,
    iterations: int,
    precision_at_k: Optional[float] = None,
    num_users: Optional[int] = None,
    num_items: Optional[int] = None,
    num_interactions: Optional[int] = None,
    triggered_by: str = MANUAL,
) -> int:
    """Records a training run. Always inserted, whether or not it later gets promoted -
    a rejected candidate stays in the history instead of disappearing."""
    with SessionLocal() as session:
        row = ModelVersionModel(
            client_id=client_id, product_type=product_type, file_path=file_path,
            factors=factors, regularization=regularization, iterations=iterations,
            precision_at_k=precision_at_k, num_users=num_users, num_items=num_items,
            num_interactions=num_interactions, is_active=False, triggered_by=triggered_by,
        )
        session.add(row)
        session.commit()
        return row.id


def update_model_version_file_path(version_id: int, file_path: str) -> None:
    with SessionLocal() as session:
        session.query(ModelVersionModel).filter_by(id=version_id).update({"file_path": file_path})
        session.commit()


def _model_version_row_to_dict(row: ModelVersionModel) -> dict:
    return {
        "id": row.id, "trained_at": row.trained_at, "factors": row.factors,
        "regularization": row.regularization, "iterations": row.iterations,
        "precision_at_k": row.precision_at_k, "num_users": row.num_users,
        "num_items": row.num_items, "num_interactions": row.num_interactions,
        "file_path": row.file_path, "is_active": row.is_active,
        "triggered_by": row.triggered_by,
    }


def get_active_model_version(client_id: int, product_type: str) -> Optional[dict]:
    with SessionLocal() as session:
        row = session.query(ModelVersionModel).filter_by(
            client_id=client_id, product_type=product_type, is_active=True,
        ).first()
        return _model_version_row_to_dict(row) if row is not None else None


def get_latest_model_version(client_id: int, product_type: str) -> Optional[dict]:
    """The most recent training run, promoted or not - what the automatic retrain counts new
    interactions from (counting from the active version re-ran a training on every event
    after a candidate was turned down)."""
    with SessionLocal() as session:
        row = (
            session.query(ModelVersionModel)
            .filter_by(client_id=client_id, product_type=product_type)
            .order_by(ModelVersionModel.trained_at.desc(), ModelVersionModel.id.desc())
            .first()
        )
        return _model_version_row_to_dict(row) if row is not None else None


def promote_model_version(version_id: int, client_id: int, product_type: str) -> None:
    """Marks this version active and demotes any previously-active version for the same
    (client_id, product_type) - exactly one active version per pair at a time."""
    with SessionLocal() as session:
        session.query(ModelVersionModel).filter_by(
            client_id=client_id, product_type=product_type, is_active=True,
        ).update({"is_active": False})
        session.query(ModelVersionModel).filter_by(id=version_id).update({"is_active": True})
        session.commit()
    # The personal answers kept in Redis came from the previous model (rec_cache.py).
    shared_store.run(lambda c: c.incr(f"{shared_store.PREFIX}gen:m:{client_id}:{product_type}"), None)


def update_product_embedding(client_id: int, product_type: str, work_id: int, embedding: list[float]) -> None:
    with SessionLocal() as session:
        session.query(ProductModel).filter_by(
            client_id=client_id, product_type=product_type, work_id=work_id,
        ).update({"embedding": embedding, "embedding_model": EMBEDDING_MODEL})
        session.commit()
    catalog_written(client_id, product_type)


def find_similar_by_embedding(client_id: int, product_type: str, work_id: int, count: int = 4) -> list[dict]:
    """Nearest neighbors by cosine distance in embedding space (pgvector `<=>` operator),
    scoped to this client's own catalog - exact search at this catalog size, an ANN
    index (HNSW) can be added later without changing this query if a catalog grows large
    enough to need it. One query: the item's own vector (4.5 KB) stays in the database."""
    source = aliased(ProductModel)
    with SessionLocal() as session:
        rows = (
            session.query(
                ProductModel.work_id,
                ProductModel.embedding.cosine_distance(source.embedding).label("distance"),
            )
            .join(source, (source.client_id == ProductModel.client_id) & (source.product_type == ProductModel.product_type))
            .filter(
                source.work_id == work_id,
                source.embedding.isnot(None),
                ProductModel.client_id == client_id,
                ProductModel.product_type == product_type,
                ProductModel.work_id != work_id,
                ProductModel.embedding.isnot(None),
                # Vectors of two models can't be compared (embedding_refresh.py is at work).
                ProductModel.embedding_model.is_not_distinct_from(source.embedding_model),
            )
            .order_by("distance")
            .limit(count)
            .all()
        )
        # Cosine distance is in [0, 2]; 1 - distance gives a similarity in [-1, 1] that
        # behaves like the cosine similarity used elsewhere (higher = more similar).
        return [{"work_id": r.work_id, "semantic_similarity": 1 - r.distance} for r in rows]


def list_model_versions(client_id: int, product_type: str, limit: int = 20) -> list[dict]:
    with SessionLocal() as session:
        rows = (
            session.query(ModelVersionModel)
            .filter_by(client_id=client_id, product_type=product_type)
            .order_by(ModelVersionModel.trained_at.desc())
            .limit(limit)
            .all()
        )
        return [_model_version_row_to_dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Developer keys - see DeveloperKeyModel and ALLOWED_SCOPES above.
# ---------------------------------------------------------------------------

def _developer_key_row_to_dict(row: DeveloperKeyModel) -> dict:
    return {
        "id": row.id, "name": row.name, "key_hint": row.key_hint, "scopes": list(row.scopes or []),
        "created_at": row.created_at, "last_used_at": row.last_used_at, "revoked_at": row.revoked_at,
    }


def get_developer_key_by_raw(raw_key: str) -> Optional[dict]:
    """The live developer key a raw value stands for (name, hint, scopes - never the value), or
    None: GET /analytics/plan says which key a project is connected with."""
    with SessionLocal() as session:
        row = session.query(DeveloperKeyModel).filter_by(key_hash=hash_api_key(raw_key), revoked_at=None).first()
        return _developer_key_row_to_dict(row) if row else None


def create_developer_key(client_id: int, name: str, scopes: list[str]) -> tuple[dict, str]:
    """Returns (row_dict, raw_key). The raw value is only ever available here - only its hash
    is stored. Unknown scopes are dropped rather than rejected outright, so a client that was
    minted with a scope this server version doesn't know about yet can't lock itself out."""
    scopes = sorted(set(scopes) & ALLOWED_SCOPES)
    raw_key = generate_api_key("lk")
    with SessionLocal() as session:
        row = DeveloperKeyModel(client_id=client_id, key_hash=hash_api_key(raw_key), key_hint=key_hint(raw_key), name=name, scopes=scopes)
        session.add(row)
        session.commit()
        return _developer_key_row_to_dict(row), raw_key


def list_developer_keys(client_id: int) -> list[dict]:
    with SessionLocal() as session:
        rows = (
            session.query(DeveloperKeyModel)
            .filter_by(client_id=client_id)
            .order_by(DeveloperKeyModel.created_at.desc())
            .all()
        )
        return [_developer_key_row_to_dict(r) for r in rows]


# Public keys and secret keys a workspace may hold, each kind on its own: the workspace's own key
# (ClientModel's) counts as one. Enough for production, staging and a test; what each is for is
# the owner's business. Deleted keys don't count. Keys a platform's app gets when its shop
# connects (claim_platform_connect) are not held to it: the app needs one whatever the console holds.
MAX_KEYS_PER_KIND = 3
KEY_KINDS = ("public", "secret")
# The id of the workspace's own key (ClientModel's columns) in the console's list.
WORKSPACE_KEY_ID = "workspace"


class TooManyPublicKeysError(Exception):
    pass


class TooManyKeysError(Exception):
    pass


def _count_active_keys(session, client_id: int, kind: str) -> int:
    client = session.get(ClientModel, client_id)
    own = 1 if client is not None and (client.public_key_hash if kind == "public" else client.secret_key_hash) else 0
    model = PublicKeyModel if kind == "public" else SecretKeyModel
    return own + session.query(model).filter_by(client_id=client_id, revoked_at=None).count()


def _too_many(kind: str) -> str:
    return f"This workspace already has {MAX_KEYS_PER_KIND} {kind} keys (the maximum): delete one first."


def _key_entry(kind: str, row) -> dict:
    return {
        "id": str(row.id), "kind": kind, "name": row.name, "key_hint": row.key_hint,
        "value": row.key_value if kind == "public" else None,
        "created_at": row.created_at, "last_used_at": row.last_used_at,
    }


def _workspace_key_entry(client: ClientModel, kind: str) -> Optional[dict]:
    """The workspace's own key of this kind, as a list entry - None once deleted. Its value was
    never kept (only its hash); its last use is not tracked on its own."""
    if kind == "public":
        if not client.public_key_hash:
            return None
        name, hint, created = client.public_key_name, client.public_key_hint, client.public_key_rotated_at
    else:
        if not client.secret_key_hash:
            return None
        name, hint, created = client.secret_key_name, client.secret_key_hint, client.secret_key_rotated_at
    return {
        "id": WORKSPACE_KEY_ID, "kind": kind, "name": name, "key_hint": hint, "value": None,
        "created_at": created or client.created_at, "last_used_at": None,
    }


def list_workspace_keys(client_id: int) -> dict[str, list[dict]]:
    """{"public": [...], "secret": [...]}: the keys that work, oldest first."""
    with SessionLocal() as session:
        client = session.get(ClientModel, client_id)
        if client is None:
            return {"public": [], "secret": []}
        result: dict[str, list[dict]] = {}
        for kind, model in (("public", PublicKeyModel), ("secret", SecretKeyModel)):
            own = _workspace_key_entry(client, kind)
            rows = session.query(model).filter_by(client_id=client_id, revoked_at=None).order_by(model.created_at, model.id).all()
            result[kind] = ([own] if own else []) + [_key_entry(kind, r) for r in rows]
        return result


def create_workspace_key(client_id: int, kind: str, name: str) -> tuple[dict, str]:
    """Returns (entry, raw_key). Raises TooManyKeysError past MAX_KEYS_PER_KIND."""
    raw_key = generate_api_key("pk" if kind == "public" else "sk")
    with SessionLocal() as session:
        if _count_active_keys(session, client_id, kind) >= MAX_KEYS_PER_KIND:
            raise TooManyKeysError(_too_many(kind))
        if kind == "public":
            row = PublicKeyModel(client_id=client_id, key_hash=hash_api_key(raw_key), key_hint=key_hint(raw_key), key_value=raw_key, name=name)
        else:
            row = SecretKeyModel(client_id=client_id, key_hash=hash_api_key(raw_key), key_hint=key_hint(raw_key), name=name)
        session.add(row)
        session.commit()
        return _key_entry(kind, row), raw_key


def rename_workspace_key(client_id: int, kind: str, key_id: str, name: str) -> Optional[dict]:
    with SessionLocal() as session:
        client = session.get(ClientModel, client_id)
        if client is None:
            return None
        if key_id == WORKSPACE_KEY_ID:
            if _workspace_key_entry(client, kind) is None:
                return None
            setattr(client, f"{kind}_key_name", name)
            session.commit()
            return _workspace_key_entry(client, kind)
        model = PublicKeyModel if kind == "public" else SecretKeyModel
        row = session.query(model).filter_by(client_id=client_id, id=_row_id(key_id), revoked_at=None).first() if _row_id(key_id) else None
        if row is None:
            return None
        row.name = name
        session.commit()
        return _key_entry(kind, row)


def delete_workspace_key(client_id: int, kind: str, key_id: str) -> bool:
    """Immediate: whatever uses the key gets 401s from now on. A deleted key never comes back."""
    with SessionLocal() as session:
        client = session.get(ClientModel, client_id)
        if client is None:
            return False
        if key_id == WORKSPACE_KEY_ID:
            if _workspace_key_entry(client, kind) is None:
                return False
            if kind == "public":
                # public_key_rotated_at: when a public key last stopped working (latest_public_key_disabled_at).
                client.public_key_hash, client.public_key_hint, client.public_key_rotated_at = None, None, utcnow()
            else:
                client.secret_key_hash, client.secret_key_hint = None, None
            session.commit()
            api_keys_changed()
            return True
        model = PublicKeyModel if kind == "public" else SecretKeyModel
        row_id = _row_id(key_id)
        if row_id is None:
            return False
        result = session.query(model).filter_by(client_id=client_id, id=row_id, revoked_at=None).update({"revoked_at": utcnow()})
        session.commit()
        api_keys_changed()
        return result > 0


def _row_id(key_id: str) -> Optional[int]:
    return int(key_id) if key_id.isdigit() else None


def _public_key_row_to_dict(row: PublicKeyModel) -> dict:
    return {
        "id": row.id, "name": row.name, "key_hint": row.key_hint,
        # A revoked key is not handed out again.
        "public_key": row.key_value if row.revoked_at is None else None,
        "created_at": row.created_at, "last_used_at": row.last_used_at, "revoked_at": row.revoked_at,
    }


def create_site_public_key(client_id: int, name: str, enforce_limit: bool = True) -> tuple[dict, str]:
    """Returns (row_dict, raw_key). The workspace's other public keys keep working. The value is
    kept (key_value): a public key is public, and the console hands it out in code. Held to
    MAX_KEYS_PER_KIND, except for a platform's app (enforce_limit=False)."""
    raw_key = generate_api_key("pk")
    with SessionLocal() as session:
        if enforce_limit and _count_active_keys(session, client_id, "public") >= MAX_KEYS_PER_KIND:
            raise TooManyPublicKeysError(_too_many("public"))
        row = PublicKeyModel(client_id=client_id, key_hash=hash_api_key(raw_key), key_hint=key_hint(raw_key), key_value=raw_key, name=name)
        session.add(row)
        session.commit()
        return _public_key_row_to_dict(row), raw_key


def list_site_public_keys(client_id: int) -> list[dict]:
    with SessionLocal() as session:
        rows = (
            session.query(PublicKeyModel)
            .filter_by(client_id=client_id)
            .order_by(PublicKeyModel.revoked_at.is_(None).desc(), PublicKeyModel.created_at.desc())
            .all()
        )
        return [_public_key_row_to_dict(r) for r in rows]


def revoke_site_public_key(client_id: int, key_id: int) -> bool:
    with SessionLocal() as session:
        result = (
            session.query(PublicKeyModel)
            .filter_by(client_id=client_id, id=key_id, revoked_at=None)
            .update({"revoked_at": utcnow()})
        )
        session.commit()
        api_keys_changed()
        return result > 0


def latest_public_key_disabled_at(client_id: int) -> Optional[datetime]:
    """When a public key of this workspace last stopped working: the workspace key regenerated
    (or issued), or a site key revoked - what get_health compares with the last recommend call."""
    with SessionLocal() as session:
        client = session.get(ClientModel, client_id)
        revoked = session.query(func.max(PublicKeyModel.revoked_at)).filter_by(client_id=client_id).scalar()
        times = [t for t in (client.public_key_rotated_at if client else None, revoked) if t is not None]
        return max(times, default=None)


def revoke_developer_key(client_id: int, key_id: int) -> bool:
    with SessionLocal() as session:
        result = (
            session.query(DeveloperKeyModel)
            .filter_by(client_id=client_id, id=key_id, revoked_at=None)
            .update({"revoked_at": utcnow()})
        )
        session.commit()
        return result > 0


def get_client_and_scopes_by_developer_key(raw_key: str) -> Optional[tuple[int, set[str]]]:
    """Resolves a raw developer key to (client_id, scopes) - None if unknown or revoked.
    Deliberately independent of get_client_and_scope_by_api_key: a developer key is never a
    valid credential for the secret/public-scoped endpoints, only for whatever calls this."""
    key_hash = hash_api_key(raw_key)
    with SessionLocal() as session:
        row = session.query(DeveloperKeyModel).filter_by(key_hash=key_hash, revoked_at=None).first()
        if row is None:
            return None
        session.query(DeveloperKeyModel).filter_by(id=row.id).update({"last_used_at": utcnow()})
        session.commit()
        return row.client_id, set(row.scopes or [])


# ---------------------------------------------------------------------------
# OAuth workspace grants - see OAuthWorkspaceGrantModel above.
# ---------------------------------------------------------------------------

def set_oauth_workspace_grant(supabase_user_id: str, oauth_client_id: str, client_id: int, access: str = "write") -> None:
    """The workspace this account's OAuth client acts on from now on, and what it may do there
    (the caller has checked the account owns it). Connecting again lifts an earlier removal."""
    with SessionLocal() as session:
        row = session.get(OAuthWorkspaceGrantModel, {"supabase_user_id": supabase_user_id, "oauth_client_id": oauth_client_id})
        if row is None:
            session.add(OAuthWorkspaceGrantModel(supabase_user_id=supabase_user_id, oauth_client_id=oauth_client_id, client_id=client_id, access=access))
        else:
            row.client_id = client_id
            row.access = access
            row.revoked_at = None
            row.updated_at = utcnow()
        session.commit()


def get_oauth_grant(supabase_user_id: str, oauth_client_id: str) -> Optional[dict[str, Any]]:
    with SessionLocal() as session:
        row = session.get(OAuthWorkspaceGrantModel, {"supabase_user_id": supabase_user_id, "oauth_client_id": oauth_client_id})
        if row is None:
            return None
        return {"client_id": row.client_id, "access": row.access, "revoked_at": row.revoked_at}


def revoke_oauth_grant(supabase_user_id: str, oauth_client_id: str, fallback_client_id: int) -> None:
    """The account removed this assistant: its access tokens issued until now are refused."""
    with SessionLocal() as session:
        row = session.get(OAuthWorkspaceGrantModel, {"supabase_user_id": supabase_user_id, "oauth_client_id": oauth_client_id})
        if row is None:
            row = OAuthWorkspaceGrantModel(supabase_user_id=supabase_user_id, oauth_client_id=oauth_client_id, client_id=fallback_client_id)
            session.add(row)
        row.revoked_at = utcnow()
        row.updated_at = utcnow()
        session.commit()


def get_oauth_workspace_grant(supabase_user_id: str, oauth_client_id: str) -> Optional[int]:
    with SessionLocal() as session:
        row = session.get(OAuthWorkspaceGrantModel, {"supabase_user_id": supabase_user_id, "oauth_client_id": oauth_client_id})
        return row.client_id if row else None


# ---------------------------------------------------------------------------
# Data sources - see DataSourceModel/DataSourceSyncRunModel/DataSourceItemModel above.
# Every lookup is scoped by client_id, which is the whole tenant-isolation guarantee: a
# source that doesn't belong to the caller's client_id simply doesn't exist as far as any
# of these functions are concerned (never a 403 that would leak whether the id exists for
# another tenant).
# ---------------------------------------------------------------------------

def _data_source_row_to_dict(row: DataSourceModel) -> dict:
    return {
        "id": row.id, "client_id": row.client_id, "name": row.name, "type": row.type,
        "product_type": row.product_type, "config": row.config or {},
        "has_credentials": row.credentials_encrypted is not None,
        "field_mapping": row.field_mapping, "sync_mode": row.sync_mode, "schedule": row.schedule,
        "status": row.status, "last_sync_at": row.last_sync_at, "last_success_at": row.last_success_at,
        "last_error": row.last_error, "cursor": row.cursor,
        "created_at": row.created_at, "updated_at": row.updated_at,
    }


def create_data_source(
    client_id: int, name: str, type_: str, product_type: str, config: dict,
    sync_mode: str, credentials_encrypted: Optional[str] = None, schedule: Optional[str] = None,
) -> dict:
    with SessionLocal() as session:
        row = DataSourceModel(
            client_id=client_id, name=name, type=type_, product_type=product_type,
            config=config, credentials_encrypted=credentials_encrypted,
            sync_mode=sync_mode, schedule=schedule, status="draft",
        )
        session.add(row)
        session.commit()
        return _data_source_row_to_dict(row)


def list_data_sources(client_id: int) -> list[dict]:
    with SessionLocal() as session:
        rows = session.query(DataSourceModel).filter_by(client_id=client_id).order_by(DataSourceModel.created_at.desc()).all()
        return [_data_source_row_to_dict(r) for r in rows]


def create_upgrade_request(client_id: int, payload: dict) -> dict:
    with SessionLocal() as session:
        row = UpgradeRequestModel(client_id=client_id, payload=payload)
        session.add(row)
        session.commit()
        return {"id": row.id, "client_id": row.client_id, "created_at": row.created_at}


def count_upgrade_requests_since(client_id: int, since: datetime) -> int:
    with SessionLocal() as session:
        return session.query(UpgradeRequestModel).filter(
            UpgradeRequestModel.client_id == client_id, UpgradeRequestModel.created_at >= since,
        ).count()


def mark_upgrade_request_emailed(request_id: int) -> None:
    with SessionLocal() as session:
        session.query(UpgradeRequestModel).filter_by(id=request_id).update({"emailed_at": utcnow(), "email_error": None})
        session.commit()


def mark_upgrade_request_email_failed(request_id: int, error: str) -> None:
    with SessionLocal() as session:
        session.query(UpgradeRequestModel).filter_by(id=request_id).update({"email_error": error[:500]})
        session.commit()


def _site_audit_row(row: "SiteAuditModel") -> dict:
    return {
        "id": row.id, "token": row.token, "url": row.url, "host": row.host, "score": row.score, "result": row.result,
        "created_at": row.created_at, "email": row.email, "email_submitted_at": row.email_submitted_at,
        "emailed_at": row.emailed_at, "email_error": row.email_error,
        "run_by_email": row.run_by_email, "run_by_admin": bool(row.run_by_admin),
        "followup_status": row.followup_status, "followup_at": row.followup_at, "followup_error": row.followup_error,
    }


def create_site_audit(url: str, host: Optional[str], score: Optional[int], result: dict, ip_hash: Optional[str],
                      run_by_email: Optional[str] = None, run_by_admin: bool = False) -> dict:
    with SessionLocal() as session:
        row = SiteAuditModel(token=secrets.token_urlsafe(18), url=url[:2000], host=(host or "")[:255] or None, score=score, result=result, ip_hash=ip_hash,
                             run_by_email=(run_by_email or "")[:320] or None, run_by_admin=run_by_admin)
        session.add(row)
        session.commit()
        return _site_audit_row(row)


def list_site_audits(search: Optional[str] = None, with_email: bool = False, hide_admin: bool = False,
                     limit: int = 100, offset: int = 0) -> tuple[list[dict], int]:
    """The back-office's list, newest first, without each report's body (`result`): the rows and the
    total that matches. `search` looks in the address, the site and the emails."""
    with SessionLocal() as session:
        query = session.query(SiteAuditModel)
        if search:
            like = f"%{search.strip()[:200]}%"
            query = query.filter(or_(SiteAuditModel.url.ilike(like), SiteAuditModel.host.ilike(like),
                                     SiteAuditModel.email.ilike(like), SiteAuditModel.run_by_email.ilike(like)))
        if with_email:
            query = query.filter(SiteAuditModel.email.isnot(None))
        if hide_admin:
            query = query.filter(SiteAuditModel.run_by_admin.is_(False))
        total = query.count()
        rows = query.order_by(SiteAuditModel.created_at.desc(), SiteAuditModel.id.desc()).offset(offset).limit(limit).all()
        return [_site_audit_row(row) for row in rows], total


def site_audit_stats(since: datetime) -> dict:
    """Counts for the back-office's header: audits, distinct sites, emails left, follow-ups sent."""
    with SessionLocal() as session:
        base = session.query(SiteAuditModel).filter(SiteAuditModel.run_by_admin.is_(False))
        recent = base.filter(SiteAuditModel.created_at >= since)
        return {
            "audits": base.count(),
            "audits_30d": recent.count(),
            "sites": base.with_entities(func.count(func.distinct(SiteAuditModel.host))).scalar() or 0,
            "emails": base.with_entities(func.count(func.distinct(func.lower(SiteAuditModel.email)))).filter(SiteAuditModel.email.isnot(None)).scalar() or 0,
            "emails_30d": recent.filter(SiteAuditModel.email.isnot(None)).count(),
            "followups_sent": base.filter(SiteAuditModel.followup_status == "sent").count(),
            "average_score": base.with_entities(func.avg(SiteAuditModel.score)).scalar(),
        }


def site_audit_leads() -> list[dict]:
    """One line per email address that asked for a full report: its latest audit first."""
    with SessionLocal() as session:
        rows = (session.query(SiteAuditModel).filter(SiteAuditModel.email.isnot(None), SiteAuditModel.run_by_admin.is_(False))
                .order_by(SiteAuditModel.email_submitted_at.desc().nullslast(), SiteAuditModel.id.desc()).all())
    leads: dict[str, dict] = {}
    for row in rows:
        key = row.email.strip().lower()
        lead = leads.get(key)
        if lead is None:
            leads[key] = {"email": row.email.strip(), "audits": 1, "hosts": [row.host] if row.host else [],
                          "last_score": row.score, "last_url": row.url, "last_at": row.email_submitted_at or row.created_at,
                          "language": "en" if (row.result or {}).get("language") == "en" else "fr",
                          "followup_status": row.followup_status, "followup_at": row.followup_at}
        else:
            lead["audits"] += 1
            if row.host and row.host not in lead["hosts"]:
                lead["hosts"].append(row.host)
            if lead["followup_status"] is None and row.followup_status:
                lead["followup_status"], lead["followup_at"] = row.followup_status, row.followup_at
    return list(leads.values())


def due_site_audit_followups(before: datetime, after: datetime) -> list[dict]:
    """Audits whose full report was asked for between `after` and `before` and that have no
    follow-up outcome yet - oldest first."""
    with SessionLocal() as session:
        rows = (session.query(SiteAuditModel)
                .filter(SiteAuditModel.email.isnot(None), SiteAuditModel.followup_status.is_(None),
                        SiteAuditModel.email_submitted_at <= before, SiteAuditModel.email_submitted_at >= after)
                .order_by(SiteAuditModel.email_submitted_at).all())
        return [_site_audit_row(row) for row in rows]


def site_audit_followup_sent_to(email: str) -> bool:
    """Whether this address already got a follow-up (or is getting one), from any audit: one per
    address, ever."""
    with SessionLocal() as session:
        return session.query(SiteAuditModel).filter(func.lower(SiteAuditModel.email) == email.strip().lower(),
                                                    SiteAuditModel.followup_status.in_(("sent", "sending"))).count() > 0


def claim_site_audit_followup(token: str) -> bool:
    """True for the one caller that may send this audit's follow-up. "sending" until its outcome is
    marked: whatever happens meanwhile, nobody else sends it."""
    with SessionLocal() as session:
        claimed = session.query(SiteAuditModel).filter(SiteAuditModel.token == token, SiteAuditModel.followup_status.is_(None)).update(
            {"followup_status": "sending", "followup_at": utcnow()}, synchronize_session=False)
        session.commit()
        return claimed == 1


def close_interrupted_site_audit_followups(before: datetime) -> int:
    """The API stopped between sending a follow-up and noting it: it may have left, so it is not
    sent again."""
    with SessionLocal() as session:
        closed = session.query(SiteAuditModel).filter(SiteAuditModel.followup_status == "sending", SiteAuditModel.followup_at < before).update(
            {"followup_status": "failed", "followup_error": "interrupted while sending: not sent again"}, synchronize_session=False)
        session.commit()
        return closed


def mark_site_audit_followup(token: str, status: str, error: Optional[str] = None) -> None:
    with SessionLocal() as session:
        session.query(SiteAuditModel).filter_by(token=token).update(
            {"followup_status": status, "followup_at": utcnow(), "followup_error": (error or "")[:500] or None})
        session.commit()


def workspaces_for_email(email: str) -> list[dict]:
    """The workspaces of the account(s) behind an address (clients.contact_email follows the account's
    email), each with its number of catalog items - for the audit's follow-up."""
    with SessionLocal() as session:
        rows = session.execute(text("""
            SELECT c.id, (SELECT COUNT(*) FROM products p WHERE p.client_id = c.id) AS item_count,
                   (SELECT COUNT(*) FROM data_sources d WHERE d.client_id = c.id) AS data_source_count
            FROM clients c WHERE lower(c.contact_email) = :email
        """), {"email": email.strip().lower()}).mappings().all()
        return [dict(r) for r in rows]


def get_site_audit(token: str) -> Optional[dict]:
    with SessionLocal() as session:
        row = session.query(SiteAuditModel).filter_by(token=token).first()
        return _site_audit_row(row) if row else None


def count_site_audits_since(ip_hash: str, since: datetime, with_email: bool = False) -> int:
    with SessionLocal() as session:
        query = session.query(SiteAuditModel).filter(SiteAuditModel.ip_hash == ip_hash)
        if with_email:
            query = query.filter(SiteAuditModel.email_submitted_at >= since)
        else:
            query = query.filter(SiteAuditModel.created_at >= since)
        return query.count()


def set_site_audit_email(token: str, email: str) -> None:
    with SessionLocal() as session:
        session.query(SiteAuditModel).filter_by(token=token).update({"email": email[:320], "email_submitted_at": utcnow()})
        session.commit()


def mark_site_audit_emailed(token: str) -> None:
    with SessionLocal() as session:
        session.query(SiteAuditModel).filter_by(token=token).update({"emailed_at": utcnow(), "email_error": None})
        session.commit()


def mark_site_audit_email_failed(token: str, error: str) -> None:
    with SessionLocal() as session:
        session.query(SiteAuditModel).filter_by(token=token).update({"email_error": error[:500]})
        session.commit()


def count_data_sources(client_id: int) -> int:
    """Used to enforce PLAN_LIMITS' data_source_limit - the free plan gets exactly one
    catalog connection; more requires the Pro plan."""
    with SessionLocal() as session:
        return session.query(DataSourceModel).filter_by(client_id=client_id).count()


def get_data_source(client_id: int, data_source_id: int) -> Optional[dict]:
    with SessionLocal() as session:
        row = session.query(DataSourceModel).filter_by(client_id=client_id, id=data_source_id).first()
        return _data_source_row_to_dict(row) if row else None


def _get_data_source_row(session, client_id: int, data_source_id: int) -> Optional[DataSourceModel]:
    return session.query(DataSourceModel).filter_by(client_id=client_id, id=data_source_id).first()


def update_data_source(client_id: int, data_source_id: int, **fields: Any) -> Optional[dict]:
    """Generic field-by-field update - callers pass only the columns they want changed
    (name, config, field_mapping, sync_mode, schedule, credentials_encrypted, status,
    last_sync_at, last_success_at, last_error, cursor, push_secret_hash)."""
    with SessionLocal() as session:
        row = _get_data_source_row(session, client_id, data_source_id)
        if row is None:
            return None
        for key, value in fields.items():
            setattr(row, key, value)
        row.updated_at = utcnow()
        session.commit()
        return _data_source_row_to_dict(row)


def delete_data_source(client_id: int, data_source_id: int) -> bool:
    with SessionLocal() as session:
        row = _get_data_source_row(session, client_id, data_source_id)
        if row is None:
            return False
        run_ids = [r.id for r in session.query(DataSourceSyncRunModel.id).filter_by(data_source_id=row.id).all()]
        session.query(DataSourceItemModel).filter_by(data_source_id=row.id).delete()
        session.query(DataSourceSyncChangeModel).filter_by(data_source_id=row.id).delete()
        session.query(StoredFileModel).filter_by(kind="upload", ref_id=row.id).delete()
        if run_ids:
            session.query(DataSourceSyncRunModel).filter(DataSourceSyncRunModel.id.in_(run_ids)).delete(synchronize_session=False)
        session.delete(row)
        session.commit()
        return True


def get_data_source_by_id_any_client(data_source_id: int) -> Optional[dict]:
    """Not tenant-scoped - only for the push ingress (POST /data-sources/{id}/push), which
    authenticates with the source's own push secret rather than a tenant API key, so it has
    no client_id to scope by yet when it first looks the row up."""
    with SessionLocal() as session:
        row = session.get(DataSourceModel, data_source_id)
        return _data_source_row_to_dict(row) if row else None


def set_data_source_push_secret_hash(data_source_id: int, secret_hash: Optional[str]) -> None:
    with SessionLocal() as session:
        session.query(DataSourceModel).filter_by(id=data_source_id).update({"push_secret_hash": secret_hash})
        session.commit()


def verify_data_source_push_secret(data_source_id: int, raw_secret: str) -> bool:
    with SessionLocal() as session:
        row = session.get(DataSourceModel, data_source_id)
        if row is None or row.push_secret_hash is None:
            return False
        return row.push_secret_hash == hash_api_key(raw_secret)


def get_data_source_credentials_encrypted(client_id: int, data_source_id: int) -> Optional[str]:
    """The raw encrypted blob, for the sync engine's own use only - never returned by any API
    response (_data_source_row_to_dict exposes just `has_credentials: bool`)."""
    with SessionLocal() as session:
        row = _get_data_source_row(session, client_id, data_source_id)
        return row.credentials_encrypted if row else None


def get_last_item_write_at(client_id: int, product_type: str) -> Optional[datetime]:
    """Most recent ProductModel.updated_at for this catalog - used by push-mode sources
    (WooCommerce, generic webhook) to report "last sync" activity that actually happened
    outside the sync engine (see the WooCommerce connector's docstring)."""
    with SessionLocal() as session:
        return session.query(ProductModel.updated_at).filter_by(
            client_id=client_id, product_type=product_type,
        ).order_by(ProductModel.updated_at.desc()).limit(1).scalar()


# ---------------------------------------------------------------------------
# Data source sync runs - one row per sync attempt, written by sync_engine.SyncEngine.
# ---------------------------------------------------------------------------

def _sync_run_row_to_dict(row: DataSourceSyncRunModel) -> dict:
    return {
        "id": row.id, "data_source_id": row.data_source_id, "mode": row.mode, "status": row.status,
        "started_at": row.started_at, "finished_at": row.finished_at,
        "items_fetched": row.items_fetched, "items_upserted": row.items_upserted,
        "items_deleted": row.items_deleted, "items_failed": row.items_failed,
        "error_summary": row.error_summary,
    }


def start_sync_run(data_source_id: int, mode: str) -> dict:
    with SessionLocal() as session:
        row = DataSourceSyncRunModel(data_source_id=data_source_id, mode=mode, status="running")
        session.add(row)
        session.commit()
        return _sync_run_row_to_dict(row)


def finish_sync_run(
    run_id: int, status: str, items_fetched: int, items_upserted: int,
    items_deleted: int, items_failed: int, error_summary: Optional[str] = None,
) -> None:
    with SessionLocal() as session:
        session.query(DataSourceSyncRunModel).filter_by(id=run_id).update({
            "status": status, "finished_at": utcnow(), "items_fetched": items_fetched,
            "items_upserted": items_upserted, "items_deleted": items_deleted,
            "items_failed": items_failed, "error_summary": error_summary,
        })
        session.commit()


def list_sync_runs(data_source_id: int, limit: int = 20) -> list[dict]:
    with SessionLocal() as session:
        rows = (
            session.query(DataSourceSyncRunModel)
            .filter_by(data_source_id=data_source_id)
            .order_by(DataSourceSyncRunModel.started_at.desc())
            .limit(limit)
            .all()
        )
        return [_sync_run_row_to_dict(r) for r in rows]


def get_sync_run(data_source_id: int, run_id: int) -> Optional[dict]:
    with SessionLocal() as session:
        row = session.query(DataSourceSyncRunModel).filter_by(id=run_id, data_source_id=data_source_id).first()
        return _sync_run_row_to_dict(row) if row else None


def count_syncs_today(data_source_id: int) -> int:
    """How many sync runs were already started today for this source - used to enforce
    PLAN_LIMITS' manual_sync_daily_limit, same day-boundary convention as
    count_trainings_today. A failed run that saved nothing (bad credentials, a plan limit)
    doesn't use up the day's sync: the developer fixes the cause and tries again."""
    with SessionLocal() as session:
        start_of_day = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        return session.query(DataSourceSyncRunModel).filter(
            DataSourceSyncRunModel.data_source_id == data_source_id,
            DataSourceSyncRunModel.started_at >= start_of_day,
            # "partial" too: runs recorded before failed-with-nothing-saved got its own status.
            ~(DataSourceSyncRunModel.status.in_(("failed", "partial")) & (func.coalesce(DataSourceSyncRunModel.items_upserted, 0) == 0)),
        ).count()


# ---------------------------------------------------------------------------
# Sync change log - what each run added, updated, removed or rejected (sync_changes.py builds it).
# ---------------------------------------------------------------------------

SYNC_CHANGES_PER_RUN = 500
SYNC_CHANGES_KEEP_DAYS = 90


def record_sync_changes(data_source_id: int, run_id: int, changes: list[dict]) -> None:
    """Writes a run's change log (already capped by the caller) and drops this source's entries
    older than SYNC_CHANGES_KEEP_DAYS. Best effort: a log that can't be written never fails the
    sync it describes."""
    try:
        with SessionLocal() as session:
            session.add_all(
                DataSourceSyncChangeModel(
                    run_id=run_id, data_source_id=data_source_id, external_id=str(c["external_id"])[:255],
                    title=(c.get("title") or None) and str(c["title"])[:300], action=c["action"],
                    fields=c.get("fields") or None, message=(c.get("message") or None) and str(c["message"])[:500],
                )
                for c in changes[:SYNC_CHANGES_PER_RUN]
            )
            session.query(DataSourceSyncChangeModel).filter(
                DataSourceSyncChangeModel.data_source_id == data_source_id,
                DataSourceSyncChangeModel.created_at < utcnow() - timedelta(days=SYNC_CHANGES_KEEP_DAYS),
            ).delete(synchronize_session=False)
            session.commit()
    except Exception as error:  # noqa: BLE001 - the log is informative, the sync already happened
        print(f"Sync change log not written (non-fatal): {error}")


def list_sync_changes(data_source_id: int, run_id: int) -> list[dict]:
    with SessionLocal() as session:
        rows = (
            session.query(DataSourceSyncChangeModel)
            .filter_by(data_source_id=data_source_id, run_id=run_id)
            .order_by(DataSourceSyncChangeModel.id)
            .limit(SYNC_CHANGES_PER_RUN)
            .all()
        )
        return [
            {"external_id": r.external_id, "title": r.title, "action": r.action, "fields": r.fields or [], "message": r.message}
            for r in rows
        ]


def sync_change_counts(data_source_id: int, run_ids: list[int]) -> dict[int, dict[str, int]]:
    """{run_id: {"added": n, "updated": n, ...}} for the runs whose log exists - the breakdown
    of items_upserted the run row itself doesn't keep."""
    if not run_ids:
        return {}
    with SessionLocal() as session:
        rows = (
            session.query(DataSourceSyncChangeModel.run_id, DataSourceSyncChangeModel.action, func.count())
            .filter(DataSourceSyncChangeModel.data_source_id == data_source_id, DataSourceSyncChangeModel.run_id.in_(run_ids))
            .group_by(DataSourceSyncChangeModel.run_id, DataSourceSyncChangeModel.action)
            .all()
        )
    counts: dict[int, dict[str, int]] = {}
    for run_id, action, n in rows:
        counts.setdefault(run_id, {})[action] = n
    return counts


def catalog_items_by_external_ids(client_id: int, product_type: str, external_ids: list[str]) -> dict[str, dict]:
    """{external_id: {"title", "description", "properties"}} for the ids among these that are in
    the catalog right now - what a sync compares an item with before writing it."""
    if not external_ids:
        return {}
    found: dict[str, dict] = {}
    with SessionLocal() as session:
        for start in range(0, len(external_ids), 1000):
            rows = session.query(
                IdMapModel.external_id, ProductModel.title, ProductModel.description, ProductModel.properties,
            ).join(
                ProductModel,
                (ProductModel.client_id == IdMapModel.client_id)
                & (ProductModel.product_type == IdMapModel.product_type)
                & (ProductModel.work_id == IdMapModel.internal_id),
            ).filter(
                IdMapModel.client_id == client_id, IdMapModel.product_type == product_type, IdMapModel.kind == KIND_ITEM,
                IdMapModel.external_id.in_(external_ids[start:start + 1000]),
            ).all()
            for r in rows:
                found[r.external_id] = {"title": r.title, "description": r.description, "properties": r.properties or {}}
    return found


# ---------------------------------------------------------------------------
# Sites seen calling LIKYLY (Origin of browser calls) - see ClientSiteModel.
# ---------------------------------------------------------------------------

def record_client_site(client_id: int, origin: str) -> None:
    with SessionLocal() as session:
        session.execute(
            pg_insert(ClientSiteModel)
            .values(client_id=client_id, origin=origin[:255], first_seen_at=utcnow(), last_seen_at=utcnow())
            .on_conflict_do_update(index_elements=["client_id", "origin"], set_={"last_seen_at": utcnow()})
        )
        session.commit()


def list_client_sites(client_id: int) -> list[dict]:
    with SessionLocal() as session:
        rows = session.query(ClientSiteModel).filter_by(client_id=client_id).order_by(ClientSiteModel.last_seen_at.desc()).all()
        return [{"origin": r.origin, "first_seen_at": r.first_seen_at, "last_seen_at": r.last_seen_at} for r in rows]


def list_client_integrations(client_id: int) -> list[dict]:
    """The SDKs, plugins and tools this workspace's keys were seen with (client_integrations)."""
    with SessionLocal() as session:
        rows = session.query(ClientIntegrationModel).filter_by(client_id=client_id).order_by(ClientIntegrationModel.last_seen_at.desc()).all()
        return [
            {"agent": r.agent, "version": r.version, "platform": r.platform, "first_seen_at": r.first_seen_at, "last_seen_at": r.last_seen_at}
            for r in rows
        ]


# ---------------------------------------------------------------------------
# Data source items - content-hash + tombstone bookkeeping, written by sync_engine.
# ---------------------------------------------------------------------------

def get_data_source_item_hashes(data_source_id: int) -> dict[str, str]:
    """external_id -> content_hash for every item this source has ever produced - the
    baseline a full sync diffs against to find deletions (an id present here but absent
    from the new listing) and to skip re-upserting an id whose hash hasn't changed."""
    with SessionLocal() as session:
        rows = session.query(DataSourceItemModel.external_id, DataSourceItemModel.content_hash).filter_by(data_source_id=data_source_id).all()
        return {r.external_id: r.content_hash for r in rows}


def upsert_data_source_item_hashes(data_source_id: int, run_id: int, hashes: dict[str, str]) -> None:
    if not hashes:
        return
    with SessionLocal() as session:
        for external_id, content_hash in hashes.items():
            stmt = pg_insert(DataSourceItemModel).values(
                data_source_id=data_source_id, external_id=external_id,
                content_hash=content_hash, last_seen_run_id=run_id, updated_at=utcnow(),
            ).on_conflict_do_update(
                index_elements=["data_source_id", "external_id"],
                set_={"content_hash": content_hash, "last_seen_run_id": run_id, "updated_at": utcnow()},
            )
            session.execute(stmt)
        session.commit()


def catalog_external_item_ids(client_id: int, product_type: str) -> set[str]:
    """The external ids of the items really in this catalog right now. A full sync trusts a
    stored content hash only for these: an item missing from the catalog (a refused upsert,
    a catalog emptied from the console) is re-sent even though its hash didn't change."""
    with SessionLocal() as session:
        rows = session.query(IdMapModel.external_id).join(
            ProductModel,
            (ProductModel.client_id == IdMapModel.client_id)
            & (ProductModel.product_type == IdMapModel.product_type)
            & (ProductModel.work_id == IdMapModel.internal_id),
        ).filter(
            IdMapModel.client_id == client_id, IdMapModel.product_type == product_type, IdMapModel.kind == KIND_ITEM,
        ).all()
        return {r.external_id for r in rows}


def delete_data_source_item_hashes(data_source_id: int, external_ids: list[str]) -> None:
    if not external_ids:
        return
    with SessionLocal() as session:
        session.query(DataSourceItemModel).filter(
            DataSourceItemModel.data_source_id == data_source_id,
            DataSourceItemModel.external_id.in_(external_ids),
        ).delete(synchronize_session=False)
        session.commit()


# ---------------------------------------------------------------------------
# Placements - see PlacementModel above. Every lookup is scoped by client_id, same
# tenant-isolation guarantee as the data-source functions: a slug that belongs to another
# tenant simply doesn't exist as far as any of these are concerned.
# ---------------------------------------------------------------------------

def _placement_row_to_dict(row: PlacementModel) -> dict:
    return {
        "client_id": row.client_id, "slug": row.slug, "name": row.name,
        "context_type": row.context_type, "product_type": row.product_type,
        "limit": row.limit, "audience": row.audience, "strategy": row.strategy,
        "signals": row.signals or {}, "fallback_strategy": row.fallback_strategy,
        "filters": row.filters or {}, "business_rules": row.business_rules or {},
        "tracking_configuration": row.tracking_configuration or {},
        "enabled": row.enabled, "version": row.version,
        "created_at": row.created_at, "updated_at": row.updated_at,
    }


def create_placement(client_id: int, slug: str, **fields: Any) -> dict:
    with SessionLocal() as session:
        row = PlacementModel(client_id=client_id, slug=slug, **fields)
        session.add(row)
        session.commit()
        hot_cache.drop("placement", client_id, slug)
        return _placement_row_to_dict(row)


def list_placements(client_id: int) -> list[dict]:
    with SessionLocal() as session:
        rows = session.query(PlacementModel).filter_by(client_id=client_id).order_by(PlacementModel.created_at.desc()).all()
        return [_placement_row_to_dict(r) for r in rows]


def get_placement(client_id: int, slug: str) -> Optional[dict]:
    """Read on every recommendation call: kept a minute, dropped by the writes below."""
    return hot_cache.get_or_load(("placement", client_id, slug), lambda: _load_placement(client_id, slug))


def _load_placement(client_id: int, slug: str) -> Optional[dict]:
    with SessionLocal() as session:
        row = session.get(PlacementModel, {"client_id": client_id, "slug": slug})
        return _placement_row_to_dict(row) if row else None


def update_placement(client_id: int, slug: str, **fields: Any) -> Optional[dict]:
    """Generic field-by-field update, like update_data_source - bumps `version` on every
    call, whatever changed, so a caller can tell a config has moved on without diffing it."""
    with SessionLocal() as session:
        row = session.get(PlacementModel, {"client_id": client_id, "slug": slug})
        if row is None:
            return None
        for key, value in fields.items():
            setattr(row, key, value)
        row.version += 1
        row.updated_at = utcnow()
        session.commit()
        hot_cache.drop("placement", client_id, slug)
        return _placement_row_to_dict(row)


def delete_placement(client_id: int, slug: str) -> bool:
    with SessionLocal() as session:
        row = session.get(PlacementModel, {"client_id": client_id, "slug": slug})
        if row is None:
            return False
        session.delete(row)
        session.commit()
        hot_cache.drop("placement", client_id, slug)
        return True


# ---------------------------------------------------------------------------
# Session identity - linking an anonymous session's past interactions to a user once they're
# known, and the read-only counts get_placement_health / the MCP validator tools are built on.
# ---------------------------------------------------------------------------

def link_session_to_user(client_id: int, product_type: str, session_id: str, internal_user_id: int) -> int:
    """The one UPDATE IdMapModel's own sibling, InteractionModel, already documented as the
    whole mechanism ("lets a later job stitch an anonymous session's history onto the user
    once they log in ... one UPDATE is all it takes") - only rows not already attributed to a
    user (user_id IS NULL) are touched, so a session that already has its own history stays
    that way rather than being silently reassigned. Returns how many rows were updated."""
    write_waiting_events()
    with SessionLocal() as session:
        result = session.query(InteractionModel).filter(
            InteractionModel.client_id == client_id, InteractionModel.product_type == product_type,
            InteractionModel.session_id == session_id, InteractionModel.user_id.is_(None),
        ).update({"user_id": internal_user_id}, synchronize_session=False)
        session.commit()
        return result


def count_recent_recommendation_calls(client_id: int, placement: str, since) -> dict[str, int]:
    """total / with an item_id / with a session_id, for get_placement_health's "recommendations
    requested" / "current item supplied" / "anonymous session supplied" checks - and the last
    call's time (None without any), for its "public key regenerated since" check."""
    with SessionLocal() as session:
        rows = session.query(RecommendationModel.item_id, RecommendationModel.session_id, RecommendationModel.created_at).filter(
            RecommendationModel.client_id == client_id, RecommendationModel.placement == placement,
            RecommendationModel.created_at >= since,
        ).all()
        return {
            "total": len(rows),
            "with_item": sum(1 for r in rows if r.item_id is not None),
            "with_session": sum(1 for r in rows if r.session_id is not None),
            "last_at": max((r.created_at for r in rows), default=None),
        }


def count_recent_interactions_by_type(client_id: int, event_type: str, since, placement: Optional[str] = None, until=None) -> int:
    """Placement-scoped for impression/click (only what this placement itself surfaced);
    catalog-wide (placement=None) for view/add_to_cart/purchase, which aren't always tagged to
    one placement - a store-wide funnel event, not a recommendation-attribution one. `until`:
    open-ended (through now) unless given - only the performance dashboard's summary bounds it."""
    write_waiting_events()
    with SessionLocal() as session:
        query = session.query(InteractionModel).filter(
            InteractionModel.client_id == client_id, InteractionModel.event_type == event_type,
            InteractionModel.occurred_at >= since,
        )
        if until is not None:
            query = query.filter(InteractionModel.occurred_at <= until)
        if placement is not None:
            query = query.filter(InteractionModel.placement == placement)
        return query.count()


def list_recent_recommendation_calls(client_id: int, placement: str, since, limit: int = 20) -> list[dict]:
    with SessionLocal() as session:
        rows = (
            session.query(RecommendationModel)
            .filter(RecommendationModel.client_id == client_id, RecommendationModel.placement == placement, RecommendationModel.created_at >= since)
            .order_by(RecommendationModel.created_at.desc())
            .limit(limit)
            .all()
        )
        return [
            {
                "recommendation_id": r.recommendation_id, "strategy": r.strategy, "item_id": r.item_id,
                "user_id": r.user_id, "session_id": r.session_id, "created_at": r.created_at,
            }
            for r in rows
        ]


def list_recent_interactions(client_id: int, event_types: list[str], since, limit: int = 20, placement: Optional[str] = None) -> list[dict]:
    """external item_id, resolved from the internal work_id each row actually stores - see
    IdMapModel. `placement` narrows to one placement's own tagged rows when given."""
    write_waiting_events()
    with SessionLocal() as session:
        query = session.query(InteractionModel).filter(
            InteractionModel.client_id == client_id, InteractionModel.event_type.in_(event_types),
            InteractionModel.occurred_at >= since,
        )
        if placement is not None:
            query = query.filter(InteractionModel.placement == placement)
        rows = query.order_by(InteractionModel.occurred_at.desc()).limit(limit).all()

    external_by_product_type: dict[str, dict[int, str]] = {}
    results = []
    for r in rows:
        externals = external_by_product_type.get(r.product_type)
        if externals is None:
            externals = resolve_external_ids(client_id, r.product_type, KIND_ITEM, [row.work_id for row in rows if row.product_type == r.product_type])
            external_by_product_type[r.product_type] = externals
        results.append({
            "event_type": r.event_type, "item_id": externals.get(r.work_id, str(r.work_id)),
            "session_id": r.session_id, "occurred_at": r.occurred_at,
        })
    return results


def recommendation_performance_summary(client_id: int, since, until=None, placement: Optional[str] = None) -> dict[str, Any]:
    """Recommendations served, impressions and clicks received (and CTR) in [since, until] - the
    always-available Free-tier totals, and the top line the Pro detail view (timeseries/
    by-placement/revenue) extends. No pre-aggregation table exists yet - plain counts over
    indexed columns, fine at today's scale."""
    with SessionLocal() as session:
        rec_query = session.query(func.count(RecommendationModel.recommendation_id)).filter(
            RecommendationModel.client_id == client_id, RecommendationModel.created_at >= since,
        )
        if until is not None:
            rec_query = rec_query.filter(RecommendationModel.created_at <= until)
        if placement is not None:
            rec_query = rec_query.filter(RecommendationModel.placement == placement)
        served = rec_query.scalar() or 0

    impressions = count_recent_interactions_by_type(client_id, "impression", since, placement=placement, until=until)
    clicks = count_recent_interactions_by_type(client_id, "click", since, placement=placement, until=until)
    ctr = round(clicks / impressions, 4) if impressions else 0.0
    return {"recommendations_served": served, "impressions": impressions, "clicks": clicks, "ctr": ctr}


def recommendation_performance_timeseries(client_id: int, since, until=None, placement: Optional[str] = None) -> list[dict[str, Any]]:
    """One row per calendar day with any activity in [since, until] - the daily trend."""
    with SessionLocal() as session:
        rec_query = session.query(
            func.date_trunc("day", RecommendationModel.created_at).label("day"),
            func.count(RecommendationModel.recommendation_id).label("served"),
        ).filter(RecommendationModel.client_id == client_id, RecommendationModel.created_at >= since)
        if until is not None:
            rec_query = rec_query.filter(RecommendationModel.created_at <= until)
        if placement is not None:
            rec_query = rec_query.filter(RecommendationModel.placement == placement)
        served_by_day = {row.day.date(): row.served for row in rec_query.group_by("day").all()}

        interaction_query = session.query(
            func.date_trunc("day", InteractionModel.occurred_at).label("day"),
            InteractionModel.event_type,
            func.count(InteractionModel.id).label("n"),
        ).filter(
            InteractionModel.client_id == client_id, InteractionModel.occurred_at >= since,
            InteractionModel.event_type.in_(["impression", "click"]),
        )
        if until is not None:
            interaction_query = interaction_query.filter(InteractionModel.occurred_at <= until)
        if placement is not None:
            interaction_query = interaction_query.filter(InteractionModel.placement == placement)
        interaction_rows = interaction_query.group_by("day", InteractionModel.event_type).all()

    impressions_by_day: dict[Any, int] = {}
    clicks_by_day: dict[Any, int] = {}
    for row in interaction_rows:
        day = row.day.date()
        (impressions_by_day if row.event_type == "impression" else clicks_by_day)[day] = row.n

    days = sorted(set(served_by_day) | set(impressions_by_day) | set(clicks_by_day))
    result = []
    for day in days:
        impressions = impressions_by_day.get(day, 0)
        clicks = clicks_by_day.get(day, 0)
        result.append({
            "date": day.isoformat(),
            "recommendations_served": served_by_day.get(day, 0),
            "impressions": impressions,
            "clicks": clicks,
            "ctr": round(clicks / impressions, 4) if impressions else 0.0,
        })
    return result


def recommendation_performance_by_placement(client_id: int, since, until=None) -> list[dict[str, Any]]:
    """One row per placement with any activity in [since, until] - the per-placement breakdown."""
    with SessionLocal() as session:
        rec_query = session.query(
            RecommendationModel.placement, func.count(RecommendationModel.recommendation_id).label("served"),
        ).filter(
            RecommendationModel.client_id == client_id, RecommendationModel.created_at >= since,
            RecommendationModel.placement.isnot(None),
        )
        if until is not None:
            rec_query = rec_query.filter(RecommendationModel.created_at <= until)
        served_rows = rec_query.group_by(RecommendationModel.placement).all()

        interaction_query = session.query(
            InteractionModel.placement, InteractionModel.event_type, func.count(InteractionModel.id).label("n"),
        ).filter(
            InteractionModel.client_id == client_id, InteractionModel.occurred_at >= since,
            InteractionModel.event_type.in_(["impression", "click"]), InteractionModel.placement.isnot(None),
        )
        if until is not None:
            interaction_query = interaction_query.filter(InteractionModel.occurred_at <= until)
        interaction_rows = interaction_query.group_by(InteractionModel.placement, InteractionModel.event_type).all()

    served_by_placement = {row.placement: row.served for row in served_rows}
    impressions_by_placement: dict[str, int] = {}
    clicks_by_placement: dict[str, int] = {}
    for row in interaction_rows:
        (impressions_by_placement if row.event_type == "impression" else clicks_by_placement)[row.placement] = row.n

    placements = sorted(set(served_by_placement) | set(impressions_by_placement) | set(clicks_by_placement))
    result = []
    for slug in placements:
        impressions = impressions_by_placement.get(slug, 0)
        clicks = clicks_by_placement.get(slug, 0)
        result.append({
            "placement": slug,
            "recommendations_served": served_by_placement.get(slug, 0),
            "impressions": impressions,
            "clicks": clicks,
            "ctr": round(clicks / impressions, 4) if impressions else 0.0,
        })
    return result


def recommendation_performance_by_strategy(client_id: int, product_type: str, since) -> list[dict[str, Any]]:
    """One row per engine that actually served this catalog since `since` (the strategy stored
    on each recommendation, after any fallback): how many recommendations it served and the
    impressions, clicks, add-to-carts and purchases attributed to them through their
    recommendation_id. What "how is the model doing in production" means, next to the
    offline precision@k of the trained versions."""
    tracked = ("impression", "click", "add_to_cart", "purchase")
    with SessionLocal() as session:
        served_rows = session.query(
            RecommendationModel.strategy, func.count(RecommendationModel.recommendation_id).label("served"),
        ).filter(
            RecommendationModel.client_id == client_id, RecommendationModel.product_type == product_type,
            RecommendationModel.created_at >= since,
        ).group_by(RecommendationModel.strategy).all()

        event_rows = session.query(
            RecommendationModel.strategy, InteractionModel.event_type, func.count(InteractionModel.id).label("n"),
        ).join(
            RecommendationModel,
            (RecommendationModel.recommendation_id == InteractionModel.recommendation_id)
            & (RecommendationModel.client_id == InteractionModel.client_id),
        ).filter(
            InteractionModel.client_id == client_id, RecommendationModel.product_type == product_type,
            InteractionModel.occurred_at >= since, InteractionModel.event_type.in_(tracked),
        ).group_by(RecommendationModel.strategy, InteractionModel.event_type).all()

    counts: dict[str, dict[str, int]] = {}
    for row in served_rows:
        counts.setdefault(row.strategy, {})["served"] = row.served
    for row in event_rows:
        counts.setdefault(row.strategy, {})[row.event_type] = row.n

    result = []
    for strategy in sorted(counts, key=lambda s: -counts[s].get("served", 0)):
        c = counts[strategy]
        impressions, clicks = c.get("impression", 0), c.get("click", 0)
        result.append({
            "strategy": strategy,
            "recommendations_served": c.get("served", 0),
            "impressions": impressions,
            "clicks": clicks,
            "add_to_carts": c.get("add_to_cart", 0),
            "purchases": c.get("purchase", 0),
            "ctr": round(clicks / impressions, 4) if impressions else None,
        })
    return result


def recommendation_attributed_revenue(client_id: int, since, until=None, placement: Optional[str] = None) -> dict[str, Any]:
    """Purchases that carry a recommendation_id - i.e. actually attributable to a
    recommendation, not every purchase the catalog ever recorded. Price comes from
    properties.price, the same free-form convention every purchase event already uses."""
    with SessionLocal() as session:
        query = session.query(InteractionModel).filter(
            InteractionModel.client_id == client_id, InteractionModel.event_type == "purchase",
            InteractionModel.occurred_at >= since, InteractionModel.recommendation_id.isnot(None),
        )
        if until is not None:
            query = query.filter(InteractionModel.occurred_at <= until)
        if placement is not None:
            query = query.filter(InteractionModel.placement == placement)
        rows = query.all()

    purchases = len(rows)
    revenue = confirmed_revenue = 0.0
    for r in rows:
        price = (r.properties or {}).get("price")
        if isinstance(price, (int, float)):
            revenue += price * (r.quantity or 1)
            if r.via == "server":
                confirmed_revenue += price * (r.quantity or 1)
    return {
        "purchases": purchases, "revenue": round(revenue, 2),
        # Of those, the ones the store's server sent (secret key) - see InteractionModel.via.
        "confirmed_purchases": sum(1 for r in rows if r.via == "server"), "confirmed_revenue": round(confirmed_revenue, 2),
    }


def attributed_purchase_currency(client_id: int, since, until=None) -> Optional[str]:
    """The currency of the revenue the analytics add up: the `properties.currency` (ISO code,
    upper-cased) of the attributed purchases with a numeric price in the window - when they all
    say the same one. None when they send none, or several (the sums mix them: LIKYLY converts
    nothing)."""
    sql = (
        "SELECT DISTINCT UPPER(TRIM(i.properties->>'currency')) AS currency FROM interactions i "
        "WHERE i.client_id = :client_id AND i.event_type = 'purchase' AND i.recommendation_id IS NOT NULL "
        "AND jsonb_typeof(i.properties->'price') = 'number' AND i.occurred_at >= :since"
        + (" AND i.occurred_at <= :until" if until is not None else "")
    )
    params = {"client_id": client_id, "since": since, **({"until": until} if until is not None else {})}
    with SessionLocal() as session:
        found = {row[0] for row in session.execute(text(sql), params)}
    return found.pop() if len(found) == 1 and None not in found and "" not in found else None


def purchase_tracking_status(client_id: int, since) -> dict[str, Any]:
    """Is this workspace sending its purchases, and can LIKYLY count them? Counts, on any plan
    (no revenue): every purchase event since `since`, those that carry a recommendation_id (what
    the attributed revenue counts), those whose properties.price is a JSON number (what it adds
    up), the add to cart and the clicks on a recommendation (a click with no purchase after it
    is the sign a purchase is missing), and the last purchase's time. What the console's
    "Suivi des achats" panel reads to say which step is missing."""
    sql = text(
        "SELECT "
        "  COUNT(*) FILTER (WHERE i.event_type = 'purchase') AS purchases, "
        "  COUNT(*) FILTER (WHERE i.event_type = 'purchase' AND i.recommendation_id IS NOT NULL) AS attributed, "
        "  COUNT(*) FILTER (WHERE i.event_type = 'purchase' AND jsonb_typeof(i.properties->'price') = 'number') AS with_price, "
        "  COUNT(*) FILTER (WHERE i.event_type = 'purchase' AND i.via = 'server') AS confirmed, "
        "  COUNT(*) FILTER (WHERE i.event_type = 'purchase' AND i.via = 'browser') AS browser_only, "
        "  COUNT(*) FILTER (WHERE i.event_type = 'add_to_cart') AS add_to_cart, "
        "  COUNT(*) FILTER (WHERE i.event_type = 'click' AND i.recommendation_id IS NOT NULL) AS clicks, "
        "  MAX(i.occurred_at) FILTER (WHERE i.event_type = 'purchase') AS last_purchase_at "
        "FROM interactions i WHERE i.client_id = :client_id AND i.occurred_at >= :since"
    )
    with SessionLocal() as session:
        row = session.execute(sql, {"client_id": client_id, "since": since}).mappings().one()
    return {
        "purchases": int(row["purchases"] or 0),
        "attributed_purchases": int(row["attributed"] or 0),
        "purchases_with_price": int(row["with_price"] or 0),
        "purchases_confirmed": int(row["confirmed"] or 0),
        "purchases_browser_only": int(row["browser_only"] or 0),
        "add_to_cart": int(row["add_to_cart"] or 0),
        "recommendation_clicks": int(row["clicks"] or 0),
        "last_purchase_at": row["last_purchase_at"],
    }


# Same convention as recommendation_attributed_revenue's Python loop, in SQL: properties.price
# counts only when it is a JSON number, times the event's quantity (1 when unset).
_ATTRIBUTED_PRICE_SQL = (
    "CASE WHEN jsonb_typeof(i.properties->'price') = 'number' "
    "THEN (i.properties->>'price')::numeric * COALESCE(i.quantity, 1) ELSE 0 END"
)


def recommendation_attributed_revenue_by_placement(client_id: int, since, until) -> dict[str, dict[str, Any]]:
    """placement slug -> {"purchases", "revenue"} for purchases carrying a recommendation_id in
    [since, until]. The placement is the one the recommendation call was logged with
    (recommendations.placement - the block that actually surfaced the item), falling back to
    the purchase event's own `placement` when the recommendation has none (or is unknown).
    Purchases attributable to no placement at all are left out, like the impression/click
    breakdown does. One aggregate query, scoped to client_id on both tables."""
    sql = text(
        "SELECT COALESCE(r.placement, i.placement) AS placement, COUNT(*) AS purchases, "
        f"COALESCE(SUM({_ATTRIBUTED_PRICE_SQL}), 0) AS revenue "
        "FROM interactions i "
        "LEFT JOIN recommendations r ON r.recommendation_id = i.recommendation_id AND r.client_id = i.client_id "
        "WHERE i.client_id = :client_id AND i.event_type = 'purchase' AND i.recommendation_id IS NOT NULL "
        "AND i.occurred_at >= :since AND i.occurred_at <= :until "
        "AND COALESCE(r.placement, i.placement) IS NOT NULL "
        "GROUP BY 1"
    )
    with SessionLocal() as session:
        rows = session.execute(sql, {"client_id": client_id, "since": since, "until": until}).all()
    return {row.placement: {"purchases": int(row.purchases), "revenue": round(float(row.revenue), 2)} for row in rows}


def recommendation_performance_by_placement_with_revenue(client_id: int, since, until) -> list[dict[str, Any]]:
    """recommendation_performance_by_placement's rows plus `purchases`/`revenue` attributed to
    each placement (see recommendation_attributed_revenue_by_placement) - a placement with
    attributed purchases but no impression/click in the window still gets its row."""
    rows = {row["placement"]: row for row in recommendation_performance_by_placement(client_id, since, until=until)}
    attributed = recommendation_attributed_revenue_by_placement(client_id, since, until)
    result = []
    for slug in sorted(set(rows) | set(attributed)):
        row = rows.get(slug) or {"placement": slug, "recommendations_served": 0, "impressions": 0, "clicks": 0, "ctr": 0.0}
        money = attributed.get(slug, {"purchases": 0, "revenue": 0.0})
        result.append({**row, "purchases": money["purchases"], "revenue": money["revenue"]})
    return result


def recommendation_performance_by_catalog(client_id: int, since, until) -> dict[str, dict[str, Any]]:
    """catalog (product_type) -> the same figures as the summary and the placements, for that
    catalog alone, in [since, until]: recommendations served, impressions, clicks, CTR, and the
    purchases carrying a recommendation_id with their revenue (properties.price x quantity). What
    the performance report (performance_report.py) shows per catalog. Three aggregate queries,
    each filtered on client_id."""
    params = {"client_id": client_id, "since": since, "until": until}
    served_sql = text(
        "SELECT r.product_type, COUNT(*) AS served FROM recommendations r "
        "WHERE r.client_id = :client_id AND r.created_at >= :since AND r.created_at <= :until GROUP BY 1"
    )
    events_sql = text(
        "SELECT i.product_type, "
        "  COUNT(*) FILTER (WHERE i.event_type = 'impression') AS impressions, "
        "  COUNT(*) FILTER (WHERE i.event_type = 'click') AS clicks "
        "FROM interactions i WHERE i.client_id = :client_id AND i.occurred_at >= :since AND i.occurred_at <= :until "
        "AND i.event_type IN ('impression', 'click') GROUP BY 1"
    )
    money_sql = text(
        f"SELECT i.product_type, COUNT(*) AS purchases, COALESCE(SUM({_ATTRIBUTED_PRICE_SQL}), 0) AS revenue "
        "FROM interactions i WHERE i.client_id = :client_id AND i.event_type = 'purchase' "
        "AND i.recommendation_id IS NOT NULL AND i.occurred_at >= :since AND i.occurred_at <= :until GROUP BY 1"
    )
    with SessionLocal() as session:
        served = {row.product_type: int(row.served) for row in session.execute(served_sql, params)}
        events = {row.product_type: (int(row.impressions), int(row.clicks)) for row in session.execute(events_sql, params)}
        money = {row.product_type: (int(row.purchases), round(float(row.revenue), 2)) for row in session.execute(money_sql, params)}
    result = {}
    for catalog in set(served) | set(events) | set(money):
        if catalog is None:
            continue
        impressions, clicks = events.get(catalog, (0, 0))
        purchases, revenue = money.get(catalog, (0, 0.0))
        result[catalog] = {
            "recommendations_served": served.get(catalog, 0), "impressions": impressions, "clicks": clicks,
            "ctr": round(clicks / impressions, 4) if impressions else 0.0, "purchases": purchases, "revenue": revenue,
        }
    return result


def recommendation_trend(client_id: int, since, until, placement: Optional[str] = None) -> list[dict[str, Any]]:
    """The day-by-day trend with money: one point per day that had any activity or any
    attributed purchase - served, impressions, clicks, CTR, plus purchases and revenue. What the
    console's and the key's /analytics/detail both draw."""
    points = {p["date"]: p for p in recommendation_performance_timeseries(client_id, since, until=until, placement=placement)}
    money = recommendation_attributed_revenue_by_day(client_id, since, until, placement=placement)
    trend = []
    for day in sorted(set(points) | set(money)):
        point = points.get(day) or {"date": day, "recommendations_served": 0, "impressions": 0, "clicks": 0, "ctr": 0.0}
        day_money = money.get(day, {"purchases": 0, "revenue": 0.0})
        trend.append({**point, "purchases": day_money["purchases"], "revenue": day_money["revenue"]})
    return trend


def recommendation_attributed_revenue_by_day(client_id: int, since, until, placement: Optional[str] = None) -> dict[str, dict[str, Any]]:
    """ISO day -> {"purchases", "revenue"} for purchases carrying a recommendation_id in
    [since, until] - the revenue line of the Pro trend. With `placement`, only purchases credited
    to that placement, by the same rule as recommendation_attributed_revenue_by_placement (the
    recommendation's placement, else the purchase's own), so a filtered view adds up to that
    placement's row of the breakdown."""
    placement_clause = "AND COALESCE(r.placement, i.placement) = :placement " if placement is not None else ""
    sql = text(
        "SELECT date_trunc('day', i.occurred_at) AS day, COUNT(*) AS purchases, "
        f"COALESCE(SUM({_ATTRIBUTED_PRICE_SQL}), 0) AS revenue, "
        "COUNT(*) FILTER (WHERE i.via = 'server') AS confirmed_purchases, "
        f"COALESCE(SUM({_ATTRIBUTED_PRICE_SQL}) FILTER (WHERE i.via = 'server'), 0) AS confirmed_revenue "
        "FROM interactions i "
        "LEFT JOIN recommendations r ON r.recommendation_id = i.recommendation_id AND r.client_id = i.client_id "
        "WHERE i.client_id = :client_id AND i.event_type = 'purchase' AND i.recommendation_id IS NOT NULL "
        "AND i.occurred_at >= :since AND i.occurred_at <= :until "
        f"{placement_clause}"
        "GROUP BY 1"
    )
    params: dict[str, Any] = {"client_id": client_id, "since": since, "until": until}
    if placement is not None:
        params["placement"] = placement
    with SessionLocal() as session:
        rows = session.execute(sql, params).all()
    return {
        row.day.date().isoformat(): {
            "purchases": int(row.purchases), "revenue": round(float(row.revenue), 2),
            "confirmed_purchases": int(row.confirmed_purchases), "confirmed_revenue": round(float(row.confirmed_revenue), 2),
        }
        for row in rows
    }


def recommendation_top_items(client_id: int, since, until, limit: int = 10, product_type: Optional[str] = None) -> list[dict[str, Any]]:
    """The items recommendations performed best on in [since, until], aggregated in the
    database: per (catalog, item), how many recommendation responses included it
    (`recommended`), and the impressions, clicks, purchases and revenue of events that carry a
    recommendation_id. Ordered by clicks, then purchases (then impressions, times recommended,
    item id - so the order is stable). `title` comes from the catalog when the item still
    exists there. `product_type` narrows it to one catalog. Every table is filtered on client_id."""
    catalog_events = " AND i.product_type = :product_type" if product_type is not None else ""
    catalog_served = " AND r.product_type = :product_type" if product_type is not None else ""
    sql = text(
        "WITH events AS ("
        "  SELECT i.product_type, i.work_id,"
        "    COUNT(*) FILTER (WHERE i.event_type = 'impression') AS impressions,"
        "    COUNT(*) FILTER (WHERE i.event_type = 'click') AS clicks,"
        "    COUNT(*) FILTER (WHERE i.event_type = 'purchase') AS purchases,"
        f"    COALESCE(SUM({_ATTRIBUTED_PRICE_SQL}) FILTER (WHERE i.event_type = 'purchase'), 0) AS revenue"
        "  FROM interactions i"
        "  WHERE i.client_id = :client_id AND i.recommendation_id IS NOT NULL"
        "    AND i.event_type IN ('impression', 'click', 'purchase')"
        "    AND i.occurred_at >= :since AND i.occurred_at <= :until"
        f"{catalog_events}"
        "  GROUP BY i.product_type, i.work_id"
        "), ev AS ("
        "  SELECT e.*, COALESCE(m.external_id, e.work_id::text) AS item_id FROM events e"
        "  LEFT JOIN id_map m ON m.client_id = :client_id AND m.product_type = e.product_type"
        "    AND m.kind = :kind AND m.internal_id = e.work_id"
        "), served AS ("
        "  SELECT r.product_type, x.item_id, COUNT(*) AS recommended"
        "  FROM recommendations r CROSS JOIN LATERAL jsonb_array_elements_text("
        "    CASE WHEN jsonb_typeof(r.item_ids) = 'array' THEN r.item_ids ELSE '[]'::jsonb END) AS x(item_id)"
        "  WHERE r.client_id = :client_id AND r.created_at >= :since AND r.created_at <= :until"
        f"{catalog_served}"
        "  GROUP BY r.product_type, x.item_id"
        "), merged AS ("
        "  SELECT COALESCE(ev.product_type, s.product_type) AS product_type,"
        "    COALESCE(ev.item_id, s.item_id) AS item_id,"
        "    COALESCE(s.recommended, 0) AS recommended, COALESCE(ev.impressions, 0) AS impressions,"
        "    COALESCE(ev.clicks, 0) AS clicks, COALESCE(ev.purchases, 0) AS purchases,"
        "    COALESCE(ev.revenue, 0) AS revenue"
        "  FROM ev FULL OUTER JOIN served s ON s.product_type = ev.product_type AND s.item_id = ev.item_id"
        "), top AS ("
        "  SELECT * FROM merged"
        "  ORDER BY clicks DESC, purchases DESC, impressions DESC, recommended DESC, item_id"
        "  LIMIT :limit"
        ")"
        " SELECT top.*, p.title FROM top"
        " LEFT JOIN id_map m2 ON m2.client_id = :client_id AND m2.product_type = top.product_type"
        "   AND m2.kind = :kind AND m2.external_id = top.item_id"
        " LEFT JOIN products p ON p.client_id = :client_id AND p.product_type = top.product_type"
        "   AND p.work_id = m2.internal_id"
        " ORDER BY top.clicks DESC, top.purchases DESC, top.impressions DESC, top.recommended DESC, top.item_id"
    )
    params: dict[str, Any] = {"client_id": client_id, "since": since, "until": until, "limit": limit, "kind": KIND_ITEM}
    if product_type is not None:
        params["product_type"] = product_type
    with SessionLocal() as session:
        rows = session.execute(sql, params).all()
    return [
        {
            "item_id": row.item_id, "product_type": row.product_type, "title": row.title,
            "recommended": int(row.recommended), "impressions": int(row.impressions), "clicks": int(row.clicks),
            "ctr": round(row.clicks / row.impressions, 4) if row.impressions else 0.0,
            "purchases": int(row.purchases), "revenue": round(float(row.revenue), 2),
        }
        for row in rows
    ]
