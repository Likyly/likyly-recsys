"""Signed user ids: with the public key (readable in any page), a call naming a customer is made for
that customer only with the user_token the site's server computed - once the workspace's
integration signs (or the console asks for it). Unsigned integrations keep working until then."""
import uuid

import pytest
from sqlalchemy import text

import app as app_module
import db
import user_tokens

Q = {"data_product_type": "shop"}


@pytest.fixture
def shop(monkeypatch, http):
    uid = f"supabase-user-tokens-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(app_module, "_decode_supabase_jwt", lambda authorization: {"sub": uid, "email": "tokens@example.com"})
    auth = {"Authorization": "Bearer fake"}
    created = http.post("/clients/me", headers=auth).json()
    secret = {"X-API-Key": created["secret_key"]}
    for sku in ("a", "b", "c"):
        assert http.put(f"/items/{sku}", params=Q, headers=secret, json={"title": f"Item {sku}", "description": "running shoe"}).status_code == 201
    # Customer 42 viewed "a" (recorded by the store's server).
    assert http.post("/events/view", params=Q, headers=secret, json={"user_id": "42", "item_id": "a"}).status_code == 200
    placement = http.post("/placements", headers=secret, json={
        "slug": "for-you", "name": "For you", "context_type": "homepage", "product_type": "shop",
        "limit": 4, "strategy": "auto", "signals": {"required": [], "optional": ["user_id", "session_id"]},
    })
    assert placement.status_code == 201, placement.text
    return {
        "auth": auth, "secret": secret, "public": {"X-API-Key": created["public_key"]},
        "secret_key": created["secret_key"], "client_id": created["client_id"],
    }


def _users_of(client_id: int) -> list:
    with db.SessionLocal() as session:
        return [r[0] for r in session.execute(text(
            "SELECT user_id FROM interactions WHERE client_id = :c AND session_id = 'sess' ORDER BY id"), {"c": client_id})]


def test_the_token_is_an_hmac_of_the_user_id_keyed_with_the_secret_key_hash():
    import hashlib
    import hmac
    key = hashlib.sha256(b"sk_live_x").hexdigest().encode()
    assert user_tokens.sign_user_id("sk_live_x", "42") == hmac.new(key, b"42", hashlib.sha256).hexdigest()


def test_an_integration_that_does_not_sign_keeps_working(http, shop):
    """Nothing breaks for a live site until its integration signs."""
    assert http.post("/getRec", params=Q, headers=shop["public"], json={"user_id": "42", "count": 3}).status_code == 200
    assert http.get("/getRec/sessionForUser/42/3", params=Q, headers=shop["public"]).status_code == 200
    assert http.post("/events/identify", params=Q, headers=shop["public"], json={"user_id": "42", "session_id": "s0"}).status_code == 200
    assert user_tokens.enforced(shop["client_id"]) is False


def test_the_first_signed_call_switches_unsigned_ones_off(http, shop):
    token = user_tokens.sign_user_id(shop["secret_key"], "42")
    signed = http.post("/placements/for-you/recommend", headers=shop["public"], json={"context": {"user_id": "42", "user_token": token}})
    assert signed.status_code == 200, signed.text
    assert user_tokens.enforced(shop["client_id"]) is True
    assert db.get_user_token_policy(shop["client_id"])["signed_since"] is not None

    # From now on, naming customer 42 without the token...
    assert http.get("/getRec/sessionForUser/42/3", params=Q, headers=shop["public"]).status_code == 403
    assert http.get("/getRec/collaborative/42/3", params=Q, headers=shop["public"]).status_code == 403
    assert http.post("/events/identify", params=Q, headers=shop["public"], json={"user_id": "42", "session_id": "s1"}).status_code == 403
    # ...or with a wrong one, or another customer's, gets nothing about them.
    wrong = user_tokens.sign_user_id(shop["secret_key"], "43")
    assert http.get("/getRec/sessionForUser/42/3", params={**Q, "user_token": wrong}, headers=shop["public"]).status_code == 403
    # Recommendations are answered as for an anonymous visitor, never with the customer's history.
    anonymous = http.post("/getRec", params=Q, headers=shop["public"], json={"user_id": "42", "count": 3})
    assert anonymous.status_code == 200 and anonymous.json()["strategy"] != "session"
    # With the token, everything works.
    assert http.get("/getRec/sessionForUser/42/3", params={**Q, "user_token": token}, headers=shop["public"]).status_code == 200
    assert http.post("/events/identify", params=Q, headers=shop["public"], json={"user_id": "42", "session_id": "s1", "user_token": token}).status_code == 200
    # The secret key (the store's server) never needs one.
    assert http.get("/getRec/sessionForUser/42/3", params=Q, headers=shop["secret"]).status_code == 200


def test_an_unsigned_event_keeps_its_session_only(http, shop):
    db.set_require_user_token(shop["client_id"], True)
    token = user_tokens.sign_user_id(shop["secret_key"], "42")
    assert http.post("/events/view", params=Q, headers=shop["public"], json={"user_id": "42", "session_id": "sess", "item_id": "b"}).status_code == 200
    assert http.post("/events/view", params=Q, headers=shop["public"], json={"user_id": "42", "session_id": "sess", "item_id": "c", "user_token": token}).status_code == 200
    assert _users_of(shop["client_id"])[0] is None  # recorded, for the session only
    assert _users_of(shop["client_id"])[1] is not None  # signed: the customer's
    # An unsigned event with nothing but a user_id can't be recorded for anyone.
    refused = http.post("/events/view", params=Q, headers=shop["public"], json={"user_id": "42", "item_id": "b"})
    assert refused.status_code == 403 and "user_token" in refused.json()["detail"]


def test_the_console_can_require_tokens_right_away(http, shop):
    policy = http.get("/clients/me/user-tokens", headers=shop["auth"]).json()
    assert policy == {"required": False, "signed_since": None, "enforced": False}
    updated = http.put("/clients/me/user-tokens", headers=shop["auth"], json={"required": True})
    assert updated.status_code == 200 and updated.json()["enforced"] is True
    assert http.get("/getRec/sessionForUser/42/3", params=Q, headers=shop["public"]).status_code == 403


def test_a_shopify_shops_secret_key_signs_too(http, shop):
    """The secret key a platform app got for its shop (platform_links.key_hash) is one of the workspace's."""
    with db.SessionLocal() as session:
        session.execute(text(
            "INSERT INTO platform_links (client_id, platform, external_id, key_hash) VALUES (:c, 'shopify', 'x.myshopify.com', :h)"),
            {"c": shop["client_id"], "h": db.hash_api_key("sk_shop_key")})
        session.commit()
    token = user_tokens.sign_user_id("sk_shop_key", "42")
    assert user_tokens.is_valid(shop["client_id"], "42", token)
    assert not user_tokens.is_valid(shop["client_id"], "42", user_tokens.sign_user_id("sk_someone_else", "42"))
