"""The welcome email, sent once per account when its first workspace is created (POST /clients/me)
- whatever the sign-in method: Supabase mails an email/password sign-up its confirmation link, but
sends nothing at all to a Google or GitHub sign-up, so the welcome can't live in Supabase.

Templates: email_templates/welcome.{fr,en}.html, built by likyly-website/emails/build.mjs and copied
here (copy them again after changing them there). Same SMTP settings as upgrade_requests.py.
"""
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import Optional

from observability import log_event
from upgrade_requests import deliver, smtp_settings

TEMPLATES = Path(__file__).resolve().parent / "email_templates"
SITE_URL = "https://www.likyly.com"
SUBJECTS = {"fr": "Bienvenue sur Likyly", "en": "Welcome to Likyly"}
VIDEO_URL = "https://www.youtube.com/watch?v=aFHYUiIOIjE"  # "LIKYLY in one minute"
# A new account is always on Basic when its first workspace is created (no self-service upgrade yet).
TEXT = {
    "fr": (
        "Ton compte Likyly est prêt. Des recommandations personnalisées par l'IA sur ton site, "
        "installées en 5 minutes.\n\n"
        "TON PLAN : Basique\n"
        "Un site, un catalogue, jusqu'à 50 produits, avec un modèle d'IA qui apprend des clics de tes visiteurs. "
        "Toutes les offres : {site}/offres\n\n"
        "INSTALLATION EN 5 MINUTES\n\n"
        "Dans le dossier de ton projet :\n\n    npx @likyly/wizard\n\n"
        "Il installe le bon SDK, te connecte (tes clés arrivent seules dans le terminal), et ton "
        "assistant IA (Claude Code, Cursor, VS Code) importe ton catalogue et ajoute ton premier bloc.\n"
        "Guide : {site}/docs/installation\n\n"
        "GUIDES PAS À PAS\n\n"
        "- Shopify, l'app sans code : {site}/blog/installer-likyly-shopify-app\n"
        "- WordPress et WooCommerce, le plugin sans code : {site}/docs/wordpress\n"
        "- Magento : {site}/blog/recommandations-magento-pas-a-pas\n"
        "- SDK et API REST : {site}/docs#sdk\n\n"
        "Likyly en 1 minute (vidéo, en anglais) : {video}\n\n"
        "Une question pendant l'installation ? Réponds à cet email ou écris à support@likyly.com."
    ),
    "en": (
        "Your Likyly account is ready. AI-powered personalized recommendations on your site, "
        "installed in 5 minutes.\n\n"
        "YOUR PLAN: Basic\n"
        "One site, one catalog, up to 50 products, with an AI model that learns from your visitors' clicks. "
        "All the offers: {site}/en/offers\n\n"
        "INSTALL IN 5 MINUTES\n\n"
        "In your project's folder:\n\n    npx @likyly/wizard\n\n"
        "It installs the right SDK, signs you in (your keys come back to the terminal on their own), "
        "and your AI assistant (Claude Code, Cursor, VS Code) imports your catalog and adds your first block.\n"
        "Guide: {site}/en/docs/installation\n\n"
        "STEP-BY-STEP GUIDES\n\n"
        "- Shopify, the app without code: {site}/en/blog/install-likyly-shopify-app\n"
        "- WordPress and WooCommerce, the plugin without code: {site}/en/docs/wordpress\n"
        "- Magento: {site}/en/blog/magento-recommendations-step-by-step\n"
        "- SDKs and REST API: {site}/en/docs#sdk\n\n"
        "Likyly in 1 minute (video): {video}\n\n"
        "A question during the install? Reply to this email or write to support@likyly.com."
    ),
}


def welcome_language(locale: Optional[str]) -> str:
    """Same rule as the Supabase templates: English only when the account's locale says so."""
    return "en" if locale == "en" else "fr"


def build_welcome(email: str, locale: Optional[str], sender: str) -> EmailMessage:
    lang = welcome_language(locale)
    html = (TEMPLATES / f"welcome.{lang}.html").read_text(encoding="utf-8")
    html = html.replace("{{ .SiteURL }}", SITE_URL).replace("{{ .Email }}", email)
    message = EmailMessage()
    message["Subject"] = SUBJECTS[lang]
    message["From"] = formataddr(("Likyly", sender))
    message["To"] = email
    message["Reply-To"] = "support@likyly.com"
    message.set_content(TEXT[lang].format(site=SITE_URL, video=VIDEO_URL))
    message.add_alternative(html, subtype="html")
    return message


def send_welcome(email: Optional[str], locale: Optional[str]) -> bool:
    """Background task. Never raises: a missing or failing mail must not break the sign-up."""
    if not email:
        return False
    settings = smtp_settings()
    if settings is None or not settings["sender"]:
        log_event("welcome_email_skipped", reason="smtp_not_configured")
        return False
    try:
        deliver(build_welcome(email, locale, settings["sender"]), settings)
    except Exception as error:  # noqa: BLE001
        log_event("welcome_email_failed", error=type(error).__name__)
        return False
    log_event("welcome_email_sent", lang=welcome_language(locale))
    return True
