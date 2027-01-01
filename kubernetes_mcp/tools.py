"""MCP tool implementations and output formatting."""

from __future__ import annotations

import datetime as dt
import functools
import json
import re
from typing import Any, Callable

from mcp.server.fastmcp.exceptions import ToolError

from .client import K8sClientError, KubernetesClient
from .config import ConnectionRegistry

SENSITIVE_ENV_RE = re.compile(r"PASSWORD|PASSWD|SECRET|TOKEN|KEY", re.IGNORECASE)

def _handle_errors(fn: Callable) -> Callable:
    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except ToolError:
            raise
        except (K8sClientError, KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from None

    return wrapper


def _resolve_namespace(cfg: Any, namespace: str | None, all_namespaces: bool = False) -> str:
    if all_namespaces or (namespace is not None and namespace.strip() == ""):
        return ""
    ns = (namespace if namespace is not None else "").strip() or (cfg.default_namespace or "").strip()
    return ns


def _ns_path(prefix: str, ns: str, suffix: str) -> str:
    if ns:
        return f"{prefix}/namespaces/{ns}/{suffix}"
    return f"{prefix}/{suffix}"


def _MEM_UNITS_BYTES(unit: str) -> float:
    return {
        "n": 1 / 1024**3,
        "u": 1 / 1024**2,
        "m": 1 / 1024,
        "Ki": 1024,
        "Mi": 1024**2,
        "Gi": 1024**3,
        "Ti": 1024**4,
        "k": 1000,
        "K": 1000,
        "M": 1000**2,
        "G": 1000**3,
        "T": 1000**4,
    }.get(unit, 1)


def memory_mib(val: str | None) -> float:
    """Convert a Kubernetes memory quantity to MiB."""
    if not val:
        return 0.0
    m = re.match(r"^([0-9.]+)([a-zA-Z]*)$", str(val).strip())
    if not m:
        return 0.0
    num = float(m.group(1))
    return num * _MEM_UNITS_BYTES(m.group(2)) / (1024**2)


def cpu_cores(val: str | None) -> float:
    """Convert a Kubernetes CPU quantity to cores."""
    if not val:
        return 0.0
    m = re.match(r"^([0-9.]+)([a-zA-Z]*)$", str(val).strip())
    if not m:
        return 0.0
    num = float(m.group(1))
    unit = m.group(2)
    return {
        "": num,
        "n": num / 1e9,
        "u": num / 1e6,
        "m": num / 1e3,
    }.get(unit, num)


def sanitize_env(env: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in env or []:
        name = item.get("name", "")
        entry: dict[str, Any] = {"name": name}
        vf = item.get("valueFrom")
        if vf is not None:
            if "secretKeyRef" in vf:
                sr = vf["secretKeyRef"] or {}
                entry["valueFrom"] = {
                    "secretKeyRef": {"name": sr.get("name"), "key": sr.get("key")}
                }
            else:
                entry["valueFrom"] = vf
        elif "value" in item:
            entry["value"] = "***" if SENSITIVE_ENV_RE.search(name) else item.get("value")
        result.append(entry)
    return result


def summarize_pod(pod: dict[str, Any]) -> dict[str, Any]:
    meta = pod.get("metadata", {}) or {}
    spec = pod.get("spec", {}) or {}
    status = pod.get("status", {}) or {}
    cs = status.get("containerStatuses") or []
    containers_spec = spec.get("containers") or []
    total = len(cs) if cs else len(containers_spec)
    ready_count = sum(1 for c in cs if c.get("ready"))
    restarts = sum(int(c.get("restartCount") or 0) for c in cs)

    phase = status.get("phase", "Unknown")
    reason = ""
    if meta.get("deletionTimestamp"):
        reason = "Terminating"
    else:
        for c in list(status.get("initContainerStatuses") or []) + cs:
            waiting = (c.get("state") or {}).get("waiting")
            if waiting and waiting.get("reason"):
                reason = waiting["reason"]
                break
    status_text = reason or phase

    return {
        "namespace": meta.get("namespace", ""),
        "name": meta.get("name", ""),
        "status": status_text,
        "phase": phase,
        "ready": f"{ready_count}/{total}",
        "restarts": restarts,
        "containers": [c.get("name") for c in containers_spec],
        "images": [c.get("image") for c in containers_spec],
        "nodeName": spec.get("nodeName"),
        "startTime": status.get("startTime") or meta.get("creationTimestamp"),
        "podIP": status.get("podIP"),
    }


def _container_state(cs: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for stype in ("running", "waiting", "terminated"):
        st = (cs.get("state") or {}).get(stype)
        if st:
            out["state"] = stype
            if stype in ("waiting", "terminated") and st.get("reason"):
                out["reason"] = st["reason"]
            if st.get("message"):
                out["message"] = st["message"]
            if stype == "terminated":
                out["exitCode"] = st.get("exitCode")
                out["finishedAt"] = st.get("finishedAt")
            elif stype == "running":
                out["startedAt"] = st.get("startedAt")
    last_term = ((cs.get("lastState") or {}).get("terminated"))
    if last_term:
        out["lastTerminated"] = {
            k: last_term.get(k)
            for k in ("reason", "exitCode", "finishedAt", "startedAt")
            if last_term.get(k) is not None
        }
        if last_term.get("message"):
            out["lastTerminated"]["message"] = last_term["message"]
    return out


def summarize_pod_detail(pod: dict[str, Any]) -> dict[str, Any]:
    meta = pod.get("metadata", {}) or {}
    spec = pod.get("spec", {}) or {}
    status = pod.get("status", {}) or {}
    base = summarize_pod(pod)

    cs_map = {c.get("name"): c for c in (status.get("containerStatuses") or [])}
    containers: list[dict[str, Any]] = []
    for c in spec.get("containers") or []:
        name = c.get("name")
        st = cs_map.get(name, {})
        info: dict[str, Any] = {
            "name": name,
            "image": c.get("image"),
            "ready": st.get("ready", False),
            "restartCount": st.get("restartCount", 0),
            "resources": c.get("resources") or {},
        }
        info.update(_container_state(st) if st else {"state": "unknown"})
        containers.append(info)

    init_containers: list[dict[str, Any]] = []
    for c in spec.get("initContainers") or []:
        name = c.get("name")
        st = {x.get("name"): x for x in (status.get("initContainerStatuses") or [])}.get(name, {})
        info = {"name": name, "image": c.get("image"), "resources": c.get("resources") or {}}
        if st:
            info["ready"] = st.get("ready")
            info.update(_container_state(st))
        init_containers.append(info)

    conditions = [
        {
            k: cond.get(k)
            for k in ("type", "status", "reason", "message", "lastTransitionTime")
            if cond.get(k) is not None
        }
        for cond in (status.get("conditions") or [])
    ]

    return {
        **base,
        "qosClass": status.get("qosClass"),
        "conditions": conditions,
        "containers": containers,
        "initContainers": init_containers,
        "containerStatuses": [
            {
                "name": cs.get("name"),
                **_container_state(cs),
                "ready": cs.get("ready"),
                "restartCount": cs.get("restartCount", 0),
            }
            for cs in (status.get("containerStatuses") or [])
        ],
        "labels": meta.get("labels") or {},
    }


def summarize_deployment(dep: dict[str, Any]) -> dict[str, Any]:
    meta = dep.get("metadata", {}) or {}
    spec = dep.get("spec", {}) or {}
    status = dep.get("status", {}) or {}
    containers = (spec.get("template", {}).get("spec", {}) or {}).get("containers") or []
    strat = spec.get("strategy", {}) or {}
    strategy: dict[str, Any] = {"type": strat.get("type")}
    if strat.get("rollingUpdate"):
        strategy["rollingUpdate"] = strat["rollingUpdate"]
    return {
        "namespace": meta.get("namespace", ""),
        "name": meta.get("name", ""),
        "replicas": spec.get("replicas", 0),
        "readyReplicas": status.get("readyReplicas", 0),
        "availableReplicas": status.get("availableReplicas", 0),
        "updatedReplicas": status.get("updatedReplicas", 0),
        "strategy": strategy,
        "images": [c.get("image") for c in containers],
        "creationTimestamp": meta.get("creationTimestamp"),
    }


def deployment_detail(dep: dict[str, Any]) -> dict[str, Any]:
    meta = dep.get("metadata", {}) or {}
    spec = dep.get("spec", {}) or {}
    status = dep.get("status", {}) or {}
    summary = summarize_deployment(dep)
    summary.pop("images", None)
    containers = []
    for c in (spec.get("template", {}).get("spec", {}) or {}).get("containers") or []:
        containers.append(
            {
                "name": c.get("name"),
                "image": c.get("image"),
                "ports": c.get("ports") or [],
                "env": sanitize_env(c.get("env")),
                "resources": c.get("resources") or {},
            }
        )
    return {
        **summary,
        "strategy": spec.get("strategy") or {},
        "containers": containers,
        "selector": (spec.get("selector") or {}).get("matchLabels"),
        "labels": meta.get("labels") or {},
        "conditions": [
            {k: c.get(k) for k in ("type", "status", "reason", "message", "lastUpdateTime") if c.get(k) is not None}
            for c in (status.get("conditions") or [])
        ],
    }


def _extract_list(data: Any) -> tuple[list[Any], str | None]:
    if isinstance(data, dict):
        return data.get("items") or [], (data.get("metadata") or {}).get("continue") or None
    return [], None


def _event_timestamp(ev: dict[str, Any]) -> str:
    return (
        ev.get("lastTimestamp")
        or (ev.get("series") or {}).get("lastObservedTime")
        or ev.get("eventTime")
        or ev.get("firstTimestamp")
        or ""
    )


def register_tools(mcp: Any, registry: ConnectionRegistry, clients: dict[str, KubernetesClient]) -> None:
    async def get_client(connection: str | None = None) -> KubernetesClient:
        cfg = registry.get(connection)
        if cfg.name not in clients:
            clients[cfg.name] = KubernetesClient(cfg)
        return clients[cfg.name]

    @mcp.tool()
    @_handle_errors
    async def list_connections() -> str:
        """List configured Kubernetes/Kuboard connections (without credentials)."""
        return json.dumps(registry.list_public(), ensure_ascii=False, indent=2)

    @mcp.tool()
    @_handle_errors
    async def use_connection(connection: str) -> str:
        """Switch the current default connection used when `connection` is omitted."""
        cfg = registry.use(connection)
        return json.dumps(
            {"message": f"Switched to connection '{cfg.name}'", "connection": cfg.public_info(True)},
            ensure_ascii=False,
        )

    @mcp.tool()
    @_handle_errors
    async def list_namespaces(
        connection: str | None = None,
        limit: int = 200,
        continueToken: str | None = None,
    ) -> str:
        """List Kubernetes namespaces."""
        client = await get_client(connection)
        params: dict[str, Any] = {"limit": max(1, min(int(limit), 1000))}
        if continueToken:
            params["continue"] = continueToken
        data = await client.get("/api/v1/namespaces", params=params)
        items, cont = _extract_list(data)
        return json.dumps(
            {
                "namespaces": [it.get("metadata", {}).get("name") for it in items],
                "count": len(items),
                "continue": cont,
            },
            ensure_ascii=False,
        )

    @mcp.tool()
    @_handle_errors
    async def list_pods(
        namespace: str | None = None,
        connection: str | None = None,
        labelSelector: str | None = None,
        fieldSelector: str | None = None,
        limit: int = 100,
        allNamespaces: bool = False,
        continueToken: str | None = None,
    ) -> str:
        """List pods with concise status summary (supports labelSelector, fieldSelector and pagination)."""
        client = await get_client(connection)
        ns = _resolve_namespace(client.config, namespace, allNamespaces)
        path = _ns_path("/api/v1", ns, "pods")
        params: dict[str, Any] = {"limit": max(1, min(int(limit), 500)), "labelSelector": labelSelector, "fieldSelector": fieldSelector}
        if continueToken:
            params["continue"] = continueToken
        data = await client.get(path, params=params)
        items, cont = _extract_list(data)
        return json.dumps(
            {"namespace": ns or "<all>", "pods": [summarize_pod(i) for i in items], "count": len(items), "continue": cont},
            ensure_ascii=False,
        )

    @mcp.tool()
    @_handle_errors
    async def get_pod(
        name: str,
        namespace: str | None = None,
        connection: str | None = None,
    ) -> str:
        """Get detailed pod summary (container states, OOMKilled/crash reasons, resources, conditions)."""
        client = await get_client(connection)
        ns = _resolve_namespace(client.config, namespace)
        if not ns:
            raise ValueError("namespace is required for get_pod when the connection has no defaultNamespace")
        data = await client.get(_ns_path("/api/v1", ns, f"pods/{name}"))
        return json.dumps(summarize_pod_detail(data), ensure_ascii=False)

    @mcp.tool()
    @_handle_errors
    async def get_pod_logs(
        pod: str,
        namespace: str | None = None,
        connection: str | None = None,
        container: str | None = None,
        tailLines: int = 200,
        previous: bool = False,
        sinceSeconds: int | None = None,
    ) -> str:
        """Fetch plain-text container logs (tailLines 1..5000, supports previous and sinceSeconds)."""
        client = await get_client(connection)
        ns = _resolve_namespace(client.config, namespace)
        if not ns:
            raise ValueError("namespace is required for get_pod_logs when the connection has no defaultNamespace")
        tail = max(1, min(int(tailLines), 5000))
        params: dict[str, Any] = {"tailLines": tail, "previous": "true" if previous else "false"}
        if container:
            params["container"] = container
        if sinceSeconds is not None and int(sinceSeconds) > 0:
            params["sinceSeconds"] = int(sinceSeconds)
        text = await client.get(
            _ns_path("/api/v1", ns, f"pods/{pod}/log"),
            params=params,
            expect_text=True,
            timeout=30.0,
        )
        return text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)

    @mcp.tool()
    @_handle_errors
    async def list_deployments(
        namespace: str | None = None,
        connection: str | None = None,
        labelSelector: str | None = None,
        limit: int = 100,
        allNamespaces: bool = False,
    ) -> str:
        """List deployments with replicas and container images."""
        client = await get_client(connection)
        ns = _resolve_namespace(client.config, namespace, allNamespaces)
        path = _ns_path("/apis/apps/v1", ns, "deployments")
        params = {"limit": max(1, min(int(limit), 500)), "labelSelector": labelSelector}
        data = await client.get(path, params=params)
        items, cont = _extract_list(data)
        return json.dumps(
            {
                "namespace": ns or "<all>",
                "deployments": [summarize_deployment(i) for i in items],
                "count": len(items),
                "continue": cont,
            },
            ensure_ascii=False,
        )

    @mcp.tool()
    @_handle_errors
    async def get_deployment(
        name: str,
        namespace: str | None = None,
        connection: str | None = None,
    ) -> str:
        """Get deployment detail including containers, images and sanitized env vars."""
        client = await get_client(connection)
        ns = _resolve_namespace(client.config, namespace)
        if not ns:
            raise ValueError("namespace is required for get_deployment when the connection has no defaultNamespace")
        data = await client.get(_ns_path("/apis/apps/v1", ns, f"deployments/{name}"))
        return json.dumps(deployment_detail(data), ensure_ascii=False)

    @mcp.tool()
    @_handle_errors
    async def list_events(
        namespace: str | None = None,
        connection: str | None = None,
        type: str | None = None,
        limit: int = 50,
        allNamespaces: bool = False,
    ) -> str:
        """List events sorted by lastTimestamp descending (filter by type e.g. 'Warning')."""
        client = await get_client(connection)
        ns = _resolve_namespace(client.config, namespace, allNamespaces)
        path = _ns_path("/api/v1", ns, "events")
        # Fetch extra items when filtering by type so limit applies after filtering.
        fetch_limit = max(int(limit), int(limit) * 5) if type else int(limit)
        data = await client.get(path, params={"limit": max(1, min(fetch_limit, 500))})
        items, _ = _extract_list(data)
        if type:
            items = [ev for ev in items if str(ev.get("type", "")).lower() == type.lower()]
        items.sort(key=_event_timestamp, reverse=True)
        limit_int = max(1, int(limit))
        events = []
        for ev in items[:limit_int]:
            obj = ev.get("involvedObject") or {}
            kind, obj_name = obj.get("kind", ""), obj.get("name", "")
            events.append(
                {
                    "namespace": (ev.get("metadata") or {}).get("namespace", obj.get("namespace", "")),
                    "type": ev.get("type"),
                    "involvedObject": f"{kind}/{obj_name}".rstrip("/"),
                    "reason": ev.get("reason"),
                    "message": ev.get("message"),
                    "count": ev.get("count"),
                    "lastTimestamp": _event_timestamp(ev),
                }
            )
        return json.dumps(
            {"namespace": ns or "<all>", "events": events, "count": len(events)}, ensure_ascii=False
        )

    @mcp.tool()
    @_handle_errors
    async def list_services(
        namespace: str | None = None,
        connection: str | None = None,
        limit: int = 100,
        allNamespaces: bool = False,
    ) -> str:
        """List services with type, ClusterIP, NodePort and ports."""
        client = await get_client(connection)
        ns = _resolve_namespace(client.config, namespace, allNamespaces)
        path = _ns_path("/api/v1", ns, "services")
        data = await client.get(path, params={"limit": max(1, min(int(limit), 500))})
        items, _ = _extract_list(data)
        services = []
        for svc in items:
            spec = svc.get("spec") or {}
            meta = svc.get("metadata") or {}
            services.append(
                {
                    "namespace": meta.get("namespace", ""),
                    "name": meta.get("name", ""),
                    "type": spec.get("type"),
                    "clusterIP": spec.get("clusterIP"),
                    "ports": [
                        {
                            k: p[k]
                            for k in ("name", "port", "targetPort", "nodePort", "protocol")
                            if p.get(k) is not None
                        }
                        for p in (spec.get("ports") or [])
                    ],
                }
            )
        return json.dumps({"namespace": ns or "<all>", "services": services, "count": len(services)}, ensure_ascii=False)

    @mcp.tool()
    @_handle_errors
    async def list_nodes(
        connection: str | None = None,
        includeMetrics: bool = False,
    ) -> str:
        """List cluster nodes with Ready status, version and capacity/allocatable; optionally CPU/memory usage."""
        client = await get_client(connection)
        data = await client.get("/api/v1/nodes", params={"limit": 500})
        items, _ = _extract_list(data)
        nodes = []
        for node in items:
            meta = node.get("metadata") or {}
            status = node.get("status") or {}
            info = status.get("nodeInfo") or {}
            conds = {c.get("type"): c for c in (status.get("conditions") or [])}
            ready_cond = conds.get("Ready") or {}
            labels = meta.get("labels") or {}
            roles = [
                k.split("/", 1)[1] for k in labels
                if k.startswith("node-role.kubernetes.io/")
            ]
            nodes.append(
                {
                    "name": meta.get("name", ""),
                    "ready": ready_cond.get("status") == "True",
                    "conditions": [
                        {"type": c.get("type"), "status": c.get("status")}
                        for c in (status.get("conditions") or [])
                        if c.get("type") in ("Ready", "MemoryPressure", "DiskPressure", "PIDPressure")
                    ],
                    "roles": roles,
                    "version": info.get("kubeletVersion"),
                    "os": info.get("osImage"),
                    "architecture": info.get("architecture"),
                    "capacity": status.get("capacity") or {},
                    "allocatable": status.get("allocatable") or {},
                }
            )

        result: dict[str, Any] = {"nodes": nodes, "count": len(nodes)}
        if includeMetrics:
            try:
                mdata = await client.get("/apis/metrics.k8s.io/v1beta1/nodes", timeout=15.0)
            except K8sClientError as exc:
                result["metricsAvailable"] = False
                result["metricsMessage"] = f"Node metrics unavailable (metrics-server missing or error): {exc}"
                return json.dumps(result, ensure_ascii=False)

            mitems, _ = _extract_list(mdata)
            metrics_map = {m.get("metadata", {}).get("name"): m for m in mitems}
            result["metricsAvailable"] = True
            for n in nodes:
                m = metrics_map.get(n["name"]) or {}
                usage = m.get("usage") or {}
                cpu_used = cpu_cores(usage.get("cpu"))
                mem_used_mib = memory_mib(usage.get("memory"))
                alloc_cpu = cpu_cores((n["allocatable"] or {}).get("cpu"))
                alloc_mem_mib = memory_mib((n["allocatable"] or {}).get("memory"))
                n["metrics"] = {
                    "cpuUsed": usage.get("cpu"),
                    "cpuUsedCores": round(cpu_used, 4),
                    "cpuPercentOfAllocatable": round(cpu_used / alloc_cpu * 100, 1) if alloc_cpu else None,
                    "memoryUsed": usage.get("memory"),
                    "memoryUsedMiB": round(mem_used_mib, 1),
                    "memoryPercentOfAllocatable": round(mem_used_mib / alloc_mem_mib * 100, 1) if alloc_mem_mib else None,
                }
        return json.dumps(result, ensure_ascii=False)

    # ---- Write tools (enforced by connection.readOnly + HTTP GET guard) ----

    async def _write_guard(connection: str | None) -> KubernetesClient:
        client = await get_client(connection)
        if client.config.read_only:
            raise ToolError(
                f"Connection '{client.config.name}' is read-only; write operations are not allowed. "
                "Set readOnly to false in the connection config to enable write tools."
            )
        return client

    @mcp.tool()
    @_handle_errors
    async def restart_deployment(
        name: str,
        namespace: str | None = None,
        connection: str | None = None,
    ) -> str:
        """Trigger a rolling restart of a deployment (requires readOnly=false on the connection)."""
        client = await _write_guard(connection)
        ns = _resolve_namespace(client.config, namespace)
        if not ns:
            raise ValueError("namespace is required for restart_deployment")
        ts = dt.datetime.now(dt.timezone.utc).isoformat()
        body = {
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {"kubectl.kubernetes.io/restartedAt": ts}
                    }
                }
            }
        }
        data = await client.patch(
            _ns_path("/apis/apps/v1", ns, f"deployments/{name}"),
            body,
            "application/strategic-merge-patch+json",
        )
        return json.dumps(
            {"restarted": True, "namespace": ns, "name": name, "restartedAt": ts, "generation": (data.get("metadata") or {}).get("generation") if isinstance(data, dict) else None},
            ensure_ascii=False,
        )

    @mcp.tool()
    @_handle_errors
    async def scale_deployment(
        name: str,
        replicas: int,
        namespace: str | None = None,
        connection: str | None = None,
    ) -> str:
        """Scale a deployment to the specified replica count (requires readOnly=false)."""
        client = await _write_guard(connection)
        if int(replicas) < 0:
            raise ValueError("replicas must be >= 0")
        ns = _resolve_namespace(client.config, namespace)
        if not ns:
            raise ValueError("namespace is required for scale_deployment")
        body = {"spec": {"replicas": int(replicas)}}
        data = await client.patch(
            _ns_path("/apis/apps/v1", ns, f"deployments/{name}"),
            body,
            "application/strategic-merge-patch+json",
        )
        spec_rep = ((data.get("spec") or {}).get("replicas")) if isinstance(data, dict) else None
        return json.dumps(
            {"scaled": True, "namespace": ns, "name": name, "replicas": int(replicas), "currentSpecReplicas": spec_rep},
            ensure_ascii=False,
        )

    @mcp.tool()
    @_handle_errors
    async def delete_pod(
        name: str,
        namespace: str | None = None,
        connection: str | None = None,
    ) -> str:
        """Delete a pod so its controller recreates it (requires readOnly=false)."""
        client = await _write_guard(connection)
        ns = _resolve_namespace(client.config, namespace)
        if not ns:
            raise ValueError("namespace is required for delete_pod")
        await client.delete(_ns_path("/api/v1", ns, f"pods/{name}"))
        return json.dumps({"deleted": True, "namespace": ns, "name": name}, ensure_ascii=False)
