# 部门 Agent 负载测试

先在隔离环境准备一个小型合成文档集，记录问题、预期答案短语和对应的原始文件名。每次请求都检查 HTTP 状态、核验结果、部门、引用片段和正文中同一行的引用标记。HTTP 200 的错误答案、无证据回答和请求失败均进入错误率。有效 RPS 只计满足上述条件的回答。P95 由全部 HTTP 请求计算，报告同时给出有效回答的 P95。

## 单实例冒烟

从仓库根目录运行。示例变量需要与测试实例内的合成资料一致。内部令牌从安全的本地环境注入。

```bash
export BASE_URL=http://127.0.0.1:8000
export DEPT_ID=bench_camera
export TEST_QUERY='验收相机如何重置快门？'
export EXPECTED_ANSWER_TERM='蓝色确认键'
export EXPECTED_SOURCE_FILE='camera-shutter.txt'

k6 run -e VUS=2 -e DURATION=5s -e RESULT_FILE=smoke.json loadtest/department-agent.js
python3 loadtest/compare_results.py smoke.json
```

默认执行器为固定 VU，默认 1 VU、10 秒。固定 200 VU 用 `-e VUS=200`。通过 `-e` 参数设置负载，因为原生 `--vus` 和 `--duration` 会替换脚本配置的场景。要测试开放式到达速率，设置 `-e LOAD_EXECUTOR=ramping-arrival-rate`，通过 `START_RATE`、`TARGET_RATE`、`RAMP`、`HOLD`、`PRE_ALLOCATED_VUS`、`MAX_VUS` 指定调度计划。到达速率的单位为请求/秒。两个执行器都支持 `REQUEST_TIMEOUT` 和 `GRACEFUL_STOP`。

复跑本版的单进程测量需安装后端依赖和 k6，在环境中设置 `MONGODB_URI` 指向测试 MongoDB。运行器创建随机命名的数据库、导入两份原创测试资料、启动本机 Uvicorn，结束时清理该数据库。会话保存在内存，输出目录保留完整 k6 报告。负载超过延迟或错误率阈值时命令以非零状态结束。

```sh
python loadtest/local_department.py --output ./load-results --vus 2 --duration 8s
python loadtest/local_department.py --output ./load-results --vus 200 --duration 20s --timeout 25s
```

## Kubernetes 扩容对照

在隔离测试集群里，将同一 Deployment 先后设为 1 和 20 个就绪 Pod。分别核对副本数，记录 Deployment 状态、运行配置、镜像与模型版本、原始文档版本、硬件资源及模型限流。在两组运行中保持访问入口、数据、环境、请求和全部负载参数一致。

```bash
export BASE_URL=https://bench.example.org  # 指向该部门 Service 的集群入口
export TOPOLOGY=kubernetes
export DATASET_ID=synthetic-camera-v1
export RUNTIME_ID=recorded-deployment-and-model-config

export DURATION=2m
# 用本次部署的真实名称替换 bench-context 和 support-agent
python loadtest/kubernetes_run.py --context bench-context --namespace bench --deployment support-agent --service support-agent --dept support --replicas 1 --output one.json
# 部署按相同资源与镜像扩至 20 个可用 Pod 后复跑
python loadtest/kubernetes_run.py --context bench-context --namespace bench --deployment support-agent --service support-agent --dept support --replicas 20 --output twenty.json
python3 loadtest/compare_results.py one.json twenty.json
```

运行账号需要读取 Deployment、ReplicaSet、Pod、Service、EndpointSlice 及通过 Pod proxy 读取 `/metrics` 的权限。采样器核对就绪端点、Pod UID、镜像、重启次数和每个 Pod 的部门请求计数，要求所有副本接到流量、增量总数与 k6 一致。因此要使用专用测试窗口和能向多个 Pod 分流的 Service 入口。`kubectl port-forward service/...` 会选中一个 Pod。

两组有效流量都须达到低于 1% 的错误率、全请求 P95 低于 8 秒、无丢弃迭代。扩容通路的最低门槛为 2 倍有效吞吐。项目更高的业务目标（20 Pod 下 57.9 次/秒，以及端到端延迟）另行核对。人工填写副本数的历史报告仍可单份查看。

单实例冒烟只验证端点、正确性判定和指标采集。
