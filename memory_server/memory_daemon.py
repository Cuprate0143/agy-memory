#!/usr/bin/env python3
"""Local persistent user-level long-term memory daemon for Antigravity.

Architecture:
- Truth source: memories.jsonl (structured) + memories.md (human-readable view)
- Semantic index: independent ChromaDB + local BGE-M3 (CPU-only by default to avoid GPU contention)
- Non-blocking startup: binds HTTP port immediately and warms up the embedding model in a background thread
"""

from __future__ import annotations

import argparse
import datetime
import json
import logging
import os
import sys
import threading
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


def _resolve_data_dir() -> Path:
    explicit = os.environ.get("USER_MEMORY_DATA_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        return Path(plugin_data) / "memory"
    return Path.home() / ".gemini" / "config" / "agy-memory"


DATA_DIR = _resolve_data_dir()
MODEL_PATH = os.environ.get("USER_MEMORY_MODEL_PATH", "BAAI/bge-m3").strip() or "BAAI/bge-m3"
MODEL_DEVICE = os.environ.get("USER_MEMORY_DEVICE", "cpu").strip() or "cpu"
HOST = os.environ.get("USER_MEMORY_HOST", "127.0.0.1").strip() or "127.0.0.1"
PORT = int(os.environ.get("USER_MEMORY_PORT", "18765"))
COLLECTION_NAME = "user_long_term_memory"
DUPLICATE_DISTANCE_THRESHOLD = 0.12  # cosine distance <= 0.12 (~0.88+ similarity)

# Optional shared embedding server URL (e.g. http://127.0.0.1:8772).
# Empty by default so the daemon runs completely standalone out of the box.
_RAW_EMBED_URL = os.environ.get("USER_MEMORY_EMBED_URL", "").strip().rstrip("/")
EMBED_SERVER_URL = "" if _RAW_EMBED_URL.lower() in ("", "local", "off", "0", "none") else _RAW_EMBED_URL
EMBED_TIMEOUT_S = float(os.environ.get("USER_MEMORY_EMBED_TIMEOUT_S", "120"))

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

JSONL_PATH = DATA_DIR / "memories.jsonl"
MD_PATH = DATA_DIR / "memories.md"
CHROMA_DIR = DATA_DIR / "chroma_db"
LOG_PATH = DATA_DIR / "daemon.log"


def setup_logging() -> logging.Logger:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if LOG_PATH.exists() and LOG_PATH.stat().st_size > 2 * 1024 * 1024:
        try:
            LOG_PATH.unlink()
        except OSError:
            pass
    logger = logging.getLogger("agy_memory_daemon")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        logger.addHandler(handler)
    return logger


logger = setup_logging()


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(timespec="seconds")


class MemoryStore:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.ready_event = threading.Event()
        self.state = "loading"  # loading | ready | error
        self.load_error: str | None = None

        self.embedding_model: Any = None
        self.embed_mode: str = "remote" if EMBED_SERVER_URL else "local"
        self.chroma_client: Any = None
        self.collection: Any = None
        self.records: dict[str, dict[str, Any]] = {}

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._load_jsonl()
        self._render_markdown()

    def _load_jsonl(self) -> None:
        self.records.clear()
        if not JSONL_PATH.exists():
            return
        with JSONL_PATH.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    if isinstance(item, dict) and item.get("id"):
                        self.records[item["id"]] = item
                except json.JSONDecodeError:
                    logger.warning("Skipped malformed line in memories.jsonl")

    def _save_jsonl(self) -> None:
        tmp_path = JSONL_PATH.with_suffix(".jsonl.tmp")
        ordered = sorted(self.records.values(), key=lambda x: x.get("updated_at", ""), reverse=True)
        with tmp_path.open("w", encoding="utf-8", newline="\n") as f:
            for item in ordered:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
        os.replace(tmp_path, JSONL_PATH)

    def _render_markdown(self) -> None:
        tmp_path = MD_PATH.with_suffix(".md.tmp")
        ordered = sorted(self.records.values(), key=lambda x: x.get("updated_at", ""), reverse=True)
        lines = [
            "# User Long-Term Memory Archive",
            "",
            f"- Updated: {utc_now_iso()}",
            f"- Total entries: {len(ordered)}",
            "- Note: This file is auto-generated from `memories.jsonl` for human inspection.",
            "",
        ]
        by_cat: dict[str, list[dict[str, Any]]] = {}
        for item in ordered:
            cat = str(item.get("category") or "general")
            by_cat.setdefault(cat, []).append(item)

        for cat in sorted(by_cat.keys()):
            lines.append(f"## {cat}")
            lines.append("")
            for item in by_cat[cat]:
                tags = item.get("tags") or []
                tag_str = f" `[{', '.join(tags)}]`" if tags else ""
                ws = item.get("source_workspace") or ""
                ws_str = f" _(source: {ws})_" if ws else ""
                lines.append(
                    f"- **`{item['id']}`** ({item.get('updated_at', '')}){tag_str}{ws_str}: {item.get('content', '')}"
                )
            lines.append("")

        with tmp_path.open("w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines))
        os.replace(tmp_path, MD_PATH)

    def _encode_remote(self, texts: list[str]) -> list[list[float]]:
        req = urllib.request.Request(
            f"{EMBED_SERVER_URL}/embed",
            data=json.dumps({"texts": texts, "normalize": True}, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with _OPENER.open(req, timeout=EMBED_TIMEOUT_S) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        vecs = data.get("vectors")
        if not isinstance(vecs, list) or len(vecs) != len(texts):
            raise RuntimeError(f"Invalid response from shared embed server: {data}")
        return [[float(x) for x in v] for v in vecs]

    def _encode(self, texts: list[str]) -> list[list[float]]:
        if self.embed_mode == "remote":
            return self._encode_remote(texts)
        embeddings = self.embedding_model.encode(texts, normalize_embeddings=True)
        return embeddings.tolist()

    def _record_metadata(self, item: dict[str, Any]) -> dict[str, Any]:
        tags = item.get("tags") or []
        return {
            "category": str(item.get("category") or "general"),
            "tags": ",".join(str(t) for t in tags),
            "source_workspace": str(item.get("source_workspace") or ""),
            "created_at": str(item.get("created_at") or ""),
            "updated_at": str(item.get("updated_at") or ""),
        }

    def _sync_chroma_from_records(self) -> None:
        if self.collection is None:
            return
        existing = self.collection.get(include=[])
        existing_ids = set(existing.get("ids") or [])
        record_ids = set(self.records.keys())

        stale_ids = list(existing_ids - record_ids)
        if stale_ids:
            self.collection.delete(ids=stale_ids)

        missing_ids = list(record_ids - existing_ids)
        if missing_ids:
            docs = [self.records[i]["content"] for i in missing_ids]
            metas = [self._record_metadata(self.records[i]) for i in missing_ids]
            embs = self._encode(docs)
            self.collection.upsert(ids=missing_ids, documents=docs, metadatas=metas, embeddings=embs)
            logger.info("Synced %d missing records into ChromaDB", len(missing_ids))

    def load_backend_async(self) -> None:
        t = threading.Thread(target=self._load_backend, name="embedding-loader", daemon=True)
        t.start()

    def _load_backend(self) -> None:
        try:
            import chromadb

            model = None
            if self.embed_mode == "remote":
                logger.info("Using remote embed server at %s", EMBED_SERVER_URL)
                with _OPENER.open(f"{EMBED_SERVER_URL}/health", timeout=5.0) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                    if not health.get("ready", True):
                        raise RuntimeError(f"Remote embed server not ready: {health}")
            else:
                logger.info(
                    "Loading embedding model '%s' on %s (CPU thread cap=2)...",
                    MODEL_PATH,
                    MODEL_DEVICE,
                )
                os.environ.setdefault("OMP_NUM_THREADS", "2")
                os.environ.setdefault("MKL_NUM_THREADS", "2")
                os.environ.setdefault("OPENBLAS_NUM_THREADS", "2")
                os.environ.setdefault("NUMEXPR_NUM_THREADS", "2")

                import torch

                if MODEL_DEVICE == "cpu":
                    torch.set_num_threads(2)
                    try:
                        torch.set_num_interop_threads(1)
                    except RuntimeError:
                        pass

                from sentence_transformers import SentenceTransformer

                model = SentenceTransformer(MODEL_PATH, device=MODEL_DEVICE)

            client = chromadb.PersistentClient(path=str(CHROMA_DIR))
            collection = client.get_or_create_collection(
                name=COLLECTION_NAME,
                metadata={"hnsw:space": "cosine"},
            )
            with self.lock:
                self.embedding_model = model
                self.chroma_client = client
                self.collection = collection
                self._sync_chroma_from_records()
                self.state = "ready"
                self.load_error = None
            logger.info("Memory daemon ready (embed_mode=%s). Entries=%d", self.embed_mode, len(self.records))
        except Exception as exc:
            logger.exception("Failed to load embedding / ChromaDB backend")
            with self.lock:
                self.state = "error"
                self.load_error = str(exc)
        finally:
            self.ready_event.set()

    def health(self) -> dict[str, Any]:
        with self.lock:
            return {
                "status": self.state,
                "model_ready": self.state == "ready",
                "embed_mode": self.embed_mode,
                "embed_url": EMBED_SERVER_URL or None,
                "count": len(self.records),
                "pid": os.getpid(),
                "model_path": MODEL_PATH,
                "data_dir": str(DATA_DIR),
                "error": self.load_error,
            }

    def _keyword_fallback_search(
        self, query: str, top_k: int, category: str | None
    ) -> list[dict[str, Any]]:
        q = query.strip().lower()
        tokens = [tok for tok in q.replace("，", " ").replace(",", " ").split() if tok]
        scored: list[tuple[float, dict[str, Any]]] = []
        for item in self.records.values():
            if category and item.get("category") != category:
                continue
            hay = " ".join(
                [
                    str(item.get("content") or ""),
                    str(item.get("category") or ""),
                    " ".join(item.get("tags") or []),
                ]
            ).lower()
            score = 0.0
            if q and q in hay:
                score += 2.0
            for tok in tokens:
                if tok in hay:
                    score += 1.0
            if score > 0:
                scored.append((score, item))
        scored.sort(key=lambda x: (x[0], x[1].get("updated_at", "")), reverse=True)
        results = []
        for score, item in scored[:top_k]:
            results.append({**item, "score": round(score, 4), "mode": "keyword_fallback"})
        return results

    def search(
        self,
        query: str,
        top_k: int = 5,
        category: str | None = None,
        wait_sec: float = 15.0,
    ) -> dict[str, Any]:
        if not self.ready_event.is_set() and wait_sec > 0:
            self.ready_event.wait(timeout=wait_sec)

        with self.lock:
            if not self.records:
                return {"results": [], "mode": "empty", "model_ready": self.state == "ready"}

            if self.state != "ready" or self.collection is None:
                fallback = self._keyword_fallback_search(query, top_k, category)
                return {
                    "results": fallback,
                    "mode": "keyword_fallback",
                    "model_ready": False,
                    "note": "Model still loading or unavailable; returned keyword fallback results.",
                }

            where = {"category": category} if category else None
            total = len(self.records)
            if category:
                cat_total = sum(1 for r in self.records.values() if r.get("category") == category)
                if cat_total == 0:
                    return {"results": [], "mode": "semantic_bge_m3", "model_ready": True}
                n_results = max(1, min(top_k, cat_total))
            else:
                n_results = max(1, min(top_k, total))

            q_emb = self._encode([query])
            res = self.collection.query(
                query_embeddings=q_emb,
                n_results=n_results,
                where=where,
                include=["documents", "metadatas", "distances"],
            )

            ids = (res.get("ids") or [[]])[0]
            distances = (res.get("distances") or [[]])[0]
            items = []
            for mem_id, dist in zip(ids, distances):
                rec = self.records.get(mem_id)
                if not rec:
                    continue
                similarity = round(max(0.0, 1.0 - float(dist)), 4)
                items.append({**rec, "similarity": similarity, "distance": round(float(dist), 4)})
            return {"results": items, "mode": "semantic_bge_m3", "model_ready": True}

    def save(
        self,
        content: str,
        category: str = "general",
        tags: list[str] | None = None,
        source_workspace: str = "",
        allow_duplicate: bool = False,
    ) -> dict[str, Any]:
        content = content.strip()
        if not content:
            raise ValueError("content must not be empty")
        category = (category or "general").strip() or "general"
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()]

        with self.lock:
            if (
                not allow_duplicate
                and self.state == "ready"
                and self.collection is not None
                and len(self.records) > 0
            ):
                q_emb = self._encode([content])
                res = self.collection.query(
                    query_embeddings=q_emb,
                    n_results=1,
                    include=["distances"],
                )
                ids = (res.get("ids") or [[]])[0]
                distances = (res.get("distances") or [[]])[0]
                if ids and distances and float(distances[0]) <= DUPLICATE_DISTANCE_THRESHOLD:
                    existing = self.records.get(ids[0])
                    if existing:
                        return {
                            "status": "duplicate_detected",
                            "message": "A highly similar memory already exists. Use memory_update to refine it or pass allow_duplicate=true.",
                            "existing": existing,
                            "similarity": round(max(0.0, 1.0 - float(distances[0])), 4),
                        }

            now = utc_now_iso()
            mem_id = f"mem_{uuid.uuid4().hex[:10]}"
            record = {
                "id": mem_id,
                "content": content,
                "category": category,
                "tags": clean_tags,
                "source_workspace": source_workspace.strip(),
                "created_at": now,
                "updated_at": now,
            }
            self.records[mem_id] = record
            self._save_jsonl()
            self._render_markdown()

            indexed = False
            if self.state == "ready" and self.collection is not None:
                emb = self._encode([content])
                self.collection.upsert(
                    ids=[mem_id],
                    documents=[content],
                    metadatas=[self._record_metadata(record)],
                    embeddings=emb,
                )
                indexed = True

            return {"status": "saved", "indexed": indexed, "record": record}

    def update(
        self,
        mem_id: str,
        content: str | None = None,
        category: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            if mem_id not in self.records:
                raise KeyError(f"Memory ID not found: {mem_id}")
            rec = dict(self.records[mem_id])
            if content is not None:
                content = content.strip()
                if not content:
                    raise ValueError("content must not be empty")
                rec["content"] = content
            if category is not None:
                rec["category"] = category.strip() or "general"
            if tags is not None:
                rec["tags"] = [str(t).strip() for t in tags if str(t).strip()]
            rec["updated_at"] = utc_now_iso()

            self.records[mem_id] = rec
            self._save_jsonl()
            self._render_markdown()

            indexed = False
            if self.state == "ready" and self.collection is not None:
                emb = self._encode([rec["content"]])
                self.collection.upsert(
                    ids=[mem_id],
                    documents=[rec["content"]],
                    metadatas=[self._record_metadata(rec)],
                    embeddings=emb,
                )
                indexed = True

            return {"status": "updated", "indexed": indexed, "record": rec}

    def delete(self, mem_id: str) -> dict[str, Any]:
        with self.lock:
            if mem_id not in self.records:
                raise KeyError(f"Memory ID not found: {mem_id}")
            removed = self.records.pop(mem_id)
            self._save_jsonl()
            self._render_markdown()
            if self.state == "ready" and self.collection is not None:
                try:
                    self.collection.delete(ids=[mem_id])
                except Exception:
                    logger.warning("Failed to delete %s from ChromaDB", mem_id)
            return {"status": "deleted", "deleted": removed}

    def list_memories(self, category: str | None = None, limit: int = 20) -> dict[str, Any]:
        with self.lock:
            items = list(self.records.values())
            if category:
                items = [x for x in items if x.get("category") == category]
            items.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
            return {
                "status": self.state,
                "total": len(items),
                "results": items[: max(1, min(limit, 200))],
            }

    def rebuild_index(self) -> dict[str, Any]:
        if not self.ready_event.is_set():
            self.ready_event.wait(timeout=60.0)
        with self.lock:
            if self.state != "ready" or self.chroma_client is None:
                raise RuntimeError(f"Backend not ready: {self.load_error or self.state}")
            self._load_jsonl()
            try:
                self.chroma_client.delete_collection(name=COLLECTION_NAME)
            except Exception:
                pass
            self.collection = self.chroma_client.get_or_create_collection(
                name=COLLECTION_NAME,
                metadata={"hnsw:space": "cosine"},
            )
            if self.records:
                ids = list(self.records.keys())
                docs = [self.records[i]["content"] for i in ids]
                metas = [self._record_metadata(self.records[i]) for i in ids]
                embs = self._encode(docs)
                self.collection.upsert(ids=ids, documents=docs, metadatas=metas, embeddings=embs)
            self._render_markdown()
            return {"status": "rebuilt", "count": len(self.records)}


STORE: MemoryStore | None = None
SERVER: ThreadingHTTPServer | None = None


class MemoryHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        logger.info("%s - %s", self.address_string(), format % args)

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw) if raw.strip() else {}

    def do_GET(self) -> None:
        assert STORE is not None
        if self.path == "/health":
            self._send_json(200, STORE.health())
            return
        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        assert STORE is not None
        try:
            body = self._read_json()
            if self.path == "/search":
                out = STORE.search(
                    query=str(body.get("query", "")),
                    top_k=int(body.get("top_k", 5)),
                    category=body.get("category") or None,
                    wait_sec=float(body.get("wait_sec", 15.0)),
                )
                self._send_json(200, out)
            elif self.path == "/save":
                out = STORE.save(
                    content=str(body.get("content", "")),
                    category=str(body.get("category", "general")),
                    tags=body.get("tags") or [],
                    source_workspace=str(body.get("source_workspace", "")),
                    allow_duplicate=bool(body.get("allow_duplicate", False)),
                )
                self._send_json(200, out)
            elif self.path == "/update":
                out = STORE.update(
                    mem_id=str(body.get("id", "")),
                    content=body.get("content"),
                    category=body.get("category"),
                    tags=body.get("tags"),
                )
                self._send_json(200, out)
            elif self.path == "/delete":
                out = STORE.delete(mem_id=str(body.get("id", "")))
                self._send_json(200, out)
            elif self.path == "/list":
                out = STORE.list_memories(
                    category=body.get("category") or None,
                    limit=int(body.get("limit", 20)),
                )
                self._send_json(200, out)
            elif self.path == "/rebuild":
                out = STORE.rebuild_index()
                self._send_json(200, out)
            elif self.path == "/shutdown":
                self._send_json(200, {"status": "shutting_down"})
                if SERVER is not None:
                    threading.Thread(target=SERVER.shutdown, daemon=True).start()
            else:
                self._send_json(404, {"error": f"Unknown route: {self.path}"})
        except KeyError as exc:
            self._send_json(404, {"error": str(exc)})
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except Exception as exc:
            logger.exception("Error handling POST %s", self.path)
            self._send_json(500, {"error": str(exc)})


def _lower_process_priority() -> None:
    if os.name == "nt":
        try:
            import ctypes

            BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            ctypes.windll.kernel32.SetPriorityClass(handle, BELOW_NORMAL_PRIORITY_CLASS)
        except Exception:
            pass
    else:
        try:
            os.nice(5)
        except Exception:
            pass


def main() -> int:
    global STORE, SERVER
    _lower_process_priority()
    parser = argparse.ArgumentParser(description="agy-memory local long-term memory daemon")
    parser.add_argument("--rebuild", action="store_true", help="Rebuild ChromaDB index from memories.jsonl and exit")
    args = parser.parse_args()

    STORE = MemoryStore()

    if args.rebuild:
        STORE._load_backend()
        res = STORE.rebuild_index()
        print(json.dumps(res, ensure_ascii=False))
        return 0

    try:
        SERVER = ThreadingHTTPServer((HOST, PORT), MemoryHandler)
    except OSError as exc:
        logger.info("Port %d already bound (%s); another daemon instance is likely running.", PORT, exc)
        return 0

    logger.info("Listening on http://%s:%d (PID=%d)", HOST, PORT, os.getpid())
    STORE.load_backend_async()
    try:
        SERVER.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        SERVER.server_close()
        logger.info("Daemon stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
