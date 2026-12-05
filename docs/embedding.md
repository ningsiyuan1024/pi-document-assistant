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
