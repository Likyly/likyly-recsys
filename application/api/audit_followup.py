"""The audit's follow-up: one email, FOLLOWUP_AFTER (48 hours) after a visitor asked for the full report
of www.likyly.com/audit, with the report attached as a PDF (audit_pdf.py) and a way into LIKYLY.

Who gets it - checked when it is due, not when the report was asked for:
  * an address that already has a workspace with a catalog on LIKYLY (clients.contact_email follows
    the account's email; a catalog = items or a catalog connection): nobody, status "skipped_catalog";
  * an account without a catalog yet: the email, its button opens the console to connect one;
  * no account: the email, its button creates the account.
One follow-up per address, ever, whatever the number of audits (status "skipped" on the others), none
for an audit run by an admin of LIKYLY (the back-office's own audits) or for a likyly.com address.
Audits whose report was asked for more than MAX_AGE ago are left alone (no surprise email weeks later),
and so are those asked for before FOLLOWUP_SINCE, the day the follow-up shipped: the leads from before
are in the back-office and its CSV export, never emailed in a batch.

Sent by the API with the SMTP settings of every other email (upgrade_requests.smtp_settings) - the same
SMTP as Supabase's, which can't send a scheduled email of its own. Runs every hour in a thread started
by app.py (start_hourly_followups); run_due() can be called by hand.

Templates: email_templates/audit-followup.{fr,en}.html, built by likyly-website/emails/build.mjs.
"""
import html
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import Any, Optional

import audit_pdf
import db
import site_audit
from observability import log_event
from upgrade_requests import deliver, smtp_settings

FOLLOWUP_AFTER = timedelta(hours=48)
MAX_AGE = timedelta(days=14)
FOLLOWUP_SINCE: Optional[datetime] = datetime(2026, 12, 9, tzinfo=timezone.utc)
CHECK_EVERY_SECONDS = 3600
TEMPLATES = Path(__file__).resolve().parent / "email_templates"
INTERNAL_DOMAINS = ("@likyly.com",)
DISCORD_URL = "https://www.likyly.com/discord"
C = {"ink": "#071A3D", "blue": "#2F6BFF", "amber": "#F6A92A", "coral": "#FF5B72", "muted": "#5C6B82", "border": "#E3E9F2"}
FONT = "Inter, -apple-system, 'Segoe UI', Helvetica, Arial, sans-serif"
UTM = "utm_source=audit&utm_medium=email&utm_campaign=audit_followup"

logger = logging.getLogger(__name__)


def site_url() -> str:
    return (os.environ.get("PUBLIC_SITE_URL") or "https://www.likyly.com").rstrip("/")


def e(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def account_state(email: str) -> str:
    """"catalog" (a workspace with a catalog), "account" (workspaces, no catalog) or "none"."""
    workspaces = db.workspaces_for_email(email)
    if any((w.get("item_count") or 0) > 0 or (w.get("data_source_count") or 0) > 0 for w in workspaces):
        return "catalog"
    return "account" if workspaces else "none"


def score_text(r: dict[str, Any]) -> str:
    t = site_audit.t
    if r.get("score") is None:
        return t("audit partiel, sans note", "partial audit, no score")
    return t(f"note {int(r['score'])}/100", f"score {int(r['score'])}/100")


def findings_html(r: dict[str, Any]) -> str:
    """The three checks to fix first (problems, then what to improve), as a framed list - or nothing."""
    t = site_audit.t
    order = {"fail": 0, "warn": 1}
    kpis = sorted((k for k in r.get("kpis") or [] if k.get("status") in order), key=lambda k: order[k["status"]])[:3]
    if not kpis:
        return ""
    rows = "".join(
        f'<tr><td width="18" valign="top" style="padding:4px 0 8px;"><div style="width:8px;height:8px;margin-top:6px;border-radius:4px;'
        f'background:{C["coral"] if k["status"] == "fail" else C["amber"]};font-size:0;line-height:0;">&nbsp;</div></td>'
        f'<td valign="top" style="padding:0 0 8px;font:400 14px/1.55 {FONT};color:{C["ink"]};"><strong>{e(k.get("label"))}</strong>'
        f'<br><span style="color:{C["muted"]};">{e(k.get("advice") or k.get("summary"))}</span></td></tr>'
        for k in kpis
    )
    title = t("Les points à corriger en priorité", "What to fix first")
    return (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 20px;">'
        f'<tr><td style="background:#FFF8EB;border:1px solid #FBE2B0;border-left:4px solid {C["amber"]};border-radius:12px;padding:14px 16px;">'
        f'<p style="margin:0 0 10px;font:700 14px/1.4 {FONT};color:{C["ink"]};">{e(title)}</p>'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">{rows}</table></td></tr></table>'
    )


def call_to_action(state: str) -> tuple[str, str, str]:
    """(sentence, button, link) for an address without an account, or with one but no catalog."""
    t = site_audit.t
    prefix = "/en" if site_audit.current_language() == "en" else ""
    if state == "account":
        return (t("Votre compte LIKYLY existe déjà : il ne lui manque que votre catalogue. Connectez-le, vos premiers blocs suivent.",
                  "Your LIKYLY account already exists: it only needs your catalog. Connect it, your first blocks follow."),
                t("Connecter mon catalogue", "Connect my catalog"),
                f"{site_url()}{prefix}/account?{UTM}")
    return (t("Créez votre compte LIKYLY : il se connecte à votre catalogue et ajoute vos premiers blocs de recommandation.",
              "Create your LIKYLY account: it connects to your catalog and adds your first recommendation blocks."),
            t("Créer mon compte", "Create my account"),
            f"{site_url()}{prefix}/login?mode=signup&{UTM}")


def text_body(row: dict[str, Any], state: str) -> str:
    t = site_audit.t
    r = row["result"]
    sentence, label, link = call_to_action(state)
    order = {"fail": 0, "warn": 1}
    kpis = sorted((k for k in r.get("kpis") or [] if k.get("status") in order), key=lambda k: order[k["status"]])[:3]
    lines = [
        t("Bonjour,", "Hello,"), "",
        t(f"Il y a deux jours, vous avez lancé l'audit des recommandations de {r['host']} sur likyly.com ({score_text(r)}). "
          "Le rapport complet est joint à cet email, en PDF.",
          f"Two days ago, you ran the recommendation audit of {r['host']} on likyly.com ({score_text(r)}). "
          "The full report is attached to this email, as a PDF."), "",
    ]
    if kpis:
        lines.append(t("Les points à corriger en priorité :", "What to fix first:"))
        lines += [f"- {k.get('label')} : {k.get('advice') or k.get('summary')}" for k in kpis]
        lines.append("")
    lines += [
        t("LIKYLY affiche des recommandations propres à chaque visiteur (« Vous aimerez aussi », « Les clients ont aussi aimé »), "
          "sans les erreurs de l'audit, et s'installe en quelques minutes : app Shopify, extension WordPress et WooCommerce, "
          "modules PrestaShop et Magento, ou npx @likyly/wizard.",
          "LIKYLY shows recommendations specific to each visitor (“You may also like”, “Customers also liked”), without the audit's "
          "errors, and installs in minutes: Shopify app, WordPress and WooCommerce extension, PrestaShop and Magento modules, "
          "or npx @likyly/wizard."), "",
        sentence, f"{label} : {link}" if site_audit.current_language() == "fr" else f"{label}: {link}", "",
        t(f"Une question technique ? Écrivez à support@likyly.com ou retrouvez-nous sur Discord : {DISCORD_URL}",
          f"A technical question? Write to support@likyly.com or find us on Discord: {DISCORD_URL}"), "",
        t("C'est notre seule relance pour cet audit.", "This is our only follow-up for this audit."),
    ]
    return "\n".join(lines)


def build_followup(row: dict[str, Any], state: str, sender: str) -> EmailMessage:
    """The follow-up for one audit, in the language the report was made in, the PDF attached."""
    lang = "en" if (row.get("result") or {}).get("language") == "en" else "fr"
    with site_audit.language(lang):
        t = site_audit.t
        r = row["result"]
        sentence, label, link = call_to_action(state)
        shell = (TEMPLATES / f"audit-followup.{lang}.html").read_text(encoding="utf-8")
        filled = (
            shell.replace("{{ .Findings }}", findings_html(r))
            .replace("{{ .CtaText }}", e(sentence))
            .replace("{{ .CtaLabel }}", e(label))
            .replace("{{ .CtaURL }}", e(link))
            .replace("{{ .Score }}", e(score_text(r)))
            .replace("{{ .Host }}", e(r.get("host") or row.get("host")))
            .replace("{{ .Email }}", e(row["email"]))
        )
        message = EmailMessage()
        message["Subject"] = t(f"Votre audit de {r['host']} : on vous aide à corriger ?", f"Your audit of {r['host']}: can we help you fix it?")
        message["From"] = formataddr(("LIKYLY", sender))
        message["To"] = row["email"]
        message["Reply-To"] = "support@likyly.com"
        message.set_content(text_body(row, state))
        message.add_alternative(filled, subtype="html")
        message.add_attachment(audit_pdf.build_pdf(row), maintype="application", subtype="pdf", filename=audit_pdf.pdf_filename(row))
        return message


def skip_reason(row: dict[str, Any]) -> Optional[str]:
    email = (row.get("email") or "").strip().lower()
    if not email:
        return "no email"
    if row.get("run_by_admin"):
        return "run by an admin"
    if email.endswith(INTERNAL_DOMAINS):
        return "internal address"
    if db.site_audit_followup_sent_to(email):
        return "already followed up"
    return None


def process(row: dict[str, Any], settings: Optional[dict]) -> str:
    """Decides and sends the follow-up of one due audit; records and returns its status."""
    reason = skip_reason(row)
    if reason:
        db.mark_site_audit_followup(row["token"], "skipped", reason)
        return "skipped"
    state = account_state(row["email"])
    if state == "catalog":
        db.mark_site_audit_followup(row["token"], "skipped_catalog")
        log_event("site_audit_followup_skipped", reason="has_catalog")
        return "skipped_catalog"
    if settings is None or not settings.get("sender"):
        log_event("site_audit_followup_skipped", reason="smtp_not_configured")
        return "waiting"  # left due: sent once SMTP is configured
    if not db.claim_site_audit_followup(row["token"]):
        return "taken"  # by another process
    try:
        deliver(build_followup(row, state, settings["sender"]), settings)
    except Exception as error:  # noqa: BLE001 - one failure must not stop the others
        db.mark_site_audit_followup(row["token"], "failed", f"{type(error).__name__}: {error}")
        log_event("site_audit_followup_failed", error=type(error).__name__)
        return "failed"
    db.mark_site_audit_followup(row["token"], "sent")
    log_event("site_audit_followup_sent", host=row.get("host"), account=state)
    return "sent"


_LOCK_KEY = 7_270_150_094
_INTERRUPTED_AFTER = timedelta(hours=1)


def run_due() -> dict[str, int]:
    """Every audit due for its follow-up now: counts by outcome. One run at a time, whatever the
    number of processes."""
    with db.one_process_at_a_time(_LOCK_KEY) as ours:
        if not ours:
            return {}
        now = db.utcnow()
        db.close_interrupted_site_audit_followups(before=now - _INTERRUPTED_AFTER)
        settings = smtp_settings()
        counts: dict[str, int] = {}
        after = now - MAX_AGE
        if FOLLOWUP_SINCE is not None and FOLLOWUP_SINCE > after:
            after = FOLLOWUP_SINCE
        for row in db.due_site_audit_followups(before=now - FOLLOWUP_AFTER, after=after):
            status = process(row, settings)
            counts[status] = counts.get(status, 0) + 1
        return counts


def _hourly_loop(stop: threading.Event) -> None:
    delay = 60  # the first check a minute after boot, then every hour
    while not stop.wait(delay):
        delay = CHECK_EVERY_SECONDS
        try:
            counts = run_due()
            if counts:
                logger.info("audit follow-ups: %s", counts)
        except Exception:  # noqa: BLE001 - the loop must survive a database hiccup
            logger.exception("audit follow-up run failed")


def start_hourly_followups() -> threading.Event:
    """Starts the hourly check (first one a minute after boot); set the returned event to stop it."""
    stop = threading.Event()
    threading.Thread(target=_hourly_loop, args=(stop,), name="audit-followups", daemon=True).start()
    return stop
