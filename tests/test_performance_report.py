"""GET /analytics/report - the performance report per workspace (one section per catalog) or per
catalog, and its PDF behind a signed link (GET /analytics/report/pdf/{token}, no key)."""
import time
from urllib.parse import urlparse

import db
import performance_report
from test_analytics_api import _event, _placement, _recommend


def _activity(http, tenant):
    _placement(http, tenant, "pdp")
    recommendation_id, items = _recommend(http, tenant, "pdp")
    _event(http, tenant, "impression", items[0], recommendation_id, "pdp")
    _event(http, tenant, "impression", items[1], recommendation_id, "pdp")
    _event(http, tenant, "click", items[0], recommendation_id, "pdp")
    return items


def _path(url: str) -> str:
    return urlparse(url).path


def test_report_covers_every_catalog_and_matches_the_summary(http, seeded):
    items = _activity(http, seeded)
    report = http.get("/analytics/report", headers=seeded.secret).json()
    summary = http.get("/analytics/summary", headers=seeded.secret, params={"start": report["start"], "end": report["end"]}).json()

    assert report["catalog"] is None and report["window_days"] == 30
    assert [c["catalog"] for c in report["catalogs"]] == ["shop"]
    shop = report["catalogs"][0]
    assert (shop["impressions"], shop["clicks"], shop["ctr"]) == (2, 1, 0.5)
    assert (report["totals"]["impressions"], report["totals"]["clicks"]) == (summary["impressions"], summary["clicks"])
    assert shop["placements"][0]["placement"] == "pdp" and shop["placements"][0]["name"] == "pdp"
    assert shop["top_items"][0]["item_id"] == items[0] and shop["top_items"][0]["title"]
    assert report["pdf_url"].startswith("https://api.likyly.com/analytics/report/pdf/")


def test_one_catalog_and_an_unknown_one(http, seeded):
    _activity(http, seeded)
    report = http.get("/analytics/report", headers=seeded.secret, params={"catalog": "shop"}).json()
    assert report["catalog"] == "shop" and len(report["catalogs"]) == 1
    missing = http.get("/analytics/report", headers=seeded.secret, params={"catalog": "nope"})
    assert missing.status_code == 404 and "shop" in missing.json()["detail"]


def test_the_public_key_cannot_read_it(http, seeded):
    assert http.get("/analytics/report", headers=seeded.public).status_code == 403
    assert http.get("/analytics/report").status_code == 401


def test_the_link_opens_the_pdf_without_a_key(http, seeded):
    _activity(http, seeded)
    for lang in ("fr", "en"):
        report = http.get("/analytics/report", headers=seeded.secret, params={"lang": lang}).json()
        response = http.get(_path(report["pdf_url"]))
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/pdf"
        assert response.content.startswith(b"%PDF")
        assert "likyly-report-" in response.headers["content-disposition"]


def test_a_tampered_link_is_refused(http, seeded):
    report = http.get("/analytics/report", headers=seeded.secret).json()
    token = _path(report["pdf_url"]).rsplit("/", 1)[1]
    body, signature = token.split(".")
    forged = performance_report._b64(performance_report._unb64(body).replace(
        f'"c":{seeded.client_id}'.encode(), f'"c":{seeded.client_id + 1}'.encode()))
    assert http.get(f"/analytics/report/pdf/{forged}.{signature}").status_code == 404
    assert http.get(f"/analytics/report/pdf/{body}.{'0' * 64}").status_code == 404
    assert http.get("/analytics/report/pdf/not-a-token").status_code == 404


def test_another_workspace_cannot_sign_for_this_one(http, seeded, other_tenant):
    report = performance_report.build_report(seeded.client_id, None, None, None, "en")
    url, _ = performance_report.report_link(other_tenant.client_id, {**report})
    token = _path(url).rsplit("/", 1)[1]
    body, signature = token.split(".")
    forged = performance_report._b64(performance_report._unb64(body).replace(
        f'"c":{other_tenant.client_id}'.encode(), f'"c":{seeded.client_id}'.encode()))
    assert http.get(f"/analytics/report/pdf/{forged}.{signature}").status_code == 404


def test_an_expired_link_says_so(http, seeded):
    report = performance_report.build_report(seeded.client_id, None, None, None, "fr")
    url, expires = performance_report.report_link(seeded.client_id, report, now=time.time() - 8 * 86400)
    assert expires.timestamp() < time.time()
    response = http.get(_path(url))
    assert response.status_code == 410 and "expired" in response.json()["detail"]


def test_a_new_secret_key_cuts_the_links_already_given(http, seeded):
    report = http.get("/analytics/report", headers=seeded.secret).json()
    assert http.get(_path(report["pdf_url"])).status_code == 200
    _rotate(seeded.client_id)
    assert http.get(_path(report["pdf_url"])).status_code == 404


def _rotate(client_id: int) -> None:
    from db import ClientModel, SessionLocal
    with SessionLocal() as session:
        client = session.get(ClientModel, client_id)
        client.secret_key_hash = db.hash_api_key("lk_rotated_for_the_test")
        session.commit()


def test_a_workspace_without_activity_still_gets_a_report(http, tenant):
    db.save_catalog(tenant.client_id, "magazine", "Le magazine")
    report = http.get("/analytics/report", headers=tenant.secret, params={"lang": "fr"}).json()
    assert report["totals"]["impressions"] == 0
    assert [(c["catalog"], c["label"]) for c in report["catalogs"]] == [("magazine", "Le magazine")]
    assert http.get(_path(report["pdf_url"])).content.startswith(b"%PDF")
