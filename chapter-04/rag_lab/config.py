from __future__ import annotations

import os
from pathlib import Path

CHAPTER_DIR = Path(__file__).resolve().parents[1]
CORPUS_INITIAL_DIR = CHAPTER_DIR / "rag_lab" / "corpus_initial"
CORPUS_DIR = CHAPTER_DIR / "rag_lab" / "corpus"
STORAGE_DIR = CHAPTER_DIR / "rag_storage"
VECTOR_DIR = STORAGE_DIR / "vector"
BM25_DIR = STORAGE_DIR / "bm25"
MODEL_CACHE_DIR = CHAPTER_DIR / "models" / "huggingface"
EVIDENCE_DIR = CHAPTER_DIR / "evidence"

PROJECT = "login_demo"
QUESTION = "登录会话的有效期是多少分钟？"
EMBED_MODEL_NAME = os.environ.get("RAG_EMBED_MODEL", "BAAI/bge-small-zh-v1.5")
GENERATION_MODEL = os.environ.get("RAG_LLM_MODEL", "deepseek-flash")
DEEPSEEK_BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")

CHUNK_SIZE = int(os.environ.get("RAG_CHUNK_SIZE", "220"))
CHUNK_OVERLAP = int(os.environ.get("RAG_CHUNK_OVERLAP", "32"))
TOP_K = int(os.environ.get("RAG_TOP_K", "5"))
RRF_K = int(os.environ.get("RAG_RRF_K", "60"))

CORPUS_EXTENSIONS = {".md", ".py", ".csv"}
STALE_VALIDITY_PATTERNS = ("30 分钟", "30分钟", "30 * 60")
UPDATED_LOGIN_MINUTES = 20
