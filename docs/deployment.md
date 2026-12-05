# 部署指南

## 启动本机实例

在仓库根目录运行以下命令。需要支持 `up --wait` 的 Docker Compose v2 或更新版本。首次构建需要联网下载基础镜像和依赖。

```sh
cp .env.example .env
docker compose config --quiet
docker compose up --build -d --wait
docker compose exec backend python -m scripts.ingest_department_files --base /kit --dept-id support
```

PowerShell 可以用 `Copy-Item .env.example .env` 创建配置。默认资料目录含两份虚构产品手册。导入完成后打开 [Web 界面](http://localhost:8080)，用 `student / student123` 登录，问“Demo-A10 随机附带的电池是什么型号？”。原文应包含 `Cell-28`，来源为 `Demo-A10.html`。此配置使用哈希向量与原文摘录，模型密钥可留空。

Web 和 API 仅绑定宿主机回环地址。浏览器通过 Web 代理访问 API。数据库、Redis 和 Pi 仅在 Compose 网络内监听。可通过 [API 文档](http://localhost:8000/docs) 调试接口，通过[就绪探针](http://localhost:8000/readyz) 检查后端。

## 换成自己的资料

1. 将文档放到同一个目录的顶层。支持 PDF、DOCX、Markdown、HTML 和 TXT。
2. 在 `.env` 设置 `DOCUMENTS_DIR` 为该目录。相对路径从仓库根目录计算，Windows 绝对路径可用 `C:/data/manuals`。后端和 Worker 都以只读方式将目录挂到 `/kit`。
3. 需要按型号或版本限定文档时，把 `applicability.json` 放到资料目录，并设置 `DOCUMENT_APPLICABILITY_PATH=/kit/applicability.json`。绑定中的 `department` 必须与导入的 `--dept-id` 一致，`file_name` 必须与原文件名一致。普通资料库将 `DOCUMENT_APPLICABILITY_PATH` 留空。[清单示例](../backend/evaluation/manuals/applicability.json)
4. 重新创建服务以加载配置，再导入文件。下面以部门 `support` 为例。

```sh
docker compose up -d --force-recreate --wait backend worker
docker compose exec backend python -m scripts.ingest_department_files --base /kit --dept-id support
```

导入会在部门不存在时创建部门。同一部门的相同内容再次导入时显示 `[skip]`。同名文件内容更新后，索引器保留新版本并归档旧版本。移走宿主机文件后，数据库仍保留历史资料。需要停用的文档可在管理页面归档。要从干净的资料库开始，请在首次启动前设置新的 `COMPOSE_PROJECT_NAME`、`WEB_PORT` 和 `API_PORT`，每个项目有独立的数据卷。

学校样例沿用部门子目录映射。将 `DOCUMENTS_DIR` 改为 `./department_files`，将 `DOCUMENT_APPLICABILITY_PATH` 留空。按上述命令重新创建后端与 Worker，再运行以下命令。

```sh
docker compose exec backend python -m scripts.seed_data
docker compose exec backend python -m scripts.ingest_department_files --base /kit
```

## 使用真实账号与模型

在首次启动前把 `SEED_DEMO_USERS` 设为 `false`。为 `AUTH_SECRET`、`INTERNAL_API_TOKEN`、`MONGO_INITDB_ROOT_PASSWORD`、`REDIS_PASSWORD` 分别生成独立随机值，例如每次运行 `python -c "import secrets; print(secrets.token_hex(32))"`。数据库账号和口令会写入连接 URI，使用字母、数字、下划线或连字符。演示环境中已经创建的用户保存在 MongoDB，修改种子开关只会影响今后的启动。为真实数据创建独立项目和数据卷。

首次启动使用前文的 `docker compose up` 命令，再创建管理员。命令会在终端提示输入口令。

```sh
docker compose exec backend python -m scripts.create_admin operator
```

在线对话填写 `DEEPSEEK_BASE_URL`、`DEEPSEEK_API_KEY` 和服务商提供的 `DEEPSEEK_MODEL`。使用 Pi 执行模型任务时设置 `PI_AGENT_ENABLED=true`。使用远程向量时设置 `EMBEDDING_PROVIDER=relay`，并填写 `RELAY_BASE_URL`、`RELAY_API_KEY`、`EMBEDDING_MODEL` 和对应的 `EMBEDDING_DIM`。重排需要服务支持 `/rerank`，再启用 `RERANKER_ENABLED` 并指定模型。首次导入之前选定向量模型，切换模型后需重建已入库文档的向量索引。[配置示例](../.env.example)

远程访问可让宿主机上的 HTTPS 反向代理转发到 Web 的回环端口，并将 `CORS_ORIGINS` 设置为实际来源。端口占用时，在 `.env` 修改 `WEB_PORT` 或 `API_PORT`，然后运行 `docker compose up -d --wait`。

## 可选 Milvus 向量索引

MongoDB 保存文档、版本、片段与证据。设置 `VECTOR_BACKEND=milvus` 后，API 与入库 worker 使用同一 Milvus collection 写入和召回向量候选。关键词召回从 MongoDB 的当前片段构建 BM25，结果经 RRF 合并，正文与来源从 MongoDB 重新读取并核对文档状态和范围。

1. 准备 API 与 worker 都能访问的 Milvus 服务。在 `.env` 设置 `VECTOR_BACKEND=milvus`、`MILVUS_URI`（如 `http://milvus:19530`）、`MILVUS_COLLECTION`。需要身份验证时通过 `MILVUS_TOKEN` 提供凭据。两者使用相同的 collection、向量模型和 `EMBEDDING_DIM`。
2. 运行 `docker compose build backend worker`。Compose 根据 `VECTOR_BACKEND` 安装 Milvus 客户端。直接安装 Python 后端时使用 `pip install '.[milvus]'`。
3. 从已有 Mongo 库迁移时，暂停文档写入，保持原来模型配置。启动 MongoDB 和 Redis 后运行 `docker compose run --rm backend python -m scripts.backfill_milvus`。脚本按当前 active 文档读取 MongoDB 片段，用片段 ID 批量 upsert，可以在中断后重跑。切换模型或维度时，使用一个新 collection 完成回填后再切流。
4. 运行 `docker compose up -d --wait`。启用后，Milvus 连接失败会阻止 API 或 worker 启动，运行期间 `/readyz` 检查 MongoDB、Redis 与 Milvus，进程重启复用已有向量。

Milvus collection 由应用首次连接时创建，需要相应的建表、索引、加载和读写权限。当前实现采用 COSINE FLAT 索引，范围较大的文档白名单按 256 个 ID 拆分并合并结果，同次调用共用 `MILVUS_TIMEOUT`。BM25 每次检索先读取 MongoDB 中范围内的 active 文档快照，再按该范围计算词法排名。小范围且文档身份完整时，进程可复用分词索引。部署前可在目标数据量和查询范围下测量两路召回的延迟。[共享 BM25 缓存](../backend/app/retrieval/README.md#共享-bm25-缓存)

本地可使用 Python 3.10 或更新版本运行 `pip install '.[milvus-lite]'`，并将 `MILVUS_URI` 指向本地 `.db` 路径。Lite 适用于与 MongoDB 联调的单进程场景。可在 API 停止时运行导入或回填命令，然后启动一个 API 实例查询。异步入库 worker 与多副本 API 需要共享的 Milvus 服务端点。

## 检查、停止与重启

```sh
docker compose ps
docker compose logs --tail 100 backend worker web pi-agent
docker compose exec pi-agent node -e "fetch('http://127.0.0.1:8100/health').then(r=>r.text()).then(console.log)"
docker compose down
docker compose up -d --wait
```

`down` 保留 MongoDB、Redis 和上传队列文件的命名卷。后续运行使用相同项目名即可复用这些卷。MongoDB 初始化口令只在空数据卷上生效。若已有部署出现认证失败，检查原数据卷使用的账号、口令和项目名。

本机内存演示在 API 进程内消费上传任务。持久部署由独立 Worker 消费 Redis Stream。若 Worker 在认领作业后异常退出，当前版本需要管理员核对作业状态并重新提交。

使用独立配置文件时，将 `APP_ENV_FILE` 写进该文件并指定其路径，例如在仓库根目录的 `.env.team` 内设置 `APP_ENV_FILE=.env.team`，所有 Compose 命令都加 `--env-file .env.team`，使服务与 Compose 使用同一份配置。

完整在线模型自检会调用聊天、向量和重排服务。按实际服务配置好全部密钥、端点和模型后运行 `docker compose exec backend python -m scripts.doctor`。各模块本地开发入口见[后端](../backend/README.md)、[Pi 服务](../services/pi-agent/README.md)和[前端](../web/README.md)。

## Kubernetes

[Helm 部署步骤](../deploy/README.md)列出了镜像、账号、外部 Secret、持久存储与自定义指标的要求。已用 Helm 3.18.6 渲染默认和 Milvus + Pi 两种配置，并检查服务选择器、部门连线、健康探针及 HPA 目标。现有证据包括单进程实测；1 → 20 Pod 的吞吐与延迟仍须在真实集群验收。[负载测试](../loadtest/README.md)

## 并发与存储

| 设计点 | 实现 |
|---|---|
| 部门级隔离 | 独立 Deployment + HPA，Pod 反亲和 |
| 共享检索 | Mongo 共享向量 + 基于 active chunks 的无状态 BM25，避免 Pod 索引漂移 |
| 异步处理 | 入库/反馈唤醒/Loop 走 Redis Stream；上传文件由 backend/worker 共享 RWX PVC |
| 会话记忆 | Redis TTL 状态只保存摘要、实体和 chunk ID；长期事件进入 Mongo TTL 集合 |
| 限流降级 | Ingress 限流；部门服务失败时使用共享检索降级并标记 degraded departments |
| 连接池 | motor 异步 MongoDB + redis.asyncio 连接池 |
| 预热 | 高峰前扩容 + 预加载热点 FAQ |

## 可观测性

当前清单包含 Prometheus、Grafana 和 Prometheus Adapter；Loki/OpenTelemetry 尚未在仓库清单中落地。

- 指标端点：`/metrics`（prometheus_client）
- 部门 HPA 指标：`wenshu_dept_agent_inflight`
- 问答指标：`wenshu_query_latency_seconds`、`wenshu_answer_adoption_total`、`wenshu_skill_trigger_total`
- pi 执行指标：`wenshu_pi_agent_execution_total{agent,status}`，可区分 success/fallback/error/disabled
