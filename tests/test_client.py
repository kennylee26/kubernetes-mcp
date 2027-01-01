"""Unit tests for HTTP client behavior."""

import base64
import json

import httpx
import pytest
import respx

from kubernetes_mcp.client import K8sClientError, KubernetesClient, ReadOnlyError, load_kubeconfig
from kubernetes_mcp.config import parse_connection

KUBOARD_CFG = parse_connection("kuboard-dev", {
    "mode": "kuboard",
    "url": "http://kuboard.test:8080",
    "cluster": "test-cluster",
    "token": "jwt-dev",
    "readOnly": True,
    "defaultNamespace": "default",
})

TOKEN_CFG = parse_connection("cce-prod", {
    "mode": "token",
    "server": "https://cce.test:6443",
    "token": "token-prod",
    "readOnly": True,
})


@pytest.mark.asyncio
async def test_kuboard_path_prefix_and_cookie_header():
    with respx.mock(assert_all_called=True) as rsps:
        route = rsps.get("http://kuboard.test:8080/k8s-api/test-cluster/api/v1/namespaces").mock(
            return_value=httpx.Response(200, json={"items": []})
        )
        client = KubernetesClient(KUBOARD_CFG)
        await client.get("/api/v1/namespaces")
        assert route.calls[0].request.headers["Cookie"] == "KuboardToken=jwt-dev"
        assert "Authorization" not in route.calls[0].request.headers
        await client.aclose()


@pytest.mark.asyncio
async def test_token_mode_bearer_header():
    with respx.mock(assert_all_called=True) as rsps:
        route = rsps.get("https://cce.test:6443/api/v1/nodes").mock(
            return_value=httpx.Response(200, json={"items": []})
        )
        client = KubernetesClient(TOKEN_CFG)
        await client.get("/api/v1/nodes")
        assert route.calls[0].request.headers["Authorization"] == "Bearer token-prod"
        await client.aclose()


@pytest.mark.asyncio
async def test_get_fallback_enforcement_on_readonly():
    """Even if a caller tries client.patch/delete directly on readOnly=True, block before HTTP."""
    with respx.mock(assert_all_called=False) as rsps:
        route_patch = rsps.patch(url__startswith="https://cce.test").mock(
            return_value=httpx.Response(200, json={})
        )
        route_post = rsps.post(url__startswith="https://cce.test").mock(
            return_value=httpx.Response(200, json={})
        )
        client = KubernetesClient(TOKEN_CFG)
        with pytest.raises(ReadOnlyError, match="read-only"):
            await client.patch("/apis/apps/v1/namespaces/d/deployments/x", {}, "application/strategic-merge-patch+json")
        with pytest.raises(ReadOnlyError, match="read-only"):
            await client.delete("/api/v1/namespaces/d/pods/p1")
        with pytest.raises(ReadOnlyError, match="read-only"):
            await client.request("POST", "/api/v1/namespaces/d/pods")
        assert len(route_patch.calls) == 0
        assert len(route_post.calls) == 0


@pytest.mark.asyncio
async def test_kuboard_303_expired_token_message():
    with respx.mock(assert_all_called=True) as rsps:
        rsps.get("http://kuboard.test:8080/k8s-api/test-cluster/api/v1/pods").mock(
            return_value=httpx.Response(303, headers={"Location": "http://kuboard.test:8080/login"})
        )
        client = KubernetesClient(KUBOARD_CFG)
        with pytest.raises(K8sClientError, match="expired|invalid"):
            await client.get("/api/v1/pods")
        await client.aclose()


@pytest.mark.asyncio
async def test_k8s_error_reason_and_message():
    with respx.mock(assert_all_called=True) as rsps:
        rsps.get("https://cce.test:6443/api/v1/namespaces/default/pods/missing").mock(
            return_value=httpx.Response(
                404,
                json={"kind": "Status", "reason": "NotFound", "message": 'pods "missing" not found'},
            )
        )
        client = KubernetesClient(TOKEN_CFG)
        with pytest.raises(K8sClientError) as exc_info:
            await client.get("/api/v1/namespaces/default/pods/missing")
        msg = str(exc_info.value)
        assert "404" in msg and "NotFound" in msg and "pods \"missing\" not found" in msg
        assert "Traceback" not in msg
        await client.aclose()


@pytest.mark.asyncio
async def test_sso_login_and_token_refresh():
    login_html = (
        '<html><body><form method="post" action="/sso/login?back=1">'
        '<input type="hidden" name="csrf" value="abc"/>'
        '<input type="text" name="login"/>'
        '<input type="password" name="password"/>'
        '</form></body></html>'
    )

    with respx.mock(assert_all_called=True) as rsps:
        rsps.get("http://kuboard.test:8080/login").mock(
            return_value=httpx.Response(
                200,
                text=login_html,
                headers={"Content-Type": "text/html"},
            )
        )
        post_route = rsps.post("http://kuboard.test:8080/sso/login?back=1").mock(
            side_effect=[
                httpx.Response(
                    200,
                    text="<html>welcome</html>",
                    headers={"Content-Type": "text/html", "Set-Cookie": "KuboardToken=jwt-first; Path=/; HttpOnly"},
                ),
                httpx.Response(
                    200,
                    text="<html>welcome</html>",
                    headers={"Content-Type": "text/html", "Set-Cookie": "KuboardToken=jwt-refreshed; Path=/; HttpOnly"},
                ),
            ]
        )
        rsps.get("http://kuboard.test:8080/k8s-api/test-cluster/api/v1/namespaces").mock(
            side_effect=[
                httpx.Response(303, headers={"Location": "/login"}),
                httpx.Response(200, json={"items": [{"metadata": {"name": "ns1"}}]}),
            ]
        )
        cfg = parse_connection("kuboard-sso", {
            "mode": "kuboard",
            "url": "http://kuboard.test:8080",
            "cluster": "test-cluster",
            "username": "alice",
            "password": "s3cret",
            "token": "expired-jwt",
        })
        client = KubernetesClient(cfg)
        # Force initial login (username configured) then request -> 303 -> relogin once -> 200
        data = await client.get("/api/v1/namespaces")
        assert data["items"][0]["metadata"]["name"] == "ns1"
        assert len(post_route.calls) == 2
        sent_body = post_route.calls[0].request.content.decode()
        assert "login=alice" in sent_body and "csrf=abc" in sent_body
        await client.aclose()


@pytest.mark.asyncio
async def test_sso_unexpected_page_suggests_token():
    with respx.mock(assert_all_called=True) as rsps:
        rsps.get("http://kuboard.test:8080/login").mock(
            return_value=httpx.Response(200, text="<html><body>No form here</body></html>")
        )
        cfg = parse_connection("kuboard-sso-bad", {
            "mode": "kuboard",
            "url": "http://kuboard.test:8080",
            "cluster": "test-cluster",
            "username": "alice",
            "password": "bad",
        })
        client = KubernetesClient(cfg)
        with pytest.raises(K8sClientError, match="token"):
            await client.get("/api/v1/namespaces")
        await client.aclose()


def test_kubeconfig_parsing(tmp_path):
    fake_ca = base64.b64encode(b"-----BEGIN CERTIFICATE-----\ninvalid\n-----END CERTIFICATE-----\n").decode()
    cfg_file = tmp_path / "kubeconfig"
    cfg_file.write_text(json.dumps({  # YAML is a superset of JSON
        "apiVersion": "v1",
        "current-context": "cce-ctx",
        "clusters": [{"name": "cce", "cluster": {"server": "https://cce.example:5443", "insecure-skip-tls-verify": True}}],
        "contexts": [{"name": "cce-ctx", "context": {"cluster": "cce", "user": "admin", "namespace": "prod-ns"}}],
        "users": [{"name": "admin", "user": {"token": "kube-token"}}],
    }))
    server, token, ssl_ctx, cert, paths, ns = load_kubeconfig(str(cfg_file))
    assert server == "https://cce.example:5443"
    assert token == "kube-token"
    assert ns == "prod-ns"
    assert cert is None and paths == []
