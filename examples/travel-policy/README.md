# 青禾差旅制度接入示例

这是虚构差旅制度的显式接入示例。配置文件描述如何识别用户提供的地区、日期和金额，以及如何在不同条件下定位原文条款。规则中的来源只包含文件路径、文件哈希和条款定位词，审批人与收件点均从原文摘录。

## 生成可运行的资料包

在仓库根目录运行以下命令。资料包目标目录须是新路径。程序逐字节复制冻结题集里的五份差旅制度原文，再加入规则和包清单。

```sh
python examples/travel-policy/compare.py --prepare-pack ./travel-demo
cd backend
python -m scripts.local_demo --documents ../travel-demo
```

可询问“北区出差开始于2026年7月1日，单笔报销人民币1001元，谁审批？”，或先省略地区，再回复“南区。”和“更正，是北区。”。在 Compose 部署时，设置 `DOCUMENTS_DIR` 为该资料包目录，设置 `DOCUMENT_POLICY_PATH=/kit/policy.json`，把默认的 `DOCUMENT_APPLICABILITY_PATH` 留空，然后按资料包文档导入。 [资料包部署步骤](../../docs/document-packs.md)

## 分别复跑文档直连与显式配置

```sh
python examples/travel-policy/compare.py --report travel-comparison.json
```

两种接入都走当前 checkout 的公开 Python SDK 和离线后端，使用同一冻结评分器。文档直连先运行原版脚本并校验冻结锁文件。显式配置运行独立的临时资料包，其中五份原文与冻结文件逐字节一致。报告分开记录结果、原文引用和扣分项。

| 接入方式 | 完整案例 | 通过轮次 | 请求错误 |
| --- | ---: | ---: | ---: |
| 文档直连 | 1/12 | 2/16 | 0 |
| 显式配置 | 12/12 | 16/16 | 0 |

规则编写者知道原文和题集，显式配置的分数描述这套制度和这些提问。新组织的规则需要按自己的条款配置条件、提问词和原文定位词，再用独立题集验证。 [冻结基准说明](../../benchmarks/generalization-v1/README.md)
