import hashlib
import hmac
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

logger = logging.getLogger(__name__)

_INSTALLED = False
_META_DEBUG_LOGGER = None


def _get_meta_debug_logger():
    """Lazily configure a rotating file logger for all Meta Graph API calls (meta_debug.log)."""
    global _META_DEBUG_LOGGER
    if _META_DEBUG_LOGGER is not None:
        return _META_DEBUG_LOGGER
    try:
        from django.conf import settings
        log_path = os.path.join(settings.BASE_DIR, "meta_debug.log")
    except Exception:
        log_path = os.path.join(os.getcwd(), "meta_debug.log")

    dbg = logging.getLogger("crm.meta_debug")
    dbg.setLevel(logging.INFO)
    dbg.propagate = False
    if not dbg.handlers:
        handler = RotatingFileHandler(
            log_path,
            maxBytes=10 * 1024 * 1024,  # 10 MB
            backupCount=3,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        dbg.addHandler(handler)
    _META_DEBUG_LOGGER = dbg
    return dbg


def _redact_meta_url(url: str) -> str:
    """Remove access_token and appsecret_proof from URL before writing to log."""
    try:
        parts = urlsplit(str(url))
        clean_q = [
            (k, "***" if k in ("access_token", "appsecret_proof") else v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
        ]
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(clean_q), parts.fragment))
    except Exception:
        return str(url)


def _log_meta_call(method: str, url: str, payload, status_code: int, response_text: str) -> None:
    try:
        dbg = _get_meta_debug_logger()
        clean_url = _redact_meta_url(url)
        if payload is not None:
            try:
                payload_str = json.dumps(payload, ensure_ascii=False)
            except Exception:
                payload_str = str(payload)[:1000]
        else:
            payload_str = ""
        resp_str = (response_text or "")[:1500]
        dbg.info(
            "[%s] %s\nPAYLOAD: %s\nRESPONSE [%s]: %s\n",
            str(method).upper(),
            clean_url,
            payload_str,
            status_code,
            resp_str,
        )

        # Also record outgoing Meta errors / blocked calls in AuditLog DB table
        is_error = (isinstance(status_code, int) and status_code >= 400) or not isinstance(status_code, int)
        if is_error:
            try:
                import re
                from CRM.audit_utils import log_audit_event
                from CRM.models import ClientAccount

                client = None
                pid_match = re.search(r"/v\d+\.\d+/(\d{10,20})/", clean_url)
                if pid_match:
                    client = ClientAccount.objects.select_related("tech_provider").filter(
                        phone_number_id=pid_match.group(1)
                    ).first()

                log_audit_event(
                    action="meta.blocked" if status_code == "BLOCKED/ERROR" else "meta.error",
                    category="webhook",
                    client=client,
                    method=str(method).upper(),
                    path=clean_url,
                    status_code=status_code if isinstance(status_code, int) else 0,
                    device="Meta Graph API (Outgoing)",
                    metadata={
                        "error": resp_str[:500],
                        "payload": payload if isinstance(payload, dict) else payload_str[:500],
                    },
                )
            except Exception:
                pass
    except Exception:
        pass


def get_meta_app_secret() -> str:
    try:
        from django.conf import settings
        secret = getattr(settings, "META_APP_SECRET", "")
        if secret:
            return str(secret).strip()
    except Exception:
        pass
    return os.environ.get("META_APP_SECRET", "").strip()


def compute_appsecret_proof(access_token: str, app_secret: str | None = None) -> str:
    """Compute Meta Graph API appsecret_proof = HMAC-SHA256(access_token, app_secret)."""
    secret = (app_secret if app_secret is not None else get_meta_app_secret()).strip()
    token = (access_token or "").strip()
    if not secret or not token:
        return ""
    return hmac.new(
        secret.encode("utf-8"),
        token.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _extract_token(headers, params, query_pairs) -> str:
    # 1. Authorization: Bearer <token>
    if headers:
        for k, v in headers.items():
            if str(k).lower() == "authorization" and isinstance(v, str):
                if v.lower().startswith("bearer "):
                    return v[7:].strip()

    # 2. params dict
    if isinstance(params, dict) and params.get("access_token"):
        return str(params["access_token"]).strip()

    # 3. URL query string
    for k, v in query_pairs:
        if k == "access_token" and v:
            return str(v).strip()

    return ""


def attach_appsecret_proof(url: str, headers=None, params=None) -> str:
    """
    If `url` targets graph.facebook.com and META_APP_SECRET is configured,
    append `appsecret_proof` to the URL query string (unless already present).
    """
    try:
        if not url or "graph.facebook.com" not in str(url):
            return url

        parts = urlsplit(str(url))
        if (parts.hostname or "").lower() != "graph.facebook.com":
            return url

        query_pairs = parse_qsl(parts.query, keep_blank_values=True)
        existing_keys = {k for k, _ in query_pairs}
        if "appsecret_proof" in existing_keys:
            return url
        if isinstance(params, dict) and "appsecret_proof" in params:
            return url

        token = _extract_token(headers, params, query_pairs)
        if not token:
            return url

        secret = get_meta_app_secret()
        if not secret:
            raise RuntimeError("META_APP_SECRET is not configured — blocking Meta Graph API call")

        proof = compute_appsecret_proof(token, secret)
        query_pairs.append(("appsecret_proof", proof))
        new_query = urlencode(query_pairs)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))
    except RuntimeError:
        raise
    except Exception as exc:
        logger.debug("attach_appsecret_proof skipped: %s", exc)
        return url


def install_meta_appsecret_proof_hook() -> None:
    """
    Idempotently hook `requests.Session.request` and `httpx.Client.request`
    so ALL outgoing Meta Graph API calls automatically include `appsecret_proof`.
    """
    global _INSTALLED
    if _INSTALLED:
        return
    _INSTALLED = True

    try:
        import requests

        orig_session_request = requests.Session.request

        def _patched_session_request(self, method, url, *args, **kwargs):
            headers = kwargs.get("headers") or getattr(self, "headers", None)
            params = kwargs.get("params")
            is_meta = "graph.facebook.com" in str(url)
            payload = kwargs.get("json") if "json" in kwargs else kwargs.get("data")
            try:
                if is_meta and isinstance(params, dict) and "appsecret_proof" not in params:
                    token = _extract_token(headers, params, parse_qsl(urlsplit(str(url)).query, keep_blank_values=True))
                    if token:
                        secret = get_meta_app_secret()
                        if not secret:
                            raise RuntimeError("META_APP_SECRET is not configured — blocking Meta Graph API call")
                        new_params = dict(params)
                        new_params["appsecret_proof"] = compute_appsecret_proof(token, secret)
                        kwargs["params"] = new_params
                else:
                    url = attach_appsecret_proof(url, headers=headers, params=params)
                response = orig_session_request(self, method, url, *args, **kwargs)
            except Exception as exc:
                if is_meta:
                    _log_meta_call(method, url, payload, "BLOCKED/ERROR", str(exc))
                raise
            if is_meta:
                _log_meta_call(
                    method,
                    url,
                    payload,
                    getattr(response, "status_code", 0),
                    getattr(response, "text", ""),
                )
            return response

        requests.Session.request = _patched_session_request
        logger.info("[MetaSecurity] Installed appsecret_proof hook for requests")
    except Exception as exc:
        logger.warning("[MetaSecurity] Failed to hook requests: %s", exc)

    try:
        import httpx

        orig_httpx_request = httpx.Client.request

        def _patched_httpx_request(self, method, url, *args, **kwargs):
            headers = kwargs.get("headers") or getattr(self, "headers", None)
            params = kwargs.get("params")
            is_meta = "graph.facebook.com" in str(url)
            payload = kwargs.get("json") if "json" in kwargs else kwargs.get("data")
            try:
                if is_meta and isinstance(params, dict) and "appsecret_proof" not in params:
                    token = _extract_token(headers, params, parse_qsl(urlsplit(str(url)).query, keep_blank_values=True))
                    if token:
                        secret = get_meta_app_secret()
                        if not secret:
                            raise RuntimeError("META_APP_SECRET is not configured — blocking Meta Graph API call")
                        new_params = dict(params)
                        new_params["appsecret_proof"] = compute_appsecret_proof(token, secret)
                        kwargs["params"] = new_params
                else:
                    url = attach_appsecret_proof(str(url), headers=headers, params=params)
                response = orig_httpx_request(self, method, url, *args, **kwargs)
            except Exception as exc:
                if is_meta:
                    _log_meta_call(method, url, payload, "BLOCKED/ERROR", str(exc))
                raise
            if is_meta:
                _log_meta_call(
                    method,
                    url,
                    payload,
                    getattr(response, "status_code", 0),
                    getattr(response, "text", ""),
                )
            return response

        httpx.Client.request = _patched_httpx_request
        logger.info("[MetaSecurity] Installed appsecret_proof hook for httpx")
    except ImportError:
        pass
    except Exception as exc:
        logger.warning("[MetaSecurity] Failed to hook httpx: %s", exc)
