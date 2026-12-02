import sqlite3
import asyncio
import json
import os
import re
import urllib.parse
from typing import List, Dict, Any, Optional
from app.config import settings

_USE_POSTGRES: Optional[bool] = None

def is_postgres() -> bool:
    global _USE_POSTGRES
    if _USE_POSTGRES is not None:
        return _USE_POSTGRES
    url = (settings.DATABASE_URL or "").strip().strip('"').strip("'")
    return url.startswith("postgres://") or url.startswith("postgresql://")

def _get_pg_connection():
    import psycopg2
    from psycopg2.extras import RealDictCursor
    raw_url = (settings.DATABASE_URL or "").strip().strip('"').strip("'")
    if raw_url.startswith("postgres://"):
        raw_url = "postgresql://" + raw_url[len("postgres://"):]
    
    # Auto-encode special characters in password (like #, ?, etc.) if raw
    m = re.match(r'^(postgresql?://)([^:]+):(.*)@([^@]+)$', raw_url)
    if m:
        prefix, user, password, host_part = m.groups()
        encoded_pass = urllib.parse.quote_plus(urllib.parse.unquote_plus(password))
        raw_url = f"{prefix}{user}:{encoded_pass}@{host_part}"

    # Supabase AWS pooler requires SSL. Append sslmode=require if not present
    if "sslmode=" not in raw_url:
        separator = "&" if "?" in raw_url else "?"
        raw_url = f"{raw_url}{separator}sslmode=require"

    return psycopg2.connect(raw_url, cursor_factory=RealDictCursor, connect_timeout=5)

def _get_sqlite_connection():
    db_path = settings.DB_FILE
    db_dir = os.path.dirname(db_path)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn

def _init_sqlite_tables():
    with _get_sqlite_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                tags TEXT DEFAULT 'general',
                raw_text TEXT NOT NULL,
                chunk_count INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                doc_id INTEGER NOT NULL,
                chunk_index INTEGER NOT NULL,
                title TEXT NOT NULL,
                text TEXT NOT NULL,
                embedding TEXT NOT NULL,
                FOREIGN KEY (doc_id) REFERENCES documents(id) ON DELETE CASCADE
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS chat_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                question TEXT NOT NULL,
                answer TEXT NOT NULL,
                provider TEXT NOT NULL,
                contexts TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()

def _sync_init_db():
    global _USE_POSTGRES
    # 1. Always ensure local SQLite tables exist so the app NEVER crashes on fallback
    _init_sqlite_tables()

    # 2. Try connecting and initializing PostgreSQL if DATABASE_URL is configured
    if is_postgres():
        try:
            with _get_pg_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS documents (
                            id BIGSERIAL PRIMARY KEY,
                            title TEXT NOT NULL,
                            tags TEXT DEFAULT 'general',
                            raw_text TEXT NOT NULL,
                            chunk_count INTEGER DEFAULT 0,
                            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                        );
                    """)
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS chunks (
                            id BIGSERIAL PRIMARY KEY,
                            doc_id BIGINT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                            chunk_index INTEGER NOT NULL,
                            title TEXT NOT NULL,
                            text TEXT NOT NULL,
                            embedding TEXT NOT NULL
                        );
                    """)
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS chat_history (
                            id BIGSERIAL PRIMARY KEY,
                            question TEXT NOT NULL,
                            answer TEXT NOT NULL,
                            provider TEXT NOT NULL,
                            contexts TEXT,
                            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                        );
                    """)
                conn.commit()
            _USE_POSTGRES = True
            print("[Database] Successfully connected to Supabase PostgreSQL!")
            return
        except Exception as e:
            print(f"[Database Warning] Supabase PostgreSQL connection error: {e}")
            print("[Database Resilient Fallback] Operating on local SQLite storage so server stays online.")
            _USE_POSTGRES = False

async def init_db():
    await asyncio.to_thread(_sync_init_db)

def _sync_insert_document(title: str, text: str, tags: str) -> int:
    global _USE_POSTGRES
    if is_postgres():
        try:
            with _get_pg_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(
                        "INSERT INTO documents (title, raw_text, tags) VALUES (%s, %s, %s) RETURNING id;",
                        (title, text, tags)
                    )
                    row = cursor.fetchone()
                    conn.commit()
                    return int(row["id"])
        except Exception as e:
            print(f"[Database Error] Postgres insert_document failed: {e}. Falling back to SQLite.")
            _USE_POSTGRES = False

    with _get_sqlite_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO documents (title, raw_text, tags) VALUES (?, ?, ?)",
            (title, text, tags)
        )
        conn.commit()
        return cursor.lastrowid

async def insert_document(title: str, text: str, tags: str = "general") -> int:
    return await asyncio.to_thread(_sync_insert_document, title, text, tags)

def _sync_insert_chunk(doc_id: int, chunk_index: int, title: str, text: str, embedding: List[float]) -> int:
    global _USE_POSTGRES
    emb_json = json.dumps(embedding)
    if is_postgres():
        try:
            with _get_pg_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(
                        "INSERT INTO chunks (doc_id, chunk_index, title, text, embedding) VALUES (%s, %s, %s, %s, %s) RETURNING id;",
                        (doc_id, chunk_index, title, text, emb_json)
                    )
                    row = cursor.fetchone()
                    cursor.execute(
                        "UPDATE documents SET chunk_count = chunk_count + 1 WHERE id = %s;",
                        (doc_id,)
                    )
                    conn.commit()
                    return int(row["id"])
        except Exception as e:
            print(f"[Database Error] Postgres insert_chunk failed: {e}. Falling back to SQLite.")
            _USE_POSTGRES = False

    with _get_sqlite_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO chunks (doc_id, chunk_index, title, text, embedding) VALUES (?, ?, ?, ?, ?)",
            (doc_id, chunk_index, title, text, emb_json)
        )
        cursor.execute(
            "UPDATE documents SET chunk_count = chunk_count + 1 WHERE id = ?",
            (doc_id,)
        )
        conn.commit()
        return cursor.lastrowid

async def insert_chunk(doc_id: int, chunk_index: int, title: str, text: str, embedding: List[float]) -> int:
    return await asyncio.to_thread(_sync_insert_chunk, doc_id, chunk_index, title, text, embedding)

def _sync_get_all_documents() -> List[Dict[str, Any]]:
    global _USE_POSTGRES
    if is_postgres():
        try:
            with _get_pg_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(
                        "SELECT id, title, SUBSTRING(raw_text FROM 1 FOR 120) as preview, chunk_count, created_at FROM documents ORDER BY id DESC;"
                    )
                    rows = cursor.fetchall()
                    out = []
                    for r in rows:
                        d = dict(r)
                        d["created_at"] = str(d["created_at"]) if d.get("created_at") is not None else ""
                        out.append(d)
                    return out
        except Exception as e:
            print(f"[Database Error] Postgres get_all_documents failed: {e}. Falling back to SQLite.")
            _USE_POSTGRES = False

    with _get_sqlite_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, title, substr(raw_text, 1, 120) as preview, chunk_count, created_at FROM documents ORDER BY id DESC"
        )
        rows = cursor.fetchall()
        out = []
        for row in rows:
            d = dict(row)
            d["created_at"] = str(d["created_at"]) if d.get("created_at") is not None else ""
            out.append(d)
        return out

async def get_all_documents() -> List[Dict[str, Any]]:
    return await asyncio.to_thread(_sync_get_all_documents)

def _sync_get_all_chunks() -> List[Dict[str, Any]]:
    global _USE_POSTGRES
    if is_postgres():
        try:
            with _get_pg_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT id, doc_id, chunk_index, title, text, embedding FROM chunks;")
                    rows = cursor.fetchall()
                    result = []
                    for r in rows:
                        d = dict(r)
                        d["embedding"] = json.loads(d["embedding"]) if isinstance(d["embedding"], str) else d["embedding"]
                        result.append(d)
                    return result
        except Exception as e:
            print(f"[Database Error] Postgres get_all_chunks failed: {e}. Falling back to SQLite.")
            _USE_POSTGRES = False

    with _get_sqlite_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, doc_id, chunk_index, title, text, embedding FROM chunks")
        rows = cursor.fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["embedding"] = json.loads(d["embedding"])
            result.append(d)
        return result

async def get_all_chunks() -> List[Dict[str, Any]]:
    return await asyncio.to_thread(_sync_get_all_chunks)

def _sync_delete_document(doc_id: int) -> bool:
    global _USE_POSTGRES
    if is_postgres():
        try:
            with _get_pg_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("DELETE FROM chunks WHERE doc_id = %s;", (doc_id,))
                    cursor.execute("DELETE FROM documents WHERE id = %s;", (doc_id,))
                    conn.commit()
                    return cursor.rowcount > 0
        except Exception as e:
            print(f"[Database Error] Postgres delete_document failed: {e}. Falling back to SQLite.")
            _USE_POSTGRES = False

    with _get_sqlite_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
        cursor.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
        conn.commit()
        return cursor.rowcount > 0

async def delete_document(doc_id: int) -> bool:
    return await asyncio.to_thread(_sync_delete_document, doc_id)

def _sync_record_chat(question: str, answer: str, provider: str, contexts: List[Dict[str, Any]]):
    global _USE_POSTGRES
    ctx_json = json.dumps(contexts)
    if is_postgres():
        try:
            with _get_pg_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(
                        "INSERT INTO chat_history (question, answer, provider, contexts) VALUES (%s, %s, %s, %s);",
                        (question, answer, provider, ctx_json)
                    )
                conn.commit()
                return
        except Exception as e:
            print(f"[Database Error] Postgres record_chat failed: {e}. Falling back to SQLite.")
            _USE_POSTGRES = False

    with _get_sqlite_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO chat_history (question, answer, provider, contexts) VALUES (?, ?, ?, ?)",
            (question, answer, provider, ctx_json)
        )
        conn.commit()

async def record_chat(question: str, answer: str, provider: str, contexts: List[Dict[str, Any]]):
    await asyncio.to_thread(_sync_record_chat, question, answer, provider, contexts)

def _sync_get_doc_count() -> int:
    global _USE_POSTGRES
    if is_postgres():
        try:
            with _get_pg_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT COUNT(*) as cnt FROM documents;")
                    row = cursor.fetchone()
                    return int(row["cnt"]) if row else 0
        except Exception as e:
            print(f"[Database Error] Postgres get_doc_count failed: {e}. Falling back to SQLite.")
            _USE_POSTGRES = False

    with _get_sqlite_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM documents")
        row = cursor.fetchone()
        return row[0] if row else 0

async def get_doc_count() -> int:
    return await asyncio.to_thread(_sync_get_doc_count)
