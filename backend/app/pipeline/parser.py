"""文档格式解析层：PDF / Word / Markdown / HTML / TXT 统一解析为结构化块。

保留标题层级、表格、列表结构。可选依赖按需延迟导入，缺失时降级。
"""
from __future__ import annotations

import re
from itertools import groupby
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Union

from app.utils.logging import get_logger

logger = get_logger(__name__)

# 仅匹配“章/节/部分/篇/编”等标题，不匹配“条/款”（条款属于正文，交由切片器处理）
HEADING_RE = re.compile(r"^(第[一二三四五六七八九十百0-9]+[章节部分篇编]|[一二三四五六七八九十]+、|[0-9]+[.、．]\s*[^0-9])")


@dataclass
class Block:
    type: str  # heading | paragraph | list_item | table
    level: int  # 标题层级 1-6
    text: str
    page: Optional[int] = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class ParsedDocument:
    title: str
    blocks: list[Block]
    raw_text: str = ""
    page_count: int = 0
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def text(self) -> str:
        if self.raw_text:
            return self.raw_text
        return "\n".join(b.text for b in self.blocks if b.text)


class DocumentParser:
    """按文件类型分派解析器。"""

    def parse(self, path: Union[str, Path]) -> ParsedDocument:
        path = Path(path)
        suffix = path.suffix.lower()
        if suffix == ".pdf":
            return self._parse_pdf(path)
        if suffix == ".docx":
            return self._parse_docx(path)
        if suffix in (".md", ".markdown"):
            return self._parse_markdown(path)
        if suffix in (".html", ".htm"):
            return self._parse_html(path)
        if suffix in (".txt", ""):
            return self._parse_text(path)
        raise ValueError(f"不支持的文件类型: {suffix}")

    # ---------- PDF ----------
    def _parse_pdf(self, path: Path) -> ParsedDocument:
        text_pages: list[str] = []
        try:
            import pdfplumber  # 延迟导入

            with pdfplumber.open(str(path)) as pdf:
                for page in pdf.pages:
                    text_pages.append(page.extract_text() or "")
        except ImportError:
            text_pages = self._parse_pdf_pypdf(path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("pdfplumber 解析失败(%s)，回退 pypdf", exc)
            text_pages = self._parse_pdf_pypdf(path)

        blocks = self._blocks_from_pages(text_pages, pdf=True)
        title = path.stem
        return ParsedDocument(title=title, blocks=blocks, raw_text="\n".join(text_pages), page_count=len(text_pages), meta={"format": "pdf"})

    def _parse_pdf_pypdf(self, path: Path) -> list[str]:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        return [(page.extract_text() or "") for page in reader.pages]

    # ---------- Word ----------
    def _parse_docx(self, path: Path) -> ParsedDocument:
        import docx  # 延迟导入

        doc = docx.Document(str(path))
        blocks: list[Block] = []
        # 文档内段落遍历（含表格）
        from docx.document import Document as _Doc
        from docx.table import Table
        from docx.text.paragraph import Paragraph

        title = path.stem
        body = doc.element.body
        for child in body.iterchildren():
            if child.tag.endswith("}p"):
                para = Paragraph(child, doc)
                blocks.append(self._paragraph_to_block(para))
            elif child.tag.endswith("}tbl"):
                table = Table(child, doc)
                blocks.append(self._table_to_block(table))
        raw = "\n".join(b.text for b in blocks if b.text)
        return ParsedDocument(title=title, blocks=blocks, raw_text=raw, meta={"format": "docx"})

    def _paragraph_to_block(self, para: Any) -> Block:
        text = para.text.strip()
        style_name = (para.style.name if para.style and para.style.name else "") or ""
        level = 0
        if "Heading" in style_name or "标题" in style_name:
            digits = re.findall(r"\d+", style_name)
            level = int(digits[0]) if digits else 1
            return Block(type="heading", level=level, text=text)
        if text.startswith(("•", "- ", "·", "1.", "2.", "3.", "（", "(")):
            return Block(type="list_item", level=1, text=text)
        return Block(type="paragraph", level=0, text=text)

    def _table_to_block(self, table: Any) -> Block:
        rows = []
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            rows.append(" | ".join(cells))
        return Block(type="table", level=0, text="\n".join(rows))

    # ---------- Markdown ----------
    def _parse_markdown(self, path: Path) -> ParsedDocument:
        text = path.read_text(encoding="utf-8", errors="ignore")
        lines = text.splitlines()
        blocks: list[Block] = []
        title = path.stem
        buf: list[str] = []
        buf_type = "paragraph"

        def flush() -> None:
            nonlocal buf
            if buf:
                blocks.append(Block(type=buf_type, level=0, text="\n".join(buf)))
                buf = []

        for line in lines:
            m = re.match(r"^(#{1,6})\s+(.*)$", line)
            if m:
                flush()
                blocks.append(Block(type="heading", level=len(m.group(1)), text=m.group(2).strip()))
                continue
            if re.match(r"^\s*[-*+]\s+", line):
                flush()
                buf_type = "list_item"
                buf.append(re.sub(r"^\s*[-*+]\s+", "", line))
                continue
            if line.strip() == "":
                flush()
                buf_type = "paragraph"
                continue
            buf.append(line)
        flush()
        return ParsedDocument(title=title, blocks=blocks, raw_text=text, meta={"format": "markdown"})

    # ---------- HTML ----------
    def _parse_html(self, path: Path) -> ParsedDocument:
        from bs4 import BeautifulSoup, NavigableString, Tag

        html = path.read_text(encoding="utf-8", errors="ignore")
        soup = BeautifulSoup(html, "html.parser")
        for navigation in soup.select('nav, [role="navigation"], script, style'):
            navigation.decompose()
        title = soup.title.string if soup.title and soup.title.string else path.stem
        blocks: list[Block] = []
        block_names = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "li"}

        def fragments(node, owner=None):
            if isinstance(node, Tag):
                if node.name == "table":
                    yield from self._html_table_rows(node)
                    return
                if node.name in block_names and not (node.name == "p" and owner is not None and owner.name == "li"):
                    owner = node
                for child in node.children:
                    yield from fragments(child, owner)
            elif type(node) is NavigableString and owner is not None and node.strip():
                yield owner, node.strip()

        # Keep an item's explanation with its instruction. Nested lists and tables
        # start their own blocks, so their text appears once, in document order.
        previous_list = None
        for _, group in groupby(fragments(soup), key=lambda pair: id(pair[0])):
            tag, first = next(group)
            name = tag.name
            text = " ".join([first, *(fragment for _, fragment in group)])
            if not text:
                continue
            ordered_list = tag.parent if name == "li" and tag.parent.name == "ol" else None
            if ordered_list is not None and ordered_list is previous_list:
                blocks[-1].text += "\n" + text
                continue
            previous_list = ordered_list
            if name.startswith("h"):
                blocks.append(Block(type="heading", level=int(name[1]), text=text))
            elif name == "li":
                blocks.append(Block(type="list_item", level=1, text=text, extra={"ordered": ordered_list is not None}))
            elif name == "tr":
                blocks.append(Block(type="table", level=0, text=text, extra={"table_row": True}))
            else:
                blocks.append(Block(type="paragraph", level=0, text=text))
        return ParsedDocument(title=title, blocks=blocks, raw_text=soup.get_text(" ", strip=True), meta={"format": "html"})

    @staticmethod
    def _html_table_rows(table: Any):
        # Expand merged cells in their original columns. An em space separates
        # cells visually and survives whitespace cleanup, including empty cells.
        rows = [tr for tr in table.find_all("tr") if tr.find_parent("table") is table]
        headers = []
        carried = {}
        last_group = None
        for index, row in enumerate(rows):
            if row.parent is not last_group:
                carried.clear()
                last_group = row.parent
            cells = {col: value for col, (end, value) in carried.items() if end > index}
            col = 0
            source_cells = row.find_all(["th", "td"], recursive=False)
            for cell in source_cells:
                while col in cells:
                    col += 1
                value = " ".join(cell.get_text(" ", strip=True).split())
                width = str(cell.get("colspan", "1"))
                height = str(cell.get("rowspan", "1"))
                width = min(1000, max(1, int(width))) if re.fullmatch(r"[0-9]{1,5}", width) else 1
                height = int(height) if re.fullmatch(r"[0-9]{1,5}", height) else 1
                for _ in range(width):
                    cells[col] = value
                    if height != 1:
                        carried[col] = (index + (height or len(rows)), value)
                    col += 1
            if not cells:
                continue
            line = "\u2003".join(cells.get(i, "") for i in range(max(cells) + 1))
            if row.parent.name == "thead" or (index == 0 and all(c.name == "th" for c in source_cells)):
                headers.append(line)
            else:
                yield row, "\n".join([*headers, line])
        if headers and len(headers) == len(rows):
            yield rows[-1], "\n".join(headers)

    # ---------- TXT ----------
    def _parse_text(self, path: Path) -> ParsedDocument:
        text = path.read_text(encoding="utf-8", errors="ignore")
        blocks = self._blocks_from_pages([text])
        return ParsedDocument(title=path.stem, blocks=blocks, raw_text=text, page_count=1)

    # ---------- 辅助 ----------
    def _blocks_from_pages(self, pages: list[str], *, pdf: bool = False) -> list[Block]:
        blocks: list[Block] = []
        for page_no, text in enumerate(pages, start=1):
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            if pdf and lines and lines[-1] == str(page_no):
                lines.pop()
            for line in lines:
                m = HEADING_RE.match(line)
                if m and len(line) <= 60 and not (pdf and line[0].isdigit()):
                    blocks.append(Block(type="heading", level=2, text=line, page=page_no))
                else:
                    blocks.append(Block(type="paragraph", level=0, text=line, page=page_no))
        return blocks
