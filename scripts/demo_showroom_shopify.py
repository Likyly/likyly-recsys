"""Fills the prospects' demo Shopify store (paris-running.myshopify.com, a development store) with the
showroom's products: the 20 running shoes and the 12 shorts of application/api/demo_showroom.py,
same titles, prices, descriptions and photos, published on the online store, with one collection
per catalog. The LIKYLY app for Shopify then sends them to the demo workspace, as for any shop.

Needs an app of the Dev Dashboard installed on the store (LIKYLY Sandbox Sync), with its client id
and secret (client credentials grant: an Admin API token valid 24 h):

    SHOPIFY_CLIENT_ID=... SHOPIFY_CLIENT_SECRET=... .venv/bin/python scripts/demo_showroom_shopify.py

Running it again only adds what is missing (--update rewrites the products).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata

import requests

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path[:0] = [os.path.join(ROOT, "application/utils"), os.path.join(ROOT, "application/api")]

from demo_showroom import IMAGE_BASE, PRODUCTS, SHORTS, SHORTS_IMAGE_BASE  # noqa: E402

STORE = os.environ.get("SHOPIFY_STORE", "paris-running.myshopify.com")
VERSION = os.environ.get("SHOPIFY_API_VERSION", "2026-10")
UPDATE = "--update" in sys.argv

# (tag, collection title, collection handle, products, image base, image extension)
CATALOGS = [
    ("chaussures", "Chaussures de running", "chaussures-de-running", PRODUCTS, IMAGE_BASE, "jpg"),
    ("shorts", "Shorts de sport", "shorts-de-sport", SHORTS, SHORTS_IMAGE_BASE, "svg"),
]


def slug(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def token() -> str:
    res = requests.post(f"https://{STORE}/admin/oauth/access_token", data={
        "grant_type": "client_credentials",
        "client_id": os.environ["SHOPIFY_CLIENT_ID"], "client_secret": os.environ["SHOPIFY_CLIENT_SECRET"],
    }, timeout=30)
    res.raise_for_status()
    return res.json()["access_token"]


ACCESS_TOKEN = token()


def gql(query: str, variables: dict | None = None) -> dict:
    for attempt in range(6):
        res = requests.post(f"https://{STORE}/admin/api/{VERSION}/graphql.json", timeout=60,
                            headers={"X-Shopify-Access-Token": ACCESS_TOKEN}, json={"query": query, "variables": variables or {}})
        body = res.json() if res.content else {}
        throttled = res.status_code == 429 or any((e.get("extensions") or {}).get("code") == "THROTTLED" for e in body.get("errors") or [])
        if throttled and attempt < 5:
            time.sleep(2 * (attempt + 1))
            continue
        if res.status_code >= 400 or body.get("errors"):
            raise RuntimeError(f"GraphQL {res.status_code}: {json.dumps(body.get('errors') or body)}")
        payload = next(iter(body["data"].values()))
        if isinstance(payload, dict) and payload.get("userErrors"):
            raise RuntimeError(json.dumps(payload["userErrors"]))
        return body["data"]
    raise RuntimeError("throttled")


def staged_png(svg_url: str, name: str) -> str:
    """Shopify takes no SVG product image: the SVG is turned into a PNG and uploaded."""
    with tempfile.TemporaryDirectory() as tmp:
        svg, png = os.path.join(tmp, f"{name}.svg"), os.path.join(tmp, f"{name}.png")
        res = requests.get(svg_url, timeout=30)
        res.raise_for_status()
        with open(svg, "wb") as f:
            f.write(res.content)
        subprocess.run(["magick", "-density", "200", "-background", "white", svg, "-resize", "1200x1200", png], check=True)
        size = os.path.getsize(png)
        target = gql("""mutation($input: [StagedUploadInput!]!) { stagedUploadsCreate(input: $input) {
            stagedTargets { url resourceUrl parameters { name value } } userErrors { field message } } }""",
                     {"input": [{"resource": "IMAGE", "filename": f"{name}.png", "mimeType": "image/png",
                                 "httpMethod": "POST", "fileSize": str(size)}]})["stagedUploadsCreate"]["stagedTargets"][0]
        with open(png, "rb") as f:
            up = requests.post(target["url"], data={p["name"]: p["value"] for p in target["parameters"]},
                               files={"file": (f"{name}.png", f, "image/png")}, timeout=60)
        up.raise_for_status()
        return target["resourceUrl"]


def main() -> None:
    shop = gql("{ shop { name currencyCode } publications(first: 20) { nodes { id name } } }")
    print(f"{shop['shop']['name']} ({STORE}), currency {shop['shop']['currencyCode']}")
    online_store = next((p["id"] for p in shop["publications"]["nodes"] if p["name"] == "Online Store"), None)

    created = updated = skipped = 0
    for tag, collection_title, collection_handle, products, image_base, ext in CATALOGS:
        for pid, title, category, brand, price, description in products:
            handle = slug(title)
            existing = gql("query($q: String!) { products(first: 1, query: $q) { nodes { id } } }",
                           {"q": f"handle:{handle}"})["products"]["nodes"]
            if existing and not UPDATE:
                skipped += 1
                continue
            source = f"{image_base}/{pid}.{ext}"
            if ext == "svg":
                source = staged_png(source, pid)
            product_input = {
                "handle": handle, "title": title, "descriptionHtml": f"<p>{description}</p>", "vendor": brand,
                "productType": category, "tags": [tag, category], "status": "ACTIVE",
                "productOptions": [{"name": "Title", "values": [{"name": "Default Title"}]}],
                "variants": [{"optionValues": [{"optionName": "Title", "name": "Default Title"}], "price": f"{price:.2f}",
                              "sku": pid, "inventoryPolicy": "CONTINUE"}],
            }
            if not existing:
                product_input["files"] = [{"originalSource": source, "contentType": "IMAGE", "alt": title}]
            data = gql("""mutation($input: ProductSetInput!, $identifier: ProductSetIdentifiers) {
                productSet(input: $input, identifier: $identifier, synchronous: true) { product { id } userErrors { field message } } }""",
                       {"input": product_input, "identifier": {"handle": handle}})
            product_id = data["productSet"]["product"]["id"]
            if online_store:
                gql("""mutation($id: ID!, $input: [PublicationInput!]!) { publishablePublish(id: $id, input: $input) {
                    userErrors { field message } } }""", {"id": product_id, "input": [{"publicationId": online_store}]})
            if existing:
                updated += 1
            else:
                created += 1
            print(f"  {pid} -> {handle}")

        found = gql("query($q: String!) { collections(first: 1, query: $q) { nodes { id } } }",
                    {"q": f"handle:{collection_handle}"})["collections"]["nodes"]
        if not found:
            collection = gql("""mutation($input: CollectionInput!) { collectionCreate(input: $input) {
                collection { id } userErrors { field message } } }""", {"input": {
                "title": collection_title, "handle": collection_handle,
                "ruleSet": {"appliedDisjunctively": False, "rules": [{"column": "TAG", "relation": "EQUALS", "condition": tag}]},
            }})["collectionCreate"]["collection"]["id"]
            if online_store:
                gql("""mutation($id: ID!, $input: [PublicationInput!]!) { publishablePublish(id: $id, input: $input) {
                    userErrors { field message } } }""", {"id": collection, "input": [{"publicationId": online_store}]})
            print(f"Collection {collection_title}")
    print(f"{created} created, {updated} updated, {skipped} already there")


if __name__ == "__main__":
    main()
