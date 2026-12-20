import json
from datetime import date, datetime, timezone
from enum import Enum
from typing import Any, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ids import ExternalId

# Public JSON is snake_case throughout (user_id, item_id, recommendation_id, occurred_at,
# viewed_item_ids ...); SDKs convert to their language's idiom.

MAX_BATCH_SIZE = 1000
MAX_PROPERTIES_BYTES = 16 * 1024


def _check_properties_size(value: dict) -> dict:
    """`properties` is deliberately schema-free (price, currency, order_id, brand, any
    tenant-specific field), so the only guard is on total size - it lands in a JSONB column."""
    if len(json.dumps(value, default=str)) > MAX_PROPERTIES_BYTES:
        raise ValueError(f"properties must be at most {MAX_PROPERTIES_BYTES // 1024} KB once serialized")
    return value


def _single_line(value: str) -> str:
    """Collapses any whitespace run (newlines and control characters included) to one space - these
    values end up in an email subject/headers, where a newline would be header injection."""
    return " ".join(value.split())


class ErrorResponse(BaseModel):
    """Shape of every 4xx/5xx body. `request_id` is also returned in the X-Request-ID
    response header - quote it when reporting a problem."""
    detail: Any = Field(description="Human-readable message (a list of field errors for a 422).")
    request_id: Optional[str] = Field(default=None, examples=["req_01K5Z3W8Q9M2X7T4N6V1B0C8DF"])


# ---------------------------------------------------------------------------
# Items (the catalog)
# ---------------------------------------------------------------------------

class ItemUpsert(BaseModel):
    """Body of PUT /items/{item_id}. Generic on purpose - a product, an article, a listing,
    a job offer, a film: put whatever describes it in `properties`. Only `title` is
    required. `description` (and `properties.category`, when present) feed content-based
    similarity; everything else is stored and returned as-is."""
    title: str = Field(min_length=1, max_length=500, examples=["Nike Air Zoom Pegasus 41"])
    description: Optional[str] = Field(default=None, examples=["Lightweight road-running shoe with responsive cushioning."])
    properties: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Free-form attributes. Keys the engine understands when present: `category` "
            "(or `genre`), `author`, `year`, `url`, `price`. Anything else is kept untouched."
        ),
        examples=[{"category": "running-shoes", "price": 129.9, "currency": "EUR", "brand": "Nike", "color": "black"}],
    )
    # Historical top-level fields - still accepted, folded into `properties` (genre_1 ->
    # category). Prefer `properties`.
    genre_1: Optional[str] = Field(default=None, deprecated=True, description="Deprecated: use properties.category.")
    author: Optional[str] = Field(default=None, deprecated=True, description="Deprecated: use properties.author.")
    year: Optional[int] = Field(default=None, deprecated=True, description="Deprecated: use properties.year.")
    url: Optional[str] = Field(default=None, deprecated=True, description="Deprecated: use properties.url.")
    price: Optional[float] = Field(default=None, deprecated=True, description="Deprecated: use properties.price.")

    _properties_size = field_validator("properties")(_check_properties_size)


class Item(BaseModel):
    item_id: ExternalId
    title: str
    description: Optional[str] = None
    properties: dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(json_schema_extra={"examples": [{
        "item_id": "SKU-NIKE-001", "title": "Nike Air Zoom Pegasus 41",
        "description": "Lightweight road-running shoe with responsive cushioning.",
        "properties": {"category": "running-shoes", "price": 129.9, "currency": "EUR", "brand": "Nike"},
    }]})


class ItemImportEntry(ItemUpsert):
    item_id: ExternalId


class ItemImportRequest(BaseModel):
    """Batch upsert - each entry behaves exactly like PUT /items/{item_id}."""
    items: List[ItemImportEntry] = Field(min_length=1, max_length=MAX_BATCH_SIZE)

    model_config = ConfigDict(json_schema_extra={"examples": [{"items": [
        {"item_id": "SKU-NIKE-001", "title": "Nike Air Zoom Pegasus 41", "properties": {"category": "running-shoes", "price": 129.9}},
        {"item_id": "SKU-ADIDAS-007", "title": "Adidas Adizero Boston 12", "properties": {"category": "running-shoes", "price": 159.0}},
    ]}]})


class ItemDeleteRequest(BaseModel):
    item_ids: List[ExternalId] = Field(min_length=1, max_length=MAX_BATCH_SIZE, examples=[["SKU-NIKE-001", "SKU-ADIDAS-007"]])


class BatchItemError(BaseModel):
    index: int = Field(description="Position of the failing entry in the request (0-based).")
    id: Optional[str] = Field(default=None, description="Its item_id / user_id, when it had one.")
    message: str


class BatchResult(BaseModel):
    """A bad entry is reported here without failing the others - except when a plan limit is
    reached, which is reported per entry too."""
    received: int
    succeeded: int
    failed: int
    errors: List[BatchItemError] = Field(default_factory=list)

    model_config = ConfigDict(json_schema_extra={"examples": [{
        "received": 3, "succeeded": 2, "failed": 1,
        "errors": [{"index": 2, "id": "SKU-OLD-9", "message": "Basic plan limit reached: 1 catalog max"}],
    }]})


# Item shape of the strategy-specific endpoints' historical array response (RecommendedProduct).
class Product(BaseModel):
    item_id: ExternalId
    # Deprecated integer alias of item_id: present only when the id is a canonical integer.
    work_id: Optional[int] = Field(default=None, deprecated=True)
    title: str
    description: Optional[str] = None
    genre_1: Optional[str] = None
    author: Optional[str] = None
    year: Optional[int] = None
    url: Optional[str] = None
    price: Optional[float] = None
    properties: dict[str, Any] = Field(default_factory=dict)


class SimilarUser(BaseModel):
    user_id: ExternalId
    name: str
    shared_item_ids: List[str] = Field(default_factory=list)
    shared_work_ids: List[int] = Field(default_factory=list, deprecated=True)


class Explanation(BaseModel):
    reason: str
    content_similarity: Optional[float] = None
    semantic_similarity: Optional[float] = None
    popularity_score: Optional[float] = None
    # Kept for existing consumers - purchase-specific, always computed from "purchase"-
    # typed events only. interaction_count below is the generic equivalent that works
    # for any vertical (reservations, watch events, ...), and is what "reason" is now
    # built from - see compute_popularity_scores in modelData.py.
    purchase_count: Optional[int] = None
    interaction_count: Optional[int] = None
    interaction_label: Optional[str] = None
    collaborative_score: Optional[float] = None
    similar_users: Optional[List[SimilarUser]] = None
    source_item_ids: Optional[List[str]] = None
    source_work_ids: Optional[List[int]] = Field(default=None, deprecated=True)


class RecommendedProduct(Product):
    score: Optional[float] = None
    explanation: Optional[Explanation] = None


# --- The common recommendation response --------------------------------------------------

class RecommendationStrategy(str, Enum):
    """The strategy that actually produced the items (after any fallback)."""
    hybrid = "hybrid"
    content = "content"
    collaborative = "collaborative"
    session = "session"
    popular = "popular"
    content_session = "content_session"
    also_bought = "also_bought"  # "customers who bought this also bought", topped up by content
    none = "none"  # nothing served on purpose: the product page's own item is not in the catalog


class SimilarUserPublic(BaseModel):
    user_id: str
    shared_item_ids: List[str] = Field(default_factory=list)


class RecommendationExplanation(BaseModel):
    """Why an item was recommended. `reason` is always present and human-readable; the
    numeric signals are present when the strategy computed them. `similar_users` only appears
    when the request asked for `debug` with the secret key (it points at other users)."""
    reason: str
    content_similarity: Optional[float] = None
    semantic_similarity: Optional[float] = None
    popularity_score: Optional[float] = None
    interaction_count: Optional[int] = None
    interaction_label: Optional[str] = None
    collaborative_score: Optional[float] = None
    source_item_ids: Optional[List[str]] = None
    similar_users: Optional[List[SimilarUserPublic]] = None


class RecommendedItem(BaseModel):
    item_id: ExternalId
    score: Optional[float] = Field(default=None, description="Higher is better; comparable within one response only.")
    title: Optional[str] = None
    description: Optional[str] = None
    properties: dict[str, Any] = Field(default_factory=dict)
    explanation: Optional[RecommendationExplanation] = None


class RecommendationResponse(BaseModel):
    """`recommendation_id` and `items` are always present. Send `recommendation_id` back on
    the impression / click / add_to_cart / purchase events for these items to attribute them
    to this call."""
    recommendation_id: str = Field(examples=["rec_01K5Z3W8Q9M2X7T4N6V1B0C8DF"])
    strategy: RecommendationStrategy
    placement: Optional[str] = Field(default=None, examples=["homepage"])
    items: List[RecommendedItem]

    model_config = ConfigDict(json_schema_extra={"examples": [{
        "recommendation_id": "rec_01K5Z3W8Q9M2X7T4N6V1B0C8DF", "strategy": "hybrid", "placement": "product_page",
        "items": [{
            "item_id": "SKU-ADIDAS-007", "score": 0.934, "title": "Adidas Adizero Boston 12",
            "description": "Fast road-running shoe with a carbon plate.",
            "properties": {"category": "running-shoes", "price": 159.0},
            "explanation": {"reason": "Hybride : 50% collaboratif + 50% contenu (similaire à « Nike Air Zoom Pegasus 41 »)", "content_similarity": 0.91, "collaborative_score": 0.96},
        }],
    }]})


class RecommendationRequest(BaseModel):
    """Everything is optional except `count`: send what you know and LIKYLY picks the best
    strategy (user+item -> hybrid, item -> content, viewed items / session -> session,
    user -> collaborative, nothing -> popular), falling back gracefully when a signal has no
    data behind it."""
    user_id: Optional[ExternalId] = Field(default=None, description="Identified user.", examples=["user_123"])
    user_token: Optional[str] = Field(default=None, max_length=128, description="With the public key, the signature of `user_id` your server computed: HMAC-SHA256 of user_id, keyed with the SHA-256 (hex) of your secret key - the SDKs' signUserId. Without it, a workspace whose integration signs treats the visitor as anonymous. Never needed with the secret key.", examples=["3f0c...e19a"])
    session_id: Optional[str] = Field(default=None, max_length=255, description="Anonymous visitor / browsing session.", examples=["sess_abc"])
    item_id: Optional[ExternalId] = Field(default=None, description="The item being looked at (e.g. the product page).", examples=["item_456"])
    viewed_item_ids: List[ExternalId] = Field(default_factory=list, max_length=50, description="Recently viewed items, oldest first.")
    placement: Optional[str] = Field(default=None, max_length=128, description="Free-form label of where the recommendations will be shown.", examples=["homepage"])
    count: int = Field(default=10, ge=1, le=100)
    debug: bool = Field(default=False, description="Include diagnostic detail in explanations. Secret key only.")

    model_config = ConfigDict(json_schema_extra={"examples": [
        {"user_id": "user_123", "session_id": "sess_abc", "item_id": "item_456", "placement": "product_page", "count": 10},
        {"session_id": "sess_123", "viewed_item_ids": ["item_123", "item_456"], "count": 10},
        {"count": 10},
    ]})


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

class UserUpsert(BaseModel):
    """Body of PUT /users/{user_id} - a schema-free profile. Users are optional enrichment:
    events with a user_id work without one ever being created."""
    properties: dict[str, Any] = Field(
        default_factory=dict,
        examples=[{"country": "FR", "age": 34, "segment": "premium"}],
    )
    user_gender: Optional[str] = Field(default=None, deprecated=True, description="Deprecated: use properties.")
    user_age: Optional[int] = Field(default=None, deprecated=True, description="Deprecated: use properties.")
    user_zip: Optional[int] = Field(default=None, deprecated=True, description="Deprecated: use properties.")
    user_firstname: Optional[str] = Field(default=None, deprecated=True, description="Deprecated: use properties.firstname.")
    user_lastname: Optional[str] = Field(default=None, deprecated=True, description="Deprecated: use properties.lastname.")

    _properties_size = field_validator("properties")(_check_properties_size)


class User(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "user_id": "user_123", "properties": {"country": "FR", "age": 34, "segment": "premium"},
    }]})

    user_id: ExternalId
    properties: dict[str, Any] = Field(default_factory=dict)
    user_gender: Optional[str] = Field(default=None, deprecated=True)
    user_age: Optional[int] = Field(default=None, deprecated=True)
    user_zip: Optional[int] = Field(default=None, deprecated=True)
    user_firstname: Optional[str] = Field(default=None, deprecated=True)
    user_lastname: Optional[str] = Field(default=None, deprecated=True)
    user_firstlastname: Optional[str] = Field(default=None, deprecated=True)


class UserImportEntry(UserUpsert):
    user_id: ExternalId


class UserImportRequest(BaseModel):
    users: List[UserImportEntry] = Field(min_length=1, max_length=MAX_BATCH_SIZE)

    model_config = ConfigDict(json_schema_extra={"examples": [{"users": [
        {"user_id": "user_123", "properties": {"country": "FR", "segment": "premium"}},
        {"user_id": "user_456", "properties": {"country": "DE"}},
    ]}]})


class CatalogEraseRequest(BaseModel):
    confirm: str = Field(min_length=1, max_length=128, description="The catalog's name (`data_product_type`), typed again - proof the erasure is deliberate, not a stray call.", examples=["shop"])


class ShopifyLinkRequest(BaseModel):
    shop: str = Field(
        pattern=r"^[a-z0-9][a-z0-9-]{0,99}\.myshopify\.com$",
        description="The shop's permanent Shopify domain, as Shopify authenticated it to the app.",
        examples=["lola-bags.myshopify.com"],
    )


class ShopifyConnectRequest(ShopifyLinkRequest):
    state: str = Field(
        min_length=32, max_length=128, pattern=r"^[A-Za-z0-9_-]+$",
        description="The one-time value the LIKYLY app for Shopify put in the connection link (random, at least 32 characters).",
        examples=["c3VwZXItc2VjcmV0LW9uZS10aW1lLXN0YXRlLXZhbHVl"],
    )


class ShopifyConnectApproved(BaseModel):
    shop: str = Field(description="The shop now waiting for the app to finish the connection.", examples=["lola-bags.myshopify.com"])
    workspace: Optional[str] = Field(default=None, description="The workspace the shop will be tied to.")


class ShopifyConnectClaim(BaseModel):
    status: str = Field(description="`connected` (keys below), or `pending` while the merchant hasn't approved on likyly.com.", examples=["connected"])
    public_key: Optional[str] = Field(default=None, description="A public key made for this shop's storefront.")
    secret_key: Optional[str] = Field(default=None, description="A secret key for the app only, valid while the shop stays tied to the workspace. Shown once.")
    workspace: Optional[str] = Field(default=None, description="The workspace the shop is tied to.")


class ShopifyLink(BaseModel):
    shop: str = Field(description="The shop's permanent Shopify domain.", examples=["lola-bags.myshopify.com"])
    linked_at: datetime = Field(description="When the LIKYLY app for Shopify tied the shop to this workspace.")


class CatalogErased(BaseModel):
    catalog: str
    items: int
    users: int
    events: int
    recommendations: int


class Message(BaseModel):
    message: str


class CachePurged(BaseModel):
    message: str
    purged: int = Field(description="How many cached answers were dropped (0 is fine: nothing was cached yet).")


class CacheStamp(BaseModel):
    stamp: str = Field(description=(
        "Changes whenever this account's recommendation cache is emptied (a purge from the console, "
        "an assistant or the API, a placement edited or deleted) and when LIKYLY restarts. A cache "
        "kept on your side puts it in its keys to be emptied with LIKYLY's."
    ))


class GenerateModelJobStatus(BaseModel):
    job_id: str
    status: str
    data_product_type: str
    detail: Optional[str] = None
    version_id: Optional[int] = None
    precision_at_k: Optional[float] = None
    promoted: Optional[bool] = None


class ModelVersion(BaseModel):
    id: int
    trained_at: datetime
    factors: int
    regularization: float
    iterations: int
    precision_at_k: Optional[float] = None
    num_users: Optional[int] = None
    num_items: Optional[int] = None
    num_interactions: Optional[int] = None
    # (the artifact's file_path is a server-side path: never part of the public contract)
    is_active: bool
    # "manual" (client called /generateModel) or "auto" (auto-retrain, triggered by
    # accumulated interaction volume) - lets the client dashboard show which kind of
    # training last updated their model.
    triggered_by: str


class ModelStatus(BaseModel):
    """Everything a client dashboard needs to show "your model" in one call: which
    version is live and how it got there, plus today's quota usage - so a client at its
    plan's cap can see clearly why a training run was refused or an auto-retrain skipped,
    rather than just noticing nothing changed."""
    data_product_type: str
    active_version: Optional[ModelVersion] = None
    manual_trainings_today: int
    # None = no cap (the "unlimited" plan: the demo client and pilots) - Free 1, Pro 5 per day.
    manual_training_daily_limit: Optional[int] = None
    auto_retrains_today: int
    auto_retrain_daily_limit: Optional[int] = None
    auto_retrain_skipped_today: bool = False
    auto_retrain_skip_reason: Optional[str] = None
    # Signal-carrying interactions (identified visitor, positive-weight event) received since
    # the live version was trained - or ever, with no model yet - and how many trigger an
    # automatic retrain: lets the dashboard say when the next model will come.
    new_interactions_since_training: int = 0
    auto_retrain_threshold: int = 50


class StrategyPerformance(BaseModel):
    """What one engine did in production over the window - counted from LIKYLY's own
    recommendation traces and the events attributed to them."""
    strategy: str = Field(description="The engine that produced the items, after any fallback: hybrid, content, collaborative, session, also_bought or popular.")
    recommendations_served: int
    impressions: int
    clicks: int
    add_to_carts: int
    purchases: int
    ctr: Optional[float] = Field(default=None, description="clicks / impressions; null when nothing was shown.")


class ModelOverview(BaseModel):
    """Everything about one catalog's model in one read-only call, for a coding agent (MCP
    `get_model_overview`): the trained versions (which one is live, the others kept as
    history or rejected because they scored lower), and how each engine performs in
    production. Accepts the secret key or a developer key with placements:read."""
    data_product_type: str
    active_version: Optional[ModelVersion] = Field(default=None, description="The version serving the collaborative and hybrid engines. Null: no model trained yet, those engines fall back.")
    versions: List[ModelVersion] = Field(description="Most recent first, at most 20. is_active marks the live one.")
    precision_k: int = Field(default=10, description="The k of precision_at_k: share of a held-out 20% of interactions found in each user's top k.")
    window_days: int
    performance: List[StrategyPerformance]


class Event(BaseModel):
    """Body of POST /events/{event_type} (and of /events/view, /events/purchase). The event
    type is in the URL; this is the event itself. Works for identified users, anonymous
    visitors, or both at once (which is what later lets an anonymous history be attached to
    the user who logs in)."""
    item_id: Optional[ExternalId] = Field(default=None, description="The item the interaction is about. Required.", examples=["item_456"])
    user_id: Optional[ExternalId] = Field(default=None, description="Identified user. At least one of user_id / session_id is required.", examples=["user_123"])
    user_token: Optional[str] = Field(default=None, max_length=128, description="With the public key, the signature of `user_id` your server computed: HMAC-SHA256 of user_id, keyed with the SHA-256 (hex) of your secret key - the SDKs' signUserId. Without it, a workspace whose integration signs treats the visitor as anonymous. Never needed with the secret key.", examples=["3f0c...e19a"])
    session_id: Optional[str] = Field(default=None, min_length=1, max_length=255, description="Anonymous visitor / browsing session.", examples=["sess_abc"])
    recommendation_id: Optional[str] = Field(default=None, max_length=128, description="The recommendation_id of the recommendation call that surfaced this item - enables attribution. Left out on an add_to_cart or a purchase, LIKYLY takes the one of this visitor's last click on this item (same session_id or user_id, 30 days) and adds properties.attribution = \"click\".", examples=["rec_01K5Z3W8Q9M2X7T4N6V1B0C8DF"])
    placement: Optional[str] = Field(default=None, max_length=128, description="Free-form label of where this happened.", examples=["homepage"])
    quantity: int = Field(default=1, ge=0, le=1_000_000, description="Magnitude in whatever unit fits the event type (units bought, seconds watched, ...). Scales the event's weight in training.")
    occurred_at: Optional[datetime] = Field(default=None, description="When it happened (ISO 8601). Defaults to the server's time; a time without a zone is read as UTC.", examples=["2026-09-24T10:30:00Z"])
    properties: dict[str, Any] = Field(
        default_factory=dict,
        description="Free-form JSON stored with the event: price, currency, order_id, revenue, any tenant-specific field. One key is read: `test: true` on a purchase marks a test order (a test payment), recorded but not counted in the plan's monthly orders - also when it repeats the event_id of a purchase already recorded.",
        examples=[{"price": 129.90, "currency": "EUR", "order_id": "ORD-123"}],
    )
    event_id: Optional[str] = Field(default=None, min_length=1, max_length=255, description="Optional idempotency key, unique per account: replaying an event with an already-seen event_id records nothing and returns `duplicate: true`. Recommended on purchases.", examples=["evt_customer_1234"])
    work_id: Optional[ExternalId] = Field(default=None, deprecated=True, description="Deprecated alias of item_id.")

    model_config = ConfigDict(json_schema_extra={"examples": [{
        "user_id": "user_123", "session_id": "sess_abc", "item_id": "item_456",
        "recommendation_id": "rec_01K5Z3W8Q9M2X7T4N6V1B0C8DF", "placement": "homepage", "quantity": 1,
        "occurred_at": "2026-09-24T10:30:00Z",
        "properties": {"price": 129.90, "currency": "EUR", "order_id": "ORD-123"},
        "event_id": "evt_customer_1234",
    }]})

    _properties_size = field_validator("properties")(_check_properties_size)

    @model_validator(mode="before")
    @classmethod
    def _accept_work_id_alias(cls, data: Any) -> Any:
        # Legacy `work_id` becomes item_id. Done on the raw dict (not in an after-validator)
        # because reading a deprecated field off the instance emits a DeprecationWarning.
        if isinstance(data, dict) and data.get("work_id") is not None:
            data = dict(data)
            if data.get("item_id") is None:
                data["item_id"] = data["work_id"]
            elif str(data["item_id"]) != str(data["work_id"]):
                raise ValueError("item_id and work_id (deprecated alias) disagree - send item_id only")
        return data

    @model_validator(mode="after")
    def _require_item_and_actor(self) -> "Event":
        if self.item_id is None:
            raise ValueError("item_id is required")
        if self.user_id is None and self.session_id is None:
            raise ValueError("at least one of user_id or session_id is required")
        if self.occurred_at is not None and self.occurred_at.tzinfo is None:
            self.occurred_at = self.occurred_at.replace(tzinfo=timezone.utc)
        return self


class EventBatchItem(Event):
    event_type: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$", description="e.g. view, click, add_to_cart, purchase - or any type of your own.", examples=["click"])


class EventBatch(BaseModel):
    """Up to 1000 events in one request. Validated as a whole (one malformed event -> 422
    naming its position, nothing recorded); then recorded together, with event_id-based
    de-duplication applied per event."""
    events: List[EventBatchItem] = Field(min_length=1, max_length=MAX_BATCH_SIZE)

    model_config = ConfigDict(json_schema_extra={"examples": [{"events": [
        {"event_type": "impression", "session_id": "sess_abc", "item_id": "item_456", "recommendation_id": "rec_01K5Z3W8Q9M2X7T4N6V1B0C8DF", "placement": "homepage"},
        {"event_type": "click", "session_id": "sess_abc", "item_id": "item_456", "recommendation_id": "rec_01K5Z3W8Q9M2X7T4N6V1B0C8DF", "placement": "homepage"},
    ]}]})


class EventResult(BaseModel):
    message: str
    event_id: Optional[str] = None
    duplicate: bool = Field(default=False, description="True if this event_id was already recorded - nothing was written.")

    model_config = ConfigDict(json_schema_extra={"examples": [
        {"message": "purchase event recorded", "event_id": "evt_customer_1234", "duplicate": False},
        {"message": "purchase event already recorded (duplicate event_id ignored)", "event_id": "evt_customer_1234", "duplicate": True},
    ]})


class EventBatchResult(BaseModel):
    received: int
    accepted: int
    duplicates: int = Field(description="Events skipped because their event_id was already recorded.")

    model_config = ConfigDict(json_schema_extra={"examples": [{"received": 3, "accepted": 2, "duplicates": 1}]})


class IdentifyRequest(BaseModel):
    """Body of POST /events/identify - call it right after login to attach an anonymous
    session's *past* interactions to the now-known user, so they count for that user's
    collaborative/session history instead of being stranded under a session_id no one will
    query again. Only interactions not already attributed to a user are touched; a user_id
    unknown to LIKYLY yet is fine (created the same way any other first-seen id is)."""
    user_id: ExternalId
    session_id: str = Field(min_length=1, max_length=255)
    user_token: Optional[str] = Field(default=None, max_length=128, description="With the public key, the signature of `user_id` your server computed: HMAC-SHA256 of user_id, keyed with the SHA-256 (hex) of your secret key - the SDKs' signUserId. Without it, a workspace whose integration signs treats the visitor as anonymous. Never needed with the secret key.", examples=["3f0c...e19a"])


class IdentifyResult(BaseModel):
    linked_interactions: int = Field(description="How many of this session's past interactions now belong to user_id.")


class ClientSelf(BaseModel):
    client_id: int
    # Technical name ("li_" + code): fixed, the identifier to give support.
    name: str
    # The name the owner chose in the dashboard, null until they set one.
    display_name: Optional[str] = None
    # Non-secret previews ("sk_yVzt…gjP0") of the current keys - what the console shows once a key can no
    # longer be revealed. Null for a key issued before previews existed (regenerate it to get one).
    secret_key_hint: Optional[str] = None
    public_key_hint: Optional[str] = None
    # Only ever present right after creation or a regeneration of that specific key -
    # raw values are never stored, so they can't be shown again on a later call.
    secret_key: Optional[str] = None
    public_key: Optional[str] = None
    has_public_key: bool = True
    # Purely informational, to power an "X days old, rotation conseillée" hint in the
    # account UI - rotation stays manual (regenerate-*-key), nothing reads these to
    # enforce anything server-side.
    secret_key_rotated_at: Optional[datetime] = None
    public_key_rotated_at: Optional[datetime] = None
    # Which catalog namespace(s) this client has pushed products for - lets the account
    # dashboard know which product_type(s) to fetch quota/model status for, without an
    # extra round trip (this endpoint is already called on every /account page load).
    product_types: List[str] = []
    # The Shopify shop tied to this workspace by the LIKYLY app for Shopify, if any.
    shopify_shop: Optional[str] = None
    read_only: bool = Field(default=False, description="A demo workspace: it can be viewed, nothing in it can be changed.")


class WorkspaceSummary(BaseModel):
    """One workspace this account owns - GET /clients/me/workspaces, the switcher list.
    No keys here (those are only ever shown by /clients/me and the regenerate-*-key routes,
    scoped to whichever workspace X-Workspace-Id selects)."""
    id: int
    name: str
    display_name: Optional[str] = None
    plan: str
    is_active: bool
    created_at: datetime
    read_only: bool = Field(default=False, description="A demo workspace: it can be viewed, nothing in it can be changed.")


class AccountDeletion(BaseModel):
    confirmation: str = Field(min_length=1, max_length=320, description="The account's e-mail address, typed again - proof the deletion is deliberate, not a stray call.", examples=["jane@example.com"])


class WorkspaceRename(BaseModel):
    display_name: str = Field(min_length=1, max_length=200, description="The name shown for the workspace (whitespace around it is trimmed). The technical `name` never changes.", examples=["Acme Store"])

    @field_validator("display_name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        value = _single_line(value)
        if not value:
            raise ValueError("Workspace name cannot be blank")
        return value


class CatalogIndex(BaseModel):
    """One index of the workspace = one catalog namespace (product_type): its own items, its
    own trained model. Indexes have no separate lifecycle - one appears as soon as a data
    source or an item push writes into a new product_type."""
    name: str = Field(description="The index name - the product_type / data_product_type used everywhere else in this API. Never changes.")
    label: Optional[str] = Field(default=None, description="The catalog's name as people read it (\"Chaussures de running\"), set in the console. Null: shown as `name`.")
    product_count: int
    data_source_count: int
    last_updated_at: Optional[datetime] = Field(default=None, description="When a product of this catalog was last added or changed, whatever wrote it (a connector, a file, the API, the console). Null while it is empty.")


class CatalogCharacteristic(BaseModel):
    name: str = Field(description="A key of the items' `properties`.")
    kind: str = Field(description="'text' (the same value or not), 'list' (the values in common) or 'number' (how close).")
    filled: int = Field(description="How many items have it.")
    distinct: int = Field(description="How many different values it takes.")
    examples: List[str] = Field(description="Its commonest values.")
    issue: Optional[str] = Field(default=None, description="Why counting it would change little: 'unique' (hardly two items share a value), 'same' (they all have the same one), 'missing' (no item has it any more). Null: it tells items apart.")
    weight: float = Field(description="0: doesn't count. 0.5: counts a little. 1: counts. 3: counts as much as the texts, which weigh 3.")


class CatalogSimilarity(BaseModel):
    editable: bool = Field(description="Whether the plan lets this workspace choose (Pro).")
    item_count: int
    max_active: int
    characteristics: List[CatalogCharacteristic]


class CatalogSimilarityUpdate(BaseModel):
    weights: dict[str, float] = Field(description="{characteristic: 0, 0.5, 1 or 3} - the whole choice: one left out doesn't count.", examples=[{"aircraft": 3, "difficulty": 1}])


class CatalogSimilarityPreviewRequest(CatalogSimilarityUpdate):
    item_id: str = Field(min_length=1, max_length=255, description="The item to find similar ones for.")


class SimilarItemPreview(BaseModel):
    item_id: str
    title: Optional[str] = None
    image: Optional[str] = None
    shared: List[str] = Field(description="The characteristics counted that it has in common with the item.")


class CatalogSimilarityPreview(BaseModel):
    current: List[SimilarItemPreview] = Field(description="The most similar items as ranked today.")
    tried: List[SimilarItemPreview] = Field(description="The most similar items with the weights sent. Nothing is saved.")


class SiteSeen(BaseModel):
    origin: str = Field(description="Scheme, host and port of a page that called LIKYLY with this workspace's keys.")
    first_seen_at: datetime
    last_seen_at: datetime
    development: bool = Field(description="localhost, a .local / .test host, a tunnel: a developer's copy, not the live site.")


class IntegrationSeen(BaseModel):
    agent: str = Field(description="The SDK, plugin or tool: `typescript`, `php`, `wordpress`, `wizard`, `mcp`...")
    version: Optional[str] = None
    platform: Optional[str] = None
    first_seen_at: datetime
    last_seen_at: datetime


class SiteConnectionStatus(BaseModel):
    """Which sites and tools call LIKYLY for this workspace - what "Connexion au site" shows."""
    sites: List[SiteSeen]
    integrations: List[IntegrationSeen]


class CatalogCreate(BaseModel):
    """A new, empty catalog - its connector or its first items fill it afterwards."""
    label: str = Field(min_length=1, max_length=120, description="The catalog's name as people read it.")
    name: Optional[str] = Field(default=None, min_length=1, max_length=64, pattern=r'^[a-zA-Z0-9_-]+$', description="Its identifier (product_type) in the API calls. Derived from `label` when left out. Never changes afterwards.")


class CatalogRename(BaseModel):
    label: str = Field(min_length=1, max_length=120)


class ClientUsageSummary(BaseModel):
    """Account-wide (not per-product_type) quota numbers for the self-service dashboard -
    separate from ModelStatus, which is inherently scoped to one product_type. Backs the
    workspace view: how many catalogs/products this account has connected/pushed, and how
    many its plan allows - free is 50 orders a month / 1 catalog / 1 data source, Pro raises
    them. `order_count` is the orders sent to LIKYLY this calendar month (UTC), test orders
    (properties.test) left out; past `order_limit` nothing is cut, Pro is just needed."""
    plan: str
    product_count: int
    product_limit: Optional[int] = None
    index_count: int
    index_limit: Optional[int] = None
    data_source_count: int
    data_source_limit: Optional[int] = None
    order_count: int = 0
    confirmed_order_count: int = Field(default=0, description="Of `order_count`, the orders the store's server sent (secret key); the others were only declared by a browser (public key).")
    order_limit: Optional[int] = None


# --- Plan upgrade request ----------------------------------------------------------------
# Answers are closed lists (ranges, stages) rather than free text wherever possible: easier to
# fill in, and comparable across requests. The human labels used in the notification email live
# in upgrade_requests.py, next to the code that renders it.

UpgradeSector = Literal["ecommerce", "media", "saas", "marketplace", "culture_leisure", "travel", "other"]
UpgradeCatalogSize = Literal["lt_1k", "1k_10k", "10k_100k", "100k_1m", "gt_1m"]
UpgradeIndexesNeeded = Literal["1", "2_5", "6_10", "gt_10"]
UpgradeMonthlyVisitors = Literal["lt_10k", "10k_100k", "100k_1m", "gt_1m", "unknown"]
UpgradeSyncFrequency = Literal["daily", "hourly", "near_realtime", "unsure"]
UpgradeMaturity = Literal["prototype", "preproduction", "production_early", "production_established"]
UpgradeGoLive = Literal["asap", "lt_1m", "1_3m", "gt_3m", "exploring"]
UpgradeCurrentSolution = Literal["none", "in_house", "third_party"]
# The offers of the website's /offres page (likyly-website: src/lib/offers.ts). "unsure": not decided yet.
UpgradeOffer = Literal["pro", "pro_assisted", "unsure"]
UpgradeBillingPeriod = Literal["monthly", "yearly", "unsure"]
# Where a custom development would be done: the shop or site builder, or the project's own code.
UpgradeCustomPlatform = Literal["shopify", "wordpress", "prestashop", "magento", "code", "other"]


class UpgradeRequestCreate(BaseModel):
    """The plan upgrade form. There is no online payment yet: submitting this records the request
    and emails the team, who get back to the account's email address. Only who is asking is
    required (company, sector, name, consent); everything about the site and the need is optional -
    a blank answer is stored as null and shown as "not provided" in the email."""
    company_name: str = Field(min_length=1, max_length=200, examples=["Acme Store"])
    activity_sector: UpgradeSector
    contact_first_name: str = Field(min_length=1, max_length=100)
    contact_last_name: str = Field(min_length=1, max_length=100)
    consent: bool = Field(description="Must be true: agrees to be contacted about this request.")

    offer: UpgradeOffer = Field(default="pro", description="The offer asked for: Pro, or Pro with the installation done together on a call.")
    billing_period: Optional[UpgradeBillingPeriod] = Field(default=None, description="Monthly or yearly payment.")
    custom_development: bool = Field(default=False, description="Also asks for a custom recommendation development, quoted separately.")
    custom_platform: Optional[UpgradeCustomPlatform] = Field(default=None, description="Where the custom development would be done.")
    custom_project: Optional[str] = Field(default=None, max_length=2000, description="What to develop. Required with `custom_development`.")

    contact_role: Optional[str] = Field(default=None, max_length=200)
    website_url: Optional[str] = Field(default=None, max_length=500, description="The site or app this would run on. `https://` is added when omitted.", examples=["https://acme-store.example"])
    activity_description: Optional[str] = Field(default=None, max_length=1000, description="What the company does, in a few words.")
    catalog_size: Optional[UpgradeCatalogSize] = Field(default=None, description="Items the catalog(s) would hold.")
    indexes_needed: Optional[UpgradeIndexesNeeded] = Field(default=None, description="Separate catalogs wanted.")
    monthly_visitors: Optional[UpgradeMonthlyVisitors] = Field(default=None, description="Monthly visitors of the site or app.")
    sync_frequency: Optional[UpgradeSyncFrequency] = Field(default=None, description="How often the catalog should be refreshed.")
    maturity: Optional[UpgradeMaturity] = Field(default=None, description="Where the site or app is at.")
    go_live: Optional[UpgradeGoLive] = Field(default=None, description="When recommendations should be live.")
    current_solution: Optional[UpgradeCurrentSolution] = Field(default=None, description="What recommends products today.")
    message: Optional[str] = Field(default=None, max_length=2000, description="Anything else worth knowing.")

    @field_validator("catalog_size", "indexes_needed", "monthly_visitors", "sync_frequency", "maturity", "go_live", "current_solution", "billing_period", "custom_platform", mode="before")
    @classmethod
    def _blank_choice_is_no_answer(cls, value: Any) -> Any:
        return None if value == "" else value

    @field_validator("company_name", "contact_first_name", "contact_last_name", "contact_role")
    @classmethod
    def _one_line(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = _single_line(value)
        return value or None

    @field_validator("company_name", "contact_first_name", "contact_last_name")
    @classmethod
    def _not_blank(cls, value: Optional[str]) -> str:
        if not value:
            raise ValueError("Cannot be blank")
        return value

    @field_validator("activity_description", "message", "custom_project")
    @classmethod
    def _multi_line(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = "".join(ch for ch in value if ch in "\n\t" or ch.isprintable()).strip()
        return cleaned or None

    @field_validator("website_url")
    @classmethod
    def _valid_url(cls, value: Optional[str]) -> Optional[str]:
        from urllib.parse import urlparse
        if value is None or not value.strip():
            return None
        value = value.strip()
        if "://" not in value:
            value = f"https://{value}"
        parts = urlparse(value)
        if parts.scheme not in ("http", "https") or not parts.netloc or any(ch.isspace() for ch in value) or "." not in parts.netloc:
            raise ValueError("Must be a valid website address, e.g. https://example.com")
        return value

    @field_validator("consent")
    @classmethod
    def _must_consent(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Consent is required to be contacted about this request")
        return value

    @model_validator(mode="after")
    def _custom_development_is_described(self) -> "UpgradeRequestCreate":
        if self.custom_development and not self.custom_project:
            raise ValueError("Describe the custom development you need")
        if not self.custom_development:  # an answer left behind by an unticked box is not an answer
            self.custom_platform = self.custom_project = None
        return self


class UpgradeRequestReceived(BaseModel):
    id: int
    created_at: datetime


class PlanLimits(BaseModel):
    """What one plan allows. `null` = no cap."""
    plan: str
    index_limit: Optional[int] = None
    data_source_limit: Optional[int] = None
    product_limit: Optional[int] = Field(default=None, description="Products the workspace may hold, all its catalogs together. An account opened before 2026-12-20 keeps the 50,000 it signed up with (see `limits` / `usage`).")
    monthly_order_limit: Optional[int] = Field(default=None, description="Orders per calendar month this plan is for. Soft: past it nothing is cut.")
    manual_sync_daily_limit: Optional[int] = Field(default=None, description="Catalog synchronizations per day, per data source.")
    manual_training_daily_limit: Optional[int] = Field(default=None, description="Manual model trainings per day, per index.")
    auto_retrain_daily_limit: Optional[int] = None
    workspace_limit: Optional[int] = Field(default=None, description="Workspaces this account may own.")
    analytics_window_days: Optional[int] = Field(default=None, description="Longest performance-dashboard window this plan can request.")
    analytics_detail: bool = Field(default=False, description="Whether the trend/by-placement/revenue breakdown is available (GET .../analytics/detail).")


class ClientAdminView(BaseModel):
    id: int
    name: str
    # Sourced from the Supabase session JWT at each self-service login (see
    # get_or_create_my_client) - null for manually-provisioned clients, which have no
    # linked Supabase account.
    contact_email: Optional[str] = None
    is_active: bool
    created_at: datetime
    last_used_at: Optional[datetime] = None
    is_self_service: bool
    has_secret_key: bool
    secret_key_rotated_at: Optional[datetime] = None
    has_public_key: bool
    public_key_rotated_at: Optional[datetime] = None
    total_requests: int
    plan: str
    # Back-office extras (GET /admin/clients and /admin/clients/{id}).
    display_name: Optional[str] = None
    supabase_user_id: Optional[str] = None
    requests_30d: int = 0
    item_count: int = 0
    catalog_count: int = 0
    data_source_count: int = 0
    placement_count: int = 0
    integrations: List[str] = Field(default_factory=list, description="Agents seen (typescript, php, wordpress, wizard...), most recent first")
    shopify_shop: Optional[str] = Field(None, description="The Shopify shop tied to this workspace by the LIKYLY app for Shopify")


class AdminDayCount(BaseModel):
    date: date
    requests: int


class AdminWeekCount(BaseModel):
    week: date
    workspaces: int


class AdminPlanCount(BaseModel):
    plan: str
    workspaces: int


class AdminIntegrationCount(BaseModel):
    agent: str
    kind: str = Field(description="sdk, cms or tool")
    workspaces: int
    last_seen_at: Optional[datetime] = None


class AdminDataSourceTypeCount(BaseModel):
    type: str
    sources: int


class AdminWorkspaceBrief(BaseModel):
    id: int
    name: str
    contact_email: Optional[str] = None
    plan: str
    requests: Optional[int] = None
    created_at: Optional[datetime] = None
    last_used_at: Optional[datetime] = None


class AdminUpgradeRequest(BaseModel):
    id: int
    client_id: int
    client_name: str
    contact_email: Optional[str] = None
    plan: str
    payload: dict
    created_at: datetime
    emailed_at: Optional[datetime] = None
    email_error: Optional[str] = None


class AdminOverview(BaseModel):
    accounts: int
    workspaces: int
    active_workspaces: int
    new_workspaces_7d: int
    new_workspaces_30d: int
    used_workspaces_7d: int
    used_workspaces_30d: int
    stalled_workspaces: int = Field(description="Created more than 2 days ago, never called the API")
    workspaces_with_catalog: int
    items: int
    events_30d: int
    recommendations_30d: int
    requests_today: int
    requests_7d: int
    requests_30d: int
    upgrade_requests_30d: int
    plans: List[AdminPlanCount]
    requests_by_day: List[AdminDayCount]
    signups_by_week: List[AdminWeekCount]
    integrations: List[AdminIntegrationCount]
    data_source_types: List[AdminDataSourceTypeCount]
    top_workspaces_30d: List[AdminWorkspaceBrief]
    latest_workspaces: List[AdminWorkspaceBrief]
    latest_upgrade_requests: List[AdminUpgradeRequest]


class AdminCatalog(BaseModel):
    catalog: str
    items: int
    items_with_embedding: int
    users: int
    events: int
    events_30d: int
    last_item_update: Optional[datetime] = None
    model_trained_at: Optional[datetime] = None


class AdminEventCount(BaseModel):
    event_type: str
    events: int


class AdminDataSource(BaseModel):
    id: int
    name: str
    type: str
    catalog: str
    sync_mode: str
    schedule: Optional[str] = None
    status: str
    last_sync_at: Optional[datetime] = None
    last_success_at: Optional[datetime] = None
    last_error: Optional[str] = None
    created_at: datetime


class AdminPlacement(BaseModel):
    slug: str
    name: str
    context_type: str
    catalog: Optional[str] = None
    strategy: str
    enabled: bool
    updated_at: Optional[datetime] = None


class AdminIntegration(BaseModel):
    agent: str
    kind: str = Field(description="sdk, cms or tool")
    version: Optional[str] = None
    platform: Optional[str] = None
    user_agent: Optional[str] = None
    first_seen_at: datetime
    last_seen_at: datetime


class AdminIntegrationRow(AdminIntegration):
    client_id: int
    client_name: str
    contact_email: Optional[str] = None


class RetentionCounts(BaseModel):
    interactions: int = Field(..., description="Events older than the retention period")
    recommendations: int = Field(..., description="Recommendation traces older than the retention period")
    users: int = Field(..., description="Signed-in customers with nothing left within the retention period")
    audits: int = Field(..., description="Site audits (www.likyly.com/audit) whose last contact is older than the retention period")


class RetentionRun(BaseModel):
    id: int
    trigger: Literal["daily", "manual"]
    triggered_by: Optional[str] = None
    status: Literal["running", "succeeded", "failed"]
    started_at: datetime
    finished_at: Optional[datetime] = None
    interactions: Optional[int] = None
    recommendations: Optional[int] = None
    users: Optional[int] = None
    audits: Optional[int] = None
    error: Optional[str] = None


class RetentionStatus(BaseModel):
    retention_months: int = Field(..., description="Visitor data is deleted once older than this")
    daily_enabled: bool = Field(..., description="Whether the daily purge runs (LIKYLY_RETENTION_PURGE is not 'off')")
    next_run_at: Optional[datetime] = Field(None, description="When the daily purge runs next (checked hourly); null when it is off")
    last_success_at: Optional[datetime] = None
    expired_now: RetentionCounts = Field(..., description="What a purge would delete right now")
    runs: List[RetentionRun] = Field(..., description="The latest runs, newest first")


class AdminSiblingWorkspace(BaseModel):
    id: int
    name: str
    plan: str
    created_at: datetime


class AdminClientInsights(BaseModel):
    catalogs: List[AdminCatalog]
    events_by_type_30d: List[AdminEventCount]
    recommendations_served_30d: int
    last_recommendation_at: Optional[datetime] = None
    data_sources: List[AdminDataSource]
    placements: List[AdminPlacement]
    integrations: List[AdminIntegration]
    developer_keys: int
    upgrade_requests: List[AdminUpgradeRequest]
    owner_supabase_user_id: Optional[str] = None
    other_workspaces: List[AdminSiblingWorkspace]


class AdminOwnedWorkspace(BaseModel):
    id: int
    name: str
    plan: str
    is_active: bool
    last_used_at: Optional[datetime] = None
    item_count: int


class AdminUser(BaseModel):
    id: str
    email: Optional[str] = None
    created_at: Optional[datetime] = None
    last_sign_in_at: Optional[datetime] = None
    email_confirmed: bool
    providers: List[str]
    is_admin: bool
    mfa_enabled: bool
    locale: Optional[str] = None
    workspaces: List[AdminOwnedWorkspace]


class DailyUsage(BaseModel):
    date: datetime
    request_count: int


class ClientRename(BaseModel):
    name: Optional[str] = None
    # "free", "pro", "pro_max" or "unlimited" - see VALID_PLANS in db.py. Optional so a plain rename
    # doesn't need to resend the current plan.
    plan: Optional[str] = None


class EventType(BaseModel):
    event_type: str
    label: str
    # "faible"/"moyen"/"fort" - see EVENT_TIER_WEIGHTS in db.py. The tenant only ever
    # picks a tier, never a raw weight - weight is included here purely for transparency
    # (e.g. a technical integrator inspecting the API), not meant to be edited directly.
    tier: str
    weight: float
    created_at: datetime


class EventTypeCreate(BaseModel):
    event_type: str
    label: str
    tier: str


class EventTypeUpdate(BaseModel):
    label: Optional[str] = None
    tier: Optional[str] = None


class ImportRowError(BaseModel):
    row: int
    message: str


class ImportSummary(BaseModel):
    """Returned by every /clients/me/import/* endpoint - a bad row (missing required
    column, unparseable value) is skipped and reported, not fatal to the whole import,
    since a non-technical tenant's first CSV export will rarely be perfectly clean."""
    rows_total: int
    rows_ok: int
    errors: List[ImportRowError]


# ---------------------------------------------------------------------------
# Developer keys - a third credential kind for tenant-scoped tooling (Claude Code, Codex),
# distinct from the secret/public keys - see ALLOWED_SCOPES in db.py.
# ---------------------------------------------------------------------------

class OAuthGrantRequest(BaseModel):
    access: Literal["read", "write"] = Field(default="write", description="\"read\": the assistant sees catalogs, placements and figures. \"write\": it may also connect catalogs and change placements.")


class UserTokenPolicy(BaseModel):
    """Signed user ids (see POST /getRec's user_token): with the public key, a call naming a user
    is answered for that user only with a valid user_token once `enforced` - automatically from
    the first valid one received (`signed_since`), or right away when `required`."""
    required: bool = Field(description="Asked for in the console, before any signed call came in.")
    signed_since: Optional[datetime] = Field(default=None, description="When this workspace's integration first sent a valid user_token.")
    enforced: bool = Field(description="Unsigned user ids sent with the public key are ignored (the visitor is treated as anonymous).")


class UserTokenPolicyUpdate(BaseModel):
    required: bool


class SitePublicKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200, examples=["shop.example.com"], description="Which site or project uses it - shown in the console.")


class SitePublicKey(BaseModel):
    id: int
    name: str
    key_hint: Optional[str] = Field(default=None, description="Non-secret preview, e.g. `pk_Ab3x…9QpL`.")
    public_key: Optional[str] = Field(default=None, description="The key itself - public by design (it ships in a site's pages), so it is kept and listed. Null for a revoked key, and for keys created before values were kept.")
    created_at: datetime
    last_used_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None


class SitePublicKeyCreated(SitePublicKey):
    public_key: str = Field(description="Shown once - store it now, it can't be retrieved again. Public: safe in browser code.")


class WorkspaceKeyCreate(BaseModel):
    kind: Literal["public", "secret"] = Field(description="`public`: in a site's pages (recommendations and events). `secret`: on a server only (catalog, users, training).")
    name: str = Field(min_length=1, max_length=200, examples=["Production"], description="Whatever tells the keys apart: production, staging, a site...")


class WorkspaceKeyRename(BaseModel):
    name: str = Field(min_length=1, max_length=200, examples=["Staging"])


class WorkspaceKey(BaseModel):
    id: str = Field(description="`workspace` for the key the workspace was created with, else the key's number.")
    kind: Literal["public", "secret"]
    name: Optional[str] = Field(default=None, description="Null: the workspace's own key, never named - the console calls it Public key / Secret key.")
    key_hint: Optional[str] = Field(default=None, description="Non-secret preview, e.g. `pk_Ab3x…9QpL`.")
    value: Optional[str] = Field(default=None, description="The key itself, for a public key made since values are kept (public by design). Never for a secret key.")
    created_at: datetime
    last_used_at: Optional[datetime] = None


class WorkspaceKeys(BaseModel):
    public: List[WorkspaceKey]
    secret: List[WorkspaceKey]
    max_per_kind: int = Field(description="How many keys of each kind a workspace may hold.")


class WorkspaceKeyCreated(WorkspaceKey):
    key: str = Field(description="The new key. A secret key is shown only here: store it now.")


class DeveloperKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200, examples=["Claude Code - data sources"])
    scopes: List[str] = Field(
        min_length=1,
        description="e.g. sources:read, sources:write - see GET /data-sources/types' sibling docs for the full vocabulary. Unknown scopes are silently dropped.",
        examples=[["sources:read", "sources:write"]],
    )


class DeveloperKey(BaseModel):
    id: int
    name: str
    key_hint: Optional[str] = Field(default=None, description="Non-secret preview, e.g. `lk_Ab3x…9QpL`. Null for keys issued before previews existed.")
    scopes: List[str]
    created_at: datetime
    last_used_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None


class DeveloperKeyCreated(DeveloperKey):
    key: str = Field(description="Shown once - store it now, it can't be retrieved again.")


# ---------------------------------------------------------------------------
# Data sources - see application/utils/connectors and application/utils/sync_engine.
# ---------------------------------------------------------------------------

class SourceTypeOut(BaseModel):
    id: str
    label: str
    description: str
    supports_incremental: bool
    requires_credentials: bool
    fixed_sync_mode: Optional[str] = None


class DataSourceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200, examples=["Shopify catalog"])
    type: str = Field(description="One of GET /data-sources/types' ids, e.g. 'shopify', 'rest_api', 'csv_url'.", examples=["shopify"])
    product_type: str = Field(min_length=1, max_length=64, pattern=r'^[a-zA-Z0-9_-]+$', description="The catalog namespace this source writes into (data_product_type elsewhere in this API).")
    config: dict[str, Any] = Field(default_factory=dict, description="Non-secret settings - shape depends on `type` (see docs/data-sources.md).")
    credentials: Optional[dict[str, Any]] = Field(default=None, description="Secrets (access tokens, API keys) - encrypted at rest, never returned by any endpoint.")
    field_mapping: Optional[dict[str, Any]] = Field(default=None, description="Can be set later via PUT .../field-mapping instead.")
    sync_mode: Optional[str] = Field(default=None, description="'full' or 'incremental' - defaults to 'incremental' if the type supports it, else 'full'. Ignored (forced) for push-mode types (woocommerce, prestashop, webhook).")
    schedule: Optional[str] = Field(default=None, description="Reserved for a future scheduler - manual sync only for now regardless of this value.")


class DataSourceUpdate(BaseModel):
    name: Optional[str] = None
    product_type: Optional[str] = Field(default=None, min_length=1, max_length=64, pattern=r'^[a-zA-Z0-9_-]+$', description="Write into another catalog from the next sync on (an existing one, or a new one if the plan has room). The items already written stay in the old catalog.")
    config: Optional[dict[str, Any]] = None
    credentials: Optional[dict[str, Any]] = None
    sync_mode: Optional[str] = None
    schedule: Optional[str] = None


class DataSource(BaseModel):
    id: int
    name: str
    type: str
    product_type: str
    config: dict[str, Any]
    has_credentials: bool
    field_mapping: Optional[dict[str, Any]] = None
    sync_mode: str
    schedule: Optional[str] = None
    status: str
    last_sync_at: Optional[datetime] = None
    last_success_at: Optional[datetime] = None
    last_error: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    @field_validator("config", mode="before")
    @classmethod
    def _hide_upload_path(cls, value: Any) -> Any:
        """A csv_upload source's file is on LIKYLY's disk: say that it is there, never where."""
        if isinstance(value, dict) and "file_path" in value:
            value = {k: v for k, v in value.items() if k != "file_path"}
            value["file_uploaded"] = True
        return value


class DataSourceCreated(DataSource):
    push_secret: Optional[str] = Field(default=None, description="Only present for push-mode types (woocommerce, prestashop, webhook) - shown once, configure the upstream system with it.")


class ConnectionTestRequest(BaseModel):
    credentials: Optional[dict[str, Any]] = Field(default=None, description="Candidate credentials to try instead of the stored ones. Nothing is saved: PATCH the source once the test passes.")
    config: Optional[dict[str, Any]] = Field(default=None, description="Config keys to try on top of the stored config (merged shallowly). Nothing is saved.")


class ConnectionTestResultOut(BaseModel):
    ok: bool
    message: str
    detail: Optional[dict[str, Any]] = None


class PreviewResultOut(BaseModel):
    sample: List[dict[str, Any]]
    detected_fields: List[str]
    suggested_mapping: dict[str, Any]


class FieldMappingIn(BaseModel):
    mapping: dict[str, Any] = Field(
        description=(
            "external_id/title required; description, category, price, image, url, stock, "
            "updated_at optional; attributes is itself {name: path}. Each value is a field name "
            "or a dotted/bracket path (e.g. 'variants[0].price')."
        ),
        examples=[{"external_id": "id", "title": "name", "price": "variants[0].price", "image": "images[0].src"}],
    )


class FieldMappingDryRunOut(BaseModel):
    normalized_sample: List[dict[str, Any]]
    errors: List[str]


class SourceField(BaseModel):
    path: str = Field(description="What a mapping names, e.g. 'title.fr' or 'variants[0].price'.")
    example: str = Field(description="Its value in one of the source's first items, shortened.")


class SourceFieldsOut(BaseModel):
    mapping: dict[str, Any] = Field(description="The mapping in force, the connector's defaults included.")
    readable: bool = Field(description="False for a push source (webhook, WooCommerce): LIKYLY has nothing to read.")
    fields: List[SourceField] = Field(default_factory=list, description="The fields found in the source's first items.")
    error: Optional[str] = Field(default=None, description="Why the source couldn't be read, when it couldn't.")


class SyncTriggerRequest(BaseModel):
    mode: str = Field(default="incremental", description="'full' or 'incremental'. Falls back to 'full' if the source doesn't support incremental.")


class SyncRunChangeCounts(BaseModel):
    added: int = 0
    updated: int = 0
    removed: int = 0
    rejected: int = 0


class SyncRun(BaseModel):
    id: int
    data_source_id: int
    mode: str
    status: str
    started_at: datetime
    finished_at: Optional[datetime] = None
    items_fetched: int
    items_upserted: int
    items_deleted: int
    items_failed: int
    error_summary: Optional[str] = None
    changes: Optional[SyncRunChangeCounts] = Field(default=None, description="The breakdown of the run's change log - null for a run from before the log existed (2026-12-12).")


class SyncChange(BaseModel):
    """One product a sync run changed. Unchanged products leave no entry."""
    external_id: str = Field(description="Your own item id.")
    title: Optional[str] = None
    action: str = Field(description="`added`, `updated`, `removed` or `rejected`.")
    fields: List[str] = Field(default_factory=list, description="`updated`: the fields that changed (`title`, `description`, `price`, `stock`, or a property's own key).")
    message: Optional[str] = Field(default=None, description="`rejected`: why the catalog refused it.")


class CatalogStats(BaseModel):
    data_source_id: int
    product_type: str
    item_count: int
    last_item_write_at: Optional[datetime] = None
    last_sync: Optional[SyncRun] = None


class PushSecretIssued(BaseModel):
    push_secret: str = Field(description="Shown once - configure the upstream system's webhook with it, it can't be retrieved again.")


class PushPayload(BaseModel):
    """Body of POST /data-sources/{id}/push - the webhook/generic push ingress."""
    items: List[dict[str, Any]] = Field(default_factory=list, max_length=MAX_BATCH_SIZE)
    deleted_ids: List[str] = Field(default_factory=list, max_length=MAX_BATCH_SIZE)


# ---------------------------------------------------------------------------
# Placements - an orchestration layer over the recommendation strategies above (content,
# session, collaborative, hybrid, popular, or "auto" - recommend_auto's own signal-based
# selection). See application/api/placement_engine.py and docs/placements.md.
# ---------------------------------------------------------------------------

# "personalized": the visitor, never the page - collaborative for a known customer with a trained
# model, else what this visitor (signed in or not) viewed, else popular; the current item is
# never the anchor (a "Recommended for you" on a product page doesn't turn into "similar").
PlacementStrategy = Literal["auto", "personalized", "content", "session", "collaborative", "hybrid", "popular", "also_bought"]
PlacementFallbackStrategy = Literal["content", "session", "collaborative", "hybrid", "popular", "also_bought", "auto", "personalized"]
PlacementContextType = Literal[
    "product_page", "listing_page", "category_page", "homepage", "cart", "account",
    "content_page", "custom",
]
PlacementAudience = Literal["all", "anonymous", "identified"]
PlacementSignalName = Literal[
    "current_item_id", "category_id", "collection_id", "user_id", "anonymous_id",
    "session_id", "cart_item_ids", "locale", "custom_context",
]


class PlacementSignals(BaseModel):
    """Which context keys this placement consumes. Every context key is optional to send
    unless it's listed in `required` - a /recommend or /preview call missing one is rejected
    (422) / reported in `errors` before any strategy runs."""
    required: List[PlacementSignalName] = Field(default_factory=list)
    optional: List[PlacementSignalName] = Field(default_factory=list)


class PlacementAttributeRule(BaseModel):
    attribute: str = Field(description="An item properties key, e.g. 'brand', 'category'.")
    values: List[Any] = Field(min_length=1)


class PlacementFilters(BaseModel):
    """Attribute-based inclusion rules - see application/api/placement_filters.py. A
    category_id in the request context implicitly scopes results to it when category_in
    isn't set here."""
    category_in: Optional[List[str]] = None
    category_not_in: Optional[List[str]] = None
    in_stock_only: bool = Field(default=False, description="Only filters items that actually have a `stock` or `in_stock` property - never excludes an item for lacking one.")
    include_attributes: List[PlacementAttributeRule] = Field(default_factory=list)
    exclude_attributes: List[PlacementAttributeRule] = Field(default_factory=list)


class PlacementBusinessRules(BaseModel):
    exclude_current_item: bool = Field(default=True, description="Never recommend the item named in context.current_item_id back to itself.")
    exclude_cart_items: bool = Field(default=False, description="Never recommend an item already in context.cart_item_ids.")
    one_per_group: bool = Field(
        default=False,
        description=(
            "One item per model: items sharing the same `group_by` property count once, in the "
            "ranked order, and the models of the current item, of the cart's items and of "
            "context.exclude_item_ids (what other blocks of the page show) are left out - their "
            "other colours or sizes are already on the page; products put forward follow the same "
            "rule. An item without the property is a model of its own."
        ),
    )
    group_by: str = Field(
        default="group_id", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$",
        description="The item property naming the model (`group_id` by default). `title` groups items with the same title (case and spaces ignored).",
        examples=["group_id"],
    )
    closest_color: bool = Field(
        default=False,
        description=(
            "With one_per_group: each model is shown in its variant whose colour is closest to "
            "the current item's (CIE Lab Delta E), when both colours are known - a hex code or a "
            "colour name in English, French, Spanish, Italian or German."
        ),
    )
    color_attribute: str = Field(
        default="color", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$",
        description="The item property holding the colour (`color` by default; `color_hex` is read too).",
        examples=["color"],
    )
    pinned_item_ids: List[str] = Field(
        default_factory=list, max_length=12,
        description=(
            "Products the merchant puts forward: shown first, in this order, before what LIKYLY "
            "chose - when they pass the same filters and rules (in stock, not the current item, "
            "not in the cart, not already bought by the visitor). Up to 12; an id not in the "
            "catalog is skipped."
        ),
        examples=[["SKU-42", "SKU-7"]],
    )
    excluded_item_ids: List[str] = Field(
        default_factory=list, max_length=500,
        description=(
            "Products this placement never shows (a gift card, a sample, a product the merchant "
            "doesn't want pushed) - whatever the strategy ranks, pinned ones included. Up to 500."
        ),
        examples=[["GIFT-CARD", "SAMPLE-1"]],
    )
    exclude_purchased_items: bool = Field(default=True, description="Never recommend an item the signed-in visitor (context.user_id) has already bought. Set it to false for products bought again and again (consumables, refills).")
    unknown_current_item: Literal["empty", "popular"] = Field(
        default="empty",
        description=(
            "On a product page (context_type product_page, or current_item_id required), when "
            "context.current_item_id is not in the catalog (not synced yet, refused by the plan's "
            "product limit, another catalog's id): 'empty' (default) returns no items "
            "(strategy_used 'none') rather than the most popular items, unrelated to the page; "
            "'popular' shows those."
        ),
    )


class PlacementCreate(BaseModel):
    slug: str = Field(min_length=1, max_length=128, pattern=r'^[a-zA-Z0-9_-]+$', examples=["pdp-related"])
    name: str = Field(min_length=1, max_length=200, examples=["Related products (PDP)"])
    context_type: PlacementContextType = "custom"
    product_type: Optional[str] = Field(default=None, min_length=1, max_length=64, pattern=r'^[a-zA-Z0-9_-]+$', description="Catalog namespace to recommend from - omit it when this account has a single catalog.")
    limit: int = Field(default=10, ge=1, le=100)
    audience: PlacementAudience = "all"
    strategy: PlacementStrategy = "auto"
    signals: PlacementSignals = Field(default_factory=PlacementSignals)
    fallback_strategy: Optional[PlacementFallbackStrategy] = Field(default=None, description="Tried if `strategy` returns no results. 'popular' is always the final safety net regardless of this.")
    filters: PlacementFilters = Field(default_factory=PlacementFilters)
    business_rules: PlacementBusinessRules = Field(default_factory=PlacementBusinessRules)
    tracking_configuration: dict[str, Any] = Field(default_factory=dict, description="Reserved for a future placement-level tracking override.")
    enabled: bool = True

    model_config = ConfigDict(json_schema_extra={"examples": [{
        "slug": "pdp-related", "name": "Related products (PDP)", "context_type": "product_page",
        "limit": 4, "strategy": "auto", "signals": {"required": ["current_item_id"], "optional": ["session_id", "user_id"]},
        "business_rules": {"exclude_current_item": True},
    }]})


class PlacementUpdate(BaseModel):
    name: Optional[str] = None
    context_type: Optional[PlacementContextType] = None
    product_type: Optional[str] = Field(default=None, min_length=1, max_length=64, pattern=r'^[a-zA-Z0-9_-]+$')
    limit: Optional[int] = Field(default=None, ge=1, le=100)
    audience: Optional[PlacementAudience] = None
    strategy: Optional[PlacementStrategy] = None
    signals: Optional[PlacementSignals] = None
    fallback_strategy: Optional[PlacementFallbackStrategy] = None
    filters: Optional[PlacementFilters] = None
    business_rules: Optional[PlacementBusinessRules] = None
    tracking_configuration: Optional[dict[str, Any]] = None
    enabled: Optional[bool] = None


class Placement(BaseModel):
    slug: str
    name: str
    context_type: PlacementContextType
    product_type: Optional[str] = None
    limit: int
    audience: PlacementAudience
    strategy: PlacementStrategy
    signals: PlacementSignals
    fallback_strategy: Optional[PlacementFallbackStrategy] = None
    filters: PlacementFilters
    business_rules: PlacementBusinessRules
    tracking_configuration: dict[str, Any]
    enabled: bool
    version: int
    created_at: datetime
    updated_at: datetime


class PlacementContext(BaseModel):
    """Every field optional unless the placement's own `signals.required` names it - see
    GET /placements/{slug}/requirements."""
    current_item_id: Optional[ExternalId] = Field(default=None, description="The product/article/listing currently being viewed.")
    category_id: Optional[str] = None
    collection_id: Optional[str] = None
    user_id: Optional[ExternalId] = Field(default=None, description="Identified visitor.")
    user_token: Optional[str] = Field(default=None, max_length=128, description="With the public key, the signature of `user_id` your server computed: HMAC-SHA256 of user_id, keyed with the SHA-256 (hex) of your secret key - the SDKs' signUserId. Without it, a workspace whose integration signs treats the visitor as anonymous. Never needed with the secret key.", examples=["3f0c...e19a"])
    anonymous_id: Optional[str] = Field(default=None, description="Stable anonymous visitor id - used like session_id when session_id is omitted.")
    session_id: Optional[str] = Field(default=None, max_length=255, description="Anonymous browsing session.")
    cart_item_ids: List[ExternalId] = Field(default_factory=list, max_length=200)
    exclude_item_ids: List[ExternalId] = Field(
        default_factory=list, max_length=200,
        description="Products already shown on the page (by another recommendation block, a featured list...): left out of this answer, products put forward included - two blocks of one page never show the same product.",
    )
    locale: Optional[str] = None
    custom_context: dict[str, Any] = Field(default_factory=dict)


class PlacementRecommendRequest(BaseModel):
    context: PlacementContext = Field(default_factory=PlacementContext)
    limit: Optional[int] = Field(default=None, ge=1, le=100, description="Overrides the placement's own `limit` for this call.")

    model_config = ConfigDict(json_schema_extra={"examples": [
        {"context": {"current_item_id": "SKU-NIKE-001", "session_id": "sess_abc"}, "limit": 4},
    ]})


class PlacementRecommendResponse(BaseModel):
    recommendation_id: str = Field(examples=["rec_01K5Z3W8Q9M2X7T4N6V1B0C8DF"])
    placement: str = Field(examples=["pdp-related"])
    strategy_used: RecommendationStrategy
    items: List[RecommendedItem]


class PlacementPreviewRequest(BaseModel):
    context: PlacementContext = Field(default_factory=PlacementContext)
    limit: Optional[int] = Field(default=None, ge=1, le=100)


class PlacementPreviewOut(BaseModel):
    """Never writes anything (no recommendation_id minted) and never includes other users'
    data - present_records' own include_similar_users=False already keeps that out."""
    strategy_used: Optional[RecommendationStrategy] = None
    items: List[RecommendedItem] = Field(default_factory=list)
    fallback_used: bool = False
    attempted: List[str] = Field(default_factory=list)
    signals_used: dict[str, bool] = Field(default_factory=dict, description="Which context keys were actually present in the request.")
    warnings: List[str] = Field(default_factory=list)
    errors: List[str] = Field(default_factory=list, description="Non-empty only when a required signal was missing - strategy_used/items are then absent rather than wrong.")


class PlacementRequirementsOut(BaseModel):
    """Static introspection - no engine call, no context needed."""
    slug: str
    context_type: PlacementContextType
    strategy: PlacementStrategy
    fallback_strategy: Optional[PlacementFallbackStrategy] = None
    audience: PlacementAudience
    signals: PlacementSignals
    enabled: bool


# ---------------------------------------------------------------------------
# Integration validator - get_placement_health / get_tracking_requirements /
# get_recent_integration_events (MCP), backed by application/api/placement_service.py.
# ---------------------------------------------------------------------------

HealthStatus = Literal["ok", "warning", "missing"]


class PlacementHealthCheck(BaseModel):
    name: str = Field(examples=["purchases_received"])
    status: HealthStatus
    count: int
    message: str


class PlacementHealthOut(BaseModel):
    """The brief's checklist (✓ recommendations requested / ⚠ add_to_cart not received / ✗
    purchases not received, ...), as structured data - an MCP tool renders the symbols, this
    endpoint just reports facts, counted over the last `window_hours`."""
    slug: str
    window_hours: int
    overall: HealthStatus
    checks: List[PlacementHealthCheck]


class RequiredEvent(BaseModel):
    event_type: str = Field(examples=["recommendation_impression"])
    scope: Literal["placement", "catalog"] = Field(description="'placement': tagged with this placement's slug. 'catalog': store-wide, not placement-specific.")
    why: str


class TrackingRequirementsOut(BaseModel):
    """Static (no query) - which events this placement needs instrumented, and why. What
    `get_integration_recipe`'s `requiredEvents` and the `get_tracking_requirements` MCP tool
    are built from."""
    slug: str
    required_context: PlacementSignals
    required_events: List[RequiredEvent]


class RecentRecommendationCall(BaseModel):
    recommendation_id: str
    strategy: str
    item_id: Optional[str] = None
    user_id: Optional[str] = None
    session_id: Optional[str] = None
    created_at: datetime


class RecentInteraction(BaseModel):
    event_type: str
    item_id: Optional[str] = None
    session_id: Optional[str] = None
    occurred_at: datetime


class RecentIntegrationEventsOut(BaseModel):
    slug: str
    window_hours: int
    recommendation_calls: List[RecentRecommendationCall]
    interactions: List[RecentInteraction]


# ---------------------------------------------------------------------------
# Performance dashboard - GET /clients/me/analytics/*
# ---------------------------------------------------------------------------


class AnalyticsSummaryOut(BaseModel):
    """The headline numbers, on every plan (the detail - revenue, trend, per block, top products -
    is on every plan too; the plan only sets how far back: Free 30 days, Pro 90). `start`/`end`
    reflect the window the server actually used (clamped to the caller's plan), not necessarily
    what was asked for."""
    start: str
    end: str
    recommendations_served: int
    impressions: int
    clicks: int
    ctr: float


class PurchaseTrackingOut(BaseModel):
    """Whether this workspace's purchases reach LIKYLY and can be counted - on any plan, counts
    only. A purchase counts in the attributed revenue when it carries the `recommendation_id` of
    the click it came from, and adds `properties.price` (a JSON number) x `quantity`."""
    window_days: int
    purchases: int = Field(description="Purchase events received in the window.")
    attributed_purchases: int = Field(description="Of those, the ones carrying a `recommendation_id`.")
    purchases_with_price: int = Field(description="Of those, the ones whose `properties.price` is a number.")
    purchases_confirmed: int = Field(default=0, description="Of those, the ones the store's server sent (secret key) - or confirmed, when the browser sent them first.")
    purchases_browser_only: int = Field(default=0, description="Of those, the ones only a browser declared (public key), never confirmed by the store's server.")
    add_to_cart: int = Field(description="Add-to-cart events received in the window.")
    recommendation_clicks: int = Field(description="Clicks on a recommended item (carrying a `recommendation_id`) in the window.")
    last_purchase_at: Optional[datetime] = None


class AnalyticsTimeseriesPoint(BaseModel):
    date: str
    recommendations_served: int
    impressions: int
    clicks: int
    ctr: float


class AnalyticsPlacementRow(BaseModel):
    placement: str
    recommendations_served: int
    impressions: int
    clicks: int
    ctr: float


class AnalyticsRevenue(BaseModel):
    purchases: int
    revenue: float
    confirmed_purchases: int = Field(default=0, description="Of `purchases`, the ones the store's server sent (secret key: the Shopify app's order webhook, the WordPress plugin, your backend). The others were only declared by a browser, with the public key.")
    confirmed_revenue: float = Field(default=0.0, description="The revenue of `confirmed_purchases`.")


class AnalyticsTotals(BaseModel):
    """Totals over a window, with the purchases and revenue attributed to recommendations."""
    recommendations_served: int
    impressions: int
    clicks: int
    ctr: float
    purchases: int
    revenue: float


class AnalyticsPreviousTotals(AnalyticsTotals):
    """The same totals over the period just before, of the same length."""
    start: str
    end: str


class AnalyticsDetailTimeseriesPoint(AnalyticsTimeseriesPoint):
    purchases: int = 0
    revenue: float = 0.0


class AnalyticsDetailPlacementRow(AnalyticsPlacementRow):
    purchases: int = 0
    revenue: float = 0.0


class AnalyticsComparison(AnalyticsPreviousTotals):
    """The period compared with - the one just before by default, or the one starting on
    `compare_start` - with its own trend, breakdown by placement and top items, so every figure
    of the page can show its change."""
    timeseries: List[AnalyticsDetailTimeseriesPoint] = []
    by_placement: List[AnalyticsDetailPlacementRow] = []
    top_items: List["AnalyticsTopItem"] = []


class AnalyticsDetailOut(BaseModel):
    """The depth behind the summary, every plan. `placement` (when given) narrows
    totals, previous and timeseries; by_placement and top_items always cover every placement."""
    start: str
    end: str
    placement: Optional[str] = None
    totals: AnalyticsTotals
    previous: AnalyticsComparison
    timeseries: List[AnalyticsDetailTimeseriesPoint]
    by_placement: List[AnalyticsDetailPlacementRow]
    revenue: AnalyticsRevenue
    top_items: List["AnalyticsTopItem"]
    admin_view: bool = Field(default=False, description="True when the workspace's plan does not include this and it is shown because the signed-in user is a LIKYLY admin.")


# ---------------------------------------------------------------------------
# Key-authenticated performance analytics - GET /analytics/* (analytics.py)
# Same numbers as the console's /clients/me/analytics/*, for an integration that only holds
# the secret key (or a developer key with `analytics:read`) - e.g. the WordPress plugin.
# ---------------------------------------------------------------------------


class AnalyticsWindow(BaseModel):
    """The period a /analytics/* answer covers - always the one the server actually used,
    after clamping the requested `start`/`end` to the account's plan."""
    start: str = Field(description="First day included (YYYY-MM-DD, UTC).", examples=["2026-11-02"])
    end: str = Field(description="Last day included (YYYY-MM-DD, UTC).", examples=["2026-11-08"])
    plan: str = Field(description="The account's plan: `free`, `pro` or `unlimited`.", examples=["free"])
    window_days: int = Field(description="Number of days in [start, end], both included.", examples=[7])
    max_window_days: Optional[int] = Field(default=None, description="Longest window this plan may request (`null` = no cap). A longer request is shortened from its start.", examples=[7])


class AnalyticsKeySummaryOut(AnalyticsWindow):
    """Totals over the window - available on every plan."""
    recommendations_served: int = Field(description="Recommendation calls answered (each call counts once, whatever the number of items).")
    impressions: int = Field(description="`impression` events received.")
    clicks: int = Field(description="`click` events received.")
    ctr: float = Field(description="clicks / impressions (0 when there was no impression).")


class AnalyticsPlacementPerformanceRow(AnalyticsPlacementRow):
    """One recommendation block (placement). Impressions and clicks are counted on the events'
    `placement`; purchases and revenue are those carrying a `recommendation_id`, credited to
    the placement that recommendation was served for (or the purchase's own `placement`)."""
    purchases: int = Field(description="Purchases attributed to a recommendation of this placement.")
    revenue: float = Field(description="Sum of `properties.price` x `quantity` of those purchases (currency as sent in your events).")


class AnalyticsPlacementsOut(AnalyticsWindow):
    """Per-placement breakdown - available on every plan."""
    currency: Optional[str] = Field(default=None, description="Currency of the revenue figures: the `properties.currency` the attributed purchases send (e.g. \"USD\"), when they all send the same one. null when they send none or several - LIKYLY converts nothing.")
    placements: List[AnalyticsPlacementPerformanceRow]


class AnalyticsKeyDetailOut(AnalyticsWindow):
    """Day-by-day trend and total attributed revenue - every plan."""
    currency: Optional[str] = Field(default=None, description="Currency of the revenue figures: the `properties.currency` the attributed purchases send (e.g. \"USD\"), when they all send the same one. null when they send none or several - LIKYLY converts nothing.")
    timeseries: List[AnalyticsDetailTimeseriesPoint] = Field(description="One point per day that had any activity or any attributed purchase, with that day's attributed purchases and revenue.")
    revenue: AnalyticsRevenue = Field(description="Purchases carrying a `recommendation_id`, and their `properties.price` x `quantity` total.")


class AnalyticsTopItem(BaseModel):
    """How one item performed when it was recommended."""
    item_id: str = Field(description="Your own item id.", examples=["SKU-NIKE-001"])
    product_type: str = Field(description="The catalog the item belongs to (`data_product_type` elsewhere in this API).", examples=["shop"])
    title: Optional[str] = Field(default=None, description="The item's title in the catalog - `null` when it is no longer there.", examples=["Nike Air Zoom Pegasus 41"])
    recommended: int = Field(description="Recommendation responses that included this item.")
    impressions: int = Field(description="`impression` events on this item carrying a `recommendation_id`.")
    clicks: int = Field(description="`click` events on this item carrying a `recommendation_id`.")
    ctr: float = Field(description="clicks / impressions (0 when there was no impression).")
    purchases: int = Field(description="Purchases of this item carrying a `recommendation_id`.")
    revenue: float = Field(description="Sum of `properties.price` x `quantity` of those purchases.")


class AnalyticsItemsOut(AnalyticsWindow):
    """Top recommended items, by clicks then purchases - every plan."""
    currency: Optional[str] = Field(default=None, description="Currency of the revenue figures: the `properties.currency` the attributed purchases send (e.g. \"USD\"), when they all send the same one. null when they send none or several - LIKYLY converts nothing.")
    items: List[AnalyticsTopItem]


class AnalyticsReportPlacement(AnalyticsPlacementPerformanceRow):
    """One block of the catalog, with the name it was given."""
    name: str = Field(description="The placement's name (its slug when it has none).")


class AnalyticsReportItem(BaseModel):
    """One of the catalog's items recommendations worked best on."""
    item_id: str
    title: Optional[str] = None
    recommended: int
    impressions: int
    clicks: int
    ctr: float
    purchases: int
    revenue: float


class AnalyticsReportCatalog(BaseModel):
    """One catalog's figures over the window."""
    catalog: str = Field(description="The catalog's name (`data_product_type` elsewhere in this API).", examples=["shop"])
    label: str = Field(description="What the console calls it (its name when it has no label).", examples=["Boutique"])
    recommendations_served: int
    impressions: int = Field(description="`impression` events: products seen in the blocks.")
    clicks: int
    ctr: float = Field(description="clicks / impressions (0 when there was no impression).")
    purchases: int = Field(description="Purchases carrying a `recommendation_id` (0 for a catalog that sells nothing).")
    revenue: float = Field(description="Sum of `properties.price` x `quantity` of those purchases.")
    placements: List[AnalyticsReportPlacement] = Field(description="Its blocks with activity in the window, most clicked first.")
    top_items: Optional[List[AnalyticsReportItem]] = Field(default=None, description="Its five most clicked items when recommended. null when the plan doesn't include top items.")


class AnalyticsReportTotals(BaseModel):
    recommendations_served: int
    impressions: int
    clicks: int
    ctr: float
    purchases: int
    revenue: float


class AnalyticsReportOut(AnalyticsWindow):
    """The performance report: the whole workspace (one section per catalog) or one catalog, and
    a link to the same report as a PDF."""
    workspace: str = Field(description="The workspace's name, as the report shows it.")
    catalog: Optional[str] = Field(default=None, description="The catalog asked for; null for every catalog of the workspace.")
    language: Literal["fr", "en"]
    currency: Optional[str] = Field(default=None, description="Currency of the revenue figures, when the attributed purchases all send the same one.")
    totals: AnalyticsReportTotals
    catalogs: List[AnalyticsReportCatalog]
    pdf_url: Optional[str] = Field(default=None, description="The same report as a PDF (A4). Works without a key until `pdf_expires_at` - anyone holding it can open it, so share it like the report itself. null when the workspace has no secret key to sign it with.")
    pdf_expires_at: Optional[datetime] = None


AnalyticsComparison.model_rebuild()
AnalyticsDetailOut.model_rebuild()  # its top_items refers to AnalyticsTopItem, defined above


class AnalyticsWorkspace(BaseModel):
    """The workspace a key belongs to."""
    id: str = Field(description="Technical name, fixed at creation - the identifier to quote to support.", examples=["li_7f3k2q"])
    name: str = Field(description="What the owner calls it in the console (the technical name until renamed).", examples=["My shop"])
    created_at: datetime


class AnalyticsKeyInfo(BaseModel):
    """The key the call was made with - never its value."""
    kind: Literal["secret", "developer", "assistant"]
    name: Optional[str] = Field(default=None, description="Developer key: the name it was given.")
    hint: Optional[str] = Field(default=None, description="Developer key: a preview, its first and last characters (\"lk_y2CU…GTs\") - never the key.")
    scopes: List[str] = Field(default_factory=list, description="Developer key: its rights. Empty for the secret key, which has them all.")
    created_at: Optional[datetime] = None


class AnalyticsPlanOut(BaseModel):
    """The account's plan, what it allows and what is used - e.g. "40 / 50 orders this month, Free"."""
    plan: str = Field(description="`free`, `pro` or `unlimited`.", examples=["free"])
    plan_name: str = Field(description="Display name of the plan.", examples=["Basic"])
    limits: PlanLimits = Field(description="Everything the plan allows (`null` = no cap).")
    usage: ClientUsageSummary = Field(description="Current usage next to each capped quantity.")
    upgrade_url: str = Field(description="Where to ask for a higher plan.", examples=["https://likyly.com/account/upgrade"])
    plans: List[PlanLimits] = Field(default_factory=list, description="Free and Pro side by side (plus this account's own plan when it is another one), from the limits the API enforces.")
    workspace: Optional[AnalyticsWorkspace] = None
    key: Optional[AnalyticsKeyInfo] = None
