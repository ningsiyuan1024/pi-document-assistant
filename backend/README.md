# 文枢后端（Python + FastAPI）

实现技术方案中的 L1 接入层（API）、L2 Harness 协同层、L3 Loop 进化层、L4 数据与检索层。

## 本机离线问答

从仓库根目录安装命令行工具。Windows 和 Linux 均可使用以下命令。首次安装 Python 依赖需要联网。

```sh
uv tool install --python 3.11 ./backend
```

用已有虚拟环境也可以执行 `python -m pip install ./backend`。若手中已有构建好的 wheel，可将安装命令中的 `./backend` 换成 wheel 的路径。安装完成后，在任意目录启动文枢。

```sh
wenshu
```

打开 [本机文档问答](http://127.0.0.1:8000/)，点击“随机附带的电池是什么型号？”。看到型号追问后，输入 `Demo-A10`。答案会引用 `Demo-A10.html` 中的原句“随机附带的电池型号是 Cell-28。” 点击“新对话”可重新开始。端口已占用时运行 `wenshu --port 8081`，打开终端显示的地址。

启动器只监听本机回环地址。阅读器通过本机 API 登录演示读者账号，并使用当前页面内存中的令牌发送问题。运行时使用内存存储、哈希向量和原文摘录。按 Ctrl+C 后，文档索引、对话和临时上传都会随进程释放。部署持久服务请参阅[部署指南](../docs/deployment.md)。

### 在 HTTP 客户端复现两轮问答

在另一终端用 Python 运行以下示例，可通过 HTTP 登录并完成两轮提问。

```python
import json
from urllib.request import Request, urlopen

base = "http://127.0.0.1:8000/api/v1"

def post(path, data, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = Request(base + path, data=json.dumps(data).encode(), headers=headers)
    with urlopen(request) as response:
        return json.load(response)["data"]

token = post("/auth/login", {"username": "student", "password": "student123"})["token"]
first = post("/chat", {"query": "随机附带的电池是什么型号？"}, token)
print(first["answer"])
second = post("/chat", {"query": "Demo-A10", "session_id": first["session_id"]}, token)
print(second["answer"])
for citation in second["citations"]:
    print(citation["file_name"], citation["snippet"])
```

第一轮会问“请问设备型号是什么？”。补充 `Demo-A10` 后，答案和引用片段都应包含 `Cell-28`，文件名应为 `Demo-A10.html`。换成 `Demo-A1` 重新运行示例，应得到 `Demo-A1.html` 中的 `Cell-14`。

### 换成自己的资料

将 UTF-8 文本、Markdown、HTML、DOCX 或带文字层的 PDF 放入 `我的资料` 目录的顶层。按 Ctrl+C 退出示例服务，再用自己的资料启动。

```sh
wenshu --documents "./我的资料"
```

在页面中输入自己的问题，可在回答下方核对来源文件及原文。修改文档后，重启服务以重新导入。普通目录中没有绑定的文件归入 `support`。

资料分散在多层目录时，通过 `document-pack.json` 声明集合及其目录。阅读器会提供集合选择器，切换集合会开始新对话。型号或版本的适用条件可写入 `applicability.json`。[资料包格式](../docs/document-packs.md) · [映射字段与追问规则](#按型号和软件版本限定手册)

## 目录结构

```
backend/
├── app/
│   ├── main.py              # FastAPI 入口 + lifespan + /metrics + 种子账号/字段回填
│   ├── config.py            # 环境配置（DeepSeek / 中转站 / 存储 / Loop / 鉴权 / 审核）
│   ├── deps.py              # 依赖装配（构建全局单例容器，含 auth / review_engine）
│   ├── auth.py              # 鉴权：用户账号 + HMAC Token + 角色（student/admin）
│   ├── api/                 # L1 接入层
│   │   ├── router.py        # 路由汇总
│   │   ├── schemas.py       # 请求/响应模型
│   │   ├── deps.py          # 鉴权依赖（get_optional_user / require_user / require_admin）
│   │   └── routes/          # auth / chat / documents / departments / feedback / admin / internal / health
│   ├── harness/             # L2 多智能体协同
│   │   ├── orchestrator.py  # 总调度（DAG 编排）
│   │   ├── base.py          # Intent / Answer / Citation / Verification 类型
│   │   └── agents/          # Intent / DeptRouter / Rewriter / Retrieval / Answer / Verifier / Feedback
│   ├── loop/                # L3 Loop 进化层
│   │   ├── loop_engine.py   # Execute→Observe→Reflect→Adapt→Deploy
│   │   ├── skill_miner.py   # DBSCAN 聚类 + Skill 草稿 + 沙箱回测
│   │   ├── default_skills.py # 3 条幂等可执行基线 Skill
│   │   ├── skill_executor.py # workflow、灰度分桶和 outcome
│   │   ├── hook_engine.py   # 事件响应钩子
│   │   ├── rule_engine.py   # 硬约束规则
│   │   └── feedback_collector.py
│   ├── review/              # 人工审核 Loop（人在环中/环上/环外）
│   │   └── review_engine.py # 自动出题 → 系统作答 → 审核单 → 累计正确率 → 渐进退出
│   ├── memory/              # 事实平面 + 会话/情景/用户/组织/学习五个记忆平面
│   ├── retrieval/           # L4 BM25 + 向量 + 混合检索 + 重排
│   ├── pipeline/            # 文档解析 / 清洗 / 切片 / 元数据 / 索引 / 冲突检测
│   ├── llm/                 # DeepSeek + 中转站客户端 + Embedding
│   ├── storage/             # MongoDB / Redis / 统一存储(含内存回退)
│   └── utils/               # 日志 / Prometheus 指标
├── scripts/                 # 种子数据 / 演示数据 / 导入部门文档 / 依赖等待
├── tests/                   # 单元 + 端到端冒烟测试
├── requirements.txt
├── pyproject.toml
└── Dockerfile
```

## 环境要求

- Python 3.9+（推荐 3.11）
- MongoDB 7.0（可选，`STORAGE_MODE=memory` 时无需）
- Redis 7（可选，memory 模式回退内存）

## 安装

### 方式一：Docker（推荐）

```bash
# 在项目根目录 program/ 下
docker compose up --build
```

### 方式二：本地

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 配置密钥
cp ../.env.example ../.env   # 编辑填入 DEEPSEEK_API_KEY / RELAY_API_KEY

# 内存模式启动（无需 MongoDB/Redis，快速体验）
export STORAGE_MODE=memory
export EMBEDDING_PROVIDER=hash   # 无网络时用确定性向量
uvicorn app.main:app --reload --port 8000
```

### 可选依赖

- 向量检索：`pip install chromadb`（或设置 `VECTOR_BACKEND=chroma`）
- 本地向量：`pip install sentence-transformers`（`EMBEDDING_PROVIDER=local`）
- OCR 扫描件：`pip install paddleocr paddlepaddle`（体积大，按需）

## 环境变量（关键）

| 变量 | 说明 |
|---|---|
| `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL` | 主力对话模型（默认 `deepseek-v4-flash`） |
| `RELAY_API_KEY` / `RELAY_BASE_URL` | 中转站（OpenAI 兼容），用于 bge 等非 DeepSeek 模型 |
| `EMBEDDING_PROVIDER` / `EMBEDDING_MODEL` | `relay`(`text-embedding-3-large`) / `local` / `hash` |
| `STORAGE_MODE` | `mongo` / `memory` |
| `LOOP_PHASE` | `human_in_loop` / `human_on_loop` / `human_out_of_loop` |
| `AUTH_SECRET` | Token 签名密钥（生产务必修改） |
| `REVIEW_QUESTION_COUNT` / `REVIEW_ACCURACY_THRESHOLD` / `REVIEW_MIN_SAMPLES` | 人工审核 Loop：出题数 / 退出阈值 / 最小样本 |

## 运行与验证

```bash
# 种子数据（部门/术语/校历/默认规则/3 条基线 Skill）
python -m scripts.seed_data

# 演示数据（合并部门 + 每部门模拟文档/待审核单/badcase/初始 Skill）
python -m scripts.seed_demo_data

# 导入 department_files 示例文档
python -m scripts.ingest_department_files --base ../department_files

# 测试
pytest
```

## 关键设计说明

1. **Harness 轻量编排**：Agent 走固定 DAG（Intent→Rewrite→Retrieve→Answer→Verify），
   不依赖 LangChain/AutoGen，输入输出结构化、可调试。
2. **混合检索**：BM25（jieba）+ 向量（`text-embedding-3-large`/local/hash）RRF 融合 + 重排。
3. **Loop 自进化**：反馈队列 → Reflect 归因 → Skill/Hook/Rule 更新 → 灰度部署，
   按 `LOOP_PHASE` 控制人在环中/环上/环外。
4. **统一存储抽象**：`DataStore` 接口 + Mongo/Memory 双实现，离线可跑、可测。
5. **全链路回退**：LLM 未配置或失败时各 Agent 自动降级（关键词意图 / 术语扩展 / 原文拼接 / 启发式校验），系统不崩。
6. **鉴权与角色**：登录签发带 `iat/exp` 的 HMAC Token；身份只从 Token 获取，资源操作校验用户/部门所有权。
7. **人工审核 Loop**：新文档入库自动出题 → 系统作答 → 发部门管理员审核单 → 累计题库/反馈，
   部门正确率超阈值且样本达标后进入 `human_out_of_loop`，并保留稳定抽检和错误回退。
8. **可信记忆**：官方文档保持独立事实平面；统一 `MemoryContextBuilder` 选择性注入五类记忆，
   组织 FAQ 必须回查 active 原始 chunk，用户可查看和删除自己的低敏长期记忆。
9. **pi Agent Runtime**：Python 控制平面通过统一 `/v1/agent/run` 协议执行 Intent、Rewrite、Answer、
   Verify、Reflect；pi 故障时自动回退原有 Python Agent，不影响事实与权限治理。
10. **可观测 Loop 作业**：手动 Loop 经 Redis Stream 异步执行，作业持续记录阶段进度并返回结构化报告；
    前端自动轮询、展示反馈信号、根因、候选、发布结果和策略资产前后差异。

## API 文档

启动后访问 http://localhost:8000/docs 。接口清单见 [../docs/api.md](../docs/api.md)。

在 `POST /api/v1/departments` 中提供 `routing_keywords`，即可用术语将问题路由到该部门。部门名称也可用于匹配。

## 按型号和软件版本限定手册

将手册上传到对应部门，或用现有入库脚本导入。在后端进程中设置环境变量
`DOCUMENT_APPLICABILITY_PATH`，指向该进程可读的 UTF-8 JSON 文件，重启后生效。
示例见 [evaluation/manuals/applicability.json](evaluation/manuals/applicability.json)。

每条 `bindings` 记录填写 `department`、上传时的原始 `file_name`、证明适用关系的
`source`（厂商目录链接、手册页码或资料清单条目），并至少填写 `model` 或 `version` 之一。
系列手册可用 `model_aliases` 列出目录中确认的具体型号；软件版本别名放在 `version_aliases`。
给同一型号配置多份文件时，每份文件各占一条。可加 `file_hash`（`sha256:` 加 64 位小写十六进制）
限定文件内容。未填写摘要时，映射随同部门同名文件的生效版本更新。

若已核实同一问题在不同型号上需要不同处理，可在顶层 `clarifications` 中添加一条规则。
`terms` 填写能识别问题的词或错误码，`models` 填写参与比较的规范型号名，`question` 填写要问用户的话。
示例中的两个型号随机附带的电池不同，因此将“随机附带的电池”列为追问词条。
如果同一软件的操作随版本变化，填写至少两个已绑定的 `versions`。此时 `models` 可选，填写后，问题中须能识别出该产品。例如：

```json
{"terms":["导出报表"],"models":["工作台"],"versions":["2.1","2.10"],"question":"你使用的工作台是什么版本？"}
```

问题命中词条、缺少要询问的条件，且至少两个选项对应不同的可见生效手册时才追问。用户补充版本后，系统用对应手册继续回答原问题。
