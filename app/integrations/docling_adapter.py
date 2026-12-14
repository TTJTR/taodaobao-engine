"""Shared document reader. Heavy imports stay behind the Docling switch."""

import hashlib
import importlib.metadata
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from app.integrations.protocols import DocumentIR, DocumentLocation, DocumentNode

MIME_SUFFIXES = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "text/markdown": ".md",
    "text/html": ".html",
    "text/plain": ".txt",
}


def rich_text_mime(text: str) -> str:
    """Prefer Markdown for plain prose. Accept HTML fragments and full documents."""
    from html.parser import HTMLParser

    class Markup(HTMLParser):
        html = False

        def handle_starttag(self, tag, attrs):
            if tag in {
                "html",
                "body",
                "section",
                "article",
                "p",
                "div",
                "table",
                "h1",
                "h2",
                "h3",
                "h4",
                "h5",
                "h6",
                "ul",
                "ol",
                "blockquote",
                "pre",
                "figure",
                "main",
            }:
                self.html = True

    if text.lstrip().startswith("<"):
        detector = Markup()
        detector.feed(text[:4096])
        if detector.html:
            return "text/html"
    return "text/markdown"


class DoclingAdapter:
    parser_name = "docling"

    def __init__(self, converter: Any | None = None) -> None:
        self._converter = converter
        try:
            self.parser_version = importlib.metadata.version("docling")
        except importlib.metadata.PackageNotFoundError:
            self.parser_version = "not-installed"

    def convert(self, source: bytes | Path, mime_type: str, *, page_range=None):
        suffix = MIME_SUFFIXES.get(mime_type)
        if not suffix:
            raise ValueError(f"unsupported parser MIME type: {mime_type}")
        payload = source.read_bytes() if isinstance(source, Path) else source
        if suffix == ".txt":
            from docling_core.types.doc import DocItemLabel, DoclingDocument

            doc = DoclingDocument(name="text")
            for line in payload.decode("utf-8-sig").splitlines():
                if line.strip():
                    doc.add_text(label=DocItemLabel.PARAGRAPH, text=line.strip())
            return doc
        if self._converter is None:
            self._converter = self._load_converter()
        if suffix in {".html", ".md"}:
            from docling.datamodel.base_models import InputFormat

            result = self._converter.convert_string(
                payload.decode("utf-8-sig"),
                format=InputFormat.HTML if suffix == ".html" else InputFormat.MD,
            )
        else:
            # Keep untrusted upload names out of paths and dispatch by validated MIME.
            with tempfile.TemporaryDirectory(prefix="tdb-doc-") as tmp:
                path = Path(tmp) / ("document" + suffix)
                path.write_bytes(payload)
                options = {"page_range": page_range} if page_range else {}
                result = self._converter.convert(path, **options)
        status = getattr(result, "status", None)
        if status and getattr(status, "value", status) != "success":
            raise ValueError(f"Docling 未完整转换文档：{status}")
        self._lines = (
            {
                p.page_no: [
                    (c.text, c.rect.to_bounding_box().to_top_left_origin(page_height=p.size.height))
                    for c in p.cells
                ]
                for p in getattr(result, "pages", [])
                if p.size
            }
            if suffix == ".pdf"
            else {}
        )
        # A table screenshot can be classified as a table with no readable cells.
        # Consult the parsed bitmap resources as well as the layout labels.
        self._images = {}
        if suffix == ".pdf":
            for p in getattr(result, "pages", []):
                if p.size and p.parsed_page:
                    for image in p.parsed_page.bitmap_resources:
                        box = image.rect.to_bounding_box().to_top_left_origin(p.size.height)
                        if box.area() >= 0.1 * p.size.width * p.size.height:
                            self._images.setdefault(p.page_no, []).append(box)
        return getattr(result, "document", result)

    def parse(self, source: bytes | Path, mime_type: str, *, filename=None, page_range=None):
        if mime_type == "text/plain" and self.parser_version == "not-installed":
            from app.integrations.lightweight_document_parser import LightweightDocumentParser

            return LightweightDocumentParser().parse(source, mime_type, filename=filename)
        document = self.convert(source, mime_type, page_range=page_range)
        ir = self.map_document(document, mime_type)
        if mime_type == "text/plain":
            payload = source.read_bytes() if isinstance(source, Path) else source
            original = payload.decode("utf-8-sig")
            cursor = 0
            for node in ir.nodes:
                start = original.index(node.text, cursor)
                cursor = start + len(node.text)
                node.location.update(start_offset=start, end_offset=cursor)
        return ir

    @staticmethod
    def _load_converter():
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions
        from docling.document_converter import DocumentConverter, PdfFormatOption

        from app.core.config import settings

        options = PdfPipelineOptions(
            generate_parsed_pages=True, do_ocr=False, do_table_structure=True
        )
        if settings.docling_artifacts_path:
            options.artifacts_path = Path(settings.docling_artifacts_path).resolve()
        return DocumentConverter(
            allowed_formats=[
                InputFormat.PDF,
                InputFormat.DOCX,
                InputFormat.PPTX,
                InputFormat.XLSX,
                InputFormat.HTML,
                InputFormat.MD,
            ],
            format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)},
        )

    def parse_source_text(self, payload, mime_type, *, limit=2000):
        from app.integrations.docling_chunks import knowledge_chunks

        doc = self.convert(payload, mime_type)
        if mime_type in {"text/plain", "text/markdown", "text/html"}:
            original = payload.decode("utf-8-sig")
        else:
            original = doc.export_to_markdown()
        coverage = (
            pdf_coverage(doc, getattr(self, "_images", {}))
            if mime_type == "application/pdf"
            else {}
        )
        if (
            coverage.get("page_count")
            and len(coverage["unreadable_pages"]) == coverage["page_count"]
        ):
            raise ValueError("未识别到正文。" + " ".join(coverage["warnings"]))
        chunks = knowledge_chunks(doc, limit)
        return original, {
            **coverage,
            "parser": "docling",
            "parser_version": self.parser_version,
            "_docling_chunks": chunks,
        }

    def map_document(self, document: Any, mime_type: str) -> DocumentIR:
        from app.integrations.docling_tables import append_rows

        nodes: list[DocumentNode] = []
        headings: list[str] = []
        offset = 0
        table_no = 0
        for index, item in enumerate(_items(document)):
            node_type = _node_type(item)
            label = str(_value(item, "label", "")).lower()
            if label in {"page_header", "page_footer", "picture", "caption"}:
                continue
            if node_type == "table" and getattr(getattr(item, "data", None), "grid", None):
                table_no += 1
                location = _map_location(
                    item, mime_type, index=index, text="", section_path=headings, text_offset=offset
                )
                if MIME_SUFFIXES.get(mime_type) == ".xlsx" and item.prov:
                    parent = item.parent.resolve(document)
                    location.update(kind="xlsx_cell", sheet=parent.name)
                    location.pop("start_offset", None)
                    location.pop("end_offset", None)
                first_row = len(nodes)
                append_rows(
                    nodes,
                    item,
                    location,
                    table_no,
                    getattr(self, "_lines", {}).get(location.get("page"), ()),
                )
                if location["kind"] == "plain_text":
                    # Offsets refer to the normalized IR joined by newlines.
                    for node in nodes[first_row:]:
                        node.location.update(
                            start_offset=offset, end_offset=offset + len(node.text)
                        )
                        offset += len(node.text) + 1
                continue
            text = _item_text(item, node_type, document)
            if not text:
                continue
            if node_type == "heading":
                level = max(1, int(_value(item, "level", 1) or 1))
                headings[:] = headings[: level - 1]
                headings.append(text)
            location = _map_location(
                item, mime_type, index=index, text=text, section_path=headings, text_offset=offset
            )
            if MIME_SUFFIXES.get(mime_type) == ".xlsx" and item.prov:
                from app.integrations.docling_tables import excel_range

                location.update(
                    kind="xlsx_cell",
                    sheet=item.parent.resolve(document).name,
                    cell_range=excel_range(item.prov[0].bbox),
                )
                location.pop("start_offset", None)
                location.pop("end_offset", None)
            location["content_kind"] = node_type
            nodes.append(DocumentNode(text=text, node_type=node_type, location=location))
            offset += len(text) + 1
        coverage = (
            pdf_coverage(document, getattr(self, "_images", {}))
            if mime_type == "application/pdf"
            else {}
        )
        return DocumentIR(
            nodes=tuple(nodes),
            parser_name=self.parser_name,
            parser_version=self.parser_version,
            **coverage,
        )


def pdf_coverage(doc, bitmaps=None):
    pages = getattr(doc, "pages", {})
    if not pages:
        return {}
    readable = set()
    images = set()
    warnings = []
    for page, boxes in (bitmaps or {}).items():
        for box in boxes:
            images.add(page)
            warnings.append(
                f"第 {page} 页大图区域 bbox={_bounding_box(box)}（左上原点），未 OCR，需核对"
            )
    for item in _items(doc):
        for prov in getattr(item, "prov", []):
            page = prov.page_no
            if str(item.label) == "picture":
                images.add(page)
                bbox = prov.bbox.to_top_left_origin(page_height=pages[page].size.height)
                warnings.append(
                    f"第 {page} 页图片区域 bbox={_bounding_box(bbox)}（左上原点），未 OCR，需核对"
                )
            elif str(item.label) not in {"page_header", "page_footer", "caption"} and (
                getattr(item, "text", "").strip()
                or (
                    _node_type(item) == "table"
                    and any(c.text.strip() for c in item.data.table_cells)
                )
            ):
                readable.add(page)
    blank = sorted(set(pages) - readable)
    for page in blank:
        size = pages[page].size
        warnings.append(
            f"第 {page} 页无可读正文 bbox={[0, 0, size.width, size.height]}，可能为空白或扫描页"
        )
    return dict(
        page_count=len(pages),
        unreadable_pages=tuple(blank),
        image_pages=tuple(sorted(images)),
        warnings=tuple(warnings),
    )


def _items(document: Any) -> Iterable[Any]:
    iterator = _value(document, "iterate_items")
    if callable(iterator):
        for entry in iterator():
            yield entry[0] if isinstance(entry, tuple) else entry
        return
    for name in ("body", "texts", "tables", "items"):
        value = _value(document, name)
        if isinstance(value, Iterable) and not isinstance(value, str | bytes | dict):
            yield from value


def _node_type(item: Any) -> str:
    label = str(_value(item, "label", _value(item, "type", "paragraph"))).lower()
    if "table" in label:
        return "table"
    if any(token in label for token in ("title", "heading", "section_header")):
        return "heading"
    return "paragraph"


def _item_text(item: Any, node_type: str, document: Any) -> str:
    if node_type == "table":
        for name in ("export_to_markdown", "export_to_html"):
            exporter = _value(item, name)
            if callable(exporter):
                try:
                    value = exporter(document)
                except TypeError:
                    value = exporter()
                if value:
                    return str(value).strip()
    return str(_value(item, "text", "") or "").strip()


def _map_location(
    item: Any,
    mime_type: str,
    *,
    index: int,
    text: str,
    section_path: list[str],
    text_offset: int,
) -> DocumentLocation:
    quote_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    common: DocumentLocation = {
        "schema_version": "document-location-v1",
        "quote_hash": quote_hash,
    }
    if section_path:
        common["section_path"] = list(section_path)
    provenance = _first(_value(item, "prov", ()))
    if mime_type == "application/pdf":
        page = _value(provenance, "page_no", _value(item, "page_no"))
        bbox = _bounding_box(_value(provenance, "bbox", _value(item, "bbox")))
        if page is not None:
            return {
                **common,
                "kind": "pdf_page",
                "page": int(page),
                "pages": [int(page)],
                "bbox": bbox,
                "bounding_box": bbox,
                "coord_origin": str(_value(_value(provenance, "bbox"), "coord_origin", "")),
            }
    elif mime_type.endswith("presentationml.presentation") and provenance:
        return {
            **common,
            "kind": "pptx_shape",
            "slide": provenance.page_no,
            "shape_id": str(_value(item, "self_ref", index)),
        }
    elif mime_type.endswith("wordprocessingml.document"):
        return {
            **common,
            "kind": "docx_paragraph",
            "paragraph_index": int(_value(item, "paragraph_index", index)),
            "table_index": _optional_int(_value(item, "table_index")),
            "row_index": _optional_int(_value(item, "row_index")),
            "column_index": _optional_int(_value(item, "column_index")),
        }
    elif mime_type.endswith("spreadsheetml.sheet"):
        sheet = _value(item, "sheet_name", _value(item, "sheet"))
        cell_range = _value(item, "cell_range")
        if sheet and cell_range:
            return {
                **common,
                "kind": "xlsx_cell",
                "sheet": str(sheet),
                "cell_range": str(cell_range),
            }
    return {
        **common,
        "kind": "plain_text",
        "start_offset": text_offset,
        "end_offset": text_offset + len(text),
    }


def _bounding_box(value: Any) -> list[float] | None:
    if value is None:
        return None
    coordinates = [
        _value(value, "l", _value(value, "x0")),
        _value(value, "t", _value(value, "y0")),
        _value(value, "r", _value(value, "x1")),
        _value(value, "b", _value(value, "y1")),
    ]
    if any(coordinate is None for coordinate in coordinates):
        if isinstance(value, list | tuple) and len(value) == 4:
            coordinates = list(value)
        else:
            return None
    result = [float(coordinate) for coordinate in coordinates]
    return result if all(coordinate >= 0 for coordinate in result) else None


def _value(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _first(value: Any) -> Any:
    if isinstance(value, list | tuple) and value:
        return value[0]
    return value


def _optional_int(value: Any) -> int | None:
    return int(value) if value is not None else None
