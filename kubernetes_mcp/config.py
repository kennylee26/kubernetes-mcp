"""Connection configuration parsing and registry."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

VALID_MODES = ("kuboard", "token", "kubeconfig")


def _env_bool(value: Any, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class ConnectionConfig:
    name: str
    mode: str
    url: str = ""
    server: str = ""
    cluster: str = ""
    token: str = ""
    username: str = ""
    password: str = ""
    kubeconfig_path: str = ""
    kube_context: str = ""
    insecure_skip_tls_verify: bool = False
    read_only: bool = True
    default_namespace: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def endpoint(self) -> str:
        return self.url if self.mode == "kuboard" else self.server

    def public_info(self, is_default: bool = False) -> dict[str, Any]:
        """Return connection metadata without any credentials."""
        return {
            "name": self.name,
            "mode": self.mode,
            "url": self.url if self.mode == "kuboard" else None,
            "server": self.server if self.mode != "kuboard" else None,
            "cluster": self.cluster or None,
            "readOnly": self.read_only,
            "defaultNamespace": self.default_namespace or None,
            "default": is_default,
        }


def parse_connection(name: str, data: dict[str, Any]) -> ConnectionConfig:
    if not isinstance(data, dict):
        raise ValueError(f"Connection '{name}' configuration must be a JSON object")

    mode = data.get("mode")
    if not mode:
        if data.get("url"):
            mode = "kuboard"
        elif data.get("kubeconfigPath"):
            mode = "kubeconfig"
        else:
            mode = "token"
    mode = str(mode).lower()
    if mode not in VALID_MODES:
        raise ValueError(
            f"Connection '{name}' has unsupported mode '{mode}', expected one of {VALID_MODES}"
        )

    url = str(data.get("url") or "").rstrip("/")
    server = str(data.get("server") or "").rstrip("/")
    token = str(data.get("token") or "")
    username = str(data.get("username") or "")
    password = str(data.get("password") or "")
    kubeconfig_path = str(data.get("kubeconfigPath") or "")

    if mode == "kuboard":
        if not url or not data.get("cluster"):
            raise ValueError(
                f"Kuboard connection '{name}' requires 'url' and 'cluster'"
            )
        if not token and not (username and password):
            raise ValueError(
                f"Kuboard connection '{name}' requires 'token' or 'username' + 'password'"
            )
    elif mode == "token":
        if not server or not token:
            raise ValueError(
                f"Token connection '{name}' requires 'server' and 'token'"
            )
    elif mode == "kubeconfig":
        if not kubeconfig_path:
            raise ValueError(
                f"Kubeconfig connection '{name}' requires 'kubeconfigPath'"
            )

    return ConnectionConfig(
        name=name,
        mode=mode,
        url=url,
        server=server,
        cluster=str(data.get("cluster") or ""),
        token=token,
        username=username,
        password=password,
        kubeconfig_path=kubeconfig_path,
        kube_context=str(data.get("kubeContext") or ""),
        insecure_skip_tls_verify=_env_bool(data.get("insecureSkipTlsVerify"), False),
        read_only=_env_bool(data.get("readOnly"), True),
        default_namespace=str(data.get("defaultNamespace") or ""),
        raw=data,
    )


def _connections_from_mapping(payload: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(payload, dict):
        raise ValueError("Kubernetes connection configuration must be a JSON object")
    conns = payload.get("connections")
    if isinstance(conns, dict):
        return conns
    # Ignore non-connection top-level metadata keys if a wrapper was used.
    return {k: v for k, v in payload.items() if isinstance(v, dict)}


def load_connections(env: dict[str, str] | None = None) -> tuple[dict[str, ConnectionConfig], str]:
    """Load connections from KUBERNETES_CONFIG / KUBERNETES_CONNECTIONS or single-connection env vars.

    Returns (connections, default_connection_name).
    """
    env = env if env is not None else dict(os.environ)
    default_override = env.get("KUBERNETES_DEFAULT_CONNECTION", "").strip()
    raw_map: dict[str, dict[str, Any]] = {}
    default_from_file = ""

    config_path = env.get("KUBERNETES_CONFIG", "").strip()
    if config_path:
        with open(config_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if isinstance(payload, dict) and payload.get("defaultConnection"):
            default_from_file = str(payload["defaultConnection"])
        raw_map = _connections_from_mapping(payload)
    elif env.get("KUBERNETES_CONNECTIONS", "").strip():
        raw_map = _connections_from_mapping(json.loads(env["KUBERNETES_CONNECTIONS"]))

    if raw_map:
        conns = {name: parse_connection(name, data) for name, data in raw_map.items()}
        if not conns:
            raise ValueError("Kubernetes connection configuration is empty")
        default_name = default_override or default_from_file or next(iter(conns))
        if default_name not in conns:
            raise ValueError(
                f"Default connection '{default_name}' not found in configured connections: {', '.join(conns)}"
            )
        return conns, default_name

    # Single-connection fallback.
    read_only_default = _env_bool(env.get("KUBERNETES_READ_ONLY"), True)
    fallback: dict[str, Any] | None = None
    if env.get("KUBOARD_URL"):
        fallback = {
            "mode": "kuboard",
            "url": env["KUBOARD_URL"],
            "cluster": env.get("KUBOARD_CLUSTER", ""),
            "token": env.get("KUBOARD_TOKEN", ""),
            "username": env.get("KUBOARD_USERNAME", ""),
            "password": env.get("KUBOARD_PASSWORD", ""),
            "insecureSkipTlsVerify": _env_bool(env.get("KUBERNETES_INSECURE_SKIP_TLS_VERIFY"), False),
            "readOnly": read_only_default,
            "defaultNamespace": env.get("KUBERNETES_DEFAULT_NAMESPACE", env.get("KUBOARD_NAMESPACE", "")),
        }
    elif env.get("KUBERNETES_SERVER"):
        fallback = {
            "mode": "token",
            "server": env["KUBERNETES_SERVER"],
            "token": env.get("KUBERNETES_TOKEN", ""),
            "insecureSkipTlsVerify": _env_bool(env.get("KUBERNETES_INSECURE_SKIP_TLS_VERIFY"), False),
            "readOnly": read_only_default,
            "defaultNamespace": env.get("KUBERNETES_DEFAULT_NAMESPACE", ""),
        }
    elif env.get("KUBERNETES_KUBECONFIG"):
        fallback = {
            "mode": "kubeconfig",
            "kubeconfigPath": env["KUBERNETES_KUBECONFIG"],
            "kubeContext": env.get("KUBERNETES_CONTEXT", ""),
            "insecureSkipTlsVerify": _env_bool(env.get("KUBERNETES_INSECURE_SKIP_TLS_VERIFY"), False),
            "readOnly": read_only_default,
            "defaultNamespace": env.get("KUBERNETES_DEFAULT_NAMESPACE", ""),
        }

    if fallback is None:
        # Unconfigured placeholder: allow MCP initialize/tools/list before a real
        # cluster config is injected; any tool call fails with a connection error.
        fallback = {
            "mode": "token",
            "server": "https://127.0.0.1:6443",
            "token": "placeholder",
            "readOnly": True,
            "defaultNamespace": "default",
        }

    name = default_override or "default"
    return {name: parse_connection(name, fallback)}, name


class ConnectionRegistry:
    """Holds connection configs and the currently selected connection."""

    def __init__(self, connections: dict[str, ConnectionConfig], default_name: str):
        self.connections = connections
        self.default_name = default_name
        self.current_name = default_name

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "ConnectionRegistry":
        conns, default_name = load_connections(env)
        return cls(conns, default_name)

    def get(self, name: str | None = None) -> ConnectionConfig:
        target = (name or "").strip() or self.current_name or self.default_name
        if target not in self.connections:
            available = ", ".join(sorted(self.connections))
            raise KeyError(f"Unknown connection '{target}'. Available connections: {available}")
        return self.connections[target]

    def use(self, name: str) -> ConnectionConfig:
        cfg = self.get(name)
        self.current_name = cfg.name
        return cfg

    def list_public(self) -> list[dict[str, Any]]:
        return [
            cfg.public_info(is_default=(cfg.name == (self.current_name or self.default_name)))
            for cfg in self.connections.values()
        ]
