"""Characteristics that count in the similarity between products.

By default two products are alike when their texts are (title, description, category: TF-IDF and
embedding, see recommender.py). A workspace can also make characteristics count, each with a
weight - "same aircraft", "close price":

    score = (TEXT_WEIGHT * text + sum(weight * closeness)) / (TEXT_WEIGHT + sum(weight))

Both sides are between 0 and 1. The closeness of a characteristic:
  * a text or yes/no value: 1 when it is the same (case ignored), else 0;
  * a list (tags): the shared values over all the values of both products;
  * a number: 1 when equal, down to 0 a quarter of the catalog's usual range away.
A characteristic the product on screen doesn't have isn't counted, rather than pulling every
score down; one the other product lacks counts as 0.

With no characteristic on, none of this runs: the ranking is the one it has always been.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Optional, Sequence

import numpy as np
from scipy import sparse

# What the texts weigh next to the characteristics: one at LOW, alone, makes a seventh of the score,
# one at NORMAL a quarter, one at STRONG half of it. The console shows these shares.
TEXT_WEIGHT = 3.0
LOW, NORMAL, STRONG = 0.5, 1, 3
WEIGHTS = (LOW, NORMAL, STRONG)
MAX_ACTIVE = 10
# Properties that say nothing about what a product is.
NOT_COMPARABLE = frozenset({"url", "image", "images", "stock", "in_stock", "id", "sku", "handle", "updated_at", "title", "description"})


def _scalar(value: Any) -> bool:
    return isinstance(value, (str, int, float, bool)) and value != ""


def tokens(value: Any) -> list[str]:
    """What a value is compared on: its text, or each value of a list."""
    values = value if isinstance(value, list) else [value]
    return sorted({" ".join(str(v).split()).casefold() for v in values if _scalar(v)} - {""})


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _spelled(value: Any) -> str:
    """A value as shown to people: true / false, and 12 rather than 12.0."""
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return " ".join(str(value).split())


def _numeric(values: Sequence[Any]) -> bool:
    filled = [v for v in values if v is not None and v != ""]
    return bool(filled) and all(_is_number(v) for v in filled)


class _Numbers:
    def __init__(self, values: Sequence[Any]):
        self.values = np.array([float(v) if _is_number(v) else np.nan for v in values])
        known = self.values[~np.isnan(self.values)]
        low, high = np.percentile(known, [5, 95]) if len(known) else (0.0, 0.0)
        self.reach = (high - low) / 4

    def row(self, i: int) -> Optional[np.ndarray]:
        if np.isnan(self.values[i]):
            return None
        gap = np.abs(self.values - self.values[i])
        close = 1 - gap / self.reach if self.reach > 0 else (gap == 0).astype(float)
        return np.clip(np.nan_to_num(close, nan=0.0), 0.0, 1.0)


class _Tokens:
    def __init__(self, values: Sequence[Any]):
        vocabulary: dict[str, int] = {}
        indices: list[int] = []
        indptr = [0]
        for value in values:
            indices.extend(vocabulary.setdefault(t, len(vocabulary)) for t in tokens(value))
            indptr.append(len(indices))
        self.matrix = sparse.csr_matrix((np.ones(len(indices)), indices, indptr), shape=(len(values), max(len(vocabulary), 1)))
        self.sizes = np.diff(indptr).astype(float)

    def row(self, i: int) -> Optional[np.ndarray]:
        if self.sizes[i] == 0:
            return None
        shared = np.asarray((self.matrix @ self.matrix[i].T).todense()).ravel()
        return shared / (self.sizes + self.sizes[i] - shared)


class AttributeIndex:
    """The chosen characteristics of a whole catalog, ready to compare. Never modified once built:
    a copy (hot_cache hands out copies) is itself."""

    def __init__(self, work_ids: Sequence[int], columns: dict[str, Sequence[Any]]):
        self.work_ids = [int(w) for w in work_ids]
        self.columns = {name: (_Numbers(v) if _numeric(v) else _Tokens(v)) for name, v in columns.items()}

    def __deepcopy__(self, memo: dict) -> "AttributeIndex":
        return self


class BlendedSimilarity:
    """Stands for the text similarity matrix (`matrix[i]`, `matrix[i, j]`, `.shape`), with the
    characteristics counted in. Rows are computed when asked for."""

    def __init__(self, text: np.ndarray, index: AttributeIndex, weights: dict[str, float]):
        self.text = text
        self.shape = text.shape
        self._index = index
        self._weights = {name: float(w) for name, w in weights.items() if name in index.columns}
        self._rows: dict[int, np.ndarray] = {}

    def closeness(self, i: int) -> dict[str, np.ndarray]:
        """Each characteristic the product has, with its closeness to every other product."""
        rows = {name: self._index.columns[name].row(i) for name in self._weights}
        return {name: row for name, row in rows.items() if row is not None}

    def blend(self, i: int, text: np.ndarray, positions: Optional[np.ndarray] = None) -> np.ndarray:
        """`text` (0 to 1) with the characteristics counted in, for the products at `positions` (all by default)."""
        score, total = TEXT_WEIGHT * np.asarray(text, dtype=float), TEXT_WEIGHT
        for name, row in self.closeness(i).items():
            score = score + self._weights[name] * (row if positions is None else row[positions])
            total += self._weights[name]
        return score / total

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, tuple):
            return self[key[0]][key[1]]
        i = int(key)
        if i not in self._rows:
            text = np.array(self.text[i], dtype=float)
            others = np.delete(text, i)
            peak = others.max() if len(others) else 0.0
            self._rows[i] = self.blend(i, np.clip(text / peak, 0.0, 1.0) if peak > 0 else text * 0.0)
        return self._rows[i]


def describe(properties: Sequence[Optional[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Every characteristic of a catalog's items: how many items have it, how many different
    values, the commonest ones, and whether it can tell products apart - `issue` is "unique" when
    hardly two products share a value, "same" when they all do (for a number, all those that have one), else null."""
    items = [p or {} for p in properties]
    # A catalog sends its category twice, alone and as a list: the list only says more when it has several.
    several = any(isinstance(p.get("categories"), list) and len(p["categories"]) > 1 for p in items)
    skipped = NOT_COMPARABLE | ({"category"} if several else {"categories"})
    names = sorted({k for p in items for k in p} - skipped)
    found = []
    for name in names:
        values = [p[name] for p in items if p.get(name) not in (None, "", [], {})]
        per_item = [t for t in (tokens(v) for v in values) if t]
        if not per_item or any(t[0].startswith(("http://", "https://")) for t in per_item[:20]):
            continue
        counts = Counter(t for ts in per_item for t in ts)
        spelled = {t: _spelled(v) for value in values for v in (value if isinstance(value, list) else [value]) if _scalar(v) for t in tokens(v)}
        numeric = _numeric(values)
        sharing = sum(1 for ts in per_item if any(counts[t] > 1 for t in ts)) / len(per_item)
        issue = "same" if len(counts) == 1 and (numeric or len(per_item) == len(items)) else "unique" if not numeric and sharing < 0.1 else None
        found.append({
            "name": name, "kind": "number" if numeric else "list" if any(isinstance(v, list) for v in values) else "text",
            "filled": len(per_item), "distinct": len(counts), "issue": issue,
            "examples": [spelled[t][:60] for t, _ in counts.most_common(3)],
        })
    return found
