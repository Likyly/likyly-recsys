"""Signed user ids for the public key.

The public key is in every page of a site: anyone can read it. A call made with it that names a
`user_id` (recommendations "for this customer", events, identify) could otherwise be made for any
customer - and customer ids are often sequential (Shopify customer 7841..., WordPress user 12).
So the site's own server signs the id it puts in the page:

    user_token = HMAC-SHA256(key = SHA-256 hex of the secret key, message = user_id), in hex

(the hash, not the raw key: LIKYLY only stores that hash, and any secret key of the workspace -
its own, or the one a platform app got for its shop - signs). The SDKs, the WordPress plugin and
the Shopify app compute it; the secret key never reaches the browser.

What a public-key call with a `user_id` gets:
- a valid user_token: the user_id is used as it is;
- no or a wrong user_token, in a workspace whose integration already signs (one valid token was
  received - LIKYLY then knows unsigned calls are not its own), or that asked for it in the
  console: the user_id is ignored - the visitor is treated as anonymous (recommendations), the
  event keeps its session only, identify is refused;
- otherwise (an integration that doesn't sign yet): used as before, so no live site breaks.
A secret-key call is never asked for a token: it comes from the store's own server.
"""
import hashlib
import hmac
import os
import sys
import time
from typing import Optional

current_dir = os.path.dirname(os.path.abspath(__file__))
_utils_dir = os.path.abspath(os.path.join(current_dir, "../utils"))
if _utils_dir not in sys.path:
    sys.path.insert(0, _utils_dir)

import db  # noqa: E402
from observability import log_event  # noqa: E402

_CACHE_SECONDS = 60
_keys: dict[int, tuple[float, list[str]]] = {}
_policy: dict[int, tuple[float, bool]] = {}


def sign_user_id(secret_key: str, user_id: str) -> str:
    """What a site's server puts next to the user_id (see the module docstring)."""
    return token_for_hash(db.hash_api_key(secret_key), user_id)


def token_for_hash(secret_key_hash: str, user_id: str) -> str:
    return hmac.new(secret_key_hash.encode("utf-8"), str(user_id).encode("utf-8"), hashlib.sha256).hexdigest()


def _key_hashes(client_id: int) -> list[str]:
    cached = _keys.get(client_id)
    if cached and time.monotonic() - cached[0] < _CACHE_SECONDS:
        return cached[1]
    hashes = db.secret_key_hashes_for_client(client_id)
    _keys[client_id] = (time.monotonic(), hashes)
    return hashes


def is_valid(client_id: int, user_id: str, token: Optional[str]) -> bool:
    if not token or not user_id:
        return False
    token = token.strip().lower()
    return any(hmac.compare_digest(token_for_hash(h, user_id), token) for h in _key_hashes(client_id))


def enforced(client_id: int) -> bool:
    cached = _policy.get(client_id)
    if cached and time.monotonic() - cached[0] < _CACHE_SECONDS:
        return cached[1]
    policy = db.get_user_token_policy(client_id)
    value = bool(policy["required"] or policy["signed_since"])
    _policy[client_id] = (time.monotonic(), value)
    return value


def _mark_signed(client_id: int) -> None:
    if not enforced(client_id):
        db.mark_user_tokens_seen(client_id)
        _policy[client_id] = (time.monotonic(), True)
        log_event("user_tokens_enforced", client_id=client_id)


def clear() -> None:
    _keys.clear()
    _policy.clear()


def resolve(client_id: int, scope: str, user_id: Optional[str], token: Optional[str], where: str) -> Optional[str]:
    """The user_id a call may act on: `user_id` itself, or None when the public key named a
    customer it can't prove it's serving (see the module docstring)."""
    if not user_id or scope == "secret":
        return user_id
    if is_valid(client_id, user_id, token):
        _mark_signed(client_id)
        return user_id
    if enforced(client_id):
        log_event("unsigned_user_id_ignored", client_id=client_id, where=where, token_sent=bool(token))
        return None
    log_event("unsigned_user_id", client_id=client_id, where=where)
    return user_id
