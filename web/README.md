# 文枢前端（React + Next.js）

基于 Next.js 15（App Router）+ React 19 + TypeScript 的聊天界面，与后端（Python FastAPI）**前后端分离**。

读者在聊天页提问并展开引用。部门管理员管理本部门资料，系统管理员可以查看各部门。接口和身份说明见 [API 参考](../docs/api.md)。

## 功能

- 登录与角色分流：学生账号 → 问答页；管理员账号 → 管理后台
- 学生问答：对话问答（`/api/v1/chat`）、引用来源展示、部门过滤、会话清空、健康状态
- 管理后台（`AdminDashboard`）：
  - 总览：Loop 渐进退出进度（人在环中/环上/环外）与阶段说明
  - 部门管理 · 文档入库：新建部门、上传文档、3.2 Pipeline 八阶段可视化
  - 审核中心：审核单逐题判定、部门正确率与退出进度
  - Loop 流程 · Skill 进化：五阶段循环、Skills/Hooks/Rules、badcase→rubric 规则
    - 手动 Loop 自动跟踪异步作业并展示结构化结果，不再只返回 `job_id`
    - 可执行基线 Skill + 自动挖掘 Skill 的工作流、灰度、版本和指标卡片
  - 部门子 Agent：各 Agent 栈（Orchestrator/Intent/Retrieval/Answer/Verifier）可视化
- `/api/*` 经 Next.js rewrites 代理到 Python 后端（无需额外 nginx）

## 目录结构

```
web/
├── src/
│   ├── app/                # App Router（layout / page / globals.css）
│   ├── components/         # Login / Chat / AdminDashboard + admin/ 各面板
│   │   └── admin/          # Overview / Dept / Review / Loop / Insights / Agent
│   └── lib/                # api.ts 类型与调用封装（含鉴权 token）
├── scripts/                # 三角色浏览器烟测与 Loop 页面烟测
├── next.config.mjs         # rewrites 代理 + standalone 输出
├── Dockerfile
└── package.json
```

## 运行

### Docker（推荐，见根 docker-compose）

访问 http://localhost:8080 （Next.js 反代 `/api` 到 `backend:8000`）。

### 本地开发

```bash
cd web
npm install
BACKEND_URL=http://localhost:8000 npm run dev   # http://localhost:3000
```

### 生产构建

```bash
npm run build && npm start
```

### Chromium 浏览器验收

在 `web` 目录执行以下命令。Python 可使用已激活的虚拟环境。

```shell
python -m pip install ../backend
npm ci
npx playwright install chromium --only-shell
npm run test:browser
```

本机已安装 Chrome 时，可以跳过浏览器下载。PowerShell 用 `$env:SMOKE_BROWSER_CHANNEL='chrome'` 选择它，macOS 和 Linux 用 `SMOKE_BROWSER_CHANNEL=chrome npm run test:browser`。安装的 Microsoft Edge 对应 `msedge`。

测试在随机回环端口启动离线示例 API 和 Next 开发服务器。每个测试使用独立浏览器上下文。读者用页面演示账号登录，经追问补充型号，再检查原文、校验标签和会话历史。管理端覆盖六个面板、部门与全局权限、基线策略和 Loop 作业记录。关闭演示账号的页面分支使用一条模拟的配置响应。

失败时终端会给出截图和 Playwright 跟踪文件的目录。可用 `SMOKE_OUTPUT` 指定该目录。CI 在 Windows 与 Ubuntu 上安装 Playwright 对应的 Chromium 并运行相同命令。

## 环境变量

| 变量 | 说明 | 默认 |
|---|---|---|
| `BACKEND_URL` | Python 后端地址（rewrites 目标） | `http://localhost:8000` |

聊天首页默认显示提问输入框。部署时可在前端环境变量 `NEXT_PUBLIC_DOCUMENT_QUESTIONS` 中用 `|` 分隔当前资料库的示例问题。生产部署需在构建前设置。
