"""The console's "Ressemblance" tab of a catalog: which characteristics count when LIKYLY looks for
products that are alike, with which weight, and what a choice would change before it is saved
(see attribute_similarity.py for the calculation)."""
from typing import Any, Optional

import attribute_similarity
import db
import rec_cache
from db import KIND_ITEM, resolve_internal_ids
from recommender import SIMILARITY_PLANS, present_records, rec_content, similarity_weights


class NotFoundError(Exception):
    pass


class PlanLimitError(Exception):
    pass


class ValidationError(Exception):
    pass


def settings(client_id: int, catalog: str) -> dict[str, Any]:
    """Every characteristic of the catalog's items with its weight (0: doesn't count). One that
    counts but that no item has any more is listed too, so it can be turned off."""
    if catalog not in db.list_catalog_names(client_id):
        raise NotFoundError(f"No index '{catalog}' for this account")
    weights = db.get_catalog_similarity(client_id, catalog)
    _, properties = db.fetch_catalog_attributes(client_id, catalog)
    found = attribute_similarity.describe(properties)
    known = {c["name"] for c in found}
    gone = [{"name": n, "kind": "text", "filled": 0, "distinct": 0, "issue": "missing", "examples": []} for n in weights if n not in known]
    return {
        "editable": db.get_client_plan(client_id) in SIMILARITY_PLANS,
        "item_count": len(properties),
        "max_active": attribute_similarity.MAX_ACTIVE,
        "characteristics": [{**c, "weight": weights.get(c["name"], 0)} for c in found + gone],
    }


def _checked(client_id: int, catalog: str, weights: dict[str, float]) -> dict[str, float]:
    if catalog not in db.list_catalog_names(client_id):
        raise NotFoundError(f"No index '{catalog}' for this account")
    if db.get_client_plan(client_id) not in SIMILARITY_PLANS:
        raise PlanLimitError()
    active = {name: w for name, w in weights.items() if w}
    if any(w not in attribute_similarity.WEIGHTS for w in active.values()):
        raise ValidationError(f"A weight is 0 (off) or one of {', '.join(str(w) for w in attribute_similarity.WEIGHTS)}")
    if len(active) > attribute_similarity.MAX_ACTIVE:
        raise ValidationError(f"{attribute_similarity.MAX_ACTIVE} characteristics at most can count")
    _, properties = db.fetch_catalog_attributes(client_id, catalog)
    known = {c["name"] for c in attribute_similarity.describe(properties)} | set(db.get_catalog_similarity(client_id, catalog))
    unknown = set(active) - known
    if unknown:
        raise ValidationError(f"No product of this catalog has: {', '.join(sorted(unknown))}")
    return active


def save(client_id: int, catalog: str, weights: dict[str, float]) -> dict[str, Any]:
    db.save_catalog_similarity(client_id, catalog, _checked(client_id, catalog, weights))
    rec_cache.bump_catalog(client_id, catalog)  # the answers kept were ranked the old way
    return settings(client_id, catalog)


def _shown(client_id: int, catalog: str, work_id: int, count: int, weights: dict[str, float]) -> list[dict[str, Any]]:
    records = rec_content(client_id, catalog, work_id, count, weights=weights)
    return [
        {
            "item_id": item["item_id"], "title": item["title"],
            "image": item["properties"].get("image") if isinstance(item["properties"].get("image"), str) else None,
            "shared": (item.get("explanation") or {}).get("shared_characteristics") or [],
        }
        for item in present_records(client_id, catalog, records, legacy=False)
    ]


def preview(client_id: int, catalog: str, item_id: str, weights: dict[str, float], count: int = 6) -> dict[str, Any]:
    """The products most like `item_id`: as they are ranked today, and with `weights`."""
    tried = _checked(client_id, catalog, weights)
    work_id: Optional[int] = resolve_internal_ids(client_id, catalog, KIND_ITEM, [item_id]).get(item_id)
    if work_id is None:
        raise NotFoundError(f"No item '{item_id}' in index '{catalog}'")
    return {
        "current": _shown(client_id, catalog, work_id, count, similarity_weights(client_id, catalog)),
        "tried": _shown(client_id, catalog, work_id, count, tried),
    }
