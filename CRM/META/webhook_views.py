"""
CRM/META/webhook_views.py

Multi-Tenant Meta WhatsApp Webhook
=====================================

Single endpoint handles ALL traffic — both JMS internal bots and client bots.

Routing via phone_number_id from Meta payload:

  Meta POST  →  Extract phone_number_id
               │
               ├─ ClientAccount match → client_views.handle_client_message()
               │                        (uses client's own access_token to reply)
               │
               └─ No match → JMS internal 3-bot router
                             (industry / whatsapp-api / jms-tech bot)
                             (uses JMS env-var credentials)

Each ClientAccount has its own phone_number_id / access_token / waba_id.
Multiple clients share ONE webhook URL. phone_number_id is the routing key.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import requests
from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator

from rest_framework.views import APIView
from rest_framework.permissions import AllowAny

from CRM.models import ClientAccount, Customer, Conversation, Message, CampaignRecipient, WABAAccount

# ── Client bot flow (multi-tenant) ────────────────────────────────────────────
from CRM.META.client_views import handle_client_message

# ── JMS internal bot imports ──────────────────────────────────────────────────
from CRM.jmschatagents_views import (
    # Session stores
    jms_sessions,
    ind_sessions,
    ind_get_session,
    ind_save_session,
    wa_sessions,
    mf_sessions,
    shopify_sessions,
    hotel_sessions,
    mody_sessions,
    lk_sessions,
    # Constants
    INDUSTRY_TRIGGERS,
    SHOPIFY_BOT_TRIGGER,
    HOTEL_BOT_TRIGGER,
    MODY_BOT_TRIGGER,
    LK_BOT_TRIGGER,
    FAREWELL_KEYWORDS,
    WA_BOT_TRIGGER,
    MF_BOT_TRIGGER,
    BOT_TRIGGER_KEYWORD,
    IND_SESSION_TTL,
    # Bot handlers
    _process_meta_message,
    _jms_handle_message,
    _handle_wa_bot,
    _handle_mf_bot,
    _handle_shopify_bot,
    _handle_hotel_bot,
    _handle_mody_bot,
    _handle_lk_bot,
    # Session key helper
    _sess_key,
    # DB helper
    save_message,
    _save_reply,
    # Shared send
    _send,
)
from CRM.jaivik_views import (
    jaivik_sessions,
    JAIVIK_SESSION_TTL,
    JAIVIK_BOT_TRIGGER,
    _handle_jaivik_bot,
)

from CRM.gigatel_views import handle_gigatel_message
from CRM.globestar_views import handle_globestar_message
from CRM.globestar_utils import GLOBESTAR_PHONE_NUMBER_ID
from CRM.gkd_views import handle_gkd_message
from CRM.gkd_utils import GKD_PHONE_NUMBER_ID
from CRM.amritcement_views import handle_amritcement_message
from CRM.amritcement_utils import AMRITCEMENT_PHONE_NUMBER_ID
from CRM.acva_views import handle_acva_message
from CRM.acva_utils import ACVA_PHONE_NUMBER_ID
from CRM.icemake_views import handle_icemake_message
from CRM.icemake_utils import ICEMAKE_PHONE_NUMBER_ID
from CRM.icemake_df_views import handle_icemake_df_message
from CRM.icemake_df_utils import ICEMAKE_DF_PHONE_NUMBER_ID
from CRM.vtech_views import handle_vtech_message
from CRM.vtech_utils import vtech_PHONE_NUMBER_ID
from CRM.gam21_views import handle_gam21_message
from CRM.gam21_utils import GAM21_PHONE_NUMBER_ID
from CRM.ai4trades_views import handle_ai4trades_message
from CRM.ai4trades_utils import AI4TRADES_PHONE_NUMBER_ID
from CRM.kia_views import handle_kia_message
from CRM.kia_utils import kia_PHONE_NUMBER_ID
from CRM.veda_hyundai_views import handle_veda_hyundai_message
from CRM.veda_hyundai_utils import veda_hyundai_PHONE_NUMBER_ID
from CRM.mahindra_views import handle_mahindra_message
from CRM.mahindra_utils import mahindra_PHONE_NUMBER_ID
from CRM.rk_voyagers_views import handle_rk_voyagers_message
from CRM.rk_voyagers_utils import rk_voyagers_PHONE_NUMBER_ID
from CRM.trutaskfin_views import handle_trutaskfin_message
from CRM.trutaskfin_utils import TRUTASKFIN_PHONE_NUMBER_ID
from CRM.khodiyar_seasonal_views import handle_khodiyar_seasonal_message, KHODIYAR_SEASONAL_PHONE_NUMBER_ID
from CRM.shreys_views import handle_shreys_message, handle_shreys_status_update
from CRM.shreys_utils import shreys_PHONE_NUMBER_ID, SHREYS_PHONE_NUMBER_IDS
from CRM.jmstechnova_views import handle_jmstechnova_message
from CRM.jmstechnova_utils import JMSTECHNOVA_PHONE_NUMBER_ID

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Security
# ─────────────────────────────────────────────────────────────────────────────

def _verify_meta_signature(request) -> bool:
    """Verify X-Hub-Signature-256 header from Meta."""
    app_secret = getattr(settings, "META_APP_SECRET", "")
    if not app_secret:
        return True
    if settings.DEBUG:
        return True
    sig_header = request.META.get("HTTP_X_HUB_SIGNATURE_256", "")
    if not sig_header.startswith("sha256="):
        return False
    expected = hmac.new(
        app_secret.encode("utf-8"),
        request.body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, sig_header[7:])


def _normalize_e164_phone(raw: str, default_country: str = "91") -> str:
    """
    Ensure phone is in proper +<country_code><digits> format.
    - If 10 digits (e.g. 9876543210), prepends +91.
    - If 11 digits with 0 (e.g. 09876543210), strips 0 and prepends +91.
    - If 12 digits starting with 91 (e.g. 919876543210), prepends +.
    - If already starts with +, retains valid +<digits>.
    """
    if not raw:
        return ""
    stripped = str(raw).strip()
    digits = re.sub(r"[^\d]", "", stripped)
    if not digits:
        return ""
    if len(digits) == 10:
        return f"+{default_country}{digits}"
    if len(digits) == 11 and digits.startswith("0"):
        return f"+{default_country}{digits[1:]}"
    if len(digits) == 12 and digits.startswith(default_country):
        return f"+{digits}"
    if not stripped.startswith("+"):
        return f"+{digits}"
    return f"+{digits}"


# ─────────────────────────────────────────────────────────────────────────────
# Multi-tenant routing
# ─────────────────────────────────────────────────────────────────────────────

def _get_client_by_phone_number_id(phone_number_id: str):
    """
    Route incoming webhook to the correct ClientAccount.

    Client A  phone_number_id=1111  →  ClientAccount(name=A)
    Client B  phone_number_id=2222  →  ClientAccount(name=B)
    Client C  phone_number_id=3333  →  ClientAccount(name=C)

    All share ONE webhook URL. phone_number_id is the routing key.
    Returns None if no match (= JMS internal traffic).
    """
    try:
        return ClientAccount.objects.select_related("tech_provider").get(
            phone_number_id=phone_number_id,
            status="active",
        )
    except ClientAccount.DoesNotExist:
        return None
    except ClientAccount.MultipleObjectsReturned:
        logger.error(
            "[Webhook] Multiple clients for phone_number_id=%s — using first",
            phone_number_id,
        )
        return (
            ClientAccount.objects
            .filter(phone_number_id=phone_number_id, status="active")
            .select_related("tech_provider")
            .first()
        )


# ─────────────────────────────────────────────────────────────────────────────
# Media download for Insight
# ─────────────────────────────────────────────────────────────────────────────

def download_insight_media_from_whatsapp(media_id: str, access_token: str, folder: str = "insightmedia") -> str:
    if not access_token:
        logger.warning("[INSIGHT] Cannot download media %s: No access_token provided", media_id)
        return ""
    import uuid
    import requests
    from django.core.files.storage import default_storage
    from django.core.files.base import ContentFile
    
    try:
        url = f"https://graph.facebook.com/v20.0/{media_id}"
        headers = {"Authorization": f"Bearer {access_token}"}
        res = requests.get(url, headers=headers, timeout=10)
        if res.status_code != 200:
            logger.error("[INSIGHT] Failed to get media URL for %s: %s", media_id, res.text)
            return ""
        media_url = res.json().get("url")
        if not media_url:
            return ""
        
        file_res = requests.get(media_url, headers=headers, timeout=15)
        if file_res.status_code != 200:
            logger.error("[INSIGHT] Failed to download media %s", media_id)
            return ""
            
        content_type = file_res.headers.get("Content-Type", "").split(";")[0].strip()
        ext_map = {
            "image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/webp": "webp",
            "image/gif": "gif", "video/mp4": "mp4", "video/3gpp": "3gp", "video/quicktime": "mov",
            "audio/mp4": "m4a", "audio/aac": "aac", "audio/amr": "amr", "audio/ogg": "ogg",
            "audio/opus": "opus", "audio/mpeg": "mp3", "application/pdf": "pdf",
            "application/msword": "doc", "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
            "application/vnd.ms-excel": "xls", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
            "application/vnd.ms-powerpoint": "ppt", "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
            "text/plain": "txt",
        }
        
        ext = ext_map.get(content_type)
        if not ext:
            ext = content_type.split("/")[-1]
            if not ext or len(ext) > 6 or not ext.isalnum():
                ext = "bin"
            
        file_name = f"{folder.strip('/')}/{uuid.uuid4().hex}.{ext}"
        saved_path = default_storage.save(file_name, ContentFile(file_res.content))
        return default_storage.url(saved_path)
    except Exception as e:
        logger.error("[INSIGHT] Error downloading media: %s", e)
        return ""


# ─────────────────────────────────────────────────────────────────────────────
# JMS internal 3-bot router (moved from jmschatagents_views.webhook)
# ─────────────────────────────────────────────────────────────────────────────

def _extract_text_for_routing(msg: dict) -> str | None:
    """Extract text from Meta message for JMS bot routing."""
    msg_type = msg.get("type", "")
    if msg_type == "text":
        return msg.get("text", {}).get("body", "").strip()
    if msg_type == "interactive":
        interactive = msg.get("interactive", {})
        itype = interactive.get("type", "")
        if itype == "button_reply":
            return (
                interactive.get("button_reply", {}).get("title", "").strip()
                or interactive.get("button_reply", {}).get("id", "").strip()
            )
        if itype == "list_reply":
            return (
                interactive.get("list_reply", {}).get("title", "").strip()
                or interactive.get("list_reply", {}).get("id", "").strip()
            )
    if msg_type == "image":
        return msg.get("image", {}).get("caption", "").strip() or None
    if msg_type == "document":
        return msg.get("document", {}).get("caption", "").strip() or None
    if msg_type == "button":
        return msg.get("button", {}).get("text", "").strip()
    if msg_type == "location":
        loc = msg.get("location", {})
        lat = loc.get("latitude")
        lon = loc.get("longitude")
        name = loc.get("name") or ""
        address = loc.get("address") or ""
        loc_str = f"Location Pin: {lat},{lon}"
        if name or address:
            loc_str += f" ({name} {address})".strip()
        return loc_str
    return None


def _handle_jms_internal_message(msg: dict, value: dict, phone_number_id: str = None):
    """
    JMS TechNova's internal 3-bot router.
    Handles messages when phone_number_id doesn't match any ClientAccount.

    Routes between:
      - Industry / Technova AI bot (trigger: hi/hello/hey)
      - WhatsApp-API assistant bot (trigger: whatsapp)
      - JMS-Tech website analysis bot (trigger: jms)
    """
    raw_phone = msg.get("from", "").strip()
    if not raw_phone:
        return
    if not raw_phone.startswith("+"):
        raw_phone = f"+{raw_phone}"

    # ── Deduplication ─────────────────────────────────────────────────────
    msg_id_wa = msg.get("id", "")
    if msg_id_wa:
        dedup_key = f"wamid_u:{msg_id_wa}"
        if cache.get(dedup_key):
            logger.info("Duplicate wamid %s skipped", msg_id_wa)
            return
        cache.set(dedup_key, "1", timeout=300)

    # ── Extract text ──────────────────────────────────────────────────────
    msg_type = msg.get("type", "")
    text = _extract_text_for_routing(msg)
    if not text and msg_type not in ["image", "video", "audio", "document", "sticker", "location"]:
        return
    text = text or ""

    text_lower = text.lower().strip()
    logger.info("[Webhook/JMS] from=%s text=%r", raw_phone, text_lower)

    # ── Sessions ──────────────────────────────────────────────────────────
    ind_sess = ind_sessions.get(_sess_key(raw_phone))
    jaivik_sess = jaivik_sessions.get(raw_phone)
    mf_sess = mf_sessions.get(raw_phone)
    wa_sess = wa_sessions.get(raw_phone)
    shopify_sess = shopify_sessions.get(raw_phone)
    hotel_sess = hotel_sessions.get(raw_phone)
    mody_sess = mody_sessions.get(raw_phone)
    lk_sess = lk_sessions.get(raw_phone)
    jms_sess = jms_sessions.get(raw_phone)

    # ── Route decision ────────────────────────────────────────────────────
    go_industry = False
    go_jaivik = False
    go_mf = False
    go_wa = False
    go_jms = False
    go_shopify = False
    go_hotel = False
    go_mody = False
    go_lk = False
    go_navratri = False
    skip_all = False
    farewell_reply_text = None

    def _clear_other_sessions(keep_bot):
        if keep_bot != "industry":
            isess = ind_sessions.get(_sess_key(raw_phone))
            if isess and isess.get("stage", "idle") != "idle":
                isess["stage"] = "idle"
                isess["active_bot"] = None
                ind_sessions.set(_sess_key(raw_phone), isess, timeout=IND_SESSION_TTL)
        if keep_bot != "mf":
            mf_sessions.delete(raw_phone)
        if keep_bot != "wa":
            wa_sessions.delete(raw_phone)
        if keep_bot != "jaivik":
            jaivik_sessions.delete(raw_phone)
        if keep_bot != "shopify":
            shopify_sessions.delete(raw_phone)
        if keep_bot != "hotel":
            hotel_sessions.delete(raw_phone)
        if keep_bot != "mody":
            mody_sessions.delete(raw_phone)
        if keep_bot != "lk":
            lk_sessions.delete(raw_phone)
        if keep_bot != "jms":
            jms_sessions.delete(raw_phone)

    # 1. Explicit Triggers (Top Priority)
    if text_lower in INDUSTRY_TRIGGERS:
        go_industry = True
        _clear_other_sessions("industry")
    elif text_lower == JAIVIK_BOT_TRIGGER:
        go_jaivik = True
        _clear_other_sessions("jaivik")
    elif text_lower in MF_BOT_TRIGGER:
        go_mf = True
        _clear_other_sessions("mf")
    elif text_lower == WA_BOT_TRIGGER:
        go_wa = True
        _clear_other_sessions("wa")
    elif text_lower == SHOPIFY_BOT_TRIGGER:
        go_shopify = True
        _clear_other_sessions("shopify")
    elif text_lower == HOTEL_BOT_TRIGGER:
        go_hotel = True
        _clear_other_sessions("hotel")
    elif text_lower == MODY_BOT_TRIGGER:
        go_mody = True
        _clear_other_sessions("mody")
    elif text_lower == LK_BOT_TRIGGER:
        go_lk = True
        _clear_other_sessions("lk")
    elif text_lower == "jms":
        go_jms = True
        _clear_other_sessions("jms")
    elif text_lower in FAREWELL_KEYWORDS:
        if ind_sess and ind_sess.get("stage", "idle") != "idle":
            ind_sess["stage"] = "idle"
            ind_sess["active_bot"] = None
            ind_sess["chat_history"] = []
            ind_sessions.set(_sess_key(raw_phone), ind_sess, timeout=IND_SESSION_TTL)
            farewell_reply_text = (
                f"Thank you for using Technova AI! 😊\n\n"
                f"Send *{BOT_TRIGGER_KEYWORD}* anytime to start again."
            )
            _send(raw_phone, farewell_reply_text)
        skip_all = True
    else:
        # 2. Active Sessions (Fallback)
        if ind_sess and ind_sess.get("stage", "idle") != "idle":
            go_industry = True
        elif jaivik_sess and jaivik_sess.get("stage") == "active":
            go_jaivik = True
        elif mf_sess and mf_sess.get("stage") in ["active", "awaiting_search_query", "awaiting_category", "awaiting_llm_query"]:
            go_mf = True
        elif wa_sess and wa_sess.get("stage") == "active":
            go_wa = True
        elif shopify_sess and shopify_sess.get("stage", "idle") != "idle":
            go_shopify = True
        elif hotel_sess and hotel_sess.get("stage"):
            go_hotel = True
        elif mody_sess and mody_sess.get("stage"):
            go_mody = True
        elif lk_sess and lk_sess.get("stage"):
            go_lk = True
        elif jms_sess and jms_sess.get("stage", "idle") != "idle":
            go_jms = True
        else:
            # Check if this is an active Navratri conversation
            phone_no_plus = raw_phone.replace("+", "")
            search_phones = [raw_phone, phone_no_plus]
            if len(phone_no_plus) > 10:
                search_phones.append(phone_no_plus[-10:])
            
            navratri_conv = Conversation.objects.filter(customer__phone__in=search_phones, bot_state="NAVRATRI").first()
            if navratri_conv:
                go_navratri = True
            else:
                go_jms = True

    # ── ALWAYS Save Inbound Message (even for farewell / skip_all) ────────────
    contacts = value.get("contacts", [])
    client_name = (
        contacts[0].get("profile", {}).get("name", "")
        if contacts
        else ""
    )
    saved_content = text
    if msg_type in ["image", "video", "audio", "document", "sticker"]:
        try:
            media_id = msg.get(msg_type, {}).get("id")
            caption = msg.get(msg_type, {}).get("caption", "").strip()
            w_acc = WABAAccount.objects.filter(phone_number_id=phone_number_id).first() if phone_number_id else None
            token = (w_acc.access_token if (w_acc and w_acc.access_token) else None) or os.getenv("WHATSAPP_TOKEN")
            dl_url = download_insight_media_from_whatsapp(media_id, token) if (media_id and token) else ""
            prefix = f"[{msg_type.upper()}]"
            saved_content = f"{prefix} {dl_url}" if dl_url else prefix
            if caption:
                saved_content = f"{saved_content}\n{caption}"
        except Exception as media_err:
            logger.warning("[Webhook/JMS] Media download failed for %s: %s", raw_phone, media_err)
            saved_content = text or f"[{msg_type.upper()}]"

    db_msg = save_message(
        phone=raw_phone,
        content=saved_content,
        reply_of=None,
        client_name=client_name,
        phone_number_id=phone_number_id,
    )
    inbound_msg_id = db_msg.id if db_msg else None

    if skip_all:
        if farewell_reply_text and inbound_msg_id:
            _save_reply(inbound_msg_id, farewell_reply_text)
        return

    def _send_bot_error_fallback():
        try:
            fallback_text = (
                "Sorry, something went wrong while processing your request. "
                "Please try again or send *hi* to restart."
            )
            _send(raw_phone, fallback_text)
            _save_reply(inbound_msg_id, fallback_text)
        except Exception as fb_err:
            logger.exception("Failed to send error fallback to %s: %s", raw_phone, fb_err)

    # ── Dispatch ──────────────────────────────────────────────────────────
    if go_industry:
        logger.info("[Webhook/JMS] → INDUSTRY BOT for %s", raw_phone)
        try:
            ind_sess = ind_get_session(raw_phone)
            ind_sess["last_msg_id"] = inbound_msg_id
            ind_sess["last_user_text"] = text
            ind_save_session(ind_sess)

            _process_meta_message(msg, value)
        except Exception as e:
            logger.exception("Industry bot error: %s", e)
            _send_bot_error_fallback()

    elif go_jaivik:
        logger.info("[Webhook/JMS] → JAIVIK BOT for %s", raw_phone)
        try:
            _handle_jaivik_bot(raw_phone, text, phone_number_id, inbound_msg_id=inbound_msg_id, client_name=client_name)
        except Exception as e:
            logger.exception("Jaivik bot error: %s", e)
            _send_bot_error_fallback()
            
    elif go_mf:
        logger.info("[Webhook/JMS] → MUTUAL FUNDS BOT for %s", raw_phone)
        try:
            _handle_mf_bot(raw_phone, text, phone_number_id, inbound_msg_id=inbound_msg_id, raw_msg=msg)
        except Exception as e:
            logger.exception("Mutual Funds bot error: %s", e)
            _send_bot_error_fallback()
            
    elif go_wa:
        logger.info("[Webhook/JMS] → WHATSAPP BOT for %s", raw_phone)
        try:
            _handle_wa_bot(raw_phone, text, phone_number_id, inbound_msg_id=inbound_msg_id)
        except Exception as e:
            logger.exception("WhatsApp bot error: %s", e)
            _send_bot_error_fallback()
            
    elif go_navratri:
        logger.info("[Webhook/JMS] → NAVRATRI 2-WAY for %s", raw_phone)
        
        if msg_type == "image":
            logger.info("Received image for Navratri. Generating pass.")
            try:
                from CRM.models import NavratriRegistration
                from CRM.navratri_views import NavratriRegistrationAPIView
                phone_no_plus = raw_phone.replace("+", "")
                search_phones = [raw_phone, phone_no_plus]
                if len(phone_no_plus) > 10:
                    search_phones.append(phone_no_plus[-10:])
                
                # Get the most recent registration for this phone
                reg = NavratriRegistration.objects.filter(phone_number__in=search_phones).order_by('-id').first()
                if reg:
                    # Download the image from Meta
                    media_id = msg.get("image", {}).get("id")
                    if media_id:
                        try:
                            # Resolve token for Navratri phone
                            from CRM.navratri_views import NAVRATRI_PHONE_NUMBER_ID
                            c_acc = ClientAccount.objects.filter(phone_number_id=NAVRATRI_PHONE_NUMBER_ID).first()
                            token = c_acc.access_token if (c_acc and c_acc.access_token) else None
                            if not token:
                                w_acc = WABAAccount.objects.filter(phone_number_id=NAVRATRI_PHONE_NUMBER_ID).first()
                                token = w_acc.access_token if (w_acc and w_acc.access_token) else getattr(settings, "META_PERMANENT_TOKEN", "")

                            if not token:
                                logger.warning("[Navratri] No access token found for downloading payment screenshot")
                            else:
                                # 1. Get media URL
                                media_url_req = requests.get(f"https://graph.facebook.com/v22.0/{media_id}", headers={"Authorization": f"Bearer {token}"}, timeout=10)
                                if media_url_req.status_code == 200:
                                    media_url = media_url_req.json().get("url")
                                    # 2. Download binary data
                                    img_resp = requests.get(media_url, headers={"Authorization": f"Bearer {token}"}, timeout=15)
                                    if img_resp.status_code == 200:
                                        # Save to media folder
                                        import os
                                        save_dir = os.path.join(settings.BASE_DIR, 'media', 'navratri_payments')
                                        os.makedirs(save_dir, exist_ok=True)
                                        file_path = os.path.join(save_dir, f"{reg.id}_{media_id}.jpg")
                                        with open(file_path, 'wb') as f:
                                            f.write(img_resp.content)
                                        logger.info(f"Downloaded Navratri payment screenshot for reg {reg.id}")
                        except Exception as dl_err:
                            logger.error(f"Failed to download Navratri image: {dl_err}")
                
                    import threading
                    view = NavratriRegistrationAPIView()
                    threading.Timer(1, view.send_navratri_pass_task, args=[reg.id]).start()
                else:
                    logger.error(f"Navratri registration not found for image from {raw_phone}")
            except Exception as e:
                logger.error(f"Navratri image processing error: {e}")
        else:
            # Check if the user is asking exactly for the approval status (without apostrophe to avoid encoding issues)
            expected_substring = "like to check the approval status of my pass. could you please let me know if it has been approved"
            
            if expected_substring in text_lower:
                reply_text = "Status in review. We will update you shortly!"
                
                # Send using correct Navratri Phone Number ID
                try:
                    from CRM.navratri_views import NAVRATRI_PHONE_NUMBER_ID
                    token = getattr(settings, "META_PERMANENT_TOKEN", os.getenv("META_ACCESS_TOKEN", ""))
                    url = f"https://graph.facebook.com/v22.0/{NAVRATRI_PHONE_NUMBER_ID}/messages"
                    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
                    payload = {"messaging_product": "whatsapp", "to": raw_phone, "type": "text", "text": {"body": reply_text}}
                    requests.post(url, json=payload, headers=headers)
                except Exception as e:
                    logger.error(f"Navratri auto-reply send error: {e}")
                    
                _save_reply(inbound_msg_id, reply_text)
            else:
                # We just saved the message in CRM. We do not send any automated reply.
                # This allows human agents to handle it or a future Navratri bot to take over.
                pass
            
    elif go_shopify:
        logger.info("[Webhook/JMS] → SHOPIFY BOT for %s", raw_phone)
        try:
            _handle_shopify_bot(raw_phone, text, phone_number_id, inbound_msg_id=inbound_msg_id, raw_msg=msg)
        except Exception as e:
            logger.exception("Shopify bot error: %s", e)
            _send_bot_error_fallback()

    elif go_hotel:
        logger.info("[Webhook/JMS] → HOTEL BOT for %s", raw_phone)
        try:
            _handle_hotel_bot(raw_phone, text, phone_number_id, inbound_msg_id=inbound_msg_id, raw_msg=msg, client_name=client_name)
        except Exception as e:
            logger.exception("Hotel bot error: %s", e)
            _send_bot_error_fallback()

    elif go_mody:
        logger.info("[Webhook/JMS] → MODY TOYOTA BOT for %s", raw_phone)
        try:
            _handle_mody_bot(raw_phone, text, phone_number_id, inbound_msg_id=inbound_msg_id, raw_msg=msg, client_name=client_name)
        except Exception as e:
            logger.exception("Mody Toyota bot error: %s", e)
            _send_bot_error_fallback()

    elif go_lk:
        logger.info("[Webhook/JMS] → LK BOT for %s", raw_phone)
        try:
            _handle_lk_bot(raw_phone, text, phone_number_id, inbound_msg_id=inbound_msg_id, raw_msg=msg)
        except Exception as e:
            logger.exception("LK bot error: %s", e)
            _send_bot_error_fallback()
            
    elif go_jms:
        logger.info("[Webhook/JMS] → JMS-TECH BOT for %s", raw_phone)
        try:
            _jms_handle_message(raw_phone, text, phone_number_id, inbound_msg_id=inbound_msg_id)
        except Exception as e:
            logger.exception("JMS-Tech bot error: %s", e)
            _send_bot_error_fallback()


# ─────────────────────────────────────────────────────────────────────────────
# Main Webhook View
# ─────────────────────────────────────────────────────────────────────────────

@method_decorator(csrf_exempt, name="dispatch")
class WhatsAppWebhookView(APIView):
    """
    GET  /api/webhook/whatsapp/  ->  Meta verification (one-time)
    POST /api/webhook/whatsapp/  ->  All client + JMS events

    One URL, N clients + JMS bots. Routing by phone_number_id.
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    # ── GET: Meta hub verification ────────────────────────────────────────
    def get(self, request):
        mode = request.query_params.get("hub.mode", "")
        token = request.query_params.get("hub.verify_token", "")
        challenge = request.query_params.get("hub.challenge", "")
        verify_token = getattr(settings, "VERIFY_TOKEN", "")

        if mode == "subscribe" and token == verify_token:
            logger.info("[Webhook] Meta verification OK")
            return HttpResponse(challenge, content_type="text/plain", status=200)

        logger.warning("[Webhook] Verification FAILED mode=%s", mode)
        return HttpResponse("Forbidden", status=403)

    # ── POST: All inbound messages + status updates ───────────────────────
    def post(self, request):
        try:
            payload = json.loads(request.body)
        except json.JSONDecodeError:
            return HttpResponse("OK", status=200)

        # ── Handle Insight Log Intercept ──────────────────────────────────
        if payload.get("is_insight_log"):
            try:
                raw_phone = payload.get("phone", "").strip()
                content = payload.get("content", "").strip()
                bot_name = payload.get("bot_name", "Insights")
                phone_number_id = payload.get("phone_number_id", "1168578376348442")
                message_id = payload.get("message_id", "")

                if not raw_phone or not content:
                    return HttpResponse("Missing phone or content", status=400)

                raw_phone = _normalize_e164_phone(raw_phone)

                client_acc = ClientAccount.objects.filter(phone_number_id=phone_number_id).first()
                db_msg = save_message(
                    phone=raw_phone,
                    content=content,
                    reply_of=None,
                    client_name="", 
                    client_obj=client_acc,
                    phone_number_id=phone_number_id,
                )
                if db_msg:
                    db_msg.message_type = "text"
                    db_msg.direction = "outbound"
                    if message_id:
                        db_msg.meta_message_id = message_id
                    db_msg.status = "sent"
                    db_msg.save(update_fields=["message_type", "direction", "meta_message_id", "status"])
                logger.info(f"[InsightsLog] Saved outbound message for {raw_phone} via existing webhook")
                return HttpResponse("OK", status=200)
            except Exception as e:
                logger.exception("[InsightsLog] Error saving outbound message")
                return HttpResponse("Error", status=500)

        # ── Handle Shreyas Direct Outbound Log / Template Intercept ───────
        if payload.get("event") in ("TRIGGER_TEMPLATE", "LOG_TEMPLATE") or (
            payload.get("template_name")
            and payload.get("object") != "whatsapp_business_account"
        ):
            try:
                from django.http import JsonResponse
                res_data = handle_shreys_message(payload) or {}
                logger.info("[ShreysLog] Processed Shreyas outbound template/log via webhook")
                return JsonResponse({"status": "success", **res_data}, status=200)
            except Exception as e:
                from django.http import JsonResponse
                logger.exception("[ShreysLog] Error saving Shreyas outbound template/log")
                return JsonResponse({"status": "error", "error": str(e)}, status=500)

        if not _verify_meta_signature(request):
            is_shreys_payload = False
            if payload.get("object") == "whatsapp_business_account":
                try:
                    entries = payload.get("entry", [])
                    if entries:
                        for e in entries:
                            for ch in e.get("changes", []):
                                pid = ch.get("value", {}).get("metadata", {}).get("phone_number_id", "")
                                if pid in SHREYS_PHONE_NUMBER_IDS:
                                    is_shreys_payload = True
                                else:
                                    is_shreys_payload = False
                                    break
                except Exception:
                    is_shreys_payload = False

            if not is_shreys_payload:
                logger.error("[Webhook] Bad signature")
                return HttpResponse("Forbidden", status=403)


        if payload.get("object") != "whatsapp_business_account":
            return HttpResponse("OK", status=200)

        shreys_results = []

        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                field = change.get("field")
                value = change.get("value", {})
                metadata = value.get("metadata", {})
                phone_number_id = metadata.get("phone_number_id", "")

                # ── Handle Coexistence Outbound Echoes (WhatsApp Business App) ──
                # When business agents reply directly from the WhatsApp Business App,
                # Meta sends smb_message_echoes with from=<business_num>, to=<customer_num>.
                # We save this as outbound so it appears on the Right side in CRM.
                if field == "smb_message_echoes":
                    echoes = value.get("message_echoes", [])
                    client = _get_client_by_phone_number_id(phone_number_id)
                    for echo in echoes:
                        try:
                            to_phone = echo.get("to", "")
                            if not to_phone:
                                continue
                            raw_phone = _normalize_e164_phone(to_phone)
                            msg_id = echo.get("id", "")
                            msg_type = echo.get("type", "text")

                            content = ""
                            if msg_type == "text":
                                content = echo.get("text", {}).get("body", "")
                            elif msg_type in ["image", "video", "audio", "document", "sticker"]:
                                media_id = echo.get(msg_type, {}).get("id")
                                caption = echo.get(msg_type, {}).get("caption", "")
                                token = client.access_token if (client and client.access_token) else None
                                if not token:
                                    w_acc = WABAAccount.objects.filter(phone_number_id=phone_number_id).first()
                                    token = w_acc.access_token if (w_acc and w_acc.access_token) else None
                                dl_url = download_insight_media_from_whatsapp(media_id, token) if (media_id and token) else ""
                                prefix = f"[{msg_type.upper()}]"
                                content = f"{prefix} {dl_url}" if dl_url else prefix
                                if caption:
                                    content = f"{content}\n{caption}"
                            elif msg_type == "reaction":
                                content = f"[Reaction: {echo.get('reaction', {}).get('emoji', '')}]"
                            elif msg_type == "interactive":
                                inter = echo.get("interactive", {})
                                content = inter.get("button_reply", {}).get("title") or inter.get("list_reply", {}).get("title", "[Interactive Message]")
                            else:
                                content = f"[{msg_type.upper()}]"

                            customer_obj = Customer.objects.filter(phone=raw_phone).first()
                            if not customer_obj:
                                customer_obj = Customer.objects.create(phone=raw_phone, name=raw_phone)

                            conv = Conversation.objects.filter(
                                customer=customer_obj,
                                phone_number_id=phone_number_id
                            ).first()

                            if not conv:
                                conv = Conversation.objects.create(
                                    customer=customer_obj,
                                    phone_number_id=phone_number_id,
                                    client=client,
                                )

                            Message.objects.create(
                                conversation=conv,
                                client=client,
                                customer=customer_obj,
                                content=content,
                                direction="outbound",
                                message_type=msg_type if msg_type in ["text", "image", "document", "video"] else "text",
                                status="sent",
                                meta_message_id=msg_id,
                            )
                            logger.info(
                                "[Coexistence] Saved outbound echo from Business App for to=%s id=%s phone_number_id=%s",
                                raw_phone,
                                msg_id,
                                phone_number_id,
                            )
                        except Exception as echo_err:
                            logger.exception("[Coexistence] Error handling smb_message_echoes: %s", echo_err)
                    continue

                if field != "messages":
                    continue

                # ── Multi-tenant routing ──────────────────────────────────
                client = _get_client_by_phone_number_id(phone_number_id)

                contacts = value.get("contacts", [])

                # ── Process messages ──────────────────────────────────────
                for msg in value.get("messages", []):
                    try:
                        # Normalize sender phone across ALL bots (auto-handles 91, leading 0, 10 digits)
                        if "from" in msg and msg["from"]:
                            msg["from"] = _normalize_e164_phone(msg["from"])

                        gigatel_phone_id = os.environ.get("META_PHONE_NUMBER_ID", "").strip()
                        globestar_phone_id = GLOBESTAR_PHONE_NUMBER_ID
                        gkd_phone_id = GKD_PHONE_NUMBER_ID
                        amritcement_phone_id = AMRITCEMENT_PHONE_NUMBER_ID
                        jaivik_phone_id = "1232951769906831"
                        acva_phone_id = ACVA_PHONE_NUMBER_ID
                        icemake_phone_id = ICEMAKE_PHONE_NUMBER_ID
                        icemake_df_phone_id = ICEMAKE_DF_PHONE_NUMBER_ID
                        vtech_phone_id = vtech_PHONE_NUMBER_ID
                        gam21_phone_id = GAM21_PHONE_NUMBER_ID
                        ai4trades_phone_id = AI4TRADES_PHONE_NUMBER_ID
                        kia_phone_id = kia_PHONE_NUMBER_ID
                        veda_hyundai_phone_id = veda_hyundai_PHONE_NUMBER_ID
                        mahindra_phone_id = mahindra_PHONE_NUMBER_ID
                        rk_voyagers_phone_id = rk_voyagers_PHONE_NUMBER_ID
                        trutaskfin_phone_id = TRUTASKFIN_PHONE_NUMBER_ID
                        khodiyar_phone_id = KHODIYAR_SEASONAL_PHONE_NUMBER_ID
                        shreys_phone_id = shreys_PHONE_NUMBER_ID
                        jmstechnova_phone_id = JMSTECHNOVA_PHONE_NUMBER_ID
                        
                        if gigatel_phone_id and phone_number_id == gigatel_phone_id:
                            logger.info("[Webhook] Routing message to Gigatel Bot")
                            
                            # ── Forward webhook to Voicebot URL (ONLY FOR IMAGES) ─────────────────
                            if msg.get("type") == "image":
                                try:
                                    import threading
                                    import requests
                        
                                    def forward_payload(data, sig):
                                        try:
                                            headers = {"Content-Type": "application/json"}
                                            if sig:
                                                headers["X-Hub-Signature-256"] = sig
                                            # Forward to the URL required by the voicebot service
                                            res = requests.post("https://gigatel.online/webhook/whatsapp/", json=data, headers=headers, timeout=5)
                                            logger.info(f"[Webhook] Forwarded to voicebot. Status: {res.status_code}")
                                        except Exception as e:
                                            logger.error(f"[Webhook] Forwarding error: {e}")
                        
                                    sig = request.META.get("HTTP_X_HUB_SIGNATURE_256", "")
                                    threading.Thread(target=forward_payload, args=(payload, sig), daemon=True).start()
                                except Exception as e:
                                    logger.error(f"[Webhook] Failed to start forwarding thread: {e}")
                                
                            handle_gigatel_message(msg)
                        elif globestar_phone_id and phone_number_id == globestar_phone_id:
                            logger.info("[Webhook] Routing message to Globe Star Bot")
                            handle_globestar_message(msg)
                        elif gkd_phone_id and phone_number_id == gkd_phone_id:
                            logger.info("[Webhook] Routing message to GKD Bot")
                            handle_gkd_message(msg)
                        elif amritcement_phone_id and phone_number_id == amritcement_phone_id:
                            logger.info("[Webhook] Routing message to Amritcement Bot")
                            handle_amritcement_message(msg)
                        elif jaivik_phone_id and phone_number_id == jaivik_phone_id:
                            logger.info("[Webhook] Routing message to Jaivik (Jaivik) Bot")
                            raw_phone = _normalize_e164_phone(msg.get("from", ""))
                            text = _extract_text_for_routing(msg) or ""
                            msg_type = msg.get("type", "text")
                            client_acc = client if client else ClientAccount.objects.filter(phone_number_id=phone_number_id).first()

                            if msg_type in ["image", "video", "audio", "document", "sticker"]:
                                media_id = msg.get(msg_type, {}).get("id")
                                if media_id:
                                    token = client_acc.access_token if (client_acc and client_acc.access_token) else None
                                    if not token:
                                        w_acc = WABAAccount.objects.filter(phone_number_id=phone_number_id).first()
                                        if w_acc and w_acc.access_token:
                                            token = w_acc.access_token
                                    dl_url = download_insight_media_from_whatsapp(media_id, token, folder="jaivik_media") if token else ""
                                    prefix = f"[{msg_type.upper()}]"
                                    media_text = f"{prefix} {dl_url}" if dl_url else prefix
                                    text = f"{media_text}\n{text}" if text else media_text
                                elif not text:
                                    text = f"[{msg_type.upper()}]"
                            elif not text and msg_type != "text":
                                text = f"[{msg_type.upper()}]"

                            client_name = contacts[0].get("profile", {}).get("name", "") if contacts else ""
                            db_msg = save_message(
                                phone=raw_phone,
                                content=text,
                                reply_of=None,
                                client_name=client_name,
                                client_obj=client_acc,
                                phone_number_id=phone_number_id,
                            )
                            if db_msg:
                                db_msg.message_type = msg_type
                                db_msg.meta_message_id = msg.get("id", "")
                                db_msg.save(update_fields=["message_type", "meta_message_id"])
                            _handle_jaivik_bot(raw_phone, text, phone_number_id, inbound_msg_id=db_msg.id if db_msg else None, client_name=client_name)
                        elif acva_phone_id and phone_number_id == acva_phone_id:
                            print(f"========== WEBHOOK MATCHED ACVA PHONE ID: {acva_phone_id} ==========")
                            logger.info("[Webhook] Routing message to ACVA Bot")
                            handle_acva_message(msg)
                        elif icemake_phone_id and phone_number_id == icemake_phone_id:
                            logger.info("[Webhook] Routing message to IceMake Bot")
                            handle_icemake_message(msg, contacts[0] if contacts else {})
                        elif icemake_df_phone_id and phone_number_id == icemake_df_phone_id:
                            logger.info("[Webhook] Routing message to IceMake-DF Bot")
                            handle_icemake_df_message(msg, contacts[0] if contacts else {})
                        elif ai4trades_phone_id and phone_number_id == ai4trades_phone_id:
                            logger.info("[Webhook] Routing message to Ai4Trades Bot")
                            handle_ai4trades_message(msg, contacts[0] if contacts else {})
                        elif gam21_phone_id and phone_number_id == gam21_phone_id:
                            logger.info("[Webhook] Routing message to Gam21 Bot")
                            handle_gam21_message(msg, contacts[0] if contacts else {})
                        elif vtech_phone_id and phone_number_id == vtech_phone_id:
                            logger.info("[Webhook] Routing message to Vtech Bot")
                            handle_vtech_message(msg)
                        elif kia_phone_id and phone_number_id == kia_phone_id:
                            logger.info("[Webhook] Routing message to Kia Bot")
                            handle_kia_message(msg)
                        elif veda_hyundai_phone_id and phone_number_id == veda_hyundai_phone_id:
                            logger.info("[Webhook] Routing message to Veda Hyundai Bot")
                            handle_veda_hyundai_message(msg)
                        elif mahindra_phone_id and phone_number_id == mahindra_phone_id:
                            logger.info("[Webhook] Routing message to Mahindra Bot")
                            handle_mahindra_message(msg)
                        elif rk_voyagers_phone_id and phone_number_id == rk_voyagers_phone_id:
                            logger.info("[Webhook] Routing message to RK Voyagers Bot")
                            handle_rk_voyagers_message(msg, contacts[0] if contacts else {})
                        elif trutaskfin_phone_id and phone_number_id == trutaskfin_phone_id:
                            logger.info("[Webhook] Routing message to Trutaskfin Bot")
                            handle_trutaskfin_message(msg, contacts[0] if contacts else {})
                        elif khodiyar_phone_id and phone_number_id == khodiyar_phone_id:
                            logger.info("[Webhook] Routing message to Khodiyar Seasonal Handler (Phone ID: %s)", phone_number_id)
                            handle_khodiyar_seasonal_message(msg, contacts[0] if contacts else {})
                        elif jmstechnova_phone_id and phone_number_id == jmstechnova_phone_id:
                            logger.info("[Webhook] Routing message to JMSTechNova Bot (Phone ID: %s)", phone_number_id)
                            handle_jmstechnova_message(msg, contacts[0] if contacts else {})
                        elif phone_number_id in SHREYS_PHONE_NUMBER_IDS:
                            logger.info("[Webhook] Routing message to Shreys Bot (Phone ID: %s)", phone_number_id)
                            sig = request.META.get("HTTP_X_HUB_SIGNATURE_256", "")
                            s_res = handle_shreys_message(
                                msg,
                                contacts[0] if contacts else {},
                                raw_meta_payload=payload,
                                sig_header=sig,
                                phone_number_id=phone_number_id,
                            )
                            if s_res:
                                shreys_results.append(s_res)
                        elif phone_number_id == "1168578376348442":
                            logger.info(f"[Webhook] Saving message for disabled bot number {phone_number_id}")

                            # ── Forward webhook to Insights Institute URL (secured) ────────
                            try:
                                import hashlib
                                import hmac
                                import time
                                import threading
                                import requests

                                insights_url = os.getenv(
                                    "INSIGHTS_WEBHOOK_URL",
                                    "https://insightsinstitute-fcdqe4gjcfe5c6gn.centralindia-01.azurewebsites.net/api/v1/whatsapp/webhook/",
                                ).strip()
                                insights_secret = os.getenv("INSIGHTS_WEBHOOK_SECRET", "").strip()
                                raw_body = request.body or b""
                                sig = request.META.get("HTTP_X_HUB_SIGNATURE_256", "")

                                def forward_payload_to_insights(body_bytes, meta_sig, target_url, forward_secret):
                                    try:
                                        if not target_url.startswith("https://"):
                                            logger.error("[Webhook] Refusing to forward to non-HTTPS URL")
                                            return

                                        headers = {
                                            "Content-Type": "application/json",
                                            "X-Forwarded-By": "JMS-CRM-Webhook",
                                        }
                                        if meta_sig:
                                            headers["X-Hub-Signature-256"] = meta_sig

                                        if forward_secret:
                                            ts = str(int(time.time()))
                                            signed_payload = f"{ts}.".encode("utf-8") + body_bytes
                                            fwd_sig = hmac.new(
                                                forward_secret.encode("utf-8"),
                                                signed_payload,
                                                hashlib.sha256,
                                            ).hexdigest()
                                            headers["X-Forwarded-Timestamp"] = ts
                                            headers["X-Forwarded-Signature-256"] = f"sha256={fwd_sig}"

                                        res = requests.post(
                                            target_url,
                                            data=body_bytes,
                                            headers=headers,
                                            timeout=(3, 5),
                                            verify=True,
                                            allow_redirects=False,
                                        )
                                        logger.info(f"[Webhook] Forwarded to insights institute. Status: {res.status_code}")
                                    except Exception as e:
                                        logger.error(f"[Webhook] Forwarding error to insights institute: {e}")

                                threading.Thread(
                                    target=forward_payload_to_insights,
                                    args=(raw_body, sig, insights_url, insights_secret),
                                    daemon=True,
                                ).start()
                            except Exception as e:
                                logger.error(f"[Webhook] Failed to start forwarding thread for insights institute: {e}")

                            raw_phone = _normalize_e164_phone(msg.get("from", ""))
                                
                            msg_type = msg.get("type", "text")
                            text = _extract_text_for_routing(msg) or ""
                            
                            client_acc = client if client else ClientAccount.objects.filter(phone_number_id=phone_number_id).first()
                            
                            if msg_type in ["image", "video", "audio", "document", "sticker"]:
                                media_id = msg.get(msg_type, {}).get("id")
                                if media_id:
                                    # Strictly use this client's own access_token (never global token)
                                    token = client_acc.access_token if (client_acc and client_acc.access_token) else None
                                    if not token:
                                        logger.warning(
                                            "[INSIGHT] Missing ClientAccount.access_token for phone_number_id=%s; skipping media download",
                                            phone_number_id,
                                        )
                                    
                                    dl_url = download_insight_media_from_whatsapp(media_id, token) if token else ""
                                    if dl_url:
                                        prefix = f"[{msg_type.upper()}]"
                                        media_text = f"{prefix} {dl_url}"
                                        text = f"{media_text}\n{text}" if text else media_text
                                    else:
                                        media_text = f"[{msg_type.upper()}]"
                                        text = f"{media_text}\n{text}" if text else media_text
                                        
                            client_name = contacts[0].get("profile", {}).get("name", "") if contacts else ""
                            
                            # Save to CRM directly
                            db_msg = save_message(
                                phone=raw_phone,
                                content=text,
                                reply_of=None,
                                client_name=client_name,
                                client_obj=client_acc,
                                phone_number_id=phone_number_id,
                            )
                            
                            if db_msg:
                                db_msg.message_type = msg.get("type", "text")
                                db_msg.meta_message_id = msg.get("id", "")
                                db_msg.save(update_fields=["message_type", "meta_message_id"])
                        elif phone_number_id == "1160424227149252":
                            logger.info(f"[Webhook] Routing message to JMS internal bot for phone_number_id={phone_number_id}")
                            _handle_jms_internal_message(msg, value, phone_number_id)
                        elif client:
                            # ── CLIENT BOT FLOW ───────────────────────────
                            # Route to client-specific bot
                            handle_client_message(
                                client,
                                msg,
                                contacts[0] if contacts else {},
                            )
                        else:
                            # -- UNKNOWN / UNCONFIGURED NUMBER ---------------
                            logger.info(f"[Webhook] No bot flow configured for phone_number_id={phone_number_id}. Stopping execution and sending auto-reply.")
                            raw_phone = msg.get("from", "").strip()
                            if raw_phone:
                                try:
                                    # Fetch token strictly for this phone_number_id
                                    token = client.access_token if (client and client.access_token) else None
                                    if not token:
                                        c_acc = ClientAccount.objects.filter(phone_number_id=phone_number_id).first()
                                        token = c_acc.access_token if (c_acc and c_acc.access_token) else None
                                    if not token:
                                        w_acc = WABAAccount.objects.filter(phone_number_id=phone_number_id).first()
                                        token = w_acc.access_token if (w_acc and w_acc.access_token) else None

                                    if not token:
                                        logger.warning(f"[Webhook] Cannot send fallback auto-reply: No token found for phone_number_id={phone_number_id}")
                                    else:
                                        url = f"https://graph.facebook.com/v22.0/{phone_number_id}/messages"
                                        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
                                        reply_text = "Thank you for connecting with us. Our team will contact you shortly!"
                                        payload = {"messaging_product": "whatsapp", "to": raw_phone, "type": "text", "text": {"body": reply_text}}
                                        requests.post(url, json=payload, headers=headers, timeout=10)
                                except Exception as e:
                                    logger.error(f"[Webhook] Fallback auto-reply send error: {e}")

                    except Exception:
                        logger.exception(
                            "[Webhook] Error processing message "
                            "phone_number_id=%s client=%s",
                            phone_number_id,
                            client.name if client else "JMS/Gigatel-internal",
                        )

                # ── Process status updates ────────────────────────────────
                if value.get("statuses") and phone_number_id == "1168578376348442":
                    try:
                        import hashlib
                        import hmac
                        import time
                        import threading
                        import requests

                        insights_url = os.getenv(
                            "INSIGHTS_WEBHOOK_URL",
                            "https://insightsinstitute-fcdqe4gjcfe5c6gn.centralindia-01.azurewebsites.net/api/v1/whatsapp/webhook/",
                        ).strip()
                        insights_secret = os.getenv("INSIGHTS_WEBHOOK_SECRET", "").strip()
                        raw_body = request.body or b""
                        sig = request.META.get("HTTP_X_HUB_SIGNATURE_256", "")

                        def forward_status_to_insights(body_bytes, meta_sig, target_url, forward_secret):
                            try:
                                if not target_url.startswith("https://"):
                                    logger.error("[Webhook] Refusing to forward to non-HTTPS URL")
                                    return

                                headers = {
                                    "Content-Type": "application/json",
                                    "X-Forwarded-By": "JMS-CRM-Webhook",
                                }
                                if meta_sig:
                                    headers["X-Hub-Signature-256"] = meta_sig

                                if forward_secret:
                                    ts = str(int(time.time()))
                                    signed_payload = f"{ts}.".encode("utf-8") + body_bytes
                                    fwd_sig = hmac.new(
                                        forward_secret.encode("utf-8"),
                                        signed_payload,
                                        hashlib.sha256,
                                    ).hexdigest()
                                    headers["X-Forwarded-Timestamp"] = ts
                                    headers["X-Forwarded-Signature-256"] = f"sha256={fwd_sig}"

                                res = requests.post(
                                    target_url,
                                    data=body_bytes,
                                    headers=headers,
                                    timeout=(3, 5),
                                    verify=True,
                                    allow_redirects=False,
                                )
                                logger.info(f"[Webhook] Forwarded status to insights institute. Status: {res.status_code}")
                            except Exception as e:
                                logger.error(f"[Webhook] Forwarding status error to insights institute: {e}")

                        threading.Thread(
                            target=forward_status_to_insights,
                            args=(raw_body, sig, insights_url, insights_secret),
                            daemon=True,
                        ).start()
                    except Exception as e:
                        logger.error(f"[Webhook] Failed to start status forwarding thread for insights institute: {e}")

                for stat in value.get("statuses", []):
                    try:
                        _handle_status_update(stat)
                        if phone_number_id in SHREYS_PHONE_NUMBER_IDS:
                            sig = request.META.get("HTTP_X_HUB_SIGNATURE_256", "")
                            st_res = handle_shreys_status_update(
                                stat,
                                raw_meta_payload=payload,
                                sig_header=sig,
                                phone_number_id=phone_number_id,
                            )
                            if st_res:
                                shreys_results.append(st_res)
                    except Exception:
                        logger.exception("[Webhook] Error processing status update")

        if shreys_results:
            from django.http import JsonResponse
            return JsonResponse(
                {
                    "status": "success",
                    "phone_number_id": shreys_results[0].get("phone_number_id", shreys_PHONE_NUMBER_ID),
                    "processed_count": len(shreys_results),
                    "results": shreys_results,
                },
                status=200,
            )

        return HttpResponse("OK", status=200)


# ─────────────────────────────────────────────────────────────────────────────
# Status update handler
# ─────────────────────────────────────────────────────────────────────────────

def _handle_status_update(status_payload: dict):
    """Update message delivery status from Meta webhook."""
    wa_msg_id = status_payload.get("id", "")
    new_status = status_payload.get("status", "")
    error_data = status_payload.get("errors", [])
    recipient_id = status_payload.get("recipient_id", "")
    
    # print(f"\n==================== [WEBHOOK STATUS RECEIVED] ====================")
    # print(f"🔹 wamid: {wa_msg_id}")
    # print(f"🔹 Status: {new_status}")
    # print(f"🔹 Recipient: {recipient_id}")

    if not wa_msg_id or not new_status:
        # print("⚠️ [WEBHOOK STATUS] Missing wa_msg_id or status")
        return

    # Format error message if present
    err_text = ""
    if error_data:
        err_parts = []
        for e in error_data:
            if isinstance(e, dict):
                title = e.get("title") or e.get("message") or ""
                code = e.get("code")
                detail = e.get("error_data", {}).get("details") if isinstance(e.get("error_data"), dict) else ""
                part = f"{title} (code: {code})" if code else title
                if detail:
                    part += f": {detail}"
                err_parts.append(part.strip())
            else:
                err_parts.append(str(e))
        err_text = "; ".join(err_parts) if err_parts else json.dumps(error_data)
        # print(f"⚠️ [WEBHOOK ERROR] {err_text}")

    # 1. Update Message model
    updated = Message.objects.filter(meta_message_id=wa_msg_id).update(
        status=new_status,
        error_message=err_text if err_text else (json.dumps(error_data) if error_data else ""),
    )
    if updated:
        logger.info("[Webhook] Message status wamid=%s -> %s", wa_msg_id, new_status)
    else:
        logger.debug("[Webhook] Unknown Message wamid=%s status=%s", wa_msg_id, new_status)

    # 2. Update CampaignRecipient model for broadcast campaigns
    rec_update_fields = {"status": new_status}
    if err_text:
        rec_update_fields["error_detail"] = err_text

    rec_updated = CampaignRecipient.objects.filter(meta_message_id=wa_msg_id).update(**rec_update_fields)
    if rec_updated:
        logger.info("[Webhook] CampaignRecipient status wamid=%s -> %s", wa_msg_id, new_status)

    # 3. Update JaivikCampaignHistory status if matched by wamid
    try:
        from CRM.models import JaivikCampaignHistory
        jaivik_update = {"status": new_status.capitalize()}
        if err_text:
            jaivik_update["error_message"] = f"wamid:{wa_msg_id} | {err_text}"
        JaivikCampaignHistory.objects.filter(
            error_message=f"wamid:{wa_msg_id}"
        ).update(**jaivik_update)
    except Exception as e:
        logger.debug("[Webhook] Error updating JaivikCampaignHistory status: %s", e)

    # print(f"✅ DB Updated -> Message: {bool(updated)}, CampaignRecipient: {bool(rec_updated)}")
    # print(f"===================================================================\n")

