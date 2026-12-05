# 将自己的资料接入文枢

把 PDF、DOCX、Markdown、HTML 或 TXT 文档放在同一个目录的顶层，即可作为一个资料包运行。在已安装后端的环境中执行下面的命令，将路径换成自己的资料目录。

```sh
python -m scripts.local_demo --documents ./library
```

打开终端显示的本机地址。普通目录中的文档归入 `support` 集合。多个目录需要分别检索，或文件位于嵌套目录时，在资料目录中添加 `document-pack.json`。

## 声明目录和集合

假设 `library` 下有 `policies/`、`procedures/` 和 `archives/`。将以下清单保存为 `library/document-pack.json`。前两个目录归入读者服务，第三个目录归入档案室。各目录可以保留原有的子目录结构。

```json
{
  "version": 1,
  "name": "图书馆业务资料",
  "collections": [
    {"id": "circulation", "name": "读者服务", "directories": ["policies", "procedures"]},
    {"id": "archive", "name": "档案室", "directories": ["archives"]}
  ]
}
```

再次执行上述命令即可加载清单。也可以将 `--documents` 指向单独命名的清单 JSON 文件。所有路径都从清单所在目录计算，使用 `/` 分隔。`.` 表示递归读取清单所在目录。每个声明的目录须至少包含一个支持的文件，且各目录不能相互包含。递归读取跳过隐藏名称（以点开头）、符号链接及目录联接。

`collections[].id` 是 API 的部门 ID，同一包内忽略大小写后须唯一。`dept_all` 是跨集合检索的保留 ID。省略集合的 `name` 时，显示名称使用 ID。向 `POST /api/v1/chat` 提交 `"dept_ids": ["circulation"]` 可在当前用户有权访问的读者服务资料中检索。

文枢按集合 ID 和区分大小写的相对路径跟踪版本。例如 `policies/guide.txt` 和 `procedures/guide.txt` 是两个来源。同一集合中仅大小写不同的路径会导致校验失败。内容完全相同的两份文件也会导致校验失败，错误信息会列出两个路径。分属不同集合的文件允许使用相同内容。

## 添加可选的适用关系

需要按型号或版本限定资料时，在清单同一目录提供 `applicability.json`，或在包清单中设置 `"applicability": "config/models.json"`。显式路径优先。映射文件沿用已有的 `bindings` 和 `clarifications` 格式。[适用关系示例](../backend/evaluation/manuals/applicability.json)

每条绑定的 `department` 必须等于目标集合的 ID。`file_name` 必须与文件相对包根目录的路径完全一致，例如 `procedures/catalog/v2.html`。已有 `file_hash` 时，只有文件哈希匹配的生效版本能用于该条绑定。绑定不改变清单里声明的归属。

只提供普通目录和旧式 `applicability.json` 时，保留原路由规则。文件按绑定列出的部门分别导入一份，未绑定的文件归入 `support`。绑定使用顶层文件名。

## 导入持久服务

在 Compose 的 `.env` 中将 `DOCUMENTS_DIR` 设为包根目录。如果包含适用关系，将 `DOCUMENT_APPLICABILITY_PATH` 设为容器内映射文件的路径，例如 `/kit/config/models.json`。普通资料包将该环境变量留空。重新创建后端与 Worker 后，在仓库根目录运行以下命令。[部署步骤](deployment.md)

```sh
docker compose exec backend python -m scripts.ingest_department_files --pack /kit
```

`--pack` 使用和本地运行相同的加载规则，也接受具体的清单文件路径。导入器创建缺少的部门，并保留已有部门的名称与配置。再次导入时，同路径、同内容的生效文件显示 `[skip]`。同一路径有新内容时会创建版本。移除清单里的路径不会自动归档数据库中的文档。

已有的 `--base DIR --dept-id ID` 命令继续只导入顶层文件，并将其全部归入指定部门。单独使用 `--base DIR` 时，导入器优先查找 `document-pack.json`，否则使用学校部门子目录映射。新资料库使用 `--pack` 可以明确选用资料包规则。

## 按条件应用制度条款

当同一个操作根据用户的类别、日期或数值有不同规定时，管理员可以在清单中增加 `"policy": "config/policy.json"`。制度配置引用包内文件。每条规则使用 `department`、`file_name` 和 `file_hash` 指定已生效的资料版本，使用 `passage_contains` 指向其中唯一的一行正文。选择稳定的条款标签作定位词，例如“审批人”，具体职位和正文仍由资料提供。

- `scope_terms` 识别制度领域，`topics` 下的 `terms` 识别该领域内可回答的操作。一条问题命中多个操作时，每个操作都需要有唯一适用的原文。
- `fields` 定义用户条件和缺失时的追问。 `enum` 和 `decimal` 的正则表达式使用 `value` 命名组，`date` 使用 `year`、`month` 和 `day`。日期可以只识别年份或年月，已有年份时可接受同一会话补充的月日。可以用 `ambiguous_pattern` 识别只有约数、区间或相对日期的输入，并追问一个确定值。
- `when` 用 `one_of` 限定枚举，用字符串形式的 `minimum`、`maximum` 限定数值和 ISO 日期。默认包含边界，可用 `min_inclusive`、`max_inclusive` 排除端点。`required: false` 允许用户省略此条件，显式提供时仍检查适用性。
- `reply_prefixes` 和 `reply_suffixes` 声明追问之后可识别的简短答复形式。用户明确更正时，系统替换更正的条件，并在同一用户、会话和集合范围内保留其余已知条件。
- 文件更新时需重读原文，核对条件和定位词，再更新哈希。未加载匹配版本、同时匹配不同条款、缺少适用规则或缺正文定位时，系统不给出制度结论。配置所引用的来源由制度规则处理，普通问答保留对其他来源的检索。

离线 SDK 和本地文档服务会从资料包加载规则。持久服务还需将 `DOCUMENT_POLICY_PATH` 设为容器内规则路径，例如 `/kit/config/policy.json`，并依照上文导入同一个资料包。 [差旅接入与复跑示例](../examples/travel-policy/README.md)
