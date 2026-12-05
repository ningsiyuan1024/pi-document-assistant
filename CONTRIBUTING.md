# 贡献与源码分发

## 验证改动

在 `backend/` 下安装 `python -m pip install ".[dev]"`，然后运行 `python -m pytest -q` 和 `python -m scripts.eval_document_chat`。开发测试使用内存存储和哈希向量。在 `services/pi-agent/` 下运行 `npm ci`、`npm test`。在 `web/` 下运行 `npm ci`、`npm run build`。Node 版本以 [CI 工作流](.github/workflows/offline-tests.yml) 为准。

修改检索、回答、引用或多轮交互时，在[公开题集](backend/evaluation/document_chat/)中增加能复现变化的对话。题目写明用户可以看到的结果，包括允许引用的文件、预期原文和容易混淆的错误答案。提交前用相同命令跑一次负例，确认错误答案会导致非零退出。

修改部署配置时，先复制 `.env.example` 为本地 `.env`。运行 `docker compose config --quiet`，再用隔离的 Compose 项目启动全栈。验证后台 Worker 已完成一次上传，并确认通过 Web 提问可以引用该文件。[部署说明](docs/deployment.md)

## 新场景示例

用简短的自制资料或已获分发授权的材料。将型号或版本映射到原文件名，注明适用关系来自哪份说明。一个好的回归题会让两个相似文件指向不同答案。模板见[设备手册](backend/evaluation/manuals/)和[跨领域题集](backend/evaluation/document_chat/)。

## 导出发行候选

在构建用虚拟环境安装 `setuptools>=77.0.3` 和 `wheel`，从仓库根目录运行。目标目录必须尚不存在。

```sh
python tools/export_release.py ../pi-work-agent-release
```

导出器从当前工作区读取 [明确列出的发行文件](tools/release-source-files.txt)。它以 `backend/app/__init__.py` 中的版本命名源码 ZIP，以同一份源码构建 wheel，并生成逐文件校验和与产物校验和。构建过程可离线运行。增补发行文件时先核对分发权，再更新清单。

用另一个干净环境安装 wheel，在源码目录之外运行 `wenshu-eval` 和 `python -m scripts.demo_manuals`。将 `RELEASE_SOURCE` 设为解压后源码的绝对路径，再用自己提供的文档验证嵌入和 HTTP 两条路径。

```sh
python "$RELEASE_SOURCE/tools/check_release_install.py" --version <版本> --documents <文件夹> \
  --question '<问题>' --expected-term '<原文短语>' --expected-file '<原文件名>'
```

若依赖已存入本地 wheelhouse，可用 `python -m pip install --no-index --find-links <wheelhouse> <wheel文件>` 完成离线安装。发布前按 `SHA256SUMS.txt` 核对产物，解压后按 `SOURCE-MANIFEST.sha256` 核对源码文件，并确认样例数据授权。

## 许可

原创代码采用 [Apache License 2.0](LICENSE)。部署时引入的依赖和自行导入的资料各有许可条件，见[第三方资料说明](THIRD_PARTY.md)。
