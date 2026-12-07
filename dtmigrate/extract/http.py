"""Read-only JSON-over-HTTPS client for API mode (stdlib urllib only).

Guarantees, enforced here so every adapter inherits them:

* **Read-only.** Only GET is sent, apart from the token-exchange POSTs listed in
  ``AUTH_POST_PATHS``. Anything else raises ``ReadOnlyViolation`` before a socket
  is opened, and a urllib handler re-checks every request on the way out.
  Redirects are never followed, so a request cannot be bounced elsewhere with
  its credentials attached.
* **Robust.** Per-request timeouts; retries with exponential backoff on 429/5xx and
  connection errors (``Retry-After`` honoured); clear errors on 401/403/404/TLS.
* **Secret hygiene.** Credentials come from environment variables only. They are
  never logged, and any secret that appears in an error message is redacted.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from email.utils import parsedate_to_datetime
from pathlib import Path

log = logging.getLogger("dtmigrate.extract")

#: The only non-GET calls the tool may ever make: credential -> token exchanges.
AUTH_POST_PATHS = frozenset({
    "/controller/api/oauth/access_token",   # AppDynamics OAuth client credentials
    "/rest/login",                          # Opsview session token
})
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})


class ApiError(SystemExit):
    """A source API failed in a way the user must fix. Subclasses SystemExit so the
    CLI prints the message (no traceback) and exits non-zero."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.message, self.status = message, status

    def __str__(self) -> str:
        return self.message


class ReadOnlyViolation(RuntimeError):
    """Raised when code tries to send anything that could change a source system."""


# ---------- settings (set from CLI flags) --------------------------------------
@dataclass(frozen=True)
class Settings:
    timeout: float = 30.0          # seconds per request
    retries: int = 4               # extra attempts on 429/5xx/connection errors
    backoff: float = 1.0           # first retry delay, doubled each attempt
    max_backoff: float = 30.0      # cap for backoff and Retry-After
    insecure: bool = False         # skip TLS verification (self-signed lab servers only)
    ca_bundle: str | None = None   # PEM file with the enterprise CA chain
    page_size: int = 100           # page size requested from paged list endpoints
    save_raw: Path | None = None   # write the raw extracted JSON here (file-mode layout)


_settings = Settings()


def settings() -> Settings:
    return _settings


def configure(**changes) -> Settings:
    """Update the process-wide API-mode settings (called by the CLI)."""
    global _settings
    unknown = set(changes) - {f.name for f in fields(Settings)}
    if unknown:
        raise TypeError(f"unknown setting(s): {', '.join(sorted(unknown))}")
    _settings = replace(_settings, **changes)
    return _settings


@contextmanager
def configured(**changes):
    """Temporarily change settings (tests)."""
    global _settings
    old = _settings
    try:
        yield configure(**changes)
    finally:
        _settings = old


# ---------- env-only credentials ----------------------------------------------
def env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise ApiError(f"API mode needs environment variable {name}")
    return value


def env_opt(name: str, default: str = "") -> str:
    return os.environ.get(name) or default


# ---------- auth strategies ------------------------------------------------------
class Auth:
    """Supplies request headers; may refresh itself once after a 401."""
    hint_401 = "check the credentials"
    hint_403 = "the account lacks the permission needed for this call"

    def headers(self, client: "ApiClient") -> dict[str, str]:
        return {}

    def refresh(self, client: "ApiClient") -> bool:
        return False

    def secrets(self) -> list[str]:
        return []


class StaticHeaderAuth(Auth):
    def __init__(self, headers: dict[str, str], secrets: list[str], hint_401: str = "", hint_403: str = ""):
        self._headers, self._secrets = headers, [s for s in secrets if s]
        self.hint_401 = hint_401 or self.hint_401
        self.hint_403 = hint_403 or self.hint_403

    def headers(self, client):
        return dict(self._headers)

    def secrets(self):
        return self._secrets


def bearer(token: str, **hints) -> StaticHeaderAuth:
    return StaticHeaderAuth({"Authorization": f"Bearer {token}"}, [token], **hints)


def basic(user: str, password: str, **hints) -> StaticHeaderAuth:
    raw = base64.b64encode(f"{user}:{password}".encode()).decode()
    return StaticHeaderAuth({"Authorization": f"Basic {raw}"}, [password, raw], **hints)


# ---------- urllib plumbing -----------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"redirect to {newurl} refused (not followed)", headers, fp)


class _ReadOnlyHandler(urllib.request.BaseHandler):
    """Last line of defence: re-checks the method of every request urllib sends."""
    handler_order = 100

    def __init__(self, base_path: str):
        self.allowed = {base_path + p for p in AUTH_POST_PATHS}

    def _check(self, req):
        method, path = req.get_method(), urllib.parse.urlsplit(req.full_url).path
        if method != "GET" and not (method == "POST" and path in self.allowed):
            raise ReadOnlyViolation(f"refusing {method} {path}: dtmigrate is read-only")
        return req

    http_request = https_request = _check


def ssl_context(s: Settings) -> ssl.SSLContext:
    if s.insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    ctx = ssl.create_default_context(cafile=s.ca_bundle) if s.ca_bundle else ssl.create_default_context()
    if s.ca_bundle:  # enterprise CAs are often missing key-usage extensions that strict mode demands
        ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    return ctx


# ---------- the client ------------------------------------------------------------
class ApiClient:
    def __init__(self, system: str, base_url: str, auth: Auth | None = None, cfg: Settings | None = None,
                 sleep=None):
        self.system, self.auth, self.cfg = system, auth or Auth(), cfg or settings()
        self._sleep = sleep or (lambda seconds: time.sleep(seconds))
        parts = urllib.parse.urlsplit(base_url.strip())
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ApiError(f"{system}: base URL must be http(s)://host[:port][/prefix], got {base_url!r}")
        if parts.username or parts.password:
            raise ApiError(f"{system}: do not put credentials in the URL; use the documented env vars")
        if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
            log.warning("%s: plain http to %s; credentials travel unencrypted", system, parts.hostname)
        if self.cfg.insecure and parts.scheme == "https":
            log.warning("%s: TLS verification is OFF (--insecure); use --ca-bundle where possible", system)
        self.base_path = parts.path.rstrip("/")
        self.base_url = f"{parts.scheme}://{parts.netloc}{self.base_path}"
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ssl_context(self.cfg)), _NoRedirect(),
            _ReadOnlyHandler(self.base_path))

    # public API: GET, plus the whitelisted token exchange
    def get(self, path: str, **params):
        return self._request("GET", path, params)

    def post_auth(self, path: str, body: bytes, content_type: str):
        """POST credentials to a token-exchange endpoint (the only POST allowed)."""
        return self._request("POST", path, body=body, extra={"Content-Type": content_type}, use_auth=False)

    def request(self, method: str, path: str, **params):
        """Generic entry point; exists so the read-only guard is testable. Only GET passes."""
        return self._request(method.upper(), path, params)

    # internals
    def redact(self, text: str) -> str:
        for s in sorted(self.auth.secrets(), key=len, reverse=True):
            if s:
                text = text.replace(s, "***")
        return text

    def _guard(self, method: str, path: str) -> None:
        if method == "GET" or (method == "POST" and path in AUTH_POST_PATHS):
            return
        raise ReadOnlyViolation(f"refusing {method} {path} on {self.system}: dtmigrate is read-only "
                                "(only GET and auth token-exchange POSTs are allowed)")

    def _request(self, method, path, params=None, body=None, extra=None, use_auth=True):
        self._guard(method, path)
        query = ("?" + urllib.parse.urlencode(params, doseq=True)) if params else ""
        url = self.base_url + path + query
        shown = f"{method} {path}{query}"
        refreshed = False
        attempt = 0
        while True:
            headers = {"Accept": "application/json", "User-Agent": "dtmigrate/0.1 (read-only)", **(extra or {})}
            if use_auth:
                headers.update(self.auth.headers(self))
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            log.debug("%s: %s (attempt %d)", self.system, shown, attempt + 1)
            try:
                with self._opener.open(req, timeout=self.cfg.timeout) as resp:
                    raw = resp.read()
                break
            except urllib.error.HTTPError as e:
                status, retry_after = e.code, e.headers.get("Retry-After") if e.headers else None
                snippet = self.redact(_snippet(e))
                if status == 401 and use_auth and not refreshed and self.auth.refresh(self):
                    refreshed = True
                    log.info("%s: token refreshed after 401", self.system)
                    continue
                if status in RETRY_STATUS and attempt < self.cfg.retries:
                    delay = self._delay(attempt, retry_after)
                    log.warning("%s: %s -> HTTP %d; retry %d/%d in %.1fs", self.system, shown, status,
                                attempt + 1, self.cfg.retries, delay)
                    self._sleep(delay)
                    attempt += 1
                    continue
                raise ApiError(self._message(status, shown, snippet), status) from None
            except urllib.error.URLError as e:
                reason = e.reason
                if isinstance(reason, ssl.SSLCertVerificationError):
                    raise ApiError(f"{self.system}: TLS certificate verification failed for {self.base_url} "
                                   f"({reason.verify_message}). Pass --ca-bundle <enterprise-ca.pem> "
                                   "(preferred) or --insecure for a lab server.") from None
                if isinstance(reason, ReadOnlyViolation):
                    raise reason from None
                if attempt < self.cfg.retries:
                    delay = self._delay(attempt, None)
                    log.warning("%s: %s -> %s; retry %d/%d in %.1fs", self.system, shown, reason,
                                attempt + 1, self.cfg.retries, delay)
                    self._sleep(delay)
                    attempt += 1
                    continue
                raise ApiError(f"{self.system}: cannot reach {self.base_url} ({reason}) "
                               f"after {attempt + 1} attempts") from None
            except (socket.timeout, TimeoutError, ConnectionError) as e:
                if attempt < self.cfg.retries:
                    delay = self._delay(attempt, None)
                    log.warning("%s: %s -> %s; retry %d/%d in %.1fs", self.system, shown,
                                type(e).__name__, attempt + 1, self.cfg.retries, delay)
                    self._sleep(delay)
                    attempt += 1
                    continue
                raise ApiError(f"{self.system}: {shown} timed out or dropped after {attempt + 1} attempts "
                               f"(timeout {self.cfg.timeout}s; raise it with --timeout)") from None
        try:
            return json.loads(raw.decode("utf-8")) if raw.strip() else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(f"{self.system}: {shown} did not return JSON (wrong URL, proxy or SSO login page?)") \
                from None

    def _delay(self, attempt: int, retry_after: str | None) -> float:
        if retry_after:
            try:
                return min(self.cfg.max_backoff, max(0.0, float(retry_after)))
            except ValueError:
                try:
                    return min(self.cfg.max_backoff, max(0.0, parsedate_to_datetime(retry_after).timestamp()
                                                         - time.time()))
                except (TypeError, ValueError):
                    pass
        return min(self.cfg.max_backoff, self.cfg.backoff * (2 ** attempt))

    def _message(self, status: int, shown: str, snippet: str) -> str:
        head = f"{self.system}: {shown} -> HTTP {status}"
        if status == 401:
            return f"{head} Unauthorized: {self.auth.hint_401}."
        if status == 403:
            return f"{head} Forbidden: {self.auth.hint_403}." + (f" Server said: {snippet}" if snippet else "")
        if status == 404:
            return f"{head} Not Found (check the base URL, IDs and the source version)."
        return f"{head}" + (f": {snippet}" if snippet else "")


def _snippet(e: urllib.error.HTTPError, limit: int = 300) -> str:
    try:
        return e.read(limit).decode("utf-8", "replace").strip().replace("\n", " ")
    except Exception:  # noqa: BLE001 - best effort only
        return ""


# ---------- raw capture (--save-raw) ------------------------------------------
def save_raw(system: str, files: dict[str, object]) -> None:
    """Write raw API payloads in the layout file mode reads, so a run can be replayed offline."""
    root = settings().save_raw
    if root is None:
        return
    folder = Path(root, system)
    folder.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        Path(folder, name).parent.mkdir(parents=True, exist_ok=True)
        Path(folder, name).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log.info("%s: saved %d raw file(s) to %s", system, len(files), folder)


def safe_name(text: str, limit: int = 60) -> str:
    out = "".join(c if c.isalnum() or c in "-_" else "-" for c in str(text)).strip("-").lower()
    return (out or "item")[:limit]
