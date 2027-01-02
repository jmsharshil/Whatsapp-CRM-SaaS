import base64
import hashlib
import hmac
import json
import logging
import os
import time
from datetime import datetime, timezone

import azure.functions as func
import psycopg2
import requests

app = func.FunctionApp()

META_GRAPH_VERSION = os.environ.get("META_GRAPH_VERSION", "v19.0")
META_REQUEST_TIMEOUT = (10, 30)  # (connect_timeout, read_timeout) in seconds
MAX_META_RETRIES = 2
# Pace outbound Meta API calls (default 0.25s = ~4 msgs/sec per worker)
# so bursts never trip Meta's rate limits while 50-recipient batches finish in ~15-25s.
META_SEND_DELAY_SECONDS = float(os.environ.get("META_SEND_DELAY_SECONDS", "0.25"))


def parse_conn_string(conn_str: str) -> dict:
    """
    Supports all common Azure PostgreSQL connection string formats:
    1. URI: postgresql://user:pass@host:5432/dbname?sslmode=require
    2. libpq space-separated: host=... dbname=... user=... password=... sslmode=require
    3. Semicolon-separated (ADO.NET / Azure Portal): Server=...;Database=...;Port=5432;User Id=...;Password=...;
    """
    conn_str = conn_str.strip().strip('"').strip("'")
    if conn_str.startswith("postgres://") or conn_str.startswith("postgresql://"):
        return {"dsn": conn_str}

    # Split by ';' if semicolons are present, otherwise split by whitespace
    parts = [p.strip() for p in conn_str.split(";")] if ";" in conn_str else conn_str.split()

    key_map = {
        "host": "host",
        "server": "host",
        "data source": "host",
        "dbname": "dbname",
        "database": "dbname",
        "user": "user",
        "user id": "user",
        "userid": "user",
        "uid": "user",
        "username": "user",
        "password": "password",
        "pwd": "password",
        "port": "port",
        "sslmode": "sslmode",
        "ssl mode": "sslmode",
    }

    params = {}
    for pair in parts:
        if "=" in pair:
            k, v = pair.split("=", 1)
            norm_key = key_map.get(k.strip().lower(), k.strip().lower())
            params[norm_key] = v.strip().strip('"').strip("'")
    return params


def get_db_connection():
    conn_str = (os.environ.get("AZURE_POSTGRESQL_CONNECTIONSTRING") or "").strip()
    if not conn_str:
        raise ValueError("AZURE_POSTGRESQL_CONNECTIONSTRING is missing in Azure Function App settings.")

    params = parse_conn_string(conn_str)
    if "dsn" in params:
        return psycopg2.connect(params["dsn"], connect_timeout=10)

    connect_kwargs = {
        "host": params["host"],
        "dbname": params["dbname"],
        "user": params["user"],
        "password": params["password"],
        "connect_timeout": 10,
        "sslmode": params.get("sslmode", "require"),
    }
    if "port" in params:
        connect_kwargs["port"] = params["port"]
    return psycopg2.connect(**connect_kwargs)


def decode_queue_payload(msg: func.QueueMessage) -> dict:
    raw_bytes = msg.get_body()
    raw_text = raw_bytes.decode("utf-8").strip()

    # Handle both plain JSON (if Functions host auto-decoded base64) and explicit base64
    if raw_text.startswith("{"):
        return json.loads(raw_text)
    return json.loads(base64.b64decode(raw_text).decode("utf-8"))


STOPPED_CAMPAIGN_STATUSES = ("stopped", "cancelled", "paused")


def is_campaign_stopped(cur, campaign_id: int) -> bool:
    """Return True if the campaign was stopped/cancelled/paused or deleted."""
    cur.execute('SELECT status FROM "CRM_campaign" WHERE id = %s', (campaign_id,))
    row = cur.fetchone()
    if not row:
        return True
    return str(row[0] or "").lower() in STOPPED_CAMPAIGN_STATUSES


def resolve_access_token(cur, organization_id: int, waba_phone_number_id: str) -> str | None:
    """
    Strict multi-tenant token resolution (NO fallback to global token for clients):
    - If waba_phone_number_id matches WHATSAPP_PHONE_NUMBER_ID (Tech Provider),
      use WHATSAPP_TOKEN from env.
    - For all other phone_number_ids (clients), ONLY use the client's own
      access_token from CRM_wabaaccount / CRM_clientaccount.
    """
    tech_provider_phone_id = (os.environ.get("WHATSAPP_PHONE_NUMBER_ID") or "").strip()
    if tech_provider_phone_id and waba_phone_number_id == tech_provider_phone_id:
        permanent_token = (os.environ.get("WHATSAPP_TOKEN") or "").strip()
        return permanent_token or None

    # Client path: strictly DB access_token only (never WHATSAPP_TOKEN)
    cur.execute(
        'SELECT access_token FROM "CRM_wabaaccount" '
        "WHERE organization_id = %s AND phone_number_id = %s "
        "LIMIT 1",
        (organization_id, waba_phone_number_id),
    )
    row = cur.fetchone()
    if row and row[0] and str(row[0]).strip():
        return str(row[0]).strip()

    cur.execute(
        'SELECT access_token FROM "CRM_clientaccount" '
        "WHERE phone_number_id = %s "
        "LIMIT 1",
        (waba_phone_number_id,),
    )
    row = cur.fetchone()
    if row and row[0] and str(row[0]).strip():
        return str(row[0]).strip()

    return None


def send_meta_template(
    session: requests.Session,
    waba_phone_number_id: str,
    access_token: str,
    phone_number: str,
    template_name: str,
    language_code: str,
    components: list,
    use_appsecret_proof: bool = True,
) -> tuple[bool, str | None, str]:
    """
    Send a single WhatsApp template message with retry on transient 429/5xx/network errors.
    Returns (success, meta_message_id, error_detail).
    """
    url = f"https://graph.facebook.com/{META_GRAPH_VERSION}/{waba_phone_number_id}/messages"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    params = {}
    app_secret = (os.environ.get("META_APP_SECRET") or "").strip()
    if use_appsecret_proof and app_secret:
        params["appsecret_proof"] = hmac.new(
            app_secret.encode("utf-8"),
            access_token.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    template_obj = {
        "name": template_name,
        "language": {"code": language_code},
    }
    if components:
        template_obj["components"] = components

    body = {
        "messaging_product": "whatsapp",
        "to": phone_number,
        "type": "template",
        "template": template_obj,
    }

    last_error = ""
    for attempt in range(MAX_META_RETRIES + 1):
        try:
            res = session.post(url, params=params, json=body, headers=headers, timeout=META_REQUEST_TIMEOUT)
            if res.status_code == 200:
                data = res.json()
                msg_id = (data.get("messages") or [{}])[0].get("id")
                return True, msg_id, ""

            # Retry on Meta rate limit (429) or server errors (5xx)
            if res.status_code in (429, 500, 502, 503, 504) and attempt < MAX_META_RETRIES:
                retry_after = res.headers.get("Retry-After")
                try:
                    backoff = float(retry_after) if retry_after else float(2 ** attempt)
                except ValueError:
                    backoff = float(2 ** attempt)
                backoff = min(max(backoff, 1.0), 30.0)
                logging.warning(
                    "Transient Meta error %s for %s (attempt %s/%s). Retrying in %ss.",
                    res.status_code, phone_number, attempt + 1, MAX_META_RETRIES + 1, backoff,
                )
                time.sleep(backoff)
                continue

            last_error = f"HTTP {res.status_code}: {res.text[:500]}"
            return False, None, last_error

        except requests.RequestException as exc:
            last_error = f"Network error: {str(exc)[:500]}"
            if attempt < MAX_META_RETRIES:
                time.sleep(2 ** attempt)
                continue
            return False, None, last_error

    return False, None, last_error or "Unknown Meta API error"


def refresh_campaign_status(cur, campaign_id: int, error_sample: str | None = None) -> None:
    """
    Atomically recompute campaign counts from CRM_campaignrecipient so parallel batches
    never overwrite each other's totals, and finalize status once pending == 0.
    Uses SELECT ... FOR UPDATE on CRM_campaign to prevent race conditions when
    multiple batches finish at the exact same millisecond.
    """
    cur.execute('SELECT status FROM "CRM_campaign" WHERE id = %s FOR UPDATE', (campaign_id,))
    row = cur.fetchone()
    if not row:
        return
    current_status = str(row[0] or "").lower()

    cur.execute(
        'SELECT '
        "  COUNT(*) FILTER (WHERE status IN ('sent', 'delivered', 'read')) AS sent_cnt, "
        "  COUNT(*) FILTER (WHERE status = 'failed') AS failed_cnt, "
        "  COUNT(*) FILTER (WHERE status = 'pending') AS pending_cnt "
        'FROM "CRM_campaignrecipient" '
        "WHERE campaign_id = %s",
        (campaign_id,),
    )
    sent_cnt, failed_cnt, pending_cnt = cur.fetchone()

    # Preserve stopped/cancelled/paused status if the campaign was halted
    if current_status in STOPPED_CAMPAIGN_STATUSES:
        cur.execute(
            'UPDATE "CRM_campaign" '
            "SET sent_count = %s, failed_count = %s, updated_at = %s "
            "WHERE id = %s",
            (sent_cnt, failed_cnt, datetime.now(timezone.utc), campaign_id),
        )
        return

    if pending_cnt == 0:
        new_status = "failed" if (sent_cnt == 0 and failed_cnt > 0) else "completed"
    else:
        new_status = "running"

    if error_sample:
        cur.execute(
            'UPDATE "CRM_campaign" '
            "SET sent_count = %s, failed_count = %s, status = %s, "
            "    error_log = CASE WHEN COALESCE(error_log, '') = '' THEN %s ELSE error_log END, "
            "    updated_at = %s "
            "WHERE id = %s",
            (sent_cnt, failed_cnt, new_status, error_sample[:1000], datetime.now(timezone.utc), campaign_id),
        )
    else:
        cur.execute(
            'UPDATE "CRM_campaign" '
            "SET sent_count = %s, failed_count = %s, status = %s, updated_at = %s "
            "WHERE id = %s",
            (sent_cnt, failed_cnt, new_status, datetime.now(timezone.utc), campaign_id),
        )


def log_outbound_crm_message(
    cur,
    waba_phone_number_id: str,
    phone_number: str,
    template_name: str,
    meta_message_id: str | None,
) -> None:
    """
    Log the sent campaign template in CRM_customer / CRM_conversation / CRM_message
    so it appears in the Chat/Inbox UI and receives live webhook status updates.
    Uses a SAVEPOINT so any logging error never affects campaign delivery.
    """
    try:
        cur.execute("SAVEPOINT sp_log_crm_msg")
        digits = "".join(ch for ch in str(phone_number or "") if ch.isdigit())
        if len(digits) == 10:
            normalized_phone = f"+91{digits}"
        elif digits:
            normalized_phone = f"+{digits}"
        else:
            normalized_phone = str(phone_number or "")
        now_utc = datetime.now(timezone.utc)

        # 1. Get or create Customer
        cur.execute('SELECT id FROM "CRM_customer" WHERE phone = %s LIMIT 1', (normalized_phone,))
        row = cur.fetchone()
        if row:
            customer_id = row[0]
        else:
            cur.execute(
                'INSERT INTO "CRM_customer" (phone, name) VALUES (%s, %s) '
                "ON CONFLICT (phone) DO UPDATE SET phone = EXCLUDED.phone RETURNING id",
                (normalized_phone, normalized_phone),
            )
            customer_id = cur.fetchone()[0]

        # 2. Look up ClientAccount (optional)
        cur.execute(
            'SELECT id FROM "CRM_clientaccount" WHERE phone_number_id = %s LIMIT 1',
            (waba_phone_number_id,),
        )
        client_row = cur.fetchone()
        client_id = client_row[0] if client_row else None

        # 3. Get or create Conversation
        cur.execute(
            'SELECT id FROM "CRM_conversation" '
            "WHERE customer_id = %s AND phone_number_id = %s LIMIT 1",
            (customer_id, waba_phone_number_id),
        )
        conv_row = cur.fetchone()
        if conv_row:
            conversation_id = conv_row[0]
        else:
            cur.execute(
                'INSERT INTO "CRM_conversation" '
                "(customer_id, client_id, created_at, status, phone_number_id, bot_state, bot_metadata) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (customer_id, client_id, now_utc, "prospect", waba_phone_number_id, "INIT", "{}"),
            )
            conversation_id = cur.fetchone()[0]

        # 4. Insert Message
        cur.execute(
            'INSERT INTO "CRM_message" '
            "(conversation_id, client_id, customer_id, content, reply_of, timestamp, "
            " direction, status, message_type, template_name, meta_message_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                conversation_id,
                client_id,
                customer_id,
                f"[Template: {template_name}]",
                "campaign",
                now_utc,
                "outbound",
                "sent",
                "template",
                template_name,
                meta_message_id,
            ),
        )
        cur.execute("RELEASE SAVEPOINT sp_log_crm_msg")
    except Exception as exc:
        logging.warning("Could not log campaign message to CRM_message for %s: %s", phone_number, exc)
        try:
            cur.execute("ROLLBACK TO SAVEPOINT sp_log_crm_msg")
        except Exception:
            pass


def _process_jaivik_batch(payload: dict) -> None:
    """Process a queued batch for Jaivik campaigns (CRM_jaivikcampaignhistory)."""
    campaign_run_id = payload.get("campaign_run_id")
    waba_phone_number_id = str(payload.get("waba_phone_number_id") or "").strip()
    template_name = payload.get("template_name")
    language_code = payload.get("language_code") or "en"
    batch_index = payload.get("batch_index", 1)
    total_batches = payload.get("total_batches", 1)
    batch_recipients = payload.get("recipients") or []

    if not waba_phone_number_id or not template_name or not batch_recipients:
        logging.error("Invalid Jaivik queue payload: %s", payload)
        return

    logging.info(
        "Processing Jaivik Campaign %s (batch %s/%s, size=%s)",
        campaign_run_id, batch_index, total_batches, len(batch_recipients),
    )

    conn = None
    cur = None
    session = requests.Session()
    try:
        conn = get_db_connection()
        cur = conn.cursor()

        # Strictly resolve Jaivik's own access_token from DB (organization_id=0 bypasses org check -> clientaccount)
        access_token = resolve_access_token(cur, 0, waba_phone_number_id)
        history_ids = [r["history_id"] for r in batch_recipients if "history_id" in r]

        if not access_token:
            err_msg = (
                f"Missing client access_token for Jaivik phone_number_id={waba_phone_number_id}. "
                "Global token is not allowed for clients."
            )
            logging.error(err_msg)
            cur.execute(
                'UPDATE "CRM_jaivikcampaignhistory" '
                "SET status = 'Failed', error_message = %s "
                "WHERE id = ANY(%s) AND status = 'Pending'",
                (err_msg, history_ids),
            )
            conn.commit()
            return

        # Idempotency: only fetch rows that are still 'Pending'
        cur.execute(
            'SELECT id, phone FROM "CRM_jaivikcampaignhistory" '
            "WHERE id = ANY(%s) AND status = 'Pending'",
            (history_ids,),
        )
        pending_map = {row[0]: row[1] for row in cur.fetchall()}

        if not pending_map:
            logging.info("Jaivik Campaign %s batch %s/%s: no pending rows left.", campaign_run_id, batch_index, total_batches)
            return

        sent_in_batch = 0
        failed_in_batch = 0

        for item in batch_recipients:
            hist_id = item.get("history_id")
            if hist_id not in pending_map:
                continue

            phone_number = pending_map[hist_id]
            components = item.get("components") or []

            success, msg_id, error_detail = send_meta_template(
                session=session,
                waba_phone_number_id=waba_phone_number_id,
                access_token=access_token,
                phone_number=phone_number,
                template_name=template_name,
                language_code=language_code,
                components=components,
                use_appsecret_proof=True,
            )

            if success:
                wamid_tag = f"wamid:{msg_id}" if msg_id else ""
                cur.execute(
                    'UPDATE "CRM_jaivikcampaignhistory" '
                    "SET status = 'Sent', error_message = %s, sent_at = %s "
                    "WHERE id = %s",
                    (wamid_tag, datetime.now(timezone.utc), hist_id),
                )
                log_outbound_crm_message(cur, waba_phone_number_id, phone_number, template_name, msg_id)
                sent_in_batch += 1
            else:
                cur.execute(
                    'UPDATE "CRM_jaivikcampaignhistory" '
                    "SET status = 'Failed', error_message = %s "
                    "WHERE id = %s",
                    (error_detail[:500], hist_id),
                )
                failed_in_batch += 1

            conn.commit()

            if META_SEND_DELAY_SECONDS > 0:
                time.sleep(META_SEND_DELAY_SECONDS)

        logging.info(
            "Jaivik Campaign %s batch %s/%s done. Sent=%s, Failed=%s",
            campaign_run_id, batch_index, total_batches, sent_in_batch, failed_in_batch,
        )

    except Exception as exc:
        logging.exception("Unhandled error in Jaivik Campaign %s batch %s/%s: %s", campaign_run_id, batch_index, total_batches, exc)
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        session.close()
        if cur:
            cur.close()
        if conn:
            conn.close()


@app.queue_trigger(
    arg_name="msg",
    queue_name="whatsapp-campaigns",
    connection="AZURE_STORAGE_CONNECTION_STRING",
)
def process_whatsapp_campaign(msg: func.QueueMessage) -> None:
    payload = decode_queue_payload(msg)

    if payload.get("campaign_type") == "jaivik":
        _process_jaivik_batch(payload)
        return

    campaign_id = payload.get("campaign_id")
    organization_id = payload.get("organization_id")
    waba_phone_number_id = str(payload.get("waba_phone_number_id") or "").strip()
    template_name = payload.get("template_name")
    language_code = payload.get("language_code")
    default_components = payload.get("default_components") or []
    batch_index = payload.get("batch_index", 1)
    total_batches = payload.get("total_batches", 1)
    batch_recipients = payload.get("recipients") or []

    if not campaign_id or not organization_id or not waba_phone_number_id or not batch_recipients:
        logging.error("Invalid queue payload (missing required fields): %s", payload)
        return

    logging.info(
        "Processing Campaign %s (org=%s, batch %s/%s, size=%s)",
        campaign_id, organization_id, batch_index, total_batches, len(batch_recipients),
    )

    conn = None
    cur = None
    session = requests.Session()
    try:
        conn = get_db_connection()
        cur = conn.cursor()

        # Stop immediately if the campaign was stopped/cancelled/paused
        if is_campaign_stopped(cur, campaign_id):
            logging.info(
                "Campaign %s is stopped/cancelled/paused — skipping batch %s/%s.",
                campaign_id, batch_index, total_batches,
            )
            return

        # Mark campaign as running if it is still queued or scheduled
        cur.execute(
            'UPDATE "CRM_campaign" SET status = %s, updated_at = %s '
            "WHERE id = %s AND status IN ('queued', 'scheduled')",
            ("running", datetime.now(timezone.utc), campaign_id),
        )
        conn.commit()

        # Resolve token strictly for this organization / phone_number_id
        access_token = resolve_access_token(cur, organization_id, waba_phone_number_id)
        recipient_ids = [r["id"] for r in batch_recipients if "id" in r]

        if not access_token:
            err_msg = (
                f"Missing client access_token for org={organization_id}, "
                f"phone_number_id={waba_phone_number_id}. Global token is not allowed for clients."
            )
            logging.error(err_msg)
            cur.execute(
                'UPDATE "CRM_campaignrecipient" '
                "SET status = 'failed', error_detail = %s "
                "WHERE campaign_id = %s AND id = ANY(%s) AND status = 'pending'",
                (err_msg, campaign_id, recipient_ids),
            )
            refresh_campaign_status(cur, campaign_id, error_sample=err_msg)
            conn.commit()
            return

        # Idempotency: only fetch recipients that are still 'pending'
        cur.execute(
            'SELECT id, phone_number FROM "CRM_campaignrecipient" '
            "WHERE campaign_id = %s AND id = ANY(%s) AND status = 'pending'",
            (campaign_id, recipient_ids),
        )
        pending_map = {row[0]: row[1] for row in cur.fetchall()}

        if not pending_map:
            logging.info("Campaign %s batch %s/%s: no pending recipients left.", campaign_id, batch_index, total_batches)
            refresh_campaign_status(cur, campaign_id)
            conn.commit()
            return

        first_error = None
        sent_in_batch = 0
        failed_in_batch = 0

        for idx, item in enumerate(batch_recipients):
            rec_id = item.get("id")
            if rec_id not in pending_map:
                continue  # Already processed on an earlier attempt

            # Check every 5 recipients so a mid-batch stop halts quickly
            if idx > 0 and idx % 5 == 0 and is_campaign_stopped(cur, campaign_id):
                logging.info(
                    "Campaign %s stopped mid-batch (%s/%s) after %s recipients.",
                    campaign_id, batch_index, total_batches, idx,
                )
                break

            phone_number = pending_map[rec_id]
            components = item.get("components") if "components" in item else default_components

            success, msg_id, error_detail = send_meta_template(
                session=session,
                waba_phone_number_id=waba_phone_number_id,
                access_token=access_token,
                phone_number=phone_number,
                template_name=template_name,
                language_code=language_code,
                components=components,
                use_appsecret_proof=True,
            )

            if success:
                cur.execute(
                    'UPDATE "CRM_campaignrecipient" '
                    "SET status = 'sent', meta_message_id = %s, sent_at = %s "
                    "WHERE id = %s",
                    (msg_id, datetime.now(timezone.utc), rec_id),
                )
                log_outbound_crm_message(cur, waba_phone_number_id, phone_number, template_name, msg_id)
                sent_in_batch += 1
            else:
                cur.execute(
                    'UPDATE "CRM_campaignrecipient" '
                    "SET status = 'failed', error_detail = %s "
                    "WHERE id = %s",
                    (error_detail, rec_id),
                )
                failed_in_batch += 1
                if not first_error:
                    first_error = f"{phone_number}: {error_detail}"

            # Commit per recipient so a mid-batch crash never causes duplicate sends on retry
            conn.commit()

            # Throttle between Meta API calls so all messages are not blasted in 1 second
            if META_SEND_DELAY_SECONDS > 0:
                time.sleep(META_SEND_DELAY_SECONDS)

        refresh_campaign_status(cur, campaign_id, error_sample=first_error)
        conn.commit()

        logging.info(
            "Campaign %s batch %s/%s done. Sent=%s, Failed=%s",
            campaign_id, batch_index, total_batches, sent_in_batch, failed_in_batch,
        )

    except Exception as exc:
        logging.exception("Unhandled error in Campaign %s batch %s/%s: %s", campaign_id, batch_index, total_batches, exc)
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise  # Let Azure Storage Queue retry (up to maxDequeueCount, then poison queue)
    finally:
        session.close()
        if cur:
            cur.close()
        if conn:
            conn.close()
