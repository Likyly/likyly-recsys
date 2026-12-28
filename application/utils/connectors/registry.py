"""Every source type LIKYLY knows about - what `list_source_types` / `GET /data-sources/types`
returns, and what data_source_service uses to instantiate the right Connector for a data
source's `type`. Adding Akeneo/Contentful/Strapi later is exactly one new connector module
plus one new entry here - nothing in the sync engine, the API routes, or the MCP tools needs
to change, which is the point of having a registry instead of an if/elif chain scattered
across the codebase.
"""
from dataclasses import dataclass
from typing import Optional, Type

import shared_files

from .base import Connector
from .csv_file import CsvUploadConnector, RemoteFileConnector, RemoteJsonConnector, uploaded_file_path
from .magento import MagentoConnector
from .prestashop import PrestaShopConnector
from .rest_api import RestApiConnector
from .shopify import ShopifyConnector
from .webhook import WebhookConnector
from .woocommerce import WooCommerceConnector


@dataclass(frozen=True)
class SourceTypeInfo:
    id: str
    label: str
    description: str
    connector_class: Type[Connector]
    supports_incremental: bool
    requires_credentials: bool
    fixed_sync_mode: str | None = None


SOURCE_TYPES: dict[str, SourceTypeInfo] = {
    "csv_upload": SourceTypeInfo(
        id="csv_upload", label="CSV upload",
        description="A CSV file you upload to Likyly; re-processed on every sync.",
        connector_class=CsvUploadConnector, supports_incremental=False, requires_credentials=False,
    ),
    "csv_url": SourceTypeInfo(
        id="csv_url", label="CSV by URL",
        description="A CSV file hosted at a URL, fetched fresh on every sync.",
        connector_class=RemoteFileConnector, supports_incremental=False, requires_credentials=False,
    ),
    "json_url": SourceTypeInfo(
        id="json_url", label="JSON by URL",
        description="A JSON file/endpoint hosted at a URL, fetched fresh on every sync.",
        connector_class=RemoteJsonConnector, supports_incremental=False, requires_credentials=False,
    ),
    "rest_api": SourceTypeInfo(
        id="rest_api", label="Generic REST/JSON API",
        description="Any REST API returning JSON, with configurable pagination and item extraction.",
        connector_class=RestApiConnector, supports_incremental=True, requires_credentials=False,
    ),
    "shopify": SourceTypeInfo(
        id="shopify", label="Shopify",
        description="A Shopify store's product catalog, via the Admin REST API.",
        connector_class=ShopifyConnector, supports_incremental=True, requires_credentials=True,
    ),
    "magento": SourceTypeInfo(
        id="magento", label="Magento / Adobe Commerce",
        description=(
            "A Magento Open Source or Adobe Commerce store's product catalog, via its REST API and an "
            "Integration (System > Extensions > Integrations). config: store_url, store_code (default "
            "'default'), url_suffix (default '.html'); credentials: the Integration's consumer_key, "
            "consumer_secret, access_token, access_token_secret."
        ),
        connector_class=MagentoConnector, supports_incremental=True, requires_credentials=True,
    ),
    "woocommerce": SourceTypeInfo(
        id="woocommerce", label="WooCommerce",
        description=(
            "Reuses the existing Likyly WordPress plugin's push-based sync (catalog + purchase "
            "events) - this source reports on that activity rather than pulling separately."
        ),
        connector_class=WooCommerceConnector, supports_incremental=False, requires_credentials=False,
        fixed_sync_mode="push",
    ),
    "prestashop": SourceTypeInfo(
        id="prestashop", label="PrestaShop",
        description=(
            "Reports on the LIKYLY module for PrestaShop, which sends the catalog itself (every "
            "product saved, deleted or whose stock changes) - this source shows that activity "
            "rather than pulling separately."
        ),
        connector_class=PrestaShopConnector, supports_incremental=False, requires_credentials=False,
        fixed_sync_mode="push",
    ),
    "webhook": SourceTypeInfo(
        id="webhook", label="Webhook / push API",
        description="Any upstream system that pushes catalog changes to Likyly's push endpoint.",
        connector_class=WebhookConnector, supports_incremental=False, requires_credentials=False,
        fixed_sync_mode="push",
    ),
}


def get_source_type(type_: str) -> SourceTypeInfo:
    info = SOURCE_TYPES.get(type_)
    if info is None:
        raise ValueError(f"Unknown data source type '{type_}' - one of {sorted(SOURCE_TYPES)}")
    return info


def build_connector(type_: str, config: dict, credentials: dict, *, client_id: Optional[int] = None, data_source_id: Optional[int] = None) -> Connector:
    """A csv_upload source reads the file uploaded for it, and only that one: its file_path is
    rebuilt here from client_id and data_source_id, whatever its stored config says."""
    config = dict(config or {})
    if type_ == "csv_upload":
        uploaded = bool(config.get("file_path"))
        config.pop("file_path", None)
        if uploaded and client_id is not None and data_source_id is not None:
            config["file_path"] = uploaded_file_path(client_id, data_source_id)
            # Another process of the API may have received it, or a newer one.
            shared_files.refresh(shared_files.UPLOAD, data_source_id, config["file_path"])
    return get_source_type(type_).connector_class(config, credentials)
