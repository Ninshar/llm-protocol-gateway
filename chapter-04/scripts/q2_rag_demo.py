"""Build, compare, answer, update materials to 20 minutes, rebuild, and requery."""

from __future__ import annotations

import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

CHAPTER_DIR = Path(__file__).resolve().parents[1]
if str(CHAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(CHAPTER_DIR))

from rag_lab.config import (  # noqa: E402
    BM25_DIR,
    CORPUS_DIR,
    EVIDENCE_DIR,
    EMBED_MODEL_NAME,
    GENERATION_MODEL,
    QUESTION,
    STALE_VALIDITY_PATTERNS,
    STORAGE_DIR,
    VECTOR_DIR,
    CHUNK_SIZE,
    CHUNK_OVERLAP,
    RRF_K,
)
from rag_lab.corpus import (  # noqa: E402
    apply_validity_update,
    corpus_manifest,
    reset_corpus,
    stale_validity_occurrences,
)
from rag_lab.generate import answer_with_deepseek  # noqa: E402
from rag_lab.index import HybridIndex  # noqa: E402


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class PhaseLog:
    def __init__(self, filename: str) -> None:
        self.path = EVIDENCE_DIR / filename
        self.lines: list[str] = []

    def __call__(self, message: str = "") -> None:
        print(message, flush=True)
        self.lines.append(message)

    def save(self) -> None:
        self.path.write_text("\n".join(self.lines) + "\n", encoding="utf-8")


def _print_hits(log: PhaseLog, title: str, hits: list, kind: str) -> None:
    log(f"[{title}] top-{len(hits)}")
    for rank, hit in enumerate(hits, start=1):
        if kind == "rrf":
            detail = f"rrf={hit.score:.5f} dense#{hit.dense_rank} bm25#{hit.bm25_rank}"
        else:
            detail = f"score={hit.score:.4f}"
        log(f"  {rank}. {detail} · {hit.source} · {hit.snippet(64)}")


def _write_evidence(filename: str, payload: dict) -> None:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    (EVIDENCE_DIR / filename).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _validate_answer(answer: dict, expected_minutes: int, *, allowed_minutes: int | None = None) -> dict:
    text = answer["answer"]
    citations = answer["cited_evidence"]
    checks = {
        "answer_is_nonempty": bool(text.strip()),
        "citations_present": bool(answer["cited_ids"]),
        "all_citation_ids_valid": not answer["invalid_citations"],
        "cites_session_rules_or_code": any(
            item["source"] in {"docs/session-rules.md", "app/session.py"}
            for item in citations
        ),
        "contains_expected_minutes": f"{expected_minutes}" in text and "分钟" in text,
    }
    if allowed_minutes is not None:
        checks["does_not_use_old_minutes"] = f"{allowed_minutes} 分钟" not in text and f"{allowed_minutes}分钟" not in text
    failed = [name for name, ok in checks.items() if not ok]
    if failed:
        raise RuntimeError(
            "answer validation failed: "
            + ", ".join(failed)
            + f"\nanswer={text!r}\nanswer_payload={json.dumps(answer, ensure_ascii=False)}"
        )
    return checks


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)

    print("=" * 78)
    print("第二题：LlamaIndex 向量 + BM25 混合检索（RRF）")
    print("=" * 78)
    reset_corpus(CORPUS_DIR)
    if STORAGE_DIR.exists():
        shutil.rmtree(STORAGE_DIR)
    print(f"[RESET] 作业资料副本已从 corpus_initial 恢复（初始规则 30 分钟）")
    print(f"[RESET] 旧索引目录已清理：{STORAGE_DIR}")

    # ------------------------------------------------------------------
    # Phase 1: build and persist both indexes
    # ------------------------------------------------------------------
    log1 = PhaseLog("q2_phase1_build.log")
    log1("[PHASE 1] 建立索引并保存 · " + now_iso())
    log1(f"[READ] Python + LlamaIndex Document 读取资料目录：{CORPUS_DIR}")
    log1(f"[EMBEDDING] 真实预训练模型 {EMBED_MODEL_NAME}（CPU）")
    index = HybridIndex.build(corpus_dir=CORPUS_DIR)
    manifest = corpus_manifest(CORPUS_DIR)
    log1(f"[CORPUS] {manifest['file_count']} 个资料文件 -> {index.node_count} 个节点（同一批节点供两路索引使用）")
    log1(f"[SPLITTER] SentenceSplitter · chunk_size={CHUNK_SIZE} · overlap={CHUNK_OVERLAP}")
    log1(f"[EMBEDDING] model={EMBED_MODEL_NAME} · dimension={index.dimension}")
    vector_files = sorted(path.name for path in VECTOR_DIR.iterdir() if path.is_file())
    log1(f"[SAVE] vector index -> {VECTOR_DIR}")
    log1(f"       files={', '.join(vector_files)}")
    log1(f"[SAVE] BM25 nodes -> {BM25_DIR / 'nodes.json'} · manifest -> {BM25_DIR / 'manifest.json'}")
    log1(f"[BM25] tokenizer=ASCII words + CJK character bigrams · nodes={index.node_count}")
    log1("[RELOAD] 从磁盘重新加载两路索引 ...")
    index = HybridIndex.load()
    log1(f"[RELOAD OK] nodes={index.node_count} · dimension={index.dimension}")
    sample = index.sample_chunk("docs/session-rules.md", prefer="30 分钟")
    if sample is None:
        raise RuntimeError("sample chunk source not found")
    log1("[SAMPLE CHUNK]")
    log1(f"  node_id={sample['node_id']}")
    log1(f"  source=docs/session-rules.md · title={sample['title']} · chars={sample['characters']}")
    for line in sample["text"].splitlines():
        log1(f"  | {line}")
    log1("[BUILD DONE] 两路索引已持久化，后续查询均从磁盘加载。")
    log1.save()

    _write_evidence(
        "q2_01_build.json",
        {
            "generated_at": now_iso(),
            "corpus_version": "initial-30-minutes",
            "corpus": manifest,
            "document_count": manifest["file_count"],
            "node_count": index.node_count,
            "embedding": {
                "model": EMBED_MODEL_NAME,
                "dimension": index.dimension,
                "device": "cpu",
                "real_pretrained": True,
            },
            "splitter": {
                "name": "SentenceSplitter (with MarkdownNodeParser for .md)",
                "chunk_size": CHUNK_SIZE,
                "chunk_overlap": CHUNK_OVERLAP,
            },
            "vector_store": {
                "path": str(VECTOR_DIR),
                "files": vector_files,
            },
            "bm25_store": {
                "path": str(BM25_DIR),
                "retriever": "llama_index.retrievers.bm25.BM25Retriever",
                "tokenizer": "ASCII word/identifier + CJK character bigrams",
                "nodes_file": str(BM25_DIR / "nodes.json"),
            },
            "sample_chunk": sample,
            "nodes": [
                {
                    "node_id": node.node_id,
                    "source": node.metadata["source"],
                    "text": node.get_content(),
                }
                for node in index.nodes
            ],
            "reloaded_from_disk": True,
        },
    )

    # ------------------------------------------------------------------
    # Phase 2: compare three retrieval modes and generate a cited answer
    # ------------------------------------------------------------------
    log2 = PhaseLog("q2_phase2_compare.log")
    log2("[PHASE 2] 查询对比与回答 · " + now_iso())
    log2(f"[QUESTION] {QUESTION}")
    dense = index.dense_retrieve(QUESTION)
    sparse = index.bm25_retrieve(QUESTION)
    hybrid = index.hybrid_retrieve(QUESTION)
    _print_hits(log2, "VECTOR / BGE", dense, "dense")
    _print_hits(log2, "BM25 / KEYWORD", sparse, "bm25")
    _print_hits(log2, "RRF HYBRID", hybrid, "rrf")
    log2(f"[RRF] k={RRF_K} · score = sum(1 / ({RRF_K} + rank)) over vector and BM25 lists")
    log2(f"[EVIDENCE] 将 RRF 前 {len(hybrid)} 条证据交给真实模型 {GENERATION_MODEL} ...")
    answer1 = answer_with_deepseek(QUESTION, hybrid)
    usage1 = answer1.get("usage") or {}
    log2(
        f"[MODEL] {answer1['model']} · latency={answer1['latency_s']}s"
        f" · tokens prompt={usage1.get('prompt_tokens')} completion={usage1.get('completion_tokens')}"
        f" total={usage1.get('total_tokens')}"
    )
    log2("[ANSWER]")
    for line in answer1["answer"].splitlines():
        log2(f"  {line}")
    log2("[CITED SOURCES]")
    for item in answer1["cited_evidence"]:
        log2(f"  [{item['id']}] {item['source']} · {item['excerpt'].replace(chr(10), ' ')[:120]}")
    checks1 = _validate_answer(answer1, 30)
    log2(f"[VALIDATED] {checks1}")
    log2.save()
    _write_evidence(
        "q2_02_query.json",
        {
            "generated_at": now_iso(),
            "corpus_version": "initial-30-minutes",
            "question": QUESTION,
            "dense": [hit.to_dict() for hit in dense],
            "bm25": [hit.to_dict() for hit in sparse],
            "hybrid": [hit.to_dict() for hit in hybrid],
            "rrf_k": RRF_K,
            "answer": answer1,
            "validation": checks1,
        },
    )

    # ------------------------------------------------------------------
    # Phase 3: change materials to 20 minutes, rebuild both indexes, requery
    # ------------------------------------------------------------------
    log3 = PhaseLog("q2_phase3_update.log")
    log3("[PHASE 3] 资料改为 20 分钟 → 重建两路索引 → 重新查询 · " + now_iso())
    old_ids = set(index.node_ids)
    old_nodes = {node.node_id: node for node in index.nodes}
    old_stale_ids = {
        node_id
        for node_id, node in old_nodes.items()
        if any(pattern in node.get_content() for pattern in STALE_VALIDITY_PATTERNS)
    }
    changes = apply_validity_update(CORPUS_DIR, minutes=20)
    log3(f"[EDIT] 作业资料副本已修改为 20 分钟（{len(changes)} 个文件）")
    for change in changes:
        parts = []
        for old, count in change["replacements"].items():
            if old == "updated date":
                parts.append(f"updated date ×{count}")
            else:
                parts.append(f"'{old}' ×{count}")
        log3(f"  - {change['file']}: " + ", ".join(parts))
    stale_files = stale_validity_occurrences(CORPUS_DIR)
    log3(f"[CHECK FILES] 当前资料中残留的 30 分钟表述：{len(stale_files)}")
    if stale_files:
        raise RuntimeError(f"stale validity text remains in files: {stale_files}")
    log3("[REBUILD] 同步重建向量索引与 BM25 索引（旧目录移除后重建） ...")
    updated = HybridIndex.build(corpus_dir=CORPUS_DIR)
    updated = HybridIndex.load()
    new_ids = set(updated.node_ids)
    removed = sorted(old_ids - new_ids)
    added = sorted(new_ids - old_ids)
    removed_sources = sorted({old_nodes[node_id].metadata["source"] for node_id in removed})
    log3(f"[REINDEX] nodes {len(old_ids)} -> {len(new_ids)} · removed={len(removed)} · added={len(added)}")
    log3(f"[REINDEX] removed node sources={removed_sources}")
    stale_old_in_current = sorted(old_stale_ids & new_ids)
    unchanged_kept = sorted((old_ids - old_stale_ids) & new_ids)
    log3(
        f"[CHECK OLD NODES] old 30-minute chunks still present: {len(stale_old_in_current)}"
        f" · unchanged node ids retained: {len(unchanged_kept)}"
    )
    if stale_old_in_current:
        raise RuntimeError(f"stale old node ids remain indexed: {stale_old_in_current}")
    stale_in_nodes = []
    for node in updated.nodes:
        text = node.get_content()
        for pattern in STALE_VALIDITY_PATTERNS:
            if pattern in text:
                stale_in_nodes.append(
                    {"node_id": node.node_id, "source": node.metadata["source"], "pattern": pattern}
                )
    log3(f"[CHECK NODES] stale 30-minute patterns in current nodes: {len(stale_in_nodes)}")
    if stale_in_nodes:
        raise RuntimeError(f"stale validity text remains in index nodes: {stale_in_nodes}")
    new_hybrid = updated.hybrid_retrieve(QUESTION)
    _print_hits(log3, "HYBRID AFTER UPDATE", new_hybrid, "rrf")
    log3(f"[EVIDENCE] 将更新后的 RRF 前 {len(new_hybrid)} 条证据交给真实模型 ...")
    answer2 = answer_with_deepseek(QUESTION, new_hybrid)
    usage2 = answer2.get("usage") or {}
    log3(
        f"[MODEL] {answer2['model']} · latency={answer2['latency_s']}s"
        f" · tokens prompt={usage2.get('prompt_tokens')} completion={usage2.get('completion_tokens')}"
        f" total={usage2.get('total_tokens')}"
    )
    log3("[ANSWER]")
    for line in answer2["answer"].splitlines():
        log3(f"  {line}")
    log3("[CITED SOURCES]")
    for item in answer2["cited_evidence"]:
        log3(f"  [{item['id']}] {item['source']} · {item['excerpt'].replace(chr(10), ' ')[:120]}")
    checks2 = _validate_answer(answer2, 20, allowed_minutes=30)
    log3(f"[VALIDATED] {checks2}")
    log3("[UPDATE DONE] 当前检索只使用 20 分钟版本的新分块。")
    log3.save()
    _write_evidence(
        "q2_03_update.json",
        {
            "generated_at": now_iso(),
            "corpus_version": "updated-20-minutes",
            "changes": changes,
            "old_node_count": len(old_ids),
            "new_node_count": len(new_ids),
            "removed_node_ids": removed,
            "added_node_ids": added,
            "removed_node_sources": removed_sources,
            "old_stale_node_ids": sorted(old_stale_ids),
            "old_stale_node_ids_still_in_current_index": stale_old_in_current,
            "unchanged_node_ids_retained": unchanged_kept,
            "stale_patterns_in_current_nodes": stale_in_nodes,
            "stale_patterns_in_files": stale_files,
            "hybrid_after": [hit.to_dict() for hit in new_hybrid],
            "answer": answer2,
            "validation": checks2,
        },
    )

    combined = "\n\n".join(log.lines and "\n".join(log.lines) for log in (log1, log2, log3))
    (EVIDENCE_DIR / "q2_rag_session.log").write_text(combined + "\n", encoding="utf-8")
    summary = {
        "generated_at": now_iso(),
        "question": QUESTION,
        "initial_answer": answer1["answer"],
        "initial_citations": answer1["cited_evidence"],
        "updated_answer": answer2["answer"],
        "updated_citations": answer2["cited_evidence"],
        "initial_node_count": len(old_ids),
        "updated_node_count": len(new_ids),
        "removed_node_ids": removed,
        "added_node_ids": added,
        "embedding_model": EMBED_MODEL_NAME,
        "embedding_dimension": updated.dimension,
        "generation_model": answer1["model"],
        "answer_model_updated": answer2["model"],
        "vector_store": str(VECTOR_DIR),
        "bm25_store": str(BM25_DIR),
        "corpus_version": "updated-20-minutes",
    }
    _write_evidence("q2_summary.json", summary)
    print("\n" + "=" * 78)
    print(f"[DONE] initial answer: {answer1['answer'].replace(chr(10), ' ')}")
    print(f"[DONE] updated answer: {answer2['answer'].replace(chr(10), ' ')}")
    print(f"[DONE] node count {len(old_ids)} -> {len(new_ids)} · removed old chunks={len(removed)}")
    print(f"[EVIDENCE] {EVIDENCE_DIR / 'q2_summary.json'}")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
