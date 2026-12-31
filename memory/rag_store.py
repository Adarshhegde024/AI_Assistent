"""Hybrid Semantic + SQLite FTS5 Knowledge & RAG Store for JARVIS.

Indexes:
  1. Long-term memory entries (`memory/long_term.json`)
  2. Past conversation logs (`config/chat_history.json`)
  3. Local codebases, notes, markdown, PDFs, and documents (`index_path`)

Combines SQLite FTS5 BM25 keyword search with optional `gemini-embedding-001`
dense cosine similarity for fast, local, persistent hybrid retrieval.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from threading import Lock

import numpy as np


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR = _base_dir()
DB_PATH = BASE_DIR / "memory" / "knowledge.db"
API_KEYS_PATH = BASE_DIR / "config" / "api_keys.json"
CHAT_HISTORY_PATH = BASE_DIR / "config" / "chat_history.json"
MEMORY_JSON_PATH = BASE_DIR / "memory" / "long_term.json"

_LOCK = Lock()

_SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build",
    ".next", ".cache", ".pytest_cache", "env", ".idea", ".vscode",
}
_TEXT_EXTS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".c", ".cpp", ".h",
    ".md", ".txt", ".json", ".sql", ".html", ".css", ".yml", ".yaml", ".csv",
}


def _get_api_key() -> str:
    try:
        return str(json.loads(API_KEYS_PATH.read_text(encoding="utf-8")).get("gemini_api_key", "") or "").strip()
    except Exception:
        return ""


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            doc_path TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            content_hash TEXT UNIQUE NOT NULL,
            embedding BLOB,
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
            title, body, source, content='chunks', content_rowid='id'
        )
    """)
    conn.executescript("""
        CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
            INSERT INTO chunks_fts(rowid, title, body, source)
            VALUES (new.id, new.title, new.body, new.source);
        END;
        CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
            INSERT INTO chunks_fts(chunks_fts, rowid, title, body, source)
            VALUES ('delete', old.id, old.title, old.body, old.source);
        END;
        CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks BEGIN
            INSERT INTO chunks_fts(chunks_fts, rowid, title, body, source)
            VALUES ('delete', old.id, old.title, old.body, old.source);
            INSERT INTO chunks_fts(rowid, title, body, source)
            VALUES (new.id, new.title, new.body, new.source);
        END;
    """)
    return conn


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()


def embed_text(text: str, api_key: str = "") -> np.ndarray | None:
    """Compute normalized float32 embedding via Gemini `gemini-embedding-001`."""
    key = (api_key or _get_api_key()).strip()
    if not key or not (text or "").strip():
        return None
    try:
        from google import genai
        client = genai.Client(api_key=key)
        resp = client.models.embed_content(
            model="gemini-embedding-001",
            contents=text[:2500],
        )
        emb = getattr(resp, "embeddings", None)
        vec = emb[0].values if emb else None
        if not vec:
            return None
        arr = np.asarray(vec, dtype=np.float32)
        norm = float(np.linalg.norm(arr))
        return (arr / norm) if norm > 1e-8 else None
    except Exception as exc:
        print(f"[RAG] Embedding skipped: {str(exc)[:100]}")
        return None


def upsert_chunk(
    source: str,
    doc_path: str,
    title: str,
    body: str,
    use_embeddings: bool = False,
    api_key: str = "",
) -> bool:
    """Insert or skip an already-indexed chunk. Returns True if newly added."""
    clean_body = (body or "").strip()
    if not clean_body:
        return False
    chash = _hash(f"{source}|{doc_path}|{title}|{clean_body}")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT id, embedding FROM chunks WHERE content_hash = ?", (chash,)).fetchone()
            if row is not None:
                if use_embeddings and row["embedding"] is None:
                    vec = embed_text(f"{title}\n{clean_body}", api_key=api_key)
                    if vec is not None:
                        conn.execute(
                            "UPDATE chunks SET embedding = ?, updated_at = ? WHERE id = ?",
                            (vec.tobytes(), now, row["id"]),
                        )
                        conn.commit()
                return False

            # Prune stale chunk rows for identical (source, doc_path, title) only for single-entry records
            vec_bytes = None
            if use_embeddings:
                vec = embed_text(f"{title}\n{clean_body}", api_key=api_key)
                if vec is not None:
                    vec_bytes = vec.tobytes()

            conn.execute(
                """
                INSERT INTO chunks (source, doc_path, title, body, content_hash, embedding, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (source, doc_path, title, clean_body, chash, vec_bytes, now),
            )
            conn.commit()
            return True
        finally:
            conn.close()


def _chunk_text(text: str, chunk_size: int = 900, overlap: int = 120) -> list[str]:
    clean = (text or "").strip()
    if len(clean) <= chunk_size:
        return [clean] if clean else []
    chunks = []
    start = 0
    step = max(200, chunk_size - overlap)
    while start < len(clean):
        part = clean[start:start + chunk_size].strip()
        if part:
            chunks.append(part)
        if start + chunk_size >= len(clean):
            break
        start += step
    return chunks


def _extract_file_text(path: Path) -> str:
    suf = path.suffix.lower()
    if suf in _TEXT_EXTS:
        return path.read_text(encoding="utf-8", errors="ignore")
    if suf == ".pdf":
        try:
            import pypdf
            reader = pypdf.PdfReader(str(path))
            return "\n".join(page.extract_text() or "" for page in reader.pages[:60])
        except Exception:
            pass
    if suf == ".docx":
        try:
            import docx
            d = docx.Document(str(path))
            return "\n".join(p.text for p in d.paragraphs)
        except Exception:
            pass
    return ""


def index_path(
    target_path: str | Path,
    max_files: int = 150,
    use_embeddings: bool = True,
) -> dict:
    """Index a file or codebase directory into `knowledge.db`."""
    p = Path(target_path).expanduser().resolve()
    if not p.exists():
        raise FileNotFoundError(f"Path not found: {p}")

    files: list[Path] = []
    if p.is_file():
        files = [p]
    else:
        for root, dirs, fnames in os.walk(p):
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
            for fn in sorted(fnames):
                fp = Path(root) / fn
                if fp.suffix.lower() in (_TEXT_EXTS | {".pdf", ".docx"}) and fp.stat().st_size <= 512_000:
                    files.append(fp)
                    if len(files) >= max_files:
                        break
            if len(files) >= max_files:
                break

    api_key = _get_api_key() if use_embeddings else ""
    files_indexed = 0
    chunks_added = 0
    for fp in files:
        txt = _extract_file_text(fp)
        if not txt.strip():
            continue
        rel = fp.name if p.is_file() else str(fp.relative_to(p))
        pieces = _chunk_text(txt)
        files_indexed += 1
        # Clear prior chunks for modified file path before re-inserting
        with _LOCK:
            conn = _connect()
            try:
                conn.execute("DELETE FROM chunks WHERE source = 'files' AND doc_path = ?", (str(fp),))
                conn.commit()
            finally:
                conn.close()
        for idx, piece in enumerate(pieces, 1):
            title = f"{rel} [part {idx}/{len(pieces)}]" if len(pieces) > 1 else rel
            if upsert_chunk("files", str(fp), title, piece, use_embeddings=use_embeddings and idx <= 6, api_key=api_key):
                chunks_added += 1

    return {"files": files_indexed, "chunks_added": chunks_added, "root": str(p)}


def sync_memory_and_chats(use_embeddings: bool = False) -> dict:
    """Sync structured facts from `long_term.json` and logs from `chat_history.json`."""
    added = 0
    api_key = _get_api_key() if use_embeddings else ""

    if MEMORY_JSON_PATH.exists():
        try:
            mem = json.loads(MEMORY_JSON_PATH.read_text(encoding="utf-8"))
            if isinstance(mem, dict):
                with _LOCK:
                    conn = _connect()
                    try:
                        conn.execute("DELETE FROM chunks WHERE source = 'memory'")
                        conn.commit()
                    finally:
                        conn.close()
                for cat, items in mem.items():
                    if isinstance(items, dict):
                        for k, entry in items.items():
                            val = entry.get("value", "") if isinstance(entry, dict) else str(entry or "")
                            if str(val).strip():
                                if upsert_chunk("memory", f"memory:{cat}/{k}", f"{cat}/{k}", str(val), use_embeddings=use_embeddings, api_key=api_key):
                                    added += 1
                    elif cat == "sessions" and isinstance(items, list):
                        for i, sess in enumerate(items):
                            if isinstance(sess, dict) and sess.get("summary"):
                                if upsert_chunk("sessions", f"session:{i}", f"Session {sess.get('date', '')}", str(sess["summary"]), use_embeddings=use_embeddings, api_key=api_key):
                                    added += 1
        except Exception as exc:
            print(f"[RAG] Memory sync error: {exc}")

    if CHAT_HISTORY_PATH.exists():
        try:
            raw = CHAT_HISTORY_PATH.read_text(encoding="utf-8").strip()
            if raw:
                hist = json.loads(raw)
                if isinstance(hist, list):
                    for idx, item in enumerate(hist[-200:]):
                        txt = json.dumps(item, ensure_ascii=False) if isinstance(item, dict) else str(item)
                        if upsert_chunk("chats", f"chat:{idx}", f"Chat turn {idx}", txt[:1200], use_embeddings=False):
                            added += 1
        except Exception:
            pass

    return {"chunks_added": added}


def query_knowledge(
    query: str,
    limit: int = 6,
    source_filter: str = "",
    use_semantic: bool = True,
) -> list[dict]:
    """Hybrid search combining SQLite FTS5 BM25 + semantic cosine similarity."""
    q = (query or "").strip()
    if not q:
        return []

    tokens = [t for t in re.findall(r"[a-zA-Z0-9_]+", q.lower()) if len(t) > 1]
    fts_terms = " OR ".join(f'"{t}"' for t in tokens[:12])
    scores: dict[int, float] = {}
    rows_by_id: dict[int, dict] = {}

    with _LOCK:
        conn = _connect()
        try:
            if fts_terms:
                sql = """
                    SELECT c.id, c.source, c.doc_path, c.title, c.body, bm25(chunks_fts) AS rank
                    FROM chunks_fts
                    JOIN chunks c ON c.id = chunks_fts.rowid
                    WHERE chunks_fts MATCH ?
                """
                params: list = [fts_terms]
                if source_filter:
                    sql += " AND c.source = ?"
                    params.append(source_filter)
                sql += " ORDER BY rank LIMIT ?"
                params.append(max(20, limit * 4))
                for r in conn.execute(sql, params).fetchall():
                    bm25_score = max(0.05, -float(r["rank"]))
                    scores[r["id"]] = bm25_score * 2.5
                    rows_by_id[r["id"]] = dict(r)

            q_vec = embed_text(q) if use_semantic else None
            if q_vec is not None:
                v_sql = "SELECT id, source, doc_path, title, body, embedding FROM chunks WHERE embedding IS NOT NULL"
                v_params: list = []
                if source_filter:
                    v_sql += " AND source = ?"
                    v_params.append(source_filter)
                for r in conn.execute(v_sql, v_params).fetchall():
                    arr = np.frombuffer(r["embedding"], dtype=np.float32)
                    if arr.shape == q_vec.shape:
                        sim = float(np.dot(arr, q_vec))
                        if sim > 0.30:
                            scores[r["id"]] = scores.get(r["id"], 0.0) + sim * 10.0
                            rows_by_id.setdefault(r["id"], {
                                "id": r["id"], "source": r["source"],
                                "doc_path": r["doc_path"], "title": r["title"], "body": r["body"],
                            })

            # Fallback token scan across remaining rows if small DB and FTS found little
            if len(rows_by_id) < limit and tokens:
                scan_sql = "SELECT id, source, doc_path, title, body FROM chunks"
                scan_params: list = []
                if source_filter:
                    scan_sql += " WHERE source = ?"
                    scan_params.append(source_filter)
                for r in conn.execute(scan_sql + " LIMIT 400", scan_params).fetchall():
                    if r["id"] in rows_by_id:
                        continue
                    hay = f"{r['title']} {r['body']}".lower()
                    hits = sum(1 for t in tokens if t in hay)
                    if hits:
                        scores[r["id"]] = float(hits)
                        rows_by_id[r["id"]] = dict(r)
        finally:
            conn.close()

    ranked = sorted(rows_by_id.values(), key=lambda d: -scores.get(d["id"], 0.0))[:max(1, limit)]
    for item in ranked:
        item["score"] = round(scores.get(item["id"], 0.0), 3)
    return ranked


def get_stats() -> dict:
    with _LOCK:
        conn = _connect()
        try:
            total = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            embedded = conn.execute("SELECT COUNT(*) FROM chunks WHERE embedding IS NOT NULL").fetchone()[0]
            by_source = {
                r[0]: r[1]
                for r in conn.execute("SELECT source, COUNT(*) FROM chunks GROUP BY source").fetchall()
            }
        finally:
            conn.close()
    db_kb = round(DB_PATH.stat().st_size / 1024, 1) if DB_PATH.exists() else 0.0
    return {"total_chunks": total, "embedded_chunks": embedded, "by_source": by_source, "db_kb": db_kb}
