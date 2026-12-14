"""Validate uploads before handing them to either parser."""

import hashlib
import io
import re
import zipfile
from pathlib import PurePosixPath

from app.core.config import settings
from app.core.errors import AppError, ErrorCode
from app.integrations.lightweight_document_parser import (
    DOCX_MIME,
    MARKDOWN_MIME,
    PDF_MIME,
    TXT_MIME,
    XLSX_MIME,
)
from app.services.tender_parse_worker import PPTX_MIME, read_and_validate_tender_source

MAX_SOURCE_FILE_BYTES = 10 * 1024 * 1024
MAX_SOURCE_TEXT_CHARACTERS = 200_000
_FILE_TYPES = {".pdf": PDF_MIME, ".docx": DOCX_MIME, ".md": MARKDOWN_MIME, ".txt": TXT_MIME}


def validate_source_file(payload: bytes, filename: str, content_type: str) -> dict:
    name = PurePosixPath(filename.replace("\\", "/")).name.strip()
    mime = _FILE_TYPES.get(PurePosixPath(name).suffix.lower())
    if settings.use_docling:
        mime = {".pptx": PPTX_MIME, ".xlsx": XLSX_MIME}.get(
            PurePosixPath(name).suffix.lower(), mime
        )
    if not mime:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "资料文件只支持 PDF、DOCX、Markdown 和 TXT",
            status_code=415,
        )
    if not name or len(name) > 255 or re.search(r"[\x00-\x1f\x7f]", name):
        raise AppError(ErrorCode.VALIDATION_FAILED, "文件名无效", status_code=422)
    if len(payload) > MAX_SOURCE_FILE_BYTES:
        raise AppError(ErrorCode.VALIDATION_FAILED, "资料文件不能超过 10 MiB", status_code=413)
    if not payload:
        raise AppError(ErrorCode.VALIDATION_FAILED, "资料文件为空", status_code=422)
    supplied = content_type.partition(";")[0].strip().lower()
    acceptable = {mime, "", "application/octet-stream"}
    if mime == MARKDOWN_MIME:
        acceptable.update({TXT_MIME, "text/x-markdown"})
    if supplied not in acceptable:
        raise AppError(ErrorCode.VALIDATION_FAILED, "文件 MIME 类型与扩展名不一致", status_code=415)
    if mime in {MARKDOWN_MIME, TXT_MIME}:
        try:
            text = payload.decode("utf-8-sig")
            if not text.strip() or re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f]", text):
                raise ValueError("empty or binary content")
            if len(text) > MAX_SOURCE_TEXT_CHARACTERS:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "单份资料正文不能超过 200,000 字符",
                    status_code=413,
                )
        except ValueError as exc:
            raise AppError(
                ErrorCode.VALIDATION_FAILED, "文本文件须为非空 UTF-8 正文", status_code=422
            ) from exc
    else:
        try:
            read_and_validate_tender_source(payload, mime, name)
            if mime == DOCX_MIME:
                with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                    parts = set(archive.namelist())
                if not {"word/document.xml", "_rels/.rels"} <= parts or any(
                    part.casefold() == "word/vbaproject.bin"
                    or part.casefold().startswith("word/activex/")
                    for part in parts
                ):
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        "DOCX 文件缺少正文部件或包含活动内容",
                        status_code=422,
                    )
        except AppError as exc:
            raise AppError(
                ErrorCode.VALIDATION_FAILED, exc.message, status_code=exc.status_code
            ) from exc
    return {
        "filename": name,
        "mime_type": mime,
        "byte_size": len(payload),
        "file_sha256": hashlib.sha256(payload).hexdigest(),
    }
