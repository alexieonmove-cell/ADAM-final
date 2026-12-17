"""Shared security, secret-redaction, and static-file allowlist helpers for ADAM V7."""

from __future__ import annotations

from http.cookies import SimpleCookie
import hmac
import os
from pathlib import Path
import re
from typing import Any, Mapping, Optional, Tuple
from urllib.parse import urlparse

ALLOWED_STATIC_EXTENSIONS = frozenset(
    {
        ".html",
        ".css",
        ".js",
        ".json",
        ".png",
        ".jpg",
        ".jpeg",
        ".ico",
        ".webp",
    }
)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]+", re.IGNORECASE),
    re.compile(
        r"((?:OANDA_API_KEY|MT5_PASSWORD|ADAM_DASHBOARD_TOKEN|ADAM_DASHBOARD_SHARE_TOKEN|Authorization)\s*[=:]\s*)[^\s,;'\"]+",
        re.IGNORECASE,
    ),
)
_ENV_SECRET_KEYS = (
    "OANDA_API_KEY",
    "MT5_PASSWORD",
    "ADAM_DASHBOARD_TOKEN",
    "ADAM_DASHBOARD_SHARE_TOKEN",
)


def _read_dotenv_value(key: str) -> str:
    env_val = os.environ.get(key, "").strip()
    if env_val:
        return env_val
    for env_path in (Path(__file__).resolve().parent.parent / ".env",):
        try:
            if not env_path.exists():
                continue
            for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                ln = line.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                if k.strip() == key:
                    return v.strip().strip('"').strip("'")
        except OSError:
            continue
    return ""


def _read_dashboard_token() -> str:
    return _read_dotenv_value("ADAM_DASHBOARD_TOKEN")


def _read_share_token() -> str:
    return _read_dotenv_value("ADAM_DASHBOARD_SHARE_TOKEN")


_SECRET_CACHE_KEY: tuple[str, int, int] | None = None
_SECRET_CACHE_VALS: tuple[str, ...] = ()


def _known_secret_values() -> tuple[str, ...]:
    global _SECRET_CACHE_KEY, _SECRET_CACHE_VALS
    env_path = Path(__file__).resolve().parent.parent / ".env"
    try:
        st = env_path.stat()
        key = (
            "|".join(os.environ.get(k, "") for k in _ENV_SECRET_KEYS),
            st.st_mtime_ns,
            st.st_size,
        )
    except OSError:
        key = ("|".join(os.environ.get(k, "") for k in _ENV_SECRET_KEYS), 0, 0)
    if key == _SECRET_CACHE_KEY:
        return _SECRET_CACHE_VALS
    vals = tuple(v for v in (_read_dotenv_value(k) for k in _ENV_SECRET_KEYS) if len(v) >= 6)
    _SECRET_CACHE_KEY = key
    _SECRET_CACHE_VALS = vals
    return vals


def _redact_walk(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        out = value
        for pat in _SECRET_PATTERNS:
            out = pat.sub(r"\1[REDACTED]", out)
        for secret in secrets:
            if secret in out:
                out = out.replace(secret, "[REDACTED]")
        return out
    if isinstance(value, Mapping):
        return {k: _redact_walk(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_walk(v, secrets) for v in value]
    if isinstance(value, tuple):
        return tuple(_redact_walk(v, secrets) for v in value)
    return value


def redact_secrets(value: Any) -> Any:
    """Recursively mask credentials, bearer tokens, and secret env values."""
    return _redact_walk(value, _known_secret_values())


def _header_get(headers: Mapping[str, str], name: str) -> str:
    for k, v in headers.items():
        if k.lower() == name.lower():
            return str(v)
    return ""


def _extract_host_name(host_header: str) -> str:
    raw = host_header.strip()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        if end != -1:
            return raw[1:end].strip().lower()
    return raw.rsplit(":", 1)[0].strip().lower()


def allowed_cors_origin(headers: Mapping[str, str]) -> Optional[str]:
    """Allow CORS strictly for exact local loopback origins (never prefix matches)."""
    origin = _header_get(headers, "Origin").strip()
    if not origin:
        return None
    try:
        parsed = urlparse(origin)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"}:
        return None
    if parsed.username or parsed.password:
        return None
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment or not parsed.netloc:
        return None
    host = (parsed.hostname or "").lower()
    if host not in {"127.0.0.1", "localhost", "::1"}:
        return None
    return origin


def resolve_safe_static_file(root: Path, url_path: str) -> Optional[Path]:
    """Resolve static paths strictly inside ``root`` with an explicit safe-extension allowlist."""
    rel = url_path.split("?", 1)[0].lstrip("/")
    if not rel:
        for candidate in ("adam_standard_preview.html", "index.html"):
            p = root / candidate
            if p.is_file():
                return p
        return None
    if any(part.startswith(".") for part in Path(rel).parts):
        return None
    try:
        resolved_root = root.resolve()
        candidate = (resolved_root / rel).resolve()
    except OSError:
        return None
    if not candidate.is_relative_to(resolved_root) or not candidate.is_file():
        return None
    if candidate.suffix.lower() not in ALLOWED_STATIC_EXTENSIONS:
        return None
    return candidate


def _extract_supplied_token(headers: Mapping[str, str], query_token: Optional[str]) -> str:
    auth_hdr = _header_get(headers, "Authorization").strip()
    custom_hdr = _header_get(headers, "X-ADAM-Token").strip()
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    if custom_hdr:
        return custom_hdr
    if query_token:
        return str(query_token).strip()
    raw_cookie = _header_get(headers, "Cookie")
    if raw_cookie:
        jar = SimpleCookie()
        try:
            jar.load(raw_cookie)
            if "adam_dash_auth" in jar:
                return str(jar["adam_dash_auth"].value)
        except Exception:
            return ""
    return ""


def authorize_request_with_role(
    headers: Mapping[str, str],
    query_token: Optional[str],
    remote_addr: Optional[str],
) -> Tuple[bool, int, str, Optional[str], str]:
    """Fail-closed auth check returning ``(ok, http_status, msg, set_cookie_token, role)``."""
    admin_token = _read_dashboard_token()
    share_token = _read_share_token()
    has_proxy_hdr = any(
        _header_get(headers, h).strip()
        for h in ("CF-Connecting-IP", "X-Forwarded-For", "Forwarded", "True-Client-IP")
    )
    host_name = _extract_host_name(_header_get(headers, "Host"))
    is_loopback_peer = (remote_addr or "") in {"127.0.0.1", "::1"}
    is_loopback_host = (not host_name) or (host_name in {"127.0.0.1", "localhost", "::1"})
    is_remote = bool(has_proxy_hdr or not is_loopback_peer or not is_loopback_host)

    supplied = _extract_supplied_token(headers, query_token)

    if not is_remote and not admin_token:
        # Respect explicit read-only share token if intentionally passed locally; otherwise local owner is admin.
        if share_token and supplied and hmac.compare_digest(supplied, share_token):
            set_cookie = share_token if query_token else None
            return True, 200, "", set_cookie, "readonly"
        return True, 200, "", None, "admin"

    if is_remote and not admin_token and not share_token:
        return (
            False,
            403,
            "Remote tunnel access disabled: set ADAM_DASHBOARD_TOKEN or ADAM_DASHBOARD_SHARE_TOKEN in .env",
            None,
            "none",
        )

    if admin_token and supplied and hmac.compare_digest(supplied, admin_token):
        set_cookie = admin_token if query_token else None
        return True, 200, "", set_cookie, "admin"

    if share_token and supplied and hmac.compare_digest(supplied, share_token):
        set_cookie = share_token if query_token else None
        return True, 200, "", set_cookie, "readonly"

    return False, 401, "Unauthorized: valid ADAM_DASHBOARD_TOKEN required", None, "none"


def is_authorized_request(
    headers: Mapping[str, str],
    query_token: Optional[str],
    remote_addr: Optional[str],
) -> Tuple[bool, int, str, Optional[str]]:
    """Fail-closed auth check for remote/proxied requests, DNS rebinding, or configured tokens."""
    ok, code, msg, set_cookie, _role = authorize_request_with_role(headers, query_token, remote_addr)
    return ok, code, msg, set_cookie
