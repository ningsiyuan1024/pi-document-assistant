# Pi 运行时离线契约测试

Python 的问答编排通过 `POST /v1/agent/run` 调用编译后的 Node 服务。契约测试使用真实的 `@earendil-works/pi-agent-core`、`pi-ai` 和 OpenAI 兼容流式协议。测试模型绑定到随机的本机回环端口，按预设返回合成内容。Python 的本地模型回退不配置 API Key，测试会启动并清理本轮专用的 Node 子进程。

## 运行

在仓库根目录运行。需要 Python 3.12 的后端开发依赖和 Node.js 22.19 或更高版本。

```bash
cd services/pi-agent
npm ci
npm test
cd ../..
RUN_PI_RUNTIME_CONTRACT=1 python -m pytest -q backend/tests/test_pi_runtime_live.py backend/tests/test_pi_runtime.py
```

PowerShell 下在运行 pytest 前执行 `$env:RUN_PI_RUNTIME_CONTRACT = '1'`。如系统临时目录不可写，可添加 `--basetemp backend/.pytest_cache/pi-contract`。

## 覆盖范围

- Python 问答发出 Intent、Rewrite、Answer 和 Verify 请求，核对模型实际收到的事实原文、返回的引用及校验结果。Reflect 由 Python Loop 消费一条合成纠错后调用。
- 显式允许的只读工具通过真实 Node Agent 调用 Python 部门列表接口。模型的工具调用前缀不会混入最终 JSON。
- JSON 无法解析时由 Python 查询改写规则回退。模型流发送部分文本后报错时，Python 不会收到部分答案。超过运行期限时，测试确认模型端的流连接已结束。
- 未授权和格式错误的请求在调用模型前拒绝。

合成模型用于验证传输协议、执行顺序、工具与错误处理。真实模型的答案质量、推理准确性和线上时延需要另行评测。
