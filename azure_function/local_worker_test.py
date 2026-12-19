"""
Lightweight local runner for testing azure_function/function_app.py using your
existing Django venv — no Azure Functions Core Tools (`func` CLI) required.

- If AZURE_POSTGRESQL_CONNECTIONSTRING is set in .env -> runs function_app.py directly against PostgreSQL.
- If AZURE_POSTGRESQL_CONNECTIONSTRING is NOT set -> automatically uses local db.sqlite3
  while calling the exact same send_meta_template() from function_app.py.

Usage (from azure_function/ folder):
    python local_worker_test.py
"""

import logging
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv
from azure.storage.queue import QueueClient

# 1. Load root .env automatically
ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

if not os.environ.get("AzureWebJobsStorage"):
    os.environ["AzureWebJobsStorage"] = (
        os.environ.get("AZURE_STORAGE_CONNECTION_STRING")
        or os.environ.get("DEPLOYMENT_STORAGE_CONNECTION_STRING")
        or ""
    )

sys.path.insert(0, str(Path(__file__).resolve().parent))
from function_app import (  # noqa: E402
    META_SEND_DELAY_SECONDS,
    STOPPED_CAMPAIGN_STATUSES,
    decode_queue_payload,
    process_whatsapp_campaign,
    send_meta_template,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logging.getLogger("azure.core.pipeline.policies.http_logging_policy").setLevel(logging.WARNING)


class _LocalQueueMessage:
    def __init__(self, content: str):
        self._body = content.encode("utf-8")

    def get_body(self) -> bytes:
        return self._body


def _resolve_sqlite_token(cur, organization_id: int, waba_phone_number_id: str) -> str | None:
    tech_provider_phone_id = (os.environ.get("WHATSAPP_PHONE_NUMBER_ID") or "").strip()
    if tech_provider_phone_id and waba_phone_number_id == tech_provider_phone_id:
        return (os.environ.get("WHATSAPP_TOKEN") or "").strip() or None

    cur.execute(
        'SELECT access_token FROM "CRM_wabaaccount" WHERE organization_id = ? AND phone_number_id = ? LIMIT 1',
        (organization_id, waba_phone_number_id),
    )
    row = cur.fetchone()
    if row and row[0] and str(row[0]).strip():
        return str(row[0]).strip()

    cur.execute(
        'SELECT access_token FROM "CRM_clientaccount" WHERE phone_number_id = ? LIMIT 1',
        (waba_phone_number_id,),
    )
    row = cur.fetchone()
    if row and row[0] and str(row[0]).strip():
        return str(row[0]).strip()

    return None


def _process_locally_with_sqlite(msg: _LocalQueueMessage) -> None:
    payload = decode_queue_payload(msg)
    db_path = ROOT_DIR / "db.sqlite3"
    conn = sqlite3.connect(str(db_path))
    cur = conn.cursor()
    session = requests.Session()
    try:
        # Handle Jaivik campaigns in local SQLite mode
        if payload.get("campaign_type") == "jaivik":
            run_id = payload.get("campaign_run_id")
            waba_phone_number_id = str(payload.get("waba_phone_number_id") or "").strip()
            template_name = payload.get("template_name")
            language_code = payload.get("language_code") or "en"
            batch_index = payload.get("batch_index", 1)
            total_batches = payload.get("total_batches", 1)
            batch_recipients = payload.get("recipients") or []

            logging.info(
                "[SQLite Local] Processing Jaivik Campaign %s (batch %s/%s, size=%s)",
                run_id, batch_index, total_batches, len(batch_recipients),
            )
            access_token = _resolve_sqlite_token(cur, 0, waba_phone_number_id)
            if not access_token:
                logging.error("[SQLite Local] Missing Jaivik access_token for phone_id=%s", waba_phone_number_id)
                return

            sent_in_batch = 0
            failed_in_batch = 0
            for item in batch_recipients:
                hist_id = item.get("history_id")
                cur.execute(
                    'SELECT phone FROM "CRM_jaivikcampaignhistory" WHERE id = ? AND status = \'Pending\'',
                    (hist_id,),
                )
                row = cur.fetchone()
                if not row:
                    continue
                phone_number = row[0]
                components = item.get("components") or []
                success, msg_id, error_detail = send_meta_template(
                    session=session,
                    waba_phone_number_id=waba_phone_number_id,
                    access_token=access_token,
                    phone_number=phone_number,
                    template_name=template_name,
                    language_code=language_code,
                    components=components,
                    use_appsecret_proof=False,
                )
                if success:
                    wamid_tag = f"wamid:{msg_id}" if msg_id else ""
                    cur.execute(
                        'UPDATE "CRM_jaivikcampaignhistory" SET status = \'Sent\', error_message = ?, sent_at = ? WHERE id = ?',
                        (wamid_tag, datetime.now(timezone.utc).isoformat(), hist_id),
                    )
                    sent_in_batch += 1
                else:
                    cur.execute(
                        'UPDATE "CRM_jaivikcampaignhistory" SET status = \'Failed\', error_message = ? WHERE id = ?',
                        (error_detail[:500], hist_id),
                    )
                    failed_in_batch += 1
                conn.commit()
                if META_SEND_DELAY_SECONDS > 0:
                    time.sleep(META_SEND_DELAY_SECONDS)

            logging.info(
                "[SQLite Local] Jaivik Campaign %s batch %s/%s done. Sent=%s, Failed=%s",
                run_id, batch_index, total_batches, sent_in_batch, failed_in_batch,
            )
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

        logging.info(
            "[SQLite Local] Processing Campaign %s (org=%s, batch %s/%s, size=%s)",
            campaign_id, organization_id, batch_index, total_batches, len(batch_recipients),
        )

        cur.execute('SELECT status FROM "CRM_campaign" WHERE id = ?', (campaign_id,))
        row = cur.fetchone()
        if not row or str(row[0] or "").lower() in STOPPED_CAMPAIGN_STATUSES:
            logging.info("[SQLite Local] Campaign %s stopped/missing — skipping.", campaign_id)
            return

        cur.execute(
            'UPDATE "CRM_campaign" SET status = ?, updated_at = ? WHERE id = ? AND status IN (\'queued\', \'scheduled\')',
            ("running", datetime.now(timezone.utc).isoformat(), campaign_id),
        )
        conn.commit()

        access_token = _resolve_sqlite_token(cur, organization_id, waba_phone_number_id)
        if not access_token:
            logging.error("[SQLite Local] Missing client access_token for org=%s, phone_id=%s", organization_id, waba_phone_number_id)
            return

        sent_in_batch = 0
        failed_in_batch = 0
        for item in batch_recipients:
            rec_id = item.get("id")
            cur.execute(
                'SELECT phone_number FROM "CRM_campaignrecipient" WHERE id = ? AND campaign_id = ? AND status = \'pending\'',
                (rec_id, campaign_id),
            )
            rec_row = cur.fetchone()
            if not rec_row:
                continue

            phone_number = rec_row[0]
            components = item.get("components") if "components" in item else default_components
            success, msg_id, error_detail = send_meta_template(
                session=session,
                waba_phone_number_id=waba_phone_number_id,
                access_token=access_token,
                phone_number=phone_number,
                template_name=template_name,
                language_code=language_code,
                components=components,
            )

            if success:
                cur.execute(
                    'UPDATE "CRM_campaignrecipient" SET status = \'sent\', meta_message_id = ?, sent_at = ? WHERE id = ?',
                    (msg_id, datetime.now(timezone.utc).isoformat(), rec_id),
                )
                sent_in_batch += 1
            else:
                cur.execute(
                    'UPDATE "CRM_campaignrecipient" SET status = \'failed\', error_detail = ? WHERE id = ?',
                    (error_detail, rec_id),
                )
                failed_in_batch += 1
            conn.commit()

            if META_SEND_DELAY_SECONDS > 0:
                time.sleep(META_SEND_DELAY_SECONDS)

        cur.execute(
            'SELECT '
            "SUM(CASE WHEN status IN ('sent','delivered','read') THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) "
            'FROM "CRM_campaignrecipient" WHERE campaign_id = ?',
            (campaign_id,),
        )
        sent_cnt, failed_cnt, pending_cnt = [x or 0 for x in cur.fetchone()]
        new_status = ("failed" if sent_cnt == 0 and failed_cnt > 0 else "completed") if pending_cnt == 0 else "running"
        cur.execute(
            'UPDATE "CRM_campaign" SET sent_count = ?, failed_count = ?, status = ?, updated_at = ? WHERE id = ?',
            (sent_cnt, failed_cnt, new_status, datetime.now(timezone.utc).isoformat(), campaign_id),
        )
        conn.commit()
        logging.info("[SQLite Local] Campaign %s batch %s/%s done. Sent=%s, Failed=%s", campaign_id, batch_index, total_batches, sent_in_batch, failed_in_batch)
    finally:
        session.close()
        cur.close()
        conn.close()


def main():
    conn_str = (os.environ.get("AzureWebJobsStorage") or "").strip()
    queue_name = (os.environ.get("AZURE_QUEUE_NAME") or "whatsapp-campaigns").strip()
    use_postgres = bool((os.environ.get("AZURE_POSTGRESQL_CONNECTIONSTRING") or "").strip())

    if not conn_str:
        print("ERROR: AZURE_STORAGE_CONNECTION_STRING is not set in .env")
        sys.exit(1)

    queue_client = QueueClient.from_connection_string(conn_str, queue_name)
    mode = "PostgreSQL (function_app.py)" if use_postgres else "Local db.sqlite3"
    logging.info("Local Azure Queue worker listening on '%s' [%s]... (Press Ctrl+C to stop)", queue_name, mode)

    try:
        while True:
            messages = list(queue_client.receive_messages(messages_per_page=4, visibility_timeout=300))
            if not messages:
                time.sleep(2)
                continue

            for m in messages:
                try:
                    wrapped = _LocalQueueMessage(m.content)
                    if use_postgres:
                        process_whatsapp_campaign(wrapped)
                    else:
                        _process_locally_with_sqlite(wrapped)
                    queue_client.delete_message(m)
                except Exception as exc:
                    logging.error("Message %s failed (will retry after visibility timeout): %s", m.id, exc)
    except KeyboardInterrupt:
        logging.info("Local worker stopped.")


if __name__ == "__main__":
    main()
