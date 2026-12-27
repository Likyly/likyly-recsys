# Placements: the recommended way to embed LIKYLY recommendations

**Placements are the abstraction to reach for first.** `POST /getRec` and the strategy-specific
`GET /getRec/*` endpoints remain fully supported as the **advanced/low-level API** - use them
when you want to call a specific engine yourself, per request, with no persistent
configuration. For everything else - "4 related products on a product page", "personalize the
homepage for logged-in visitors, cold-start otherwise", "cart cross-sell excluding what's
already in the cart" - configure a **Placement** once and call it by name from then on.

If you're working in Claude Code or Codex, skip to [Example prompts](#example-prompts).

## Why

Wiring up recommendations today means picking `content`, `session`, `collaborative`, `hybrid`
or `popular` by hand for every spot on a site, and re-deciding the same things each time: which
signals matter here, what's the fallback, do we exclude out-of-stock items. A `Placement` is a
named, persistent answer to all of that - "what to recommend, where, in what context, with what
constraints" - so a developer describes the *intent* once (by hand, or via a coding agent) and
the site calls a stable slug (`pdp-related`) from then on.

**This is an orchestration layer, not a new ML capability.** Every placement resolves, at
request time, to one of the existing engines in `application/api/recommender.py`
(`rec_content`, `rec_session`, `rec_collaborative`, `rec_hybrid`, `rec_popular`) - unchanged.
`strategy: "auto"` delegates straight to `recommend_auto`, the same signal-based selection
`POST /getRec` already used before Placements existed - not a new model, just the existing
choice given a name.

## The Placement object

| Field | Meaning |
|---|---|
| `slug` | Stable id, chosen by you (`pdp-related`, `homepage-personalized`, `cart-cross-sell`, ...) - what `/recommend` is called with. |
| `name` | Human label. |
| `context_type` | One of `product_page, listing_page, category_page, homepage, cart, account, content_page, custom` - descriptive/analytics tag, doesn't itself require any signal. |
| `product_type` | Catalog namespace to recommend from - omit it when the account has one catalog. |
| `limit` | Default result count (a `/recommend` call can override it). |
| `audience` | `all` \| `anonymous` \| `identified` - documents intent. |
| `strategy` | `auto` \| `personalized` \| `content` \| `session` \| `collaborative` \| `hybrid` \| `popular` \| `also_bought`. |
| `signals` | `{required: [...], optional: [...]}` - see below. |
| `fallback_strategy` | Tried if `strategy` returns nothing. `popular` is always the final safety net regardless. |
| `filters` | Attribute-based inclusion rules - `category_in`, `category_not_in`, `in_stock_only`, `include_attributes`, `exclude_attributes`. |
| `business_rules` | Behavioral rules - `exclude_current_item` (default `true`), `exclude_cart_items`, `exclude_purchased_items` (default `true`), `unknown_current_item` (`empty` by default, or `popular`). |
| `tracking_configuration` | Reserved for a future per-placement tracking override - `{}` today. |
| `enabled`, `version` | Status; `version` increments on every update. |

### Context signals

Sent in `context` at `/recommend` / `/preview` time - every key optional unless a placement's
own `signals.required` names it:

`current_item_id, category_id, collection_id, user_id, anonymous_id, session_id,
cart_item_ids, locale, custom_context`.

- `current_item_id`, `user_id`, `session_id` feed the engines directly (content anchor,
  collaborative/hybrid user, session history).
- `anonymous_id` is used like `session_id` when `session_id` itself is omitted.
- `category_id` implicitly scopes results to that category when `filters.category_in` isn't
  set (see Filters below).
- `cart_item_ids` feeds `business_rules.exclude_cart_items`.
- `collection_id`, `locale`, `custom_context` are accepted and valid to declare in `signals`,
  but aren't consumed by any filter or engine yet - pass-through for now.

### Strategy resolution

- **`personalized`**: the visitor, never the page - `recommend_auto` without the current item:
  collaborative for a known `user_id` with a trained model, else what this `session_id` (or
  user) viewed, else `popular`. The current item is never the anchor but still excluded by the
  business rules: a "Recommended for you" block on a product page stays personal instead of
  showing products similar to the one displayed.
- **Cart pages**: with `strategy: "auto"`, a context carrying `cart_item_ids` and no
  `current_item_id` cross-sells - first what the buyers of the cart's products also bought
  (`strategy_used: "also_bought"`), then items close to the cart (`session` over its items),
  then the usual plan. Add `business_rules.exclude_cart_items: true` so the cart's own
  products never come back.
- **`auto`**: calls `recommend_auto` exactly as `POST /getRec` does - `user_id` + `item_id` ->
  `hybrid`; `item_id` alone -> `content`; a session with tracked history (or an explicit
  session) -> `session`; a known user with a trained model -> `collaborative`; nothing
  usable -> `popular`. This covers most real placements, including the brief's canonical PDP
  example (anonymous: item + session -> `content`/`session`; identified: adds history).
- **An explicit strategy** (`content`/`session`/`collaborative`/`hybrid`/`popular`/`also_bought`): runs that
  one engine only. If it returns nothing (e.g. `content` with no `current_item_id`,
  `collaborative` with no trained model yet), `fallback_strategy` is tried next; if that also
  comes back empty (or none was configured), `popular` always runs as the final safety net -
  a placement never just fails for "no results."

### Filters (`filters`, `application/api/placement_filters.py`)

Applied after ranking, to the already-presented items:

- `category_in` / `category_not_in` - by `properties.category`.
- `in_stock_only` - only filters an item that actually has a `stock` or `in_stock` property;
  never excludes one for lacking it.
- `include_attributes` / `exclude_attributes` - `[{"attribute": "brand", "values": [...]}]`.

### Business rules (`business_rules`)

- `exclude_current_item` (default `true`) - never recommends `context.current_item_id` back
  to itself.
- `unknown_current_item` (default `empty`) - on a product page (`context_type: product_page`,
  or `current_item_id` required), when `context.current_item_id` is not in the catalog (not
  synced yet, refused by the plan's product limit, another catalog's id), nothing is returned
  (`strategy_used: "none"`, a warning in the preview) instead of the most popular items, which
  have nothing to do with the page. `popular` keeps showing those.
- `exclude_cart_items` - never recommends anything in `context.cart_item_ids`.
- `exclude_purchased_items` (default `true`) - never recommends to a signed-in visitor
  (`context.user_id`) an item they have already bought. Set it to `false` for products bought
  again and again (consumables, refills).

Results can come back under `limit` after filtering - there's no re-fetch/top-up loop yet
(deliberately simple, per the brief - no merchandising engine).

## API

Admin (secret key or a developer key with `placements:read`/`placements:write`):

```
POST   /placements                       create
GET    /placements                       list
GET    /placements/{slug}                get
PATCH  /placements/{slug}                partial update (signals/filters/business_rules replace whole, not deep-merge)
POST   /placements/{slug}/deactivate     enabled=false (reversible)
DELETE /placements/{slug}                permanent
GET    /placements/{slug}/requirements   static: signals, strategy, fallback, context_type
POST   /placements/{slug}/preview        run against a sample context, never writes/attributes
POST   /placements/{slug}/cache/purge    empty this placement's anonymous cache (see "Caching")
POST   /placements/cache/purge           same, every placement
```

Runtime (public key or secret key - same safety as `POST /getRec`):

```
POST   /placements/{slug}/recommend
{"context": {"current_item_id": "SKU-1", "session_id": "sess_abc"}, "limit": 4}
-> {"recommendation_id": "...", "placement": "pdp-related", "strategy_used": "content", "items": [...]}
```

`recommendation_id` attributes the `impression`/`click`/`add_to_cart`/`purchase` events that
follow, through the exact same mechanism `POST /getRec` uses (`track_event` needs no changes).
A disabled or unknown placement is a 404, indistinguishable from "never existed," including
across tenants.

### Caching

A site calls `/recommend` on every page view, so LIKYLY does not recompute what it already
knows (`application/api/rec_cache.py`):

- **Server side.** For a visitor with no `user_id`, the answer for one product depends only on
  the catalog and the placement: it is kept until one of them changes, a day at most (an hour
  for a popular list), per (placement, product, limit, other context), and shared by every anonymous visitor. The `X-Likyly-Cache` response header says
  `HIT`, `MISS`, `BYPASS` (signed-in visitor, or a Pro session mix: see below) or `DEGRADED`
  (see "Under load"). Each call still gets its own `recommendation_id`, so attribution is
  unchanged.
- **A signed-in visitor's own answer** (and a Pro session mix) is kept a minute in Redis, under a
  key of their own: the same visitor asking again with nothing new (a reload, the back button)
  gets it at once. Their next event (a view, an add to cart, a purchase) and a new model drop it.
- **It empties itself** when the catalog changes (every item write - API, import, sync, push -
  goes through `ingestion.py`) or the placement is edited or deleted.
- **By hand**: `npx @likyly/wizard cache clear [placement]` in a terminal (the project's developer
  key, scriptable in CI or a deploy hook), `/likyly-clear-cache [placement]` in Claude Code, the
  console's "Vider le cache" button (`POST /clients/me/placements/{slug}/cache/purge`), the MCP
  tool `purge_recommendation_cache`, or the API: `POST /placements/{slug}/cache/purge` (or
  `/placements/cache/purge`).
- **Client side.** The JS SDK keeps an answer an hour per visitor (`sessionStorage` in a
  browser) and, after a network error, a timeout, a 429 or a 5xx, stops calling for 30 seconds
  so the page shows its fallback at once (`PausedError`). Option `cache` on the client
  (`{ ttlSeconds, pauseSeconds, storage }` or `false`); `likyly.clearRecommendationCache()`.

The server cache lives in Redis (`REDIS_URL`, `application/utils/shared_store.py`), shared by every
process of the API; without Redis, or while it is down, the API falls back to a cache in its own
memory (anonymous answers only).

An answer that is not in Redis is computed from memory, not from PostgreSQL
(`application/utils/hot_cache.py`): the catalog, its ids, properties and text similarity are kept
until the catalog is written (`db.catalog_version`); placements, plans and API keys are kept a
minute and dropped by the write that changes them. A written catalog is not read again as a whole:
`application/utils/catalog_copy.py` compares its state (one line) and reads the products that
changed. A copy stays in Redis, so a restart reads the differences too. A `HIT` runs no SQL query
at all; its trace and the usage counter are written in groups, in the background.

Views, impressions and clicks are answered from Redis and written to PostgreSQL in groups every two
seconds (`application/utils/event_queue.py`); purchases, carts and custom event types are written
before the answer.

### Under load

A merchant's launch or flash sale sends many visitors at once. When this process is already
computing `LIKYLY_MAX_CONCURRENT_COMPUTE` recommendations (6 by default), or when computing one
fails, a call not in a cache gets, instead of waiting or an error, with `X-Likyly-Cache: DEGRADED`:

1. the answer anonymous visitors share for this spot (a signed-in shopper sees the product's
   neighbours rather than their own selection for a while);
2. else the block's last good answer (kept a day in Redis);
3. else the shared answer, computed and kept for the next visitors of this product.

A degraded answer does not take out what this visitor already bought. The stores protect
themselves too: the modules (WordPress, PrestaShop, Magento) wait 2 seconds at most and show the
shop's own products otherwise; the JS SDK stops calling for 30 seconds after a failure.

The trace of each recommendation served is pushed to Redis and written to PostgreSQL in batches
every second (`application/utils/rec_log_queue.py`), not one INSERT per call. A row leaves Redis
only once PostgreSQL has it: a deploy in the middle of a write loses nothing.

### Pro: anonymous recommendations that follow the visit

`strategy: "also_bought"` ("customers who bought this also bought", a product page block next to
"you may also like"): the items bought by the buyers of `current_item_id` - an identified
customer, or the session of an anonymous order - most buyers first, topped up by the most similar
items when they are fewer than the limit. A signed-in customer is not offered what she bought
(`business_rules.exclude_purchased_items`). A product nobody bought anything with yet returns
nothing, so set `fallback_strategy: "content"`: `strategy_used` then says which one answered.

On the Pro and Unlimited plans, `strategy: "auto"` with a `current_item_id`, no `user_id` and a
session that already viewed other products returns `strategy_used: "content_session"`: the
current product's closest items interleaved with the session's (recency-weighted), content
first, never the current item nor what the visitor already saw
(`recommender.blend_content_session`). With no session history it is plain `content`. Basic
workspaces always get `content` for anonymous product pages, and share the cache above.

## Client-side integration

The runtime call is plain HTTP (`POST /placements/{slug}/recommend`), but you don't have to
call it directly:

- **`@likyly/sdk`** (JS/TS): `likyly.recommend({ placement, context })` -
  `likyly.placements.recommend(...)`'s shorthand, and `likyly.events.recommendationImpression`/
  `recommendationClick`/`productView`/`identify` for tracking. See
  [`typescript/README.md`](https://github.com/Likyly/sdks/blob/main/typescript/README.md).
- **`@likyly/react`**: `useRecommendations({ placement, context })` (headless - you render the
  markup) or `<LikylyRecommendations placement itemId userId />` (ready-to-use, auto-tracks
  impression/click via `IntersectionObserver`). A separate package from `@likyly/sdk` on
  purpose - see [`react/README.md`](https://github.com/Likyly/sdks/blob/main/react/README.md) for why. Other frameworks use
  `@likyly/sdk` directly; there's no `@likyly/vue`/`@likyly/svelte` yet.
- **Anonymous sessions**: `@likyly/sdk`'s `LikylySession` is a first-party, cookieless
  anonymous id (`localStorage`, no third-party cookie) - `getAnonymousId()` for
  `context.anonymousId`/`sessionId`, and `identify(likyly, userId)` right after login to attach
  the session's past interactions to the now-known user (`POST /events/identify` - see
  [`docs/events.md`](events.md)).
- **Never in a browser bundle**: only the restricted public key belongs in client-side code.
  `@likyly/sdk`'s `Likyly` constructor refuses a secret/developer-shaped key (`sk_`/`lk_`
  prefix) when it detects it's running in a browser - see the TypeScript SDK README's "Which key?".

## Integration recipe & validator

Once a placement exists, a coding agent doesn't need to read this file to wire it up or check
its work - two MCP tools (backed by three read-only endpoints on this same router) do that:

- **`get_integration_recipe`** (composed from the two endpoints below - not a new one): tell it
  the framework you found in the project (react/nextjs/vue/svelte/vanilla-js/other) and it
  returns packages to install, env vars, the public API to call, this placement's actual
  required context/events, a short illustrative snippet (never a whole file to paste), and
  warnings (disabled placement, no auth context given, React Server Component misuse, ...).
- **`GET /placements/{slug}/tracking-requirements`** (`get_tracking_requirements`): which
  events this placement needs instrumented, and why.
- **`GET /placements/{slug}/health`** (`get_placement_health`, or `validate_integration` for a
  rendered ✓/⚠/✗ checklist with next steps): real counts from the last `window_hours` -
  recommend calls (and whether they carried the signals this placement requires), impressions,
  clicks, product views, add-to-carts, purchases. `add_to_cart`/`purchase` absent is `missing`
  only for `purchase` - `add_to_cart` absent is a `warning` (plenty of catalogs legitimately
  have none). `GET /placements/{slug}/recent-events` (`get_recent_integration_events`) gives
  the individual rows behind the counts, for when the aggregate alone doesn't explain a gap.

"Vérifie que mon intégration Likyly est correcte" should make Claude Code call
`validate_integration` and report what it actually says - not re-read its own previous edits
and guess.

## MCP tools

See [`mcp/README.md`](https://github.com/Likyly/sdks/blob/main/mcp/README.md) for setup. `list_placements, get_placement,
create_placement, update_placement, delete_or_disable_placement, preview_placement,
get_placement_requirements, get_integration_recipe, get_tracking_requirements,
validate_integration, get_placement_health, get_recent_integration_events` -
`POST /placements/{slug}/recommend` is deliberately **not** an MCP tool: it's the runtime call
the site's own code makes directly (public key), not something the coding agent calls on the
site's behalf.

**No LLM call happens inside LIKYLY for any of this.** Turning "4 related products on a PDP,
session-based for anonymous visitors, add history once logged in" into the tool calls below is
exactly what the coding agent calling these tools already does - the tools are deterministic
primitives, not a second layer of natural-language understanding.

## Example prompts

> **"Configure Likyly on my product pages: 4 related items, based on the current product and
> the visitor's session; personalize further once we know who they are."**
>
> `create_placement(slug="pdp-related", context_type="product_page", limit=4, strategy="auto",
> signals={required: ["current_item_id"], optional: ["session_id", "user_id"]})` ->
> `preview_placement(slug="pdp-related", context={current_item_id: "<a real item id>"})` to
> check it -> `get_placement_requirements("pdp-related")` to know what to send -> the agent
> then wires the product-page template to `POST /placements/pdp-related/recommend` with the
> public key.

> **"On my homepage, personalize if the visitor is logged in, otherwise show cold-start
> discovery."**
>
> `create_placement(slug="homepage-personalized", context_type="homepage", strategy="auto",
> signals={required: [], optional: ["user_id", "session_id"]})` - `auto` already does exactly
> this (hybrid/collaborative once a known user has signal, otherwise popular/content) with no
> extra configuration.

> **"On the cart, recommend complementary content, excluding anything already in the cart."**
>
> `create_placement(slug="cart-cross-sell", context_type="cart", strategy="auto",
> signals={required: [], optional: ["cart_item_ids", "session_id", "user_id"]},
> business_rules={exclude_cart_items: true})`.

> **"Add a block of 6 recommended articles on article pages. An anonymous visitor gets content
> close to the current article; personalize further if we already know their reading
> history."**
>
> `create_placement(slug="article-related", context_type="content_page", limit=6,
> strategy="auto", signals={required: ["current_item_id"], optional: ["user_id",
> "session_id"]})` -> `preview_placement` with a couple of real article ids -> `get_placement_
> requirements` -> the agent can now wire the article template.

## Testing

`tests/test_placements.py` (end-to-end via the HTTP API) and `tests/test_placement_engine.py`
(the strategy/fallback resolution logic in isolation) cover: anonymous visitor, identified
user, session-only, current-item-only, no signal at all, `fallback_strategy` triggering,
filters (in-stock, category, cart exclusion), tenant isolation, scope enforcement, invalid and
disabled placements, and backward compatibility (`/getRec*` untouched).

`tests/test_placement_health.py` covers the validator endpoints (before/after activity,
irrelevant-signal checks omitted, tenant isolation, scope enforcement).
`tests/test_e2e_integration_journey.py` is the full brief's-Definition-of-Done proof: catalog
(a data source) -> sync -> placement -> recommend -> impression -> click -> purchase
attribution -> validator, driven only through the public HTTP surface a coding agent would
actually call. `react/test/controller.test.ts` (Likyly/sdks) covers the client-side fetch/tracking state
machine (`useRecommendations`/`<LikylyRecommendations>`'s shared logic) without needing a DOM.

## Environment variables & migrations

None. `PlacementModel` is a new table, created automatically by the existing
`Base.metadata.create_all` boot step - no SQL migration file needed (same reasoning as the
data-sources feature).
