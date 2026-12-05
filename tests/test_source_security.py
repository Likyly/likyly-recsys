"""Data sources can't be turned against LIKYLY itself: a csv_upload source reads only the file
uploaded for it (never a path a caller wrote in its config), and a connector fetches only public
websites (never the droplet's metadata service, a Docker service, localhost...)."""
import socket

import pytest

import db
from connectors import build_connector, safe_http
from connectors.base import ConnectorError
from connectors.csv_file import UPLOADS_DIR, uploaded_file_path
from connectors.shopify import ShopifyConnector


def _csv_source(http, tenant, **extra):
    return http.post("/data-sources", headers=tenant.secret, json={
        "name": "csv", "type": "csv_upload", "product_type": "shop", **extra,
    })


# --- csv_upload: file_path ------------------------------------------------------------------

def test_file_path_is_refused_at_creation(http, tenant):
    response = _csv_source(http, tenant, config={"file_path": "/etc/passwd"})
    assert response.status_code == 422
    assert "file_path" in response.json()["detail"]


def test_file_path_is_refused_on_update_and_on_test(http, tenant):
    ds_id = _csv_source(http, tenant).json()["id"]
    assert http.patch(f"/data-sources/{ds_id}", headers=tenant.secret, json={"config": {"file_path": "/etc/passwd"}}).status_code == 422
    assert http.post(f"/data-sources/{ds_id}/test", headers=tenant.secret, json={"config": {"file_path": "/etc/passwd"}}).status_code == 422


def test_another_workspaces_upload_is_never_read(http, tenant, other_tenant):
    # The other workspace uploads its catalog...
    theirs = _csv_source(http, other_tenant).json()["id"]
    uploaded = http.post(f"/data-sources/{theirs}/upload", headers=other_tenant.secret,
                         files={"file": ("c.csv", b"id,name\nsecret-1,Their product\n", "text/csv")})
    assert uploaded.status_code == 200, uploaded.text
    assert uploaded.json()["config"] == {"file_uploaded": True}  # never the path on disk
    their_path = uploaded_file_path(other_tenant.client_id, theirs)

    # ...and a source of mine whose stored config points at it (written straight to the database,
    # as a row saved before the API refused file_path would be) still reads only its own file.
    mine = _csv_source(http, tenant).json()["id"]
    db.update_data_source(tenant.client_id, mine, config={"file_path": their_path})
    preview = http.post(f"/data-sources/{mine}/preview", headers=tenant.secret)
    assert "Their product" not in preview.text
    assert "secret-1" not in preview.text

    # The owner still reads it.
    own = http.post(f"/data-sources/{theirs}/preview", headers=other_tenant.secret)
    assert own.status_code == 200 and own.json()["sample"][0]["name"] == "Their product"


def test_the_connector_refuses_a_path_outside_the_uploads(tmp_path):
    outside = tmp_path / "x.csv"
    outside.write_text("id\n1\n")
    from connectors.csv_file import CsvUploadConnector
    with pytest.raises(ConnectorError):
        CsvUploadConnector({"file_path": str(outside)}, {}).preview()
    # build_connector never keeps a stored path: it rebuilds the source's own.
    connector = build_connector("csv_upload", {"file_path": "/etc/passwd"}, {}, client_id=7, data_source_id=12)
    assert connector.config["file_path"] == f"{UPLOADS_DIR}/7/12.csv"


# --- every connector: public websites only --------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://169.254.169.254/metadata/v1/user-data",  # the droplet's metadata service
    "http://127.0.0.1/x.csv",
    "http://localhost/x.csv",
    "http://10.0.0.5/x.csv",
    "http://192.168.1.1/x.csv",
    "http://[::1]/x.csv",
    "http://[::ffff:127.0.0.1]/x.csv",
    "http://0.0.0.0/x.csv",
    "https://example.com:9180/apisix/admin",  # not a web port
    "https://user:pass@example.com/x.csv",
    "file:///etc/passwd",
    "gopher://example.com/",
])
def test_unsafe_addresses_are_refused(url, monkeypatch):
    monkeypatch.delenv("LIKYLY_ALLOW_PRIVATE_SOURCE_URLS", raising=False)
    with pytest.raises(safe_http.UnsafeUrlError):
        safe_http.check_url(url)


def test_a_name_that_resolves_to_a_private_address_is_refused(monkeypatch):
    monkeypatch.delenv("LIKYLY_ALLOW_PRIVATE_SOURCE_URLS", raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kw: [(None, None, None, "", ("172.18.0.4", port))])
    with pytest.raises(safe_http.UnsafeUrlError):
        safe_http.check_url("https://typesense.evil.example/collections")


def test_a_public_address_is_allowed(monkeypatch):
    monkeypatch.delenv("LIKYLY_ALLOW_PRIVATE_SOURCE_URLS", raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kw: [(None, None, None, "", ("93.184.215.14", port))])
    safe_http.check_url("https://shop.example.com/feed.csv")


def test_the_connected_address_is_checked_too(monkeypatch):
    """DNS rebinding: the name passed the check, then the connection lands on a private address."""
    monkeypatch.delenv("LIKYLY_ALLOW_PRIVATE_SOURCE_URLS", raising=False)

    class FakeSocket:
        closed = False

        def getpeername(self):
            return ("10.0.0.2", 80)

        def close(self):
            self.closed = True

    sock = FakeSocket()
    with pytest.raises(safe_http.UnsafeUrlError):
        safe_http._check_peer(sock)
    assert sock.closed


def test_a_redirect_to_a_private_address_is_refused(monkeypatch):
    monkeypatch.delenv("LIKYLY_ALLOW_PRIVATE_SOURCE_URLS", raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kw: [(None, None, None, "", ("93.184.215.14" if host == "shop.example.com" else "169.254.169.254", port))])

    class Redirect:
        status_code = 302
        is_redirect = True
        headers = {"location": "http://metadata.internal/metadata/v1/"}

        def close(self):
            pass

    calls = []

    def fake_request(self, method, url, **kwargs):
        calls.append(url)
        return Redirect()

    monkeypatch.setattr("requests.Session.request", fake_request)
    with pytest.raises(safe_http.UnsafeUrlError):
        safe_http.get("https://shop.example.com/feed.csv")
    assert calls == ["https://shop.example.com/feed.csv"]  # the redirect target was never requested


def test_a_csv_url_source_on_the_metadata_service_fails_its_test(http, tenant, monkeypatch):
    monkeypatch.delenv("LIKYLY_ALLOW_PRIVATE_SOURCE_URLS", raising=False)
    ds_id = http.post("/data-sources", headers=tenant.secret, json={
        "name": "meta", "type": "csv_url", "product_type": "shop",
        "config": {"url": "http://169.254.169.254/metadata/v1/user-data", "format": "csv"},
    }).json()["id"]
    result = http.post(f"/data-sources/{ds_id}/test", headers=tenant.secret).json()
    assert result["ok"] is False and "public website" in result["message"]
    assert http.post(f"/data-sources/{ds_id}/preview", headers=tenant.secret).status_code == 422


@pytest.mark.parametrize("domain", ["evil.com", "169.254.169.254", "x.myshopify.com.evil.com", "x.myshopify.com/../", "localhost"])
def test_shopify_talks_only_to_a_myshopify_domain(domain):
    with pytest.raises(ConnectorError):
        ShopifyConnector({"shop_domain": domain}, {"access_token": "t"})._base_url()


def test_shopify_accepts_its_domain():
    assert ShopifyConnector({"shop_domain": "https://My-Shop.myshopify.com/"}, {"access_token": "t"})._base_url().startswith("https://my-shop.myshopify.com/")
