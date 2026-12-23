# Pi Work Agent · 文档问答与工单处理

把自己的产品手册、软件版本说明或办事指南接入已有应用。用户可以查原文，也可以发起办事请求。Agent 查找适用资料、追问缺失信息、拟定工单。用户确认后，工单进入对应部门的待办队列，处理人回填结果，申请人凭单号查询。

## 接入已有应用

解压源码后，在项目根目录执行。推荐使用 Python 3.11 的虚拟环境，首次安装需要下载依赖。

```sh
python -m pip install ./backend
python examples/work_order.py
```

演示请求是“Desk-D10 按绿色打印键后仍然没有回执，请帮我报修”。核对设备型号、原文和接收部门，输入 `y` 提交，再以处理人身份输入模拟结果。直接回车会取消提交。演示不调用外部模型，退出即清空。也可以传入 `--documents 资料目录 --goal "你的请求"`。[接入工单流程](docs/embedding.md#工单流程)

只体验问答可运行 `python examples/embed.py`。先问“云笺怎样导出回执？”，补充“2.10”，再说“更正，是 2.1”。答案和引文会从“下载归档”切换到“另存文本”。

```python
from wenshu import open_documents

async def search(directory, question):
    async with open_documents(directory) as docs:
        reply = await docs.ask(question)
        return reply.answer, reply.citations, reply.verification.status
```

在长寿命应用中，把打开资料的上下文放在应用生命周期内，让多个问题复用已建好的索引。对独立部署的服务可以使用 `DocumentClient` 或直接调用 HTTP。[Python 和 HTTP 接入](docs/embedding.md) · [资料包格式](docs/document-packs.md)

## 本机浏览器体验

```sh
wenshu --documents ./examples/service-desk
```

打开 [本机阅读器](http://127.0.0.1:8000/)。读者可以提问、补充条件、展开原文。默认使用内存存储和本地摘录。仅有一批普通文档时，将参数改为文档所在目录即可。单独执行 `wenshu` 会载入两份设备示例手册。

## 部署 Web 和持久存储

Compose 提供 Web、Python API、后台 Worker、MongoDB 和 Redis，另可配置 Pi 模型服务。从根目录复制 `.env.example` 为 `.env`，按部署指南设置凭据。用以下命令启动并导入两份示例手册。

```sh
docker compose up -d --build --wait
docker compose exec backend python -m scripts.ingest_department_files --base /kit --dept-id support
```

打开 [本机 Web](http://127.0.0.1:8080) 进入文档助手。自有文档目录、管理员初始化、模型服务和存储卷的配置见[部署指南](docs/deployment.md)。

## Python 与 Pi 怎样配合

| 一次问答中的决定 | 由谁负责 |
| --- | --- |
| 用户可以访问哪些资料，是否缺少型号或版本 | Python 验证身份、部门与生效文档，必要时保存原问题并追问。 |
| 哪些原文可以作为证据 | Python 在适用范围内进行关键词和向量检索。PDF 引用带物理页码。 |
| 如何用自然语言回答 | 配置模型后，Pi 可执行意图识别、改写、生成和校验等任务。Python 保留最终回答、引用与校验结果。 |
| 谁决定工单去向和提交 | Pi 可拟定标题和步骤。Python 根据原文确定部门，核验申请人身份与提交时的文档状态。处理人负责回填结果。 |
| 如何验证改动 | 离线评测通过同一个聊天 API 比对答案、来源、校验状态和后续轮次。策略回放沿用记录中的文档范围。 |

[运行边界与三个上游项目的对照](docs/runtime-comparison.md) · [从一次问答看架构](docs/engineering-walkthrough.md) · [API](docs/api.md) · [反馈与策略回放](docs/loop-engineering.md)

## 复跑评测

[工单评测](benchmarks/work-orders/README.md) 从申请人回执和部门队列核对业务结果，包含重复确认、撤销、越权、原文失效与双部门诊断。

中文多文档检索可用公开的 [CRUD-RAG 复跑协议](benchmarks/crud-rag/README.md)。同一套 Python/HTTP 服务支持[可选的本地中文语义检索](docs/embedding.md#离线中文语义检索)。

本次结果见[中文评测与发布记录](docs/benchmark-zh.md)。已有的[0.2.0rc2 逐项验收](docs/acceptance.md)，可分别查看 1,000 份政府文档的 SDK 测试、制度判断、引用、运行时与部署结果。

在 `backend/` 下运行。测试不需要模型 API 密钥。

```sh
python -m pip install ".[dev]"
python -m pytest -q
python -m scripts.eval_document_chat --report document-chat.json
```

公开题集包含设备、软件和校园三类合成资料，逐轮检查答复和引用。任一轮不满足预期，命令会以非零状态退出。用真实富士、佳能和 Git 手册测得的事实正确性、操作完整性和失败题见[Pi 与离线实测](docs/evaluation-results.md)。[题集和判分口径](backend/evaluation/document_chat/README.md) · [贡献与源码分发](CONTRIBUTING.md)

在源码根目录运行 `wenshu-eval --suite examples/service-desk/checks.json`，可用同一份开发者资料包复跑设备与软件的多轮测试，包括改口、缺条件和缺证据。[测例](examples/service-desk/checks.json)

## 许可

原创代码采用 [Apache License 2.0](LICENSE)。部署时引入的依赖和自行导入的资料各有许可条件，见[第三方资料说明](THIRD_PARTY.md)。
