# kubernetes-mcp

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)
[![MCP](https://img.shields.io/badge/MCP-Compatible-blue.svg)](https://modelcontextprotocol.io/)
[![Docker Image](https://img.shields.io/badge/ACR-registry.cn--shenzhen.aliyuncs.com-orange.svg)](https://cr.console.aliyun.com/)

同时兼容 Kuboard v3 与标准 Kubernetes / 华为云 CCE 的多集群 MCP Server：Kuboard 走 cookie `/k8s-api` 透传（支持 token 与 SSO 自动登录），CCE/标准集群支持 Bearer token 与 kubeconfig；只读连接在 HTTP 底层强制只发 GET。

## 相关项目

- [docker-mcp](https://gitee.com/kennylee/docker-mcp)：本项目的 Docker 镜像构建与发布（阿里云 ACR，含 `latest` 与固定版本 tag）。
- 其它多连接 MCP：MySQL、MongoDB、Redis、Nacos、Elasticsearch、PostgreSQL、Kafka、GitLab、Nexus 等，见 [docker-mcp 镜像索引](https://gitee.com/kennylee/docker-mcp/blob/main/IMAGES.md)。

---

自建多连接 Kubernetes MCP Server（Python 3.12 + FastMCP，stdio 传输），同时支持：

- **Kuboard v3**：通过 Kuboard 的 K8s 透传代理 `/k8s-api/<cluster>/...` 管理集群（适合集群网段不可直连、需要经 Kuboard 中转的环境）。
- **标准 Kubernetes API / 华为云 CCE**：直连 API Server（Bearer Token 或挂载 kubeconfig 证书/Token），支持 CCE。

默认**只读（`readOnly: true`）**，底层 HTTP 层强制只允许 `GET` 请求；只有显式声明 `readOnly: false` 的连接才允许重启 Deployment、扩缩容和删除 Pod。本服务**不提供** `exec` 命令执行与 `port-forward`。

## 模式说明

### 1. Kuboard v3（`mode: "kuboard"`）

- 请求路径：所有 K8s API 路径自动加上 `/k8s-api/<cluster>` 前缀。例如 `list_pods` 请求 `GET <url>/k8s-api/<cluster>/api/v1/namespaces/<ns>/pods`。
- **认证方式 A：`token`（推荐）**
  - 值为 Kuboard 登录后签发的 `KuboardToken`（JWT），请求时通过 `Cookie: KuboardToken=<token>` 透传。
  - 获取方式：浏览器登录 Kuboard 后，从浏览器开发者工具（Application → Cookies）中复制 `KuboardToken` 的值（JWT 字符串）。注意不要用会输出额外字符的命令行工具包装取值，纯 JWT 形如 `eyJ...`。
  - **有效期 7 天**：过期后 Kuboard 会返回 303 重定向到 `/login`，服务会将其识别为 token 失效并返回明确提示（`isError=true`），需要重新获取并更新配置中的 `token`。
- **认证方式 B：`username` + `password`（可选）**
  - 使用 `httpx` 纯 HTTP 跟随重定向完成 Kuboard SSO 登录：`GET /login` → SSO 登录页 → 解析 HTML `<form>` 与隐藏字段 → `POST` 登录表单 → 跟随回调从 Cookie 中取得 `KuboardToken`。
  - token 缓存在内存中；收到 303/401 时自动重新登录一次再重试请求。
  - 若遇到 SSO 页面结构异常、验证码或二次认证导致解析失败，错误信息会提示改用 `token` 直连方式。

### 2. 标准 Kubernetes / CCE

- **`mode: "token"`**：配置 `server`（如 `https://cce.example:6443`）与 `token`（K8s ServiceAccount / IAM Bearer Token），请求头携带 `Authorization: Bearer <token>`，访问 `/api/v1/...`、`/apis/apps/v1/...`。
- **`mode: "kubeconfig"`**（可选）：配置 `kubeconfigPath`（容器内挂载路径）及可选 `kubeContext`，解析 kubeconfig 中的 server、CA 证书（`certificate-authority-data` / `insecure-skip-tls-verify`）、Token 或客户端证书（`client-certificate-data` / `client-key-data`），并读取 context 默认 namespace。
- **TLS 校验**：默认校验证书；`insecureSkipTlsVerify: true` 时跳过校验（自签证书内网环境可用）。

## 连接配置

### 多连接方式（推荐）

环境变量 `KUBERNETES_CONNECTIONS` 为 JSON 对象（key 为连接名）：

```json
{
  "kuboard-test": {
    "mode": "kuboard",
    "url": "http://kuboard.example:8080",
    "cluster": "cluster-name",
    "token": "<your-kuboard-jwt>",
    "readOnly": true,
    "defaultNamespace": "default"
  },
  "cce-prod": {
    "mode": "token",
    "server": "https://cce.example:6443",
    "token": "<your-k8s-token>",
    "insecureSkipTlsVerify": true,
    "readOnly": true
  },
  "kuboard-sso": {
    "mode": "kuboard",
    "url": "http://kuboard.example:8080",
    "cluster": "cluster-name",
    "username": "<your-username>",
    "password": "<your-password>",
    "readOnly": false
  },
  "cce-kubeconfig": {
    "mode": "kubeconfig",
    "kubeconfigPath": "/config/kubeconfig",
    "kubeContext": "<optional-context-name>",
    "readOnly": true
  }
}
```

- `KUBERNETES_DEFAULT_CONNECTION`：默认连接名；未设置时取第一个连接。
- `KUBERNETES_CONFIG`：指向一个 JSON 文件路径（内容与 `KUBERNETES_CONNECTIONS` 相同；也可包成 `{"defaultConnection": "...", "connections": {...}}`）。设置了 `KUBERNETES_CONFIG` 时优先于 `KUBERNETES_CONNECTIONS`。
- 连接配置字段：
  - `mode`：`kuboard` / `token` / `kubeconfig`（省略时按 `url` / `kubeconfigPath` 推断）
  - `readOnly`：**默认 `true`**。为 `true` 时写工具直接拒绝（`isError=true`，消息含 `read-only` 与连接名），且底层客户端拒绝任何非 `GET` 请求。
  - `defaultNamespace`：连接默认命名空间。调用工具时 `namespace` 优先；未传 `namespace` 时使用 `defaultNamespace`；两者均为空（或 `allNamespaces: true`）时走集群级接口（如 `/api/v1/pods`）跨命名空间查询。
  - `insecureSkipTlsVerify`：默认 `false`。

### 单连接环境变量回退

未设置 `KUBERNETES_CONNECTIONS` / `KUBERNETES_CONFIG` 时，自动从单连接环境变量构建名为 `default` 的连接：

| 场景 | 环境变量 |
|---|---|
| Kuboard | `KUBOARD_URL`（必填）、`KUBOARD_CLUSTER`、`KUBOARD_TOKEN` 或 `KUBOARD_USERNAME` + `KUBOARD_PASSWORD` |
| 标准 K8s Bearer Token | `KUBERNETES_SERVER`（必填）、`KUBERNETES_TOKEN` |
| kubeconfig | `KUBERNETES_KUBECONFIG`（路径）、`KUBERNETES_CONTEXT`（可选） |

通用变量：`KUBERNETES_READ_ONLY`（**默认 `"true"`**）、`KUBERNETES_DEFAULT_NAMESPACE`、`KUBERNETES_INSECURE_SKIP_TLS_VERIFY`。

## Docker 运行

镜像使用非 root 用户（UID 10001）运行，默认 ENTRYPOINT 为 `python -m kubernetes_mcp.server`（stdio）。

```bash
docker build -t <your-registry>/kubernetes-mcp:latest .

docker run -i --rm \
  -e KUBERNETES_CONNECTIONS='{"kuboard-test":{"mode":"kuboard","url":"http://host.docker.internal:8080","cluster":"my-cluster","token":"<your-token>","readOnly":true}}' \
  registry.cn-shenzhen.aliyuncs.com/kennylee/kubernetes-mcp:latest
```

挂载 kubeconfig 示例：

```bash
docker run -i --rm \
  -v "$HOME/.kube/config:/config/kubeconfig:ro" \
  -e KUBERNETES_KUBECONFIG=/config/kubeconfig \
  -e KUBERNETES_READ_ONLY=true \
  <image>
```

## 工具清单

所有业务工具均接受可选参数 `connection`（连接名，不传用当前默认连接）；namespace 级工具的 `namespace` 规则见上文。

### 连接管理

| 工具 | 参数 | 说明 |
|---|---|---|
| `list_connections` | 无 | 列出连接（name、mode、url/server、cluster、readOnly、defaultNamespace、default），**绝不返回 token/password** |
| `use_connection` | `connection`（必填） | 切换当前默认连接 |

### 只读工具（始终开放）

| 工具 | 主要参数 | 说明 |
|---|---|---|
| `list_namespaces` | `limit`（默认 200）、`continueToken` | 列出命名空间 |
| `list_pods` | `namespace`、`labelSelector`、`fieldSelector`、`limit`（默认 100）、`allNamespaces`、`continueToken` | Pod 摘要：namespace/name/status/phase/ready（如 `1/1`）/restarts/containers/images/nodeName/startTime/podIP |
| `get_pod` | `name`（必填）、`namespace` | 容器状态（含 `OOMKilled` 等 lastTerminated 原因、退出码）、resources requests/limits、conditions、initContainers |
| `get_pod_logs` | `pod`（必填）、`namespace`、`container`、`tailLines`（默认 200，上限 5000）、`previous`（默认 false）、`sinceSeconds` | 直接返回纯文本容器日志 |
| `list_deployments` | `namespace`、`labelSelector`、`limit`、`allNamespaces` | 镜像列表、replicas/readyReplicas/availableReplicas/updatedReplicas、strategy |
| `get_deployment` | `name`（必填）、`namespace` | 副本状态、strategy、containers（镜像/ports/env/resources）；`secretKeyRef` 只显示引用名；名字含 `PASSWORD`/`PASSWD`/`SECRET`/`TOKEN`/`KEY` 的明文 env value 脱敏为 `***` |
| `list_events` | `namespace`、`type`（如 `Warning`）、`limit`（默认 50）、`allNamespaces` | 按 `lastTimestamp` 倒序返回 involvedObject/reason/message/count/lastTimestamp |
| `list_services` | `namespace`、`limit`、`allNamespaces` | 类型、ClusterIP、ports（含 nodePort） |
| `list_nodes` | `includeMetrics`（默认 false） | Ready 状态、kubelet 版本、OS、roles、capacity/allocatable；`includeMetrics=true` 时附带 metrics.k8s.io CPU/内存使用率，无 metrics-server 时优雅降级（`metricsAvailable: false`） |

### 写工具（仅 `readOnly: false` 的连接可用）

| 工具 | 参数 | 说明 |
|---|---|---|
| `restart_deployment` | `name`、`namespace` | PATCH `spec.template.metadata.annotations["kubectl.kubernetes.io/restartedAt"]`（`application/strategic-merge-patch+json`）触发滚动重启 |
| `scale_deployment` | `name`、`replicas`、`namespace` | PATCH `spec.replicas` |
| `delete_pod` | `name`、`namespace` | DELETE Pod，交由控制器重建 |

> 安全设计：写拦截分两层——工具入口检查 `readOnly` 返回友好 `isError`；底层 HTTP 封装在 `readOnly=True` 时强制只允许 `GET`，即使直接调用底层客户端的非 GET 方法也不会发出网络请求。Kuboard 代理不支持 portforward 子资源，本服务亦不实现 port-forward 和 exec。

## 本地测试

```bash
pip install -r requirements.txt pytest pytest-asyncio respx
python -m pytest tests/ -q
```

---

## License

[MIT](./LICENSE) © Kenny小狼

欢迎提交 Issue 与 Pull Request，共同完善多环境、只读安全的 MCP 工具生态。
