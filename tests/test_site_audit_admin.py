"""The audit in the back-office: the list of every audit run (who, which site, which score, which email),
the full report and its PDF for an admin whatever the visitor unlocked, the leads export, an admin's own
audits recorded as such - and the follow-up email 48 hours after a full report was asked for, sent only
to an address without a catalog on LIKYLY. No real SMTP, no real site."""
import re
import uuid
from datetime import timedelta

import pytest

import app as app_module
import audit_followup
import audit_pdf
import db
import site_audit
from test_site_audit import WOO_HOME, WOO_PRODUCT, audits, fake_fetch  # noqa: F401 - `audits` is a fixture


def _session(monkeypatch, is_admin=True, email="admin@likyly.com"):
    claims = {"sub": f"user-{uuid.uuid4().hex[:6]}", "email": email, "aal": "aal2", "app_metadata": {"is_admin": is_admin}}
    monkeypatch.setattr(app_module, "_decode_supabase_jwt", lambda authorization: claims)
    return {"Authorization": "Bearer fake"}


def _result(lang="fr"):
    with site_audit.language(lang):
        return site_audit.run_audit("boutique.example/produit/chaussure-trail/", fake_fetch({
            "https://boutique.example/produit/chaussure-trail/": (200, WOO_PRODUCT),
            "https://boutique.example/": (200, WOO_HOME),
        }))


def _lead(email, hours_ago=49, lang="fr", run_by_admin=False):
    """A stored audit whose full report `email` asked for `hours_ago` hours ago."""
    result = _result(lang)
    row = db.create_site_audit(result["url"], result["host"], result["score"], result, "ip-test", run_by_admin=run_by_admin)
    db.set_site_audit_email(row["token"], email)
    with db.SessionLocal() as session:
        session.query(db.SiteAuditModel).filter_by(token=row["token"]).update(
            {"email_submitted_at": db.utcnow() - timedelta(hours=hours_ago)})
        session.commit()
    return row["token"]


# ---------------------------------------------------------------------------- back-office routes

def test_admin_audit_routes_are_admin_only(http, monkeypatch):
    assert http.get("/admin/audits").status_code == 401
    headers = _session(monkeypatch, is_admin=False)
    for path in ("/admin/audits", "/admin/audits/leads.csv", "/admin/audits/whatever", "/admin/audits/whatever/pdf"):
        assert http.get(path, headers=headers).status_code == 403, path
    assert http.post("/admin/audits/followups/run", headers=headers).status_code == 403


def test_admin_sees_every_audit_its_full_report_and_pdf(http, audits, monkeypatch):  # noqa: F811
    created = http.post("/audits", json={"url": "boutique.example/produit/chaussure-trail/"}, headers=audits["headers"])
    assert created.status_code == 201, created.text
    token = created.json()["token"]
    assert created.json()["unlocked"] is False  # the visitor gave no email

    admin = _session(monkeypatch)
    listing = http.get("/admin/audits", params={"search": "boutique.example"}, headers=admin)
    assert listing.status_code == 200, listing.text
    body = listing.json()
    line = next(item for item in body["items"] if item["token"] == token)
    assert line["host"] == "boutique.example" and line["score"] == created.json()["score"] and line["email"] is None
    assert line["run_by_email"] is None and line["run_by_admin"] is False and line["cms"] == "WooCommerce"
    assert "result" not in line and body["total"] >= 1 and body["followup_after_hours"] == 48
    assert {"audits", "audits_30d", "sites", "emails", "followups_sent"} <= set(body["stats"])

    full = http.get(f"/admin/audits/{token}", headers=admin).json()
    assert full["unlocked"] is True and full["blocks"] and full["next_step"] and all("detail" in k for k in full["kpis"])

    pdf = http.get(f"/admin/audits/{token}/pdf", headers=admin)
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF-")
    assert pdf.headers["content-type"] == "application/pdf"
    assert 'filename="likyly-audit-boutique.example-' in pdf.headers["content-disposition"]
    assert http.get("/admin/audits/nope", headers=admin).status_code == 404

    # The visitor leaves an email: it shows in the list and in the leads export.
    email = f"lead-{uuid.uuid4().hex[:6]}@boutique.example"
    assert http.post(f"/audits/{token}/email", json={"email": email}, headers=audits["headers"]).status_code == 200
    with_email = http.get("/admin/audits", params={"with_email": "true", "search": email}, headers=admin).json()
    assert [item["token"] for item in with_email["items"]] == [token] and with_email["items"][0]["email"] == email
    csv = http.get("/admin/audits/leads.csv", headers=admin)
    assert csv.status_code == 200 and csv.headers["content-type"].startswith("text/csv")
    assert email in csv.text and csv.text.lstrip("﻿").startswith("email,sites,audits")


def test_an_admin_audit_is_recorded_as_such_and_skips_the_visitor_limits(http, audits, monkeypatch):  # noqa: F811
    admin = {**audits["headers"], **_session(monkeypatch, email="boss@likyly.com")}
    monkeypatch.setattr(app_module.site_audits, "AUDITS_PER_HOUR", 1)
    tokens = []
    for _ in range(2):  # past the (lowered) hourly limit: an admin isn't held by it
        created = http.post("/audits", json={"url": "boutique.example/produit/chaussure-trail/"}, headers=admin)
        assert created.status_code == 201, created.text
        tokens.append(created.json()["token"])
    row = db.get_site_audit(tokens[0])
    assert row["run_by_email"] == "boss@likyly.com" and row["run_by_admin"] is True
    listed = http.get("/admin/audits", params={"hide_admin": "true", "search": "boutique.example"}, headers=admin).json()
    assert not set(tokens) & {item["token"] for item in listed["items"]}

    # A visitor at the same limit is turned away; a bad token is just a visitor.
    visitor = {"X-Forwarded-For": f"2001:db8::{uuid.uuid4().hex[:4]}:{uuid.uuid4().hex[:4]}, 10.0.0.1", "Authorization": "Bearer broken"}
    monkeypatch.setattr(app_module, "_decode_supabase_jwt", lambda authorization: (_ for _ in ()).throw(app_module.HTTPException(status_code=401)))
    assert http.post("/audits", json={"url": "boutique.example/produit/chaussure-trail/"}, headers=visitor).status_code == 201
    assert http.post("/audits", json={"url": "boutique.example/produit/chaussure-trail/"}, headers=visitor).status_code == 429


def test_pdf_holds_the_whole_report_in_its_language():
    for lang in ("fr", "en"):
        result = _result(lang)
        row = {"token": "t", "url": result["url"], "host": result["host"], "score": result["score"], "result": result,
               "created_at": db.utcnow(), "email": "camille@boutique.example"}
        pdf = audit_pdf.build_pdf(row)
        assert pdf.startswith(b"%PDF-") and len(pdf) > 5000
    assert audit_pdf.plain("“Vous aimerez aussi” — 12 € œuvre 🚀 漢") == "\"Vous aimerez aussi\" - 12 EUR oeuvre  "


# ---------------------------------------------------------------------------- follow-up email

@pytest.fixture
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(audit_followup, "deliver", lambda message, settings: sent.append(message))
    monkeypatch.setattr(audit_followup, "smtp_settings", lambda: {"sender": "noreply@likyly.test"})
    monkeypatch.setattr(audit_followup, "FOLLOWUP_SINCE", None)
    return sent


def _to(outbox, email):
    return [m for m in outbox if m["To"] == email]


def test_followup_without_an_account_invites_to_create_one_with_the_pdf(outbox):
    email = f"new-{uuid.uuid4().hex[:6]}@boutique.example"
    token = _lead(email)
    counts = audit_followup.run_due()
    assert counts.get("sent", 0) >= 1
    (message,) = _to(outbox, email)
    assert message["Subject"] == "Votre audit de boutique.example : on vous aide à corriger ?"
    assert message["Reply-To"] == "support@likyly.com"
    html = message.get_body(("html",)).get_content()
    text = message.get_body(("plain",)).get_content()
    assert "/login?mode=signup&amp;utm_source=audit" in html and "Créer mon compte" in html
    assert "support@likyly.com" in html and "discord.gg/xKt6U69UU" in html and "discord.gg/xKt6U69UU" in text
    assert "Auto-recommandation" in html  # the checks to fix first
    assert "{{" not in html
    for part in (html, text, message["Subject"]):
        assert not re.search(r"gratuit|\bfree\b", part, re.IGNORECASE)
    (attachment,) = list(message.iter_attachments())
    assert attachment.get_content_type() == "application/pdf" and attachment.get_filename().startswith("likyly-audit-boutique.example-")
    assert attachment.get_content().startswith(b"%PDF-")
    row = db.get_site_audit(token)
    assert row["followup_status"] == "sent" and row["followup_at"] is not None

    # Once per address: a second audit of the same address gets nothing.
    second = _lead(email.upper())
    audit_followup.run_due()
    assert len(_to(outbox, email)) == 1 and not _to(outbox, email.upper())
    assert db.get_site_audit(second)["followup_status"] == "skipped"


def test_followup_in_english_for_an_english_report(outbox):
    email = f"en-{uuid.uuid4().hex[:6]}@shop.example"
    _lead(email, lang="en")
    audit_followup.run_due()
    (message,) = _to(outbox, email)
    assert message["Subject"] == "Your audit of boutique.example: can we help you fix it?"
    html = message.get_body(("html",)).get_content()
    assert "/en/login?mode=signup" in html and "Create my account" in html
    assert not re.search(r"\bfree\b", html + message.get_body(("plain",)).get_content(), re.IGNORECASE)


def test_no_followup_for_an_address_that_already_has_a_catalog(outbox, seeded):
    email = f"client-{uuid.uuid4().hex[:6]}@boutique.example"
    db.set_client_contact_email(seeded.client_id, email)
    token = _lead(email)
    audit_followup.run_due()
    assert not _to(outbox, email)
    assert db.get_site_audit(token)["followup_status"] == "skipped_catalog"


def test_an_account_without_a_catalog_is_asked_to_connect_one(outbox, tenant):
    email = f"empty-{uuid.uuid4().hex[:6]}@boutique.example"
    db.set_client_contact_email(tenant.client_id, email)
    _lead(email)
    audit_followup.run_due()
    (message,) = _to(outbox, email)
    html = message.get_body(("html",)).get_content()
    assert "Connecter mon catalogue" in html and "/account?utm_source=audit" in html and "mode=signup" not in html


def test_followup_waits_48_hours_and_leaves_old_audits_and_internal_ones_alone(outbox):
    recent = f"recent-{uuid.uuid4().hex[:6]}@boutique.example"
    old = f"old-{uuid.uuid4().hex[:6]}@boutique.example"
    admins = f"prospect-{uuid.uuid4().hex[:6]}@boutique.example"
    internal = f"team-{uuid.uuid4().hex[:6]}@likyly.com"
    tokens = {
        recent: _lead(recent, hours_ago=47),
        old: _lead(old, hours_ago=24 * 15),
        admins: _lead(admins, run_by_admin=True),
        internal: _lead(internal),
    }
    audit_followup.run_due()
    for email in tokens:
        assert not _to(outbox, email), email
    assert db.get_site_audit(tokens[recent])["followup_status"] is None  # its turn comes
    assert db.get_site_audit(tokens[old])["followup_status"] is None  # past the window: never
    assert db.get_site_audit(tokens[admins])["followup_status"] == "skipped"
    assert db.get_site_audit(tokens[internal])["followup_status"] == "skipped"


def test_leads_from_before_the_followup_shipped_are_never_emailed(outbox, monkeypatch):
    email = f"backlog-{uuid.uuid4().hex[:6]}@boutique.example"
    token = _lead(email, hours_ago=72)
    monkeypatch.setattr(audit_followup, "FOLLOWUP_SINCE", db.utcnow() - timedelta(hours=60))
    audit_followup.run_due()
    assert not _to(outbox, email) and db.get_site_audit(token)["followup_status"] is None


def test_without_smtp_the_followup_waits(monkeypatch):
    monkeypatch.setattr(audit_followup, "smtp_settings", lambda: None)
    monkeypatch.setattr(audit_followup, "FOLLOWUP_SINCE", None)
    email = f"nosmtp-{uuid.uuid4().hex[:6]}@boutique.example"
    token = _lead(email)
    audit_followup.run_due()
    assert db.get_site_audit(token)["followup_status"] is None


def test_admin_can_send_the_due_followups_now(http, monkeypatch, outbox):
    email = f"manual-{uuid.uuid4().hex[:6]}@boutique.example"
    _lead(email)
    answer = http.post("/admin/audits/followups/run", headers=_session(monkeypatch))
    assert answer.status_code == 200 and answer.json()["counts"].get("sent", 0) >= 1
    assert _to(outbox, email)
