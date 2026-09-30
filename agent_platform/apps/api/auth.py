"""Explicit loopback development identity and real GitHub OAuth/session authentication."""
import base64
from dataclasses import dataclass
import hashlib
import ipaddress
import secrets
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

SESSION_COOKIE = "__Host-ailab_session"
FLOW_COOKIE = "__Host-ailab_oauth"


@dataclass(frozen=True)
class Actor:
    id: str
    csrf_token: str | None = None


def actor(request: Request) -> Actor:
    platform = request.app.state.platform
    settings = platform.settings
    if settings.auth_mode == "local":
        try:
            loopback = request.client is not None and ipaddress.ip_address(request.client.host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise HTTPException(403, "Local single-user mode accepts loopback clients only")
        allowed_origins = {settings.public_url, "http://127.0.0.1:5173", "http://localhost:5173"}
        origin = request.headers.get("origin")
        if origin and origin not in allowed_origins:
            raise HTTPException(403, "Untrusted browser origin")
        return Actor(settings.local_user)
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
