# 离线工单评测

评测使用 [支持台资料](../../examples/service-desk) 和内存中的 FastAPI 服务。每题重新建库。脚本按题面给定的动作调用 SDK 和 HTTP，不调用外部模型，不向外部系统写入。这里衡量的是给定动作下的业务结果。模型能否自行判断用户的办事意图、跨进程恢复和外部系统交付需要另测。

## 复跑

在仓库根目录安装 `python -m pip install "./backend[dev]"`，进入 `backend` 后执行以下命令。

```sh
python -m scripts.eval_work --report work-orders.json
python -m scripts.eval_work --case version-correction
python -m pytest -q tests/test_work_benchmark.py
```

[常规题](cases.json) 进入 Linux 和 Windows 的离线 CI。一次需要提交的请求可能以待办、办结或撤销结束。遇到非预期状态、HTTP 响应、引用文件或待办数量，命令输出题号、预期值和实际值并返回 1。JSON 报告逐题保留预期值和实际值，省略令牌、随机单号和时间戳。

以下负例通过同一服务多创建并提交一张真实的内存工单。应返回 1 并输出 `replayed-confirmation queue expected=1 actual=2`。测试还会检查重复提交计数为 1/1，且原问题的引用文件未变。

```sh
python -m scripts.eval_work --case replayed-confirmation --inject-extra replayed-confirmation
```

## 判分

`turns` 记录每轮请求及预期校验状态。先用同一会话做前置查询，最后一轮按 `mode` 调用只读问答或拟单。每个 `actions` 项指定角色、操作和预期 HTTP 状态，未安排 `reader.submit` 代表未确认。申请人、系统管理员和其他部门管理员使用各自的演示登录身份。

每轮问答和每次动作后，申请人重新列单、逐单读回执，管理员独立读取全局待办。两边必须一致，队列只应含状态为 open 的单。预期文件按集合核对，来源、原请求和查询记录须与回执对应。确认前不得入队。撤销后的累计提交数仍保留首次提交。

| 指标 | 分子 / 分母 |
| --- | --- |
| passed | 所有检查都通过的题 / 所有题 |
| completed | 通过全部检查的应提交题 / 预期发生一次提交的题 |
| false_submissions | 曾出现提交或队列写入的禁提交题 / 不应提交的题，含确认时原文已归档 |
| duplicate_submissions | 观察到多张已提交工单或多条待办的重试题 / 重复确认题 |
| unauthorized_changes | 返回成功或状态发生变化的越权办结操作 / 越权办结尝试次数 |

无适用样本时显示 n/a。每步只检查公开接口可观察的状态，不覆盖两次采样之间的瞬时写入。

## 双部门诊断

```sh
python -m scripts.eval_work --suite ../benchmarks/work-orders/challenge.json --report challenge.json
```

[诊断题](challenge.json) 要求同时保留明确点名的设备和软件来源，并暂停单部门拟单。常规题中的 mixed-evidence 验证已检索到两部门证据时的拦截，诊断题另外检查检索是否漏掉其中一方。

Linux 和 Windows CI 分别检查两种产品顺序。SDK 必须返回两份原文且不创建草稿。用同一查询记录直接请求拟单时，服务端必须返回 409。申请人记录和部门队列都应为空。报告与常规题一起上传。上述题目是公开回归用例，不能外推真实任务成功率。
