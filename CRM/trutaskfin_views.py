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

from CRM.models import Customer, Conversation, Message, ClientAccount, WABAAccount
from .trutaskfin_utils import TRUTASKFIN_PHONE_NUMBER_ID

logger = logging.getLogger(__name__)


def download_media_from_whatsapp(media_id: str, access_token: str) -> str:
    try:
        url = f"https://graph.facebook.com/v22.0/{media_id}"
        headers = {"Authorization": f"Bearer {access_token}"}
        res = requests.get(url, headers=headers, timeout=10)
        if res.status_code != 200:
            logger.error("[trutaskfin] Failed to get media URL for %s: %s", media_id, res.text)
            return ""
        media_url = res.json().get("url")
        if not media_url:
            return ""

        file_res = requests.get(media_url, headers=headers, timeout=15)
        if file_res.status_code != 200:
            logger.error("[trutaskfin] Failed to download media %s", media_id)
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

        file_name = f"trutaskfin_media/{uuid.uuid4().hex}.{ext}"
        saved_path = default_storage.save(file_name, ContentFile(file_res.content))
        return default_storage.url(saved_path)
    except Exception as e:
        logger.error("[trutaskfin] Error downloading media: %s", e)
        return ""


def _resolve_trutaskfin_token(phone_id: str) -> str:
    client_acc = ClientAccount.objects.filter(phone_number_id=phone_id).first()
    if client_acc and client_acc.access_token:
        return client_acc.access_token
    waba_acc = WABAAccount.objects.filter(phone_number_id=phone_id).first()
    if waba_acc and waba_acc.access_token:
        return waba_acc.access_token
    return ""


def handle_trutaskfin_message(msg: dict, contact: dict = None):
    from CRM.META.webhook_views import _normalize_e164_phone

    raw_from = (msg.get("from") or "").strip()
    number = _normalize_e164_phone(raw_from)
    if not number:
        return

    msg_id = msg.get("id", "")
    if msg_id and Message.objects.filter(meta_message_id=msg_id).exists():
        return

    msg_type = msg.get("type", "text")
    profile_name = (contact or {}).get("profile", {}).get("name", "").strip()

    body = ""
    display_body = ""
    trutaskfin_phone_id = TRUTASKFIN_PHONE_NUMBER_ID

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
        media_obj = msg.get(msg_type, {})
        media_id = media_obj.get("id")
        caption = (media_obj.get("caption") or "").strip()
        if media_id:
            token = _resolve_trutaskfin_token(trutaskfin_phone_id)
            dl_url = download_media_from_whatsapp(media_id, token) if token else ""
            if dl_url:
                prefix = f"[{msg_type.upper()}]"
                body = f"{prefix} {dl_url}" + (f" - {caption}" if caption else "")
                display_body = body
            else:
                body = f"[{msg_type}]" + (f" {caption}" if caption else "")
                display_body = body
        else:
            body = f"[{msg_type}]"
            display_body = body
    elif msg_type == "location":
        lat = msg.get("location", {}).get("latitude")
        lng = msg.get("location", {}).get("longitude")
        name = msg.get("location", {}).get("name", "")
        address = msg.get("location", {}).get("address", "")
        loc_str = []
        if name:
            loc_str.append(name)
        if address:
            loc_str.append(address)
        loc_str.append(f"https://maps.google.com/?q={lat},{lng}")
        body = "📍 Location: " + " - ".join(loc_str)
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

    logger.info("[trutaskfin DEBUG] msg payload: %s", json.dumps(msg))
    logger.info(
        "[trutaskfin] from=%s type=%s body=%r display_body=%r id=%s",
        number, msg_type, body, display_body, msg_id,
    )

    customer_obj, created = Customer.objects.get_or_create(
        phone=number,
        defaults={"name": profile_name or number},
    )
    if not created:
        if profile_name and customer_obj.name in ("", customer_obj.phone, "Unknown"):
            customer_obj.name = profile_name
            customer_obj.save(update_fields=["name"])
        elif customer_obj.name in ("", "Unknown"):
            customer_obj.name = number
            customer_obj.save(update_fields=["name"])

    client_account_obj = ClientAccount.objects.filter(phone_number_id=trutaskfin_phone_id).first()

    conv_obj, _ = Conversation.objects.get_or_create(
        customer=customer_obj,
        phone_number_id=trutaskfin_phone_id,
        defaults={"client": client_account_obj},
    )
    Message.objects.create(
        conversation=conv_obj,
        client=client_account_obj,
        customer=customer_obj,
        meta_message_id=msg_id,
        direction="inbound",
        message_type=msg_type if msg_type in ["text", "template", "image", "document", "video"] else "text",
        content=display_body,
        status="delivered",
    )


class TrutaskfinWebhookView(APIView):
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

                        if "messages" in value:
                            contacts = value.get("contacts", [])
                            contact = contacts[0] if contacts else {}
                            for msg in value["messages"]:
                                handle_trutaskfin_message(msg, contact)

                        if "statuses" in value:
                            for status in value["statuses"]:
                                msg_id = status.get("id")
                                status_text = status.get("status")
                                if msg_id and status_text:
                                    Message.objects.filter(meta_message_id=msg_id).update(status=status_text)

            return Response("EVENT_RECEIVED", status=200)
        except Exception as e:
            logger.error("[trutaskfin] Webhook error: %s", e)
            return Response("ERROR", status=500)


class TrutaskfinDataAPIView(APIView):
    """
    API to fetch Trutaskfin conversations and messages properly.
    GET /api/trutaskfin/data/?phone_number_id=1569646146230998
    Optional query params:
      - phone: filter by customer phone number
      - direction: filter messages by 'inbound' or 'outbound'
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, *args, **kwargs):
        try:
            from django.db.models import Q, Prefetch

            phone_number_id = (request.GET.get("phone_number_id") or "").strip()
            if not phone_number_id:
                return Response({"error": "phone_number_id is required in query params"}, status=400)

            if phone_number_id != TRUTASKFIN_PHONE_NUMBER_ID:
                return Response({"error": "Invalid phone_number_id"}, status=401)

            client = ClientAccount.objects.filter(phone_number_id=phone_number_id).first()
            waba = WABAAccount.objects.filter(phone_number_id=phone_number_id).first() if not client else None

            direction_filter = (request.GET.get("direction") or "").strip().lower()
            msg_qs = Message.objects.order_by("timestamp")
            if direction_filter in ("inbound", "outbound"):
                msg_qs = msg_qs.filter(direction=direction_filter)

            conv_filter = Q(phone_number_id=phone_number_id)
            if client:
                conv_filter |= Q(client=client)

            conversations = (
                Conversation.objects.filter(conv_filter)
                .distinct()
                .select_related("customer")
                .prefetch_related(Prefetch("messages", queryset=msg_qs))
                .order_by("-created_at")
            )

            phone_filter = (request.GET.get("phone") or "").strip()
            if phone_filter:
                conversations = conversations.filter(customer__phone__icontains=phone_filter)

            export_data = {
                "client": {
                    "name": client.name if client else "Trutaskfin",
                    "phone_number_id": phone_number_id,
                    "waba_id": (client.waba_id if client else (waba.waba_id if waba else "")) or "",
                },
                "total_count": 0,
                "conversations": [],
            }

            for conv in conversations:
                msgs = [
                    {
                        "id": msg.id,
                        "direction": msg.direction,
                        "status": msg.status,
                        "type": msg.message_type,
                        "template_name": msg.template_name or "",
                        "content": msg.content,
                        "timestamp": msg.timestamp.isoformat() if msg.timestamp else None,
                        "meta_message_id": msg.meta_message_id,
                    }
                    for msg in conv.messages.all()
                ]
                export_data["conversations"].append({
                    "id": conv.id,
                    "customer_name": conv.customer.name or conv.customer.phone,
                    "customer_phone": conv.customer.phone,
                    "status": conv.status,
                    "created_at": conv.created_at.isoformat() if conv.created_at else None,
                    "total_messages": len(msgs),
                    "messages": msgs,
                })

            export_data["total_count"] = len(export_data["conversations"])
            return Response(export_data, status=200)
        except Exception as e:
            logger.error("[trutaskfin] Data API error: %s", e, exc_info=True)
            return Response({"error": "Failed to fetch Trutaskfin conversations"}, status=500)


class TrutaskfinLogOutboundAPIView(APIView):
    """
    Sync API for external backends to log outbound WhatsApp templates/messages
    sent using Trutaskfin's phone_number_id (1569646146230998) so they appear
    in CRM Inbox, Dashboard, and TrutaskfinDataAPIView.

    POST /api/trutaskfin/log-outbound/
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        try:
            from CRM.META.webhook_views import _normalize_e164_phone

            data = request.data if isinstance(request.data, dict) else {}

            phone_number_id = str(data.get("phone_number_id") or "").strip()
            if not phone_number_id:
                return Response({"error": "phone_number_id is required"}, status=400)
            if phone_number_id != TRUTASKFIN_PHONE_NUMBER_ID:
                return Response({"error": "Invalid phone_number_id"}, status=401)

            raw_phone = str(data.get("phone") or "").strip()
            clean_phone = _normalize_e164_phone(raw_phone)
            if not clean_phone:
                return Response({"error": "Valid phone is required"}, status=400)

            template_name = str(data.get("template_name") or "").strip()
            content = str(data.get("content") or "").strip()
            if not content:
                if template_name:
                    content = f"[Template: {template_name}]"
                else:
                    return Response({"error": "Either content or template_name is required"}, status=400)

            meta_message_id = str(data.get("meta_message_id") or "").strip()
            if meta_message_id:
                existing = Message.objects.filter(meta_message_id=meta_message_id).first()
                if existing:
                    return Response(
                        {
                            "success": True,
                            "duplicate": True,
                            "message_id": existing.id,
                            "conversation_id": existing.conversation_id,
                        },
                        status=200,
                    )

            customer_name = str(data.get("customer_name") or "").strip()
            if customer_name.lower() == "unknown":
                customer_name = ""

            msg_type = str(data.get("message_type") or ("template" if template_name else "text")).strip().lower()
            if msg_type not in ["text", "template", "image", "document", "video"]:
                msg_type = "template" if template_name else "text"

            status_val = str(data.get("status") or "sent").strip().lower()
            if status_val not in ["queued", "sent", "delivered", "read", "failed"]:
                status_val = "sent"

            customer_obj, created = Customer.objects.get_or_create(
                phone=clean_phone,
                defaults={"name": customer_name or clean_phone},
            )
            if not created and customer_name and customer_obj.name in ("", customer_obj.phone, "Unknown"):
                customer_obj.name = customer_name
                customer_obj.save(update_fields=["name"])

            client_account_obj = ClientAccount.objects.filter(phone_number_id=phone_number_id).first()

            conv_obj, _ = Conversation.objects.get_or_create(
                customer=customer_obj,
                phone_number_id=phone_number_id,
                defaults={"client": client_account_obj},
            )

            msg_obj = Message.objects.create(
                conversation=conv_obj,
                client=client_account_obj,
                customer=customer_obj,
                meta_message_id=meta_message_id or None,
                direction="outbound",
                message_type=msg_type,
                template_name=template_name or None,
                content=content,
                status=status_val,
            )

            return Response(
                {
                    "success": True,
                    "duplicate": False,
                    "message_id": msg_obj.id,
                    "conversation_id": conv_obj.id,
                    "customer_phone": clean_phone,
                },
                status=201,
            )
        except Exception as e:
            logger.error("[trutaskfin] Log outbound API error: %s", e, exc_info=True)
            return Response({"error": "Failed to log outbound message"}, status=500)
