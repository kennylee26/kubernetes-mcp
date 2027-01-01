"""HTTP client for Kubernetes API via Kuboard v3 or direct K8s / CCE endpoints."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import ssl
import tempfile
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin

import httpx

from .config import ConnectionConfig

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 20.0
LOG_TIMEOUT = 30.0

_TOKEN_COOKIE_RE = re.compile(r"KuboardToken=([^;,\s]+)")


class K8sClientError(Exception):
    """User-friendly error returned to MCP callers without a traceback."""


class ReadOnlyError(K8sClientError):
    """Raised when a non-GET request is attempted on a read-only connection."""


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict[str, Any]] = []
        self._current: dict[str, Any] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {k.lower(): (v or "") for k, v in attrs}
        tag_l = tag.lower()
        if tag_l == "form":
            self._current = {
                "action": attr.get("action", ""),
                "method": attr.get("method", "post").upper(),
                "inputs": {},
                "input_types": {},
            }
        elif tag_l == "input" and self._current is not None:
            name = attr.get("name")
            if name:
                self._current["inputs"][name] = attr.get("value", "")
                self._current["input_types"][name] = attr.get("type", "").lower()

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "form" and self._current is not None:
            self.forms.append(self._current)
            self._current = None


def _extract_token_from_cookies(cookies: Any, headers: Any) -> str:
    for value in cookies.get_list("KuboardToken") if hasattr(cookies, "get_list") else []:
        if value:
            return value
    try:
        val = cookies.get("KuboardToken")
        if val:
            return val
    except Exception:
        pass
    for header in headers.get_list("set-cookie") if hasattr(headers, "get_list") else []:
        m = _TOKEN_COOKIE_RE.search(header)
        if m:
            return m.group(1)
    return ""


def _looks_like_login_location(location: str) -> bool:
    loc = location.lower()
    return "/login" in loc or "/sso" in loc or "oauth2" in loc


def _looks_like_login_html(text: str) -> bool:
    low = text[:8000].lower()
    return "<html" in low and ('type="password"' in low or "type='password'" in low)


def load_kubeconfig(
    path: str, kube_context: str = "", insecure_override: bool = False
) -> tuple[str, str, ssl.SSLContext, tuple[str, str] | None, list[str], str]:
    """Parse kubeconfig using PyYAML.

    Returns (server, token, ssl_context, cert_pair, temp_paths, namespace).
    """
    import yaml

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except Exception as exc:
        raise K8sClientError(f"Failed to read kubeconfig '{path}': {exc}") from exc

    ctx_name = kube_context or data.get("current-context") or ""
    contexts = {c.get("name"): c.get("context", {}) for c in data.get("contexts", [])}
    ctx = contexts.get(ctx_name)
    if ctx is None:
        if not ctx_name and len(contexts) == 1:
            ctx_name, ctx = next(iter(contexts.items()))
        else:
            raise K8sClientError(
                f"Context '{ctx_name}' not found in kubeconfig '{path}'. "
                f"Available contexts: {', '.join(sorted(contexts))}"
            )

    clusters = {c.get("name"): c.get("cluster", {}) for c in data.get("clusters", [])}
    users = {u.get("name"): u.get("user", {}) for u in data.get("users", [])}
    cluster = clusters.get(ctx.get("cluster"), {})
    user = users.get(ctx.get("user"), {})

    server = str(cluster.get("server") or "").rstrip("/")
    if not server:
        raise K8sClientError(f"Kubeconfig context '{ctx_name}' has no cluster server")

    insecure = insecure_override or bool(cluster.get("insecure-skip-tls-verify", False))
    ca_data = cluster.get("certificate-authority-data")
    ca_path = cluster.get("certificate-authority")

    if insecure:
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
    elif ca_data:
        ssl_ctx = ssl.create_default_context(cadata=base64.b64decode(ca_data).decode("utf-8"))
    elif ca_path:
        ssl_ctx = ssl.create_default_context(cafile=ca_path)
    else:
        ssl_ctx = ssl.create_default_context()

    cert_pair: tuple[str, str] | None = None
    temp_paths: list[str] = []
    if user.get("client-certificate-data") and user.get("client-key-data"):
        cert_bytes = base64.b64decode(user["client-certificate-data"])
        key_bytes = base64.b64decode(user["client-key-data"])
        with tempfile.NamedTemporaryFile(delete=False, suffix=".crt") as cf:
            cf.write(cert_bytes)
            cert_file = cf.name
        with tempfile.NamedTemporaryFile(delete=False, suffix=".key") as kf:
            kf.write(key_bytes)
            key_file = kf.name
        os.chmod(key_file, 0o600)
        temp_paths.extend([cert_file, key_file])
        cert_pair = (cert_file, key_file)

    token = str(user.get("token") or "")
    return server, token, ssl_ctx, cert_pair, temp_paths, str(ctx.get("namespace") or "")


class KubernetesClient:
    """Per-connection HTTP client with read-only GET enforcement."""

    def __init__(self, config: ConnectionConfig, transport: httpx.AsyncBaseTransport | None = None):
        self.config = config
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._kube_token: str = config.token
        self._kube_cert: tuple[str, str] | None = None
        self._temp_files: list[str] = []
        self._sso_token: str = config.token
        self._login_lock = asyncio.Lock()
        self._default_namespace_override: str | None = None

    @property
    def default_namespace(self) -> str:
        if self.config.default_namespace:
            return self.config.default_namespace
        return self._default_namespace_override or ""

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client

        base_url = self.config.endpoint
        verify: bool | ssl.SSLContext = not self.config.insecure_skip_tls_verify
        cert: tuple[str, str] | None = None

        if self.config.mode == "kubeconfig":
            server, token, ssl_ctx, cert_pair, temp_paths, ns = load_kubeconfig(
                self.config.kubeconfig_path,
                self.config.kube_context,
                self.config.insecure_skip_tls_verify,
            )
            self.config.server = server
            base_url = server
            verify = ssl_ctx
            self._kube_cert = cert_pair
            self._temp_files.extend(temp_paths)
            cert = cert_pair
            self._kube_token = token
            self._default_namespace_override = ns
        elif self.config.mode == "kuboard" and self.config.username:
            await self._sso_login()

        headers: dict[str, str] = {"Accept": "application/json"}
        if self.config.mode == "kuboard":
            if not self._sso_token and self.config.token:
                self._sso_token = self.config.token
        else:
            headers["Authorization"] = f"Bearer {self._kube_token}"

        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers=headers,
            verify=verify,
            cert=cert,
            transport=self._transport,
            timeout=httpx.Timeout(DEFAULT_TIMEOUT),
            follow_redirects=False,
            trust_env=False,
        )
        return self._client

    def _prefix(self) -> str:
        if self.config.mode == "kuboard":
            return f"/k8s-api/{self.config.cluster}"
        return ""

    async def _sso_login(self) -> str:
        """Perform Kuboard SSO login over plain HTTP and cache KuboardToken."""
        base = self.config.url.rstrip("/")
        cookies = httpx.Cookies()
        captured: dict[str, str] = {}

        async def _capture(response: httpx.Response) -> None:
            tok = _extract_token_from_cookies(response.cookies, response.headers)
            if tok:
                captured["token"] = tok

        async with httpx.AsyncClient(
            base_url=base,
            verify=not self.config.insecure_skip_tls_verify,
            follow_redirects=True,
            timeout=httpx.Timeout(30.0),
            cookies=cookies,
            transport=self._transport,
            trust_env=False,
            event_hooks={"response": [_capture]},
        ) as login_client:
            try:
                resp = await login_client.get("/login")
            except httpx.HTTPError as exc:
                raise K8sClientError(
                    f"Kuboard connection '{self.config.name}': SSO login request to /login failed: {exc}. "
                    "Consider configuring 'token' (KuboardToken) directly."
                ) from exc

            tok = captured.get("token") or _extract_token_from_cookies(login_client.cookies, resp.headers)
            if tok:
                self._sso_token = tok
                return tok

            parser = _FormParser()
            parser.feed(resp.text)
            forms = [
                f for f in parser.forms
                if any(t == "password" for t in f["input_types"].values())
            ] or parser.forms

            if not forms or not parser.forms:
                raise K8sClientError(
                    f"Kuboard connection '{self.config.name}': could not find an SSO login form on "
                    f"{resp.url} (status {resp.status_code}). The SSO page structure may be unexpected; "
                    "configure 'token' (KuboardToken) directly instead."
                )

            form = forms[0]
            action = form["action"]
            post_url = urljoin(str(resp.url), action) if action else str(resp.url)
            # Cross-origin redirect to SSO host: verify it isn't unexpected.
            if not post_url.startswith(("http://", "https://")):
                raise K8sClientError(
                    f"Kuboard connection '{self.config.name}': invalid SSO form action '{action}'. "
                    "Use a KuboardToken 'token' in connection config instead."
                )

            payload = dict(form["inputs"])
            user_field = next(
                (k for k, t in form["input_types"].items() if t in ("text", "email") and "user" in k.lower()),
                None,
            ) or next(
                (k for k, t in form["input_types"].items() if t in ("text", "email")), "username"
            )
            pass_field = next(
                (k for k, t in form["input_types"].items() if t == "password"), "password"
            )
            payload[user_field] = self.config.username
            payload[pass_field] = self.config.password

            post_resp = await login_client.post(post_url, data=payload)
            tok = captured.get("token") or _extract_token_from_cookies(login_client.cookies, post_resp.headers)
            if tok:
                self._sso_token = tok
                return tok

            low = post_resp.text[:8000].lower()
            if _looks_like_login_html(post_resp.text) or "invalid" in low or "错误" in post_resp.text:
                raise K8sClientError(
                    f"Kuboard connection '{self.config.name}': SSO login did not return KuboardToken "
                    "(username/password may be wrong or SSO requires captcha/2FA). "
                    "Configure 'token' (KuboardToken) directly instead."
                )
            raise K8sClientError(
                f"Kuboard connection '{self.config.name}': SSO login flow did not yield KuboardToken "
                f"(final URL {post_resp.url}, status {post_resp.status_code}). "
                "Configure 'token' (KuboardToken) directly instead."
            )

    async def _refresh_kuboard_auth(self, old_token: str) -> bool:
        """Re-login if credentials available. Returns True if token changed/usable."""
        if self.config.username and self.config.password:
            async with self._login_lock:
                if self._sso_token and self._sso_token != old_token:
                    return True
                self._sso_token = ""
                new_token = await self._sso_login()
                return bool(new_token and new_token != old_token)
        return False

    def _auth_headers(self) -> dict[str, str]:
        if self.config.mode == "kuboard":
            return {"Cookie": f"KuboardToken={self._sso_token}"}
        headers: dict[str, str] = {}
        if self._kube_token:
            headers["Authorization"] = f"Bearer {self._kube_token}"
        return headers

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        expect_text: bool = False,
        _retried: bool = False,
    ) -> Any:
        """Send a request to the Kubernetes API and return parsed JSON or plain text."""
        method = method.upper()
        if self.config.read_only and method != "GET":
            raise ReadOnlyError(
                f"Connection '{self.config.name}' is read-only; HTTP {method} is forbidden."
            )

        client = await self._ensure_client()
        query = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        req_headers = dict(self._auth_headers())
        if headers:
            req_headers.update(headers)
        if json_body is not None and "Content-Type" not in req_headers:
            req_headers["Content-Type"] = "application/json"

        url = f"{self._prefix()}{path}"
        try:
            resp = await client.request(
                method, url, params=query or None, json=json_body, headers=req_headers, timeout=timeout
            )
        except httpx.TimeoutException as exc:
            raise K8sClientError(
                f"Connection '{self.config.name}': request to {path} timed out after {timeout:.0f}s."
            ) from exc
        except httpx.HTTPError as exc:
            raise K8sClientError(
                f"Connection '{self.config.name}': request to {path} failed: {exc}"
            ) from exc

        # Kuboard proxy redirects (303) to SSO / login page when token expires.
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("location", "")
            if self.config.mode == "kuboard" and (
                _looks_like_login_location(location) or resp.status_code in (302, 303)
            ):
                if not _retried and await self._refresh_kuboard_auth(self._sso_token):
                    return await self.request(
                        method, path, params=params, json_body=json_body, headers=headers,
                        timeout=timeout, expect_text=expect_text, _retried=True,
                    )
                raise K8sClientError(
                    f"Connection '{self.config.name}': Kuboard returned HTTP {resp.status_code} redirect to "
                    f"'{location or '/login'}' — KuboardToken has expired or is invalid. "
                    "Update the Kuboard token (7-day expiry) or configure username/password."
                )
            raise K8sClientError(
                f"Connection '{self.config.name}': unexpected HTTP {resp.status_code} redirect to '{location}'."
            )

        if resp.status_code == 401 and self.config.mode == "kuboard":
            if not _retried and await self._refresh_kuboard_auth(self._sso_token):
                return await self.request(
                    method, path, params=params, json_body=json_body, headers=headers,
                    timeout=timeout, expect_text=expect_text, _retried=True,
                )
            raise K8sClientError(
                f"Connection '{self.config.name}': Kuboard returned HTTP 401 Unauthorized — "
                "KuboardToken is invalid or expired (7-day validity). Update 'token' or use username/password."
            )

        if resp.status_code >= 400:
            reason, message = self._extract_error(resp)
            raise K8sClientError(
                f"Connection '{self.config.name}': HTTP {resp.status_code}"
                + (f" ({reason})" if reason else "")
                + (f": {message}" if message else f" from {path}")
            )

        if expect_text:
            return resp.text
        content_type = resp.headers.get("content-type", "")
        if not resp.content:
            return {}
        if "json" in content_type or resp.text.lstrip().startswith(("{", "[")):
            try:
                return resp.json()
            except ValueError as exc:
                raise K8sClientError(
                    f"Connection '{self.config.name}': non-JSON response from {path} "
                    f"(received content-type '{content_type}', possible login page)"
                ) from exc
        if self.config.mode == "kuboard" and _looks_like_login_html(resp.text):
            raise K8sClientError(
                f"Connection '{self.config.name}': Kuboard returned an HTML login page — KuboardToken expired."
            )
        return resp.text

    @staticmethod
    def _extract_error(resp: httpx.Response) -> tuple[str, str]:
        try:
            body = resp.json()
            if isinstance(body, dict):
                reason = str(body.get("reason") or body.get("title") or "")
                message = str(body.get("message") or body.get("detail") or "")
                return reason, message
        except ValueError:
            pass
        text = resp.text.strip().replace("\n", " ")
        return "", text[:500]

    async def get(self, path: str, **kwargs: Any) -> Any:
        return await self.request("GET", path, **kwargs)

    async def patch(self, path: str, body: dict[str, Any], content_type: str) -> Any:
        return await self.request(
            "PATCH", path, json_body=body, headers={"Content-Type": content_type}
        )

    async def delete(self, path: str) -> Any:
        return await self.request("DELETE", path)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        for p in self._temp_files:
            try:
                os.unlink(p)
            except OSError:
                pass
        self._temp_files.clear()
