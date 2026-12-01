import hashlib
from io import BytesIO

import pytest
from docx import Document
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from app.core.errors import AppError
from app.integrations.lightweight_document_parser import LightweightDocumentParser
from app.services.source_files import validate_source_file


def mixed_source_pdf():
    """Three physical pages: text, inline image only, and text with an image XObject."""
    writer = PdfWriter()
    image = DecodedStreamObject()
    image.set_data(b"\x20")
    image.update(
        {
            NameObject(key): value
            for key, value in {
                "/Type": NameObject("/XObject"),
                "/Subtype": NameObject("/Image"),
                "/Width": NumberObject(1),
                "/Height": NumberObject(1),
                "/ColorSpace": NameObject("/DeviceGray"),
                "/BitsPerComponent": NumberObject(8),
            }.items()
        }
    )
    for index in range(1, 4):
        page = writer.add_blank_page(width=350, height=300)
        resources = DictionaryObject(
            {
                NameObject("/Font"): DictionaryObject(
                    {
                        NameObject("/F1"): DictionaryObject(
                            {
                                NameObject("/Type"): NameObject("/Font"),
                                NameObject("/Subtype"): NameObject("/Type1"),
                                NameObject("/BaseFont"): NameObject("/Helvetica"),
                            }
                        )
                    }
                )
            }
        )
        stream = DecodedStreamObject()
        if index == 2:
            stream.set_data(b"q 80 0 0 80 5 5 cm BI /W 1 /H 1 /BPC 8 /CS /G ID x EI Q")
        else:
            payload = b"BT /F1 12 Tf 10 120 Td (Measured recovery under load) Tj ET"
            if index == 3:
                resources[NameObject("/XObject")] = DictionaryObject(
                    {NameObject("/Im1"): writer._add_object(image)}
                )
                payload += b" q 80 0 0 80 5 5 cm /Im1 Do Q"
            stream.set_data(payload)
        page[NameObject("/Resources")] = resources
        page[NameObject("/Contents")] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def source_docx():
    document = Document()
    document.add_heading("上线复盘", 1)
    document.add_paragraph("验收结果为逐字保留的原文")
    output = BytesIO()
    document.save(output)
    return output.getvalue()


@pytest.mark.parametrize(
    "filename,mime,payload,quote",
    [
        (
            "复盘.md",
            "text/markdown",
            "\ufeff# 上线复盘\r\n验收结果为逐字保留的原文\r\n".encode(),
            "验收结果为逐字保留的原文",
        ),
        ("复盘.txt", "text/plain", "复盘结果保留逐字原文".encode(), "复盘结果保留逐字原文"),
        (
            "复盘.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            source_docx(),
            "验收结果为逐字保留的原文",
        ),
        ("混合.pdf", "application/pdf", mixed_source_pdf(), "Measured recovery under load"),
    ],
    ids=["markdown", "text", "docx", "mixed-pdf"],
)
def test_source_formats_and_pdf_image_coverage(filename, mime, payload, quote):
    info = validate_source_file(payload, filename, mime)
    assert info["file_sha256"] == hashlib.sha256(payload).hexdigest()
    content, coverage = LightweightDocumentParser().parse_source_text(payload, mime)
    assert quote in content
    if mime == "application/pdf":
        assert coverage["unreadable_pages"] == (2,)
        assert coverage["image_pages"] == (2, 3)
        assert coverage["page_count"] == 3
    elif mime == "text/markdown":
        assert content == payload.decode("utf-8-sig")


@pytest.mark.parametrize("name,mime,payload,code", [
    ("bad.exe", "text/plain", b"text", 415),
    ("wrong.pdf", "text/plain", b"hello", 415),
    ("fake.docx", "application/octet-stream", b"not zip", 422),
    ("binary.txt", "text/plain", b"\x00binary", 422),
])
def test_invalid_source_uploads_are_rejected(name, mime, payload, code):
    with pytest.raises(AppError) as rejected:
        validate_source_file(payload, name, mime)
    assert rejected.value.status_code == code
