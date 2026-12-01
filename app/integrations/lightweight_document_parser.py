import hashlib
import io
import re
import zipfile
from collections import Counter
from dataclasses import replace
from pathlib import Path
from xml.etree import ElementTree

from docx import Document
from pypdf import PdfReader
from pypdf.generic import ContentStream, DictionaryObject, StreamObject

from app.integrations.protocols import DocumentIR, DocumentLocation, DocumentNode

PDF_MIME = "application/pdf"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
TXT_MIME = "text/plain"
MARKDOWN_MIME = "text/markdown"


def _image_resources(resources, reader, visited: set[int]) -> bool:
    if not isinstance(resources, DictionaryObject):
        return False
    objects = resources.get("/XObject", DictionaryObject()).get_object()
    if not isinstance(objects, DictionaryObject):
        return False
    for ref in objects.values():
        obj = ref.get_object()
        if not isinstance(obj, StreamObject) or id(obj) in visited:
            continue
        visited.add(id(obj))
        if obj.get("/Subtype") == "/Image":
            return True
        if obj.get("/Subtype") == "/Form":
            if _image_resources(
                obj.get("/Resources", DictionaryObject()).get_object(), reader, visited
            ):
                return True
            if any(
                operator == b"INLINE IMAGE" for _, operator in ContentStream(obj, reader).operations
            ):
                return True
    return False


_TABLE_HEADER = re.compile(r"^序号\s*指标\s*分类.*?指标要求\s*指标使用说明\s*", re.S)
_TABLE_ROW = re.compile(
    r"(?m)^(?P<number>[1-9]\d{0,3})[ \t]*(?:\n[ \t]*|[ \t]+)"
    r"(?=功能|性能|可靠|兼容|服务|安全|通用|易用|可维护|可扩展)"
)
_CLAUSE_START = re.compile(
    r"(?m)^(?=(?:\d+(?:\.\d+)+[ \t]*[\u4e00-\u9fffA-Za-z]|"
    r"[（(][一二三四五六七八九十\d]+[）)]|[★▲]))"
)
_UNFINISHED = re.compile(r"[,，、：:]$|(?:应当|需要|并且|以及|不得|并应)$")


def is_procurement_procedure(text: str) -> bool:
    beginning = text[:280]
    if re.search(r"RPO|RTO|QPS|TPS|并发|可用率|吞吐量|响应时间[应须需不小大]", text, re.I):
        return False
    return bool(
        re.search(r"(?:[一二三四五六七八九十]+、)?开标[、，]评审", beginning)
        or re.search(r"(?m)^\s*(?:第.{1,5}章\s*)?投标人须知(?:前附表)?\s*$", beginning)
        or ("参考格式" in beginning and re.search(r"承诺书|资格声明|资格证明", beginning))
        or ("供应商名称（盖章）" in text and "完全响应承诺书" in beginning)
    )


def _pdf_requirements(pages: list[tuple[int, str]]) -> tuple[DocumentNode, ...]:
    records: list[tuple[str, list[int], int | None]] = []
    edges = [
        line.strip()
        for _, text in pages
        for line in (text.splitlines()[0], text.splitlines()[-1])
        if re.fullmatch(r"(?:第\s*\d+\s*页.*|.+(?:采购文件|招标文件))", line.strip())
    ]
    repeated = {line for line, count in Counter(edges).items() if count >= 3}
    for page, raw in pages:
        lines = raw.splitlines()
        while lines and (lines[0].strip() in repeated or lines[0].strip() == str(page)):
            lines.pop(0)
        while lines and (lines[-1].strip() in repeated or lines[-1].strip() == str(page)):
            lines.pop()
        text = "\n".join(lines).strip()
        header = _TABLE_HEADER.match(text)
        if header:
            body = text[header.end() :]
            matches = list(_TABLE_ROW.finditer(body))
            if matches:
                prefix = body[: matches[0].start()].strip()
                if records and prefix:
                    last, locations, row = records[-1]
                    if (
                        row is not None
                        and locations[-1] + 1 == page
                        and row + 1 == int(matches[0]["number"])
                    ):
                        records[-1] = (last + "\n" + prefix, [*locations, page], row)
                        prefix = ""
                if prefix:
                    records.append((prefix, [page], None))
                for index, match in enumerate(matches):
                    end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
                    records.append(
                        (body[match.start() : end].strip(), [page], int(match["number"]))
                    )
                continue
        if not text:
            continue
        administrative = is_procurement_procedure(text)
        anchors = (
            [] if administrative else [match.start() for match in _CLAUSE_START.finditer(text)]
        )
        boundaries = sorted({0, *anchors, len(text)})
        pieces = [
            text[a:b].strip()
            for a, b in zip(boundaries, boundaries[1:], strict=False)
            if text[a:b].strip()
        ]
        if records and pieces and not administrative and not header and 0 not in anchors:
            last, locations, row = records[-1]
            if (
                row is None
                and locations[-1] + 1 == page
                and _UNFINISHED.search(last)
                and not is_procurement_procedure(last)
            ):
                records[-1] = (last + "\n" + pieces.pop(0), [*locations, page], row)
        records.extend((piece, [page], None) for piece in pieces)
    return tuple(
        _node(
            text,
            "paragraph",
            {
                "kind": "pdf_page",
                "page": pages[0],
                **({"pages": pages} if len(pages) > 1 else {}),
                **({"table_row": row} if row is not None else {}),
            },
        )
        for text, pages, row in records
    )


class LightweightDocumentParser:
    """Parse common office files without Torch, OCR, or local ML models."""

    parser_name = "lightweight"
    parser_version = "2"

    def parse(
        self,
        source: bytes | Path,
        mime_type: str,
        *,
        filename: str | None = None,
    ) -> DocumentIR:
        payload = source.read_bytes() if isinstance(source, Path) else source
        if mime_type in {TXT_MIME, MARKDOWN_MIME}:
            return self._plain_text(payload)
        if mime_type == PDF_MIME:
            return self._pdf(payload)
        if mime_type == DOCX_MIME:
            return self._docx(payload)
        if mime_type == XLSX_MIME:
            return self._xlsx(payload)
        raise ValueError(f"unsupported parser MIME type: {mime_type}")

    def _plain_text(self, payload: bytes) -> DocumentIR:
        text = payload.decode("utf-8-sig", errors="strict")
        nodes = tuple(
            _node(
                value,
                "paragraph",
                {
                    "kind": "plain_text",
                    "start_offset": match.start(),
                    "end_offset": match.end(),
                },
            )
            for match in re.finditer(r"[^\r\n]+", text)
            if (value := match.group(0).strip())
        )
        return self._result(nodes)

    def _pdf(self, payload: bytes) -> DocumentIR:
        pages, coverage = self._read_pdf(payload)
        return replace(self._result(_pdf_requirements(pages)), **coverage)

    def parse_source_text(self, payload: bytes, mime_type: str) -> tuple[str, dict]:
        if mime_type in {TXT_MIME, MARKDOWN_MIME}:
            return payload.decode("utf-8-sig"), {}
        if mime_type == PDF_MIME:
            pages, coverage = self._read_pdf(payload, max_pages=300)
            return "\n\n".join(text for _, text in pages), coverage
        document = self.parse(payload, mime_type)
        return "\n\n".join(node.text for node in document.nodes), {}

    def _read_pdf(
        self, payload: bytes, *, max_pages: int | None = None
    ) -> tuple[list[tuple[int, str]], dict]:
        pages: list[tuple[int, str]] = []
        warnings: list[str] = []
        unreadable_pages: list[int] = []
        image_pages: list[int] = []
        reader = PdfReader(io.BytesIO(payload))
        if max_pages is not None and len(reader.pages) > max_pages:
            raise ValueError(f"单份 PDF 最多 {max_pages} 页")
        for page_number, page in enumerate(reader.pages, start=1):
            has_inline = False

            def inspect_operand(operator, *_):
                nonlocal has_inline
                if operator == b"INLINE IMAGE":
                    has_inline = True

            text = (page.extract_text(visitor_operand_before=inspect_operand) or "").strip()
            try:
                resources = page.get("/Resources", DictionaryObject()).get_object()
                if has_inline or _image_resources(resources, reader, set()):
                    image_pages.append(page_number)
            except (ValueError, TypeError, KeyError, RecursionError):
                warnings.append(f"page {page_number} image resources could not be inspected")
            if text:
                pages.append((page_number, text))
            else:
                unreadable_pages.append(page_number)
                warnings.append(f"page {page_number} has no extractable text; OCR is not enabled")
        return pages, {
            "warnings": tuple(warnings),
            "unreadable_pages": tuple(unreadable_pages),
            "image_pages": tuple(image_pages),
            "page_count": len(reader.pages),
        }

    def _docx(self, payload: bytes) -> DocumentIR:
        document = Document(io.BytesIO(payload))
        nodes: list[DocumentNode] = []
        for index, paragraph in enumerate(document.paragraphs):
            text = paragraph.text.strip()
            if not text:
                continue
            style = (paragraph.style.name if paragraph.style else "").lower()
            node_type = "heading" if "heading" in style or "标题" in style else "paragraph"
            nodes.append(
                _node(
                    text,
                    node_type,
                    {"kind": "docx_paragraph", "paragraph_index": index},
                )
            )
        for table_index, table in enumerate(document.tables):
            rows = [
                [cell.text.strip().replace("\n", " ") for cell in row.cells] for row in table.rows
            ]
            text = _markdown_table(rows)
            if text:
                nodes.append(
                    _node(
                        text,
                        "table",
                        {"kind": "docx_paragraph", "table_index": table_index},
                    )
                )
        return self._result(tuple(nodes))

    def _xlsx(self, payload: bytes) -> DocumentIR:
        nodes: list[DocumentNode] = []
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            shared = _xlsx_shared_strings(archive)
            sheet_names = sorted(
                name
                for name in archive.namelist()
                if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", name)
            )
            for sheet_number, name in enumerate(sheet_names, start=1):
                root = ElementTree.fromstring(archive.read(name))
                namespace = _xml_namespace(root.tag)
                for row in root.findall(f".//{{{namespace}}}row"):
                    values: list[str] = []
                    references: list[str] = []
                    for cell in row.findall(f"{{{namespace}}}c"):
                        references.append(cell.attrib.get("r", ""))
                        values.append(_xlsx_cell_value(cell, namespace, shared))
                    if not any(values):
                        continue
                    start = references[0] if references else f"A{sheet_number}"
                    end = references[-1] if references else start
                    nodes.append(
                        _node(
                            " | ".join(values),
                            "table",
                            {
                                "kind": "xlsx_cell",
                                "sheet": f"Sheet{sheet_number}",
                                "cell_range": f"{start}:{end}" if start != end else start,
                            },
                        )
                    )
        return self._result(tuple(nodes))

    def _result(
        self, nodes: tuple[DocumentNode, ...], warnings: tuple[str, ...] = ()
    ) -> DocumentIR:
        return DocumentIR(
            nodes=nodes,
            parser_name=self.parser_name,
            parser_version=self.parser_version,
            warnings=warnings,
        )


def _node(text: str, node_type: str, location: DocumentLocation) -> DocumentNode:
    located = {
        "schema_version": "document-location-v1",
        "quote_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        **location,
    }
    return DocumentNode(text=text, node_type=node_type, location=located)  # type: ignore[arg-type]


def _markdown_table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    width = max(len(row) for row in rows)
    normalized = [row + [""] * (width - len(row)) for row in rows]
    head = normalized[0]
    body = normalized[1:]
    rendered = ["| " + " | ".join(head) + " |", "| " + " | ".join(["---"] * width) + " |"]
    rendered.extend("| " + " | ".join(row) + " |" for row in body)
    return "\n".join(rendered)


def _xml_namespace(tag: str) -> str:
    return tag[1:].split("}", 1)[0] if tag.startswith("{") else ""


def _xlsx_shared_strings(archive: zipfile.ZipFile) -> list[str]:
    try:
        root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
    except KeyError:
        return []
    namespace = _xml_namespace(root.tag)
    return [
        "".join(node.text or "" for node in item.findall(f".//{{{namespace}}}t"))
        for item in root.findall(f"{{{namespace}}}si")
    ]


def _xlsx_cell_value(cell, namespace: str, shared: list[str]) -> str:
    kind = cell.attrib.get("t")
    if kind == "inlineStr":
        return "".join(node.text or "" for node in cell.findall(f".//{{{namespace}}}t"))
    value = cell.find(f"{{{namespace}}}v")
    raw = value.text if value is not None and value.text is not None else ""
    if kind == "s" and raw.isdigit() and int(raw) < len(shared):
        return shared[int(raw)]
    return raw
