# 把文档问答嵌入应用

## 在宿主进程中使用

需要 Python 3.9 或以上。安装发行包中的 wheel（`python -m pip install <wheel路径>`），或解压源码并运行 `python -m pip install ./backend`。首次安装需要 Python 依赖。下面的代码可以放进现有异步函数；一个生命周期内只打开一次资料，后续请求复用索引。

```python
from wenshu import open_documents

async def check(docs_path):
    async with open_documents(docs_path) as docs:
        first = await docs.ask("云笺怎样导出回执？")
        reply = await docs.ask("2.10", session_id=first.session_id)
        print(reply.answer, reply.verification.status, reply.trace_id)
        for source in reply.citations:
            print(source.file_name, source.chunk_index, source.snippet)
```

需要让离线助手在金额、日期等字段缺失时优先拒答，可使用 `open_documents(docs_path, strict_excerpts=True)`。本地 HTTP 服务支持 `--strict-excerpts`，后端服务支持环境变量 `STRICT_EXCERPTS=true`。在 200 道中文保留题上，启用该设置使纯干扰材料的拒答从 1 道增加到 50 道，同时使有据引文命中从 196 道降到 189 道。摘录模式仍需读者核对引文。[评测方法与限制](../benchmarks/rgb-zh/README.md)

传入源码里的 `examples/service-desk` 可以复跑这个例子。也可以执行 `python examples/embed.py` 连续提问。普通文件夹可以直接传给 `open_documents`。有多个业务集合或适用版本时，使用[资料包清单](document-packs.md)。

本地入口在进程内启动 FastAPI 生命周期，用同一个内置读者身份调用已认证的聊天路由，不监听端口。适用于同一信任范围内的资料。每次打开都会重新索引，退出时释放。多用户身份隔离、跨进程共享和长期保存请使用持久服务。同一会话应在上一轮返回后再发送下一轮。多个用户共用宿主应用时，宿主负责将已认证的会话和可选集合与其用户关联。

## 工单流程

`ask()` 保持只读问答语义。`work()` 先查询原文，条件满足时返回私人草稿。已有回答时，可直接调用 `prepare_work(goal, trace_id=reply.trace_id)`，复用本人的原始查询记录。

```python
async def preview(reader):
    plan = await reader.work("Desk-D10 按绿色打印键后仍然没有回执，请帮我报修。")
    if plan.draft is None:
        return plan.reply.answer  # 向用户展示追问或查询结果
    return plan.draft  # 展示用户请求、建议步骤、原文、部门和单号

async def confirm(reader, order_id):
    # 仅在申请人核对草稿并主动确认后调用
    return await reader.submit_work(order_id)
```

仅接受有原文的摘录或通过校验的回答。缺型号时，保留原请求、补充型号，再传入 `session_id=plan.reply.session_id` 调用 `work()`。

若适用资料或引用涉及多个部门，或已识别的多个产品中有产品缺少可用资料，`work()` 返回查询结果并暂停拟单。请让用户选择先处理哪个产品，用单一产品的请求重新调用 `work()`。例如，用户同时报告设备和软件故障后，可先提交“云笺 2.10 导出回执失败，请排查”。仅设置 `collections` 限制可见范围不会改写用户的请求。

原文只能说明操作依据，用户自述的故障仍需处理人核实。配置 Pi 后，`work_plan` 会收到请求和至多五段原文，禁用工具。未配置 Pi 或输出无效时使用本地模板。

所有 HTTP 路径以 `/api/v1/work` 开头，沿用登录令牌。工单字段见 [WorkOrder](../backend/wenshu/schema.py)，完整示例见 [work_order.py](../examples/work_order.py)。

| 操作 | Python | HTTP |
| --- | --- | --- |
| 根据聊天记录拟单 | `reader.prepare_work(goal, trace_id=trace_id)` | `POST /api/v1/work`，传入 `goal`、`trace_id` |
| 申请人确认或取消 | `reader.submit_work(id)` 或 `reader.cancel_work(id)` | `POST /{id}/submit` 或 `POST /{id}/cancel` |
| 查询单号或本人记录 | `reader.get_work(id)` 或 `reader.list_work()` | `GET /{id}` 或 `GET /api/v1/work` |
| 管理员查看部门待办 | `operator.list_work(queue=True)` | `GET /api/v1/work?queue=true` |
| 管理员回填结果 | `operator.resolve_work(id, result)` | `POST /{id}/resolve`，传入 `resolution` |

同一身份、同一查询记录和同一请求文本重试拟单会返回原单，重新调用 `work()` 会发起新查询。提交时会复核原文，证据失效或状态冲突返回 409。部门管理员仅处理本部门已提交的工单，系统管理员可处理所有部门。申请人可撤销草稿和待办，办结后不能撤销。工单保存在本服务内，未接入外部工单系统。

## 调用独立服务

宿主可复用已有的异步 HTTP 客户端。服务安装在子路径时，将该前缀保留在 `base_url`。服务令牌来自 `POST /api/v1/auth/login`；每个读者使用自己的令牌。

```python
import httpx
from wenshu import DocumentClient

async def ask_service(service_url, reader_token):
    async with httpx.AsyncClient(
        base_url=service_url, headers={"Authorization": f"Bearer {reader_token}"}, timeout=90
    ) as http:
        docs = DocumentClient(http)
        return await docs.ask("领取回执要按哪个键？", collections=["equipment"])
```

其他语言直接发送 `POST /api/v1/chat`。请求体为 `{"query":"云笺怎样导出回执？","dept_ids":["software"]}`；下一轮传入上轮 `data.session_id`。资料包的集合 ID 对应 HTTP 字段 `dept_ids`。完整的协议示例见 [API](api.md)。持久部署、权限和模型配置见[部署指南](deployment.md)。

## 调用方怎样核对回答

- `trace_id` 标识一次回答，`session_id` 将多轮对话串起来。服务端的 `traces` 保存本轮的用户原问题（`user_query`）、实际送去检索的问题（`query`）、资料范围、检索片段和校验结果。
- `route.applicability` 在识别到条件或需要澄清时返回选择来源、命中的条件和适用文件。`user` 表示当前问题，`clarification_reply` 表示补全条件，`session` 表示沿用上轮，`correction` 表示改口。每轮都重新匹配当前生效的资料。
- 正文的 `[来源1]` 对应 `citations[0]`。文件名、片段编号和原文用于回查。PDF 的物理页码位于章节路径中。
- `verification.status` 区分 `clarification`、`extractive`、`unverified`、`failed` 和 `passed`。模型可能返回引用正确但操作不完整的回答；界面应把校验状态与引用同时呈现。

### 离线中文语义检索

内置检索可直接处理本地文件。希望在同一套 SDK 上比较语义召回时，可以加装 CPU 版本的 BGE-small-zh-v1.5。此选项在本机编码问题和资料，首次准备模型需要联网。模型目录可以在多个资料包之间复用。

在源码根目录安装可选依赖，再把下面两个固定版本的文件下载到同一个目录：

```sh
python -m pip install "./backend[onnx]"
mkdir -p models/bge-small-zh
curl -fL "https://huggingface.co/Xenova/bge-small-zh-v1.5/resolve/75c43b069aac4d136ba6bc1122f995fedcfd2781/onnx/model_quantized.onnx" -o models/bge-small-zh/model.onnx
curl -fL "https://huggingface.co/Xenova/bge-small-zh-v1.5/resolve/75c43b069aac4d136ba6bc1122f995fedcfd2781/tokenizer.json" -o models/bge-small-zh/tokenizer.json
wenshu --documents ./examples/service-desk --embedding-directory ./models/bge-small-zh
```

图文件的 SHA-256 是 `15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc`，分词器是 `48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26`。Windows 可用 `Get-FileHash` 核对。Python 接入方式如下：

```python
from wenshu import open_documents

async with open_documents("./examples/service-desk", embedding_directory="./models/bge-small-zh") as docs:
    reply = await docs.ask("云笺 2.10 怎么导出回执？")
```

独立服务可设置 `EMBEDDING_PROVIDER=bge_onnx`、`EMBEDDING_MODEL=<容器内的模型目录>`、`EMBEDDING_DIM=512`。模型使用 CLS 向量、L2 归一化及 256 token 的截断长度。切换持久索引的模型时，请使用新的向量集合并从原始资料重新建立索引，避免查询向量和已存向量来自不同模型。
