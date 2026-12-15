"""PrestaShop - reports on what the LIKYLY module for PrestaShop already sends.

likyly-prestashop (the module the merchant installs from likyly.com) pushes the catalog
itself: best sellers first, then every product saved, deleted or whose stock changes
(POST /items/import, POST /items/delete, authenticated with the account's secret key). Like
the WooCommerce source, this one is a thin, read-only adapter: it lets a PrestaShop catalog
show up in the console and in list_data_sources/get_sync_status with its real activity,
without a second, pull-based client fighting the module for the same catalog.

sync_mode is fixed to "push": there is nothing to pull, so POST /data-sources/{id}/sync is
refused (see data_source_service.trigger_sync). "Last sync" is the module's latest write to
the catalog (db.get_last_item_write_at).

config: {"site_url": "https://shop.example.com"} (optional - only used by test_connection).
No credentials: PrestaShop's own webservice needs a key the merchant never gives LIKYLY, and
the module already sends products in LIKYLY's item format.
"""
from typing import Any

import requests

from . import safe_http
from .base import Connector, ConnectionTestResult, ConnectorError, NormalizedItem, PreviewResult
from .field_mapping import apply_mapping

_TIMEOUT = 10

# The module sends LIKYLY items already (item_id, title, description, properties.*).
DEFAULT_MAPPING: dict[str, Any] = {
    "external_id": "item_id",
    "title": "title",
    "description": "description",
    "category": "properties.category",
    "price": "properties.price",
    "image": "properties.image",
    "url": "properties.url",
}


class PrestaShopConnector(Connector):
    sync_mode_fixed = "push"

    def test_connection(self) -> ConnectionTestResult:
        site_url = self.config.get("site_url")
        if not site_url:
            return ConnectionTestResult(
                ok=True,
                message=(
                    "No site_url configured - this source fills itself whenever the LIKYLY "
                    "module for PrestaShop sends catalog changes. Check get_sync_status for "
                    "real activity."
                ),
            )
        try:
            response = safe_http.get(site_url, timeout=_TIMEOUT)
        except requests.RequestException as error:
            return ConnectionTestResult(ok=False, message=f"Could not reach {site_url}: {error}")
        if not response.ok:
            return ConnectionTestResult(ok=False, message=f"{site_url} responded {response.status_code}")
        return ConnectionTestResult(ok=True, message=f"{site_url} is reachable. The catalog itself is sent by the PrestaShop module, not by this check.")

    def preview(self, limit: int = 10) -> PreviewResult:
        raise ConnectorError(
            "Nothing to preview: the LIKYLY module for PrestaShop sends the products itself, "
            "already in LIKYLY's format. Install it from https://www.likyly.com/docs/prestashop "
            "and use 'Send the whole catalog' on its page."
        )

    def normalize_item(self, raw: dict[str, Any], field_mapping: dict[str, Any]) -> NormalizedItem:
        return apply_mapping(raw, {**DEFAULT_MAPPING, **field_mapping})
