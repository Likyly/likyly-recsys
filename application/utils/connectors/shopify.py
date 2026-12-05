"""Shopify catalog connector - Admin REST API (the current, documented way to bulk-read
products; GraphQL bulk operations are the alternative but are asynchronous/queue-based and
not needed at the catalog sizes this connects to). Cursor pagination via the `Link` response
header (`page_info`), which is what the REST Admin API has used since the legacy
page/since_id pagination was deprecated - so this always uses the current pagination style,
not the deprecated one.

config: {"shop_domain": "my-shop.myshopify.com", "api_version": "2026-10", "page_size": 100}
credentials: {"access_token": "shpat_..."}, or {"client_id": "...", "client_secret": "..."}

Two kinds of apps give access to a store's Admin API:
- a legacy custom app made in the store admin (no new ones since 2026-01-01): a `shpat_`
  token that never expires -> `access_token`;
- an app made in Shopify's Dev Dashboard, installed on a store of the same organization: no
  token to copy, only a client id and secret, exchanged for a token valid 24 h (client
  credentials grant) -> `client_id` + `client_secret`. The connector asks for a token on first
  use and asks again when Shopify rejects the current one, so a source keeps syncing for days.

Incremental sync uses `updated_at_min` seeded from the last run's checkpoint - true
push-based incremental (via Shopify's products/update, products/delete webhooks pointing at
POST /data-sources/{id}/push) is a natural upgrade once the infra's public domain is wired to
a webhook secret, but polling with updated_at_min always works standalone, so this connector
does not require it.
"""
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

import requests

from . import safe_http
from ._retry import network_retry
from .base import Connector, ConnectionTestResult, ConnectorError, NormalizedItem, PreviewResult, SyncPage
from .field_mapping import apply_mapping, detected_fields, suggest_mapping

_SHOP_DOMAIN = re.compile(r"^[a-z0-9][a-z0-9-]*\.myshopify\.com$")

_TIMEOUT = 20
# Shopify supports each API version about 12 months; an older one is answered with the
# oldest version still supported.
DEFAULT_API_VERSION = "2026-10"
_MAX_PAGES = 500

# Sane defaults for Shopify's product shape - the tenant's own field_mapping (from
# configure_field_mapping) is merged on top of this, so overriding one field doesn't require
# repeating the rest.
DEFAULT_MAPPING: dict[str, Any] = {
    "external_id": "id",
    "title": "title",
    "description": "body_html",
    "category": "product_type",
    "price": "variants[0].price",
    "image": "image.src",
    "url": "handle",
    "stock": "variants[0].inventory_quantity",
    "updated_at": "updated_at",
}


# The option that holds a product's colour, in the languages shops use (same list as the LIKYLY
# app for Shopify, likyly-shopify/app/likyly/catalog.ts).
_COLOR_OPTION = re.compile(r"^(colou?rs?|couleurs?|colores?|colori|farben?|kleur|teinte|coloris)$", re.I)


def _words(text: Any) -> list[str]:
    folded = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    return [w for w in re.split(r"[^a-z0-9]+", folded.lower()) if w]


def group_id_of(title: Any) -> Optional[str]:
    """The product's model: its title's words ("GOYA" and "Goya" -> "goya"). The colours of one
    bag sold as separate products share it - the one_per_group placement rule uses it."""
    return "-".join(_words(title)) or None


def color_of(product: dict[str, Any]) -> dict[str, Any]:
    """{"color": ...} from a colour option with one value, {"colors": [...]} when it has several,
    else the end of the handle that isn't in the title ("goya-verde" titled "GOYA" -> "verde")."""
    for option in product.get("options") or []:
        if isinstance(option, dict) and _COLOR_OPTION.match(str(option.get("name") or "").strip()):
            values = [v for v in option.get("values") or [] if v and v != "Default Title"]
            if len(values) == 1:
                return {"color": values[0]}
            if values:
                return {"colors": values}
    title_words = set(_words(product.get("title")))
    handle_words = [w for w in str(product.get("handle") or "").lower().split("-") if w]
    ending: list[str] = []
    for word in reversed(handle_words):
        if word in title_words:
            break
        ending.insert(0, word)
    if not ending or len(ending) == len(handle_words) or "".join(ending).isdigit():
        return {}
    return {"color": " ".join(ending)}


class ShopifyConnector(Connector):
    supports_incremental = True

    def _domain(self) -> str:
        """The shop's own *.myshopify.com domain - the only host the Admin API answers on, and
        never an address of LIKYLY's choosing that a typed value could redirect elsewhere."""
        domain = str(self.config.get("shop_domain", "")).strip().lower().removeprefix("https://").rstrip("/")
        if not _SHOP_DOMAIN.match(domain):
            raise ConnectorError(f"Shop domain must be the shop's my-shop.myshopify.com address, not {self.config.get('shop_domain')!r}")
        return domain

    def _base_url(self) -> str:
        domain = self._domain()
        version = self.config.get("api_version", DEFAULT_API_VERSION)
        return f"https://{domain}/admin/api/{version}/products.json"

    def _uses_client_credentials(self) -> bool:
        return not self.credentials.get("access_token") and bool(self.credentials.get("client_id"))

    @network_retry
    def _request_token(self) -> requests.Response:
        return safe_http.post(
            f"https://{self._domain()}/admin/oauth/access_token",
            data={"grant_type": "client_credentials", "client_id": self.credentials.get("client_id", ""), "client_secret": self.credentials.get("client_secret", "")},
            timeout=_TIMEOUT,
        )

    def _fetch_token(self) -> str:
        try:
            response = self._request_token()
        except requests.RequestException as error:
            raise ConnectorError(f"Request to Shopify failed after retries: {error}") from error
        token = response.json().get("access_token") if response.ok else None
        if not token:
            raise ConnectorError(
                f"Shopify refused the client id and secret ({response.status_code}): the app must be "
                "installed on this store, and the store must belong to the app's organization"
            )
        return token

    def _token(self) -> str:
        if not self._uses_client_credentials():
            return self.credentials.get("access_token", "")
        if not getattr(self, "_cached_token", None):
            self._cached_token = self._fetch_token()
        return self._cached_token

    def _headers(self) -> dict[str, str]:
        return {"X-Shopify-Access-Token": self._token()}

    @network_retry
    def _request(self, url: str, params: Optional[dict[str, Any]]) -> requests.Response:
        return safe_http.get(url, params=params, headers=self._headers(), timeout=_TIMEOUT)

    def _get(self, url: str, params: Optional[dict[str, Any]] = None) -> requests.Response:
        try:
            response = self._request(url, params)
            if response.status_code == 401 and self._uses_client_credentials():
                # The 24 h token expired during a long sync, or between two syncs: ask again once.
                self._cached_token = None
                response = self._request(url, params)
        except requests.RequestException as error:
            raise ConnectorError(f"Request to Shopify failed after retries: {error}") from error
        if response.status_code == 401:
            raise ConnectorError("Shopify rejected the access token")
        if response.status_code == 404:
            raise ConnectorError(f"Shop domain not found: {self.config.get('shop_domain')}")
        if not response.ok:
            raise ConnectorError(f"Shopify returned {response.status_code}: {response.text[:300]}")
        return response

    def test_connection(self) -> ConnectionTestResult:
        try:
            response = self._get(self._base_url(), {"limit": 1})
        except ConnectorError as error:
            return ConnectionTestResult(ok=False, message=str(error))
        count = len(response.json().get("products", []))
        return ConnectionTestResult(ok=True, message=f"Connected to {self.config.get('shop_domain')} - {count} product(s) on the first page")

    def preview(self, limit: int = 10) -> PreviewResult:
        products = self._get(self._base_url(), {"limit": limit}).json().get("products", [])
        return PreviewResult(sample=products, detected_fields=detected_fields(products), suggested_mapping={**suggest_mapping(products), **DEFAULT_MAPPING})

    def _pages(self, params: dict[str, Any]) -> Iterator[SyncPage]:
        page_size = self.config.get("page_size", 100)
        url, query = self._base_url(), {**params, "limit": page_size}
        for _ in range(_MAX_PAGES):
            response = self._get(url, query)
            products = response.json().get("products", [])
            next_url = response.links.get("next", {}).get("url")
            yield SyncPage(raw_records=products, checkpoint={"page_info_url": next_url}, has_more=bool(next_url))
            if not next_url:
                return
            url, query = next_url, {}

    def full_sync(self, checkpoint: Optional[dict[str, Any]] = None) -> Iterator[SyncPage]:
        resume_url = (checkpoint or {}).get("page_info_url")
        if resume_url:
            yield from self._pages_from_url(resume_url)
        else:
            yield from self._pages({})

    def _pages_from_url(self, url: str) -> Iterator[SyncPage]:
        for _ in range(_MAX_PAGES):
            response = self._get(url)
            products = response.json().get("products", [])
            next_url = response.links.get("next", {}).get("url")
            yield SyncPage(raw_records=products, checkpoint={"page_info_url": next_url}, has_more=bool(next_url))
            if not next_url:
                return
            url = next_url

    def incremental_sync(self, checkpoint: dict[str, Any]) -> Iterator[SyncPage]:
        since = checkpoint.get("last_updated_at_min")
        params = {"updated_at_min": since} if since else {}
        new_checkpoint_tail = {"last_updated_at_min": datetime.now(timezone.utc).isoformat()}
        for page in self._pages(params):
            yield SyncPage(raw_records=page.raw_records, checkpoint={**page.checkpoint, **new_checkpoint_tail}, has_more=page.has_more)

    def normalize_item(self, raw: dict[str, Any], field_mapping: dict[str, Any]) -> NormalizedItem:
        item = apply_mapping(raw, {**DEFAULT_MAPPING, **field_mapping})
        # The model and colour, as the LIKYLY app for Shopify sends them - unless the tenant's
        # own mapping already names these attributes.
        derived: dict[str, Any] = {"group_id": group_id_of(raw.get("title")), **color_of(raw)}
        for name, value in derived.items():
            if value is not None and name not in item.attributes:
                item.attributes[name] = value
        return item
