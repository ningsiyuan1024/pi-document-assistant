"""在本机启动离线文档问答 API。"""
from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory

import uvicorn
from fastapi.staticfiles import StaticFiles

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings
from app.document_pack import load_document_pack
from app.main import create_app, lifespan


DEFAULT_DOCUMENTS = Path(__file__).resolve().parents[1] / "evaluation" / "manuals"
READER_FILES = Path(__file__).resolve().parent


def create_local_app(directory: Path, *, embedding_directory: Path | None = None, strict_excerpts: bool = False):
    pack = load_document_pack(directory)
    settings = Settings(
        _env_file=None, storage_mode="memory", vector_backend="memory", embedding_provider="bge_onnx" if embedding_directory else "hash",
        **({"embedding_model": str(embedding_directory), "embedding_dim": 512} if embedding_directory else {}),
        deepseek_api_key="", relay_api_key="", reranker_enabled=False, pi_agent_enabled=False,
        dept_agents_enabled=False, dept_id="", seed_demo_users=True, auth_secret=secrets.token_urlsafe(32),
        internal_api_token="", document_applicability_path=str(pack.applicability_path or ""),
        document_policy_path=str(pack.policy_path or ""),
        strict_excerpts=strict_excerpts,
    )

    @asynccontextmanager
    async def local_lifespan(app):
        with TemporaryDirectory(prefix="wenshu-uploads-") as uploads:
            settings.upload_storage_dir = uploads
            async with lifespan(app):
                container = app.state.container
                for doc in pack.documents:
                    await container.indexer.ingest(doc.path, doc.department, source_name=doc.source_name)
                for department, name in pack.departments.items():
                    await container.store.upsert_department({"_id": department, "name": name})
                yield

    html = (READER_FILES / "reader.html").read_text(encoding="utf-8")
    example = "" if directory.resolve() == DEFAULT_DOCUMENTS else "hidden"
    app = create_app(settings, lifespan_context=local_lifespan, reader_html=html.replace("{{example}}", example))
    app.mount("/reader-assets", StaticFiles(directory=READER_FILES / "reader"), name="reader-assets")
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="启动文枢本机文档问答，在浏览器中提问并核对出处。")
    parser.add_argument("--documents", type=Path, default=DEFAULT_DOCUMENTS,
                        help="资料目录或资料包 JSON 文件（默认使用两份示例手册）")
    parser.add_argument("--embedding-directory", type=Path, help="本地 BGE-small-zh-v1.5 ONNX 模型目录")
    parser.add_argument("--strict-excerpts", action="store_true", help="离线事实查询缺少相关原文或所问字段时拒答")
    parser.add_argument("--port", type=int, default=8000, help="本地监听端口（默认 8000）")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口须在 1 到 65535 之间")
    try:
        app = create_local_app(args.documents, embedding_directory=args.embedding_directory, strict_excerpts=args.strict_excerpts)
    except ValueError as exc:
        parser.error(str(exc))
    print(f"浏览器打开 http://127.0.0.1:{args.port}/   按 Ctrl+C 退出", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
