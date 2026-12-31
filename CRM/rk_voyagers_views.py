import json
import logging
import uuid
import requests
from django.conf import settings
from django.core.files.storage import default_storage
from django.core.files.base import ContentFile
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import AllowAny

from CRM.models import Customer, Conversation, Message, ClientAccount
from .rk_voyagers_utils import rk_voyagers_PHONE_NUMBER_ID

logger = logging.getLogger(__name__)

def download_media_from_whatsapp(media_id: str, access_token: str) -> str:
    try:
        url = f"https://graph.facebook.com/v22.0/{media_id}"
        headers = {"Authorization": f"Bearer {access_token}"}
        res = requests.get(url, headers=headers, timeout=10)
        if res.status_code != 200:
            logger.error("[rk_voyagers] Failed to get media URL for %s: %s", media_id, res.text)
            return ""
        media_url = res.json().get("url")
        if not media_url:
            return ""
        
        file_res = requests.get(media_url, headers=headers, timeout=15)
        if file_res.status_code != 200:
            logger.error("[rk_voyagers] Failed to download media %s", media_id)
            return ""
            
        content_type = file_res.headers.get("Content-Type", "").split(";")[0].strip()
        ext_map = {
            "image/jpeg": "jpg",
            "image/jpg": "jpg",
            "image/png": "png",
            "image/webp": "webp",
            "image/gif": "gif",
            "video/mp4": "mp4",
            "video/3gpp": "3gp",
            "video/quicktime": "mov",
            "audio/mp4": "m4a",
            "audio/aac": "aac",
            "audio/amr": "amr",
            "audio/ogg": "ogg",
            "audio/opus": "opus",
            "audio/mpeg": "mp3",
            "application/pdf": "pdf",
            "application/msword": "doc",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
            "application/vnd.ms-excel": "xls",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
            "application/vnd.ms-powerpoint": "ppt",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
            "text/plain": "txt",
        }
        
        ext = ext_map.get(content_type)
        if not ext:
            ext = content_type.split("/")[-1]
            if not ext or len(ext) > 6 or not ext.isalnum():
                ext = "bin"
            
        file_name = f"rk_voyagers_media/{uuid.uuid4().hex}.{ext}"
        saved_path = default_storage.save(file_name, ContentFile(file_res.content))
        return default_storage.url(saved_path)
    except Exception as e:
        logger.error("[rk_voyagers] Error downloading media: %s", e)
        return ""

def handle_rk_voyagers_message(msg: dict, contact: dict = None):
    number   = msg.get("from", "")
    msg_id   = msg.get("id", "")
    msg_type = msg.get("type", "text")
    profile_name = (contact or {}).get("profile", {}).get("name", "").strip()

    body = ""
    display_body = ""
    if msg_type == "text":
        body = msg.get("text", {}).get("body", "").strip()
        display_body = body
    elif msg_type == "interactive":
        idata = msg.get("interactive", {})
        itype = idata.get("type")
        if itype == "button_reply":
            body = idata["button_reply"]["id"]
            display_body = idata["button_reply"].get("title", body)
        elif itype == "list_reply":
            body = idata["list_reply"]["id"]
            display_body = idata["list_reply"].get("title", body)
    elif msg_type == "button":
        body = msg.get("button", {}).get("payload", "").strip()
        display_body = msg.get("button", {}).get("text", body).strip()
    elif msg_type in ["image", "video", "audio", "document", "sticker"]:
        media_id = msg.get(msg_type, {}).get("id")
        if media_id:
            rk_phone_id = getattr(settings, 'rk_voyagers_PHONE_NUMBER_ID', rk_voyagers_PHONE_NUMBER_ID)
            client_account_obj = ClientAccount.objects.filter(phone_number_id=rk_phone_id).first()
            token = client_account_obj.access_token if client_account_obj and client_account_obj.access_token else getattr(settings, "META_PERMANENT_TOKEN", "")
            dl_url = download_media_from_whatsapp(media_id, token)
            if dl_url:
                prefix = f"[{msg_type.upper()}]"
                body = f"{prefix} {dl_url}"
                display_body = body
            else:
                body = f"[{msg_type}]"
                display_body = f"[{msg_type}]"
        else:
            body = f"[{msg_type}]"
            display_body = f"[{msg_type}]"
            
    elif msg_type == "location":
        lat = msg.get("location", {}).get("latitude")
        lng = msg.get("location", {}).get("longitude")
        name = msg.get("location", {}).get("name", "")
        address = msg.get("location", {}).get("address", "")
        loc_str = []
        if name: loc_str.append(name)
        if address: loc_str.append(address)
        loc_str.append(f"https://maps.google.com/?q={lat},{lng}")
        
        body = f"📍 Location: " + " - ".join(loc_str)
        display_body = body

    elif msg_type == "contacts":
        contacts = msg.get("contacts", [])
        c_list = []
        for c in contacts:
            phones = c.get("phones", [])
            c_phone = phones[0].get("phone", "") if phones else ""
            c_name = c.get("name", {}).get("formatted_name") or c_phone
            c_list.append(f"{c_name} ({c_phone})" if (c_phone and c_name != c_phone) else (c_name or c_phone))
        
        body = "👤 Contact: " + ", ".join(c_list)
        display_body = body

    if not display_body:
        body = f"[{msg_type}] " + json.dumps(msg.get(msg_type, msg))
        display_body = body

    logger.info("[rk_voyagers DEBUG] msg payload: %s", json.dumps(msg))
    logger.info("[rk_voyagers] from=%s type=%s body=%r display_body=%r id=%s", number, msg_type, body, display_body, msg_id)

    customer_obj, created = Customer.objects.get_or_create(
        phone=number,
        defaults={'name': profile_name or number}
    )
    if not created:
        if profile_name and customer_obj.name in ("", customer_obj.phone, "Unknown"):
            customer_obj.name = profile_name
            customer_obj.save(update_fields=["name"])
        elif customer_obj.name in ("", "Unknown"):
            customer_obj.name = number
            customer_obj.save(update_fields=["name"])
    rk_phone_id = rk_voyagers_PHONE_NUMBER_ID
    client_account_obj = ClientAccount.objects.filter(phone_number_id=rk_phone_id).first()

    conv_obj, _ = Conversation.objects.get_or_create(
        customer=customer_obj, 
        phone_number_id=rk_phone_id, 
        defaults={'client': client_account_obj}
    )
    Message.objects.create(
        conversation=conv_obj,
        client=client_account_obj,
        customer=customer_obj,
        meta_message_id=msg_id,
        direction="inbound",
        message_type=msg_type if msg_type in ['text', 'template', 'image', 'document', 'video'] else 'text',
        content=display_body,
        status='delivered'
    )

class RkVoyagersWebhookView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        mode = request.query_params.get("hub.mode")
        token = request.query_params.get("hub.verify_token")
        challenge = request.query_params.get("hub.challenge")

        if mode == "subscribe" and token == getattr(settings, "META_VERIFY_TOKEN", ""):
            return Response(int(challenge), status=200)
        return Response("Forbidden", status=403)

    def post(self, request):
        try:
            data = request.data
            if data.get("object") == "whatsapp_business_account":
                for entry in data.get("entry", []):
                    for change in entry.get("changes", []):
                        value = change.get("value", {})
                        
                        # Handle inbound messages
                        if "messages" in value:
                            contacts = value.get("contacts", [])
                            contact = contacts[0] if contacts else {}
                            for msg in value["messages"]:
                                handle_rk_voyagers_message(msg, contact)
                                
                        # Handle message statuses
                        if "statuses" in value:
                            for status in value["statuses"]:
                                msg_id = status.get("id")
                                status_text = status.get("status")
                                if msg_id and status_text:
                                    Message.objects.filter(meta_message_id=msg_id).update(status=status_text)
                                    
            return Response("EVENT_RECEIVED", status=200)
        except Exception as e:
            logger.error("[rk_voyagers] Webhook error: %s", e)
            return Response("ERROR", status=500)
