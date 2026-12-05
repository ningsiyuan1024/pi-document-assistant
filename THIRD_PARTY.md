# 代码与文档资料的授权范围

本项目的原创代码采用 [Apache License 2.0](LICENSE)。Python 和 npm 依赖保留各自的许可证。再分发安装了依赖的软件包或镜像时，请保留依赖随附的许可证与声明。

公开演示和离线回归使用随源码提供的合成资料，见[设备手册](backend/evaluation/manuals/)和[跨领域问答](backend/evaluation/document_chat/)。真实校园原件、基于这些原件的历史题集、内部设计文件，以及验证时使用的厂商手册，均未纳入发行包。使用者可在获得相应授权后，在本地导入自己的资料。源码许可证不授予对导入资料、品牌或商标的权利。

公开评测脚本按固定上游版本读取本机下载的数据。CRUD-RAG 的新闻、RGB 的正负材料和可选的 BGE 权重均单独获取。项目发布物包含适配代码和汇总指标。RGB 作者将代码与数据标注为 CC BY-NC-SA 4.0。[CRUD-RAG 作者仓库](https://github.com/IAAR-Shanghai/CRUD_RAG) · [RGB 许可](https://github.com/chen700564/RGB#license) · [BGE ONNX 转换模型](https://huggingface.co/Xenova/bge-small-zh-v1.5)
