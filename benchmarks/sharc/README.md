# ShARC 制度判断

给定一条公开规则、用户的问题、个人条件和前几轮问答，助手应直接回答 Yes、No、Irrelevant，或提出一个能补足条件的追问。这项实验把正确原文放进资料库，专门测回答和追问。原作者规定的可见输入只有 snippet、question、scenario、history。[官方数据说明](https://sharc-data.github.io/data.html)

在源码根目录运行以下命令。下载物与逐题结果保存在自行指定的工作目录。数据集由原作者以 CC BY-SA 3.0 分发，源码包仅含评测代码与汇总。

```sh
curl -fL https://sharc-data.github.io/data/sharc1-official.zip -o sharc.zip
python benchmarks/sharc/benchmark.py --archive sharc.zip --work ./sharc-work --report ./sharc-result.json
```

脚本核对官方开发集文件的 SHA-256，用同一条原文建立一个本地资料库，每题使用独立会话。使用正常 Python SDK 与离线聊天接口；历史问答作为该轮输入提供。它不读取训练集，模型 API 调用数为零。结果包括四类问题的混淆矩阵、未作判断数、请求错误数和实际追问与参考追问完全相同的次数。它衡量产品能否给出可识别的制度判断，公开的排行榜另有自己的评分程序。

本次完整运行包含 2,270 个实例、68 段独特规则、24 个来源 URL。804 道 Yes、766 道 No、138 道 Irrelevant 和 562 道追问题均未得到可识别的决定或追问。默认答复沿用原文摘录或提示缺少证据。即使给出了正确原文，未配置适用规则的离线模式仍无法独立完成这项任务。[本次汇总](dev-offline.json)
