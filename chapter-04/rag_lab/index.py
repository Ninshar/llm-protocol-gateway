"""Chunk once, build dense + BM25 indexes, and fuse their rankings with RRF."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import (
    BM25_DIR,
    CHUNK_OVERLAP,
    CHUNK_SIZE,
    CORPUS_DIR,
    EMBED_MODEL_NAME,
    MODEL_CACHE_DIR,
    PROJECT,
    RRF_K,
    TOP_K,
    VECTOR_DIR,
)
from .corpus import corpus_files


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def create_embed_model():
    """Load the real pretrained BGE embedding model (not a hash/fake embedder)."""
    from llama_index.embeddings.huggingface import HuggingFaceEmbedding

    return HuggingFaceEmbedding(
        model_name=EMBED_MODEL_NAME,
        cache_folder=str(MODEL_CACHE_DIR),
        embed_batch_size=16,
        normalize=True,
        device="cpu",
        show_progress_bar=False,
    )


def _title_for(text: str, fallback: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip()
        if stripped and not stripped.startswith("---") and ":" not in stripped[:20]:
            return stripped[:80]
    return fallback


def load_and_chunk(corpus_dir: Path = CORPUS_DIR) -> tuple[list, list[dict]]:
    """Read the material copy with LlamaIndex Documents and produce shared nodes."""

    from llama_index.core import Document
    from llama_index.core.node_parser import MarkdownNodeParser, SentenceSplitter
    from llama_index.core.schema import MetadataMode

    corpus_dir = Path(corpus_dir)
    documents = []
    for path in corpus_files(corpus_dir):
        text = path.read_text(encoding="utf-8")
        source = path.relative_to(corpus_dir).as_posix()
        documents.append(
            Document(
                text=text,
                id_=hashlib.sha256(source.encode("utf-8")).hexdigest()[:24],
                metadata={
                    "project": PROJECT,
                    "source": source,
                    "file_type": path.suffix.lower(),
                    "title": _title_for(text, path.name),
                },
            )
        )

    splitter = SentenceSplitter(
        chunk_size=CHUNK_SIZE,
        chunk_overlap=CHUNK_OVERLAP,
    )
    markdown_parser = MarkdownNodeParser()
    nodes: list = []
    chunk_index = 0
    for document in documents:
        if document.metadata["file_type"] == ".md":
            parsed = markdown_parser.get_nodes_from_documents([document])
        else:
            parsed = [document]
        for node in splitter.get_nodes_from_documents(parsed):
            text = node.get_content(metadata_mode=MetadataMode.NONE).strip()
            body_lines = [
                line
                for line in text.splitlines()
                if line.strip() and not line.lstrip().startswith("#") and line.strip() != "---"
            ]
            if not body_lines:
                continue
            metadata = dict(node.metadata)
            source = metadata["source"]
            node_id = hashlib.sha256(
                f"{source}|{chunk_index}|{text}".encode("utf-8")
            ).hexdigest()[:24]
            node.set_content(text)
            node.id_ = node_id
            node.metadata = {
                "project": PROJECT,
                "source": source,
                "file_type": metadata["file_type"],
                "title": metadata["title"],
            }
            # Metadata is kept for source display and excluded from embedding text,
            # so the vector and BM25 indexes both see exactly the same text.
            node.excluded_embed_metadata_keys = list(node.metadata)
            node.excluded_llm_metadata_keys = list(node.metadata)
            nodes.append(node)
            chunk_index += 1
    if not nodes:
        raise RuntimeError(f"no chunks were produced from {corpus_dir}")
    return nodes, [document.metadata for document in documents]


def bm25_tokens(text: str) -> list[str]:
    """Chinese-friendly sparse tokens: ASCII words/identifiers + CJK bigrams."""

    lowered = text.lower()
    tokens = re.findall(r"[a-z0-9_]+", lowered)
    for run in re.findall(r"[\u4e00-\u9fff]+", lowered):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[index : index + 2] for index in range(len(run) - 1))
    return tokens


def _bm25_retriever(nodes: list):
    """Build LlamaIndex's BM25Retriever from the same node set."""

    from llama_index.core.schema import MetadataMode, TextNode
    from llama_index.retrievers.bm25 import BM25Retriever

    segmented = []
    for node in nodes:
        sparse_node = TextNode(
            text=" ".join(bm25_tokens(node.get_content(metadata_mode=MetadataMode.NONE))),
            id_=node.node_id,
            metadata=dict(node.metadata),
        )
        sparse_node.excluded_embed_metadata_keys = list(node.metadata)
        sparse_node.excluded_llm_metadata_keys = list(node.metadata)
        segmented.append(sparse_node)
    # Pre-tokenized nodes are matched with the same regex on the query.
    return BM25Retriever.from_defaults(
        nodes=segmented,
        similarity_top_k=TOP_K,
        token_pattern=r"(?u)\b\w+\b",
        skip_stemming=True,
    )


@dataclass
class Hit:
    node_id: str
    source: str
    text: str
    score: float
    dense_rank: int | None = None
    bm25_rank: int | None = None
    dense_score: float | None = None
    bm25_score: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def snippet(self, limit: int = 78) -> str:
        clean = re.sub(r"\s+", " ", self.text).strip()
        return clean if len(clean) <= limit else clean[:limit].rstrip() + "…"


def fuse_rrf(
    dense_hits: list[Hit],
    bm25_hits: list[Hit],
    *,
    k: int = RRF_K,
    top_k: int = TOP_K,
) -> list[Hit]:
    """Reciprocal Rank Fusion: score = sum 1 / (k + rank) for each list."""

    merged: dict[str, Hit] = {}
    for list_name, hits in (("dense", dense_hits), ("bm25", bm25_hits)):
        for rank, hit in enumerate(hits, start=1):
            entry = merged.get(hit.node_id)
            if entry is None:
                entry = Hit(
                    node_id=hit.node_id,
                    source=hit.source,
                    text=hit.text,
                    score=0.0,
                )
                merged[hit.node_id] = entry
            entry.score += 1.0 / (k + rank)
            if list_name == "dense":
                entry.dense_rank = rank
                entry.dense_score = hit.score
            else:
                entry.bm25_rank = rank
                entry.bm25_score = hit.score
    ranked = sorted(
        merged.values(),
        key=lambda hit: (
            -hit.score,
            min(
                hit.dense_rank if hit.dense_rank is not None else 10**9,
                hit.bm25_rank if hit.bm25_rank is not None else 10**9,
            ),
            hit.source,
            hit.node_id,
        ),
    )
    return ranked[:top_k]


class HybridIndex:
    def __init__(self, nodes: list, vector_index, embed_model, bm25_retriever, dimension: int):
        self.nodes = nodes
        self.vector_index = vector_index
        self.embed_model = embed_model
        self.bm25_retriever = bm25_retriever
        self.dimension = dimension
        self._original = {node.node_id: node for node in nodes}

    @classmethod
    def build(cls, *, corpus_dir: Path = CORPUS_DIR) -> "HybridIndex":
        """Build both indexes from one node batch, persist them, and return them."""
        from llama_index.core import StorageContext, VectorStoreIndex
        from llama_index.core.schema import MetadataMode

        nodes, _documents = load_and_chunk(corpus_dir)
        if VECTOR_DIR.exists():
            shutil.rmtree(VECTOR_DIR)
        if BM25_DIR.exists():
            shutil.rmtree(BM25_DIR)
        VECTOR_DIR.mkdir(parents=True, exist_ok=True)
        BM25_DIR.mkdir(parents=True, exist_ok=True)

        # Persist the BM25 input snapshot before VectorStoreIndex may attach
        # embeddings to these node objects.
        snapshot = {
            "created_at": utc_now(),
            "embedding_model": EMBED_MODEL_NAME,
            "nodes": [
                {
                    "node_id": node.node_id,
                    "text": node.get_content(metadata_mode=MetadataMode.NONE),
                    "metadata": dict(node.metadata),
                }
                for node in nodes
            ],
        }
        (BM25_DIR / "nodes.json").write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        embed_model = create_embed_model()
        dimension = len(embed_model.get_query_embedding("维度检查"))
        storage_context = StorageContext.from_defaults()
        vector_index = VectorStoreIndex(
            nodes,
            storage_context=storage_context,
            embed_model=embed_model,
            show_progress=False,
        )
        storage_context.persist(persist_dir=str(VECTOR_DIR))
        (VECTOR_DIR / "manifest.json").write_text(
            json.dumps(
                {
                    "created_at": utc_now(),
                    "embedding_model": EMBED_MODEL_NAME,
                    "dimension": dimension,
                    "node_count": len(nodes),
                    "node_ids": [node.node_id for node in nodes],
                    "chunk_size": CHUNK_SIZE,
                    "chunk_overlap": CHUNK_OVERLAP,
                    "persisted_files": sorted(
                        path.name for path in VECTOR_DIR.iterdir() if path.is_file()
                    ),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        bm25 = _bm25_retriever(nodes)
        # BM25Retriever.persist leaves bm25s's tqdm progress bar enabled; call
        # the underlying serialization directly so run evidence stays clean.
        bm25.bm25.save(str(BM25_DIR), corpus=bm25.corpus, show_progress=False)
        (BM25_DIR / "manifest.json").write_text(
            json.dumps(
                {
                    "created_at": snapshot["created_at"],
                    "node_count": len(nodes),
                    "node_ids": [node.node_id for node in nodes],
                    "tokenizer": "ASCII word/identifier + CJK character bigrams",
                    "retriever": "llama_index.retrievers.bm25.BM25Retriever",
                    "top_k": TOP_K,
                    "persisted_files": sorted(
                        path.name for path in BM25_DIR.iterdir() if path.is_file()
                    ),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return cls(nodes, vector_index, embed_model, bm25, dimension)

    @classmethod
    def load(cls) -> "HybridIndex":
        """Reload the persisted vector index and BM25 node snapshot from disk."""
        from llama_index.core import StorageContext, load_index_from_storage
        from llama_index.core.schema import TextNode
        import bm25s
        from llama_index.retrievers.bm25 import BM25Retriever

        nodes_file = BM25_DIR / "nodes.json"
        if not nodes_file.exists() or not VECTOR_DIR.exists():
            raise FileNotFoundError(
                f"index storage is missing; run the build step first ({VECTOR_DIR}, {BM25_DIR})"
            )
        snapshot = json.loads(nodes_file.read_text(encoding="utf-8"))
        nodes = []
        for item in snapshot["nodes"]:
            node = TextNode(
                text=item["text"],
                id_=item["node_id"],
                metadata=item["metadata"],
            )
            node.excluded_embed_metadata_keys = list(item["metadata"])
            node.excluded_llm_metadata_keys = list(item["metadata"])
            nodes.append(node)
        embed_model = create_embed_model()
        storage_context = StorageContext.from_defaults(persist_dir=str(VECTOR_DIR))
        vector_index = load_index_from_storage(storage_context, embed_model=embed_model)
        manifest = json.loads((VECTOR_DIR / "manifest.json").read_text(encoding="utf-8"))
        loaded_bm25 = bm25s.BM25.load(str(BM25_DIR), load_corpus=True)
        bm25 = BM25Retriever(
            existing_bm25=loaded_bm25,
            similarity_top_k=TOP_K,
            skip_stemming=True,
            token_pattern=r"(?u)\b\w+\b",
        )
        return cls(
            nodes,
            vector_index,
            embed_model,
            bm25,
            int(manifest["dimension"]),
        )

    @property
    def node_count(self) -> int:
        return len(self.nodes)

    @property
    def node_ids(self) -> list[str]:
        return [node.node_id for node in self.nodes]

    def dense_retrieve(self, question: str, top_k: int = TOP_K) -> list[Hit]:
        """Vector retrieval with the real BGE embedding model."""
        from llama_index.core.schema import MetadataMode

        results = self.vector_index.as_retriever(similarity_top_k=top_k).retrieve(question)
        return [
            Hit(
                node_id=item.node.node_id,
                source=item.node.metadata["source"],
                text=item.node.get_content(metadata_mode=MetadataMode.NONE),
                score=float(item.score or 0.0),
            )
            for item in results
        ]

    def bm25_retrieve(self, question: str, top_k: int = TOP_K) -> list[Hit]:
        from llama_index.core.schema import MetadataMode

        query = " ".join(bm25_tokens(question))
        results = self.bm25_retriever.retrieve(query)
        hits: list[Hit] = []
        for item in results[:top_k]:
            original = self._original[item.node.node_id]
            hits.append(
                Hit(
                    node_id=original.node_id,
                    source=original.metadata["source"],
                    text=original.get_content(metadata_mode=MetadataMode.NONE),
                    score=float(item.score or 0.0),
                )
            )
        return hits

    def hybrid_retrieve(self, question: str, top_k: int = TOP_K) -> list[Hit]:
        dense = self.dense_retrieve(question, top_k=top_k)
        sparse = self.bm25_retrieve(question, top_k=top_k)
        return fuse_rrf(dense, sparse, k=RRF_K, top_k=top_k)

    def sample_chunk(
        self,
        source: str = "docs/session-rules.md",
        *,
        prefer: str | None = None,
    ) -> dict | None:
        from llama_index.core.schema import MetadataMode

        candidates = [node for node in self.nodes if node.metadata["source"] == source]
        if prefer:
            preferred = [
                node
                for node in candidates
                if prefer in node.get_content(metadata_mode=MetadataMode.NONE)
            ]
            candidates = preferred or candidates
        for node in candidates:
            if node.metadata["source"] == source:
                text = node.get_content(metadata_mode=MetadataMode.NONE)
                return {
                    "node_id": node.node_id,
                    "source": source,
                    "title": node.metadata.get("title", ""),
                    "text": text,
                    "characters": len(text),
                }
        return None


def load_node_snapshot() -> list[dict]:
    data = json.loads((BM25_DIR / "nodes.json").read_text(encoding="utf-8"))
    return data["nodes"]
