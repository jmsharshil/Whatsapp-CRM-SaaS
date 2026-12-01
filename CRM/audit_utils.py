import json
import logging
import re
import time

logger = logging.getLogger(__name__)
api_logger = logging.getLogger("crm.api")

SENSITIVE_KEYS = {
    "password",
    "new_password",
    "old_password",
    "confirm_password",
    "token",
    "access_token",
    "refresh",
    "refresh_token",
    "secret",
    "api_key",
    "authorization",
    "otp",
    "code",
}

SKIP_PATH_PREFIXES = (
    "/api/techprovider/audit-logs",
    "/static/",
    "/media/",
    "/admin/jsi18n/",
)

CLIENT_URL_RE = re.compile(r"/api/techprovider/clients/(\d+)/")


def _sanitize(obj, depth=0):
    if depth > 4:
        return "[truncated]"
    if isinstance(obj, dict):
        cleaned = {}
        for k, v in list(obj.items())[:50]:
            if str(k).lower() in SENSITIVE_KEYS:
                cleaned[k] = "***"
            else:
                cleaned[k] = _sanitize(v, depth + 1)
        return cleaned
    if isinstance(obj, list):
        return [_sanitize(item, depth + 1) for item in obj[:20]]
    if isinstance(obj, str) and len(obj) > 300:
        return obj[:300] + "..."
    return obj


def _get_client_ip(request) -> str | None:
    import ipaddress

    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    raw_ip = xff.split(",")[0].strip() if xff else (request.META.get("REMOTE_ADDR") or "").strip()
    if not raw_ip:
        return None
    # Azure App Service often appends :port to IPv4 (e.g. "103.240.12.34:54321")
    if raw_ip.startswith("[") and "]" in raw_ip:
        raw_ip = raw_ip[1:raw_ip.index("]")]
    elif raw_ip.count(":") == 1:
        raw_ip = raw_ip.split(":", 1)[0]
    try:
        ipaddress.ip_address(raw_ip)
        return raw_ip
    except ValueError:
        return None


def _parse_device(user_agent: str) -> str:
    """Parse a concise human-readable device string from User-Agent."""
    ua = (user_agent or "").strip()
    if not ua:
        return "Unknown"
    low = ua.lower()

    # API / automated clients
    if "postman" in low:
        return "Postman (API Client)"
    if "insomnia" in low:
        return "Insomnia (API Client)"
    if "curl" in low:
        return "cURL (API Client)"
    if "python-requests" in low or "httpx" in low or "python-urllib" in low:
        return "Python (API Client)"
    if "facebookexternalua" in low or "meta" in low:
        return "Meta Webhook"

    # OS
    if "iphone" in low or "ipad" in low or "ios" in low:
        os_name = "iPadOS" if "ipad" in low else "iOS"
    elif "android" in low:
        os_name = "Android"
    elif "windows" in low:
        os_name = "Windows"
    elif "mac os x" in low or "macintosh" in low:
        os_name = "macOS"
    elif "linux" in low:
        os_name = "Linux"
    else:
        os_name = "Unknown OS"

    # Device type
    if "ipad" in low or "tablet" in low:
        dev_type = "Tablet"
    elif "mobile" in low or "iphone" in low or ("android" in low and "mobile" in low):
        dev_type = "Mobile"
    else:
        dev_type = "Desktop"

    # Browser
    if "edg/" in low or "edge/" in low:
        browser = "Edge"
    elif "opr/" in low or "opera" in low:
        browser = "Opera"
    elif "chrome/" in low and "chromium" not in low:
        browser = "Chrome"
    elif "firefox/" in low:
        browser = "Firefox"
    elif "safari/" in low and "chrome/" not in low:
        browser = "Safari"
    else:
        browser = "Browser"

    return f"{browser} on {os_name} ({dev_type})"


def _classify_request(path: str, method: str) -> tuple[str, str]:
    p = path.lower()
    m = method.lower()
    if any(k in p for k in ("/login", "/register", "/logout", "/token", "/verify", "/password")):
        return "auth", f"auth.{m}"
    if "/techprovider/clients" in p or "/meta-registration" in p:
        return "client", f"client.{m}"
    if "/waba" in p or "/meta/" in p or "/sync-tech-provider" in p:
        return "waba", f"waba.{m}"
    if "/template" in p:
        return "template", f"template.{m}"
    if "/campaign" in p:
        return "campaign", f"campaign.{m}"
    if "/message" in p or "/send" in p or "/chat" in p or "/conversation" in p:
        return "message", f"message.{m}"
    if "/webhook" in p:
        return "webhook", f"webhook.{m}"
    return "api", f"api.{m}"


def _resolve_client_and_provider(request, body_dict: dict):
    from CRM.models import ClientAccount, ClientMember

    client = getattr(request, "client", None)
    user = getattr(request, "user", None)

    # 1. URL pattern /api/techprovider/clients/<pk>/
    if not client:
        match = CLIENT_URL_RE.search(request.path or "")
        if match:
            client = ClientAccount.objects.select_related("tech_provider").filter(pk=int(match.group(1))).first()

    # 2. Explicit client_id or phone_number_id in body/query
    if not client:
        client_id = body_dict.get("client_id") or request.GET.get("client_id")
        if client_id and str(client_id).isdigit():
            client = ClientAccount.objects.select_related("tech_provider").filter(pk=int(client_id)).first()

    if not client:
        phone_number_id = body_dict.get("phone_number_id") or request.GET.get("phone_number_id")
        if not phone_number_id and isinstance(body_dict.get("entry"), list):
            try:
                phone_number_id = (
                    body_dict["entry"][0]["changes"][0]["value"]["metadata"]["phone_number_id"]
                )
            except (KeyError, IndexError, TypeError):
                phone_number_id = None
        if not phone_number_id:
            auth_header = request.META.get("HTTP_AUTHORIZATION", "")
            if auth_header.startswith("Bearer "):
                candidate = auth_header.replace("Bearer ", "", 1).strip()
                if candidate.isdigit():
                    phone_number_id = candidate
        if phone_number_id:
            client = ClientAccount.objects.select_related("tech_provider").filter(phone_number_id=str(phone_number_id)).first()

    # 3. Authenticated user's ClientMember mapping
    if not client and user and getattr(user, "is_authenticated", False):
        member = ClientMember.objects.select_related("client__tech_provider").filter(user=user).first()
        if member:
            client = member.client

    tech_provider = getattr(client, "tech_provider", None) if client else None
    if not tech_provider and user and getattr(user, "is_authenticated", False):
        tech_provider = getattr(user, "organization", None)
    if not tech_provider:
        tech_provider = getattr(request, "organization", None)

    return client, tech_provider


def log_audit_event(
    *,
    action: str,
    category: str = "api",
    client=None,
    tech_provider=None,
    actor=None,
    actor_email: str = "",
    method: str = "",
    path: str = "",
    status_code: int | None = None,
    ip_address: str | None = None,
    device: str = "",
    user_agent: str = "",
    metadata: dict | None = None,
):
    """Explicit helper to record an AuditLog entry safely (never raises)."""
    try:
        from CRM.models import AuditLog

        if not tech_provider and client is not None:
            tech_provider = getattr(client, "tech_provider", None)
        if not actor_email and actor is not None and getattr(actor, "is_authenticated", False):
            actor_email = getattr(actor, "email", "") or ""

        resolved_device = (device or _parse_device(user_agent))[:120]

        AuditLog.objects.create(
            tech_provider=tech_provider,
            client=client,
            actor=actor if (actor is not None and getattr(actor, "is_authenticated", False)) else None,
            actor_email=actor_email[:255],
            action=action[:120],
            category=category[:50],
            method=method[:10],
            path=path[:500],
            status_code=status_code,
            ip_address=ip_address,
            device=resolved_device,
            user_agent=(user_agent or "")[:500],
            metadata=_sanitize(metadata or {}),
        )
    except Exception as exc:
        logger.error("AuditLog write failed (retrying minimal): %s", exc)
        try:
            from CRM.models import AuditLog
            AuditLog.objects.create(
                action=(action or "unknown")[:120],
                category=(category or "api")[:50],
                method=(method or "")[:10],
                path=(path or "")[:500],
                status_code=status_code,
                ip_address=None,
                device=(device or "Unknown")[:120],
                actor_email=(actor_email or "")[:255],
                metadata={"audit_fallback_error": str(exc)[:300]},
            )
        except Exception as exc2:
            logger.error("AuditLog minimal fallback also failed: %s", exc2)


class AuditLogMiddleware:
    """
    Automatically records mutating API requests (POST, PUT, PATCH, DELETE)
    with client & tech_provider attribution for Tech Provider audit visibility.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        start_time = time.monotonic()
        path = request.path or ""
        normalized_path = "/" + path.lstrip("/")
        method = (request.method or "").upper()
        is_api = normalized_path.startswith("/api/") or normalized_path.startswith("/webhook")
        should_log = (
            method in ("GET", "POST", "PUT", "PATCH", "DELETE")
            and is_api
            and not any(normalized_path.startswith(prefix) for prefix in SKIP_PATH_PREFIXES)
        )

        body_dict = {}
        if should_log:
            try:
                content_type = request.META.get("CONTENT_TYPE", "")
                if "application/json" in content_type and request.body:
                    parsed = json.loads(request.body.decode("utf-8", errors="ignore"))
                    if isinstance(parsed, dict):
                        body_dict = parsed
            except Exception:
                body_dict = {}

        unhandled_exc = None
        response = None
        try:
            response = self.get_response(request)
        except Exception as exc:
            unhandled_exc = exc
            raise
        finally:
            status_code = 500 if unhandled_exc is not None else (getattr(response, "status_code", 0) or 0)

            # Log ALL /api/ and /webhook requests (200, 400, 403, 404, 500, etc.) to file logger
            if is_api:
                try:
                    duration_ms = int((time.monotonic() - start_time) * 1000)
                    user = getattr(request, "user", None)
                    user_email = (
                        getattr(user, "email", "")
                        if (user and getattr(user, "is_authenticated", False))
                        else "anonymous"
                    )
                    ip = _get_client_ip(request) or "-"
                    device = _parse_device(request.META.get("HTTP_USER_AGENT", ""))
                    log_msg = (
                        f"[API] {method} {path} -> {status_code} ({duration_ms}ms) "
                        f"ip={ip} user={user_email} device={device}"
                    )
                    if status_code >= 500:
                        api_logger.error(log_msg)
                    elif status_code >= 400:
                        api_logger.warning(log_msg)
                    else:
                        api_logger.info(log_msg)
                except Exception as exc:
                    logger.error("API file log error: %s", exc)

            is_webhook_path = normalized_path.startswith("/webhook") or "/webhook" in normalized_path
            if should_log and (not is_webhook_path or status_code >= 400):
                try:
                    client, tech_provider = _resolve_client_and_provider(request, body_dict)
                    category, action = _classify_request(path, method)
                    user = getattr(request, "user", None)
                    actor_email = ""
                    if user and getattr(user, "is_authenticated", False):
                        actor_email = getattr(user, "email", "") or ""
                    elif isinstance(body_dict.get("email"), str):
                        actor_email = body_dict.get("email", "")

                    meta_data = {
                        "query": dict(request.GET.items()),
                        "payload": body_dict,
                    }
                    if unhandled_exc is not None:
                        meta_data["exception"] = str(unhandled_exc)[:500]

                    log_audit_event(
                        action=action,
                        category=category,
                        client=client,
                        tech_provider=tech_provider,
                        actor=user,
                        actor_email=actor_email,
                        method=method,
                        path=path,
                        status_code=status_code,
                        ip_address=_get_client_ip(request),
                        user_agent=request.META.get("HTTP_USER_AGENT", ""),
                        metadata=meta_data,
                    )
                except Exception as exc:
                    logger.error("AuditLogMiddleware error: %s", exc)

        return response
