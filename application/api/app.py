import hmac
import os
from html import escape as _html_escape
import pathlib
import re
import unicodedata
# Some macOS Python installs don't wire the stdlib ssl module up to a trusted CA bundle,
# so urllib-based HTTPS calls (PyJWKClient fetching Supabase's JWKS, below) fail with
# CERTIFICATE_VERIFY_FAILED even though the certs it's asking for are perfectly valid.
# Pointing the process at certifi's bundle fixes it - must happen before anything makes
# an HTTPS call, hence first thing in the file, ahead of the jwt/PyJWKClient import.
import certifi
os.environ.setdefault("SSL_CERT_FILE", certifi.where())

import sentry_sdk

# No-op if SENTRY_DSN isn't set (e.g. local dev, or before a Sentry project exists) -
# error tracking is opt-in via env, never required to run the API.
_SENTRY_DSN = os.environ.get("SENTRY_DSN")
if _SENTRY_DSN:
    sentry_sdk.init(
        dsn=_SENTRY_DSN,
        environment=os.environ.get("SENTRY_ENVIRONMENT", "development"),
        # Errors only, no perf tracing - this API's load doesn't warrant tracing overhead
        # yet, and it's a separate cost lever on Sentry's free tier from error events.
        traces_sample_rate=0.0,
        # Request bodies carry user properties and event payloads - personal data that must
        # never end up in an error tracker. (Headers incl. X-API-Key are scrubbed by default.)
        send_default_pii=False,
        max_request_body_size="never",
    )

from fastapi import FastAPI, Request, HTTPException, BackgroundTasks, Security, Depends, Query, Header, Path, UploadFile, File
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import APIKeyHeader
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Optional, Annotated, Literal
from prometheus_client import Counter, Histogram, generate_latest, CONTENT_TYPE_LATEST
import json
import logging
import time
import uuid
import asyncio
import hashlib
import httpx
import jwt
from jwt import PyJWKClient

from typing import List

import sys
import uvicorn
import pandas as pd

from schemas import (
    RecommendedProduct, User, Message, CachePurged, GenerateModelJobStatus, ModelVersion, ModelStatus, ModelOverview,
    ClientSelf, AccountDeletion,
    ClientAdminView, AdminOverview, AdminClientInsights, AdminIntegrationRow, AdminUpgradeRequest, AdminUser,
    RetentionStatus, RetentionRun,
    DailyUsage, ClientRename, ClientUsageSummary, WorkspaceRename, WorkspaceSummary, CatalogIndex, CatalogCreate, CatalogRename,
    EventType, EventTypeCreate, EventTypeUpdate, ImportSummary, Item, ItemUpsert, ItemImportRequest, ItemDeleteRequest, BatchResult, ErrorResponse,
    UserUpsert, UserImportRequest, CatalogEraseRequest, CatalogErased, ShopifyLink, ShopifyLinkRequest, ShopifyConnectRequest, ShopifyConnectApproved, ShopifyConnectClaim, Event, EventBatch, EventResult, EventBatchResult,
    RecommendationRequest, RecommendationResponse,
    DeveloperKey, DeveloperKeyCreate, DeveloperKeyCreated, SitePublicKey, SitePublicKeyCreate, SitePublicKeyCreated, WorkspaceKey, WorkspaceKeys, WorkspaceKeyCreate, WorkspaceKeyCreated, WorkspaceKeyRename, UserTokenPolicy, UserTokenPolicyUpdate, OAuthGrantRequest,
    IdentifyRequest, IdentifyResult,
    DataSource, PlanLimits, Placement, PlacementUpdate, PlacementHealthOut, TrackingRequirementsOut,
    AnalyticsSummaryOut, AnalyticsDetailOut, PurchaseTrackingOut,
    UpgradeRequestCreate, UpgradeRequestReceived,
    SyncRun, SyncChange, SiteConnectionStatus, SyncTriggerRequest, DataSourceUpdate, PushSecretIssued,
    FieldMappingIn, SourceFieldsOut, CatalogSimilarity, CatalogSimilarityUpdate, CatalogSimilarityPreviewRequest, CatalogSimilarityPreview,
)


current_dir = os.path.dirname(os.path.abspath(__file__))
relative_path_utils = "../utils"
absolute_path_utils = os.path.abspath(os.path.join(current_dir, relative_path_utils))
sys.path.insert(0, absolute_path_utils)

#print(sys.path)

from exploreData import *
from modelData import *
import crypto  # data source credentials: EncryptionNotConfigured is answered as a 503 below
from db import (
    get_last_item_write_at, list_client_sites, list_client_integrations, record_client_site,
    init_db,
    get_client_and_scope_by_api_key, ensure_client_id, DEMO_CLIENT_ID, PURCHASE, VIEW,
    list_model_versions, count_interactions_since,
    get_client_by_supabase_user_id, get_client_self_by_id, list_clients_by_supabase_user_id, read_only_supabase_user_ids,
    create_client_for_supabase_user, set_client_contact_email,
    regenerate_secret_key, regenerate_public_key, revoke_secret_key, revoke_public_key,
    set_client_active, delete_client, get_client_admin_row, rename_client, set_client_display_name,
    touch_client_usage, list_all_clients_with_usage, get_client_usage_by_day,
    get_active_model_version, get_latest_model_version, count_products_in_catalog, ADMIN,
    count_users_in_catalog, count_trainings_today, list_data_sources, delete_catalog, erase_catalog_data,
    link_platform_shop, get_platform_link, unlink_platform_shop, approve_platform_connect, claim_platform_connect,
    DEFAULT_ITEM_SORT,
    get_client_contact_email, create_upgrade_request, count_upgrade_requests_since,
    list_product_types_for_client, get_client_plan, set_client_plan,
    list_catalog_names, catalog_labels, save_catalog, forget_catalog,
    get_client_event_types, upsert_client_event_type, delete_client_event_type, list_catalogs_for_client,
    EVENT_TIER_WEIGHTS, MANUAL, AUTO, OFFERED_PLANS, VALID_PLANS, PLAN_FREE, PLAN_PRO, get_plan_limits, channel_limits, is_shopify_client, plan_limit_message, utcnow,
    plan_display_name, UPGRADE_URL,
    KIND_ITEM, KIND_USER, resolve_internal_ids, product_exists,
    get_recent_viewed_work_ids,
    store_recommendation,
    ALLOWED_SCOPES, create_developer_key, list_developer_keys, revoke_developer_key,
    set_oauth_workspace_grant, get_oauth_grant, revoke_oauth_grant,
    create_site_public_key, list_site_public_keys, revoke_site_public_key, TooManyPublicKeysError,
    list_workspace_keys, create_workspace_key, rename_workspace_key, delete_workspace_key, TooManyKeysError, MAX_KEYS_PER_KIND,
    get_user_token_policy, set_require_user_token,
    link_session_to_user,
    recommendation_performance_summary, recommendation_trend,
    recommendation_performance_by_strategy, recommendation_performance_by_placement_with_revenue,
    recommendation_attributed_revenue_by_day, recommendation_top_items,
    purchase_tracking_status,
)
from ids import new_recommendation_id
from observability import coerce_request_id, get_logger, log_event, request_id_var
from ingestion import (
    BROWSER, SERVER, BrowserEventError, BrowserRateLimitError,
    PlanLimitError, delete_items, delete_user, fetch_items, fetch_users, record_events,
    upsert_item, upsert_items_batch, upsert_user_profile, upsert_users_batch,
)
from recommender import (
    model_available, present_records, rec_collaborative, rec_content, rec_hybrid, rec_popular,
    rec_session, recommend_auto,
)
from data_sources import router as data_sources_router
from upgrade_requests import UPGRADE_REQUESTS_PER_DAY, notify_team, render_email
from i18n import pick, request_language
import admin_queries  # noqa: E402
from db import get_client_and_scopes_by_developer_key as _developer_key_client  # noqa: E402
from db import DEFAULT_EVENT_TYPES  # noqa: E402
from alerts import deleted_account_message, new_account_message, send_team_alert
from welcome import send_welcome
from placements import router as placements_router
from site_audits import client_ip, router as site_audits_router
import site_audits
import audit_followup
import audit_pdf
import db as audit_db
# The console routes below share the window clamping and usage numbers with /analytics/*.
from analytics import router as analytics_router, resolve_analytics_window as _resolve_analytics_window, usage_summary as _usage_summary
from scoped_auth import require_scope
import scoped_auth
import user_tokens
import placement_service
import retention
import hot_cache
import shared_files
import shared_jobs
import demo_showroom
import embedding_refresh
import db
import rec_log_queue
import data_source_service
import similarity_service


# Make sure the products/users/interactions/clients tables exist - harmless no-op if they do.
init_db()
ensure_client_id(DEMO_CLIENT_ID, "LIKYLY Demo")

# The catalog namespace ("movies", "acme-shop", ...) is caller-defined, not a fixed
# enum - a customer's own catalog isn't known in advance. Kept as a string with a
# conservative format so it stays safe to use as a partition key.

# A tenant's own event vocabulary ("purchase", "reservation", "watch", ...) - same
# conservative format as ProductType, since it's also used as a partition key
# (interactions.event_type) and, here, directly in a URL path segment.
EventTypePath = Annotated[str, Path(
    min_length=1, max_length=64, pattern=r'^[a-zA-Z0-9_-]+$',
    description="Interaction type, e.g. 'purchase', 'reservation', 'watch'",
)]
EventTypeQuery = Annotated[str, Query(
    min_length=1, max_length=64, pattern=r'^[a-zA-Z0-9_-]+$',
    description="Interaction type, e.g. 'purchase', 'reservation', 'watch'",
)]

#Stopwords dir
stopwords_relative_path = '../../data/stopwords'
stopwords_dir = os.path.abspath(os.path.join(current_dir, stopwords_relative_path))


tags_metadata = [
    {
        "name": "recommendations",
        "description": (
            "**Start here.** `POST /getRec` returns recommended items for a user, an anonymous "
            "session, an item being viewed, or nothing at all - LIKYLY picks the strategy. Every "
            "response carries a `recommendation_id`; send it back on the events that follow to "
            "measure impressions, CTR, conversion and attributed revenue."
        ),
    },
    {
        "name": "recommendations-advanced",
        "description": (
            "One endpoint per strategy (popular, content, collaborative, hybrid, session), for "
            "expert use. They keep their historical bare-array response by default "
            "(`response_format=array`, deprecated) - pass `response_format=object` for the "
            "`{recommendation_id, strategy, items}` envelope. Either way the recommendation_id "
            "is in the `X-Recommendation-Id` response header."
        ),
    },
    {
        "name": "items",
        "description": (
            "Your catalog. An item is anything you recommend - a product, an article, a listing, "
            "a film. Identified by **your own string id**; described by a `title`, an optional "
            "`description` and free-form `properties`. Secret key only: the public key can neither "
            "write nor list the catalog."
        ),
    },
    {
        "name": "users",
        "description": (
            "Optional user profiles (free-form `properties`). You don't need to create a user "
            "before sending events for them. Secret key only - profiles are personal data."
        ),
    },
    {
        "name": "events",
        "description": (
            "Interaction tracking, safe to call from a browser with the public key. Officially "
            "supported types: `impression`, `view`, `click`, `add_to_cart`, `remove_from_cart`, "
            "`purchase` - any other type string is auto-registered on first use. Works for "
            "identified users, anonymous sessions, or both."
        ),
    },
    {
        "name": "models",
        "description": "Trigger collaborative-model training as a background job, poll it, inspect model versions.",
    },
    {
        "name": "data-sources",
        "description": (
            "Configured, recurring catalog integrations (Shopify, a REST API, a CSV, ...) - as "
            "opposed to the one-off writes of `PUT /items`. Authenticated with the secret key, "
            "or a **developer key** (see `/clients/me/developer-keys`) carrying the `sources:read`/"
            "`sources:write` scope - never the restricted public key. This is the surface the "
            "LIKYLY MCP server's admin tools drive."
        ),
    },
    {
        "name": "placements",
        "description": (
            "**Recommended for new integrations.** A Placement is a named, persistent "
            "recommendation configuration - *what* to recommend, *where*, in what context, with "
            "what fallback and filters - configured once (by hand or via the MCP admin tools) "
            "and called by `slug` from then on. `POST /placements/{slug}/recommend` is the "
            "runtime call (public key, same safety as `POST /getRec`); everything else "
            "(create/update/preview/...) needs the secret key or a developer key with "
            "`placements:read`/`placements:write`. Every strategy underneath is one of the "
            "engines already documented under **recommendations** - this is an orchestration "
            "layer, not a new one. `POST /getRec` and the strategy-specific endpoints remain "
            "available as the lower-level, per-call API."
        ),
    },
    {
        "name": "analytics",
        "description": (
            "Recommendation performance and plan usage, for an integration that holds the secret "
            "key or a developer key with the `analytics:read` scope (e.g. a CMS plugin's "
            "dashboard) - never the public key. The window is clamped to the plan (Basic: 30 days, "
            "Pro: 90). Every plan gets everything: totals, the per-placement breakdown, the daily "
            "trend with revenue, the top items and the plan's usage."
        ),
    },
    {
        "name": "integrations",
        "description": (
            "Ties between a workspace and a commerce platform's LIKYLY app. Today: the Shopify "
            "shop the LIKYLY app for Shopify connected to this workspace."
        ),
    },
    {
        "name": "selfServiceClient",
        "description": "Account management for the logged-in website (Supabase session JWT, not an API key).",
    },
    {
        "name": "admin",
        "description": "Operator-only client management (Supabase session JWT with the admin claim).",
    },
]

# Every request must authenticate as a client (tenant): the API key resolves to a
# client_id, and every query/write below is scoped to that client_id. This is what
# keeps two customers' catalogs and events from ever mixing in the shared database,
# even if they happen to pick the same product_type name.
api_key_header = APIKeyHeader(
    name="X-API-Key", auto_error=False,
    description=(
        "Your API key. Two kinds: the **secret key** (full access - server-side only) and the "
        "**public key** (restricted to recommendations and event tracking - "
        "safe to embed in a web page)."
    ),
)


@dataclass(frozen=True)
class Caller:
    client_id: int
    scope: str  # "secret" | "public"


async def _authenticate(background_tasks: BackgroundTasks, api_key: Optional[str], min_scope: str) -> Caller:
    if not api_key:
        raise HTTPException(status_code=401, detail="Missing X-API-Key header")
    result = get_client_and_scope_by_api_key(api_key)
    if result is None:
        raise HTTPException(status_code=401, detail="Invalid or inactive X-API-Key")
    client_id, scope = result
    if min_scope == "secret" and scope != "secret":
        raise HTTPException(
            status_code=403,
            detail="This endpoint requires the secret API key - the restricted public key can't be used here",
        )
    # Off the request's critical path - a monitoring side-effect must never slow down
    # actual recommendation serving.
    background_tasks.add_task(touch_client_usage, client_id)
    return Caller(client_id, scope)


async def _resolve_client_id(
    background_tasks: BackgroundTasks, api_key: Optional[str], min_scope: str,
) -> int:
    return (await _authenticate(background_tasks, api_key, min_scope)).client_id


async def get_current_client_id(
    background_tasks: BackgroundTasks, api_key: Optional[str] = Security(api_key_header),
) -> int:
    """Requires the secret (full-access) key. Default dependency for anything that reads
    PII (users/purchases/ratings/page views) or writes to the catalog/model."""
    return await _resolve_client_id(background_tasks, api_key, "secret")


# Developer-key scopes that may read the catalog's items (read-only): a coding agent or the
# wizard showing example pages (`npx @likyly/wizard pages`) needs a few real items and their
# URLs. "sources:read" counts: it already reads what the sources write (catalog stats).
CATALOG_READ_SCOPES = {"catalog:read", "sources:read"}


async def get_client_id_catalog_read(
    background_tasks: BackgroundTasks, api_key: Optional[str] = Security(api_key_header),
) -> int:
    """The secret key, a developer key allowed to read the catalog, or an assistant's OAuth
    access token (through mcp.likyly.com; its scopes include sources:read). Never the public key."""
    if api_key and scoped_auth.looks_like_jwt(api_key) and scoped_auth.oauth_client_resolver is not None:
        client_id, _ = scoped_auth.oauth_client_resolver(api_key)  # every assistant may read (sources:read)
        background_tasks.add_task(touch_client_usage, client_id)
        return client_id
    developer = _developer_key_client(api_key) if api_key else None
    if developer and CATALOG_READ_SCOPES & set(developer[1]):
        background_tasks.add_task(touch_client_usage, developer[0])
        return developer[0]
    if developer:
        raise HTTPException(status_code=403, detail="This endpoint requires the 'catalog:read' or 'sources:read' scope - use the secret key or a developer key granted it")
    return await _resolve_client_id(background_tasks, api_key, "secret")


# Documented like the scoped routers (x-required-key "scope:catalog:read" - the secret key or a
# developer key with that scope; sources:read is accepted too, see CATALOG_READ_SCOPES).
get_client_id_catalog_read.likyly_required_scope = "catalog:read"


async def get_current_client_id_public_ok(
    background_tasks: BackgroundTasks, api_key: Optional[str] = Security(api_key_header),
) -> int:
    """Accepts either key. Only used on endpoints safe to call directly from a browser
    with the restricted public key: reading recommendations, and recording
    events - see the two-tier key architecture in db.py's ClientModel."""
    return await _resolve_client_id(background_tasks, api_key, "public")


async def get_caller_public_ok(
    background_tasks: BackgroundTasks, api_key: Optional[str] = Security(api_key_header),
) -> Caller:
    """Same as get_current_client_id_public_ok, for the few endpoints whose behavior also
    depends on WHICH key was used (POST /getRec's `debug`)."""
    return await _authenticate(background_tasks, api_key, "public")


_CATALOG_PATTERN = r'^[a-zA-Z0-9_-]+$'
DEFAULT_CATALOG = "default"

ProductType = Annotated[str, Query(
    min_length=1, max_length=64, pattern=_CATALOG_PATTERN,
    description="Catalog namespace, e.g. 'movies' or a customer's own catalog name",
)]

# How long a client's list of catalogs is remembered when resolving an omitted data_product_type.
_CATALOG_CACHE_SECONDS = 30
_catalog_cache: dict[int, tuple[float, list[str]]] = {}


def _catalogs_of(client_id: int) -> list[str]:
    """The catalog an omitted data_product_type can mean. Usually every catalog with items or
    events; but when several exist and exactly one still holds items, that one: a catalog emptied
    from the console keeps its past events (collaborative signal), and must not make every event
    of the live catalog a 422 (a Shopify theme's views, impressions and clicks were all refused)."""
    cached = _catalog_cache.get(client_id)
    if cached and time.monotonic() - cached[0] < _CATALOG_CACHE_SECONDS:
        return cached[1]
    catalogs = list_catalogs_for_client(client_id)
    if len(catalogs) > 1:
        with_items = list_product_types_for_client(client_id)
        if len(with_items) == 1:
            catalogs = with_items
    _catalog_cache[client_id] = (time.monotonic(), catalogs)
    return catalogs


def resolve_catalog(
    data_product_type: Optional[str] = Query(
        None, min_length=1, max_length=64, pattern=_CATALOG_PATTERN,
        description=(
            "Catalog namespace - keeps several catalogs of one account apart. **Optional**: when "
            f"omitted, the account's only catalog is used, or `{DEFAULT_CATALOG}` if it has none yet. "
            "An account with several catalogs must say which (`422` otherwise) - unless only one of "
            "them still holds items: that one is used. Your catalogs' names are in the console, "
            "[Catalogs](https://www.likyly.com/account/catalogues); a name that is not one of them reads "
            "as an empty catalog."
        ),
        # No example: Scalar pre-fills the field with it, and "Test Request" then read a catalog the
        # account does not have - an empty list with a valid key.
    ),
    api_key: Optional[str] = Security(api_key_header),
) -> str:
    """Query parameter of every API-key route. Explicit always wins. Omitted: the account's single
    catalog (items or events), else "default" for a brand-new account; several -> the only one
    still holding items, otherwise 422, never a silent guess between live catalogs. An unknown/missing key falls through to "default" - the auth
    dependency of the route rejects it right after with the proper 401."""
    if data_product_type is not None:
        return data_product_type
    resolved = get_client_and_scope_by_api_key(api_key) if api_key else None
    if resolved is None and api_key:
        resolved = _developer_key_client(api_key)  # a developer key reads the same catalogs
    if resolved is None:
        return DEFAULT_CATALOG
    catalogs = _catalogs_of(resolved[0])
    if len(catalogs) > 1:
        # The names only to a secret or developer key: a public key lives in web pages, and must
        # not tell anyone reading them what the account's catalogs are called.
        names = f" ({', '.join(catalogs)})" if resolved[1] != "public" else ""
        raise HTTPException(
            status_code=422,
            detail=f"data_product_type is required: this account has several catalogs{names} - say which one you mean",
        )
    return catalogs[0] if catalogs else DEFAULT_CATALOG


# Same parameter, resolved as above - used by every route authenticated with an API key.
# (The account/admin routes authenticated by Supabase JWT keep the plain, required ProductType.)
Catalog = Annotated[str, Depends(resolve_catalog)]


# Separate from the X-API-Key mechanism above: this verifies a Supabase-issued session
# JWT (Authorization: Bearer ...) for the self-service "log in on the website, get an
# API key" flow - only used by the /clients/me* endpoints, never for the recsys
# endpoints themselves. Verified against Supabase's public JWKS (asymmetric ES256/RS256
# signing keys) - no shared secret needed or stored on this side.
SUPABASE_URL = os.environ.get("SUPABASE_URL")
_supabase_jwks_client = PyJWKClient(f"{SUPABASE_URL}/auth/v1/.well-known/jwks.json") if SUPABASE_URL else None


def _decode_supabase_jwt(authorization: Optional[str]) -> dict:
    if not _supabase_jwks_client:
        raise HTTPException(status_code=500, detail="SUPABASE_URL not configured on the server")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")

    token = authorization.removeprefix("Bearer ")
    try:
        signing_key = _supabase_jwks_client.get_signing_key_from_jwt(token)
        return jwt.decode(token, signing_key.key, algorithms=["ES256", "RS256"], audience="authenticated")
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid session token")


def _supabase_admin_headers() -> Optional[dict]:
    secret_key = os.environ.get("SUPABASE_SECRET_KEY", "").strip()
    if not SUPABASE_URL or not secret_key:
        return None
    headers = {"apikey": secret_key}
    if secret_key.startswith("eyJ"):  # legacy service_role JWT: also expected as the bearer
        headers["Authorization"] = f"Bearer {secret_key}"
    return headers


# sub -> (checked at, has a verified second factor). Short-lived: enrolling or removing a factor
# shows up within a minute, and a busy console doesn't ask Supabase on every call.
_MFA_FACTOR_CACHE: dict[str, tuple[float, bool]] = {}
_MFA_FACTOR_TTL = 60.0


def _has_verified_mfa_factor(supabase_user_id: str) -> bool:
    cached = _MFA_FACTOR_CACHE.get(supabase_user_id)
    if cached and time.monotonic() - cached[0] < _MFA_FACTOR_TTL:
        return cached[1]
    headers = _supabase_admin_headers()
    if headers is None:
        # Local dev and tests only: production always has SUPABASE_SECRET_KEY (deploy.yml).
        log_event("mfa_check_skipped", reason="no_supabase_secret_key")
        return False
    try:
        response = httpx.get(f"{SUPABASE_URL}/auth/v1/admin/users/{supabase_user_id}", headers=headers, timeout=5)
        response.raise_for_status()
    except httpx.HTTPError as error:
        # Fail closed: an account we can't check could be one whose second factor is being skipped.
        sentry_sdk.capture_exception(error)
        raise HTTPException(status_code=503, detail="Could not verify the session - try again in a moment")
    factors = response.json().get("factors") or []
    has_factor = any(f.get("status") == "verified" for f in factors)
    _MFA_FACTOR_CACHE[supabase_user_id] = (time.monotonic(), has_factor)
    return has_factor


MFA_REQUIRED_DETAIL = "Two-step verification required: enter the code from your authenticator app"


OAUTH_TOKEN_ON_CONSOLE_DETAIL = "This route needs a likyly.com session - an assistant's access token only works through mcp.likyly.com"


# Email domains whose accounts may not use LIKYLY: sign-ups seen abusing the service. The domain
# and its subdomains are refused on every console and assistant route (no workspace, no keys, no
# welcome email), whatever the sign-in method. LIKYLY_BLOCKED_EMAIL_DOMAINS (comma-separated)
# adds domains without a release. Keep in step with the website's sign-up form
# (likyly-website src/lib/blockedEmailDomains.ts).
BLOCKED_EMAIL_DOMAINS = frozenset({"inacapmail.cl"}) | frozenset(
    d.strip().lower().lstrip("@") for d in os.environ.get("LIKYLY_BLOCKED_EMAIL_DOMAINS", "").split(",") if d.strip()
)
BLOCKED_ACCOUNT_DETAIL = "This account cannot use LIKYLY - contact support@likyly.com"


def is_blocked_email(email: Optional[str]) -> bool:
    domain = (email or "").strip().lower().rpartition("@")[2]
    return bool(domain) and any(domain == d or domain.endswith("." + d) for d in BLOCKED_EMAIL_DOMAINS)


def _verified_session(authorization: Optional[str], allow_oauth: bool = False) -> dict:
    """The session JWT, checked like _decode_supabase_jwt, plus the second factor: right after a
    correct password, an account with two-step verification only has an aal1 session until its
    code is entered. That session must not open the console or the API - 403 until it's aal2.

    A token Supabase issued to an OAuth client (an assistant: it carries `client_id`) is signed
    the same way, but it is not the account's own session: the console routes (keys, billing,
    account deletion, workspaces…) refuse it. Only _client_id_for_oauth_token accepts it, for
    the admin routers' OAUTH_SCOPES."""
    payload = _decode_supabase_jwt(authorization)
    if is_blocked_email(payload.get("email")):
        log_event("blocked_account_refused")
        raise HTTPException(status_code=403, detail=BLOCKED_ACCOUNT_DETAIL)
    if payload.get("client_id") and not allow_oauth:
        raise HTTPException(status_code=401, detail=OAUTH_TOKEN_ON_CONSOLE_DETAIL)
    if payload.get("aal") != "aal2" and _has_verified_mfa_factor(payload["sub"]):
        raise HTTPException(status_code=403, detail=MFA_REQUIRED_DETAIL)
    return payload


async def get_current_supabase_user_id(authorization: Optional[str] = Header(None)) -> str:
    return _verified_session(authorization)["sub"]


async def get_current_supabase_identity(authorization: Optional[str] = Header(None)) -> tuple[str, Optional[str]]:
    """Same verification as get_current_supabase_user_id, also returning the account's
    email - Supabase includes it as a standard JWT claim, so this avoids a separate call
    to the Supabase Admin API just to show "whose account is this" in /admin/clients."""
    payload = _verified_session(authorization)
    return payload["sub"], payload.get("email")


async def get_current_supabase_profile(authorization: Optional[str] = Header(None)) -> tuple[str, Optional[str], Optional[str]]:
    """get_current_supabase_identity plus the account's language (user_metadata.locale, written by
    the website at sign-up) - for the emails the API sends itself."""
    payload = _verified_session(authorization)
    locale = (payload.get("user_metadata") or {}).get("locale")
    return payload["sub"], payload.get("email"), locale if isinstance(locale, str) else None


def _analytics_plan(client_id: int, authorization: Optional[str]) -> tuple[str, bool]:
    """(plan the console's analytics use, shown to an admin beyond the workspace's plan). A
    LIKYLY admin (app_metadata.is_admin, set only through Supabase's Admin API) sees every
    workspace's analytics with Pro's depth (its 90 days of history) whatever its plan; everyone else gets their workspace's plan."""
    plan = get_client_plan(client_id)
    limits, pro = get_plan_limits(plan), get_plan_limits(PLAN_PRO)
    window, pro_window = limits["analytics_window_days"], pro["analytics_window_days"]
    # A plan with Pro's depth (detail and at least Pro's history) is shown as it is.
    if limits["analytics_detail"] and (window is None or (pro_window is not None and window >= pro_window)):
        return plan, False
    try:
        admin = bool(_decode_supabase_jwt(authorization).get("app_metadata", {}).get("is_admin"))
    except HTTPException:
        admin = False
    return (PLAN_PRO, True) if admin else (plan, False)


async def get_current_admin_user_id(authorization: Optional[str] = Header(None)) -> str:
    """Same JWT verification as get_current_supabase_user_id, plus an app_metadata.
    is_admin check - app_metadata (unlike user_metadata) can only be set via Supabase's
    Admin API or dashboard, never by the user themselves, so this can't be
    self-escalated by editing one's own profile."""
    payload = _verified_session(authorization)
    if not payload.get("app_metadata", {}).get("is_admin"):
        raise HTTPException(status_code=403, detail="Admin access required")
    return payload["sub"]


def to_records_or_404(data, not_found_status=404):
    if "Error" in data.columns:
        raise HTTPException(status_code=not_found_status, detail=data["Error"].iloc[0])
    return json.loads(data.to_json(orient="records", date_format="iso"))

# The training jobs, whichever process of the API runs them (shared_jobs.py).
GENERATE_MODEL_JOBS = shared_jobs.Jobs("job:training")


def run_generate_model_job(job_id: str, client_id: int, product_type: str, triggered_by: str = MANUAL):
    GENERATE_MODEL_JOBS.update(job_id, status="running")
    try:
        result = train_and_maybe_promote_model(product_type, client_id=client_id, triggered_by=triggered_by)

        if result["promoted"] and result.get("settings_from_active"):
            detail = (
                f"Model trained on today's data with the live version's settings, which scored better than the "
                f"ones searched (precision@10={result['precision_at_k']:.4f}), and promoted to production"
            )
        elif result["promoted"]:
            detail = f"Model trained (precision@10={result['precision_at_k']:.4f}) and promoted to production"
        else:
            detail = (
                f"Model trained (precision@10={result['precision_at_k']:.4f}) but NOT promoted - "
                f"previous active version scored {result['previous_precision_at_k']:.4f}, kept in production"
            )

        GENERATE_MODEL_JOBS.update(
            job_id,
            status="completed",
            detail=detail,
            version_id=result["version_id"],
            precision_at_k=result["precision_at_k"],
            promoted=result["promoted"],
        )
    except Exception as error:
        # This runs as a background task - an uncaught exception here would just vanish
        # into the event loop instead of surfacing anywhere, so report it to Sentry
        # explicitly rather than relying on its default unhandled-exception capture.
        sentry_sdk.capture_exception(error)
        # The raw exception text (file paths, SQL, library internals) stays in the logs /
        # Sentry; the job status the customer polls only gets a generic reason.
        log_event("training_failed", level=logging.ERROR, job_id=job_id, client_id=client_id, error_type=type(error).__name__)
        GENERATE_MODEL_JOBS.update(job_id, status="failed", detail=f"Training failed ({type(error).__name__}) - contact support with this job_id")


# Automatic retraining, triggered by accumulated interaction volume rather than a blind
# time-based cron (the previous approach here - a 5-minute APScheduler job hitting
# /generateModel unconditionally - was defined but never actually wired into the app,
# since `lifespan` was never passed to FastAPI(); it also had no concept of "is there
# actually new signal worth training on"). Every (client_id, product_type) pair that
# crosses this many new interactions since its last training run gets an automatic
# background retrain, gated through the same promotion logic as a manual /generateModel
# call - a bad automatic retrain still can't degrade production.
AUTO_RETRAIN_INTERACTION_THRESHOLD = 50
_trainings = shared_jobs.Turns("turn:training")  # one at a time per (client_id, product_type)

# Most recent auto-retrain skipped for hitting the plan's daily quota, per
# (client_id, product_type). Lets the client dashboard show *why* the model didn't update
# today, instead of silently doing nothing.
_auto_retrain_skips = shared_jobs.Notes("note:retrain-skipped")


def run_auto_retrain_job(job_id: str, client_id: int, product_type: str, key: tuple[int, str]):
    try:
        run_generate_model_job(job_id, client_id, product_type, triggered_by=AUTO)
    finally:
        _trainings.release(key)


# Views are frequent, and counting them reads the database: once a minute per catalog.
_RETRAIN_CHECK_SECONDS = 60.0
_retrain_checked_at: dict[tuple[int, str], float] = {}


def _after_recorded(outcome, client_id: int, product_type: str, background_tasks: BackgroundTasks) -> None:
    """Retrain if the events just recorded are the ones that were missing."""
    if not outcome.carries_signal:
        return
    if outcome.queued:
        now = time.monotonic()
        if now - _retrain_checked_at.get((client_id, product_type), float("-inf")) < _RETRAIN_CHECK_SECONDS:
            return
        _retrain_checked_at[(client_id, product_type)] = now
    maybe_trigger_auto_retrain(client_id, product_type, background_tasks)


def maybe_trigger_auto_retrain(client_id: int, product_type: str, background_tasks: BackgroundTasks) -> None:
    key = (client_id, product_type)
    if _trainings.taken(key):
        return  # a retrain for this pair is already running - don't pile on

    # Counted from the last training run, promoted or not: from the active version, a turned
    # down candidate left the count above the threshold and every following event retrained.
    latest = get_latest_model_version(client_id, product_type)
    since = latest["trained_at"] if latest else None
    new_interactions = count_interactions_since(client_id, product_type, since)
    if new_interactions < AUTO_RETRAIN_INTERACTION_THRESHOLD:
        return

    plan = get_client_plan(client_id)
    auto_retrain_daily_limit = get_plan_limits(plan)["auto_retrain_daily_limit"]
    if auto_retrain_daily_limit is not None and count_trainings_today(client_id, product_type, AUTO) >= auto_retrain_daily_limit:
        _auto_retrain_skips[key] = {
            "skipped_at": utcnow(),
            "plan": plan,
            "limit": auto_retrain_daily_limit,
            "waiting": new_interactions,
            "reason": (
                plan_limit_message(plan, f"{auto_retrain_daily_limit} automatic retrain(s) per day")
                + f" - {new_interactions} new interactions are waiting: the model catches up on tomorrow's automatic retrain."
            ),
        }
        return

    if not _trainings.claim(key):
        return
    # Another process may have trained this catalog since we counted.
    now_latest = get_latest_model_version(client_id, product_type)
    if (now_latest or {}).get("id") != (latest or {}).get("id"):
        _trainings.release(key)
        return
    _auto_retrain_skips.pop(key, None)
    job_id = str(uuid.uuid4())
    GENERATE_MODEL_JOBS[job_id] = {
        "job_id": job_id, "client_id": client_id, "status": "queued", "data_product_type": product_type,
        "detail": f"Auto-triggered: {new_interactions} new interactions since last training",
        "version_id": None, "precision_at_k": None, "promoted": None,
    }
    background_tasks.add_task(run_auto_retrain_job, job_id, client_id, product_type, key)


app_description = (
    "Recommendations for any web application: send your **items** (catalog), your **users** "
    "and their **events**, get back a ranked list of items.\n\n"
    "### Quick start\n"
    "1. `PUT /items/{item_id}` (or `POST /items/import`) - push your catalog, using your own ids.\n"
    "2. `POST /events/{event_type}` (or `/events/batch`) - track what visitors do.\n"
    "3. Create a **Placement** (`POST /placements` - see the `placements` tag) and call "
    "`POST /placements/{slug}/recommend` from then on - the recommended way to ask for "
    "recommendations for a given spot on your site. `POST /getRec` (this tag) remains "
    "available as the advanced, per-call, no-persistent-config alternative. Either way you get "
    "a `recommendation_id`; send it back on the `impression` / `click` / `add_to_cart` / "
    "`purchase` events to attribute them.\n\n"
    "### Concepts\n"
    "- **Ids are your own strings** (`user_123`, `SKU-NIKE-001`, a UUID, `gid://shopify/Product/123456`). "
    "Integers are still accepted for backward compatibility and treated as their decimal string.\n"
    "- **session_id** identifies an anonymous visitor: no login needed to track or recommend. "
    "An event may carry both `user_id` and `session_id`.\n"
    "- **placement** is a free-form label of where recommendations appear (`homepage`, `cart`, ...). "
    "Not a resource, no list to maintain.\n"
    "- **data_product_type** is the catalog namespace (query parameter), used to keep several catalogs of one "
    "account apart. It is **optional**: omit it and the account's only catalog is used (`default` for a new "
    "account); an account with several catalogs must name one (`422` otherwise).\n"
    "- Multi-tenant: every request authenticates via `X-API-Key` to one account whose data is fully isolated.\n"
    "- Two-tier keys: the **secret key** (full access, server-side only) and a restricted **public key** "
    "(recommendations and event tracking only) safe to embed in client-side JS.\n\n"
    "### Under the hood\n"
    "TF-IDF + pgvector semantic embeddings for content similarity, implicit ALS for collaborative "
    "filtering with model versioning/promotion gating, popularity as the cold-start fallback. "
    "`POST /getRec` chooses between them for you; the strategy-specific `GET /getRec/*` endpoints "
    "remain for expert use.\n\n"
    "### Errors\n"
    "Every error body is `{\"detail\": ..., \"request_id\": ...}`; the same id is in the `X-Request-ID` "
    "response header. Send your own `X-Request-ID` to correlate with your logs.\n\n"
    "### Your API keys\n"
    "Sign in to the console and open **[API keys](https://www.likyly.com/account/keys)**: each workspace has "
    "up to 3 secret and 3 public keys, each with a name you choose.\n\n"
    "| Key | Where it goes | What it can do |\n"
    "|---|---|---|\n"
    "| Secret `sk_...` | your server only | everything: catalog, users, events, recommendations, placements, statistics |\n"
    "| Public `pk_...` | anywhere, a web page or an app included | recommendations and events only |\n"
    "| Developer `lk_...` | your coding assistant or the `npx @likyly/wizard` installer | only the scopes it was given |\n\n"
    "A secret key is shown in full **once**, when you create it: copy it then (only its first and last "
    "characters stay visible in the console). A public key can be copied from the console at any time. "
    "Each endpoint below says which key it takes; a public key on a secret-only endpoint gets `403`.\n\n"
    "**Try it on this page:** open an endpoint, click **Test Request**, and paste a key in the `X-API-Key` "
    "field. This page keeps the key in your browser (local storage of api.likyly.com) so you paste it once; "
    "to test with a secret key, create one named e.g. `docs-test` and delete it from the console afterwards.\n\n"
    "### Rate limits\n"
    "Enforced at the gateway, the same on every plan. Past a limit the call gets `429`: wait a moment and retry.\n\n"
    "| Calls | Per | Req/s | Burst | Per IP / min |\n"
    "|---|---|---|---|---|\n"
    "| `/getRec*` | visitor IP | 100 | 100 | - |\n"
    "| `/events/*` | visitor IP | 100 | 200 | - |\n"
    "| `/items*`, `/users*`, `/products*` | IP + key | 20 | 40 | 3,000 |\n"
    "| `/clients/*`, `/admin/*` | IP + key | 5 | 10 | 1,200 |\n"
    "| `/clients/me/import/*` | IP + key | 2 | 5 | 120 |\n"
    "| all other paths | IP + key | 20 | 10 | 3,000 |\n\n"
    "`/events/*` includes `/events/batch` and `/events/identify`. All other paths include "
    "`/placements/{slug}/recommend`, `/placements*`, `/data-sources*` and `/analytics*`. `/clients/*` and "
    "`/admin/*` are the console's own calls; `/clients/me/import/*` takes CSV files.\n\n"
    "Counted per visitor IP: a browser calling with the public key has its own budget, so a busy site does not "
    "share one. Counted per IP and key: each key has its own budget, and the ceiling caps one IP whatever keys "
    "it sends. From a server, send events with `POST /events/batch` (up to 1,000 per call) and the catalog with "
    "`POST /items/import` rather than one call per row.\n\n"
    "### What your plan changes\n"
    "The API, its endpoints and its rate limits are the same on every plan. The plan sets how much you can store "
    "and train:\n\n"
    "| Plan | Basic | Pro | Pro Max |\n"
    "|---|---|---|---|\n"
    "| Products (all catalogs together) | 50 | 2,000 | 10,000 |\n"
    "| Catalogs | 1 | 5 | 10 |\n"
    "| Data sources (one per catalog) | 1 | 5 | 10 |\n"
    "| Trainings a day, on request | 1 | 5 | 10 |\n"
    "| Automatic trainings a day | 1 | 5 | 10 |\n"
    "| Statistics history | 30 days | 90 days | 12 months |\n"
    "| Placement on a product page, anonymous visitor | similar products | the product and the visit so far | the product and the visit so far |\n"
    "| Workspaces (sites) | 1 | 1 | 1 |\n\n"
    "Accounts opened before 2026-12-20 keep a limit of 50,000 products. A call that would go past a limit gets "
    "`403` with a `detail` naming the plan and where to ask for more. Your plan and what you use of it: "
    "[the console](https://www.likyly.com/account)."
)

app = FastAPI(title="LIKYLY Recommendations API",
              description=app_description,
              version="0.2.0",
              openapi_tags=tags_metadata,
              root_path="/recsys-api",
              # Without this, FastAPI lists root_path ("/recsys-api", the API's old address under
              # www.likyly.com) as a first, relative server: the docs offered two servers for one API.
              root_path_in_servers=False,
              servers=[{"url": "https://api.likyly.com", "description": "Production"}],
              # Operation ids = handler names (items_upsert, recommendations_get, ...) instead of
              # FastAPI's default "name_path_method" noise - stable ids are what SDK generators key on.
              generate_unique_id_function=lambda route: route.name,
              # Swagger UI's default /docs is replaced below with Scalar - same openapi.json,
              # friendlier reading/"try it" experience for the public /sdks fallback link.
              docs_url=None,
              )
app.include_router(data_sources_router)
app.include_router(placements_router)
app.include_router(analytics_router)
app.include_router(site_audits_router)


def _audit_caller(authorization: Optional[str]) -> Optional[dict]:
    """Who runs an audit while signed in on likyly.com (site_audits.signed_in_caller): the account's
    email and whether it is an admin - the same checks as every account route."""
    payload = _verified_session(authorization)
    return {"email": payload.get("email"), "is_admin": bool((payload.get("app_metadata") or {}).get("is_admin"))}


site_audits.caller_identity = _audit_caller


def _errors(*codes: int) -> dict:
    """OpenAPI `responses` entries for the error statuses an operation can return - every
    error body shares the ErrorResponse shape (detail + request_id)."""
    docs = {
        401: "Missing, invalid or revoked `X-API-Key`.",
        403: "The public key can't do this (secret key required), or a plan limit was reached.",
        404: "The referenced resource does not exist for this account.",
        409: "Not possible in the current state - `detail` says what is missing (e.g. no model to retrain yet).",
        422: "The request is malformed - `detail` lists the offending fields.",
        503: "A service this call depends on is unavailable or not configured - retry later.",
    }
    responses: dict = {code: {"model": ErrorResponse, "description": docs[code]} for code in codes}
    responses[429] = {"description": "Rate limit exceeded at the API gateway - retry shortly."}
    return responses


@app.get("/", summary="API root", description="Liveness message; also a cheap way to check the API is reachable.", tags=["models"], include_in_schema=False)
async def root():
    return {"message": "LIKYLY recommendations API - content-based (TF-IDF + pgvector semantic embeddings) and collaborative filtering (implicit ALS) recommendations"}

# The Shopify custom pixel's code, kept here so the merchant pastes a few lines that load it
# (see static/shopify-pixel.js) and gets every fix without pasting again. Public, no key.
_SHOPIFY_PIXEL_JS = (pathlib.Path(__file__).parent / "static" / "shopify-pixel.js").read_text(encoding="utf-8")


@app.get("/pixel/shopify.js", include_in_schema=False)
async def shopify_pixel_script():
    return Response(
        _SHOPIFY_PIXEL_JS,
        media_type="application/javascript; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600", "Access-Control-Allow-Origin": "*"},
    )


# Scalar, not Swagger UI (docs_url=None above): a static, account-less page that reads the
# same openapi.json and renders an interactive reference with "Try it" - the public, no-login
# surface for whoever has no SDK for their language (see likyly-website's /sdks page). Chosen
# deliberately over self-hosting a full API-client app (Hoppscotch): that has its own user
# accounts/admin panel and the self-hosted Community edition has no way to restrict signups,
# which is real exposure a stateless spec renderer like this one simply doesn't have.
_SCALAR_HTML = """<!doctype html>
<html>
  <head>
    <title>LIKYLY API Reference</title>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
  </head>
  <body>
    <script id="api-reference" data-url="/openapi.json" data-configuration='__SCALAR_CONFIGURATION__'></script>
    <script src="https://cdn.jsdelivr.net/npm/@scalar/api-reference@1.88.1/dist/browser/standalone.js"
            integrity="sha384-/+P8jAh6vXrxoFm7hw4aezGHEyd1vRk5Q6zlQPwIkx+pM359uX7HyU9Js/ZnaqQb"
            crossorigin="anonymous"></script>
  </body>
</html>"""
# What the page shows besides the spec: the LIKYLY SDK examples first (each operation's
# x-codeSamples, below) and a short list of raw HTTP clients instead of Scalar's ~40 (wget,
# HTTPie, OCaml...), curl first since it runs as is; the key pasted in X-API-Key kept in this browser so it is pasted once;
# no telemetry (connect-src 'self' would block it anyway). In an attribute, not an inline
# script: the CSP below allows no inline script.
_SCALAR_CONFIGURATION = {
    "httpClients": ["shell/curl", "node/fetch", "js/fetch", "python/requests", "php/guzzle"],
    "featuredClients": ["shell/curl", "node/fetch", "python/requests", "php/guzzle"],
    "defaultHttpClient": {"targetKey": "shell", "clientKey": "curl"},
    "authentication": {"preferredSecurityScheme": "APIKeyHeader"},
    "persistAuth": True,
    "telemetry": False,
    "showDeveloperTools": "never",
    # "Ask AI" sends the page and the question to Scalar's servers, which the CSP blocks: no dead button.
    "agent": {"disabled": True},
}
_SCALAR_HTML = _SCALAR_HTML.replace("__SCALAR_CONFIGURATION__", _html_escape(json.dumps(_SCALAR_CONFIGURATION), quote=True))
# Scalar is pinned with its hash (integrity above): the CDN can't hand this page another
# script. To update: the new version's dist/browser/standalone.js, its sha384, and the path
# in script-src below.
# style-src 'unsafe-inline': Scalar injects its styles into the page. connect-src 'self':
# openapi.json and "Try it" on this API - Scalar's proxy and account (*.scalar.com) stay out.
_SCALAR_CSP = (
    "default-src 'none'; "
    "script-src https://cdn.jsdelivr.net/npm/@scalar/api-reference@1.88.1/; "
    "style-src 'unsafe-inline'; "
    "img-src 'self' data: https:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "worker-src blob:; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)


@app.get("/docs", summary="Interactive API reference (Scalar)", include_in_schema=False)
async def api_reference():
    return HTMLResponse(_SCALAR_HTML, headers={"Content-Security-Policy": _SCALAR_CSP})

# An account can own several workspaces - every /clients/me/* route below (except POST
# /clients/me itself, which bootstraps the very first one and has nothing to select yet)
# accepts this to say which one it means. Omitted: the primary (oldest) workspace, so every
# dashboard call written before multi-workspace existed keeps working unchanged. See
# _resolve_my_client_id, which validates a given value against the account's own workspaces.
WorkspaceIdHeader = Annotated[Optional[int], Header(alias="X-Workspace-Id", description="Which of this account's workspaces this call is about. Omitted: the primary (oldest) one.")]

@app.post("/clients/me", tags=["selfServiceClient"], response_model=ClientSelf, summary="Get or create my account", responses=_errors(401))
async def get_or_create_my_client(background_tasks: BackgroundTasks, profile: tuple[str, Optional[str], Optional[str]] = Depends(get_current_supabase_profile)):
    """Called from the website once a Supabase user is logged in. First call for a given
    account provisions a client + both keys (each shown once); later calls just confirm
    the existing client without re-exposing them - see /clients/me/regenerate-secret-key
    and /clients/me/regenerate-public-key for that. Also keeps contact_email in sync from
    the JWT on every call, not just creation, so it self-heals for accounts created
    before this field existed and stays correct if the email ever changes. The account's very
    first workspace also sends the welcome email (welcome.py), whatever the sign-in method."""
    supabase_user_id, email, locale = profile
    existing = get_client_by_supabase_user_id(supabase_user_id)
    if existing:
        set_client_contact_email(existing["id"], email)
        return {
            "client_id": existing["id"], **{k: v for k, v in existing.items() if k != "id"},
            "product_types": list_product_types_for_client(existing["id"]),
        }

    client_id, raw_secret_key, raw_public_key = create_client_for_supabase_user(
        name=f"li_{uuid.uuid4().hex[:16]}", supabase_user_id=supabase_user_id, email=email,
    )
    created = get_client_by_supabase_user_id(supabase_user_id)
    # first workspace of a new account = a new sign-up: tell the team (TEAM_ALERT_WEBHOOK_URL, best effort)
    background_tasks.add_task(send_team_alert, new_account_message(email, client_id))
    background_tasks.add_task(send_welcome, email, locale)
    return {
        "client_id": client_id, "name": created["name"], "display_name": created["display_name"],
        "secret_key": raw_secret_key, "public_key": raw_public_key,
        "secret_key_hint": created["secret_key_hint"], "public_key_hint": created["public_key_hint"],
        "has_public_key": created["has_public_key"],
        "secret_key_rotated_at": created["secret_key_rotated_at"],
        "public_key_rotated_at": created["public_key_rotated_at"],
        "product_types": [],
    }

@app.get("/clients/me", tags=["selfServiceClient"], response_model=ClientSelf, summary="Read my workspace", responses=_errors(401, 404))
async def get_my_client(supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """The read-only counterpart of POST /clients/me: returns the workspace (name, key status,
    indexes) but never creates it and never carries a raw key. Safe to call from anywhere in
    the dashboard - POST /clients/me is not, since the call that provisions the account is the
    only one that can show the keys. `404` when the account has no workspace yet."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    existing = get_client_self_by_id(client_id)
    return {
        "client_id": existing["id"], **{k: v for k, v in existing.items() if k != "id"},
        "product_types": list_product_types_for_client(existing["id"]),
    }

@app.patch("/clients/me", tags=["selfServiceClient"], response_model=ClientSelf, summary="Set my workspace's display name", responses=_errors(401, 404, 422))
async def rename_my_client(payload: WorkspaceRename, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Sets the workspace's display name - the name the console shows. The technical `name` ("li_" +
    code) is left alone: it stays the identifier to quote to support, and nothing (keys, indexes,
    models) is keyed on either."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    set_client_display_name(client_id, payload.display_name)
    return await get_my_client(supabase_user_id, x_workspace_id)

@app.get("/clients/me/workspaces", tags=["selfServiceClient"], response_model=List[WorkspaceSummary], summary="List every workspace I own", responses=_errors(401, 404))
async def list_my_workspaces(supabase_user_id: str = Depends(get_current_supabase_user_id)):
    """Every workspace this account owns, oldest (primary) first - the console's workspace
    switcher. Not X-Workspace-Id-gated: there's nothing to select for "list them all"."""
    owned = list_clients_by_supabase_user_id(supabase_user_id)
    if not owned:
        raise HTTPException(status_code=404, detail="No client for this account yet - call POST /clients/me first")
    return owned

@app.post("/clients/me/workspaces", tags=["selfServiceClient"], response_model=ClientSelf, status_code=201, summary="Create an additional workspace", responses=_errors(401, 403, 404))
async def create_my_workspace(supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Creates a new, independent workspace owned by this same account - its own catalogs, keys
    and plan (starts on Basic), not a copy of the current one. Gated by the *currently selected*
    workspace's plan: a workspace is a site, and every offer is for one site (workspace_limit=1,
    i.e. none beyond the one already owned); only the internal `unlimited` plan has no cap. Same response
    shape as POST /clients/me's creation branch: a fresh key pair, shown once."""
    current_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    plan = get_client_plan(current_id)
    limit = get_plan_limits(plan)["workspace_limit"]
    owned = list_clients_by_supabase_user_id(supabase_user_id)
    if limit is not None and len(owned) >= limit:
        raise HTTPException(status_code=403, detail=plan_limit_message(plan, f"{limit} workspace(s) owned"))

    email = get_client_contact_email(current_id)
    client_id, raw_secret_key, raw_public_key = create_client_for_supabase_user(
        name=f"li_{uuid.uuid4().hex[:16]}", supabase_user_id=supabase_user_id, email=email,
    )
    created = get_client_self_by_id(client_id)
    return {
        "client_id": client_id, "name": created["name"], "display_name": created["display_name"],
        "secret_key": raw_secret_key, "public_key": raw_public_key,
        "secret_key_hint": created["secret_key_hint"], "public_key_hint": created["public_key_hint"],
        "has_public_key": created["has_public_key"],
        "secret_key_rotated_at": created["secret_key_rotated_at"],
        "public_key_rotated_at": created["public_key_rotated_at"],
        "product_types": [],
    }

@app.get("/clients/me/indexes", tags=["selfServiceClient"], response_model=List[CatalogIndex], summary="List my indexes", responses=_errors(401, 404))
async def list_my_indexes(supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """The workspace's indexes (catalogs) - one per catalog namespace (product_type) it holds
    items in, plus the ones created in the console and still empty - with their name as people
    read it, the item count and how many data sources feed it."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return _catalog_rows(client_id)


def _catalog_rows(client_id: int, only: Optional[str] = None) -> list[dict]:
    sources_per_index: dict[str, int] = {}
    for source in list_data_sources(client_id):
        sources_per_index[source["product_type"]] = sources_per_index.get(source["product_type"], 0) + 1
    labels = catalog_labels(client_id)
    return [
        {
            "name": name, "label": labels.get(name), "product_count": count_products_in_catalog(client_id, name),
            "data_source_count": sources_per_index.get(name, 0), "last_updated_at": get_last_item_write_at(client_id, name),
        }
        for name in list_catalog_names(client_id) if only is None or name == only
    ]


def _catalog_identifier(label: str) -> str:
    """"Chaussures de running" -> "chaussures-de-running": what the API calls will name it."""
    plain = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")[:64] or "catalogue"


@app.post("/clients/me/indexes", tags=["selfServiceClient"], response_model=CatalogIndex, status_code=201, summary="Create a catalog", responses=_errors(401, 403, 404, 409, 422))
async def create_my_index(payload: CatalogCreate, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """An empty catalog, named - its connector (or a file, or items pushed by the API) fills it
    afterwards. Counts against the plan's catalog cap like one created by its first items."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    name = payload.name or _catalog_identifier(payload.label)
    existing = list_catalog_names(client_id)
    if name in existing:
        raise HTTPException(status_code=409, detail=f"A catalog '{name}' already exists")
    plan = get_client_plan(client_id)
    limit = get_plan_limits(plan)["index_limit"]
    if limit is not None and len(existing) >= limit:
        raise HTTPException(status_code=403, detail=plan_limit_message(plan, f"{limit} catalog(s) max"))
    save_catalog(client_id, name, payload.label.strip())
    return _catalog_rows(client_id, only=name)[0]


@app.patch("/clients/me/indexes/{index_name}", tags=["selfServiceClient"], response_model=CatalogIndex, summary="Rename a catalog", responses=_errors(401, 404, 422))
async def rename_my_index(index_name: Annotated[str, Path(min_length=1, max_length=64, pattern=_CATALOG_PATTERN)], payload: CatalogRename, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Changes the name people read. The identifier (`name`, the product_type of the API calls)
    stays: nothing on the site has to change."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    if index_name not in list_catalog_names(client_id):
        raise HTTPException(status_code=404, detail=f"No index '{index_name}' for this account")
    save_catalog(client_id, index_name, payload.label.strip())
    return _catalog_rows(client_id, only=index_name)[0]

IndexNamePath = Annotated[str, Path(min_length=1, max_length=64, pattern=_CATALOG_PATTERN, description="An index's name, as GET /clients/me/indexes lists it.")]
IndexItemIdPath = Annotated[str, Path(
    min_length=1, max_length=255,
    description="An item's own id within the index, as GET .../items lists it (`item_id`).",
    examples=["SKU-NIKE-001"],
)]
ItemSortQuery = Annotated[
    Literal["updated_at", "-updated_at", "title", "-title", "price", "-price"],
    Query(description="Field to sort by; a leading `-` reverses it. Rows missing the field sort last either way."),
]

@app.get("/clients/me/indexes/{index_name}/items", tags=["selfServiceClient"], response_model=List[Item], summary="Browse an index's items", responses=_errors(401, 404, 422))
async def list_my_index_items(
    response: Response, index_name: IndexNamePath,
    limit: int = Query(20, ge=1, le=100, description="Page size."),
    offset: int = Query(0, ge=0, description="Rows to skip."),
    search: Optional[str] = Query(None, max_length=200, description="Matched against title and description (case-insensitive, substring)."),
    sort: ItemSortQuery = DEFAULT_ITEM_SORT,
    ids: Optional[str] = Query(None, max_length=4000, description="Comma-separated item ids (up to 50): only these items, in this order - unknown ones are left out. `limit`, `offset`, `search` and `sort` are then ignored."),
    supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None,
):
    """A read-only page of this index's items - what the "Catalogue" screen shows to confirm a
    sync actually landed the products it claimed to, and to find one by name. The total item
    count *for this search* is in the `X-Total-Count` response header (same convention as GET
    /items, the secret-key equivalent this mirrors for the dashboard). An index name that isn't
    this workspace's own, or doesn't exist, reads as empty rather than another tenant's data -
    `fetch_items` is client_id-scoped underneath."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    if ids is not None:
        # The products a placement puts forward, by id: the console shows them with their name.
        wanted = list(dict.fromkeys(i.strip() for i in ids.split(",") if i.strip()))[:50]
        rows = [row for item_id in wanted for row in fetch_items(client_id, index_name, item_id=item_id)]
        response.headers["X-Total-Count"] = str(len(rows))
        return rows
    response.headers["X-Total-Count"] = str(count_products_in_catalog(client_id, index_name, search=search))
    return fetch_items(client_id, index_name, limit=limit, offset=offset, search=search, sort=sort)

@app.put("/clients/me/indexes/{index_name}/items/{item_id}", tags=["selfServiceClient"], response_model=Item, summary="Create or replace an item", responses={201: {"model": Item, "description": "The item did not exist and was created."}, **_errors(401, 403, 404, 422)})
async def upsert_my_index_item(
    item_id: IndexItemIdPath, index_name: IndexNamePath, payload: ItemUpsert, response: Response,
    supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None,
):
    """Edits one item from the "Catalogue" browser - same idempotent create-or-replace semantics
    as PUT /items/{item_id} (the secret-key equivalent this mirrors), the whole item is the body.
    A brand-new item here also counts against the plan's product limit (the whole workspace's,
    all catalogs together), same as any other write path - see PlanLimitError below."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    try:
        created = upsert_item(client_id, index_name, item_id, payload)
    except PlanLimitError as error:
        raise HTTPException(status_code=403, detail=str(error))
    if created:
        response.status_code = 201
    return fetch_items(client_id, index_name, item_id=item_id)[0]

@app.delete("/clients/me/indexes/{index_name}/items/{item_id}", tags=["selfServiceClient"], response_model=Message, summary="Delete an item", responses=_errors(401, 404, 422))
async def delete_my_index_item(index_name: IndexNamePath, item_id: IndexItemIdPath, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Removes this item's catalog profile from the "Catalogue" browser - its past interactions
    (still valid collaborative signal) are kept, same as DELETE /items/{item_id}."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    if delete_items(client_id, index_name, [item_id]):
        raise HTTPException(status_code=404, detail=f"No item '{item_id}' in index '{index_name}'")
    return {"message": f"Item '{item_id}' deleted"}

@app.delete("/clients/me/indexes/{index_name}", tags=["selfServiceClient"], response_model=Message, summary="Delete an index", responses=_errors(401, 404))
async def delete_my_index(index_name: IndexNamePath, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Deletes the catalog from LIKYLY: its items, the connectors that fed it (or a next sync
    would bring it back) and its name. Nothing changes on the site the items came from. The
    interaction history is kept (still valid collaborative signal). A name with nothing to
    delete is a 404."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    if index_name not in list_catalog_names(client_id):
        raise HTTPException(status_code=404, detail=f"No index '{index_name}' for this account")
    for source in list_data_sources(client_id):
        if source["product_type"] == index_name:
            data_source_service.delete_data_source(client_id, source["id"])
    removed = delete_catalog(client_id, index_name)
    forget_catalog(client_id, index_name)
    return {"message": f"Index '{index_name}' deleted ({removed} item(s))"}

async def _similarity(request: Request, call, *args):
    """Runs a similarity_service function, its refusals turned into the API's answers."""
    try:
        return await run_in_threadpool(call, *args)
    except similarity_service.NotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error))
    except similarity_service.PlanLimitError:
        raise HTTPException(status_code=403, detail=pick(
            request,
            fr="Choisir les caractéristiques qui comptent dans la ressemblance fait partie du plan Pro.",
            en="Choosing the characteristics that count in the similarity is part of the Pro plan.",
        ))
    except similarity_service.ValidationError as error:
        raise HTTPException(status_code=422, detail=str(error))


@app.get("/clients/me/indexes/{index_name}/similarity", tags=["selfServiceClient"], response_model=CatalogSimilarity, summary="What counts in a catalog's similarity", responses=_errors(401, 404))
async def get_my_index_similarity(index_name: IndexNamePath, request: Request, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """The characteristics of the catalog's items, each with how much it counts when LIKYLY looks
    for items that are alike. The texts (title, description, category) always count."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return await _similarity(request, similarity_service.settings, client_id, index_name)

@app.put("/clients/me/indexes/{index_name}/similarity", tags=["selfServiceClient"], response_model=CatalogSimilarity, summary="Choose what counts in a catalog's similarity", responses=_errors(401, 403, 404, 422))
async def save_my_index_similarity(index_name: IndexNamePath, payload: CatalogSimilarityUpdate, request: Request, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Pro plan (403 on Basic), 10 characteristics at most. Applies at once to the recommendations
    that rank items by likeness (similar content, session, hybrid) - not to the trained model,
    which learns from what visitors do."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return await _similarity(request, similarity_service.save, client_id, index_name, payload.weights)

@app.post("/clients/me/indexes/{index_name}/similarity/preview", tags=["selfServiceClient"], response_model=CatalogSimilarityPreview, summary="Try what counts in a catalog's similarity", responses=_errors(401, 403, 404, 422))
async def preview_my_index_similarity(index_name: IndexNamePath, payload: CatalogSimilarityPreviewRequest, request: Request, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """The items most like one of the catalog, as ranked today and with the weights sent. Saves
    nothing and records nothing. A placement adds its own rules on top (sales, filters, the
    trained model)."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return await _similarity(request, similarity_service.preview, client_id, index_name, payload.item_id, payload.weights)

@app.get("/clients/me/placements", tags=["selfServiceClient"], response_model=List[Placement], summary="List my placements", responses=_errors(401, 404))
async def list_my_placements(supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """The workspace's recommendation placements - what "Recommandations" shows to confirm the
    agent's configuration actually landed. Same rows as GET /placements (the secret/developer-key
    admin surface), read-only and Supabase-session-gated for the dashboard instead."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return placement_service.list_placements(client_id)

@app.patch("/clients/me/placements/{slug}", tags=["selfServiceClient"], response_model=Placement, summary="Update a placement", responses=_errors(401, 404, 422))
async def update_my_placement(
    slug: str, payload: PlacementUpdate,
    supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None,
):
    """Same partial-update semantics as PATCH /placements/{slug} (the secret/developer-key
    admin route this mirrors): only the fields sent are changed - e.g. {"enabled": false} to
    turn a placement off without touching anything else, from the "Recommandations" page's
    own enable/disable and edit controls, no agent needed for the basics."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    try:
        return placement_service.update_placement(client_id, slug, payload)
    except placement_service.NotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error))
    except placement_service.ValidationError as error:
        raise HTTPException(status_code=422, detail=str(error))

@app.delete("/clients/me/placements/{slug}", tags=["selfServiceClient"], response_model=Message, summary="Delete a placement", responses=_errors(401, 404))
async def delete_my_placement(slug: str, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Deletes the block from LIKYLY - the "Supprimer" of the console's Recommandations list. The
    site's calls for it then get an empty answer: the block shows nothing. Turning it off (PATCH
    {"enabled": false}) is the reversible alternative."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    try:
        placement_service.delete_placement(client_id, slug)
    except placement_service.NotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error))
    return {"message": f"Placement '{slug}' deleted"}

@app.post("/clients/me/placements/cache/purge", tags=["selfServiceClient"], response_model=CachePurged, summary="Empty the recommendation cache (all placements)", responses=_errors(401, 404))
async def purge_my_recommendation_cache(supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """The console's "Vider le cache" for the whole workspace - same as POST /placements/cache/purge."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return placement_service.purge_cache(client_id)

@app.post("/clients/me/placements/{slug}/cache/purge", tags=["selfServiceClient"], response_model=CachePurged, summary="Empty one placement's recommendation cache", responses=_errors(401, 404))
async def purge_my_placement_cache(slug: str, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """The "Vider le cache" button of one placement in the console."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    try:
        return placement_service.purge_cache(client_id, slug)
    except placement_service.NotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error))

@app.get("/clients/me/placements/{slug}/tracking-requirements", tags=["selfServiceClient"], response_model=TrackingRequirementsOut, summary="Which events this placement needs instrumented", responses=_errors(401, 404, 422))
async def get_my_placement_tracking_requirements(
    slug: str, request: Request, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None,
):
    """Same as GET /placements/{slug}/tracking-requirements (admin) - which events to send and
    why. Shown alongside the "Par prompt"/"Par code" integration tabs so it's explicit which
    events actually matter for this placement, not just how to call /recommend."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    try:
        return placement_service.get_tracking_requirements(client_id, slug, request_language(request))
    except placement_service.NotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error))

@app.get("/clients/me/placements/{slug}/health", tags=["selfServiceClient"], response_model=PlacementHealthOut, summary="Is this placement's integration actually working?", responses=_errors(401, 404, 422))
async def get_my_placement_health(
    slug: str, request: Request, window_hours: int = Query(24, ge=1, le=24 * 30),
    supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None,
):
    """The same checklist validate_integration (the MCP tool) reports - whether recommend calls,
    impressions, clicks and the rest of the funnel actually arrived for this placement, over the
    last `window_hours`. Structured data here; the MCP tool is what renders it as ✓/⚠/✗ for an
    agent to read out."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    try:
        return placement_service.get_health(client_id, slug, window_hours, request_language(request))
    except placement_service.NotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error))

@app.get("/clients/me/analytics/summary", tags=["selfServiceClient"], response_model=AnalyticsSummaryOut, summary="Recommendation performance - totals", responses=_errors(401, 404))
async def get_my_analytics_summary(
    start: Optional[date] = Query(None, description="Inclusive start date (YYYY-MM-DD). Defaults to 7 days before `end`."),
    end: Optional[date] = Query(None, description="Inclusive end date (YYYY-MM-DD). Defaults to today."),
    supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None,
    authorization: Optional[str] = Header(None),
):
    """Recommendations served, impressions, clicks and CTR - the "Performance" page's summary
    cards, always available on any plan. The [start, end] range is server-clamped to this
    workspace's plan (Basic: the last 30 days, Pro: 90, Pro Max: 365) regardless of what was asked for - never trust
    the client's requested range beyond the plan's own cap, same principle as every other limit
    here. A LIKYLY admin gets Pro's window (see _analytics_plan)."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    plan, _ = _analytics_plan(client_id, authorization)
    since, until, start_date, end_date = _resolve_analytics_window(plan, start, end, default_days=7)
    summary = recommendation_performance_summary(client_id, since, until=until)
    return {"start": start_date.isoformat(), "end": end_date.isoformat(), **summary}

@app.get("/clients/me/purchase-tracking", tags=["selfServiceClient"], response_model=PurchaseTrackingOut, summary="Are my purchases reaching LIKYLY?", responses=_errors(401, 404, 422))
async def get_my_purchase_tracking(
    days: int = Query(30, ge=1, le=90, description="How many days back to count."),
    supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None,
):
    """The console's "Suivi des achats" panel: purchases received, how many carry a
    recommendation_id and a numeric price (the two things the attributed revenue needs), the add
    to cart and the clicks on recommendations. Counts only, so every plan gets it - it says what
    is missing in an integration, not what it earns."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    since = datetime.now(timezone.utc) - timedelta(days=days)
    return {"window_days": days, **purchase_tracking_status(client_id, since)}

def _performance_totals(client_id: int, since, until, placement: Optional[str]) -> tuple[dict, dict[str, dict]]:
    """Totals over [since, until] (served, impressions, clicks, CTR, attributed purchases and
    revenue), optionally for one placement, plus the per-day revenue they were summed from."""
    summary = recommendation_performance_summary(client_id, since, until=until, placement=placement)
    revenue_by_day = recommendation_attributed_revenue_by_day(client_id, since, until, placement=placement)
    purchases = sum(day["purchases"] for day in revenue_by_day.values())
    revenue = round(sum(day["revenue"] for day in revenue_by_day.values()), 2)
    confirmed_purchases = sum(day["confirmed_purchases"] for day in revenue_by_day.values())
    confirmed_revenue = round(sum(day["confirmed_revenue"] for day in revenue_by_day.values()), 2)
    return {**summary, "purchases": purchases, "revenue": revenue, "confirmed_purchases": confirmed_purchases, "confirmed_revenue": confirmed_revenue}, revenue_by_day


@app.get("/clients/me/analytics/detail", tags=["selfServiceClient"], response_model=AnalyticsDetailOut, summary="Recommendation performance - trend, comparison, by placement, revenue, top items", responses=_errors(401, 403, 404))
async def get_my_analytics_detail(
    start: Optional[date] = Query(None, description="Inclusive start date (YYYY-MM-DD). Defaults to 30 days before `end`."),
    end: Optional[date] = Query(None, description="Inclusive end date (YYYY-MM-DD). Defaults to today."),
    placement: Optional[str] = Query(None, description="Only this placement (slug) for the totals, the comparison and the trend. The by-placement breakdown and the top items always cover every placement."),
    compare_start: Optional[date] = Query(None, description="First day of the period to compare with (YYYY-MM-DD), as long as the one shown - e.g. the same days a year earlier. Defaults to the period just before."),
    supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None,
    authorization: Optional[str] = Header(None),
):
    """The depth behind the summary - totals with attributed purchases and revenue, the same
    totals over the period just before (same length) to compare, a day-by-day trend, a
    per-placement breakdown with revenue, and the items recommendations worked best on.
    Revenue = purchases that carry a recommendation_id. Every plan (403 only for a plan without
    `analytics_detail`, with the same plan_limit_message wording as every other gated feature);
    a LIKYLY admin looking at a Free workspace gets Pro's longer window, with `admin_view: true`
    (see _analytics_plan)."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    plan, admin_view = _analytics_plan(client_id, authorization)
    limits = get_plan_limits(plan)
    if not limits["analytics_detail"]:
        raise HTTPException(status_code=403, detail=plan_limit_message(plan, "detailed performance data (trend, by placement, revenue)"))
    since, until, start_date, end_date = _resolve_analytics_window(plan, start, end, default_days=30)

    totals, revenue_by_day = _performance_totals(client_id, since, until, placement)

    # The period compared with, same number of days: the one just before, or the one starting on
    # compare_start (never after the period shown) - what every change on the page is measured on.
    span = end_date - start_date
    if compare_start is not None and compare_start < start_date:
        prev_start_date = compare_start
        prev_end_date = min(compare_start + span, start_date - timedelta(days=1))
    else:
        prev_end_date = start_date - timedelta(days=1)
        prev_start_date = prev_end_date - span
    prev_since = datetime.combine(prev_start_date, datetime.min.time(), tzinfo=timezone.utc)
    prev_until = datetime.combine(prev_end_date, datetime.max.time(), tzinfo=timezone.utc)
    previous, _ = _performance_totals(client_id, prev_since, prev_until, placement)

    timeseries = recommendation_trend(client_id, since, until, placement=placement)

    return {
        "start": start_date.isoformat(), "end": end_date.isoformat(), "placement": placement,
        "totals": totals,
        "previous": {
            "start": prev_start_date.isoformat(), "end": prev_end_date.isoformat(), **previous,
            "timeseries": recommendation_trend(client_id, prev_since, prev_until, placement=placement),
            "by_placement": recommendation_performance_by_placement_with_revenue(client_id, prev_since, prev_until),
            # Wider than the 10 shown: an item of this period's top is likely found here.
            "top_items": recommendation_top_items(client_id, prev_since, prev_until, limit=50),
        },
        "timeseries": timeseries,
        "by_placement": recommendation_performance_by_placement_with_revenue(client_id, since, until),
        "revenue": {
            "purchases": totals["purchases"], "revenue": totals["revenue"],
            "confirmed_purchases": totals["confirmed_purchases"], "confirmed_revenue": totals["confirmed_revenue"],
        },
        "top_items": recommendation_top_items(client_id, since, until, limit=10),
        "admin_view": admin_view,
    }

@app.post("/clients/me/regenerate-secret-key", tags=["selfServiceClient"], response_model=ClientSelf, summary="Regenerate my secret key", responses=_errors(401, 404))
async def regenerate_my_secret_key(supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Invalidates the current secret key and issues a new one - the only way to recover
    from a lost key, since the raw value is never stored."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    existing = get_client_self_by_id(client_id)

    raw_key = regenerate_secret_key(existing["id"])
    updated = get_client_self_by_id(client_id)
    return {
        "client_id": existing["id"], "name": existing["name"], "display_name": existing["display_name"], "secret_key": raw_key,
        "secret_key_hint": updated["secret_key_hint"], "public_key_hint": updated["public_key_hint"],
        "has_public_key": updated["has_public_key"],
        "secret_key_rotated_at": updated["secret_key_rotated_at"],
        "public_key_rotated_at": updated["public_key_rotated_at"],
        "product_types": list_product_types_for_client(existing["id"]),
    }

@app.post("/clients/me/regenerate-public-key", tags=["selfServiceClient"], response_model=ClientSelf, summary="Regenerate my public key", responses=_errors(401, 404))
async def regenerate_my_public_key(supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Same as regenerate-secret-key, for the restricted public key."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    existing = get_client_self_by_id(client_id)

    raw_key = regenerate_public_key(existing["id"])
    updated = get_client_self_by_id(client_id)
    return {
        "client_id": existing["id"], "name": existing["name"], "display_name": existing["display_name"], "public_key": raw_key,
        "secret_key_hint": updated["secret_key_hint"], "public_key_hint": updated["public_key_hint"],
        "has_public_key": True,
        "secret_key_rotated_at": updated["secret_key_rotated_at"],
        "public_key_rotated_at": updated["public_key_rotated_at"],
        "product_types": list_product_types_for_client(existing["id"]),
    }

@app.get("/clients/me/usage", tags=["selfServiceClient"], response_model=ClientUsageSummary, summary="My plan usage", responses=_errors(401, 404))
async def get_my_usage(supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Account-wide plan/product-count numbers for the self-service dashboard - separate
    from /clients/me/models/status, which is scoped to one product_type."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return _usage_summary(client_id)

@app.get("/clients/me/plans", tags=["selfServiceClient"], response_model=List[PlanLimits], summary="Compare the plans", responses=_errors(401))
async def list_plans(supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """What each plan allows, straight from the limits the API enforces - so the
    upgrade page can show what Pro adds without hard-coding numbers that would drift. `null` =
    no cap. The internal `unlimited` plan (demo/pilot accounts) is not offered. Measured as this
    workspace's channel measures them: orders a month for a shop tied by the app for Shopify,
    products everywhere else (db.channel_limits)."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    shopify = is_shopify_client(client_id)
    return [{"plan": plan, **channel_limits(get_plan_limits(plan), shopify)} for plan in OFFERED_PLANS]

@app.post(
    "/clients/me/upgrade-request", tags=["selfServiceClient"], response_model=UpgradeRequestReceived, status_code=201,
    summary="Request a plan upgrade",
    responses={**_errors(401, 404, 422), 429: {"model": ErrorResponse, "description": "Too many upgrade requests from this workspace in the last 24 hours."}},
)
async def create_my_upgrade_request(payload: UpgradeRequestCreate, request: Request, background_tasks: BackgroundTasks, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """There is no online payment yet: this is how a workspace asks for the Pro plan. The answers are
    stored, then emailed to the team (contact@likyly.com) with the workspace's plan and current
    usage attached - the email goes out in the background, so a mail problem never fails the request.
    A few requests per day per workspace, no more."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    existing = get_client_self_by_id(client_id)
    if count_upgrade_requests_since(client_id, utcnow() - timedelta(hours=24)) >= UPGRADE_REQUESTS_PER_DAY:
        raise HTTPException(status_code=429, detail=pick(
            request,
            fr="Vous avez déjà envoyé plusieurs demandes aujourd'hui - nous revenons vers vous très vite par email.",
            en="You have already sent several requests today - we'll get back to you by email very soon.",
        ))

    form = payload.model_dump(exclude={"consent"})
    row = create_upgrade_request(client_id, form)
    account_email = get_client_contact_email(client_id)
    subject, body = render_email(row["id"], existing, _usage_summary(client_id), account_email, form)
    background_tasks.add_task(notify_team, row["id"], subject, body, account_email)
    log_event("upgrade_request_received", client_id=client_id, upgrade_request_id=row["id"])
    return {"id": row["id"], "created_at": row["created_at"]}

@app.get("/clients/me/data-sources", tags=["selfServiceClient"], response_model=List[DataSource], summary="List my data sources", responses=_errors(401, 404))
async def list_my_data_sources(supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """The catalog connection(s) attached to this workspace - what the dashboard's "Données"
    tab shows, alongside /clients/me/usage's data_source_count/data_source_limit. A read-only
    mirror of GET /data-sources (which needs the secret/developer key, for a coding agent) -
    this one is Supabase-session-gated instead, for the logged-in dashboard user; both list
    the same rows, scoped to the same client_id, credentials never included either way."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return list_data_sources(client_id)

@app.post("/clients/me/data-sources/{data_source_id}/sync", tags=["selfServiceClient"], response_model=SyncRun, status_code=202, summary="Trigger a sync", responses=_errors(401, 404, 422))
async def sync_my_data_source(data_source_id: int, payload: SyncTriggerRequest, background_tasks: BackgroundTasks, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Manually triggers a sync for one of this workspace's data sources - the dashboard's
    "Synchroniser maintenant" button. A Supabase-session-gated mirror of POST /data-sources/{id}/sync
    (which needs the secret/developer key, for a coding agent): same trigger_sync underneath, so the
    same rules apply - 404 if the source doesn't belong to this account, 422 for a push-only source
    type (Shopify webhooks, WooCommerce) that has nothing to trigger, 429 for the cooldown floor or
    the plan's daily cap (see /clients/me/plans' manual_sync_daily_limit)."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    try:
        run = data_source_service.trigger_sync(client_id, data_source_id, payload.mode)
    except data_source_service.NotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error))
    except data_source_service.ValidationError as error:
        raise HTTPException(status_code=422, detail=str(error))
    except data_source_service.RateLimitError as error:
        raise HTTPException(status_code=429, detail=str(error))
    background_tasks.add_task(data_source_service.run_sync_job, client_id, data_source_id, run["mode"], run["id"])
    return run

@app.patch("/clients/me/data-sources/{data_source_id}", tags=["selfServiceClient"], response_model=DataSource, summary="Update a data source", responses=_errors(401, 404, 422))
async def update_my_data_source(data_source_id: int, payload: DataSourceUpdate, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Supabase-session-gated mirror of PATCH /data-sources/{id} - the dashboard's connector
    settings (rename, and whatever else the same service accepts). Same rules underneath."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    try:
        return data_source_service.update_data_source(client_id, data_source_id, payload)
    except data_source_service.NotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error))
    except data_source_service.ValidationError as error:
        raise HTTPException(status_code=422, detail=str(error))

@app.get("/clients/me/data-sources/{data_source_id}/fields", tags=["selfServiceClient"], response_model=SourceFieldsOut, summary="What LIKYLY reads, and can read, in a source", responses=_errors(401, 404))
async def get_my_data_source_fields(data_source_id: int, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """The mapping in force and, for a source LIKYLY reads, the fields its first items carry right
    now with an example each - the choices offered by the console's connector settings. The source
    is read on the spot; when it doesn't answer, `fields` is empty and `error` says why."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    try:
        return await run_in_threadpool(data_source_service.source_fields, client_id, data_source_id)
    except data_source_service.NotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error))

@app.put("/clients/me/data-sources/{data_source_id}/field-mapping", tags=["selfServiceClient"], response_model=DataSource, summary="Choose what LIKYLY reads in the products", responses=_errors(401, 403, 404, 422))
async def save_my_field_mapping(data_source_id: int, payload: FieldMappingIn, request: Request, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Pro plan (403 on Basic). The whole mapping is replaced: the product's own fields (title,
    description, price...) and its characteristics (`attributes`, 50 at most). It applies to every
    product at the next sync, or the next push. The field that identifies a product can't change
    here - every product would be created a second time."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    try:
        return await run_in_threadpool(data_source_service.save_characteristics, client_id, data_source_id, payload.mapping)
    except data_source_service.NotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error))
    except data_source_service.PlanLimitError:
        raise HTTPException(status_code=403, detail=pick(
            request,
            fr="Choisir ce que LIKYLY lit dans tes produits fait partie du plan Pro.",
            en="Choosing what LIKYLY reads in your products is part of the Pro plan.",
        ))
    except data_source_service.ValidationError as error:
        raise HTTPException(status_code=422, detail=str(error))

@app.delete("/clients/me/data-sources/{data_source_id}", tags=["selfServiceClient"], response_model=Message, summary="Delete a data source", responses=_errors(401, 404))
async def delete_my_data_source(data_source_id: int, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Supabase-session-gated mirror of DELETE /data-sources/{id} - how the dashboard
    "changes connector": the source and its sync history go, the catalog's items stay (they
    belong to the catalog, not to the source), and a different type can then be connected."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    try:
        data_source_service.delete_data_source(client_id, data_source_id)
    except data_source_service.NotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error))
    return {"message": f"Data source {data_source_id} deleted"}

@app.post("/clients/me/data-sources/{data_source_id}/push-secret/rotate", tags=["selfServiceClient"], response_model=PushSecretIssued, summary="Rotate a push source's shared secret", responses=_errors(401, 404, 422))
async def rotate_my_push_secret(data_source_id: int, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Supabase-session-gated mirror of POST /data-sources/{id}/push-secret/rotate - push
    sources (webhook, woocommerce, prestashop) only. The new secret is returned once; the old one stops
    working immediately."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    try:
        return {"push_secret": data_source_service.rotate_push_secret(client_id, data_source_id)}
    except data_source_service.NotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error))
    except data_source_service.ValidationError as error:
        raise HTTPException(status_code=422, detail=str(error))

@app.get("/clients/me/data-sources/{data_source_id}/syncs", tags=["selfServiceClient"], response_model=List[SyncRun], summary="Recent sync runs", responses=_errors(401, 404, 422))
async def list_my_data_source_syncs(data_source_id: int, limit: int = Query(20, ge=1, le=100), supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Recent sync attempts for one data source - what the dashboard polls after "Synchroniser
    maintenant" to show progress, and reads today's runs from to grey the button out once the
    plan's daily cap is reached rather than let the click fail with a 429."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    try:
        return data_source_service.list_syncs(client_id, data_source_id, limit)
    except data_source_service.NotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error))

@app.get("/clients/me/data-sources/{data_source_id}/syncs/{run_id}/changes", tags=["selfServiceClient"], response_model=List[SyncChange], summary="What a sync changed", responses=_errors(401, 404, 422))
async def list_my_sync_changes(data_source_id: int, run_id: int, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """The change log of one sync run: each product it added, updated (with the fields that
    changed), removed or rejected (with why). Unchanged products leave no entry. At most 500
    entries per run (its counts stay exact), kept 90 days; empty for a run from before the log
    existed (2026-12-12)."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    try:
        return data_source_service.list_sync_changes(client_id, data_source_id, run_id)
    except data_source_service.NotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error))

@app.get("/clients/me/site-connection", tags=["selfServiceClient"], response_model=SiteConnectionStatus, summary="Sites and tools calling LIKYLY", responses=_errors(401, 404))
async def get_my_site_connection(supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Is the site connected? The sites seen calling LIKYLY with this workspace's keys (the
    Origin of browser calls: scheme, host and port only) and the SDKs, plugins and tools seen
    calling it (their User-Agent), each with when it was first and last seen - recorded at most
    every 10 minutes."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return {
        "sites": [{**s, "development": _is_development_origin(s["origin"])} for s in list_client_sites(client_id)],
        "integrations": list_client_integrations(client_id),
    }

# The default event types' labels (db.DEFAULT_EVENT_TYPES, stored in French) in English.
DEFAULT_EVENT_TYPE_LABELS_EN = {
    "purchase": "Purchase", "view": "View", "impression": "Impression", "click": "Click",
    "add_to_cart": "Add to cart", "remove_from_cart": "Remove from cart",
}
_DEFAULT_EVENT_TYPE_LABELS_FR = {event_type: label for event_type, label, _tier in DEFAULT_EVENT_TYPES}


def localized_event_type(row: dict, language: str) -> dict:
    """An event type for the console: a default type still carrying its default French label shows
    it in English when asked; a label the tenant wrote stays as written."""
    if language == "en" and row.get("label") == _DEFAULT_EVENT_TYPE_LABELS_FR.get(row.get("event_type")):
        return {**row, "label": DEFAULT_EVENT_TYPE_LABELS_EN.get(row["event_type"], row["label"])}
    return row


@app.get("/clients/me/event-types", tags=["selfServiceClient"], response_model=List[EventType], summary="List my event types", responses=_errors(401, 404))
async def list_my_event_types(request: Request, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Every event type this tenant has registered - "purchase"/"view" always exist
    (seeded at client creation, see seed_default_event_types in db.py); others appear
    either because the tenant added them here or because an integration auto-registered
    them by calling POST /events/{event_type} for a new type. A default type's label, as long as
    the tenant hasn't renamed it, comes in the caller's language (Accept-Language)."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return [localized_event_type(row, request_language(request)) for row in get_client_event_types(client_id)]

@app.post("/clients/me/event-types", tags=["selfServiceClient"], response_model=EventType, summary="Register an event type", responses=_errors(401, 404, 422))
async def create_my_event_type(payload: EventTypeCreate, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Registers an event type for this account with a label and a training-weight tier (`aucun`, `faible`, `moyen`, `fort`). Types are also auto-registered the first time they are sent to `POST /events/{event_type}`."""
    if payload.tier not in EVENT_TIER_WEIGHTS:
        raise HTTPException(status_code=422, detail=f"Unknown tier '{payload.tier}' - must be one of {sorted(EVENT_TIER_WEIGHTS)}")
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return upsert_client_event_type(client_id, payload.event_type, payload.label, payload.tier)

@app.patch("/clients/me/event-types/{event_type}", tags=["selfServiceClient"], response_model=EventType, summary="Update an event type", responses=_errors(401, 404, 422))
async def update_my_event_type(event_type: EventTypePath, payload: EventTypeUpdate, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Changes the label and/or tier of an existing event type. Past events keep their type; only future training uses the new weight."""
    if payload.tier is not None and payload.tier not in EVENT_TIER_WEIGHTS:
        raise HTTPException(status_code=422, detail=f"Unknown tier '{payload.tier}' - must be one of {sorted(EVENT_TIER_WEIGHTS)}")
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    existing = next((e for e in get_client_event_types(client_id) if e["event_type"] == event_type), None)
    if existing is None:
        raise HTTPException(status_code=404, detail=f"No event type '{event_type}' registered for this client")
    return upsert_client_event_type(
        client_id, event_type,
        payload.label if payload.label is not None else existing["label"],
        payload.tier if payload.tier is not None else existing["tier"],
    )

@app.delete("/clients/me/event-types/{event_type}", tags=["selfServiceClient"], response_model=Message, summary="Delete an event type", responses=_errors(401, 404, 422))
async def delete_my_event_type(event_type: EventTypePath, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Deleting the definition doesn't touch past interactions already recorded under
    this event_type - they fall back to the default tier's weight in training (see
    get_client_event_type_weights in db.py) rather than vanish or error."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    if not delete_client_event_type(client_id, event_type):
        raise HTTPException(status_code=404, detail=f"No event type '{event_type}' registered for this client")
    return {"message": f"Event type '{event_type}' deleted"}


@app.post("/clients/me/public-keys", tags=["selfServiceClient"], response_model=SitePublicKeyCreated, summary="Create a public key for one site", responses=_errors(401, 404, 409, 422))
async def create_my_site_public_key(payload: SitePublicKeyCreate, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """One more restricted public key for this workspace - same scope as the workspace's own
    public key, but the others keep working: a new site or project gets its key without
    breaking the ones already live (regenerate-public-key replaces the workspace key, so every
    site using it stops). Listed again later with its value (it is public)."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    try:
        row, raw_key = create_site_public_key(client_id, payload.name.strip())
    except TooManyPublicKeysError as error:
        raise HTTPException(status_code=409, detail=str(error))
    return {**row, "public_key": raw_key}


def _user_token_policy(client_id: int) -> dict:
    policy = get_user_token_policy(client_id)
    return {**policy, "enforced": bool(policy["required"] or policy["signed_since"])}


@app.get("/clients/me/user-tokens", tags=["selfServiceClient"], response_model=UserTokenPolicy, summary="Signed user ids: where this workspace stands", responses=_errors(401, 404))
async def get_my_user_token_policy(supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Whether a public-key call naming a user must carry its user_token (user_tokens.py)."""
    return _user_token_policy(await _resolve_my_client_id(supabase_user_id, x_workspace_id))


@app.put("/clients/me/user-tokens", tags=["selfServiceClient"], response_model=UserTokenPolicy, summary="Require signed user ids now", responses=_errors(401, 404, 422))
async def set_my_user_token_policy(payload: UserTokenPolicyUpdate, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """`required: true` asks for a user_token from now on, without waiting for a first signed
    call. `false` only lifts that request: once the integration has signed, it stays enforced."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    set_require_user_token(client_id, payload.required)
    user_tokens.clear()
    return _user_token_policy(client_id)


@app.get("/clients/me/keys", tags=["selfServiceClient"], response_model=WorkspaceKeys, summary="List my API keys", responses=_errors(401, 404))
async def list_my_keys(supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """The public and secret keys that work, oldest first - the workspace's own key of each kind
    first (id `workspace`). A public key comes with its value when it is kept; a secret key never."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return {**list_workspace_keys(client_id), "max_per_kind": MAX_KEYS_PER_KIND}


@app.post("/clients/me/keys", tags=["selfServiceClient"], response_model=WorkspaceKeyCreated, summary="Create an API key", responses=_errors(401, 404, 409, 422))
async def create_my_key(payload: WorkspaceKeyCreate, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """A new public or secret key, named; the others keep working. `409` past 3 keys of that kind.
    The response is the only time a secret key is shown in full."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    try:
        entry, raw_key = create_workspace_key(client_id, payload.kind, payload.name.strip())
    except TooManyKeysError as error:
        raise HTTPException(status_code=409, detail=str(error))
    user_tokens.clear()  # a new secret key signs user_tokens from now on
    return {**entry, "key": raw_key}


@app.patch("/clients/me/keys/{kind}/{key_id}", tags=["selfServiceClient"], response_model=WorkspaceKey, summary="Rename an API key", responses=_errors(401, 404, 422))
async def rename_my_key(kind: Literal["public", "secret"], key_id: str, payload: WorkspaceKeyRename, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Only the name changes: the key itself keeps working as it is. `key_id` is `workspace` for the
    key the workspace was created with."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    entry = rename_workspace_key(client_id, kind, key_id, payload.name.strip())
    if entry is None:
        raise HTTPException(status_code=404, detail=f"No {kind} key '{key_id}' for this workspace")
    return entry


@app.delete("/clients/me/keys/{kind}/{key_id}", tags=["selfServiceClient"], response_model=Message, summary="Delete an API key", responses=_errors(401, 404))
async def delete_my_key(kind: Literal["public", "secret"], key_id: str, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Immediate and permanent: whatever uses the key gets 401s from now on. Deleting a secret key
    also ends the user_tokens it signed and the performance report links it signed."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    if not delete_workspace_key(client_id, kind, key_id):
        raise HTTPException(status_code=404, detail=f"No {kind} key '{key_id}' for this workspace")
    user_tokens.clear()
    return {"message": f"{kind.capitalize()} key '{key_id}' deleted"}


@app.get("/clients/me/public-keys", tags=["selfServiceClient"], response_model=List[SitePublicKey], summary="List my site public keys", responses=_errors(401, 404))
async def list_my_site_public_keys(supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Active keys first, then revoked ones, each with its value: a public key is public (it
    ships in a site's pages), so the console can put it in the code it hands out. Revoked keys
    and keys created before values were kept have none."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return list_site_public_keys(client_id)


@app.delete("/clients/me/public-keys/{key_id}", tags=["selfServiceClient"], response_model=Message, summary="Revoke a site public key", responses=_errors(401, 404))
async def revoke_my_site_public_key(key_id: int, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Immediate and permanent: the site using it gets 401s right away (its blocks disappear).
    The workspace's other public keys are untouched."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    if not revoke_site_public_key(client_id, key_id):
        raise HTTPException(status_code=404, detail=f"No active site public key '{key_id}' for this workspace")
    return {"message": f"Site public key '{key_id}' revoked"}


@app.post("/clients/me/developer-keys", tags=["selfServiceClient"], response_model=DeveloperKeyCreated, summary="Create a developer key", responses=_errors(401, 404, 422))
async def create_my_developer_key(payload: DeveloperKeyCreate, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """A third credential kind, alongside the secret/public keys - meant for a coding agent
    (Claude Code, Codex) managing data sources, never for a runtime environment or browser
    JS. Scoped and independently revocable: a leak only exposes whatever `scopes` it was
    minted with (see GET /data-sources/types' sibling docs for the vocabulary), never full
    account access like the secret key. Shown once - store it now."""
    unknown = sorted(set(payload.scopes) - ALLOWED_SCOPES)
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown scope(s) {unknown} - must be a subset of {sorted(ALLOWED_SCOPES)}")
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    row, raw_key = create_developer_key(client_id, payload.name, payload.scopes)
    return {**row, "key": raw_key}


@app.get("/clients/me/developer-keys", tags=["selfServiceClient"], response_model=List[DeveloperKey], summary="List my developer keys", responses=_errors(401, 404))
async def list_my_developer_keys(supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Never includes the raw key value - only create_my_developer_key does, once."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return list_developer_keys(client_id)


@app.delete("/clients/me/developer-keys/{key_id}", tags=["selfServiceClient"], response_model=Message, summary="Revoke a developer key", responses=_errors(401, 404))
async def revoke_my_developer_key(key_id: int, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Immediate and permanent - a revoked key stops authenticating right away, with no
    replacement issued (mint a new one via create_my_developer_key if needed)."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    if not revoke_developer_key(client_id, key_id):
        raise HTTPException(status_code=404, detail=f"No developer key '{key_id}' for this account")
    return {"message": f"Developer key '{key_id}' revoked"}


# OAuth (Claude, ChatGPT): Supabase Auth is the OAuth 2.1 server; the MCP server at
# mcp.likyly.com forwards the assistant's access token as X-API-Key, and the admin routers
# (scoped_auth) accept it with scoped_auth.OAUTH_SCOPES, on the workspace picked at consent.
_OAUTH_CLIENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _client_id_for_oauth_token(token: str) -> tuple[int, frozenset]:
    """The workspace a Supabase OAuth access token acts on, and the scopes it has there. Same
    checks as a console session (signature, expiry, second factor), plus a `client_id` claim:
    only a token issued to an OAuth client (an assistant) is accepted here, never the website's
    own session. The workspace is the one picked on the consent page, else the account's primary
    one; the scopes are the read ones when the account chose "read only" there. A token issued
    before the account removed the assistant is refused."""
    payload = _verified_session(f"Bearer {token}", allow_oauth=True)
    oauth_client_id = payload.get("client_id")
    if not isinstance(oauth_client_id, str) or not oauth_client_id:
        raise HTTPException(status_code=401, detail="Not an OAuth access token - use your developer key, or connect through mcp.likyly.com")
    owned = list_clients_by_supabase_user_id(payload["sub"])
    if not owned:
        raise HTTPException(status_code=403, detail="No LIKYLY workspace for this account yet - sign in once on https://www.likyly.com/account")
    grant = get_oauth_grant(payload["sub"], oauth_client_id)
    if grant is None:
        return owned[0]["id"], scoped_auth.OAUTH_SCOPES
    revoked_at = grant["revoked_at"]
    if revoked_at is not None and float(payload.get("iat") or 0) <= revoked_at.timestamp():
        raise HTTPException(status_code=401, detail="This assistant was removed from your LIKYLY account - connect it again")
    scopes = scoped_auth.OAUTH_READ_SCOPES if grant["access"] == "read" else scoped_auth.OAUTH_SCOPES
    if any(c["id"] == grant["client_id"] for c in owned):
        return grant["client_id"], scopes
    return owned[0]["id"], scopes


scoped_auth.oauth_client_resolver = _client_id_for_oauth_token


@app.put("/clients/me/oauth-grants/{oauth_client_id}", tags=["selfServiceClient"], response_model=Message, summary="Choose the workspace an assistant acts on, and what it may do", responses=_errors(401, 403, 404, 422))
async def set_my_oauth_workspace(
    oauth_client_id: str, payload: Optional[OAuthGrantRequest] = None,
    supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None,
):
    """Called by likyly.com's consent page, just before the account approves an assistant
    (Claude, ChatGPT) through OAuth: the assistant then acts on the workspace given in
    X-Workspace-Id (the primary one without it), with `access` "read" (see) or "write" (also
    connect catalogs, change placements - the default). Changing it later: connect the assistant
    again."""
    if not _OAUTH_CLIENT_ID_PATTERN.match(oauth_client_id):
        raise HTTPException(status_code=422, detail="Invalid OAuth client id")
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    set_oauth_workspace_grant(supabase_user_id, oauth_client_id, client_id, (payload.access if payload else "write"))
    return {"message": "Workspace chosen for this assistant"}


@app.delete("/clients/me/oauth-grants/{oauth_client_id}", tags=["selfServiceClient"], response_model=Message, summary="Cut an assistant off at once", responses=_errors(401, 404, 422))
async def revoke_my_oauth_grant(oauth_client_id: str, supabase_user_id: str = Depends(get_current_supabase_user_id)):
    """Called by the console when the account removes an assistant (after Supabase revokes its
    grant): the access tokens it already holds - valid an hour - are refused from now on."""
    if not _OAUTH_CLIENT_ID_PATTERN.match(oauth_client_id):
        raise HTTPException(status_code=422, detail="Invalid OAuth client id")
    owned = list_clients_by_supabase_user_id(supabase_user_id)
    if not owned:
        raise HTTPException(status_code=404, detail="No LIKYLY workspace for this account")
    revoke_oauth_grant(supabase_user_id, oauth_client_id, owned[0]["id"])
    return {"message": "Assistant removed"}


def _clean_cell(row, column: str):
    """None for a missing/empty/NaN CSV cell - pandas represents an empty cell as NaN
    (a float), which every downstream Optional field here expects as None instead."""
    if column not in row.index:
        return None
    value = row[column]
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    return value


def _cell_id(row, *columns: str) -> Optional[str]:
    """First non-empty of the given columns, as a string. The CSV is read with every cell as
    text (see _read_import_file), so an id like "007" or "SKU-1" survives untouched instead of
    being coerced to a number."""
    for column in columns:
        value = _clean_cell(row, column)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def _cell_int(row, column: str) -> Optional[int]:
    value = _clean_cell(row, column)
    return int(float(value)) if value is not None else None


def _cell_str(row, column: str) -> Optional[str]:
    value = _clean_cell(row, column)
    return str(value) if value is not None else None


def _json_records(raw: bytes) -> list[dict]:
    """The rows of a JSON import: a list of objects, or an object wrapping exactly one such list
    ({"items": [...]}, {"products": [...]}) - the shapes exports and APIs commonly produce."""
    data = json.loads(raw)
    if isinstance(data, dict):
        lists = [value for value in data.values() if isinstance(value, list)]
        if len(lists) != 1:
            raise ValueError("expected a list of objects, or an object holding exactly one list")
        data = lists[0]
    if not isinstance(data, list) or not all(isinstance(record, dict) for record in data):
        raise ValueError("expected a list of objects")
    return data


def _read_import_file(file: UploadFile) -> pd.DataFrame:
    """A CSV or JSON upload as a table of text cells with the same columns either way, so the
    three import routes below don't care which it was. `attrs["first_row"]` is the row number to
    report for the first record: 2 for a CSV (line 1 is the header), 1 for a JSON list."""
    is_json = (file.filename or "").lower().endswith(".json") or (file.content_type or "").split(";")[0] == "application/json"
    if is_json:
        try:
            records = _json_records(file.file.read())
            # Text like the CSV path: an id such as 1.0 or "007" must never become a number.
            frame = pd.DataFrame(
                [{key: (None if value is None else value if isinstance(value, str) else json.dumps(value)) for key, value in record.items()} for record in records],
                dtype=object,
            )
        except Exception as error:
            raise HTTPException(status_code=422, detail=f"Could not parse JSON: {error}")
        frame.attrs["first_row"] = 1
        return frame
    try:
        # dtype=str: ids are opaque strings now - never let pandas turn them into numbers.
        frame = pd.read_csv(file.file, dtype=str)
    except Exception as error:
        raise HTTPException(status_code=422, detail=f"Could not parse CSV: {error}")
    frame.attrs["first_row"] = 2
    return frame


def _row_error_message(error: Exception) -> str:
    """What a CSV row's failure may say to the uploader. Validation problems (bad value,
    missing column, plan limit) are theirs to fix and safe to show; anything else - a database
    error carries the SQL statement and its parameters - is not, so it is logged and replaced."""
    from pydantic import ValidationError
    if isinstance(error, (ValueError, KeyError, PlanLimitError)) and not isinstance(error, ValidationError):
        return str(error)
    if isinstance(error, ValidationError):
        return "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in error.errors())
    log_event("csv_row_failed", level=logging.ERROR, error_type=type(error).__name__)
    return "Unexpected error while importing this row"


def _import_summary(rows_total: int, errors: list[dict]) -> dict:
    return {"rows_total": rows_total, "rows_ok": rows_total - len(errors), "errors": errors}


@app.post(
    "/clients/me/import/products", tags=["selfServiceClient"], response_model=ImportSummary,
    summary="Import items from a CSV or JSON file",
    responses=_errors(401, 422),
)
async def import_my_products(
    data_product_type: ProductType, file: UploadFile = File(...),
    supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None,
):
    """Bulk equivalent of PUT /items/{item_id} - columns:
    item_id,title,description,genre_1,author,year,url,price (only item_id/title required;
    `work_id` is accepted as a deprecated name for `item_id`). A CSV file, or a `.json` file
    holding a list of objects with those same keys. A bad row is skipped and reported, not
    fatal to the whole import."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    df = _read_import_file(file)

    errors = []
    for i, row in df.iterrows():
        try:
            item_id = _cell_id(row, "item_id", "work_id")
            if item_id is None:
                raise ValueError("item_id is required")
            title = _cell_str(row, "title")
            if not title:
                raise ValueError("title is required")
            price = _clean_cell(row, "price")
            upsert_item(client_id, data_product_type, item_id, ItemUpsert(
                title=title, description=_cell_str(row, "description"),
                genre_1=_cell_str(row, "genre_1"), author=_cell_str(row, "author"),
                year=_cell_int(row, "year"), url=_cell_str(row, "url"),
                price=float(price) if price is not None else None,
            ))
        except Exception as error:
            errors.append({"row": i + df.attrs["first_row"], "message": _row_error_message(error)})

    return _import_summary(len(df), errors)


@app.post(
    "/clients/me/import/users", tags=["selfServiceClient"], response_model=ImportSummary,
    summary="Import users from a CSV or JSON file",
    responses=_errors(401, 422),
)
async def import_my_users(
    data_product_type: ProductType, file: UploadFile = File(...),
    supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None,
):
    """Bulk equivalent of PUT /users/{user_id} - columns:
    user_id,user_gender,user_age,user_zip,user_firstname,user_lastname (only user_id
    required - user profiles are optional enrichment, events work with bare user_ids
    alone)."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    df = _read_import_file(file)

    errors = []
    for i, row in df.iterrows():
        try:
            user_id = _cell_id(row, "user_id")
            if user_id is None:
                raise ValueError("user_id is required")
            upsert_user_profile(client_id, data_product_type, user_id, UserUpsert(
                user_gender=_cell_str(row, "user_gender"), user_age=_cell_int(row, "user_age"),
                user_zip=_cell_int(row, "user_zip"), user_firstname=_cell_str(row, "user_firstname"),
                user_lastname=_cell_str(row, "user_lastname"),
            ))
        except Exception as error:
            errors.append({"row": i + df.attrs["first_row"], "message": _row_error_message(error)})

    return _import_summary(len(df), errors)


@app.post(
    "/clients/me/import/interactions", tags=["selfServiceClient"], response_model=ImportSummary,
    summary="Import events from a CSV or JSON file",
    responses=_errors(401, 422),
)
async def import_my_interactions(
    data_product_type: ProductType, event_type: EventTypeQuery, background_tasks: BackgroundTasks,
    file: UploadFile = File(...), supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None,
):
    """Bulk equivalent of POST /events/{event_type} - columns:
    user_id,session_id,item_id,quantity,occurred_at,event_id (only item_id and one of
    user_id/session_id required; `work_id` is accepted as a deprecated name for `item_id`;
    quantity defaults to 1). Goes through the same record_events path as single-event
    ingestion, so it auto-registers a new event_type, honors event_id de-duplication, and can
    trigger an auto-retrain."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    df = _read_import_file(file)

    errors = []
    events = []
    for i, row in df.iterrows():
        try:
            occurred_at = _clean_cell(row, "occurred_at")
            quantity = _cell_int(row, "quantity")
            events.append((event_type, Event(
                user_id=_cell_id(row, "user_id"), session_id=_cell_id(row, "session_id"),
                item_id=_cell_id(row, "item_id", "work_id"), event_id=_cell_id(row, "event_id"),
                quantity=quantity if quantity is not None else 1,
                occurred_at=pd.to_datetime(occurred_at).to_pydatetime() if occurred_at is not None else None,
            )))
        except Exception as error:
            errors.append({"row": i + df.attrs["first_row"], "message": _row_error_message(error)})

    outcome = record_events(client_id, data_product_type, events)
    _after_recorded(outcome, client_id, data_product_type, background_tasks)

    return _import_summary(len(df), errors)

@app.get("/admin/clients", tags=["admin"], response_model=List[ClientAdminView], summary="List all clients", responses=_errors(401, 403))
async def admin_list_clients(admin_user_id: str = Depends(get_current_admin_user_id)):
    """Operator-only: every client across the whole system, not scoped to the caller's
    own account - gated by app_metadata.is_admin, entirely separate from the
    self-service /clients/me* endpoints above."""
    return list_all_clients_with_usage()

@app.get("/admin/clients/{client_id}", tags=["admin"], response_model=ClientAdminView, summary="Get a client", responses=_errors(401, 403, 404))
async def admin_get_client(client_id: int, admin_user_id: str = Depends(get_current_admin_user_id)):
    """Single-client detail (for the admin panel's side drawer) - same shape as one row
    of GET /admin/clients, without re-fetching the whole list."""
    row = get_client_admin_row(client_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Client not found")
    return row

@app.patch("/admin/clients/{client_id}", tags=["admin"], response_model=ClientAdminView, summary="Rename a client or change its plan", responses=_errors(401, 403, 404, 422))
async def admin_update_client(client_id: int, payload: ClientRename, admin_user_id: str = Depends(get_current_admin_user_id)):
    """Renames the client and/or changes its plan - contact_email is intentionally not
    editable here, since it's re-synced from the linked Supabase account's JWT on every
    login (see get_or_create_my_client) and a manual edit would just get silently
    overwritten."""
    if payload.plan is not None and payload.plan not in VALID_PLANS:
        raise HTTPException(status_code=422, detail=f"Unknown plan '{payload.plan}' - must be one of {sorted(VALID_PLANS)}")
    if get_client_admin_row(client_id) is None:
        raise HTTPException(status_code=404, detail="Client not found")
    if payload.name is not None:
        rename_client(client_id, payload.name)
    if payload.plan is not None:
        set_client_plan(client_id, payload.plan)
    return get_client_admin_row(client_id)

@app.get("/admin/clients/{client_id}/usage", tags=["admin"], response_model=List[DailyUsage], summary="Client daily usage", responses=_errors(401, 403))
async def admin_client_usage(client_id: int, days: int = 30, admin_user_id: str = Depends(get_current_admin_user_id)):
    """Requests per day for one client over the last `days` days (default 30)."""
    return get_client_usage_by_day(client_id, days)

@app.get("/admin/clients/{client_id}/models", tags=["admin"], response_model=List[ModelStatus], summary="Client models", responses=_errors(401, 403, 404))
async def admin_client_models(client_id: int, admin_user_id: str = Depends(get_current_admin_user_id)):
    """One entry per catalog (product_type) this client has pushed products for - the
    active model's training date and whether it came from a manual call or an automatic
    retrain, plus today's quota usage. Reuses build_model_status (see the self-service
    /clients/me/models/status route for the customer-facing equivalent)."""
    if get_client_admin_row(client_id) is None:
        raise HTTPException(status_code=404, detail="Client not found")
    return [build_model_status(client_id, product_type) for product_type in list_product_types_for_client(client_id)]

@app.get("/admin/clients/{client_id}/models/{data_product_type}/overview", tags=["admin"], response_model=ModelOverview, summary="A client's model in depth", responses=_errors(401, 403, 404))
async def admin_client_model_overview(
    client_id: int, data_product_type: str,
    days: int = Query(7, ge=1, le=90, description="How many days of production traffic to count."),
    admin_user_id: str = Depends(get_current_admin_user_id),
):
    """Same as the client's GET /models/overview, for the back office: every trained version
    (live, kept, or turned down with its precision@10 and the data it learned from) and what
    each engine did in production over the last `days`."""
    if get_client_admin_row(client_id) is None:
        raise HTTPException(status_code=404, detail="Client not found")
    since = utcnow() - timedelta(days=days)
    return {
        "data_product_type": data_product_type,
        "active_version": get_active_model_version(client_id, data_product_type),
        "versions": list_model_versions(client_id, data_product_type),
        "precision_k": 10,
        "window_days": days,
        "performance": recommendation_performance_by_strategy(client_id, data_product_type, since),
    }

@app.post("/admin/clients/{client_id}/models/{data_product_type}/train", tags=["admin"], response_model=GenerateModelJobStatus, summary="Retrain a client's model", responses=_errors(401, 403, 404, 409))
async def admin_train_client_model(
    client_id: int, data_product_type: str, background_tasks: BackgroundTasks,
    admin_user_id: str = Depends(get_current_admin_user_id),
):
    """Starts a training run for this client's catalog from the back office - whatever its plan,
    never counted in its own daily quotas (recorded as triggered_by "admin"), and even before
    its first automatic model. Promoted only if it scores at least as well as the live version
    on the same data, like every other run. Poll GET /admin/clients/{client_id}/models/jobs/{job_id}."""
    if get_client_admin_row(client_id) is None:
        raise HTTPException(status_code=404, detail="Client not found")
    if data_product_type not in list_product_types_for_client(client_id):
        raise HTTPException(status_code=404, detail=f"No catalog '{data_product_type}' for this client")
    if count_interactions_since(client_id, data_product_type, None) == 0:
        raise HTTPException(status_code=409, detail="Nothing to learn from yet: no interaction from an identified visitor in this catalog.")
    key = (client_id, data_product_type)
    if not _trainings.claim(key):  # no automatic run on top of this one
        raise HTTPException(status_code=409, detail="A training run is already in progress for this catalog.")
    job_id = str(uuid.uuid4())
    GENERATE_MODEL_JOBS[job_id] = {
        "job_id": job_id, "client_id": client_id, "status": "queued", "data_product_type": data_product_type,
        "detail": "Started from the back office", "version_id": None, "precision_at_k": None, "promoted": None,
    }

    def run(job_id=job_id):
        try:
            run_generate_model_job(job_id, client_id, data_product_type, ADMIN)
        finally:
            _trainings.release(key)

    background_tasks.add_task(run)
    return GENERATE_MODEL_JOBS[job_id]

@app.get("/admin/clients/{client_id}/models/jobs/{job_id}", tags=["admin"], response_model=GenerateModelJobStatus, summary="A back-office training run's status", responses=_errors(401, 403, 404))
async def admin_training_job(client_id: int, job_id: str, admin_user_id: str = Depends(get_current_admin_user_id)):
    """queued, running, completed (with the precision@10 and whether it went live) or failed."""
    return get_job_or_404_for_client(job_id, client_id)

@app.get("/admin/overview", tags=["admin"], response_model=AdminOverview, summary="Platform overview", responses=_errors(401, 403))
async def admin_overview(admin_user_id: str = Depends(get_current_admin_user_id)):
    """The back-office home: accounts and workspaces, API traffic (30 days, by day), catalogs and
    volumes, events and recommendations served, plans, integrations seen (SDK, CMS, tools),
    connectors, most active and latest workspaces, latest Pro requests."""
    return admin_queries.platform_overview()

@app.get("/admin/clients/{client_id}/insights", tags=["admin"], response_model=AdminClientInsights, summary="Everything about one client", responses=_errors(401, 403, 404))
async def admin_client_insights(client_id: int, admin_user_id: str = Depends(get_current_admin_user_id)):
    """One workspace in depth: its catalogs (items, users, events, model), events by type and
    recommendations served over 30 days, connectors and their last sync, placements, the SDK /
    CMS / tools it calls the API with, developer keys, Pro requests and the owner's other workspaces."""
    insights = admin_queries.client_insights(client_id)
    if insights is None:
        raise HTTPException(status_code=404, detail="Client not found")
    return insights

@app.get("/admin/integrations", tags=["admin"], response_model=List[AdminIntegrationRow], summary="Integrations seen", responses=_errors(401, 403))
async def admin_integrations(admin_user_id: str = Depends(get_current_admin_user_id)):
    """Every (workspace, SDK / CMS plugin / tool) pair that has called the API with a key, from its
    User-Agent or X-Likyly-Client header - version, platform (WordPress 6.6, nextjs...), first and
    last seen."""
    return admin_queries.list_integrations()

# --- The audit of www.likyly.com/audit, in the back-office (site_audits.py, audit_pdf.py, audit_followup.py).
# Off the public schema like the audit itself.

@app.get("/admin/audits", tags=["admin"], include_in_schema=False)
async def admin_audits(
    search: Optional[str] = Query(None, max_length=200), with_email: bool = False, hide_admin: bool = False,
    limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
    admin_user_id: str = Depends(get_current_admin_user_id),
):
    """Every audit run, newest first: the address, the score, the email left for the full report,
    who ran it when signed in, the follow-up's outcome - and the counts for the page's header."""
    rows, total = await run_in_threadpool(audit_db.list_site_audits, search, with_email, hide_admin, limit, offset)
    stats = await run_in_threadpool(audit_db.site_audit_stats, utcnow() - timedelta(days=30))
    return {"items": [site_audits.admin_row(row) for row in rows], "total": total, "stats": stats,
            "followup_after_hours": int(audit_followup.FOLLOWUP_AFTER.total_seconds() // 3600)}


@app.get("/admin/audits/leads.csv", tags=["admin"], include_in_schema=False)
async def admin_audit_leads(admin_user_id: str = Depends(get_current_admin_user_id)):
    """One line per address that asked for a full report (audits run by an admin left out)."""
    import csv
    import io
    leads = await run_in_threadpool(audit_db.site_audit_leads)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["email", "sites", "audits", "last_score", "last_url", "last_at", "language", "followup", "followup_at"])
    for lead in leads:
        writer.writerow([lead["email"], " ".join(lead["hosts"]), lead["audits"], "" if lead["last_score"] is None else lead["last_score"],
                         lead["last_url"], lead["last_at"].isoformat() if lead["last_at"] else "", lead["language"],
                         lead["followup_status"] or "", lead["followup_at"].isoformat() if lead["followup_at"] else ""])
    log_event("admin_audit_leads_exported", admin_user_id=admin_user_id, leads=len(leads))
    return Response(content="\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="likyly-audit-leads-{date.today():%Y-%m-%d}.csv"'})


@app.post("/admin/audits/followups/run", tags=["admin"], include_in_schema=False)
async def admin_audit_followups_run(admin_user_id: str = Depends(get_current_admin_user_id)):
    """Sends the follow-ups that are due now, without waiting for the hourly check: counts by outcome."""
    counts = await run_in_threadpool(audit_followup.run_due)
    log_event("admin_audit_followups_run", admin_user_id=admin_user_id, **{k: v for k, v in counts.items()})
    return {"counts": counts}


def _admin_audit_or_404(token: str) -> dict:
    row = audit_db.get_site_audit(token[:64])
    if row is None:
        raise HTTPException(status_code=404, detail="Audit not found")
    return row


@app.get("/admin/audits/{token}", tags=["admin"], include_in_schema=False)
async def admin_audit(token: str, admin_user_id: str = Depends(get_current_admin_user_id)):
    """The full report of one audit - with or without an email, however old."""
    row = await run_in_threadpool(_admin_audit_or_404, token)
    return site_audits.admin_report(row)


@app.get("/admin/audits/{token}/pdf", tags=["admin"], include_in_schema=False)
async def admin_audit_pdf(token: str, admin_user_id: str = Depends(get_current_admin_user_id)):
    """The report as a PDF: logo, "Confidentiel" on every page, in the language it was made in."""
    row = await run_in_threadpool(_admin_audit_or_404, token)
    pdf = await run_in_threadpool(audit_pdf.build_pdf, row)
    log_event("admin_audit_pdf", admin_user_id=admin_user_id, host=row.get("host"))
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{audit_pdf.pdf_filename(row)}"', "Cache-Control": "no-store"})


@app.get("/admin/upgrade-requests", tags=["admin"], response_model=List[AdminUpgradeRequest], summary="Pro plan requests", responses=_errors(401, 403))
async def admin_upgrade_requests(admin_user_id: str = Depends(get_current_admin_user_id)):
    """Every request for the Pro plan, newest first, with the form's answers and whether the team
    email went out."""
    return admin_queries.list_upgrade_requests()

@app.get("/admin/retention", tags=["admin"], response_model=RetentionStatus, summary="Data retention: rule, purges, what is due", responses=_errors(401, 403))
async def admin_retention(admin_user_id: str = Depends(get_current_admin_user_id)):
    """Visitor data (events, recommendation traces, signed-in customers nothing recent refers to)
    is deleted after 13 months by a daily purge over every workspace. The rule, whether the daily
    purge is on and when it runs next, what a purge would delete right now, and the latest runs."""
    return await run_in_threadpool(retention.status)

@app.post("/admin/retention/run", tags=["admin"], response_model=RetentionRun, status_code=202, summary="Run the retention purge now", responses=_errors(401, 403, 409))
async def admin_retention_run(background_tasks: BackgroundTasks, admin_user_id: str = Depends(get_current_admin_user_id)):
    """Starts a purge right away, over every workspace - the same one the daily thread runs. Answers
    the run as 'running'; GET /admin/retention shows its result. 409 if a purge is under way."""
    try:
        run = await run_in_threadpool(retention.start_run, retention.MANUAL, admin_user_id)
    except retention.PurgeAlreadyRunning:
        raise HTTPException(status_code=409, detail="A purge is already running")
    log_event("retention_purge_started", admin_user_id=admin_user_id, run_id=run["id"])
    background_tasks.add_task(retention.execute_run, run["id"])
    return run

@app.get("/admin/users", tags=["admin"], response_model=List[AdminUser], summary="Accounts", responses=_errors(401, 403, 503))
async def admin_users(admin_user_id: str = Depends(get_current_admin_user_id)):
    """Every sign-in account (Supabase Auth), newest first: sign-in methods, confirmed e-mail,
    two-step verification, admin flag, last sign-in - and the workspaces it owns."""
    headers = _supabase_admin_headers()
    if headers is None:
        raise HTTPException(status_code=503, detail="Accounts are not available here (SUPABASE_SECRET_KEY not set)")
    users: list[dict] = []
    try:
        for page in range(1, 51):  # 50 x 1000 accounts: far beyond today's needs, never an endless loop
            response = httpx.get(
                f"{SUPABASE_URL}/auth/v1/admin/users", params={"page": page, "per_page": 1000}, headers=headers, timeout=15,
            )
            response.raise_for_status()
            batch = response.json().get("users") or []
            users.extend(batch)
            if len(batch) < 1000:
                break
    except httpx.HTTPError as error:
        sentry_sdk.capture_exception(error)
        raise HTTPException(status_code=503, detail="Could not list the accounts - try again in a moment")
    owned = admin_queries.workspaces_by_owner()
    out = []
    for u in users:
        app_meta = u.get("app_metadata") or {}
        providers = app_meta.get("providers") or ([app_meta["provider"]] if app_meta.get("provider") else [])
        locale = (u.get("user_metadata") or {}).get("locale")
        out.append({
            "id": u["id"], "email": u.get("email"), "created_at": u.get("created_at"),
            "last_sign_in_at": u.get("last_sign_in_at"), "email_confirmed": bool(u.get("email_confirmed_at")),
            "providers": providers, "is_admin": bool(app_meta.get("is_admin")),
            "mfa_enabled": any(f.get("status") == "verified" for f in (u.get("factors") or [])),
            "locale": locale if isinstance(locale, str) else None,
            "workspaces": owned.get(u["id"], []),
        })
    out.sort(key=lambda row: row["created_at"] or "", reverse=True)
    return out

@app.post("/admin/clients/{client_id}/disable", tags=["admin"], response_model=Message, summary="Disable a client", responses=_errors(401, 403, 404))
async def admin_disable_client(client_id: int, admin_user_id: str = Depends(get_current_admin_user_id)):
    """Suspends a client: both its keys stop authenticating immediately (see
    get_client_and_scope_by_api_key's is_active check), without touching their data -
    reversible via /admin/clients/{client_id}/enable."""
    if not set_client_active(client_id, False):
        raise HTTPException(status_code=404, detail="Client not found")
    return {"message": "Client disabled"}

@app.post("/admin/clients/{client_id}/enable", tags=["admin"], response_model=Message, summary="Enable a client", responses=_errors(401, 403, 404))
async def admin_enable_client(client_id: int, admin_user_id: str = Depends(get_current_admin_user_id)):
    """Re-enables a suspended client: both its keys authenticate again."""
    if not set_client_active(client_id, True):
        raise HTTPException(status_code=404, detail="Client not found")
    return {"message": "Client enabled"}

@app.post("/admin/clients/{client_id}/revoke-secret-key", tags=["admin"], response_model=Message, summary="Revoke a client's secret key", responses=_errors(401, 403))
async def admin_revoke_secret_key(client_id: int, admin_user_id: str = Depends(get_current_admin_user_id)):
    """Kills the client's secret key immediately, with no replacement - use this for
    incident response (e.g. a leaked key), when the point is to cut access off right now
    and let the client self-serve a new one whenever they're ready. If the goal is
    instead to hand the client a working key over a support channel, use
    regenerate-secret-key below."""
    revoke_secret_key(client_id)
    return {"message": "Secret key revoked - the client must generate a new one from their account page"}

@app.post("/admin/clients/{client_id}/revoke-public-key", tags=["admin"], response_model=Message, summary="Revoke a client's public key", responses=_errors(401, 403))
async def admin_revoke_public_key(client_id: int, admin_user_id: str = Depends(get_current_admin_user_id)):
    """Kills the client's public key immediately, with no replacement - the client must generate a new one from their account page."""
    revoke_public_key(client_id)
    return {"message": "Public key revoked - the client must generate a new one from their account page"}

@app.post("/admin/clients/{client_id}/regenerate-secret-key", tags=["admin"], response_model=ClientSelf, summary="Regenerate a client's secret key", responses=_errors(401, 403, 404))
async def admin_regenerate_secret_key(client_id: int, admin_user_id: str = Depends(get_current_admin_user_id)):
    """Unlike revoke, this issues a replacement immediately and returns the raw value to
    the admin - a support workflow (a customer lost their key and needs it communicated
    back to them), not incident response. Prefer revoke for a leaked/compromised key."""
    if get_client_admin_row(client_id) is None:
        raise HTTPException(status_code=404, detail="Client not found")
    raw_key = regenerate_secret_key(client_id)
    row = get_client_admin_row(client_id)
    return {
        "client_id": client_id, "name": row["name"], "secret_key": raw_key,
        "has_public_key": row["has_public_key"],
        "secret_key_rotated_at": row["secret_key_rotated_at"],
        "public_key_rotated_at": row["public_key_rotated_at"],
    }

@app.post("/admin/clients/{client_id}/regenerate-public-key", tags=["admin"], response_model=ClientSelf, summary="Regenerate a client's public key", responses=_errors(401, 403, 404))
async def admin_regenerate_public_key(client_id: int, admin_user_id: str = Depends(get_current_admin_user_id)):
    """Same as regenerate-secret-key, for the restricted public key."""
    if get_client_admin_row(client_id) is None:
        raise HTTPException(status_code=404, detail="Client not found")
    raw_key = regenerate_public_key(client_id)
    row = get_client_admin_row(client_id)
    return {
        "client_id": client_id, "name": row["name"], "public_key": raw_key,
        "has_public_key": True,
        "secret_key_rotated_at": row["secret_key_rotated_at"],
        "public_key_rotated_at": row["public_key_rotated_at"],
    }

@app.delete("/admin/clients/{client_id}", tags=["admin"], response_model=Message, summary="Delete a client permanently", responses=_errors(401, 403, 404))
async def admin_delete_client(client_id: int, admin_user_id: str = Depends(get_current_admin_user_id)):
    """Permanently deletes a client and everything scoped to it - catalog, users,
    interactions, model version history, usage counters. There is no undo; the admin UI
    is expected to make this hard to trigger by accident (type-to-confirm), not this
    endpoint. The built-in demo client is protected since deleting it would break the
    public sales demo."""
    if client_id == DEMO_CLIENT_ID:
        raise HTTPException(status_code=400, detail="Cannot delete the built-in demo client")
    if not delete_client(client_id):
        raise HTTPException(status_code=404, detail="Client not found")
    return {"message": "Client permanently deleted"}

# ---------------------------------------------------------------------------
# Items
# ---------------------------------------------------------------------------

ItemIdPath = Annotated[str, Path(
    min_length=1, max_length=255,
    description=(
        "Your own item id - any string, e.g. `SKU-NIKE-001` or `gid://shopify/Product/123456` "
        "(URL-encode reserved characters). A legacy integer id is just its decimal string."
    ),
    examples=["SKU-NIKE-001"],
)]
UserIdPath = Annotated[str, Path(
    min_length=1, max_length=255,
    description="Your own user id - any string, e.g. `user_123` or a UUID. A legacy integer id is just its decimal string.",
    examples=["user_123"],
)]


@app.get(
    "/items", tags=["items"], response_model=List[Item], summary="List items",
    responses=_errors(401, 403, 422),
)
def items_list(
    response: Response, data_product_type: Catalog,
    limit: int = Query(100, ge=1, le=1000, description="Page size."),
    offset: int = Query(0, ge=0, description="Rows to skip."),
    search: Optional[str] = Query(None, max_length=200, description="Only the items whose title or description contains this text (case-insensitive)."),
    client_id: int = Depends(get_client_id_catalog_read),
):
    """One page of the catalog, ordered by creation, or the items matching `search`. The total
    number of items in this catalog is in the `X-Total-Count` response header. The secret key,
    a developer key with `catalog:read` or `sources:read`, or an assistant's OAuth token - never
    the public key: it lives in web pages, and must not be able to export your whole catalog
    (recommendations already return the few items they recommend)."""
    response.headers["X-Total-Count"] = str(count_products_in_catalog(client_id, data_product_type))
    return fetch_items(client_id, data_product_type, limit=limit, offset=offset, search=search or None)


@app.get(
    "/items/{item_id:path}", tags=["items"], response_model=Item, summary="Get an item",
    responses=_errors(401, 403, 404, 422),
)
def items_get(item_id: ItemIdPath, data_product_type: Catalog, client_id: int = Depends(get_current_client_id)):
    """One item by your own id. Secret key only."""
    items = fetch_items(client_id, data_product_type, item_id=item_id)
    if not items:
        raise HTTPException(status_code=404, detail=f"No item '{item_id}' in data_product_type={data_product_type}")
    return items[0]


@app.put(
    "/items/{item_id:path}", tags=["items"], response_model=Item, summary="Create or replace an item",
    responses={201: {"model": Item, "description": "The item did not exist and was created."}, **_errors(401, 403, 422)},
)
def items_upsert(
    item_id: ItemIdPath, payload: ItemUpsert, data_product_type: Catalog, response: Response,
    client_id: int = Depends(get_current_client_id),
):
    """Idempotent upsert: the body is the whole item, sent as often as you like. `201` when
    the item was created, `200` when an existing one was replaced. Only `title` is required;
    `description` and `properties.category` feed content-based similarity. Secret key only.
    Only brand-new items count against the plan's product limit (Basic 50, Pro 2,000, Pro Max 10,000, all catalogs together)."""
    try:
        created = upsert_item(client_id, data_product_type, item_id, payload)
    except PlanLimitError as error:
        raise HTTPException(status_code=403, detail=str(error))
    if created:
        response.status_code = 201
    return fetch_items(client_id, data_product_type, item_id=item_id)[0]


@app.delete(
    "/items/{item_id:path}", tags=["items"], response_model=Message, summary="Delete an item",
    responses=_errors(401, 403, 404, 422),
)
def items_delete(item_id: ItemIdPath, data_product_type: Catalog, client_id: int = Depends(get_current_client_id)):
    """Removes the item from the catalog, so it is no longer recommended. Events already
    recorded for it are kept (they remain valid signal for other items' recommendations).
    Secret key only."""
    if delete_items(client_id, data_product_type, [item_id]):
        raise HTTPException(status_code=404, detail=f"No item '{item_id}' in data_product_type={data_product_type}")
    return {"message": f"Item '{item_id}' deleted from data_product_type={data_product_type}"}


@app.post(
    "/items/import", tags=["items"], response_model=BatchResult, summary="Upsert many items",
    responses=_errors(401, 403, 422),
)
def items_import(payload: ItemImportRequest, data_product_type: Catalog, client_id: int = Depends(get_current_client_id)):
    """Batch upsert of up to 1000 items in one call - each entry behaves exactly like
    `PUT /items/{item_id}`. An entry that fails (e.g. past the plan's product limit) is reported in
    `errors` without failing the others. For a spreadsheet, the account page has a CSV
    import. Secret key only."""
    outcome = upsert_items_batch(client_id, data_product_type, payload.items)
    log_event("items_import", client_id=client_id, product_type=data_product_type, received=outcome.received, succeeded=outcome.succeeded)
    return {"received": outcome.received, "succeeded": outcome.succeeded, "failed": len(outcome.errors), "errors": outcome.errors}


@app.post(
    "/items/delete", tags=["items"], response_model=BatchResult, summary="Delete many items",
    responses=_errors(401, 403, 422),
)
def items_delete_many(payload: ItemDeleteRequest, data_product_type: Catalog, client_id: int = Depends(get_current_client_id)):
    """Batch delete of up to 1000 items. Ids that don't exist are reported in `errors`; the
    rest are deleted. Secret key only."""
    missing = set(delete_items(client_id, data_product_type, payload.item_ids))
    errors = [
        {"index": i, "id": item_id, "message": "No such item"}
        for i, item_id in enumerate(payload.item_ids) if item_id in missing
    ]
    return {
        "received": len(payload.item_ids), "succeeded": len(payload.item_ids) - len(errors),
        "failed": len(errors), "errors": errors,
    }


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

@app.get(
    "/users", tags=["users"], response_model=List[User], summary="List users",
    responses=_errors(401, 403, 404, 422),
)
def users_list(
    response: Response, data_product_type: Catalog,
    user_id: Optional[str] = Query(None, deprecated=True, description="Deprecated: use GET /users/{user_id}."),
    count: Optional[int] = Query(None, deprecated=True, description="Deprecated alias of `limit`."),
    limit: Optional[int] = Query(None, ge=1, le=1000, description="Page size. Omit to get every user (historical behavior)."),
    offset: int = Query(0, ge=0),
    client_id: int = Depends(get_current_client_id),
):
    """User profiles for this catalog. The total is in the `X-Total-Count` response header.
    Secret key only. Each user has free-form `properties`; the historical `user_gender` /
    `user_age` / ... fields are still returned for accounts that used them (deprecated)."""
    users = fetch_users(client_id, data_product_type, user_id=user_id, limit=limit if limit is not None else count, offset=offset)
    if user_id is not None and not users:
        raise HTTPException(status_code=404, detail=f"This user ID {user_id} does not exist")
    response.headers["X-Total-Count"] = str(count_users_in_catalog(client_id, data_product_type))
    return users


@app.get(
    "/users/{user_id:path}", tags=["users"], response_model=User, summary="Get a user",
    responses=_errors(401, 403, 404, 422),
)
def users_get(user_id: UserIdPath, data_product_type: Catalog, client_id: int = Depends(get_current_client_id)):
    """One user profile by your own id. Secret key only."""
    users = fetch_users(client_id, data_product_type, user_id=user_id)
    if not users:
        raise HTTPException(status_code=404, detail=f"No user '{user_id}' in data_product_type={data_product_type}")
    return users[0]


@app.put(
    "/users/{user_id:path}", tags=["users"], response_model=User, summary="Create or replace a user",
    responses={201: {"model": User, "description": "The user did not exist and was created."}, **_errors(401, 403, 422)},
)
def users_upsert(
    user_id: UserIdPath, payload: UserUpsert, data_product_type: Catalog, response: Response,
    client_id: int = Depends(get_current_client_id),
):
    """Idempotent upsert of a user profile: `properties` is whatever describes your users
    (country, segment, age, ...) - free-form JSON. `201` when created, `200` when replaced.
    Creating a profile is optional: events referencing an unknown `user_id` work anyway.
    Secret key only."""
    created = upsert_user_profile(client_id, data_product_type, user_id, payload)
    if created:
        response.status_code = 201
    return fetch_users(client_id, data_product_type, user_id=user_id)[0]


@app.delete(
    "/users/{user_id:path}", tags=["users"], response_model=Message, summary="Delete a user",
    responses=_errors(401, 403, 404, 422),
)
def users_delete(user_id: UserIdPath, data_product_type: Catalog, client_id: int = Depends(get_current_client_id)):
    """Erases the user: their profile **and every event recorded for them** (right to
    erasure). The next model training no longer sees them. Secret key only."""
    if not delete_user(client_id, data_product_type, user_id):
        raise HTTPException(status_code=404, detail=f"No user '{user_id}' in data_product_type={data_product_type}")
    return {"message": f"User '{user_id}' deleted from data_product_type={data_product_type}"}


@app.post(
    "/catalog/erase", tags=["users"], response_model=CatalogErased, summary="Erase a catalog's data",
    responses=_errors(401, 403, 422),
)
def catalog_erase(payload: CatalogEraseRequest, data_product_type: Catalog, client_id: int = Depends(get_current_client_id)):
    """Erases everything this catalog holds: items, user profiles, **every event** and every
    served recommendation - for a shop that leaves for good (Shopify's `shop/redact`, a GDPR
    erasure of a whole store). Placements and data sources stay configured. `confirm` must
    repeat the catalog name. Irreversible. Secret key only."""
    if payload.confirm != data_product_type:
        raise HTTPException(status_code=422, detail=f"confirm must be the catalog name ('{data_product_type}')")
    counts = erase_catalog_data(client_id, data_product_type)
    placement_service.purge_cache(client_id)
    return {"catalog": data_product_type, **counts}


@app.post(
    "/users/import", tags=["users"], response_model=BatchResult, summary="Upsert many users",
    responses=_errors(401, 403, 422),
)
def users_import(payload: UserImportRequest, data_product_type: Catalog, client_id: int = Depends(get_current_client_id)):
    """Batch upsert of up to 1000 user profiles - each entry behaves like
    `PUT /users/{user_id}`. Secret key only."""
    outcome = upsert_users_batch(client_id, data_product_type, payload.users)
    log_event("users_import", client_id=client_id, product_type=data_product_type, received=outcome.received, succeeded=outcome.succeeded)
    return {"received": outcome.received, "succeeded": outcome.succeeded, "failed": len(outcome.errors), "errors": outcome.errors}


# ---------------------------------------------------------------------------
# Integrations: the Shopify shop tied to a workspace
# ---------------------------------------------------------------------------

SHOPIFY_APP_SECRET_ENV = "LIKYLY_SHOPIFY_APP_SECRET"


def require_shopify_app(x_likyly_app_secret: Optional[str] = Header(None, alias="X-Likyly-App-Secret", description="The LIKYLY app for Shopify's own secret: only its server can tie a shop.")) -> None:
    """Only the LIKYLY app for Shopify ties a shop: Shopify authenticated the shop to it, and it
    proves who it is with a secret shared with LIKYLY (LIKYLY_SHOPIFY_APP_SECRET), never sent to
    a browser. A merchant's own key is not enough - anyone could claim any shop with it."""
    expected = os.environ.get(SHOPIFY_APP_SECRET_ENV, "")
    if not expected:
        raise HTTPException(status_code=503, detail="Shopify linking is not configured on this server")
    if not x_likyly_app_secret or not hmac.compare_digest(x_likyly_app_secret.encode(), expected.encode()):
        raise HTTPException(status_code=403, detail="Only the LIKYLY app for Shopify can tie a shop")


@app.put(
    "/integrations/shopify", tags=["integrations"], response_model=ShopifyLink, summary="Tie a Shopify shop to this workspace",
    responses=_errors(401, 403, 422, 503),
)
def shopify_link_put(payload: ShopifyLinkRequest, client_id: int = Depends(get_current_client_id), _: None = Depends(require_shopify_app)):
    """Called by the LIKYLY app for Shopify when a shop connects: the shop is tied to this
    workspace (a shop tied to another workspace moves here, this workspace's previous shop is
    let go). Secret key, plus the app's own secret in `X-Likyly-App-Secret`."""
    link = link_platform_shop(client_id, "shopify", payload.shop)
    log_event("shopify_link", client_id=client_id, shop=payload.shop)
    return link


@app.post(
    "/clients/me/integrations/shopify/connect", tags=["selfServiceClient"], response_model=ShopifyConnectApproved,
    summary="Approve tying a Shopify shop to my workspace", responses=_errors(401, 404, 409, 422),
)
async def shopify_connect_approve(payload: ShopifyConnectRequest, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """The merchant, signed in on likyly.com, approves the connection the LIKYLY app for Shopify
    started (its link carries the shop and a one-time `state`). The app then finishes it on its
    own (POST /integrations/shopify/claim): no key to copy."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    try:
        approve_platform_connect(client_id, "shopify", payload.shop, payload.state)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))
    log_event("shopify_connect_approved", client_id=client_id, shop=payload.shop)
    me = get_client_self_by_id(client_id) or {}
    return {"shop": payload.shop, "workspace": me.get("display_name") or me.get("name")}


@app.post(
    "/integrations/shopify/claim", tags=["integrations"], response_model=ShopifyConnectClaim,
    summary="Finish a one-click Shopify connection", responses=_errors(403, 409, 422, 503),
)
def shopify_connect_claim(payload: ShopifyConnectRequest, _: None = Depends(require_shopify_app)):
    """Called by the LIKYLY app for Shopify only (its own secret in `X-Likyly-App-Secret`, no API
    key): `pending` until the merchant approved on likyly.com, then, once, the shop is tied to the
    workspace and the app gets a public key and a secret key made for this shop."""
    try:
        result = claim_platform_connect("shopify", payload.shop, payload.state)
    except TooManyPublicKeysError as error:
        raise HTTPException(status_code=409, detail=str(error))
    if result is None:
        return {"status": "pending"}
    log_event("shopify_connect_claimed", client_id=result["client_id"], shop=payload.shop)
    return {"status": "connected", "public_key": result["public_key"], "secret_key": result["secret_key"], "workspace": result["workspace"]}


@app.get(
    "/integrations/shopify", tags=["integrations"], response_model=ShopifyLink, summary="Read the Shopify shop tied to this workspace",
    responses=_errors(401, 403, 404),
)
def shopify_link_get(client_id: int = Depends(get_current_client_id)):
    """The Shopify shop the LIKYLY app for Shopify tied to this workspace. `404` when none.
    Secret key only."""
    link = get_platform_link(client_id, "shopify")
    if link is None:
        raise HTTPException(status_code=404, detail="No Shopify shop is tied to this workspace")
    return link


@app.delete(
    "/integrations/shopify", tags=["integrations"], response_model=Message, summary="Untie the Shopify shop from this workspace",
    responses=_errors(401, 403),
)
def shopify_link_delete(client_id: int = Depends(get_current_client_id)):
    """Lets the shop go: the app calls it when the merchant disconnects or the shop is erased.
    Idempotent. Secret key only."""
    removed = unlink_platform_shop(client_id, "shopify")
    if removed:
        log_event("shopify_unlink", client_id=client_id)
    return {"message": "Shopify shop untied" if removed else "No Shopify shop was tied"}


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

def _signed_event(caller: Caller, event: Event) -> Event:
    """A public-key event naming a user it can't prove keeps its session only (user_tokens.py)."""
    if not event.user_id:
        return event
    if user_tokens.resolve(caller.client_id, caller.scope, event.user_id, event.user_token, "events") is not None:
        return event
    if not event.session_id:
        raise HTTPException(status_code=403, detail=USER_TOKEN_REQUIRED + " - or send the event with a session_id only")
    return event.model_copy(update={"user_id": None})


def _record(caller: Caller, request: Request, product_type: str, events: list):
    """record_events for an API-key route: the public key's events are "browser" ones, within the
    bounds ingestion sets for them (see _check_browser_events), the secret key's are "server"."""
    browser = caller.scope != "secret"
    if browser:
        events = [(event_type, _signed_event(caller, event)) for event_type, event in events]
    try:
        return record_events(
            caller.client_id, product_type, events,
            via=BROWSER if browser else SERVER, visitor=client_ip(request) if browser else None,
        )
    except BrowserEventError as error:
        raise HTTPException(status_code=422, detail=str(error))
    except BrowserRateLimitError as error:
        raise HTTPException(status_code=429, detail=str(error), headers={"Retry-After": "3600"})


def _record_one(caller: Caller, request: Request, product_type: str, event_type: str, payload: Event, background_tasks: BackgroundTasks, label: str) -> EventResult:
    """The one path behind /events/purchase, /events/view and /events/{event_type}: the
    specialized routes are only URL shortcuts for the generic one, never a second
    implementation."""
    outcome = _record(caller, request, product_type, [(event_type, payload)])
    _after_recorded(outcome, caller.client_id, product_type, background_tasks)
    duplicate = outcome.duplicates > 0
    return EventResult(
        message=f"{label} event already recorded (duplicate event_id ignored)" if duplicate else f"{label} event recorded",
        event_id=payload.event_id, duplicate=duplicate,
    )


@app.post(
    "/events/purchase", tags=["events"], response_model=EventResult, summary="Track a purchase",
    responses=_errors(401, 422),
)
def events_purchase(
    data_product_type: Catalog, payload: Event, background_tasks: BackgroundTasks, request: Request,
    caller: Caller = Depends(get_caller_public_ok),
):
    """Shortcut for `POST /events/{event_type}` with `event_type=purchase` - same body, same
    behavior. Put `price`, `currency`, `order_id`, `revenue` in `properties` and send an
    `event_id` (e.g. `evt_<order_id>_<item_id>`) so a retried request can't double-count the
    purchase. Accepts the public key."""
    return _record_one(caller, request, data_product_type, PURCHASE, payload, background_tasks, "Purchase")


@app.post(
    "/events/view", tags=["events"], response_model=EventResult, summary="Track a view",
    responses=_errors(401, 422),
)
def events_view(
    data_product_type: Catalog, payload: Event, background_tasks: BackgroundTasks, request: Request,
    caller: Caller = Depends(get_caller_public_ok),
):
    """Shortcut for `POST /events/{event_type}` with `event_type=view` - same body, same
    behavior. Works for an anonymous visitor: send `session_id` instead of `user_id`.
    Accepts the public key."""
    return _record_one(caller, request, data_product_type, VIEW, payload, background_tasks, "View")


@app.post(
    "/events/identify", tags=["events"], response_model=IdentifyResult, summary="Link an anonymous session to a user",
    responses=_errors(401, 422),
)
def events_identify(payload: IdentifyRequest, data_product_type: Catalog, caller: Caller = Depends(get_caller_public_ok)):
    """Call this right after login/signup, once you know `user_id`, for the `session_id` the
    visitor was anonymous under: every past interaction of that session not already
    attributed to a user is reassigned to `user_id`, so it counts as that user's history from
    then on (collaborative/session recommendations, `get_placement_health`'s counts, ...).
    Safe to call more than once - only unattributed rows are ever touched, so it never
    reassigns a session's history away from a user it's already linked to. Declared before
    the catch-all `/events/{event_type}` - a literal path segment (like `/events/batch`)
    must be registered ahead of it or it would swallow this route instead. Accepts the public
    key - the same trust level as tracking the events themselves."""
    client_id = caller.client_id
    _require_signed_user(caller, payload.user_id, payload.user_token, "identify")
    internal_user = resolve_internal_ids(client_id, data_product_type, KIND_USER, [payload.user_id], create=True)[payload.user_id]
    linked = link_session_to_user(client_id, data_product_type, payload.session_id, internal_user)
    log_event("events_identify", client_id=client_id, product_type=data_product_type, linked_interactions=linked)
    return {"linked_interactions": linked}


@app.post(
    "/events/batch", tags=["events"], response_model=EventBatchResult, summary="Track many events",
    responses=_errors(401, 422),
)
def events_batch(
    payload: EventBatch, data_product_type: Catalog, background_tasks: BackgroundTasks, request: Request,
    caller: Caller = Depends(get_caller_public_ok),
):
    """Up to 1000 events in one request, each with its own `event_type` - for server-side
    tracking, imports, or a browser SDK flushing a queue. All-or-nothing validation (a
    malformed event gives a `422` naming its position and nothing is recorded); events whose
    `event_id` was already recorded are skipped and counted in `duplicates`. Accepts the public key."""
    client_id = caller.client_id
    outcome = _record(caller, request, data_product_type, [(e.event_type, e) for e in payload.events])
    _after_recorded(outcome, client_id, data_product_type, background_tasks)
    log_event(
        "events_batch", client_id=client_id, product_type=data_product_type,
        received=len(payload.events), accepted=outcome.accepted, duplicates=outcome.duplicates,
    )
    return {"received": len(payload.events), "accepted": outcome.accepted, "duplicates": outcome.duplicates}


@app.post(
    "/events/{event_type}", tags=["events"], response_model=EventResult, summary="Track an event",
    responses=_errors(401, 422),
)
def events_track(
    event_type: EventTypePath, data_product_type: Catalog, payload: Event,
    background_tasks: BackgroundTasks, request: Request, caller: Caller = Depends(get_caller_public_ok),
):
    """Records one interaction of any type. Officially supported types: `impression`,
    `view`, `click`, `add_to_cart`, `remove_from_cart`, `purchase` - any other string (a
    reservation, a watch, ...) is auto-registered on first use with the default weight, and
    can be retuned from the dashboard afterwards. No endpoint per event type is needed.

    - Identified user, anonymous visitor, or both: at least one of `user_id` / `session_id`.
    - Send the `recommendation_id` of the recommendation that surfaced the item to attribute impressions, clicks and purchases to it.
    - `impression` and `remove_from_cart` are recorded but carry no training weight.
    - `event_id` makes the call idempotent: a replay records nothing and returns `duplicate: true`.

    Accepts the public key."""
    return _record_one(caller, request, data_product_type, event_type, payload, background_tasks, event_type)


def trigger_manual_training(client_id: int, product_type: str, background_tasks: BackgroundTasks) -> dict:
    """Shared by GET /generateModel (secret-key, for the customer's own backend) and
    POST /clients/me/generateModel (Supabase JWT, for the website) - identical quota
    check and job bookkeeping, only how client_id was resolved differs. The daily manual
    training count is a single account-wide counter regardless of which surface
    triggered it - otherwise a customer could double their daily allowance by using
    both surfaces.

    A manual run only RE-trains: the first model of a catalog comes from the automatic
    retrain, once AUTO_RETRAIN_INTERACTION_THRESHOLD identified interactions have arrived -
    so it is never fitted on a handful of events, and the dashboard (whose button is greyed
    out until then) and the API follow the same rule."""
    if not model_available(client_id, product_type):
        raise HTTPException(
            status_code=409,
            detail=(
                f"No model yet for '{product_type}': the first one is trained automatically once "
                f"{AUTO_RETRAIN_INTERACTION_THRESHOLD} interactions from identified visitors (events "
                "with a user_id) have arrived. Manual training is available after that, to retrain it."
            ),
        )
    plan = get_client_plan(client_id)
    manual_limit = get_plan_limits(plan)["manual_training_daily_limit"]
    if manual_limit is not None and count_trainings_today(client_id, product_type, MANUAL) >= manual_limit:
        raise HTTPException(
            status_code=429,
            detail=plan_limit_message(plan, f"{manual_limit} manual training run(s) per day") + " - or try again tomorrow.",
        )

    job_id = str(uuid.uuid4())

    GENERATE_MODEL_JOBS[job_id] = {
        "job_id": job_id,
        "client_id": client_id,
        "status": "queued",
        "data_product_type": product_type,
        "detail": None,
        "version_id": None,
        "precision_at_k": None,
        "promoted": None,
    }
    background_tasks.add_task(run_generate_model_job, job_id, client_id, product_type, MANUAL)

    return GENERATE_MODEL_JOBS[job_id]


def get_job_or_404_for_client(job_id: str, client_id: int) -> dict:
    """Ownership check: a job_id is an unguessable UUID, but nothing previously stopped
    an authenticated client from reading another client's job status if they somehow
    learned/observed one - GENERATE_MODEL_JOBS now records client_id at creation time
    (see trigger_manual_training/maybe_trigger_auto_retrain) specifically so this can be
    enforced here."""
    job = GENERATE_MODEL_JOBS.get(job_id)
    if not job or job.get("client_id") != client_id:
        raise HTTPException(status_code=404, detail=f"Unknown job_id {job_id}")
    return job


def auto_retrain_skip_reason(skip: dict, language: str) -> str:
    if language == "fr" and "limit" in skip:
        plan = skip.get("plan", PLAN_FREE)
        name = "Basique" if plan == PLAN_FREE else plan_display_name(plan)
        above = {PLAN_FREE: "Pro", PLAN_PRO: "Pro Max"}.get(plan)
        hint = f"Demandez le plan {above} pour l'augmenter : {UPGRADE_URL}" if above else f"Contactez-nous pour l'augmenter : {UPGRADE_URL}"
        return (f"Limite du plan {name} atteinte : {skip['limit']} réentraînement(s) automatique(s) par jour. {hint} - "
                f"{skip['waiting']} nouvelles interactions attendent : le modèle se mettra à jour au réentraînement "
                "automatique de demain.")
    return skip["reason"]


def build_model_status(client_id: int, product_type: str, language: str = "en") -> dict:
    """Shared by GET /models/status (secret-key, for the customer's own backend) and
    GET /clients/me/models/status (Supabase JWT, for the website) - same computation,
    two different ways of arriving at client_id. Everything a client dashboard needs to
    show "your model" in one call: the active version - including whether it came from a
    manual call or an automatic retrain, and its date - plus today's training quota
    usage, so a client at its plan's cap can see clearly why a training run was refused or an
    auto-retrain skipped, instead of just noticing nothing changed."""
    limits = get_plan_limits(get_client_plan(client_id))
    skip = _auto_retrain_skips.get((client_id, product_type))
    skip_today = skip is not None and skip["skipped_at"].date() == utcnow().date()
    active = get_active_model_version(client_id, product_type)
    latest = get_latest_model_version(client_id, product_type)

    return {
        "data_product_type": product_type,
        "active_version": active,
        "new_interactions_since_training": count_interactions_since(
            client_id, product_type, latest["trained_at"] if latest else None,
        ),
        "auto_retrain_threshold": AUTO_RETRAIN_INTERACTION_THRESHOLD,
        "manual_trainings_today": count_trainings_today(client_id, product_type, MANUAL),
        "manual_training_daily_limit": limits["manual_training_daily_limit"],
        "auto_retrains_today": count_trainings_today(client_id, product_type, AUTO),
        "auto_retrain_daily_limit": limits["auto_retrain_daily_limit"],
        "auto_retrain_skipped_today": skip_today,
        "auto_retrain_skip_reason": auto_retrain_skip_reason(skip, language) if skip is not None and skip_today else None,
    }


async def _resolve_my_client_id(supabase_user_id: str, x_workspace_id: Optional[int] = None) -> int:
    """Which of this account's (possibly several) workspaces a self-service call is about.
    No X-Workspace-Id: the primary (oldest) workspace - today's only one, unchanged default
    for every dashboard call that predates multi-workspace. A given id is validated against
    the account's own owned workspaces (never trusted blindly) - the Supabase JWT carries no
    workspace hint of its own, so this header is the only signal, and it's checked every time."""
    owned = list_clients_by_supabase_user_id(supabase_user_id)
    if not owned:
        raise HTTPException(status_code=404, detail="No client for this account yet - call /clients/me first")
    if x_workspace_id is None:
        return owned[0]["id"]
    if not any(c["id"] == x_workspace_id for c in owned):
        raise HTTPException(status_code=403, detail="That workspace does not belong to this account")
    return x_workspace_id


# The Supabase Admin API is the only way to delete an auth user - the account's own session
# can't. SUPABASE_SECRET_KEY (an sb_secret_... key, or the legacy service_role JWT) is also
# used to look up an account's second factors (_has_verified_mfa_factor).
def delete_supabase_auth_user(supabase_user_id: str) -> None:
    headers = _supabase_admin_headers()
    if headers is None:
        raise HTTPException(status_code=503, detail="Account deletion is not available right now - contact support@likyly.com")
    try:
        response = httpx.delete(f"{SUPABASE_URL}/auth/v1/admin/users/{supabase_user_id}", headers=headers, timeout=10)
    except httpx.HTTPError as error:
        sentry_sdk.capture_exception(error)
        raise HTTPException(status_code=502, detail="Could not delete the account - try again in a moment")
    # 404: already gone (a retry after a partial failure) - the data deletion can still proceed.
    if response.status_code >= 400 and response.status_code != 404:
        log_event("supabase_user_delete_failed", status=response.status_code)
        raise HTTPException(status_code=502, detail="Could not delete the account - try again in a moment")


@app.delete("/clients/me/account", tags=["selfServiceClient"], response_model=Message, summary="Delete my account permanently", responses=_errors(401, 403, 422))
async def delete_my_account(payload: AccountDeletion, background_tasks: BackgroundTasks, identity: tuple[str, Optional[str]] = Depends(get_current_supabase_identity)):
    """Deletes the signed-in account for good: the login itself, then every workspace it owns
    with everything scoped to them (catalogs, events, models, keys, connectors, placements).
    No undo. `confirmation` must repeat the account's e-mail address (case and surrounding
    spaces ignored) - `403` otherwise, nothing deleted. The login goes first: if Supabase
    refuses, nothing is lost and the call can be retried; once it's gone, the same session
    token still works until it expires, so a failed data deletion can be retried too."""
    supabase_user_id, email = identity
    expected = (email or "").strip().lower()
    if not expected or payload.confirmation.strip().lower() != expected:
        raise HTTPException(status_code=403, detail="The confirmation does not match this account's e-mail address")
    owned_ids = [c["id"] for c in list_clients_by_supabase_user_id(supabase_user_id)]
    if DEMO_CLIENT_ID in owned_ids:
        raise HTTPException(status_code=403, detail="This account owns the built-in demo workspace and cannot be deleted")

    delete_supabase_auth_user(supabase_user_id)
    for client_id in owned_ids:
        delete_client(client_id)
    log_event("account_deleted", workspaces=len(owned_ids))
    background_tasks.add_task(send_team_alert, deleted_account_message(email, owned_ids))
    return {"message": "Account permanently deleted"}


@app.get("/generateModel", tags=["models"], response_model=GenerateModelJobStatus, summary="Retrain the model (background job)", responses=_errors(401, 403, 409, 422))
async def generate_model(data_product_type: Catalog, background_tasks: BackgroundTasks, client_id: int = Depends(get_current_client_id)):
    """Starts a collaborative-model training run as a background job and returns its `job_id` immediately; poll `/generateModel/status/{job_id}`. Only retrains an existing model: `409` while the catalog has none - the first one is trained automatically once enough interactions from identified visitors have arrived. Subject to the plan's daily manual-training quota (`429` when exhausted). The new model is only promoted to production if its precision@k is at least the current one's. Secret key only."""
    return trigger_manual_training(client_id, data_product_type, background_tasks)

@app.get("/generateModel/status/{job_id}", tags=["models"], response_model=GenerateModelJobStatus, summary="Training job status", responses=_errors(401, 403, 404))
async def generate_model_status(job_id: str, client_id: int = Depends(get_current_client_id)):
    """Status (`queued`, `running`, `completed`, `failed`) of a training job started by this account. Secret key only."""
    return get_job_or_404_for_client(job_id, client_id)

@app.get("/models/versions", tags=["models"], response_model=List[ModelVersion], summary="Model version history", responses=_errors(401, 403, 422))
async def get_model_versions(data_product_type: Catalog, client_id: int = Depends(get_current_client_id)):
    """History of trained ALS models for this client/product type - hyperparameters,
    precision@k, and which one is currently active (served)."""
    return list_model_versions(client_id, data_product_type)

@app.get("/models/status", tags=["models"], response_model=ModelStatus, summary="Model status and daily quota", responses=_errors(401, 403, 422))
async def get_model_status(data_product_type: Catalog, client_id: int = Depends(get_current_client_id)):
    """The active model version (when it was trained and whether manually or automatically) plus today's training quota usage. Secret key only."""
    return build_model_status(client_id, data_product_type)

@app.get("/models/overview", tags=["models"], response_model=ModelOverview, summary="Model versions and production performance (read-only)", responses=_errors(401, 403, 422))
async def get_model_overview(
    data_product_type: ProductType, days: int = Query(7, ge=1, le=90, description="How many days of production traffic to count."),
    client_id: int = Depends(require_scope("placements:read")),
):
    """Read-only, for a coding agent: the trained versions of this catalog's collaborative
    model (which one is live, its date, precision@10, the data it learned from) and, per
    engine, what it served in production over the last `days` with the impressions, clicks,
    add-to-carts and purchases attributed to it. No personal data - counts only - so a
    developer key with placements:read is enough (the training and quota routes stay
    secret-key only)."""
    since = utcnow() - timedelta(days=days)
    return {
        "data_product_type": data_product_type,
        "active_version": get_active_model_version(client_id, data_product_type),
        "versions": list_model_versions(client_id, data_product_type),
        "precision_k": 10,
        "window_days": days,
        "performance": recommendation_performance_by_strategy(client_id, data_product_type, since),
    }

@app.post("/clients/me/generateModel", tags=["selfServiceClient"], response_model=GenerateModelJobStatus, summary="Retrain my model", responses=_errors(401, 404, 409, 422))
async def generate_my_model(
    data_product_type: ProductType, background_tasks: BackgroundTasks,
    supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None,
):
    """Self-service equivalent of GET /generateModel: the website only ever holds a
    Supabase session JWT, never the client's secret API key, so it can't call the
    secret-key-gated route directly - this lets a logged-in customer trigger a manual
    train from their own account page. Draws from the same daily quota as the secret-key
    route (see trigger_manual_training)."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return trigger_manual_training(client_id, data_product_type, background_tasks)

@app.get("/clients/me/generateModel/status/{job_id}", tags=["selfServiceClient"], response_model=GenerateModelJobStatus, summary="My training job status", responses=_errors(401, 404))
async def generate_my_model_status(job_id: str, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Status of a training job started from the account page."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return get_job_or_404_for_client(job_id, client_id)

@app.get("/clients/me/models/status", tags=["selfServiceClient"], response_model=ModelStatus, summary="My model status", responses=_errors(401, 404, 422))
async def get_my_model_status(data_product_type: ProductType, request: Request, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Website equivalent of `GET /models/status`: the active model version and today's quota usage for one catalog
    (`auto_retrain_skip_reason` in the caller's language, French by default)."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return build_model_status(client_id, data_product_type, request_language(request))

@app.get("/clients/me/models/versions", tags=["selfServiceClient"], response_model=List[ModelVersion], summary="My model versions", responses=_errors(401, 404, 422))
async def get_my_model_versions(data_product_type: ProductType, supabase_user_id: str = Depends(get_current_supabase_user_id), x_workspace_id: WorkspaceIdHeader = None):
    """Full training history for this catalog, not just the currently active version -
    self-service equivalent of the secret-key GET /models/versions, so a tenant can see
    from their own account when their model was created or last retrained."""
    client_id = await _resolve_my_client_id(supabase_user_id, x_workspace_id)
    return list_model_versions(client_id, data_product_type)

# ---------------------------------------------------------------------------
# Recommendations
# ---------------------------------------------------------------------------

recommendations_logger = get_logger()


def _store_recommendation_safe(**fields) -> None:
    """Runs after the response is sent: persisting the trace must never affect - or be able
    to fail - the recommendation call itself. A failure is logged and sent to Sentry; the
    only consequence is that events later carrying this recommendation_id can't be attributed."""
    try:
        rec_log_queue.enqueue(fields, store_recommendation)
    except Exception as error:
        sentry_sdk.capture_exception(error)
        log_event("recommendation_trace_failed", level=logging.ERROR, recommendation_id=fields.get("recommendation_id"), error=str(error))


def _finalize_recommendation(
    *, client_id: int, product_type: str, strategy: str, origin: str, presented: list[dict],
    background_tasks: BackgroundTasks, response: Response, user_id: Optional[str] = None,
    session_id: Optional[str] = None, item_id: Optional[str] = None, placement: Optional[str] = None,
    attempted: Optional[list[str]] = None,
) -> str:
    """Mints the recommendation_id, schedules the trace write, exposes the id in response
    headers (so the legacy array responses carry it too) and logs the call. Ids and counts
    only - no keys, no item content, no user properties."""
    recommendation_id = new_recommendation_id()
    item_ids = [item["item_id"] for item in presented]
    background_tasks.add_task(
        _store_recommendation_safe,
        recommendation_id=recommendation_id, client_id=client_id, product_type=product_type,
        strategy=strategy, origin=origin, item_ids=item_ids, user_id=user_id, session_id=session_id,
        item_id=item_id, placement=placement, request_id=request_id_var.get(),
    )
    response.headers["X-Recommendation-Id"] = recommendation_id
    response.headers["X-Recommendation-Strategy"] = strategy
    log_event(
        "recommendation", recommendation_id=recommendation_id, client_id=client_id,
        product_type=product_type, strategy=strategy, origin=origin, placement=placement,
        returned=len(item_ids), attempted=attempted,
        has_user=user_id is not None, has_session=session_id is not None, has_item=item_id is not None,
    )
    return recommendation_id


@app.post(
    "/getRec", tags=["recommendations"], response_model=RecommendationResponse,
    summary="Get recommendations",
    responses={
        200: {"description": "Always contains `recommendation_id` and `items` (possibly empty for an empty catalog)."},
        **_errors(401, 403, 422),
    },
)
def recommendations_get(
    payload: RecommendationRequest, data_product_type: Catalog, background_tasks: BackgroundTasks,
    response: Response, caller: Caller = Depends(get_caller_public_ok),
):
    """The recommendation endpoint to use. Send whatever you know about the moment - a
    `user_id`, an anonymous `session_id`, the `item_id` being viewed, the `viewed_item_ids` so
    far, a `placement` label - and LIKYLY chooses the strategy:

    | You send | Strategy |
    |---|---|
    | `user_id` + `item_id` | `hybrid` (personalized similar items) |
    | `item_id` | `content` (similar items) |
    | `viewed_item_ids` | `session` (recency-weighted from the viewed list) |
    | `user_id` (has history, model trained) | `collaborative` |
    | `user_id` or `session_id` with tracked views | `session` (from LIKYLY's own history of them) |
    | nothing / no data behind the signals | `popular` |

    Signals with no data behind them (an unknown item, a user with no events yet) are skipped
    - the request falls back down this list, ending at `popular`, and never fails for it. The
    `strategy` that actually produced the items is in the response. The `recommendation_id`
    is also in the `X-Recommendation-Id` header. Accepts the public key; `debug` needs the secret key."""
    if payload.debug and caller.scope != "secret":
        raise HTTPException(status_code=403, detail="debug requires the secret API key")
    user_id = user_tokens.resolve(caller.client_id, caller.scope, payload.user_id, payload.user_token, "getRec")
    result = recommend_auto(
        caller.client_id, data_product_type, user_id=user_id, session_id=payload.session_id,
        item_id=payload.item_id, viewed_item_ids=payload.viewed_item_ids, count=payload.count,
    )
    items = present_records(caller.client_id, data_product_type, result.records, legacy=False, include_similar_users=payload.debug)
    recommendation_id = _finalize_recommendation(
        client_id=caller.client_id, product_type=data_product_type, strategy=result.strategy, origin="auto",
        presented=items, background_tasks=background_tasks, response=response, user_id=user_id,
        session_id=payload.session_id, item_id=payload.item_id, placement=payload.placement,
        attempted=result.attempted,
    )
    return {"recommendation_id": recommendation_id, "strategy": result.strategy, "placement": payload.placement, "items": items}


# --- Strategy-specific endpoints (expert use; historical array response by default) --------

class RecTraceParams:
    """Query parameters shared by every strategy-specific endpoint: attribution context and
    the response shape switch."""

    def __init__(
        self,
        response_format: Literal["array", "object"] = Query(
            "array",
            description=(
                "`array` (default, **deprecated**): the historical bare list of items. `object`: "
                "`{recommendation_id, strategy, items}` - the same envelope as `POST /getRec`. The "
                "default will switch to `object` in a future version. Either way the "
                "recommendation_id is in the `X-Recommendation-Id` response header."
            ),
        ),
        placement: Optional[str] = Query(None, max_length=128, description="Free-form label of where these recommendations will be shown; stored with the recommendation for attribution.", examples=["product_page"]),
        session_id: Optional[str] = Query(None, max_length=255, description="Anonymous session these recommendations are for; stored with the recommendation for attribution."),
    ):
        self.response_format = response_format
        self.placement = placement
        self.session_id = session_id


RecCount = Annotated[int, Path(ge=1, le=500, description="How many items to return.")]

_REC_RESPONSES = {
    200: {"description": "A bare array of items by default, or `{recommendation_id, strategy, items}` with `response_format=object`."},
}


def _explicit_reply(
    records: list[dict], strategy: str, trace: RecTraceParams, *, client_id: int, product_type: str,
    background_tasks: BackgroundTasks, response: Response, user_id: Optional[str] = None,
    item_id: Optional[str] = None, secret_key: bool = False,
):
    legacy = trace.response_format == "array"
    # `similar_users` names OTHER users (first + last name): only ever for a secret-key caller.
    # A public key ships inside web pages - anyone can read it - so it must never see them.
    presented = present_records(client_id, product_type, records, legacy=legacy, include_similar_users=legacy and secret_key)
    recommendation_id = _finalize_recommendation(
        client_id=client_id, product_type=product_type, strategy=strategy, origin="explicit",
        presented=presented, background_tasks=background_tasks, response=response, user_id=user_id,
        session_id=trace.session_id, item_id=item_id, placement=trace.placement, attempted=[strategy],
    )
    if legacy:
        return presented
    return {"recommendation_id": recommendation_id, "strategy": strategy, "placement": trace.placement, "items": presented}


USER_TOKEN_REQUIRED = (
    "This workspace signs its user ids: with the public key, send the user_token your server computed "
    "for this user_id (HMAC-SHA256 keyed with the SHA-256 of your secret key - the SDKs' signUserId)"
)


def _require_signed_user(caller: Caller, user_id: str, token: Optional[str], where: str) -> None:
    """For a route that only exists for one named user: refused rather than answered anonymously."""
    if user_tokens.resolve(caller.client_id, caller.scope, user_id, token, where) is None:
        raise HTTPException(status_code=403, detail=USER_TOKEN_REQUIRED)


def _known_item_or_404(client_id: int, product_type: str, item_id: str) -> int:
    internal = resolve_internal_ids(client_id, product_type, KIND_ITEM, [item_id]).get(item_id)
    if internal is None or not product_exists(client_id, product_type, internal):
        raise HTTPException(status_code=404, detail=f"This product ID {item_id} does not exist")
    return internal


@app.get(
    "/getRec/popular/{count}", tags=["recommendations-advanced"],
    response_model=RecommendationResponse | List[RecommendedProduct],
    summary="Popular items", responses={**_REC_RESPONSES, **_errors(401, 422)},
)
async def get_rec_popular(
    data_product_type: Catalog, count: RecCount, background_tasks: BackgroundTasks, response: Response,
    trace: RecTraceParams = Depends(), client_id: int = Depends(get_current_client_id_public_ok),
):
    """Pure popularity ranking, no anchor item or user history needed - the true cold-start
    fallback for a visitor with nothing at all. Weighted by event type (a purchase counts
    more than a view; impressions don't count)."""
    records = rec_popular(client_id, data_product_type, count)
    return _explicit_reply(records, "popular", trace, client_id=client_id, product_type=data_product_type, background_tasks=background_tasks, response=response)


@app.get(
    "/getRec/content/{product_id}/{count}", tags=["recommendations-advanced"],
    response_model=RecommendationResponse | List[RecommendedProduct],
    summary="Items similar to an item", responses={**_REC_RESPONSES, **_errors(401, 404, 422)},
)
async def get_rec_content(
    data_product_type: Catalog, product_id: str, count: RecCount, background_tasks: BackgroundTasks,
    response: Response, trace: RecTraceParams = Depends(), client_id: int = Depends(get_current_client_id_public_ok),
):
    """Content-based filtering: items whose text (title, description, category, ...) and
    semantic embedding are closest to the given item. `product_id` is an `item_id` (the path
    segment can't contain `/` - use `POST /getRec` for ids that do)."""
    work_id = _known_item_or_404(client_id, data_product_type, product_id)
    records = rec_content(client_id, data_product_type, work_id, count)
    return _explicit_reply(records, "content", trace, client_id=client_id, product_type=data_product_type, background_tasks=background_tasks, response=response, item_id=product_id)


@app.get(
    "/getRec/collaborative/{user_id}/{count}", tags=["recommendations-advanced"],
    response_model=RecommendationResponse | List[RecommendedProduct],
    summary="Items liked by similar users", responses={**_REC_RESPONSES, **_errors(401, 404, 422)},
)
async def get_rec_collaborative(
    data_product_type: Catalog, user_id: str, count: RecCount, background_tasks: BackgroundTasks,
    response: Response, trace: RecTraceParams = Depends(), caller: Caller = Depends(get_caller_public_ok),
    user_token: Optional[str] = Query(None, max_length=128, description="With the public key: the signature of `user_id` (see POST /getRec's user_token)."),
):
    """User-based collaborative filtering (implicit ALS): items appreciated by users with
    similar histories, excluding what this user already bought. Needs a trained model
    (`/generateModel`) - `404` until then. With the secret key, the legacy array response's
    explanation includes `similar_users` (other users' names); with the public key, or with
    `response_format=object`, it never does."""
    client_id = caller.client_id
    _require_signed_user(caller, user_id, user_token, "collaborative")
    internal_user = resolve_internal_ids(client_id, data_product_type, KIND_USER, [user_id]).get(user_id)
    if internal_user is None:
        raise HTTPException(status_code=404, detail=f"Unknown user_id '{user_id}'")
    try:
        records = rec_collaborative(client_id, data_product_type, internal_user, count)
    except FileNotFoundError:
        # (the exception text is a server file path - never echoed)
        raise HTTPException(status_code=404, detail="No trained model for this catalog yet - call /generateModel first")
    except Exception as error:
        sentry_sdk.capture_exception(error)
        log_event("collaborative_failed", level=logging.ERROR, client_id=client_id, error_type=type(error).__name__)
        raise HTTPException(status_code=500, detail="Collaborative recommendation failed")
    return _explicit_reply(records, "collaborative", trace, client_id=client_id, product_type=data_product_type, background_tasks=background_tasks, response=response, user_id=user_id, secret_key=caller.scope == "secret")


@app.get(
    "/getRec/hybrid/{user_id}/{product_id}/{count}", tags=["recommendations-advanced"],
    response_model=RecommendationResponse | List[RecommendedProduct],
    summary="Personalized similar items (hybrid)", responses={**_REC_RESPONSES, **_errors(401, 404, 422)},
)
async def get_rec_hybrid(
    data_product_type: Catalog, user_id: str, product_id: str, count: RecCount,
    background_tasks: BackgroundTasks, response: Response, trace: RecTraceParams = Depends(),
    alpha: float = Query(0.5, ge=0, le=1, description="Weight of the collaborative signal against content similarity (0 = pure content, 1 = pure collaborative). An expert knob: `POST /getRec` picks a sensible blend for you."),
    caller: Caller = Depends(get_caller_public_ok),
    user_token: Optional[str] = Query(None, max_length=128, description="With the public key: the signature of `user_id` (see POST /getRec's user_token)."),
):
    """Blends content similarity to `product_id` with the user's collaborative signal:
    `score = alpha * collaborative + (1 - alpha) * content`. Degrades to pure content ranking
    when no model is trained or the user is unknown."""
    client_id = caller.client_id
    work_id = _known_item_or_404(client_id, data_product_type, product_id)
    signed_user = user_tokens.resolve(client_id, caller.scope, user_id, user_token, "hybrid")
    internal_user = resolve_internal_ids(client_id, data_product_type, KIND_USER, [signed_user]).get(signed_user) if signed_user else None
    records = rec_hybrid(client_id, data_product_type, internal_user, work_id, count, alpha=alpha)
    return _explicit_reply(records, "hybrid", trace, client_id=client_id, product_type=data_product_type, background_tasks=background_tasks, response=response, user_id=signed_user, item_id=product_id)


@app.get(
    "/getRec/session", tags=["recommendations-advanced"],
    response_model=RecommendationResponse | List[RecommendedProduct],
    summary="Recommendations from a viewed list", responses={**_REC_RESPONSES, **_errors(401, 404, 422)},
)
async def get_rec_session(
    data_product_type: Catalog, background_tasks: BackgroundTasks, response: Response,
    viewed_item_ids: Optional[str] = Query(None, description="Comma-separated `item_id`s, oldest first. Ids containing a comma need `POST /getRec`.", examples=["item_123,item_456"]),
    viewed_work_ids: Optional[str] = Query(None, deprecated=True, description="Deprecated alias of `viewed_item_ids`."),
    count: int = Query(3, ge=1, le=500), trace: RecTraceParams = Depends(),
    client_id: int = Depends(get_current_client_id_public_ok),
):
    """Recency-weighted recommendations from a list of recently viewed items - no account or
    login needed. The caller keeps the list (browser storage) and sends it on each call; the
    API stays stateless."""
    raw = viewed_item_ids if viewed_item_ids is not None else viewed_work_ids
    if raw is None:
        raise HTTPException(status_code=422, detail="viewed_item_ids is required")
    viewed = [x.strip() for x in raw.split(',') if x.strip()]
    if not viewed:
        raise HTTPException(status_code=422, detail="viewed_item_ids must contain at least one item_id")

    mapping = resolve_internal_ids(client_id, data_product_type, KIND_ITEM, viewed)
    viewed_internal = [mapping[v] for v in viewed if v in mapping]
    records = rec_session(client_id, data_product_type, viewed_internal, count)
    if not records:
        raise HTTPException(status_code=404, detail="None of the given viewed_item_ids exist in the catalog")
    return _explicit_reply(records, "session", trace, client_id=client_id, product_type=data_product_type, background_tasks=background_tasks, response=response)


@app.get(
    "/getRec/sessionForUser/{user_id}/{count}", tags=["recommendations-advanced"],
    response_model=RecommendationResponse | List[RecommendedProduct],
    summary="Recommendations from a user's tracked views", responses={**_REC_RESPONSES, **_errors(401, 422)},
)
async def get_rec_session_for_user(
    data_product_type: Catalog, user_id: str, count: RecCount, background_tasks: BackgroundTasks,
    response: Response, trace: RecTraceParams = Depends(), caller: Caller = Depends(get_caller_public_ok),
    user_token: Optional[str] = Query(None, max_length=128, description="With the public key: the signature of `user_id` (see POST /getRec's user_token)."),
):
    """Same recency-weighted recs as `/getRec/session`, but the recently-viewed list comes
    from the views tracked for this user (persisted history) instead of a client-supplied
    list - so "for you" recommendations survive across devices and sessions. Empty when the
    user has no tracked views."""
    client_id = caller.client_id
    _require_signed_user(caller, user_id, user_token, "sessionForUser")
    internal_user = resolve_internal_ids(client_id, data_product_type, KIND_USER, [user_id]).get(user_id)
    viewed = get_recent_viewed_work_ids(client_id, data_product_type, internal_user, limit=10) if internal_user is not None else []
    records = rec_session(client_id, data_product_type, viewed, count) if viewed else []
    return _explicit_reply(records, "session", trace, client_id=client_id, product_type=data_product_type, background_tasks=background_tasks, response=response, user_id=user_id)

# Read-only workspaces (the prospects' demo account, demo_showroom.py): anyone may sign in and look
# around, nobody may change anything. Every write made with that account's token - the console's
# session (Authorization) or an assistant's OAuth token (X-API-Key) - is refused here, before any
# route runs; reads, and the few POSTs that only compute an answer, go through. The token is only
# decoded, not verified: a forged one can at worst get its own request refused, the route still
# verifies it as usual. The set of accounts is cached briefly - one query, not one per request.
# Registered before CORSMiddleware, so CORS wraps it: the refusal reaches the console readable
# (without the CORS headers, a browser reports it as a network error). Training the model is allowed:
# it changes nothing anyone set, the plan's daily quota caps it, and a prospect sees it work.
_READ_ONLY_EXEMPT = (
    ("POST", re.compile(r"^/clients/me$")),  # sign-in: get-or-create the workspace
    ("POST", re.compile(r"^/clients/me/generateModel$")),
    ("PUT", re.compile(r"^/clients/me/oauth-grants/[^/]+$")),  # connecting an assistant, in read-only too
    ("POST", re.compile(r"^/placements/[^/]+/preview$")),
    ("POST", re.compile(r"^/clients/me/indexes/[^/]+/similarity/preview$")),
    ("POST", re.compile(r"^/data-sources/[^/]+/(test|preview|field-mapping/dry-run)$")),
    ("POST", re.compile(r"^/audits$")),  # the audit of likyly.com/audit touches no workspace
)
_READ_ONLY_TTL_SECONDS = 60
_read_only_users: tuple[float, frozenset[str]] = (0.0, frozenset())


def _read_only_user_ids() -> frozenset[str]:
    global _read_only_users
    at, users = _read_only_users
    if time.monotonic() - at > _READ_ONLY_TTL_SECONDS:
        try:
            users = frozenset(read_only_supabase_user_ids())
        except Exception:
            log_event("read_only_lookup_failed", level=logging.ERROR)
        _read_only_users = (time.monotonic(), users)
    return users


def _token_subject(request: Request) -> Optional[str]:
    authorization = request.headers.get("authorization") or ""
    candidates = [authorization[7:].strip()] if authorization.lower().startswith("bearer ") else []
    candidates.append(request.headers.get("x-api-key") or "")
    for token in candidates:
        if scoped_auth.looks_like_jwt(token):
            try:
                sub = jwt.decode(token, options={"verify_signature": False}).get("sub")
            except jwt.PyJWTError:
                continue
            if isinstance(sub, str):
                return sub
    return None


@app.middleware("http")
async def read_only_workspace_middleware(request: Request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS") and not any(
        method == request.method and pattern.match(request.url.path) for method, pattern in _READ_ONLY_EXEMPT
    ):
        users = await run_in_threadpool(_read_only_user_ids)
        if users and _token_subject(request) in users:
            return JSONResponse(status_code=403, content={"detail": pick(
                request,
                "Compte de démonstration : les données sont fictives et rien ne peut y être modifié. "
                "Créez votre compte gratuit sur https://www.likyly.com pour essayer avec votre catalogue.",
                "Demo account: the data is made up and nothing can be changed. "
                "Create your free account at https://www.likyly.com to try it with your own catalog.",
            )})
    return await call_next(request)


origins = ['*']

# allow_credentials=True is invalid together with a wildcard origin (browsers refuse the
# combination per spec) - and it was never needed anyway, since every client authenticates
# via the X-API-Key header, not cookies.
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    # Browsers hide every non-safelisted response header from page JS unless it is exposed
    # here - and the legacy array responses deliver their recommendation_id in a header.
    # Content-Disposition: the name of a file the back-office downloads (an audit's PDF, the leads' CSV).
    expose_headers=["X-Request-ID", "X-Recommendation-Id", "X-Recommendation-Strategy", "X-Total-Count", "Content-Disposition", "Retry-After"],
)

# Prometheus metrics: request count and latency, labeled by the route *template* (e.g.
# "/getRec/content/{product_id}/{count}") rather than the raw URL, so a busy endpoint's
# metrics don't explode into one time series per product_id ever requested.
REQUEST_COUNT = Counter(
    "recsys_api_requests_total", "Total API requests", ["method", "path", "status_code"],
)
REQUEST_LATENCY = Histogram(
    "recsys_api_request_duration_seconds", "Request latency in seconds", ["method", "path"],
)


# Which SDK / CMS plugin / tool each workspace uses, for the back-office (client_integrations).
# Read from X-Likyly-Client (browsers can't set a User-Agent) or the User-Agent the SDKs send
# ("likyly-wordpress/1.2 WordPress/6.6"). Written at most once per key, agent and version every
# 10 minutes, off the response path - an integration record must never slow down an API call.
_INTEGRATION_SEEN: dict[tuple[str, str, str], float] = {}
_INTEGRATION_DEBOUNCE_SECONDS = 600.0
_integration_tasks: set = set()


def _client_id_for_any_key(api_key: str) -> Optional[int]:
    resolved = get_client_and_scope_by_api_key(api_key)
    if resolved:
        return resolved[0]
    developer = _developer_key_client(api_key)
    return developer[0] if developer else None


def _record_integration_for_key(api_key: str, ident: dict) -> None:
    try:
        client_id = _client_id_for_any_key(api_key)
        if client_id is not None:
            admin_queries.record_integration(client_id, ident["agent"], ident["version"], ident["platform"], ident["user_agent"])
    except Exception as error:  # noqa: BLE001 - monitoring only
        log_event("integration_record_failed", error=type(error).__name__)


# The sites that call LIKYLY (client_sites): the Origin of a browser call, scheme://host[:port]
# only. Pages of likyly.com itself (the console's previews, the docs) are not the customer's site.
_ORIGIN_PATTERN = re.compile(r"^https?://[a-z0-9.-]+(:[0-9]{1,5})?$")
_DEVELOPMENT_HOST = re.compile(
    r"^(localhost|127\.\d+\.\d+\.\d+|0\.0\.0\.0|10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+)$"
    r"|\.(localhost|local|test|internal)$|ngrok|\.trycloudflare\.com$|\.loca\.lt$"
)


def site_origin(header: Optional[str]) -> Optional[str]:
    origin = (header or "").strip().lower().rstrip("/")
    if not _ORIGIN_PATTERN.match(origin) or len(origin) > 255:
        return None
    host = origin.split("://", 1)[1].split(":", 1)[0]
    if host == "likyly.com" or host.endswith(".likyly.com"):
        return None
    return origin


def _is_development_origin(origin: str) -> bool:
    host = origin.split("://", 1)[-1].split(":", 1)[0]
    return bool(_DEVELOPMENT_HOST.search(host))


def _record_site_for_key(api_key: str, origin: str) -> None:
    try:
        client_id = _client_id_for_any_key(api_key)
        if client_id is not None:
            record_client_site(client_id, origin)
    except Exception as error:  # noqa: BLE001 - monitoring only
        log_event("site_record_failed", error=type(error).__name__)


def _debounced(marker: tuple, now: float) -> bool:
    """True once per marker every _INTEGRATION_DEBOUNCE_SECONDS."""
    last = _INTEGRATION_SEEN.get(marker)
    if last is not None and now - last <= _INTEGRATION_DEBOUNCE_SECONDS:
        return False
    _INTEGRATION_SEEN[marker] = now
    return True


def _in_background(fn, *args) -> None:
    task = asyncio.create_task(run_in_threadpool(fn, *args))
    _integration_tasks.add(task)
    task.add_done_callback(_integration_tasks.discard)


@app.middleware("http")
async def record_integration_middleware(request: Request, call_next):
    response = await call_next(request)
    api_key = request.headers.get("x-api-key")
    if api_key and response.status_code < 400:
        key_marker = hashlib.sha256(api_key.encode()).hexdigest()[:16]
        now = time.monotonic()
        ident = admin_queries.parse_client_agent(request.headers.get("x-likyly-client")) \
            or admin_queries.parse_client_agent(request.headers.get("user-agent"))
        if ident and _debounced((key_marker, ident["agent"], ident["version"] or ""), now):
            _in_background(_record_integration_for_key, api_key, ident)
        origin = site_origin(request.headers.get("origin"))
        if origin and _debounced((key_marker, "origin", origin), now):
            _in_background(_record_site_for_key, api_key, origin)
    return response


@app.middleware("http")
async def prometheus_middleware(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    duration = time.perf_counter() - start

    route = request.scope.get("route")
    path = route.path if route is not None else request.url.path
    REQUEST_COUNT.labels(method=request.method, path=path, status_code=response.status_code).inc()
    REQUEST_LATENCY.labels(method=request.method, path=path).observe(duration)
    return response


@app.get("/metrics", include_in_schema=False)
async def metrics():
    """Scraped by Prometheus - not client-facing, so no X-API-Key auth (a scraper has no
    client identity to authenticate as). Restrict actual network access to this path at
    the reverse-proxy/firewall level in production, not here."""
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# Every answer of this API is JSON, a CSV, a PDF, a script or a redirect - the one page is /docs,
# which sets its own policy. A closed default, so an answer opened in a browser can't load or run
# anything, be framed, or be read as another type. setdefault: a route's own header wins.
# No Cross-Origin-Resource-Policy: shops' pages load /pixel/shopify.js from their own origin.
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Strict-Transport-Security": "max-age=31536000",
}


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    """Outermost middleware (registered last): gives every request an id before anything
    else runs, so every log line and error body produced while handling it can carry it.
    Deliberately reads no credentials and logs no query string or body."""
    request_id = coerce_request_id(request.headers.get("x-request-id"))
    request.state.request_id = request_id
    token = request_id_var.set(request_id)
    start = time.perf_counter()
    try:
        response = await call_next(request)
    finally:
        request_id_var.reset(token)
    response.headers["X-Request-ID"] = request_id

    route = request.scope.get("route")
    log_event(
        "request", request_id=request_id, method=request.method,
        path=getattr(route, "path_format", None) or (route.path if route is not None else request.url.path),
        status=response.status_code, duration_ms=round((time.perf_counter() - start) * 1000, 1),
    )
    return response


def _current_request_id(request: Request) -> Optional[str]:
    return getattr(request.state, "request_id", None) or request_id_var.get()


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    return JSONResponse(
        {"detail": exc.detail, "request_id": _current_request_id(request)},
        status_code=exc.status_code, headers=getattr(exc, "headers", None),
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    from fastapi.encoders import jsonable_encoder
    return JSONResponse(
        {"detail": jsonable_encoder(exc.errors()), "request_id": _current_request_id(request)},
        status_code=422,
    )


@app.exception_handler(crypto.EncryptionNotConfigured)
async def encryption_not_configured_handler(request: Request, exc: Exception):
    """The server cannot store credentials safely (no or wrong LIKYLY_DATA_SOURCE_ENCRYPTION_KEY):
    a server configuration problem, not a client error and not a crash - say so plainly instead
    of a bare 500, so a coding assistant stops and reports it instead of retrying."""
    request_id = _current_request_id(request)
    get_logger().error(
        "encryption_not_configured",
        extra={"fields": {"event": "encryption_not_configured", "path": request.url.path}},
    )
    return JSONResponse(
        {
            "detail": "LIKYLY cannot store data source credentials right now (server configuration). "
            "Nothing was saved; this is on LIKYLY's side - quote this request_id to support.",
            "request_id": request_id,
        },
        status_code=503,
        headers={"X-Request-ID": request_id} if request_id else None,
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    request_id = _current_request_id(request)
    get_logger().error(
        "unhandled_exception",
        extra={"fields": {"event": "unhandled_exception", "path": request.url.path, "method": request.method}},
        exc_info=exc,
    )
    return JSONResponse(
        {"detail": "Internal server error - quote this request_id when reporting it", "request_id": request_id},
        status_code=500,
        # This response is built by Starlette's outermost error middleware, which sits outside
        # request_id_middleware - so the header has to be set here.
        headers={"X-Request-ID": request_id} if request_id else None,
    )


def iter_api_routes(routes):
    """Every APIRoute of the app, those of the included routers too. FastAPI keeps each
    include_router() as a single entry in app.routes (it no longer copies the router's routes
    in), so walking app.routes alone misses /data-sources*, /placements* and /analytics*.
    Their routers are included without a prefix or dependencies of their own, so the original
    route's path and dependency tree are exactly what is served."""
    from fastapi.routing import APIRoute

    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            yield from iter_api_routes(included.routes)
        elif isinstance(route, APIRoute):
            yield route


def _required_key_by_operation() -> dict[tuple[str, str], str]:
    """(path, method) -> "secret" | "public", read off each route's actual auth dependency -
    so the OpenAPI states what the code enforces instead of what a docstring claims."""
    def dependency_calls(dependant):
        for sub in dependant.dependencies:
            yield sub.call
            yield from dependency_calls(sub)

    required: dict[tuple[str, str], str] = {}
    for route in iter_api_routes(app.routes):
        calls = set(dependency_calls(route.dependant))
        if get_current_client_id in calls:
            level = "secret"
        elif get_current_client_id_public_ok in calls or get_caller_public_ok in calls:
            level = "public"
        else:
            # The /data-sources* and /placements* routers' scope-based dependency
            # (scoped_auth.require_scope/any_valid_key/public_ok_client_id) isn't one fixed
            # function - a new closure is created per route, so it can't be matched by identity
            # like the two checks above. It marks itself with `likyly_required_scope` instead;
            # read it off whichever dependency in this route's tree carries it.
            scope = next((getattr(call, "likyly_required_scope", None) for call in calls if getattr(call, "likyly_required_scope", None)), None)
            if not scope:
                continue
            # "public_ok" behaves exactly like the existing "public" vocabulary (secret-or-
            # public, no scope to lack, so no 403 for missing one) - map it there rather than
            # inventing a value the secret/public two-key model didn't already have.
            if scope == "public_ok":
                level = "public"
            elif scope == "any":
                level = "any"
            else:
                level = f"scope:{scope}"
        for method in route.methods:
            required[(route.path_format, method.lower())] = level
    return required


_base_openapi = app.openapi

# The key line each operation's description starts with, so whoever reads one endpoint in the
# docs knows which key to paste - read off x-required-key, i.e. off the code.
_KEY_NOTES = {
    "secret": "**Key:** your secret key (`sk_...`), from your server only.",
    "public": "**Key:** your public key (`pk_...`), safe in a web page, or your secret key.",
    "any": "**Key:** any of your keys: secret, public or developer.",
}
_BEARER_NOTE = ("**Auth:** the session of a user signed in on likyly.com (`Authorization: Bearer ...`), "
                "not an API key: these are the console's own calls.")


def _key_note(level: str) -> str:
    if level.startswith("scope:"):
        return f"**Key:** your secret key (`sk_...`), or a developer key (`lk_...`) with the `{level[6:]}` scope."
    return _KEY_NOTES[level]


_SDK_SETUP = {
    "node": 'import { Likyly } from "@likyly/sdk"; // npm install @likyly/sdk\n\nconst likyly = new Likyly({ apiKey: process.env.LIKYLY_%s_KEY });\n\n',
    "python": 'import os\nfrom likyly import Likyly  # pip install likyly\n\nlikyly = Likyly(api_key=os.environ["LIKYLY_%s_KEY"])\n\n',
    "php": "<?php\n// composer require likyly/sdk\nrequire __DIR__ . '/vendor/autoload.php';\n\n$likyly = new \\Likyly\\LikylyClient(apiKey: getenv('LIKYLY_%s_KEY'));\n\n",
}
# Complete programs with the official SDKs (github.com/Likyly/sdks) for the calls a first
# integration makes; Scalar shows them as the first tabs, before the raw HTTP clients.
# (operation id, key the example uses, {language: body}).
_SDK_SAMPLES = {
    "recommend": ("PUBLIC", {
        "node": 'const recs = await likyly.placements.recommend({\n  placement: "pdp-related",\n  context: { itemId: "SKU-123", sessionId: "sess_abc" },\n  limit: 4,\n});\nfor (const item of recs.items) console.log(item.itemId, item.title);',
        "python": 'recs = likyly.placements.recommend("pdp-related", context={"item_id": "SKU-123", "session_id": "sess_abc"}, limit=4)\nfor item in recs.items:\n    print(item.item_id, item.title)',
        "php": "$recs = $likyly->placements()->recommend('pdp-related', context: ['itemId' => 'SKU-123', 'sessionId' => 'sess_abc'], limit: 4);\nforeach ($recs->items as $item) {\n    echo $item->itemId, ' ', $item->title, \"\\n\";\n}",
    }),
    "recommendations_get": ("PUBLIC", {
        "node": 'const recs = await likyly.recommendations.get({ userId: "user_123", placement: "homepage", limit: 3 });\nconsole.log(recs.strategy, recs.recommendationId);\nfor (const item of recs.items) console.log(item.itemId, item.title);',
        "python": 'recs = likyly.recommendations.get(user_id="user_123", placement="homepage", limit=3)\nprint(recs.strategy, recs.recommendation_id)\nfor item in recs.items:\n    print(item.item_id, item.title)',
        "php": "$recs = $likyly->recommendations()->get(userId: 'user_123', placement: 'homepage', limit: 3);\necho $recs->strategy, ' ', $recs->recommendationId, \"\\n\";\nforeach ($recs->items as $item) {\n    echo $item->itemId, ' ', $item->title, \"\\n\";\n}",
    }),
    "items_upsert": ("SECRET", {
        "node": 'const item = await likyly.items.upsert("SKU-1", {\n  title: "Nike Air Max",\n  description: "Running shoe with air cushioning",\n  properties: { category: "shoes", brand: "Nike", price: 129.9 },\n});\nconsole.log(item.itemId);',
        "python": 'item = likyly.items.upsert(\n    "SKU-1",\n    title="Nike Air Max",\n    description="Running shoe with air cushioning",\n    properties={"category": "shoes", "brand": "Nike", "price": 129.9},\n)\nprint(item.item_id)',
        "php": "$item = $likyly->items()->upsert(\n    'SKU-1',\n    'Nike Air Max',\n    'Running shoe with air cushioning',\n    ['category' => 'shoes', 'brand' => 'Nike', 'price' => 129.9],\n);\necho $item->itemId, \"\\n\";",
    }),
    "items_get": ("SECRET", {
        "node": 'const item = await likyly.items.get("SKU-1");\nconsole.log(item.title, item.properties);',
        "python": 'item = likyly.items.get("SKU-1")\nprint(item.title, item.properties)',
        "php": "$item = $likyly->items()->get('SKU-1');\necho $item->title, \"\\n\";",
    }),
    "items_import": ("SECRET", {
        "node": 'const result = await likyly.items.upsertMany([\n  { itemId: "SKU-1", title: "Nike Air Max", properties: { category: "shoes", price: 129.9 } },\n  { itemId: "SKU-2", title: "Adidas Ultraboost", properties: { category: "shoes", price: 149 } },\n]);\nconsole.log(result);',
        "python": 'result = likyly.items.upsert_many([\n    {"item_id": "SKU-1", "title": "Nike Air Max", "properties": {"category": "shoes", "price": 129.9}},\n    {"item_id": "SKU-2", "title": "Adidas Ultraboost", "properties": {"category": "shoes", "price": 149}},\n])\nprint(result)',
        "php": "$result = $likyly->items()->upsertMany([\n    ['itemId' => 'SKU-1', 'title' => 'Nike Air Max', 'properties' => ['category' => 'shoes', 'price' => 129.9]],\n    ['itemId' => 'SKU-2', 'title' => 'Adidas Ultraboost', 'properties' => ['category' => 'shoes', 'price' => 149]],\n]);\nvar_dump($result);",
    }),
    "events_track": ("PUBLIC", {
        "node": 'await likyly.events.track("view", { sessionId: "sess_abc", itemId: "SKU-1" });\n\n// After a recommendation: send its id back to measure it.\nawait likyly.events.click({ sessionId: "sess_abc", itemId: "SKU-2", recommendationId: "rec_...", placement: "pdp-related" });',
        "python": 'likyly.events.track("view", session_id="sess_abc", item_id="SKU-1")\n\n# After a recommendation: send its id back to measure it.\nlikyly.events.click(session_id="sess_abc", item_id="SKU-2", recommendation_id="rec_...", placement="pdp-related")',
        "php": "$likyly->events()->track('view', itemId: 'SKU-1', sessionId: 'sess_abc');\n\n// After a recommendation: send its id back to measure it.\n$likyly->events()->click(itemId: 'SKU-2', sessionId: 'sess_abc', recommendationId: 'rec_...', placement: 'pdp-related');",
    }),
    "events_batch": ("SECRET", {
        "node": 'const result = await likyly.events.trackMany([\n  { type: "view", userId: "user_123", itemId: "SKU-1" },\n  { type: "purchase", eventId: "order_9281_SKU-1", userId: "user_123", itemId: "SKU-1", quantity: 1 },\n]);\nconsole.log(result);',
        "python": 'result = likyly.events.track_many([\n    {"type": "view", "user_id": "user_123", "item_id": "SKU-1"},\n    {"type": "purchase", "event_id": "order_9281_SKU-1", "user_id": "user_123", "item_id": "SKU-1", "quantity": 1},\n])\nprint(result)',
        "php": "$result = $likyly->events()->trackMany([\n    ['type' => 'view', 'userId' => 'user_123', 'itemId' => 'SKU-1'],\n    ['type' => 'purchase', 'eventId' => 'order_9281_SKU-1', 'userId' => 'user_123', 'itemId' => 'SKU-1', 'quantity' => 1],\n]);\nvar_dump($result);",
    }),
    "users_upsert": ("SECRET", {
        "node": 'const user = await likyly.users.upsert("user_123", { properties: { country: "FR", segment: "premium" } });\nconsole.log(user.userId);',
        "python": 'user = likyly.users.upsert("user_123", properties={"country": "FR", "segment": "premium"})\nprint(user.user_id)',
        "php": "$user = $likyly->users()->upsert('user_123', properties: ['country' => 'FR', 'segment' => 'premium']);\necho $user->userId, \"\\n\";",
    }),
}
_SDK_LANGS = (("node", "node", "Node.js SDK"), ("python", "python", "Python SDK"), ("php", "php", "PHP SDK"))


def _sdk_code_samples(operation_id: str) -> Optional[list[dict]]:
    sample = _SDK_SAMPLES.get(operation_id)
    if sample is None:
        return None
    key, bodies = sample
    return [{"lang": lang, "label": label, "source": _SDK_SETUP[name] % key + bodies[name]} for name, lang, label in _SDK_LANGS]


def custom_openapi():
    """FastAPI's schema plus what it can't infer: the Supabase bearer scheme on the
    account/admin routes, and an `x-required-key` on each API-key route (`secret` = secret
    key only, `public` = either key, `scope:<name>` = the secret key or a developer key
    carrying that scope - see /data-sources*, `any` = any of the three key kinds, no
    specific scope - see GET /data-sources/types)."""
    if app.openapi_schema is not None:
        return app.openapi_schema
    schema = _base_openapi()
    schema.setdefault("components", {}).setdefault("securitySchemes", {})["bearerAuth"] = {
        "type": "http", "scheme": "bearer", "bearerFormat": "JWT",
        "description": "Supabase session JWT of the logged-in website user (account and admin routes only - not an API key).",
    }
    # app.py's and scoped_auth.py's APIKeyHeader share the scheme name: say it once, for both.
    schema["components"]["securitySchemes"]["APIKeyHeader"]["description"] = (
        "Your API key, from the console's [API keys](https://www.likyly.com/account/keys) page: the **secret key** "
        "(`sk_...`, full access, server-side only, shown in full once when created), the **public key** (`pk_...`, "
        "recommendations and events only, safe in a web page) or a **developer key** (`lk_...`, only its scopes). "
        "Each endpoint says which one it takes."
    )
    required = _required_key_by_operation()
    for path, operations in schema["paths"].items():
        for method, operation in operations.items():
            note = None
            if path.startswith("/clients/me") or path.startswith("/admin"):
                operation["security"] = [{"bearerAuth": []}]
                note = _BEARER_NOTE
            level = required.get((path, method))
            if level:
                operation["x-required-key"] = level
                note = _key_note(level)
            if note:
                operation["description"] = f"{note}\n\n{operation.get('description') or ''}".rstrip()
            samples = _sdk_code_samples(operation.get("operationId", ""))
            if samples:
                operation["x-codeSamples"] = samples
    return schema


app.openapi = custom_openapi  # type: ignore[method-assign]
if __name__ == "__main__":
    # Pass the app object directly, not the "app:app" string form: the string form makes
    # uvicorn re-import this module by path, and since this file is already running as
    # __main__, that re-import executes everything in it a second time in the same
    # process - harmless for route definitions, but fatal for prometheus_client's Counter/
    # Histogram above, which register into a single process-wide registry and raise on a
    # second registration of the same metric name.
    # Visitor data older than 13 months goes, once a day (retention.py). Here and not at
    # import: the tests import this module and must not purge on their own.
    retention.start_daily_purge()
    # The recommendation traces waiting in Redis, written in batches (rec_log_queue.py).
    rec_log_queue.start(db.store_recommendations)
    db.start_event_writer()  # the views and clicks waiting in Redis, the same way (event_queue.py)
    db.start_usage_flusher()  # the API calls counted per workspace, written in groups
    # The prospects' demo workspace's made-up traffic, only with LIKYLY_DEMO_SHOWROOM=on (demo_showroom.py).
    demo_showroom.start_hourly_refresh()
    # The audit's follow-up email, 48 hours after a full report was asked for (audit_followup.py).
    audit_followup.start_hourly_followups()
    # The products whose embedding comes from an earlier model get a new one (embedding_refresh.py).
    embedding_refresh.start()
    # With several servers: what another one changes is dropped here (hot_cache.py), and each finds
    # the models the others trained (shared_files.py).
    hot_cache.listen()
    shared_files.start()
    uvicorn.run(app, host='0.0.0.0', port=6061)
