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


def render_avantika_image_bytes(
    base_image_file,
    name: str,
    phone: str,
    address: str = "",
    name_x: int = 100,
    name_y: int = 100,
    font_size: int = 60,
    address_font_size: int = 45,
    phone_font_size: int = 45,
    text_color: str = "#000000",
    name_font: str = "framdcn.ttf",
    address_font: str = "framdcn.ttf",
    phone_font: str = "framdcn.ttf",
    text_only: bool = False,
) -> bytes:
    """Render personalized Avantika image in-memory using PIL (JPEG full image or transparent PNG text layer)."""
    from PIL import Image, ImageDraw, ImageFont
    from io import BytesIO

    clean_phone = (phone or "").strip().lstrip('+')

    if text_only:
        with Image.open(base_image_file) as base_img:
            canvas_size = base_img.size
        img = Image.new("RGBA", canvas_size, (0, 0, 0, 0))
    else:
        img = Image.open(base_image_file).convert("RGB")
    draw = ImageDraw.Draw(img)

    def get_specific_font(font_filename, size):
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
        resolved_file = name_map.get(clean_key, font_filename or 'framdcn.ttf')

        font_paths = [
            os.path.join(fonts_dir, resolved_file),
            os.path.join(settings.BASE_DIR, 'CRM', 'fonts', resolved_file),
            os.path.join(fonts_dir, font_filename or 'framdcn.ttf'),
            os.path.join(settings.BASE_DIR, 'CRM', 'fonts', font_filename or 'framdcn.ttf'),
            resolved_file,
            font_filename or 'framdcn.ttf',
            os.path.join(r"C:\Windows\Fonts", resolved_file),
            os.path.join(fonts_dir, 'framdcn.ttf'),
        ]

        for path in font_paths:
            try:
                return ImageFont.truetype(path, size)
            except IOError:
                continue
        return ImageFont.load_default()

    loaded_name_font = get_specific_font(name_font, int(font_size))
    loaded_address_font = get_specific_font(address_font, int(address_font_size))
    loaded_phone_font = get_specific_font(phone_font, int(phone_font_size))

    display_name = (name or "").strip()
    next_y = int(name_y)

    if display_name:
        draw.text((int(name_x), next_y), display_name, fill=text_color, font=loaded_name_font, anchor="mt")
        name_bbox = draw.textbbox((int(name_x), next_y), display_name, font=loaded_name_font, anchor="mt")
        next_y = name_bbox[3] + 12

    clean_address = (address or "").strip()
    if clean_address:
        draw.text((int(name_x), next_y), clean_address, fill=text_color, font=loaded_address_font, anchor="mt")
        address_bbox = draw.textbbox((int(name_x), next_y), clean_address, font=loaded_address_font, anchor="mt")
        next_y = address_bbox[3] + 12

    if len(clean_phone) == 10:
        formatted_phone = f"+91 {clean_phone}"
    elif len(clean_phone) == 12 and clean_phone.startswith("91"):
        formatted_phone = f"+91 {clean_phone[2:]}"
    else:
        formatted_phone = clean_phone

    if formatted_phone:
        draw.text((int(name_x), next_y), formatted_phone, fill=text_color, font=loaded_phone_font, anchor="mt")

    buffer = BytesIO()
    img.save(buffer, format="PNG" if text_only else "JPEG")
    return buffer.getvalue()


def generate_avantika_image(contact, active_template) -> str:
    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage
    import time

    clean_phone = contact.phone.lstrip('+')
    n_font_file = getattr(active_template, 'name_font', 'Montserrat-ExtraBold.ttf')
    a_font_file = getattr(active_template, 'address_font', 'Montserrat-Medium.ttf')
    p_font_file = getattr(active_template, 'phone_font', 'Montserrat-SemiBold.ttf')
    p_font_size = getattr(active_template, 'phone_font_size', max(12, int(active_template.font_size * 0.75)))
    a_font_size = getattr(active_template, 'address_font_size', max(12, int(active_template.font_size * 0.75)))

    with active_template.base_image.open('rb') as f:
        jpeg_bytes = render_avantika_image_bytes(
            base_image_file=f,
            name=contact.name,
            phone=contact.phone,
            address=getattr(contact, "address", ""),
            name_x=active_template.name_x,
            name_y=active_template.name_y,
            font_size=active_template.font_size,
            address_font_size=a_font_size,
            phone_font_size=p_font_size,
            text_color=active_template.text_color,
            name_font=n_font_file,
            address_font=a_font_file,
            phone_font=p_font_file,
        )

    timestamp = int(time.time())
    generated_filename = f"avantika/generated/gen_{clean_phone}_{timestamp}.jpg"
    default_storage.save(generated_filename, ContentFile(jpeg_bytes))
    file_url = default_storage.url(generated_filename)

    if file_url.startswith('/'):
        domain = getattr(settings, "DOMAIN_URL", "https://whatsappcrmsaas-emdke9dnb4f8bne6.centralindia-01.azurewebsites.net").rstrip('/')
        image_url = f"{domain}{file_url}"
    else:
        image_url = file_url

    return image_url
