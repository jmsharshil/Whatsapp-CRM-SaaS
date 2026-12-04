import os
import requests
import logging
import threading
from django.conf import settings
from .models import AvantikaContact, AvantikaTemplate
from django.db import models
from .jmschatagents_views import SafeCache

logger = logging.getLogger(__name__)

avantika_sessions = SafeCache(prefix="avantika_sess:", default_ttl=60 * 60)
AVANTIKA_SESSION_TTL = 60 * 60


AVANTIKA_BOT_TRIGGER = "avantika"
JAIVIK_PHONE_NUMBER_ID = "1232951769906831"

def _jaivik_api_url() -> str:
    version = os.getenv("WHATSAPP_API_VERSION", "v22.0")
    return f"https://graph.facebook.com/{version}/{JAIVIK_PHONE_NUMBER_ID}/messages"

def _jaivik_headers() -> dict:
    from .models import ClientAccount, WABAAccount
    token = None
    try:
        c_acc = ClientAccount.objects.filter(phone_number_id=JAIVIK_PHONE_NUMBER_ID).first()
        if c_acc and c_acc.access_token:
            token = c_acc.access_token
        if not token:
            w_acc = WABAAccount.objects.filter(phone_number_id=JAIVIK_PHONE_NUMBER_ID).first()
            if w_acc and w_acc.access_token:
                token = w_acc.access_token
    except Exception as e:
        logger.warning(f"[Jaivik] Could not fetch DB access_token: {e}")

    if not token:
        logger.error(f"[Jaivik] No access_token found in DB for phone_number_id={JAIVIK_PHONE_NUMBER_ID}")

    return {
        "Authorization": f"Bearer {token or ''}",
        "Content-Type": "application/json",
    }

def _jaivik_send_payload_sync(payload: dict) -> tuple[bool, str, str]:
    """Send payload to Jaivik Meta WhatsApp API synchronously and return (success, msg_id, error)."""
    try:
        res = requests.post(_jaivik_api_url(), json=payload, headers=_jaivik_headers(), timeout=15)
        data = res.json()
        if res.status_code < 300 and "messages" in data and len(data["messages"]) > 0:
            msg_id = data["messages"][0].get("id", "")
            return True, msg_id, ""
        else:
            err = data.get("error", {})
            err_msg = err.get("message") or res.text
            logger.error(f"[Jaivik] Error sending message: {err_msg}")
            return False, "", err_msg
    except Exception as e:
        logger.error(f"[Jaivik] Exception sending message: {e}")
        return False, "", str(e)


def _jaivik_send_payload(payload: dict):
    """Fire-and-forget payload sender for bot responses."""
    def _send():
        _jaivik_send_payload_sync(payload)
    threading.Thread(target=_send, daemon=True).start()


def jaivik_send_text(to: str, text: str):
    if not to: return
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": f"91{to.lstrip('+')}" if len(to.lstrip('+')) == 10 else to.lstrip('+'),
        "type": "text",
        "text": {"preview_url": False, "body": text},
    }
    _jaivik_send_payload(payload)


def jaivik_send_image(to: str, image_url: str, caption: str = ""):
    if not to: return
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": f"91{to.lstrip('+')}" if len(to.lstrip('+')) == 10 else to.lstrip('+'),
        "type": "image",
        "image": {"link": image_url, "caption": caption},
    }
    _jaivik_send_payload(payload)


def jaivik_send_video(to: str, video_url: str, caption: str = ""):
    if not to: return
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": f"91{to.lstrip('+')}" if len(to.lstrip('+')) == 10 else to.lstrip('+'),
        "type": "video",
        "video": {"link": video_url, "caption": caption},
    }
    return _jaivik_send_payload_sync(payload)


def jaivik_send_document(to: str, document_url: str, filename: str = "", caption: str = ""):
    if not to: return
    doc_obj = {"link": document_url}
    if filename:
        doc_obj["filename"] = filename
    if caption:
        doc_obj["caption"] = caption
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": f"91{to.lstrip('+')}" if len(to.lstrip('+')) == 10 else to.lstrip('+'),
        "type": "document",
        "document": doc_obj,
    }
    return _jaivik_send_payload_sync(payload)


def jaivik_send_template(to: str, template_name: str, language_code: str = "en", components: list = None) -> tuple[bool, str, str]:
    if not to: return False, "", "No recipient specified"
    template_data = {
        "name": template_name,
        "language": {"code": language_code},
    }
    if components:
        template_data["components"] = components

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": f"91{to.lstrip('+')}" if len(to.lstrip('+')) == 10 else to.lstrip('+'),
        "type": "template",
        "template": template_data,
    }
    return _jaivik_send_payload_sync(payload)


def _handle_avantika_bot(phone: str, text: str, phone_number_id: str = None, inbound_msg_id: int = None, client_name: str = "") -> bool:
    """Avantika bot logic using Jaivik views.
    As per user request, this bot should NOT auto-reply to incoming messages.
    The inbound message is already saved by the unified webhook.
    """
    return True


def generate_avantika_image(contact, active_template) -> str:
    from PIL import Image, ImageDraw, ImageFont
    from io import BytesIO
    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage
    
    clean_phone = contact.phone.lstrip('+')
    
    with active_template.base_image.open('rb') as f:
        img = Image.open(f).convert("RGB")
        draw = ImageDraw.Draw(img)
        
        def get_specific_font(font_filename, size):
            from django.conf import settings
            import os
            
            crm_dir = os.path.dirname(os.path.abspath(__file__))
            fonts_dir = os.path.join(crm_dir, 'fonts')
            
            name_map = {
                'franklin gothic medium cond': 'framdcn.ttf',
                'framdcn': 'framdcn.ttf',
                'framdcn.ttf': 'framdcn.ttf',
                'calibri': 'calibri.ttf',
                'calibri.ttf': 'calibri.ttf',
                'microsoft uighur': 'msuighur.ttf',
                'msuighur': 'msuighur.ttf',
                'msuighur.ttf': 'msuighur.ttf',
                'sitla heading semi bold': 'SitkaVF.ttf',
                'sitka heading': 'SitkaVF.ttf',
                'sitkavf': 'SitkaVF.ttf',
                'sitkavf.ttf': 'SitkaVF.ttf',
                'sylfaen': 'sylfaen.ttf',
                'sylfaen.ttf': 'sylfaen.ttf',
            }
            clean_key = (font_filename or '').strip().lower()
            resolved_file = name_map.get(clean_key, font_filename)
            
            font_paths = [
                os.path.join(fonts_dir, resolved_file),
                os.path.join(settings.BASE_DIR, 'CRM', 'fonts', resolved_file),
                os.path.join(fonts_dir, font_filename),
                os.path.join(settings.BASE_DIR, 'CRM', 'fonts', font_filename),
                resolved_file,
                font_filename,
                os.path.join(r"C:\Windows\Fonts", resolved_file),
            ]
            
            font_paths.append(os.path.join(fonts_dir, 'framdcn.ttf'))
            
            for path in font_paths:
                try:
                    loaded_font = ImageFont.truetype(path, size)
                    # print(f"[AVANTIKA PIL FONT] Requested='{font_filename}' (size={size}) -> Loaded='{path}' | FontName={loaded_font.getname()}", flush=True)
                    return loaded_font
                except IOError as io_err:
                    continue
            # print(f"[AVANTIKA PIL FONT ERROR] Could not load any font for '{font_filename}'! Using default!", flush=True)
            return ImageFont.load_default()
            
        n_font_file = getattr(active_template, 'name_font', 'Montserrat-ExtraBold.ttf')
        a_font_file = getattr(active_template, 'address_font', 'Montserrat-Medium.ttf')
        p_font_file = getattr(active_template, 'phone_font', 'Montserrat-SemiBold.ttf')
        
        name_font = get_specific_font(n_font_file, active_template.font_size)
        
        # Fallback to calculated defaults if DB doesn't have the new fields yet
        p_font_size = getattr(active_template, 'phone_font_size', max(12, int(active_template.font_size * 0.75)))
        a_font_size = getattr(active_template, 'address_font_size', max(12, int(active_template.font_size * 0.75)))
        
        phone_font = get_specific_font(p_font_file, p_font_size)
        address_font = get_specific_font(a_font_file, a_font_size)
        
        display_name = contact.name.strip()
        
        draw.text((active_template.name_x, active_template.name_y), display_name, fill=active_template.text_color, font=name_font, anchor="mt")
        
        name_bbox = draw.textbbox((active_template.name_x, active_template.name_y), display_name, font=name_font, anchor="mt")
        next_y = name_bbox[3] + 12
        
        address = getattr(contact, "address", "")
        if address:
            draw.text((active_template.name_x, next_y), address.strip(), fill=active_template.text_color, font=address_font, anchor="mt")
            address_bbox = draw.textbbox((active_template.name_x, next_y), address.strip(), font=address_font, anchor="mt")
            next_y = address_bbox[3] + 12
            
        if len(clean_phone) == 10:
            formatted_phone = f"+91 {clean_phone}"
        elif len(clean_phone) == 12 and clean_phone.startswith("91"):
            formatted_phone = f"+91 {clean_phone[2:]}"
        else:
            formatted_phone = clean_phone
            
        draw.text((active_template.name_x, next_y), formatted_phone, fill=active_template.text_color, font=phone_font, anchor="mt")
        
        buffer = BytesIO()
        img.save(buffer, format="JPEG")
        
        import time
        timestamp = int(time.time())
        generated_filename = f"avantika/generated/gen_{clean_phone}_{timestamp}.jpg"
        
        # We don't necessarily need to delete the exact old one since the timestamp is unique now,
        # but if we wanted to clean up we could list and delete old files. 
        # For now, just save the new one to avoid Meta cache.
        default_storage.save(generated_filename, ContentFile(buffer.getvalue()))
        
        file_url = default_storage.url(generated_filename)
        
        if file_url.startswith('/'):
            domain = getattr(settings, "DOMAIN_URL", "https://whatsappcrmsaas-emdke9dnb4f8bne6.centralindia-01.azurewebsites.net").rstrip('/')
            image_url = f"{domain}{file_url}"
        else:
            image_url = file_url
        # print(f"[AVANTIKA GENERATED IMAGE] Saved='{generated_filename}' | file_url='{file_url}' | Final WhatsApp image_url='{image_url}'", flush=True)
            
    return image_url
