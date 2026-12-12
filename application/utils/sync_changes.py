"""What a sync changed, product by product, for its change log (db.record_sync_changes): the
sync engine and the push ingress compare each item with what the catalog held just before
writing it. Pure functions - no database access here."""
from typing import Any, Iterable, Optional

# The fields the console names, in the order a product card reads; any other property that
# changed is named by its own key.
_ORDER = ["title", "description", "price", "stock", "image", "url", "category", "categories"]
MAX_FIELDS = 12


def changed_fields(before: dict[str, Any], title: str, description: Optional[str], properties: dict[str, Any]) -> list[str]:
    """The fields that differ between what the catalog held (`before`) and what is written now."""
    fields: list[str] = []
    if (before.get("title") or "") != (title or ""):
        fields.append("title")
    if (before.get("description") or "") != (description or ""):
        fields.append("description")
    old = before.get("properties") or {}
    for key in set(old) | set(properties):
        if old.get(key) != properties.get(key):
            fields.append(key)
    # "category" already says it: the list of categories changes with it.
    if "category" in fields and "categories" in fields:
        fields.remove("categories")
    rank = {name: i for i, name in enumerate(_ORDER)}
    return sorted(fields, key=lambda f: (rank.get(f, len(_ORDER)), f))[:MAX_FIELDS]


def upsert_changes(before: dict[str, dict], written: Iterable[tuple[str, str, Optional[str], dict[str, Any]]]) -> list[dict]:
    """`written`: (external_id, title, description, properties as stored) of each item the
    catalog accepted. Added when the catalog didn't hold it, updated with the fields that
    changed, nothing when it is identical."""
    changes: list[dict] = []
    for external_id, title, description, properties in written:
        old = before.get(external_id)
        if old is None:
            changes.append({"external_id": external_id, "title": title, "action": "added"})
            continue
        fields = changed_fields(old, title, description, properties)
        if fields:
            changes.append({"external_id": external_id, "title": title, "action": "updated", "fields": fields})
    return changes


def removed_changes(before: dict[str, dict], external_ids: Iterable[str]) -> list[dict]:
    """Removed: only the ids the catalog really held (a deletion of an unknown id changes nothing)."""
    return [
        {"external_id": external_id, "title": before[external_id].get("title"), "action": "removed"}
        for external_id in external_ids if external_id in before
    ]


def rejected_changes(errors: Iterable[dict[str, Any]], titles: dict[str, str]) -> list[dict]:
    """The items the catalog refused (a plan limit...), with the reason, when they carry an id."""
    return [
        {"external_id": str(e["id"]), "title": titles.get(str(e["id"])), "action": "rejected", "message": e.get("message") or e.get("error")}
        for e in errors if e.get("id")
    ]
