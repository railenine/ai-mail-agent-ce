"""Single-user access control for the panel and API."""

from ipaddress import ip_address
from urllib.parse import urlencode

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic

from src.api import panel_login, setup
from src.config import settings

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; object-src 'none'; frame-ancestors 'none'; "
    "base-uri 'self'; form-action 'self'"
)
MAIL_IMAGE_VIEWER_PATH = "/static/mail-image.html"
MAIL_IMAGE_VIEWER_POLICY = (
    "default-src 'none'; script-src 'self'; img-src https://*:443; "
    "frame-ancestors 'self'; sandbox allow-scripts; base-uri 'none'; form-action 'none'"
)

basic_auth = HTTPBasic(auto_error=False, realm="AI Mail Agent")


def validate_panel_auth() -> None:
    if settings.database_use_postgres and not settings.app_auth_enabled:
        raise RuntimeError("APP_AUTH_ENABLED must be true when DATABASE_USE_POSTGRES is enabled")
    if not settings.app_auth_enabled:
        return
    username = settings.app_auth_username
    password = settings.app_auth_password.get_secret_value()
    if (
        not username.isascii()
        or not username.strip()
        or ":" in username
        or not password.isascii()
        or len(password.strip()) < 16
    ):
        raise RuntimeError("Panel auth requires an ASCII username and a password of at least 16 characters")


def allowed_write(request: Request) -> bool:
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return True
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site in {"same-origin", "none"}
    return request.headers.get("origin") == str(request.base_url).rstrip("/")


async def protect_panel(request: Request, call_next):
    request.state.panel_cookie_authenticated = False
    if settings.app_auth_enabled:
        path = request.scope["path"]
        wizard = getattr(request.app.state, "wizard", None)
        if settings.app_setup_key.get_secret_value() and not wizard:
            return with_headers(request, JSONResponse({"detail": "Service not ready"}, status_code=503))
        if wizard and (not wizard.owner or path == "/setup" or path.startswith("/api/setup/")):
            if request.url.scheme != "https" and request.url.hostname not in {"127.0.0.1", "localhost", "::1"}:
                return with_headers(request, JSONResponse({"detail": "Для настройки требуется HTTPS."}, status_code=403))
            if not wizard.owner:
                if request.method == "GET" and path in {"/", "/login", "/workspace"}:
                    return with_headers(request, RedirectResponse("/setup", status_code=303))
                safe = request.method == "GET" and path in setup.ASSETS | {"/setup", "/api/setup/status"}
                post = (request.method == "POST" and path in {"/api/setup/" + a for a in setup.ACTIONS}
                        and allowed_write(request))
                if not safe and not post:
                    return with_headers(request, JSONResponse({"detail": "Требуется настройка Community.",
                                                               "setup_required": True}, status_code=403))
                return with_headers(request, await call_next(request))
        if path in {"/static/mail-logo.svg", "/static/mail-bird.svg"} and request.method in {"GET", "HEAD"}:
            return with_headers(request, await call_next(request))
        if path in {"/login", "/logout"}:
            if not allowed_write(request):
                return with_headers(request, JSONResponse({"detail": "Cross-origin writes are not allowed"}, status_code=403))
            response = await (panel_login.login(request) if path == "/login" else panel_login.logout(request))
            response.headers["Referrer-Policy"] = "no-referrer"
            return with_headers(request, response)
        # Browsers may keep sending native Basic credentials even after form logout.
        # CLI callers can still use Basic and the Sec-Fetch-Site write policy.
        browser = ("sec-fetch-mode" in request.headers or "sec-fetch-dest" in request.headers
                   or "text/html" in request.headers.get("accept", ""))
        authenticated = await panel_login.signed_in(request)
        request.state.panel_cookie_authenticated = authenticated
        basic_allowed = not settings.panel_totp_enabled and not browser
        if not authenticated and basic_allowed and "authorization" in request.headers:
            try:
                credentials = await basic_auth(request)
            except HTTPException:
                credentials = None
            authenticated = credentials is not None and await panel_login.check_credentials(credentials.username, credentials.password)
        if not authenticated:
            target = panel_login.destination(path)
            browser_page = path in {"/", "/workspace", "/setup"} or target != "/"
            if browser_page and request.method == "GET" and "text/html" in request.headers.get("accept", ""):
                query = "?" + urlencode({"next": target}) if target != "/" else ""
                return with_headers(request, RedirectResponse("/login" + query, status_code=303))
            headers = {}
            # A browser's API request must not invoke a native Basic login dialog.
            if basic_allowed and "sec-fetch-site" not in request.headers:
                headers["WWW-Authenticate"] = 'Basic realm="AI Mail Agent"'
            return with_headers(request, JSONResponse({"detail": "Authentication required"}, status_code=401, headers=headers))
    else:
        try:
            is_local = request.client is not None and ip_address(request.client.host).is_loopback
        except ValueError:
            is_local = False
        if not is_local:
            return JSONResponse({"detail": "Local access only without authentication"}, status_code=403)

    if not allowed_write(request):
        return with_headers(request, JSONResponse({"detail": "Cross-origin writes are not allowed"}, status_code=403))
    return with_headers(request, await call_next(request))


def with_headers(request, response):
    is_image_viewer = (
        request.scope["path"] == MAIL_IMAGE_VIEWER_PATH
        and response.status_code in {200, 206, 304}
    )
    if is_image_viewer:
        response.headers["Content-Security-Policy"] = MAIL_IMAGE_VIEWER_POLICY
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "no-referrer"
    else:
        response.headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
        response.headers["X-Frame-Options"] = "DENY"
    response.headers["Cache-Control"] = "no-store"
    return response
