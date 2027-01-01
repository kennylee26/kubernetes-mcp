"""Unit tests for connection configuration."""

import json

import pytest

from kubernetes_mcp.config import ConnectionRegistry, load_connections


def test_multi_connection_parsing_and_default():
    env = {
        "KUBERNETES_CONNECTIONS": json.dumps({
            "kuboard-test": {
                "mode": "kuboard",
                "url": "http://kuboard.example:8080/",
                "cluster": "test-cluster",
                "token": "jwt-secret",
                "readOnly": True,
                "defaultNamespace": "app",
            },
            "cce-prod": {
                "mode": "token",
                "server": "https://cce.example:6443",
                "token": "k8s-token",
                "insecureSkipTlsVerify": True,
                "readOnly": True,
            },
        }),
        "KUBERNETES_DEFAULT_CONNECTION": "cce-prod",
    }
    conns, default = load_connections(env)
    assert default == "cce-prod"
    assert conns["kuboard-test"].url == "http://kuboard.example:8080"
    assert conns["kuboard-test"].cluster == "test-cluster"
    assert conns["kuboard-test"].default_namespace == "app"
    assert conns["kuboard-test"].read_only is True
    assert conns["cce-prod"].insecure_skip_tls_verify is True

    reg = ConnectionRegistry(conns, default)
    pub = reg.list_public()
    raw = json.dumps(pub)
    assert "jwt-secret" not in raw and "k8s-token" not in raw
    for item in pub:
        assert "token" not in item and "password" not in item


def test_default_is_first_connection_when_not_specified():
    env = {
        "KUBERNETES_CONNECTIONS": json.dumps({
            "first": {"mode": "token", "server": "https://k1:6443", "token": "t1"},
            "second": {"mode": "token", "server": "https://k2:6443", "token": "t2"},
        })
    }
    conns, default = load_connections(env)
    assert default == "first"
    assert conns["first"].read_only is True  # default read-only true


def test_single_connection_fallback_kuboard_and_token():
    env_k = {
        "KUBOARD_URL": "http://kuboard:8080",
        "KUBOARD_CLUSTER": "c1",
        "KUBOARD_TOKEN": "jwt",
        "KUBERNETES_READ_ONLY": "false",
    }
    conns, default = load_connections(env_k)
    assert default == "default"
    assert conns["default"].mode == "kuboard"
    assert conns["default"].read_only is False

    env_t = {
        "KUBERNETES_SERVER": "https://127.0.0.1:6443",
        "KUBERNETES_TOKEN": "tok",
        "KUBERNETES_INSECURE_SKIP_TLS_VERIFY": "true",
    }
    conns2, _ = load_connections(env_t)
    assert conns2["default"].mode == "token"
    assert conns2["default"].read_only is True
    assert conns2["default"].insecure_skip_tls_verify is True


def test_kubernetes_config_file(tmp_path):
    cfg_file = tmp_path / "conns.json"
    cfg_file.write_text(json.dumps({
        "defaultConnection": "c2",
        "connections": {
            "c1": {"mode": "token", "server": "https://a:6443", "token": "a"},
            "c2": {"mode": "token", "server": "https://b:6443", "token": "b"},
        },
    }))
    conns, default = load_connections({"KUBERNETES_CONFIG": str(cfg_file)})
    assert default == "c2" and set(conns) == {"c1", "c2"}


def test_invalid_default_connection_raises():
    env = {
        "KUBERNETES_CONNECTIONS": json.dumps({
            "a": {"mode": "token", "server": "https://a:6443", "token": "a"},
        }),
        "KUBERNETES_DEFAULT_CONNECTION": "missing",
    }
    with pytest.raises(ValueError):
        load_connections(env)
