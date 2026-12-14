"""Docling-native chunk boundaries; no model download for character budgeting."""

import hashlib


def knowledge_chunks(document, limit: int = 2000) -> list[dict]:
    from docling_core.transforms.chunker.hierarchical_chunker import (
        ChunkingDocSerializer,
        ChunkingSerializerProvider,
    )
    from docling_core.transforms.chunker.hybrid_chunker import HybridChunker
    from docling_core.transforms.chunker.tokenizer.base import BaseTokenizer
    from docling_core.transforms.serializer.markdown import MarkdownTableSerializer

    class TableProvider(ChunkingSerializerProvider):
        def get_serializer(self, doc):
            return ChunkingDocSerializer(doc=doc, table_serializer=MarkdownTableSerializer())

    class CharacterBudget(BaseTokenizer):
        def count_tokens(self, text: str) -> int:
            return len(text)

        def get_max_tokens(self) -> int:
            return limit

        def get_tokenizer(self):
            return len

    chunker = HybridChunker(
        tokenizer=CharacterBudget(),
        serializer_provider=TableProvider(),
        repeat_table_header=True,
        omit_header_on_overflow=False,
        merge_peers=False,
    )
    chunks = []
    for part in chunker.chunk(dl_doc=document):
        if not part.text.strip():
            continue
        items = part.meta.doc_items
        pages = sorted({p.page_no for item in items for p in item.prov})
        body = part.text.strip()
        text = chunker.contextualize(part).strip()
        if len(text) > limit:
            raise ValueError("Docling 分块上下文超出限制，请缩短章节标题或表头")
        chunks.append(
            {
                "text": text,
                "body": body,
                "headings": list(part.meta.headings or []),
                "page": pages[0] if pages else None,
                "pages": pages,
                "items": [item.self_ref for item in items],
                "chunk_sha256": hashlib.sha256(text.encode()).hexdigest(),
            }
        )
    if not chunks:
        raise ValueError("Docling 未提取到可用正文，请检查扫描页或图片区域")
    return chunks
