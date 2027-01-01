"""Unit tests for MCP tools and routing."""

import json

import httpx
import pytest
import respx

from kubernetes_mcp.config import ConnectionRegistry, load_connections
from kubernetes_mcp.server import create_server


@pytest.fixture
def registry_env():
    return {
        "KUBERNETES_CONNECTIONS": json.dumps({
            "kuboard-dev": {
                "mode": "kuboard",
                "url": "http://kuboard.test:8080",
                "cluster": "dev-cluster",
                "token": "jwt-dev",
                "readOnly": False,
                "defaultNamespace": "app-dev",
            },
            "cce-prod": {
                "mode": "token",
                "server": "https://cce.test:6443",
                "token": "token-prod",
                "insecureSkipTlsVerify": True,
                "readOnly": True,
            },
        }),
        "KUBERNETES_DEFAULT_CONNECTION": "kuboard-dev",
    }


@pytest.mark.asyncio
async def test_connection_routing_and_default_namespace(registry_env):
    registry = ConnectionRegistry.from_env(registry_env)
    mcp = create_server(registry)
    with respx.mock(assert_all_called=True) as rsps:
        kub_route = rsps.get("http://kuboard.test:8080/k8s-api/dev-cluster/api/v1/namespaces/app-dev/pods").mock(
            return_value=httpx.Response(200, json={
                "items": [{
                    "metadata": {"name": "web-1", "namespace": "app-dev"},
                    "spec": {"containers": [{"name": "web", "image": "nginx:1.25"}], "nodeName": "n1"},
                    "status": {"phase": "Running", "podIP": "10.0.0.1", "containerStatuses": [{"ready": True, "restartCount": 2}]},
                }]
            })
        )
        prod_route = rsps.get("https://cce.test:6443/api/v1/pods").mock(
            return_value=httpx.Response(200, json={"items": []})
        )
        res1 = await mcp.call_tool("list_pods", {})
        text1 = res1[0][0].text
        parsed1 = json.loads(text1)
        assert parsed1["pods"][0]["name"] == "web-1"
        assert parsed1["pods"][0]["ready"] == "1/1"
        assert parsed1["pods"][0]["restarts"] == 2
        assert kub_route.calls[0].request.headers["Cookie"] == "KuboardToken=jwt-dev"

        # Target cce-prod with allNamespaces -> cluster-scoped /api/v1/pods
        await mcp.call_tool("list_pods", {"connection": "cce-prod", "allNamespaces": True})
        assert prod_route.calls[0].request.headers["Authorization"] == "Bearer token-prod"


@pytest.mark.asyncio
async def test_get_deployment_sensitive_env_masking(registry_env):
    mcp = create_server(ConnectionRegistry.from_env(registry_env))
    dep = {
        "metadata": {"name": "order", "namespace": "app-dev"},
        "spec": {
            "replicas": 2,
            "strategy": {"type": "RollingUpdate"},
            "template": {
                "spec": {
                    "containers": [{
                        "name": "app",
                        "image": "reg.example/order:1.0",
                        "env": [
                            {"name": "APP_ENV", "value": "test"},
                            {"name": "DB_password", "value": "super-secret"},
                            {"name": "JWT_TOKEN", "value": "my-jwt"},
                            {"name": "API_SECRET_KEY", "value": "abc123"},
                            {"name": "APP_KEY", "value": "k-123"},
                            {"name": "DB_PASSWD", "value": "pp"},
                            {"name": "FROM_SECRET", "valueFrom": {"secretKeyRef": {"name": "db-creds", "key": "password"}}},
                        ],
                    }]
                }
            },
        },
        "status": {"readyReplicas": 2, "availableReplicas": 2},
    }
    with respx.mock(assert_all_called=True) as rsps:
        rsps.get("http://kuboard.test:8080/k8s-api/dev-cluster/apis/apps/v1/namespaces/app-dev/deployments/order").mock(
            return_value=httpx.Response(200, json=dep)
        )
        out = await mcp.call_tool("get_deployment", {"name": "order"})
        raw = out[0][0].text
        assert "super-secret" not in raw and "my-jwt" not in raw and "abc123" not in raw and "k-123" not in raw and 'value": "pp' not in raw
        data = json.loads(raw)
        env = {e["name"]: e for e in data["containers"][0]["env"]}
        assert env["APP_ENV"]["value"] == "test"
        assert env["DB_password"]["value"] == "***"
        assert env["JWT_TOKEN"]["value"] == "***"
        assert env["API_SECRET_KEY"]["value"] == "***"
        assert env["APP_KEY"]["value"] == "***"
        assert env["DB_PASSWD"]["value"] == "***"
        assert env["FROM_SECRET"]["valueFrom"]["secretKeyRef"]["name"] == "db-creds"
        assert "value" not in env["FROM_SECRET"]


@pytest.mark.asyncio
async def test_write_tools_rejected_on_readonly_with_is_error(registry_env):
    mcp = create_server(ConnectionRegistry.from_env(registry_env))
    handler = mcp._mcp_server.request_handlers
    import mcp.types as types

    for tool_name, args in [
        ("delete_pod", {"name": "p1", "namespace": "prod", "connection": "cce-prod"}),
        ("scale_deployment", {"name": "d1", "replicas": 3, "namespace": "prod", "connection": "cce-prod"}),
        ("restart_deployment", {"name": "d1", "namespace": "prod", "connection": "cce-prod"}),
    ]:
        req = types.CallToolRequest(
            method="tools/call",
            params=types.CallToolRequestParams(name=tool_name, arguments=args),
        )
        res = await handler[types.CallToolRequest](req)
        assert res.root.isError is True
        text = res.root.content[0].text
        assert "read-only" in text and "cce-prod" in text


@pytest.mark.asyncio
async def test_unknown_connection_returns_is_error(registry_env):
    mcp = create_server(ConnectionRegistry.from_env(registry_env))
    handler = mcp._mcp_server.request_handlers
    import mcp.types as types

    req = types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name="list_pods", arguments={"connection": "does-not-exist"}),
    )
    res = await handler[types.CallToolRequest](req)
    assert res.root.isError is True
    assert "does-not-exist" in res.root.content[0].text


@pytest.mark.asyncio
async def test_list_connections_and_use_connection(registry_env):
    mcp = create_server(ConnectionRegistry.from_env(registry_env))
    out = json.loads((await mcp.call_tool("list_connections", {}))[0][0].text)
    assert len(out) == 2
    assert "jwt-dev" not in json.dumps(out) and "token-prod" not in json.dumps(out)

    switched = json.loads((await mcp.call_tool("use_connection", {"connection": "cce-prod"}))[0][0].text)
    assert switched["connection"]["name"] == "cce-prod"
    assert switched["connection"]["readOnly"] is True


@pytest.mark.asyncio
async def test_list_nodes_metrics_degradation(registry_env):
    mcp = create_server(ConnectionRegistry.from_env(registry_env))
    with respx.mock(assert_all_called=True) as rsps:
        rsps.get("http://kuboard.test:8080/k8s-api/dev-cluster/api/v1/nodes").mock(
            return_value=httpx.Response(200, json={"items": [{
                "metadata": {"name": "node1"},
                "status": {
                    "conditions": [{"type": "Ready", "status": "True"}],
                    "nodeInfo": {"kubeletVersion": "v1.28.0", "osImage": "Linux"},
                    "capacity": {"cpu": "4", "memory": "8Gi"},
                    "allocatable": {"cpu": "3800m", "memory": "7Gi"},
                },
            }]})
        )
        rsps.get("http://kuboard.test:8080/k8s-api/dev-cluster/apis/metrics.k8s.io/v1beta1/nodes").mock(
            return_value=httpx.Response(404, json={"reason": "NotFound", "message": "metrics not available"})
        )
        data = json.loads((await mcp.call_tool("list_nodes", {"includeMetrics": True}))[0][0].text)
        assert data["nodes"][0]["ready"] is True
        assert data["metricsAvailable"] is False
        assert "metrics" in data["metricsMessage"].lower()


@pytest.mark.asyncio
async def test_list_nodes_metrics_calculated(registry_env):
    mcp = create_server(ConnectionRegistry.from_env(registry_env))
    with respx.mock(assert_all_called=True) as rsps:
        rsps.get("http://kuboard.test:8080/k8s-api/dev-cluster/api/v1/nodes").mock(
            return_value=httpx.Response(200, json={"items": [{
                "metadata": {"name": "node1"},
                "status": {
                    "conditions": [{"type": "Ready", "status": "True"}],
                    "nodeInfo": {"kubeletVersion": "v1.28.0"},
                    "allocatable": {"cpu": "4", "memory": "8Gi"},
                },
            }]})
        )
        rsps.get("http://kuboard.test:8080/k8s-api/dev-cluster/apis/metrics.k8s.io/v1beta1/nodes").mock(
            return_value=httpx.Response(200, json={"items": [{
                "metadata": {"name": "node1"},
                "usage": {"cpu": "1000m", "memory": "2Gi"},
            }]})
        )
        data = json.loads((await mcp.call_tool("list_nodes", {"includeMetrics": True}))[0][0].text)
        assert data["metricsAvailable"] is True
        assert data["nodes"][0]["metrics"]["cpuPercentOfAllocatable"] == 25.0
        assert data["nodes"][0]["metrics"]["memoryPercentOfAllocatable"] == 25.0
