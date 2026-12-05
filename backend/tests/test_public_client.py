import httpx
import pytest

from wenshu import DocumentClient, open_documents


@pytest.mark.asyncio
async def test_existing_app_embeds_own_directory(tmp_path):
    (tmp_path / "到馆说明.md").write_text("预约取件凭证是海棠号牌。", encoding="utf8")
    async with open_documents(tmp_path) as docs:
        reply = await docs.ask("预约取件需要什么凭证？")
        assert "海棠号牌" in reply.answer
        assert reply.verification.status == "extractive"
        assert reply.citations[0].file_name == "到馆说明.md"
        assert "海棠号牌" in reply.citations[0].snippet
        for scope in ([], "", [" "]):
            with pytest.raises(ValueError, match="collections"):
                await docs.ask("预约取件？", collections=scope)


@pytest.mark.asyncio
async def test_remote_client_respects_mount_and_reports_auth_errors():
    def service(request):
        assert request.url.path == "/docs-service/api/v1/chat"
        return httpx.Response(401)

    async with httpx.AsyncClient(base_url="https://example.test/docs-service/",
                                 transport=httpx.MockTransport(service)) as http:
        with pytest.raises(httpx.HTTPStatusError):
            await DocumentClient(http).ask("hello")
