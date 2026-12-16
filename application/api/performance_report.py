"""The performance report: how the recommendations did over a window, for the whole workspace
(every catalog, one section each) or one catalog - what GET /analytics/report answers and the
MCP tool get_performance_report hands to Claude or ChatGPT. Then the same report as a PDF, behind
a signed link that works without a key for LINK_DAYS days, so it can be opened from the chat or
sent by email.

What it shows comes first and stays first: products seen, clicks, click-through rate - per
catalog, per block and per product. Purchases and revenue come last, and only when the catalog
has some (a shop; a streaming site or a magazine has none).

The link: /analytics/report/pdf/{token}, where token = base64url(JSON of the request: workspace,
catalog, window, language, expiry) + "." + HMAC-SHA256 of that, keyed by the workspace's secret
key hash (what user_tokens.py signs with, under another label). Nothing is stored: the PDF is
drawn again at each download, from the figures of that same window. Rotating the secret key
cuts every link already given; a deactivated workspace's links stop working too.
"""
import base64
import hashlib
import hmac
import json
import os
import sys
import time
from datetime import date, datetime, timezone
from typing import Any, Optional

current_dir = os.path.dirname(os.path.abspath(__file__))
_utils_dir = os.path.abspath(os.path.join(current_dir, "../utils"))
if _utils_dir not in sys.path:
    sys.path.insert(0, _utils_dir)

from fpdf import FPDF  # noqa: E402
from fpdf.enums import XPos, YPos  # noqa: E402

import db  # noqa: E402
from audit_pdf import BG, BLUE, BORDER, INK, LOGO, MINT, MUTED, PARIS, plain  # noqa: E402

LINK_DAYS = 7
TOP_ITEMS = 5
PUBLIC_API_URL = os.environ.get("LIKYLY_PUBLIC_API_URL", "https://api.likyly.com").rstrip("/")


class ReportError(Exception):
    """A report that can't be made as asked (an unknown catalog): a 404 for the caller."""


# --------------------------------------------------------------------------------------- the figures

def build_report(client_id: int, start: Optional[date], end: Optional[date], catalog: Optional[str], lang: str) -> dict[str, Any]:
    """The report's figures, as GET /analytics/report answers them (without the link)."""
    from analytics import resolve_analytics_window  # analytics.py imports this module

    plan = db.get_client_plan(client_id)
    limits = db.get_plan_limits(plan)
    since, until, start_date, end_date = resolve_analytics_window(plan, start, end, default_days=30)
    names = db.list_catalog_names(client_id)
    if catalog is not None and catalog not in names:
        raise ReportError(f"No catalog named {catalog!r} in this workspace. Its catalogs: {', '.join(names) or 'none yet'}.")
    by_catalog = db.recommendation_performance_by_catalog(client_id, since, until)
    placement_rows = db.recommendation_performance_by_placement_with_revenue(client_id, since, until)
    meta = {p["slug"]: p for p in db.list_placements(client_id)}
    labels = db.catalog_labels(client_id)
    zero = {"recommendations_served": 0, "impressions": 0, "clicks": 0, "ctr": 0.0, "purchases": 0, "revenue": 0.0}

    sections = []
    for name in [catalog] if catalog is not None else names:
        figures = by_catalog.get(name, zero)
        placements = [
            {**row, "name": (meta.get(row["placement"]) or {}).get("name") or row["placement"]}
            for row in placement_rows if (meta.get(row["placement"]) or {}).get("product_type") == name
        ]
        placements.sort(key=lambda r: (-r["clicks"], -r["impressions"], r["placement"]))
        top = db.recommendation_top_items(client_id, since, until, limit=TOP_ITEMS, product_type=name) if limits["analytics_detail"] else None
        sections.append({
            "catalog": name, "label": labels.get(name) or name, **figures,
            "placements": placements,
            "top_items": [{k: item[k] for k in ("item_id", "title", "recommended", "impressions", "clicks", "ctr", "purchases", "revenue")} for item in top] if top is not None else None,
        })

    totals = {key: sum(s[key] for s in sections) for key in ("recommendations_served", "impressions", "clicks", "purchases")}
    totals["revenue"] = round(sum(s["revenue"] for s in sections), 2)
    totals["ctr"] = round(totals["clicks"] / totals["impressions"], 4) if totals["impressions"] else 0.0
    client = db.get_client_self_by_id(client_id) or {}
    return {
        "start": start_date.isoformat(), "end": end_date.isoformat(), "plan": plan,
        "window_days": (end_date - start_date).days + 1, "max_window_days": limits["analytics_window_days"],
        "workspace": client.get("display_name") or client.get("name") or "",
        "catalog": catalog, "language": lang,
        "currency": db.attributed_purchase_currency(client_id, since, until),
        "totals": totals,
        "catalogs": sections,
    }


# --------------------------------------------------------------------------------------- the link

def _key(secret_key_hash: str) -> bytes:
    return f"likyly-report-link:{secret_key_hash}".encode("utf-8")


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def report_link(client_id: int, report: dict[str, Any], now: Optional[float] = None) -> tuple[Optional[str], Optional[datetime]]:
    """(url, expires_at) of the report's PDF, or (None, None) when the workspace has no secret key
    to sign with."""
    hashes = db.secret_key_hashes_for_client(client_id)
    if not hashes:
        return None, None
    expires = int((now if now is not None else time.time()) + LINK_DAYS * 86400)
    payload = {"c": client_id, "k": report["catalog"], "s": report["start"], "e": report["end"], "l": report["language"], "x": expires}
    body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = hmac.new(_key(hashes[0]), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{PUBLIC_API_URL}/analytics/report/pdf/{body}.{signature}", datetime.fromtimestamp(expires, tz=timezone.utc)


def read_link(token: str, now: Optional[float] = None) -> tuple[str, Optional[dict[str, Any]]]:
    """("ok", payload), ("expired", None) or ("invalid", None)."""
    body, _, signature = token.partition(".")
    try:
        payload = json.loads(_unb64(body))
        client_id = int(payload["c"])
    except (ValueError, KeyError, TypeError):
        return "invalid", None
    signature = signature.lower()
    if not any(hmac.compare_digest(hmac.new(_key(h), body.encode("ascii"), hashlib.sha256).hexdigest(), signature)
               for h in db.secret_key_hashes_for_client(client_id)):
        return "invalid", None
    if int(payload.get("x") or 0) < (now if now is not None else time.time()):
        return "expired", None
    return "ok", payload


def report_for_link(payload: dict[str, Any]) -> dict[str, Any]:
    return build_report(
        int(payload["c"]), date.fromisoformat(payload["s"]), date.fromisoformat(payload["e"]),
        payload.get("k"), "en" if payload.get("l") == "en" else "fr",
    )


# --------------------------------------------------------------------------------------- the PDF

def _n(value: float, lang: str) -> str:
    text = f"{int(round(value)):,}"
    return text.replace(",", " ") if lang == "fr" else text


def _pct(ratio: float, lang: str) -> str:
    text = f"{ratio * 100:.1f}"
    return f"{text.replace('.', ',')} %" if lang == "fr" else f"{text}%"


def _money(value: float, currency: Optional[str], lang: str) -> str:
    amount = f"{value:,.2f}"
    if lang == "fr":
        amount = amount.replace(",", " ").replace(".", ",")
    return f"{amount} {currency}" if currency else amount


def _day(iso: str, lang: str) -> str:
    d = date.fromisoformat(iso)
    return d.strftime("%d/%m/%Y") if lang == "fr" else f"{d:%B} {d.day}, {d.year}"


class _Pdf(FPDF):
    def __init__(self, lang: str, workspace: str, period: str):
        super().__init__(orientation="P", unit="mm", format="A4")
        self.lang = lang
        self.workspace = workspace
        self.period = period
        self.set_margins(18, 30, 18)
        self.set_auto_page_break(True, margin=22)
        self.set_creator("LIKYLY")
        self.set_author("LIKYLY")

    def t(self, fr: str, en: str) -> str:
        return plain(fr if self.lang == "fr" else en)

    def header(self):
        if LOGO.exists():
            self.image(str(LOGO), x=18, y=11, h=9)
        self.set_xy(100, 11)
        self.set_font("Helvetica", "B", 9)
        self.set_text_color(*INK)
        self.cell(92, 5, plain(self.workspace), align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.set_x(100)
        self.set_font("Helvetica", "", 8)
        self.set_text_color(*MUTED)
        self.cell(92, 4, self.t(f"Performance des recommandations - {self.period}", f"Recommendation performance - {self.period}"), align="R")
        self.set_draw_color(*BORDER)
        self.set_line_width(0.3)
        self.line(18, 24, 192, 24)
        self.set_y(30)

    def footer(self):
        self.set_y(-15)
        self.set_draw_color(*BORDER)
        self.line(18, self.get_y() - 2, 192, self.get_y() - 2)
        self.set_font("Helvetica", "", 7.5)
        self.set_text_color(*MUTED)
        self.cell(140, 4, self.t(f"Rapport LIKYLY préparé pour {self.workspace} - www.likyly.com", f"LIKYLY report prepared for {self.workspace} - www.likyly.com"))
        self.cell(34, 4, f"{self.page_no()} / {{nb}}", align="R")

    def h2(self, text: str, room: float = 40):
        if self.get_y() + room > self.page_break_trigger:
            self.add_page()
        self.ln(4)
        self.set_font("Helvetica", "B", 13)
        self.set_text_color(*INK)
        self.cell(0, 7, plain(text), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.ln(1.5)

    def note(self, text: str):
        self.set_font("Helvetica", "", 9)
        self.set_text_color(*MUTED)
        self.multi_cell(0, 4.6, plain(text), new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    def tiles(self, tiles: list[tuple[str, str]]):
        """A row of key figures: big value, small label."""
        gap = 4
        width = (self.epw - gap * (len(tiles) - 1)) / len(tiles)
        top = self.get_y()
        for i, (value, label) in enumerate(tiles):
            x = self.l_margin + i * (width + gap)
            self.set_fill_color(*BG)
            self.set_draw_color(*BORDER)
            self.rect(x, top, width, 24, style="DF", round_corners=True, corner_radius=2.5)
            self.set_xy(x + 4, top + 4)
            self.set_font("Helvetica", "B", 17)
            self.set_text_color(*INK)
            self.cell(width - 8, 9, plain(value))
            self.set_xy(x + 4, top + 14.5)
            self.set_font("Helvetica", "", 8)
            self.set_text_color(*MUTED)
            self.cell(width - 8, 5, plain(label))
        self.set_y(top + 28)

    def table(self, head: list[str], widths: list[float], rows: list[list[str]], bars: Optional[list[float]] = None, first_bold: bool = False):
        """A plain table; `bars` (0..1 per row) draws a click-through bar under the last column."""
        if self.get_y() + 8 + 7 * min(len(rows), 3) > self.page_break_trigger:
            self.add_page()
        self.set_font("Helvetica", "B", 8)
        self.set_text_color(*MUTED)
        for i, (label, w) in enumerate(zip(head, widths)):
            self.cell(w, 6, plain(label), align="L" if i == 0 else "R")
        self.ln(6)
        for r, row in enumerate(rows):
            if self.get_y() + 7.5 > self.page_break_trigger:
                self.add_page()
            y = self.get_y()
            self.set_draw_color(*BORDER)
            self.line(self.l_margin, y, self.l_margin + sum(widths), y)
            for i, (value, w) in enumerate(zip(row, widths)):
                self.set_font("Helvetica", "B" if (i == 0 and first_bold) or i == len(row) - 1 else "", 9.5)
                self.set_text_color(*INK)
                text = plain(value)
                while i == 0 and len(text) > 4 and self.get_string_width(text) > w - 2:
                    text = text[:-4] + "..."
                self.set_xy(self.l_margin + sum(widths[:i]), y + 0.8)
                self.cell(w, 6, text, align="L" if i == 0 else "R")
            if bars is not None:
                w = widths[-1] * 0.8
                x = self.l_margin + sum(widths) - w
                self.set_fill_color(*BORDER)
                self.rect(x, y + 6.6, w, 0.9, style="F")
                self.set_fill_color(*(MINT if r == 0 else BLUE))
                self.rect(x, y + 6.6, max(0.6, w * max(0.0, min(1.0, bars[r]))), 0.9, style="F")
            self.set_y(y + 8)
        self.ln(2)


def build_pdf(report: dict[str, Any]) -> bytes:
    lang = report["language"]
    period = f"{_day(report['start'], lang)} - {_day(report['end'], lang)}"
    pdf = _Pdf(lang, report["workspace"] or "LIKYLY", period)
    t = pdf.t
    pdf.set_title(t(f"Rapport LIKYLY - {report['workspace']}", f"LIKYLY report - {report['workspace']}"))
    pdf.add_page()

    sections = report["catalogs"]
    totals = report["totals"]
    currency = report["currency"]
    pdf.set_font("Helvetica", "B", 20)
    pdf.set_text_color(*INK)
    pdf.cell(0, 10, t("Performance des recommandations", "Recommendation performance"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font("Helvetica", "", 10.5)
    pdf.set_text_color(*MUTED)
    scope = (t(f"Catalogue {sections[0]['label']}", f"Catalog {sections[0]['label']}") if report["catalog"]
             else t(f"{len(sections)} catalogue{'s' if len(sections) > 1 else ''}", f"{len(sections)} catalog{'s' if len(sections) != 1 else ''}"))
    pdf.cell(0, 6, plain(f"{report['workspace']} - {scope} - {period} ({report['window_days']} {t('jours', 'days')})"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(5)

    tiles = [
        (_n(totals["impressions"], lang), t("produits vus dans les blocs", "products seen in the blocks")),
        (_n(totals["clicks"], lang), t("clics", "clicks")),
        (_pct(totals["ctr"], lang), t("taux de clic", "click-through rate")),
        (_n(totals["recommendations_served"], lang), t("blocs affichés", "blocks served")),
    ]
    pdf.tiles(tiles)
    if not totals["impressions"] and not totals["recommendations_served"]:
        pdf.note(t("Aucune activité sur cette période : les blocs n'ont pas encore été affichés, ou le suivi des vues n'est pas installé.",
                   "No activity over this period: the blocks haven't been shown yet, or view tracking isn't installed."))

    if len(sections) > 1:
        pdf.h2(t("Par catalogue", "By catalog"))
        ranked = sorted(sections, key=lambda s: (-s["ctr"], -s["clicks"]))
        best = max((s["ctr"] for s in ranked), default=0) or 1
        pdf.table(
            [t("Catalogue", "Catalog"), t("Vus", "Seen"), t("Clics", "Clicks"), t("Taux de clic", "CTR")],
            [84, 30, 30, 30],
            [[s["label"], _n(s["impressions"], lang), _n(s["clicks"], lang), _pct(s["ctr"], lang)] for s in ranked],
            bars=[s["ctr"] / best for s in ranked], first_bold=True,
        )
        if ranked and ranked[0]["impressions"] and totals["ctr"]:
            lead = ranked[0]
            pdf.note(t(f"{lead['label']} est le catalogue le plus cliqué : {_pct(lead['ctr'], lang)}, contre {_pct(totals['ctr'], lang)} en moyenne.",
                       f"{lead['label']} is the most clicked catalog: {_pct(lead['ctr'], lang)}, against {_pct(totals['ctr'], lang)} on average."))

    for s in sections:
        pdf.h2(t(f"Catalogue {s['label']}", f"Catalog {s['label']}"), room=60)
        pdf.set_font("Helvetica", "", 9.5)
        pdf.set_text_color(*INK)
        pdf.cell(0, 5, plain(t(
            f"{_n(s['impressions'], lang)} produits vus, {_n(s['clicks'], lang)} clics, taux de clic {_pct(s['ctr'], lang)}, {_n(s['recommendations_served'], lang)} blocs affichés.",
            f"{_n(s['impressions'], lang)} products seen, {_n(s['clicks'], lang)} clicks, click-through rate {_pct(s['ctr'], lang)}, {_n(s['recommendations_served'], lang)} blocks served.",
        )), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.ln(3)
        if s["placements"]:
            pdf.set_font("Helvetica", "B", 10)
            pdf.cell(0, 6, t("Les blocs", "The blocks"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            best = max(p["ctr"] for p in s["placements"]) or 1
            pdf.table(
                [t("Bloc", "Block"), t("Vus", "Seen"), t("Clics", "Clicks"), t("Taux de clic", "CTR")],
                [84, 30, 30, 30],
                [[p["name"], _n(p["impressions"], lang), _n(p["clicks"], lang), _pct(p["ctr"], lang)] for p in s["placements"]],
                bars=[p["ctr"] / best for p in s["placements"]],
            )
        if s["top_items"]:
            pdf.set_font("Helvetica", "B", 10)
            pdf.set_text_color(*INK)
            pdf.cell(0, 6, t("Les plus cliqués quand ils étaient recommandés", "Clicked most when recommended"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.table(
                [t("Produit", "Item"), t("Vus", "Seen"), t("Clics", "Clicks"), t("Taux de clic", "CTR")],
                [84, 30, 30, 30],
                [[f"{i + 1}. {item['title'] or item['item_id']}", _n(item["impressions"], lang), _n(item["clicks"], lang), _pct(item["ctr"], lang)]
                 for i, item in enumerate(s["top_items"])],
            )
        if s["purchases"]:
            pdf.note(t(
                f"Achats venus d'une recommandation : {_n(s['purchases'], lang)}" + (f", pour {_money(s['revenue'], currency, lang)}." if s["revenue"] else "."),
                f"Purchases that came from a recommendation: {_n(s['purchases'], lang)}" + (f", for {_money(s['revenue'], currency, lang)}." if s["revenue"] else "."),
            ))

    pdf.ln(4)
    made = datetime.now(PARIS)
    pdf.note(t(
        f"Chiffres mesurés par LIKYLY sur les vues et les clics des blocs de recommandation, le {made:%d/%m/%Y} à {made:%H:%M} (heure de Paris). "
        "Vus : produits affichés dans un bloc. Taux de clic : clics / vus.",
        f"Figures measured by LIKYLY on the views and clicks of the recommendation blocks, on {made:%B} {made.day}, {made.year} at {made:%H:%M} (Paris time). "
        "Seen: products shown in a block. Click-through rate: clicks / seen.",
    ))
    return bytes(pdf.output())


def pdf_filename(report: dict[str, Any]) -> str:
    name = "".join(c if c.isalnum() or c in ".-" else "-" for c in (report["workspace"] or "likyly").lower())[:60].strip("-") or "likyly"
    catalog = f"-{report['catalog']}" if report["catalog"] else ""
    catalog = "".join(c if c.isalnum() or c in ".-" else "-" for c in catalog)[:40]
    return f"likyly-report-{name}{catalog}-{report['start']}-{report['end']}.pdf"
