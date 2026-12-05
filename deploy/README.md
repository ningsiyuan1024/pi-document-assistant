# 部署（Docker / Kubernetes / Helm）

## 目录结构

```
deploy/
├── README.md
├── k8s/                     # 原生 K8s 清单
│   ├── namespace.yaml
│   ├── secrets.yaml.example
│   ├── mongodb.yaml
│   ├── redis.yaml
│   ├── backend.yaml         # Orchestrator + API（全局服务，HPA）
│   ├── loop-engine.yaml     # Loop Engine（独立后台 Worker）
│   ├── dept-agent.yaml      # 部门 Agent（模板化示例）
│   ├── ingress.yaml
│   ├── monitoring.yaml      # Prometheus / Grafana
│   ├── prometheus-adapter.yaml # 部门 Agent 自定义 HPA 指标
│   └── uploads-pvc.yaml     # backend/worker 共享上传文件
└── helm/
    └── wenshu/              # Helm Chart（模板化部署新部门 Agent）
        ├── Chart.yaml
        ├── values.yaml
        └── templates/
```

## 1. Docker（本地，推荐）

见项目根目录 `docker-compose.yml` 与根 `README.md`。

## 2. Kubernetes 原生部署

```bash
kubectl apply -f deploy/k8s/namespace.yaml
# 先创建 secret（复制样例并填真实密钥）
cp deploy/k8s/secrets.yaml.example deploy/k8s/secrets.yaml
kubectl apply -f deploy/k8s/secrets.yaml
kubectl apply -f deploy/k8s/mongodb.yaml
kubectl apply -f deploy/k8s/redis.yaml
kubectl apply -f deploy/k8s/uploads-pvc.yaml
kubectl apply -f deploy/k8s/backend.yaml
kubectl apply -f deploy/k8s/loop-engine.yaml
kubectl apply -f deploy/k8s/dept-agent.yaml
kubectl apply -f deploy/k8s/monitoring.yaml
kubectl apply -f deploy/k8s/prometheus-adapter.yaml
kubectl apply -f deploy/k8s/ingress.yaml
```

## 3. Helm 部署

在目标命名空间准备可访问的 MongoDB、Redis、支持 ReadWriteMany 的存储类，以及名为 `wenshu-runtime` 的 Secret。Secret 需要 `AUTH_SECRET`、`INTERNAL_API_TOKEN`、`MONGODB_URI`、`REDIS_ADDR` 四个键。把自己构建并推送的后端镜像填入 values 文件的 `image.repository` 和 `image.tag`。默认使用离线哈希向量，首次管理员账号由运营者按部署指南初始化。[账号与初始化](../docs/deployment.md)

```sh
helm template policy deploy/helm/wenshu -f environment.yaml
helm upgrade --install policy deploy/helm/wenshu -n wenshu -f environment.yaml
```

在 `environment.yaml` 中设置 `departments` 数组，每项包含 `id`、`name`、`minReplicas`、`maxReplicas` 和 `resources`。升级时提供完整数组。每个部门对应独立 Service、Deployment 与 HPA；主服务从同一 release 的地址模板调用它们。v0.2 chart 将 Pi 和部门服务名纳入 release 名称，升级旧部署时需切换服务地址和监控选择器。

使用模型运行时需提供 Pi 镜像、设置 `piAgent.enabled=true`，并在同一 Secret 里配置 `DEEPSEEK_API_KEY`。选择 Milvus 时，后端镜像需含 Milvus 客户端，设置 `model.vectorBackend=milvus` 和共享服务地址 `model.milvusUri`；若启用鉴权，在 Secret 中加入 `MILVUS_TOKEN`。

## 4. 高并发设计（对应技术方案 7.3）

| 设计点 | K8s 实现 |
|---|---|
| 部门级隔离 | 每部门独立 Deployment + HPA，Pod 反亲和 |
| 弹性伸缩 | HPA 经 Prometheus Adapter 按部门 Agent 在途请求数扩缩，热门部门 maxReplicas=20 |
| 限流降级 | Ingress/Gateway 层限流；LLM 失败降级 FAQ/原文检索 |
| 可观测性 | Prometheus（`/metrics`）+ Grafana |

`uploads-pvc.yaml` 需要集群支持 `ReadWriteMany`。部署后确认自定义指标与 HPA：

```bash
kubectl get --raw /apis/custom.metrics.k8s.io/v1beta1 | grep wenshu_dept_agent_inflight
kubectl get hpa -n wenshu
```

1→20 Pod 的负载验证命令和通过阈值见 `../loadtest/README.md`。

## 5. 镜像构建

```bash
# 后端
docker build -t school-doc-agent:v1.0 -f ../backend/Dockerfile ../backend
# 前端
docker build -t school-doc-web:v1.0 ../web
```

## 6. pi Agent Runtime + Next.js 前端

Python 负责控制平面，pi 负责统一概率性 Agent 执行。服务拓扑为：

| 服务 | 清单/构建 |
|---|---|
| Python 后端 | `backend.yaml` + `../backend/Dockerfile` |
| pi Agent Runtime（Node/TS） | `pi-agent.yaml` + `../services/pi-agent/Dockerfile` |
| Next.js 前端 | `../web/Dockerfile` |

本地全栈一键启动见根 `docker-compose.yml`（已包含 mongodb/redis/backend/pi-agent/web）。
Helm 默认使用本地离线模式。配置模型、内部 Token 和 `piAgent.enabled=true` 后，Python 可以将模型任务交给 Pi 服务。所有 Pi 执行接口要求内部 Token。
