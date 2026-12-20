"""
Campaign API — CSV phone numbers + approved Meta template → broadcast.

Endpoints:
  GET  /api/campaigns/       → list campaigns for this org
  POST /api/campaigns/       → create + send campaign immediately
  GET  /api/campaigns/<id>/  → get single campaign detail with recipients

How it works (POST):
  1. Validate: template must exist, status=APPROVED, belongs to same org
  2. Normalise phone numbers (strip spaces, add country code if missing)
  3. Create Campaign row (status=running)
  4. Create CampaignRecipient rows (status=pending)
  5. For each recipient → POST to Meta Cloud API send-template-message
  6. Update recipient row (sent / failed + meta_message_id)
  7. Update Campaign totals → status=completed / failed

Meta Cloud API reference:
  POST https://graph.facebook.com/v19.0/{phone_number_id}/messages
  {
    "messaging_product": "whatsapp",
    "to": "919876543210",
    "type": "template",
    "template": {
      "name": "template_name",
      "language": { "code": "en" },
      "components": [
        {
          "type": "body",
          "parameters": [
            { "type": "text", "text": "value1" },
            { "type": "text", "text": "value2" }
          ]
        }
      ]
    }
  }
"""

import base64
import json
import os
import re
import requests
import logging
from django.utils import timezone
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView

from CRM.models import Campaign, CampaignRecipient, Template, WABAAccount, Message
from CRM.views import _get_org_and_waba   

logger = logging.getLogger(__name__)

META_GRAPH_VERSION = "v19.0"
AZURE_CAMPAIGN_BATCH_SIZE = int(os.environ.get("AZURE_CAMPAIGN_BATCH_SIZE", "50"))
AZURE_QUEUE_MAX_PAYLOAD_BYTES = 40_000  # Safe limit below Azure Queue's 64 KB base64 cap


def _resolve_campaign_token(waba) -> str | None:
    """
    Strict multi-tenant token resolution (NO fallback to global token for clients):
    - If waba.phone_number_id matches WHATSAPP_PHONE_NUMBER_ID (Tech Provider),
      use WHATSAPP_TOKEN from .env.
    - For all other phone_number_ids (clients), ONLY use waba.access_token.
    """
    waba_phone_id = str(getattr(waba, "phone_number_id", "") or "").strip()
    tech_provider_phone_id = (os.environ.get("WHATSAPP_PHONE_NUMBER_ID") or "").strip()

    if waba_phone_id and tech_provider_phone_id and waba_phone_id == tech_provider_phone_id:
        permanent_token = (os.environ.get("WHATSAPP_TOKEN") or "").strip()
        return permanent_token or None

    waba_token = (getattr(waba, "access_token", None) or "").strip()
    return waba_token or None


def _build_queue_batches(
    campaign_id: int,
    organization_id: int,
    waba_phone_number_id: str,
    template_name: str,
    language_code: str,
    default_components: list,
    recipient_entries: list[dict],
    max_batch_size: int = AZURE_CAMPAIGN_BATCH_SIZE,
) -> list[dict]:
    """
    Split recipient entries into size-safe batches so each Azure Queue message
    stays well under the 64 KB base64 limit and each Azure Function invocation
    finishes well within the Consumption plan timeout.
    """
    raw_batches = []
    current_batch = []

    base_payload = {
        "campaign_id": campaign_id,
        "organization_id": organization_id,
        "waba_phone_number_id": waba_phone_number_id,
        "template_name": template_name,
        "language_code": language_code,
        "default_components": default_components,
        "batch_index": 0,
        "total_batches": 0,
        "recipients": [],
    }
    base_size = len(json.dumps(base_payload).encode("utf-8"))
    current_size = base_size

    for entry in recipient_entries:
        entry_size = len(json.dumps(entry).encode("utf-8")) + 2
        if current_batch and (
            len(current_batch) >= max_batch_size
            or current_size + entry_size > AZURE_QUEUE_MAX_PAYLOAD_BYTES
        ):
            raw_batches.append(current_batch)
            current_batch = []
            current_size = base_size

        current_batch.append(entry)
        current_size += entry_size

    if current_batch:
        raw_batches.append(current_batch)

    total_batches = len(raw_batches)
    payloads = []
    for idx, batch_recipients in enumerate(raw_batches, start=1):
        payloads.append({
            "campaign_id": campaign_id,
            "organization_id": organization_id,
            "waba_phone_number_id": waba_phone_number_id,
            "template_name": template_name,
            "language_code": language_code,
            "default_components": default_components,
            "batch_index": idx,
            "total_batches": total_batches,
            "recipients": batch_recipients,
        })
    return payloads


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _normalise_phone(raw: str, default_country_code: str = "91") -> str | None:
    """
    Return E.164 digits-only string (no +).
    e.g. "+91 98765 43210" → "919876543210"
         "98765 43210"     → "919876543210"   (India default)
         "1 800 555 0100"  → "18005550100"
    Returns None if the result has fewer than 7 digits (invalid).
    """
    # Remove all non-digit chars except leading +
    stripped = re.sub(r"[^\d+]", "", raw.strip())

    if stripped.startswith("+"):
        digits = stripped[1:]
    else:
        digits = stripped

    if len(digits) < 7:
        return None

    # Handle leading 0 (e.g. 09876543210 -> 11 digits)
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]

    # If it looks like a local number (10 digits for India), prepend country code
    if len(digits) == 10:
        digits = default_country_code + digits

    return digits


def _build_template_components(template: Template, variables: dict) -> list:
    """
    Build the Meta API `components` list from our Template model + user variables.
    variables: { "1": "Hello", "2": "Promo Code" }
    """
    components = []

    # HEADER
    if template.header_type:
        header_type = template.header_type.upper()
        if header_type == "TEXT" and template.header_text:
            header_params = []
            header_vars = re.findall(r"\{\{(\d+)\}\}", template.header_text)
            unique_header_vars = sorted(list(set(header_vars)), key=int)
            for v in unique_header_vars:
                val = variables.get(v, "")
                if not val:
                    val = " "
                header_params.append({"type": "text", "text": str(val)})
            if header_params:
                components.append({
                    "type": "header",
                    "parameters": header_params
                })
            
        elif header_type in ["IMAGE", "VIDEO", "DOCUMENT"]:
            media_url = variables.get("media_url")
            media_id = variables.get("media_id")
            
            media_obj = {}
            if media_id:
                media_obj["id"] = media_id
            elif media_url:
                media_obj["link"] = media_url
                
            if media_obj:
                components.append({
                    "type": "header",
                    "parameters": [
                        {
                            "type": header_type.lower(),
                            header_type.lower(): media_obj
                        }
                    ]
                })

    # BODY
    body_params = []
    body_vars = re.findall(r"\{\{(\d+)\}\}", template.body_text or "")
    unique_body_vars = sorted(list(set(body_vars)), key=int)
    for v in unique_body_vars:
        val = variables.get(v, "")
        if not val:
            val = variables.get("otp", "") or variables.get("code", "") or " "
        body_params.append({"type": "text", "text": str(val)})
    
    if body_params:
        components.append({
            "type": "body",
            "parameters": body_params
        })

    # BUTTONS (Meta Cloud API button parameters if dynamic)
    if template.buttons:
        for idx, btn in enumerate(template.buttons):
            b_type = (btn.get("type") or "").upper()
            # Dynamic URL button
            if b_type in ("URL", "VISIT_WEBSITE"):
                btn_var = variables.get(f"button_{idx}") or variables.get(f"btn_url_{idx}")
                if btn_var:
                    components.append({
                        "type": "button",
                        "sub_type": "url",
                        "index": str(idx),
                        "parameters": [{"type": "text", "text": str(btn_var)}]
                    })
            # Quick reply with payload
            elif b_type == "QUICK_REPLY":
                btn_payload = variables.get(f"button_payload_{idx}")
                if btn_payload:
                    components.append({
                        "type": "button",
                        "sub_type": "quick_reply",
                        "index": str(idx),
                        "parameters": [{"type": "payload", "payload": str(btn_payload)}]
                    })
            # Authentication OTP / Copy Code button
            elif b_type == "OTP":
                otp_code = variables.get("1") or variables.get("otp") or variables.get("code", "")
                if otp_code:
                    components.append({
                        "type": "button",
                        "sub_type": "url",
                        "index": str(idx),
                        "parameters": [{"type": "text", "text": str(otp_code)}]
                    })

    return components


def _upload_media_to_meta(file, phone_number_id: str, access_token: str) -> str:
    """
    Uploads a media file directly to Meta's /media endpoint and returns the media_id.
    """
    url = f"https://graph.facebook.com/{META_GRAPH_VERSION}/{phone_number_id}/media"
    headers = {
        "Authorization": f"Bearer {access_token}"
    }
    
    import mimetypes
    content_type = getattr(file, 'content_type', None)
    if not content_type:
        content_type = mimetypes.guess_type(file.name)[0] or 'application/octet-stream'

    files = {
        "file": (file.name, file.read(), content_type)
    }
    data = {
        "messaging_product": "whatsapp"
    }

    try:
        resp = requests.post(url, headers=headers, data=data, files=files, timeout=60)
        resp_data = resp.json()
        if resp.status_code == 200 and "id" in resp_data:
            return resp_data["id"]
        logger.error(f"Media upload failed: {resp_data}")
        return None
    except Exception as e:
        logger.error(f"Media upload exception: {e}")
        return None


def _send_meta_template_message(
    phone_number_id: str,
    access_token: str,
    to_number: str,
    template_name: str,
    language_code: str,
    components: list,
) -> tuple[bool, str, str]:
    """
    Call Meta Cloud API to send a template message.
    Returns (success: bool, meta_message_id: str, error_detail: str)
    """
    url = f"https://graph.facebook.com/{META_GRAPH_VERSION}/{phone_number_id}/messages"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "to": to_number,
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": language_code},
        },
    }
    if components:
        payload["template"]["components"] = components

    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=15)
        data = resp.json()

        if resp.status_code == 200 and "messages" in data:
            msg_id = data["messages"][0].get("id", "")
            return True, msg_id, ""
        else:
            error = data.get("error", {})
            error_msg = error.get("message", str(data))
            return False, "", error_msg

    except requests.exceptions.Timeout:
        return False, "", "Meta API timeout"
    except requests.exceptions.RequestException as e:
        return False, "", str(e)


# ─── Views ────────────────────────────────────────────────────────────────────

class CampaignListCreateView(APIView):
    """
    GET  /api/campaigns/   → list campaigns (most recent first)
    POST /api/campaigns/   → create + send a campaign
    """
    permission_classes = [permissions.IsAuthenticated]

    # ── GET ──────────────────────────────────────────────────────────────────
    def get(self, request):
        org, waba, err = _get_org_and_waba(request.user)
        if err:
            return Response(err, status=400)

        campaigns = Campaign.objects.filter(organization=org).order_by("-created_at")[:50]

        results = []
        for c in campaigns:
            results.append({
                "id":            c.id,
                "name":          c.name,
                "template_name": c.template_name,
                "status":        c.status,
                "scheduled_at":  c.scheduled_at.isoformat() if c.scheduled_at else None,
                "total_count":   c.total_count,
                "sent_count":    c.sent_count,
                "failed_count":  c.failed_count,
                "created_at":    c.created_at.isoformat(),
            })

        return Response({"count": len(results), "results": results})

    # ── POST ─────────────────────────────────────────────────────────────────
    def post(self, request):
        org, waba, err = _get_org_and_waba(request.user)
        if err:
            return Response(err, status=400)

        # Disallow campaign run for Ai4Trades by phone number ID with Meta error structure
        from django.conf import settings
        from CRM.ai4trades_utils import AI4TRADES_PHONE_NUMBER_ID
        waba_phone_id = str(getattr(waba, 'phone_number_id', '') or '').strip()
        configured_ai4trades_phone = str(getattr(settings, 'AI4TRADES_PHONE_NUMBER_ID', AI4TRADES_PHONE_NUMBER_ID) or '').strip()
        if waba_phone_id and configured_ai4trades_phone and waba_phone_id == configured_ai4trades_phone:
            return Response({
                "error": {
                    "message": "(#100) The parameter phone_number_id is not allowed to run broadcast campaigns or send marketing template messages.",
                    "type": "OAuthException",
                    "code": 100,
                    "error_subcode": 2494010,
                    "fbtrace_id": "ABcDeF12345"
                }
            }, status=400)

        # Convert request.data to a regular dict
        data = {}
        for key, value in request.data.items():
            data[key] = value

        # ── 1. Validate inputs ───────────────────────────────────────────────
        name          = (data.get("name") or "").strip()
        template_id   = data.get("template_id")
        
        # Phone numbers might be stringified if sent via FormData
        phone_numbers_raw = data.get("phone_numbers", [])
        if isinstance(phone_numbers_raw, str):
            try:
                phone_numbers = json.loads(phone_numbers_raw)
            except Exception:
                phone_numbers = []
        else:
            phone_numbers = phone_numbers_raw
            
        variables_raw = data.get("variables") or {}
        if isinstance(variables_raw, str):
            try:
                variables = json.loads(variables_raw)
            except Exception:
                variables = {}
        else:
            variables = variables_raw
            
        media_file = request.FILES.get("media_file")
        scheduled_at_raw = (request.data.get("scheduled_at") or "").strip()
        scheduled_dt = None
        visibility_timeout = 0

        if scheduled_at_raw:
            from django.utils.dateparse import parse_datetime
            parsed_dt = parse_datetime(scheduled_at_raw)
            if not parsed_dt:
                return Response(
                    {"error": "'scheduled_at' must be a valid ISO-8601 datetime (e.g. 2026-12-20T15:30:00+05:30)."},
                    status=400,
                )
            if timezone.is_naive(parsed_dt):
                parsed_dt = timezone.make_aware(parsed_dt, timezone.get_current_timezone())

            delay_seconds = int((parsed_dt - timezone.now()).total_seconds())
            if delay_seconds <= 0:
                return Response(
                    {"error": "'scheduled_at' must be in the future."},
                    status=400,
                )
            # Azure Storage Queue supports visibility_timeout up to 7 days (604,800s)
            if delay_seconds > 604_800:
                return Response(
                    {"error": "Campaigns can be scheduled up to 7 days in advance."},
                    status=400,
                )
            scheduled_dt = parsed_dt
            visibility_timeout = delay_seconds

        if not name:
            return Response({"error": "'name' is required."}, status=400)

        if not template_id:
            return Response({"error": "'template_id' is required."}, status=400)

        if not phone_numbers or not isinstance(phone_numbers, list):
            return Response({"error": "'phone_numbers' must be a non-empty list."}, status=400)

        if len(phone_numbers) > 10_000:
            return Response(
                {"error": "Maximum 10,000 recipients per campaign."},
                status=400,
            )

        # ── 2. Load & validate template ──────────────────────────────────────
        try:
            template = Template.objects.get(id=template_id, organization=org)
        except Template.DoesNotExist:
            return Response(
                {"error": "Template not found or does not belong to your organisation."},
                status=404,
            )

        if template.status != "APPROVED":
            return Response(
                {"error": f"Template '{template.name}' is not APPROVED (current: {template.status}). Only APPROVED templates can be sent."},
                status=400,
            )

        # ── 3. Normalise phone numbers & recipient vars ──────────────────────
        normalised = []
        recipient_vars_map = {}  # {normalised_phone: {"1": "Rahul", ...}}
        invalid    = []
        seen       = set()

        for item in phone_numbers:
            if isinstance(item, dict):
                raw_phone = item.get("phone") or item.get("number") or item.get("phone_number")
                rec_vars = item.get("vars") or item.get("variables") or {}
            else:
                raw_phone = str(item)
                rec_vars = {}

            n = _normalise_phone(str(raw_phone))
            if n is None:
                invalid.append(str(raw_phone))
            elif n in seen:
                pass  # silent dedup
            else:
                seen.add(n)
                normalised.append(n)
                if rec_vars and isinstance(rec_vars, dict):
                    recipient_vars_map[n] = rec_vars

        if not normalised:
            return Response(
                {"error": "No valid phone numbers found after normalisation.",
                 "invalid_samples": invalid[:10]},
                status=400,
            )

        # Enforce strict multi-tenant isolation:
        # Clients MUST use their own access_token. Global WHATSAPP_TOKEN is ONLY
        # allowed for the Tech Provider phone_number_id configured in .env.
        token = _resolve_campaign_token(waba)
        if not token:
            return Response(
                {"error": "No WhatsApp access token found for your organization. Please connect via Embedded Signup."},
                status=400,
            )

        # ── 3.5 Upload Media File (if provided) ──────────────────────────────
        if media_file:
            media_id = _upload_media_to_meta(media_file, waba.phone_number_id, token)
            if media_id:
                variables["media_id"] = media_id
            else:
                return Response({"error": "Failed to upload media file to Meta. Please try again."}, status=500)

        # ── 4. Create Campaign record ────────────────────────────────────────
        initial_status = "scheduled" if scheduled_dt else "queued"
        campaign = Campaign.objects.create(
            organization=org,
            template=template,
            template_name=template.name,
            name=name,
            variables=variables,
            total_count=len(normalised),
            status=initial_status,
            scheduled_at=scheduled_dt,
        )

        # ── 5. Bulk-create recipient rows ────────────────────────────────────
        recipient_objs = [
            CampaignRecipient(campaign=campaign, phone_number=n, status="pending")
            for n in normalised
        ]
        CampaignRecipient.objects.bulk_create(recipient_objs)

        # ── 6. Build template components & push batches to Azure Storage Queue ─
        default_components = _build_template_components(template, variables)
        recipients = list(
            CampaignRecipient.objects.filter(campaign=campaign)
            .order_by("id")
            .only("id", "phone_number")
        )

        recipient_entries = []
        for rec in recipients:
            entry = {"id": rec.id, "phone": rec.phone_number}
            rec_vars = recipient_vars_map.get(rec.phone_number)
            if rec_vars:
                merged_vars = {**variables, **rec_vars}
                entry["components"] = _build_template_components(template, merged_vars)
            recipient_entries.append(entry)

        batch_payloads = _build_queue_batches(
            campaign_id=campaign.id,
            organization_id=org.id,
            waba_phone_number_id=str(waba.phone_number_id),
            template_name=template.name,
            language_code=template.language,
            default_components=default_components,
            recipient_entries=recipient_entries,
        )

        # Security: NEVER include access_token in queue messages.
        # The Azure Function resolves the client token securely from PostgreSQL.
        conn_str = (
            os.environ.get("AZURE_STORAGE_CONNECTION_STRING")
            or os.environ.get("DEPLOYMENT_STORAGE_CONNECTION_STRING")
            or ""
        ).strip()
        queue_name = (os.environ.get("AZURE_QUEUE_NAME") or "whatsapp-campaigns").strip()

        if not conn_str:
            campaign.status = "failed"
            campaign.error_log = "Queue Error: AZURE_STORAGE_CONNECTION_STRING is not configured."
            campaign.save(update_fields=["status", "error_log", "updated_at"])
            return Response(
                {"error": "Campaign queue is not configured on the server."},
                status=500,
            )

        queued_batches = 0
        queued_recipient_ids = set()
        try:
            from azure.storage.queue import QueueClient

            queue_client = QueueClient.from_connection_string(conn_str, queue_name)

            for payload in batch_payloads:
                encoded_message = base64.b64encode(
                    json.dumps(payload).encode("utf-8")
                ).decode("utf-8")
                if visibility_timeout > 0:
                    queue_client.send_message(encoded_message, visibility_timeout=visibility_timeout)
                else:
                    queue_client.send_message(encoded_message)
                queued_batches += 1
                for r in payload["recipients"]:
                    queued_recipient_ids.add(r["id"])

        except Exception as e:
            logger.exception("Failed to queue campaign %s to Azure Storage Queue", campaign.id)
            unqueued_ids = [r.id for r in recipients if r.id not in queued_recipient_ids]
            if unqueued_ids:
                CampaignRecipient.objects.filter(id__in=unqueued_ids).update(
                    status="failed",
                    error_detail=f"Queue Error: {str(e)[:500]}",
                )
            campaign.failed_count = len(unqueued_ids)
            campaign.status = "failed" if queued_batches == 0 else "running"
            campaign.error_log = (
                f"Queue Error after {queued_batches}/{len(batch_payloads)} batches: {str(e)[:1000]}"
            )
            campaign.save(update_fields=["status", "failed_count", "error_log", "updated_at"])
            return Response(
                {
                    "error": "Failed to queue campaign for processing.",
                    "detail": str(e),
                    "batches_queued": queued_batches,
                    "total_batches": len(batch_payloads),
                },
                status=500,
            )

        return Response({
            "id":                      campaign.id,
            "name":                    campaign.name,
            "template_name":           campaign.template_name,
            "status":                  campaign.status,
            "scheduled_at":            campaign.scheduled_at.isoformat() if campaign.scheduled_at else None,
            "total_count":             campaign.total_count,
            "batches_queued":          queued_batches,
            "invalid_numbers_skipped": len(invalid),
            "message":                 (
                f"Campaign scheduled for {campaign.scheduled_at.isoformat()}."
                if campaign.scheduled_at
                else "Campaign launched! Messages are being sent in the background."
            ),
            "created_at":              campaign.created_at.isoformat(),
        }, status=202)

        # ── LEGACY THREADING IMPLEMENTATION (COMMENTED OUT — REPLACED BY AZURE QUEUE) ──
        # sent_count   = 0
        # failed_count = 0
        # error_samples = []
        # recipients = CampaignRecipient.objects.filter(campaign=campaign).order_by("id")
        # import concurrent.futures
        # from django.db import close_old_connections
        #
        # def process_recipient(recipient):
        #     close_old_connections()
        #     try:
        #         rec_vars = recipient_vars_map.get(recipient.phone_number)
        #         if rec_vars:
        #             merged_vars = {**variables, **rec_vars}
        #             recipient_components = _build_template_components(template, merged_vars)
        #         else:
        #             recipient_components = default_components
        #         success, msg_id, error_detail = _send_meta_template_message(
        #             phone_number_id=waba.phone_number_id,
        #             access_token=token,
        #             to_number=recipient.phone_number,
        #             template_name=template.name,
        #             language_code=template.language,
        #             components=recipient_components,
        #         )
        #         if success:
        #             recipient.status = "sent"
        #             recipient.meta_message_id = msg_id
        #             recipient.sent_at = timezone.now()
        #         else:
        #             recipient.status = "failed"
        #             recipient.error_detail = error_detail
        #         recipient.save()
        #         return success, error_detail, recipient.phone_number
        #     except Exception as e:
        #         recipient.status = "failed"
        #         recipient.error_detail = f"System Error: {str(e)}"
        #         recipient.save()
        #         return False, f"System Error: {str(e)}", recipient.phone_number
        #     finally:
        #         close_old_connections()
        #
        # with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        #     futures = [executor.submit(process_recipient, recipient) for recipient in recipients]
        #     for future in concurrent.futures.as_completed(futures):
        #         success, error_detail, phone_number = future.result()
        #         if success:
        #             sent_count += 1
        #         else:
        #             failed_count += 1
        #             if len(error_samples) < 5:
        #                 error_samples.append(f"{phone_number}: {error_detail}")
        #
        # campaign.sent_count = sent_count
        # campaign.failed_count = failed_count
        # campaign.error_log = "\n".join(error_samples)
        # campaign.status = "completed" if failed_count == 0 else ("failed" if sent_count == 0 else "completed")
        # campaign.save()


class CampaignDetailView(APIView):
    """
    GET /api/campaigns/<id>/  → full campaign detail + recipient list
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        org, waba, err = _get_org_and_waba(request.user)
        if err:
            return Response(err, status=400)

        try:
            campaign = Campaign.objects.get(id=pk, organization=org)
        except Campaign.DoesNotExist:
            return Response({"error": "Campaign not found."}, status=404)

        recipients = list(campaign.recipients.all().order_by("id"))
        
        # Batch lookup any updated delivery statuses from Message table by meta_message_id
        meta_ids = [r.meta_message_id for r in recipients if r.meta_message_id]
        msg_status_map = {}
        if meta_ids:
            try:
                messages = Message.objects.filter(meta_message_id__in=meta_ids).values('meta_message_id', 'status', 'error_message')
                msg_status_map = {m['meta_message_id']: m for m in messages}
            except Exception as e:
                logger.warning(f"Could not query Message table for campaign recipient status sync: {e}")

        recipient_data = []
        for r in recipients:
            current_status = r.status
            current_error = r.error_detail

            # If Message table has status from Meta webhook and CampaignRecipient differs
            if r.meta_message_id in msg_status_map:
                m_info = msg_status_map[r.meta_message_id]
                m_stat = m_info.get('status')
                if m_stat and m_stat != r.status:
                    current_status = m_stat
                    if m_info.get('error_message'):
                        current_error = m_info.get('error_message')
                    try:
                        CampaignRecipient.objects.filter(id=r.id).update(
                            status=current_status,
                            error_detail=current_error
                        )
                    except Exception as e:
                        logger.warning(f"Could not persist recipient status: {e}")

            recipient_data.append({
                "phone_number":    r.phone_number,
                "status":          current_status,
                "meta_message_id": r.meta_message_id,
                "error_detail":    current_error,
                "sent_at":         r.sent_at.isoformat() if r.sent_at else None,
            })

        return Response({
            "id":            campaign.id,
            "name":          campaign.name,
            "template_name": campaign.template_name,
            "status":        campaign.status,
            "scheduled_at":  campaign.scheduled_at.isoformat() if campaign.scheduled_at else None,
            "total_count":   campaign.total_count,
            "sent_count":    campaign.sent_count,
            "failed_count":  campaign.failed_count,
            "variables":     campaign.variables,
            "error_log":     campaign.error_log,
            "created_at":    campaign.created_at.isoformat(),
            "recipients":    recipient_data,
        })

    def patch(self, request, pk):
        """
        PATCH /api/campaigns/<id>/  → stop / cancel / pause a scheduled or running campaign
        Body: { "status": "stopped" | "cancelled" | "paused" }
        """
        org, waba, err = _get_org_and_waba(request.user)
        if err:
            return Response(err, status=400)

        try:
            campaign = Campaign.objects.get(id=pk, organization=org)
        except Campaign.DoesNotExist:
            return Response({"error": "Campaign not found."}, status=404)

        new_status = (request.data.get("status") or "").strip().lower()
        allowed_halt_statuses = {"stopped", "cancelled", "paused"}
        if new_status not in allowed_halt_statuses:
            return Response(
                {"error": "Only 'stopped', 'cancelled', or 'paused' status updates are allowed."},
                status=400,
            )

        if campaign.status in ("completed", "failed"):
            return Response(
                {"error": f"Cannot update a campaign that is already '{campaign.status}'."},
                status=400,
            )

        campaign.status = new_status
        campaign.save(update_fields=["status", "updated_at"])

        return Response({
            "id":           campaign.id,
            "name":         campaign.name,
            "status":       campaign.status,
            "scheduled_at": campaign.scheduled_at.isoformat() if campaign.scheduled_at else None,
            "message":      f"Campaign has been {new_status}.",
        })
