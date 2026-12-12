"""Accounts on a blocked email domain (sign-ups seen abusing the service) are refused on every
console route: no workspace, no keys, no welcome email."""
import app as app_module


def _session(monkeypatch, email, sub="blocked-user-1"):
    claims = {"sub": sub, "email": email, "aal": "aal2"}
    monkeypatch.setattr(app_module, "_decode_supabase_jwt", lambda authorization: claims)
    return {"Authorization": "Bearer fake"}


def test_blocked_domain_cannot_create_a_workspace(http, monkeypatch):
    created = []
    monkeypatch.setattr(app_module, "create_client_for_supabase_user", lambda **kw: created.append(kw))
    response = http.post("/clients/me", headers=_session(monkeypatch, "Someone@INACAPMAIL.cl"))
    assert response.status_code == 403
    assert response.json()["detail"] == app_module.BLOCKED_ACCOUNT_DETAIL
    assert created == []


def test_blocked_domain_is_refused_on_reads_too(http, monkeypatch):
    assert http.get("/clients/me", headers=_session(monkeypatch, "x@inacapmail.cl")).status_code == 403


def test_matching_rules():
    blocked = app_module.is_blocked_email
    assert blocked("a@inacapmail.cl")
    assert blocked("a@alumnos.inacapmail.cl")  # subdomain
    assert not blocked("a@notinacapmail.cl")  # look-alike, not a subdomain
    assert not blocked("a@example.com")
    assert not blocked(None)
    assert not blocked("")
