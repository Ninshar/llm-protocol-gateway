from __future__ import annotations

from pathlib import Path

from rag_lab.corpus import (
    apply_validity_update,
    reset_corpus,
    stale_validity_occurrences,
)
from rag_lab.index import Hit, _bm25_retriever, bm25_tokens, fuse_rrf, load_and_chunk


def test_material_update_changes_only_login_session_rules(tmp_path: Path):
    corpus = tmp_path / "corpus"
    reset_corpus(corpus)
    rules_before = (corpus / "docs/session-rules.md").read_text(encoding="utf-8")
    assert "30 分钟" in rules_before
    assert stale_validity_occurrences(corpus)

    changes = apply_validity_update(corpus)
    assert {item["file"] for item in changes} == {
        "docs/session-rules.md",
        "docs/faq.md",
        "docs/payment-session.md",
        "docs/testing-guide.md",
        "app/session.py",
        "tables/session-matrix.csv",
    }
    assert stale_validity_occurrences(corpus) == []
    rules = (corpus / "docs/session-rules.md").read_text(encoding="utf-8")
    assert rules.count("20 分钟") == 3
    assert "30 分钟" not in rules
    assert "updated: 2026-12-29" in rules
    code = (corpus / "app/session.py").read_text(encoding="utf-8")
    assert "SESSION_TTL_SECONDS = 20 * 60" in code
    payment = (corpus / "docs/payment-session.md").read_text(encoding="utf-8")
    assert "支付会话有效期为 5 分钟" in payment
    assert "登录会话 20 分钟、可续期" in payment
    matrix = (corpus / "tables/session-matrix.csv").read_text(encoding="utf-8")
    assert "login_demo,登录会话,20 分钟" in matrix
    assert "pay_gateway,支付会话,5 分钟" in matrix
    assert "login_demo,匿名浏览会话,120 分钟" in matrix
    assert "login_demo,记住我令牌,30 天" in matrix


def test_chunking_preserves_sources_and_changes_node_ids_after_update(tmp_path: Path):
    corpus = tmp_path / "corpus"
    reset_corpus(corpus)
    nodes, documents = load_and_chunk(corpus)
    assert len(documents) == 8
    assert len(nodes) > len(documents)
    ids = [node.node_id for node in nodes]
    assert len(ids) == len(set(ids))
    assert {node.metadata["source"] for node in nodes} == {
        "docs/session-rules.md",
        "docs/faq.md",
        "docs/payment-session.md",
        "docs/testing-guide.md",
        "app/session.py",
        "app/config.py",
        "app/auth.py",
        "tables/session-matrix.csv",
    }
    assert all(node.metadata["project"] == "login_demo" for node in nodes)
    old_rules_nodes = [n for n in nodes if n.metadata["source"] == "docs/session-rules.md"]
    assert old_rules_nodes and any("30 分钟" in n.get_content() for n in old_rules_nodes)

    apply_validity_update(corpus)
    updated_nodes, _ = load_and_chunk(corpus)
    new_rules_nodes = [
        n for n in updated_nodes if n.metadata["source"] == "docs/session-rules.md"
    ]
    assert new_rules_nodes and all("30 分钟" not in n.get_content() for n in new_rules_nodes)
    assert any("20 分钟" in n.get_content() for n in new_rules_nodes)
    stale_old_ids = {n.node_id for n in old_rules_nodes if "30 分钟" in n.get_content()}
    assert stale_old_ids
    # Unchanged sections keep stable IDs; every old chunk containing the old
    # 30-minute rule must be absent from the updated node set.
    assert not (stale_old_ids & {n.node_id for n in new_rules_nodes})
    assert all("30 分钟" not in n.get_content() for n in updated_nodes)


def test_bm25_index_uses_joint_pretokenized_nodes(tmp_path: Path):
    corpus = tmp_path / "corpus"
    reset_corpus(corpus)
    nodes, _ = load_and_chunk(corpus)
    retriever = _bm25_retriever(nodes)
    question = "登录会话的有效期是多少分钟？"
    results = retriever.retrieve(" ".join(bm25_tokens(question)))
    assert results
    sources = [item.node.metadata["source"] for item in results]
    assert "docs/session-rules.md" in sources
    originals = {node.node_id: node for node in nodes}
    assert "30 分钟" in originals[results[0].node.node_id].get_content()


def _hit(node_id: str, source: str, score: float) -> Hit:
    return Hit(node_id=node_id, source=source, text="text", score=score)


def test_rrf_fuses_rank_not_raw_scores():
    dense = [_hit("A", "a.md", 0.91), _hit("B", "b.md", 0.80), _hit("C", "c.md", 0.70)]
    sparse = [_hit("B", "b.md", 12.2), _hit("D", "d.md", 9.8), _hit("A", "a.md", 7.1)]
    fused = fuse_rrf(dense, sparse, k=60, top_k=10)
    assert [hit.node_id for hit in fused] == ["B", "A", "D", "C"]
    assert fused[0].score == 1 / 62 + 1 / 61
    assert (fused[0].dense_rank, fused[0].bm25_rank) == (2, 1)
    assert (fused[1].dense_rank, fused[1].bm25_rank) == (1, 3)
    assert fused[2].dense_rank is None
    assert [hit.node_id for hit in fuse_rrf(dense, sparse, k=60, top_k=2)] == ["B", "A"]
