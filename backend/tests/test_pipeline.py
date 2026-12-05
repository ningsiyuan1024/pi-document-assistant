"""测试解析/清洗/入库（离线）。"""
from __future__ import annotations

from app.pipeline.cleaner import TextCleaner
from app.pipeline.chunker import Chunker
from app.pipeline.parser import Block, DocumentParser, ParsedDocument


def test_parse_text(tmp_path):
    p = tmp_path / "a.txt"
    p.write_text("第一章 总则\n第一条 这是制度内容。\n第二条 这是另一条。", encoding="utf-8")
    doc = DocumentParser().parse(p)
    assert doc.blocks
    assert any(b.type == "heading" for b in doc.blocks)


def test_parse_markdown(tmp_path):
    p = tmp_path / "a.md"
    p.write_text("# 选课办法\n\n- 第一项\n- 第二项\n", encoding="utf-8")
    doc = DocumentParser().parse(p)
    assert doc.blocks[0].type == "heading"
    assert doc.blocks[0].text == "选课办法"


def test_cleaner_fullwidth():
    cleaner = TextCleaner()
    assert cleaner.clean_text("全角：１２３") == "全角:123"


def test_cleaner_removes_noise():
    cleaner = TextCleaner()
    doc = ParsedDocument(title="t", blocks=[Block(type="paragraph", level=0, text="第 1 页 共 3 页")])
    out = cleaner.clean(doc)
    assert out.blocks == []


def test_pdf_page_provenance_survives_cleaning_and_chunking():
    pages = ["1030\n1. 打开面板。\n1", "1031\n2. 合上面板。\n2"]
    blocks = DocumentParser()._blocks_from_pages(pages, pdf=True)
    doc = ParsedDocument("手册", blocks, meta={"format": "pdf"})
    chunks = Chunker().chunk(TextCleaner().clean(doc))
    assert [(c["section_path"], c["metadata"]["page"], c["content"]) for c in chunks] == [
        (["PDF 第 1 页"], 1, "1030\n1. 打开面板。"),
        (["PDF 第 2 页"], 2, "1031\n2. 合上面板。"),
    ]


async def test_reported_fault_returns_only_its_own_page(fresh_container):
    agent = fresh_container.orchestrator.answer_agent
    chunks = [
        {"doc_id": "sensor", "chunk_index": 3, "metadata": {"page": 4},
         "content": "传感器未就绪(E-42)\n等待绿灯。"},
        {"doc_id": "sensor", "chunk_index": 4, "metadata": {"page": 5},
         "content": "E-420\n关闭电源。"},
    ]
    answer = await agent.generate("传感器报错 E-42 怎么办？", chunks)
    assert answer.extractive
    assert "等待绿灯" in answer.content and "关闭电源" not in answer.content
    assert [c.chunk_index for c in answer.citations] == [3]


async def test_html_table_quote_keeps_columns_and_actions(tmp_path, fresh_container):
    path = tmp_path / "pump.html"
    path.write_text("""
        <h1>泵站信号</h1><table>
          <thead><tr><th>信号</th><th>原因</th><th>处置</th></tr></thead>
          <tbody>
            <tr><td rowspan="2">黄色</td><td>低压</td><td>打开进水阀。</td></tr>
            <tr><td>温度过高</td><td>启动风扇。</td></tr>
            <tr><td>紫色闪烁</td><td>传输中断</td><td><p>关闭阀门。</p><p>随后复位。</p></td></tr>
          </tbody>
        </table>""", encoding="utf-8")
    chunks = Chunker().chunk(TextCleaner().clean(DocumentParser().parse(path)))
    original = "\n".join(c["content"] for c in chunks)
    assert "黄色\u2003温度过高\u2003启动风扇。" in original
    for chunk in chunks:
        chunk["doc_id"] = "pump"
    agent = fresh_container.orchestrator.answer_agent
    answer = await agent.generate("紫色闪烁是什么原因，怎么处置？", chunks)
    assert answer.extractive and len(answer.citations) == 1
    citation = answer.citations[0]
    assert citation.snippet in chunks[citation.chunk_index]["content"]
    assert citation.snippet in answer.content
    assert "信号\u2003原因\u2003处置\n紫色闪烁\u2003传输中断\u2003关闭阀门。 随后复位。" in citation.snippet
    assert "启动风扇" not in answer.content


async def test_html_procedure_preserves_step_order_without_doubled_paragraphs(tmp_path, fresh_container):
    path = tmp_path / "procedure.html"
    path.write_text("""
        <h1>温度记录仪</h1><p>年度维护时间由管理员统一通知。</p>
        <ol><li><p>开始校准前，插入探针。</p></li><li><p>按确认键。</p>
        <p>等待绿灯点亮后取出探针。</p></li></ol>
        <p>运输期间请将仪表放回原箱。</p>""", encoding="utf-8")
    chunks = Chunker().chunk(TextCleaner().clean(DocumentParser().parse(path)))
    for chunk in chunks:
        chunk["doc_id"] = "probe"
    answer = await fresh_container.orchestrator.answer_agent.generate("校准探针怎么做？", chunks)
    assert answer.extractive
    assert answer.content.count("开始校准前,插入探针。") == 1
    assert "插入探针。\n按确认键。 等待绿灯点亮后取出探针。" in answer.content
    assert "管理员" not in answer.content and "运输" not in answer.content


async def test_followup_excerpt_carries_previous_connection_method(fresh_container):
    chunks = [
        {"doc_id": "meter", "content": "记录测量数据前，请打开记录开关。"},
        {"doc_id": "meter", "content": "串口采集模式下可直接记录数据。串口须保持连接。"},
        {"doc_id": "meter", "content": "无线采集模式下，先安装无线网关，再启用数据记录。"},
    ]
    for index, chunk in enumerate(chunks):
        chunk["chunk_index"] = index
    agent = fresh_container.orchestrator.answer_agent
    query = "那我想继续记录数据，该怎么做？\n上一轮问题：我在用串口采集，采集暂停了。\n适用条件：M-1"
    answer = await agent.generate(query, chunks)
    assert "串口须保持连接" in answer.content
    assert "安装无线网关" not in answer.content
    assert all(c.snippet in chunks[c.chunk_index]["content"] for c in answer.citations)
