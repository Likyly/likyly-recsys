"""The audit report as a PDF: what the back-office downloads (GET /admin/audits/{token}/pdf) and what
the follow-up email attaches (audit_followup.py). The full report, whatever the visitor unlocked:
score, every check with what to do, the blocks found, the next step - with the LIKYLY logo and
"Confidentiel" on every page.

Drawn with fpdf2 and its built-in Helvetica, so no font file ships with the API: the text is brought
down to Latin-1 first (typographic quotes and dashes become their plain forms, what has no Latin-1
form is dropped) - product names from the audited page can hold anything.
"""
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from fpdf import FPDF
from fpdf.enums import XPos, YPos

import site_audit

LOGO = Path(__file__).resolve().parent / "assets" / "likyly-logo.png"
PARIS = ZoneInfo("Europe/Paris")

# Brand colours (likyly-website design/tokens), as RGB.
INK = (7, 26, 61)
BLUE = (47, 107, 255)
MINT = (32, 198, 165)
AMBER = (246, 169, 42)
CORAL = (255, 91, 114)
MUTED = (92, 107, 130)
BORDER = (227, 233, 242)
BG = (247, 249, 252)

STATUS = {
    "pass": (("OK", "OK"), MINT, (236, 251, 247)),
    "warn": (("À améliorer", "To improve"), AMBER, (255, 248, 235)),
    "fail": (("Problème", "Problem"), CORAL, (255, 241, 243)),
    "unknown": (("Non mesuré", "Not measured"), MUTED, BG),
    "info": (("Info", "Info"), BLUE, (241, 245, 255)),
}
STATUS_ORDER = {"fail": 0, "warn": 1, "pass": 2, "unknown": 3, "info": 4}
GRADE_COLOR = {"A": MINT, "B": MINT, "C": AMBER, "D": CORAL, "E": CORAL}
# The same words as the website's report (likyly-website, AuditReportView.tsx BLOCK_KIND).
BLOCK_KIND = {
    "similar": ("Non vérifié", "Not verified"),
    "behavior": ("Appris des autres clients, d'après son titre", "Learned from other customers, judging by its title"),
    "personal": ("Historique du visiteur", "Visitor history"),
    "manual": ("Choisi à la main", "Hand-picked"),
    "fixed": ("Collection fixe (constaté)", "Fixed collection (observed)"),
    "random": ("Tiré au hasard (constaté)", "Random (observed)"),
    "vendor": ("Outil tiers", "Third-party tool"),
    "unknown": ("Type non identifié", "Unidentified type"),
}
READ_BY = {
    "robot": ("robot (code HTML)", "robot (HTML code)"),
    "rendered": ("robot et navigateur d'audit", "robot and audit browser"),
    "browser": ("navigateur du visiteur", "the visitor's browser"),
    "paste": ("code source collé", "pasted source code"),
}

# Characters Helvetica (Latin-1) doesn't have, and what they become.
_PLAIN = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "“": '"', "”": '"', "„": '"',
    "–": "-", "—": "-", "−": "-", "…": "...", "•": "-", " ": " ",
    " ": " ", " ": " ", "→": "->", "←": "<-", "✓": "v", "€": "EUR",
    "œ": "oe", "Œ": "OE", "™": "(TM)",
})


def plain(value: Any) -> str:
    """Text Helvetica can draw: Latin-1 only, accents kept."""
    text = unicodedata.normalize("NFC", str(value if value is not None else "")).translate(_PLAIN)
    out = []
    for char in text:
        if ord(char) < 256:
            out.append(char)
            continue
        decomposed = unicodedata.normalize("NFKD", char)
        out.append("".join(c for c in decomposed if ord(c) < 256 and not unicodedata.combining(c)))
    return "".join(out)


def tr(pair: tuple[str, str]) -> str:
    return site_audit.t(*pair)


def date_label(when: Optional[datetime]) -> str:
    if when is None:
        return ""
    local = when.astimezone(PARIS) if when.tzinfo else when
    return site_audit.t(local.strftime("%d/%m/%Y"), f"{local:%B} {local.day}, {local.year}")


class _Report(FPDF):
    def __init__(self, recipient: str, when: str):
        super().__init__(orientation="P", unit="mm", format="A4")
        self.recipient = recipient
        self.when = when
        self.set_margins(18, 30, 18)
        self.set_auto_page_break(True, margin=22)
        self.set_creator("LIKYLY")
        self.set_author("LIKYLY")

    def header(self):
        if LOGO.exists():
            self.image(str(LOGO), x=18, y=11, h=9)
        self.set_xy(110, 11)
        self.set_font("Helvetica", "B", 9)
        self.set_text_color(*CORAL)
        self.cell(82, 5, plain(site_audit.t("CONFIDENTIEL", "CONFIDENTIAL")), align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.set_x(110)
        self.set_font("Helvetica", "", 8)
        self.set_text_color(*MUTED)
        self.cell(82, 4, plain(site_audit.t(f"Audit de recommandations - {self.when}", f"Recommendation audit - {self.when}")), align="R")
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
        self.cell(140, 4, plain(site_audit.t(f"Document confidentiel préparé par LIKYLY pour {self.recipient}. Ne pas diffuser.",
                                             f"Confidential document prepared by LIKYLY for {self.recipient}. Do not distribute.")))
        self.cell(34, 4, f"{self.page_no()} / {{nb}}", align="R")

    # --- building blocks --------------------------------------------------------------------

    def h2(self, text: str):
        if self.get_y() > 245:
            self.add_page()
        self.ln(4)
        self.set_font("Helvetica", "B", 13)
        self.set_text_color(*INK)
        self.multi_cell(0, 7, plain(text), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.ln(1.5)

    def para(self, text: Optional[str], size: float = 10, color=INK, style: str = "", height: float = 5, indent: float = 0):
        if not text:
            return
        self.set_x(self.l_margin + indent)
        self.set_font("Helvetica", style, size)
        self.set_text_color(*color)
        self.multi_cell(self.epw - indent, height, plain(text), align="L", new_x=XPos.LMARGIN, new_y=YPos.NEXT)


def _score_card(pdf: _Report, row: dict[str, Any], r: dict[str, Any]) -> None:
    t = site_audit.t
    top = pdf.get_y()
    vendors = ", ".join(v.get("label", "") for v in r.get("vendors") or []) or t("aucun détecté", "none found")
    read_by = READ_BY["rendered"] if r.get("rendered") else READ_BY.get(r.get("source") or "robot", READ_BY["robot"])
    facts = [
        (t("Page analysée", "Page analyzed"), r.get("final_url") or r.get("url") or row.get("url")),
        (t("Technologie", "Technology"), (r.get("cms") or {}).get("label")),
        (t("Type de page", "Page type"), (r.get("page_type") or {}).get("label")),
        (t("Outil de recommandation", "Recommendation tool"), vendors),
        (t("Blocs trouvés", "Blocks found"), str(len(r.get("blocks") or []) + len(r.get("home_blocks") or []))),
        (t("Lu par", "Read by"), tr(read_by)),
    ]
    if row.get("email"):
        facts.append((t("Demandé par", "Requested by"), row["email"]))
    height = 10 + 5.2 * len(facts)
    pdf.set_fill_color(*BG)
    pdf.set_draw_color(*BORDER)
    pdf.rect(18, top, 174, height, style="DF", round_corners=True, corner_radius=3)
    pdf.line(58, top + 4, 58, top + height - 4)
    score = r.get("score")
    pdf.set_xy(18, top + height / 2 - 9)
    if score is not None:
        pdf.set_font("Helvetica", "B", 30)
        pdf.set_text_color(*GRADE_COLOR.get(str(r.get("grade")), INK))
        pdf.cell(40, 12, str(int(score)), align="C", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_x(18)
        pdf.set_font("Helvetica", "B", 8.5)
        pdf.set_text_color(*MUTED)
        pdf.cell(40, 5, plain(t(f"/ 100 - note {r.get('grade') or '-'}", f"/ 100 - grade {r.get('grade') or '-'}")), align="C")
    else:
        pdf.set_font("Helvetica", "B", 22)
        pdf.set_text_color(*MUTED)
        pdf.cell(40, 12, "-", align="C", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_x(18)
        pdf.set_font("Helvetica", "B", 8.5)
        pdf.cell(40, 5, plain(t("audit partiel", "partial audit")), align="C")
    y = top + 5
    for label, value in facts:
        pdf.set_xy(63, y)
        pdf.set_font("Helvetica", "B", 9)
        pdf.set_text_color(*INK)
        pdf.cell(42, 5.2, plain(label))
        pdf.set_font("Helvetica", "", 9)
        value = plain(value or "-")
        if len(value) > 70:
            value = value[:67] + "..."
        pdf.cell(85, 5.2, value)
        y += 5.2
    pdf.set_y(top + height + 4)


Part = tuple[Optional[str], float, str, float, float]  # text, size, style, line height, indent


def _keep_together(pdf: _Report, parts: list[Part]) -> None:
    """A new page first when these paragraphs (text, size, style, line height, indent) don't fit in
    what is left of this one - so a check or a block is never cut in two (unless it is taller than a page)."""
    height = 0.0
    for text, size, style, line, indent in parts:
        if not text:
            continue
        pdf.set_font("Helvetica", style, size)
        lines = pdf.multi_cell(pdf.epw - indent, line, plain(text), dry_run=True, output="LINES")
        height += line * len(lines)  # type: ignore[arg-type]  # output="LINES": a list of lines
    if pdf.get_y() + height > pdf.page_break_trigger and height < pdf.page_break_trigger - pdf.t_margin:
        pdf.add_page()


def _kpi(pdf: _Report, kpi: dict[str, Any]) -> None:
    t = site_audit.t
    labels, accent, _tint = STATUS.get(str(kpi.get("status")), STATUS["unknown"])
    advice = t(f"À faire : {kpi['advice']}", f"To do: {kpi['advice']}") if kpi.get("advice") and kpi.get("status") != "pass" else None
    parts: list[Part] = [
        (tr(labels).upper(), 7.5, "B", 4.5, 4),
        (kpi.get("label"), 10.5, "B", 5, 4),
        (kpi.get("about"), 8.5, "", 4.2, 4),
        (kpi.get("summary"), 9.5, "", 4.8, 4),
        (kpi.get("detail"), 8.5, "", 4.2, 4),
        (advice, 9.5, "", 4.8, 4),
    ]
    _keep_together(pdf, parts)
    top = pdf.get_y()
    page = pdf.page_no()
    colors = [accent, INK, MUTED, INK, MUTED, INK]
    for (text, size, style, line, indent), color in zip(parts, colors):
        pdf.para(text, size=size, style=style, color=color, height=line, indent=indent)
    if pdf.page_no() == page:
        pdf.set_fill_color(*accent)
        pdf.rect(pdf.l_margin, top + 0.5, 1.4, max(pdf.get_y() - top - 1, 3), style="F")
    pdf.ln(3.5)


def _blocks(pdf: _Report, title: str, blocks: list[dict[str, Any]]) -> None:
    t = site_audit.t
    blocks = [b for b in blocks if b.get("items") or b.get("title")]
    if not blocks:
        return
    pdf.h2(title)
    for block in blocks:
        kind = t("Propre à chaque fiche (constaté)", "Specific to each page (observed)") \
            if block.get("kind") == "similar" and block.get("verified") == "varies" else tr(BLOCK_KIND.get(str(block.get("kind")), BLOCK_KIND["unknown"]))
        names = []
        for item in (block.get("items") or [])[:12]:
            name = item.get("name") or item.get("url") or ""
            names.append(name + (t(" (indisponible)", " (unavailable)") if item.get("unavailable") else ""))
        parts: list[Part] = [
            (f"{site_audit.q(block.get('title') or '-')}  ({block.get('item_count', len(block.get('items') or []))})", 10, "B", 5, 0),
            (kind + (t(" - sponsorisé", " - sponsored") if block.get("sponsored") else ""), 8.5, "", 4.2, 0),
            ("- " + "\n- ".join(names) if names else None, 8.5, "", 4.2, 3),
        ]
        _keep_together(pdf, parts)
        for (text, size, style, line, indent), color in zip(parts, [INK, MUTED, INK]):
            pdf.para(text, size=size, style=style, color=color, height=line, indent=indent)
        pdf.ln(2.5)


def build_pdf(row: dict[str, Any]) -> bytes:
    """The PDF of one stored audit (a db.get_site_audit row), in the language it was made in."""
    result = row.get("result") or {}
    lang = "en" if result.get("language") == "en" else "fr"
    with site_audit.language(lang):
        return bytes(_build(row, result))


def _build(row: dict[str, Any], r: dict[str, Any]) -> bytearray:
    t = site_audit.t
    host = r.get("host") or row.get("host") or ""
    pdf = _Report(recipient=plain(row.get("email") or host), when=date_label(row.get("created_at")))
    pdf.set_title(plain(t(f"Audit de recommandations - {host}", f"Recommendation audit - {host}")))
    pdf.set_subject(plain(t("Rapport d'audit LIKYLY (confidentiel)", "LIKYLY audit report (confidential)")))
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 20)
    pdf.set_text_color(*INK)
    pdf.cell(0, 10, plain(t("Audit des recommandations", "Recommendation audit")), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font("Helvetica", "B", 13)
    pdf.set_text_color(*BLUE)
    pdf.cell(0, 7, plain(host), link=r.get("final_url") or "", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    if r.get("item_name"):
        pdf.para(t(f"Analysé depuis la page « {r['item_name']} ».", f"Analyzed from the page \"{r['item_name']}\"."), size=9.5, color=MUTED)
    pdf.ln(3)
    _score_card(pdf, row, r)
    if r.get("score") is None:
        pdf.para(t("Les recommandations de cette page se chargent dans le navigateur : l'audit n'a pas pu en lire assez pour donner une note. "
                   "Les contrôles mesurés sont détaillés ci-dessous.",
                   "This page's recommendations load in the browser: the audit couldn't read enough of them to give a score. "
                   "The checks that could be measured are detailed below."), size=9, color=MUTED)

    pdf.h2(t("Les contrôles", "The checks"))
    for kpi in sorted(r.get("kpis") or [], key=lambda k: STATUS_ORDER.get(k.get("status"), 9)):
        _kpi(pdf, kpi)

    _blocks(pdf, t("Les blocs de recommandation de la page", "The page's recommendation blocks"), r.get("blocks") or [])
    _blocks(pdf, t("Les blocs de la page d'accueil", "The home page's blocks"), r.get("home_blocks") or [])
    if r.get("compared_with"):
        compared = r["compared_with"]
        pdf.para(t(f"Comparé avec une autre fiche : {compared.get('name') or compared.get('url')}",
                   f"Compared with another page: {compared.get('name') or compared.get('url')}"), size=8.5, color=MUTED)

    if r.get("notes"):
        pdf.h2(t("À noter", "Notes"))
        for note in r["notes"]:
            pdf.para(f"- {note}", size=9, color=MUTED, height=4.6)

    step = r.get("next_step") or {}
    if step:
        pdf.h2(t("Et maintenant ?", "What now?"))
        pdf.para(step.get("title"), size=10.5, style="B")
        pdf.para(step.get("text"), size=9.5, height=4.8)
        href = step.get("href") or "/"
        url = f"https://www.likyly.com{'/en' if lang_is_en() and href.startswith('/') else ''}{href}" if href.startswith("/") else href
        pdf.set_font("Helvetica", "U", 9.5)
        pdf.set_text_color(*BLUE)
        pdf.cell(0, 6, plain(url), link=url, new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    pdf.ln(4)
    pdf.para(t("Une question sur ce rapport, ou besoin d'aide pour l'installation ? support@likyly.com - Discord : discord.gg/xKt6U69UU",
               "A question about this report, or help with the installation? support@likyly.com - Discord: discord.gg/xKt6U69UU"),
             size=8.5, color=MUTED, height=4.4)
    return pdf.output()


def lang_is_en() -> bool:
    return site_audit.current_language() == "en"


def pdf_filename(row: dict[str, Any]) -> str:
    host = "".join(c if c.isalnum() or c in ".-" else "-" for c in (row.get("host") or "site"))[:80]
    when = row.get("created_at")
    return f"likyly-audit-{host}-{when:%Y-%m-%d}.pdf" if when else f"likyly-audit-{host}.pdf"
