from typing import Any

import httpx

from app.integrations.base import PublishOutcome


def parse_meta_graph_error(resp: httpx.Response) -> tuple[int | None, int | None, str, str]:
    """Parse Meta Graph API error payload into (graph_code, subcode, mapped_code, message)."""
    graph_code: int | None = None
    subcode: int | None = None
    raw_message = ""
    try:
        data = resp.json()
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            raw_code = err.get("code")
            graph_code = int(raw_code) if raw_code is not None else None
            raw_sub = err.get("error_subcode")
            subcode = int(raw_sub) if raw_sub is not None else None
            raw_message = str(err.get("error_user_msg") or err.get("message") or "")
    except ValueError:
        pass

    if not raw_message:
        raw_message = (resp.text or f"Meta Graph API error ({resp.status_code})")[:300]

    mapped_code = "META_API_ERROR"
    if graph_code == 190:
        mapped_code = "META_TOKEN_EXPIRED"
    elif graph_code in (10, 200) or (graph_code is not None and 200 <= graph_code < 300):
        mapped_code = "META_PERMISSION_DENIED"
    elif resp.status_code == 429 or graph_code in (4, 17, 32, 613, 80000, 80001, 80002):
        mapped_code = "META_RATE_LIMITED"
    elif graph_code == 131047:
        mapped_code = "WHATSAPP_WINDOW_EXPIRED"
    elif graph_code == 131026:
        mapped_code = "WHATSAPP_RECIPIENT_UNDELIVERABLE"
    elif graph_code in (132000, 132001, 132012):
        mapped_code = "WHATSAPP_TEMPLATE_INVALID"
    elif graph_code == 131030:
        mapped_code = "WHATSAPP_RECIPIENT_NOT_ALLOWLISTED"
    elif resp.status_code >= 500:
        mapped_code = "META_SERVER_ERROR"

    return graph_code, subcode, mapped_code, raw_message[:300]


def build_meta_failure_outcome(
    *,
    resp: httpx.Response,
    platform_prefix: str,
    retry_after_seconds: int | None = None,
) -> PublishOutcome:
    """Convert a Meta Graph API HTTP >=400 response into a structured PublishOutcome."""
    graph_code, subcode, mapped_code, message = parse_meta_graph_error(resp)
    retryable = mapped_code in ("META_RATE_LIMITED", "META_SERVER_ERROR") or resp.status_code == 429 or resp.status_code >= 500
    final_code = (
        mapped_code
        if mapped_code.startswith(("WHATSAPP_", "META_TOKEN_", "META_PERMISSION_", "META_RATE_"))
        else f"{platform_prefix}_{mapped_code}"
    )
    if graph_code is None:
        msg = message
    elif subcode is not None:
        msg = f"[Meta {graph_code}/{subcode}] {message}"
    else:
        msg = f"[Meta {graph_code}] {message}"
    return PublishOutcome(
        success=False,
        http_status=resp.status_code,
        retryable=retryable,
        retry_after_seconds=retry_after_seconds if retryable else None,
        error_code=final_code,
        error_message=msg[:300],
        provider_request_id=resp.headers.get("x-fb-trace-id"),
    )


def classify_meta_post_status_response(
    *,
    client: httpx.Client,
    resp: httpx.Response,
    verify_url: str,
    access_token: str,
    platform_label: str,
) -> dict[str, Any]:
    """Distinguish confirmed Meta post deletion from token expiry, missing permissions, or rate/server failures."""
    if resp.status_code == 200:
        data = resp.json() if resp.content else {}
        return {
            "supported": True,
            "exists": True,
            "state": "published",
            "permalink": data.get("permalink") or data.get("permalink_url"),
            "permalink_url": data.get("permalink_url") or data.get("permalink"),
            "http_status": 200,
        }

    graph_code, subcode, mapped_code, err_msg = parse_meta_graph_error(resp)
    if graph_code == 190 or resp.status_code == 401:
        return {
            "supported": True,
            "exists": None,
            "state": "account_disconnected",
            "http_status": resp.status_code,
            "error_code": "META_TOKEN_EXPIRED",
            "reason": f"{platform_label} access token expired or revoked. Reconnect account.",
        }
    if mapped_code == "META_RATE_LIMITED" or resp.status_code == 429 or resp.status_code >= 500:
        return {
            "supported": True,
            "exists": None,
            "state": "synchronization_failed",
            "http_status": resp.status_code,
            "error_code": mapped_code,
            "reason": f"Temporary {platform_label} API error ({resp.status_code}): {err_msg}",
        }
    if graph_code in (10, 200) or (graph_code is not None and 200 <= graph_code < 300):
        return {
            "supported": True,
            "exists": None,
            "state": "permission_required",
            "http_status": resp.status_code,
            "error_code": "META_PERMISSION_DENIED",
            "reason": f"{platform_label} read permission missing: {err_msg}",
        }
    if resp.status_code == 404 or graph_code == 24 or (graph_code == 100 and subcode == 33):
        # Meta returns 100/33 for BOTH deleted objects and tokens missing read permissions.
        # Probe the Page/IG user node to verify token health before concluding external deletion.
        try:
            acct_probe = client.get(
                verify_url,
                params={"fields": "id", "access_token": access_token},
            )
            if acct_probe.status_code == 200:
                return {
                    "supported": True,
                    "exists": False,
                    "state": "deleted_externally",
                    "http_status": resp.status_code,
                    "error_code": "PUBLICATION_DELETED_EXTERNALLY",
                    "reason": f"Publication no longer exists on {platform_label}.",
                }
            p_code, _, p_mapped, p_msg = parse_meta_graph_error(acct_probe)
            if p_code == 190 or acct_probe.status_code == 401:
                return {
                    "supported": True,
                    "exists": None,
                    "state": "account_disconnected",
                    "http_status": acct_probe.status_code,
                    "error_code": "META_TOKEN_EXPIRED",
                    "reason": f"{platform_label} access token expired or revoked.",
                }
            if p_code in (10, 200) or acct_probe.status_code == 403:
                return {
                    "supported": True,
                    "exists": None,
                    "state": "permission_required",
                    "http_status": acct_probe.status_code,
                    "error_code": p_mapped,
                    "reason": f"{platform_label} permissions missing to verify publication: {p_msg}",
                }
        except Exception as exc:
            return {
                "supported": True,
                "exists": None,
                "state": "synchronization_failed",
                "http_status": resp.status_code,
                "error_code": "NETWORK_ERROR",
                "reason": f"Temporary network failure checking {platform_label}: {exc}",
            }
        return {
            "supported": True,
            "exists": None,
            "state": "publication_inaccessible",
            "http_status": resp.status_code,
            "error_code": mapped_code,
            "reason": f"{platform_label} publication inaccessible: {err_msg}",
        }

    return {
        "supported": True,
        "exists": None,
        "state": "publication_inaccessible",
        "http_status": resp.status_code,
        "error_code": mapped_code,
        "reason": err_msg,
    }


def build_public_media_url_failure(platform_name: str) -> PublishOutcome:
    return PublishOutcome(
        success=False,
        retryable=False,
        error_code="MEDIA_URL_NOT_PUBLIC",
        error_message=(
            f"{platform_name} requires a publicly reachable HTTPS media URL; "
            "localhost or private network URLs cannot be fetched by external servers."
        ),
    )
