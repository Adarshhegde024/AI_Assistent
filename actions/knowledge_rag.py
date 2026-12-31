"""Semantic Knowledge & Codebase RAG action tool for JARVIS."""
from __future__ import annotations

from pathlib import Path
from memory import rag_store


def knowledge_rag(parameters: dict = None, player=None, session_memory=None) -> str:
    params = parameters or {}
    action = str(params.get("action") or "search").lower().strip()

    try:
        if action in ("sync", "refresh"):
            use_emb = bool(params.get("use_embeddings", True))
            res = rag_store.sync_memory_and_chats(use_embeddings=use_emb)
            st = rag_store.get_stats()
            return (
                f"Knowledge store synced ({res['chunks_added']} new chunks). "
                f"Total chunks: {st['total_chunks']} ({st['embedded_chunks']} semantic vectors), "
                f"sources={st['by_source']}."
            )

        if action == "stats":
            st = rag_store.get_stats()
            return (
                f"Knowledge DB ({st['db_kb']} KB): {st['total_chunks']} chunks indexed "
                f"({st['embedded_chunks']} with semantic embeddings). "
                f"Breakdown: {st['by_source']}."
            )

        if action in ("index_folder", "index_file", "index_path"):
            raw = (params.get("path") or params.get("file_path") or "").strip()
            if not raw and player is not None:
                raw = str(getattr(player, "current_file", "") or "").strip()
            if not raw:
                return "Please specify a file or folder 'path' to index."
            p = Path(raw).expanduser()
            if not p.exists():
                return f"Path not found: {p}"
            if player:
                try:
                    player.write_log(f"[RAG] Indexing {p.name}...")
                except Exception:
                    pass
            res = rag_store.index_path(
                p,
                max_files=int(params.get("max_files") or 150),
                use_embeddings=bool(params.get("use_embeddings", True)),
            )
            return (
                f"Indexed {res['files']} file(s) from '{res['root']}' "
                f"({res['chunks_added']} new/updated chunks)."
            )

        if action == "search":
            query = (params.get("query") or params.get("text") or "").strip()
            if not query:
                return "Please provide a search 'query'."
            limit = int(params.get("limit") or 6)
            src_filter = str(params.get("source") or "").strip()
            hits = rag_store.query_knowledge(
                query,
                limit=limit,
                source_filter=src_filter,
                use_semantic=bool(params.get("use_semantic", True)),
            )
            if not hits:
                return f"No indexed knowledge matched '{query}'. Try syncing or indexing a project folder first."
            lines = []
            panel_lines = []
            for i, h in enumerate(hits, 1):
                snippet = h["body"].replace("\n", " ").strip()
                lines.append(f"{i}. [{h['source']}] {h['title']} (score={h['score']}): {snippet[:240]}")
                panel_lines.append(f"### {i}. {h['title']} (`{h['source']}`, score={h['score']})\n{h['body'][:600]}")
            if player:
                try:
                    player.show_content(f"KNOWLEDGE — {query[:36]}", "\n\n".join(panel_lines))
                except Exception:
                    pass
            return f"Top results for '{query}':\n" + "\n".join(lines)

        return f"Unknown knowledge_rag action: '{action}'"
    except Exception as exc:
        return f"knowledge_rag '{action}' failed: {exc}"


TOOL = {
    "name": "knowledge_rag",
    "description": (
        "Hybrid semantic + keyword knowledge search across personal memory, past chats, "
        "local projects, codebases, and documents (`search`, `index_folder`, `index_file`, `sync`, `stats`)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["search", "index_folder", "index_file", "sync", "stats"],
                "description": "RAG action to execute.",
            },
            "query": {
                "type": "STRING",
                "description": "Natural-language search query.",
            },
            "path": {
                "type": "STRING",
                "description": "Folder or document file path to index (for index_folder/index_file).",
            },
            "source": {
                "type": "STRING",
                "description": "Optional filter: 'memory', 'sessions', 'chats', or 'files'.",
            },
            "limit": {
                "type": "INTEGER",
                "description": "Max results to return (default 6).",
            },
        },
        "required": ["action"],
    },
    "handler": knowledge_rag,
}
