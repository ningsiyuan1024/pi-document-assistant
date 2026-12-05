# 文档助手的运行边界与上游对标

这份对照关注一次多轮问答怎样确定资料范围、生成答复和核对来源。链接固定到参考实现版本，表中没有跨项目准确率或速度排名。

| 参考实现与具体机制 | 本项目的工程决定 | 可以怎样推翻这项决定 |
| --- | --- | --- |
| Pi Agent 0.84.2 的循环从运行上下文接收工具，按事件推进，并传递取消信号。[版本源码](https://github.com/earendil-works/pi/blob/v0.84.2/packages/agent/src/agent-loop.ts) | Python 先解析用户声明的型号、版本及权限。Answer 阶段以空工具列表调用 Pi，并提供选定原文。读者改口后，下一轮重新选文件。 | 让模型在第一轮提及另一个型号并保持校验不可用；下一轮续问若引用了模型提及的手册，即失败。[状态回归](../backend/tests/test_document_subject.py) |
| LlamaIndex 0.12.52 的 CitationQueryEngine 可将检索节点重新切成带编号的引用片段。[版本源码](https://github.com/run-llama/llama_index/blob/v0.12.52/llama-index-core/llama_index/core/query_engine/citation_query_engine.py) | 让调用方同时获得正文、来源文件、片段编号及原文。验收器再回查实际入库内容，并检查文件是否允许用于本题。 | 故意把正确答案配上相邻版本的文件，或将引用改成原块中找不到的句子，评测应失败。[引用负对照](../backend/tests/test_eval_document_chat.py) |
| Haystack 2.12.0 的 AsyncPipeline 按依赖关系运行组件，调用者可指定中间输出与并发上限。[版本源码](https://github.com/deepset-ai/haystack/blob/v2.12.0/haystack/core/pipeline/async_pipeline.py) | 保持范围解析、检索、生成、校验的固定顺序。宿主通过一个异步方法调用，能观察本轮范围、证据、判定和 trace ID。 | 同时放入两套答案相反的手册，先选版本再追问。若禁用模型或更换资料后选错范围，即失败。[跨域情景](../examples/service-desk/checks.json) |

## 一个曾经失败的次序

顾客明确说使用 X-H2。第一轮 Pi 给了带引用的回答，但没有独立模型确认语义正确。旧实现直到回答校验通过或返回原文摘录，才把型号存进最后一条助手消息。第二轮“那我要恢复给电池充电呢？”可能因此检索到 X-H1 的原文。

现在，只有从用户输入解析、且在当前可用资料清单中得到匹配的条件，能形成会话的文档范围。Python 在生成前记录它。下一轮显式变更条件时替换旧条件，并再次检查可见文件。模型生成的事实与校验状态继续独立保存。没有可见文件，或者问题需要明确区分两份手册时，调用方会看到拒答或澄清的判定。[编排实现](../backend/app/harness/orchestrator.py)

范围正确只是第一关。用户最终需要完成的动作仍要用手册原句逐项核对。对照中的操作完整性、出处正确性和模型调用情况分别记录。
