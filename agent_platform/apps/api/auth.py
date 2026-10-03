"""Explicit loopback development identity, real GitHub OAuth/session authentication, and
Tailscale Serve identity for shared mode."""
import base64
from dataclasses import dataclass
from email.header import decode_header
import hashlib
import ipaddress
import re
import secrets
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from agent_platform.apps.settings import Settings, canonical_tailscale_login, tailscale_actor_id

SESSION_COOKIE = "__Host-ailab_session"
FLOW_COOKIE = "__Host-ailab_oauth"
TAILSCALE_LOGIN_HEADER = "tailscale-user-login"
TAILSCALE_FUNNEL_HEADER = "tailscale-funnel-request"
_ENCODED_WORD = re.compile(r"^=\?[^?]+\?[QqBb]\?[^?]*\?=$")


@dataclass(frozen=True)
class Actor:
    id: str
    csrf_token: str | None = None


def _loopback_client(request: Request) -> bool:
    try:
        return request.client is not None and ipaddress.ip_address(request.client.host).is_loopback
    except ValueError:
        return False


def _raw_headers(request: Request, name: str) -> list[bytes]:
    """Raw header values, so duplicate identity headers stay visible."""
    return [value for key, value in request.scope.get("headers", ())
            if key.decode("latin-1").lower() == name]


def _identity_text(value: bytes) -> str:
    """Bounded identity text; controls are rejected on the raw value before any trimming."""
    raw = value.decode("latin-1")
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in raw):
        raise HTTPException(400, "Malformed Tailscale identity header")
    text = raw.strip()
    if not text or len(raw) > 320 or len(text) > 320 or "," in text:
        raise HTTPException(400, "Malformed Tailscale identity header")
    return text


def _decode_identity(value: str) -> str:
    """Map the installed Serve RFC 2047 representation onto the same plain login."""
    if not value.startswith("=?"):
        return value
    # Anything that opens an encoded word must be a complete one.
    if not _ENCODED_WORD.match(value):
        raise HTTPException(400, "Malformed Tailscale identity header")
    parts = decode_header(value)
    if len(parts) != 1:
        raise HTTPException(400, "Malformed Tailscale identity header")
    data, charset = parts[0]
    if not isinstance(data, bytes):
        decoded = data
    else:
        try:
            decoded = data.decode(charset or "utf-8", errors="strict")
        except (LookupError, UnicodeDecodeError):
            raise HTTPException(400, "Malformed Tailscale identity header") from None
    # A Q-encoded value may smuggle CR/LF/TAB that was absent from the raw header.
    if len(decoded) > 320 or any(ord(c) < 0x20 or ord(c) == 0x7f for c in decoded):
        raise HTTPException(400, "Malformed Tailscale identity header")
    return decoded


def _tailscale_login(request: Request, settings: Settings) -> str:
    """Verified Serve login or a fail-closed rejection; never falls back to the local owner."""
    if _raw_headers(request, TAILSCALE_FUNNEL_HEADER):
        raise HTTPException(403, "Tailscale Funnel requests are not accepted")
    raw = _raw_headers(request, TAILSCALE_LOGIN_HEADER)
    if not raw:
        # Absent for tagged nodes, Funnel, and senders outside the tailnet.
        raise HTTPException(401, "Open this application through its Tailscale HTTPS URL to sign in")
    if len(raw) != 1:
        raise HTTPException(400, "Exactly one Tailscale identity header is required")
    login = _decode_identity(_identity_text(raw[0]))
    try:
        login = canonical_tailscale_login(login)
    except ValueError:
        raise HTTPException(400, "Malformed Tailscale identity header") from None
    if login not in settings.tailscale_allowed_logins:
        raise HTTPException(403, "Tailscale account is not on this coordinator allowlist")
    return login


def _host_header_audience(value: str) -> tuple[str, int]:
    """(hostname, effective port) for a Host header; 443 when the port is implicit.

    Serve forwards the client's raw Host, so this parses strictly: an authority that is not
    exactly ``dns-name`` or ``dns-name:port`` is rejected outright, and the port must be a
    decimal 1..65535. An empty, non-numeric or overlong port never degrades to 443.
    """
    if len(value) > 255 or any(ord(c) < 0x21 or ord(c) == 0x7f for c in value):
        raise HTTPException(400, "Malformed Host header for this coordinator origin")
    if value.count(":") > 1 or not value:
        # Bracketed IPv6 and multi-colon authorities cannot match a DNS Serve origin.
        raise HTTPException(400, "Malformed Host header for this coordinator origin")
    hostname, separator, port = value.partition(":")
    if not port and separator:
        raise HTTPException(400, "Malformed Host header for this coordinator origin")
    if not port:
        return hostname.lower(), 443
    if not port.isascii() or not port.isdigit():
        raise HTTPException(400, "Malformed Host header for this coordinator origin")
    number = int(port, 10)
    if not 1 <= number <= 65535 or str(number) != port:
        # "0443", "+443" and other non-canonical spellings are rejected rather than
        # silently normalised into the configured audience.
        raise HTTPException(400, "Malformed Host header for this coordinator origin")
    return hostname.lower(), number


def _require_tailscale_transport(request: Request, settings: Settings) -> None:
    """Only the local Serve proxy socket may speak for a shared coordinator.

    Serve forwards the client's raw Host header (verified against the installed Go
    source), so this check is required rather than redundant.
    """
    if not _loopback_client(request):
        raise HTTPException(403, "Shared mode accepts the local Serve proxy socket only")
    host = _raw_headers(request, "host")
    if len(host) != 1:
        raise HTTPException(400, "Exactly one Host header is required")
    audience = _host_header_audience(host[0].decode("latin-1"))
    origin = urlsplit(settings.public_url)
    if audience != (origin.hostname or "", origin.port or 443):
        raise HTTPException(400, "Unexpected Host header for this coordinator origin")


def _require_browser_origin(request: Request, settings: Settings) -> None:
    """Browser mutations must carry the configured origin; an absent Origin is a CLI client."""
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    origins = _raw_headers(request, "origin")
    if len(origins) > 1:
        raise HTTPException(400, "Exactly one Origin header is allowed")
    if origins and origins[0].decode("latin-1") != settings.public_url:
        raise HTTPException(403, "Untrusted browser origin")


def actor(request: Request) -> Actor:
    platform = request.app.state.platform
    settings = platform.settings
    if settings.auth_mode == "local":
        if not _loopback_client(request):
            raise HTTPException(403, "Local single-user mode accepts loopback clients only")
        allowed_origins = {settings.public_url, "http://127.0.0.1:5173", "http://localhost:5173"}
        origin = request.headers.get("origin")
        if origin and origin not in allowed_origins:
            raise HTTPException(403, "Untrusted browser origin")
        return Actor(settings.local_user)
    if settings.auth_mode == "tailscale":
        _require_tailscale_transport(request, settings)
        login = _tailscale_login(request, settings)
        _require_browser_origin(request, settings)
        return Actor(tailscale_actor_id(login))
    session = platform.catalog.session(request.cookies.get(SESSION_COOKIE))
    if not session:
        raise HTTPException(401, "Sign in with GitHub")
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        csrf = request.headers.get("x-ai-lab-csrf", "")
        if not secrets.compare_digest(csrf, session["csrf_token"]):
            raise HTTPException(403, "Missing or invalid CSRF token")
        if request.headers.get("origin", settings.public_url) != settings.public_url:
            raise HTTPException(403, "Untrusted browser origin")
    return Actor(session["user_id"], session["csrf_token"])


class GitHubIdentity:
    def __init__(self, settings, *, transport=None):
        self.settings, self.transport = settings, transport

    def exchange(self, code, verifier):
        with httpx.Client(timeout=10, transport=self.transport, trust_env=False) as client:
            token_response = client.post("https://github.com/login/oauth/access_token", data={
                "client_id": self.settings.github_client_id, "client_secret": self.settings.github_client_secret,
                "code": code, "code_verifier": verifier,
                "redirect_uri": self.settings.public_url + "/auth/github/callback",
            }, headers={"Accept": "application/json"})
            token_response.raise_for_status()
            token = token_response.json().get("access_token")
            if not token:
                raise ValueError("OAuth exchange did not return an access token")
            profile = client.get("https://api.github.com/user", headers={
                "Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
            })
            profile.raise_for_status()
            data = profile.json()
        if not isinstance(data.get("id"), int) or not data.get("login"):
            raise ValueError("GitHub identity response is invalid")
        if data["login"].lower() not in self.settings.github_allowed_logins:
            raise PermissionError("GitHub account is not allowed on this team deployment")
        # OAuth access token is used for identity only and is never persisted or returned to the browser.
        return f"github:{data['id']}", data["login"]


def router():
    routes = APIRouter()

    @routes.get("/auth/github/start")
    def start(request: Request):
        platform = request.app.state.platform
        if platform.settings.auth_mode != "github":
            raise HTTPException(409, "GitHub login is not enabled in local mode")
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        platform.catalog.create_oauth_flow(state, verifier)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        query = urlencode({
            "client_id": platform.settings.github_client_id, "state": state,
            "redirect_uri": platform.settings.public_url + "/auth/github/callback", "scope": "read:user",
            "code_challenge": challenge, "code_challenge_method": "S256",
        })
        response = RedirectResponse("https://github.com/login/oauth/authorize?" + query)
        response.set_cookie(FLOW_COOKIE, state, max_age=600, secure=True, httponly=True, samesite="lax")
        return response

    @routes.get("/auth/github/callback")
    def callback(request: Request, code: str, state: str):
        platform = request.app.state.platform
        if platform.settings.auth_mode != "github":
            raise HTTPException(409, "GitHub login is not enabled")
        cookie_state = request.cookies.get(FLOW_COOKIE, "")
        if not cookie_state or not secrets.compare_digest(cookie_state, state):
            raise HTTPException(400, "OAuth state does not match this browser")
        verifier = platform.catalog.consume_oauth_flow(state)
        if not verifier:
            raise HTTPException(400, "OAuth flow expired or was already used; restart login")
        try:
            user_id, display_name = request.app.state.github_identity.exchange(code, verifier)
        except PermissionError:
            raise HTTPException(403, "GitHub account is not allowed on this team deployment")
        except (httpx.HTTPError, ValueError):
            raise HTTPException(502, "GitHub authentication failed; restart login")
        platform.catalog.ensure_user(user_id, display_name)
        token = platform.catalog.create_session(user_id)
        response = RedirectResponse(platform.settings.public_url + "/")
        response.delete_cookie(FLOW_COOKIE, secure=True, httponly=True, samesite="lax")
        response.set_cookie(SESSION_COOKIE, token, max_age=43200, secure=True, httponly=True, samesite="lax")
        return response

    @routes.post("/auth/logout")
    def logout(request: Request):
        actor(request)  # Requires CSRF in team mode.
        token = request.cookies.get(SESSION_COOKIE)
        if token:
            request.app.state.platform.catalog.revoke_session(token)
        response = RedirectResponse("/", status_code=303)
        response.delete_cookie(SESSION_COOKIE, secure=True, httponly=True, samesite="lax")
        return response

    return routes
