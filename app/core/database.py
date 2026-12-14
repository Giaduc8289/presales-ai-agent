import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
import os
from dotenv import load_dotenv

load_dotenv()

CONN_STR = os.getenv("LANGGRAPH_CHECKPOINT_DB")

def init_database():
    with psycopg.connect(CONN_STR, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")

            # 1. Bảng lưu tri thức sản phẩm & hồ sơ thầu cũ (Hybrid Search: Vector + Full-Text)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS knowledge_chunks (
                    id SERIAL PRIMARY KEY,
                    doc_name VARCHAR(255) NOT NULL,
                    module_name VARCHAR(100),
                    section_ref VARCHAR(255),
                    content TEXT NOT NULL,
                    content_hash VARCHAR(64),
                    source_sha256 VARCHAR(64),
                    source_page INTEGER,
                    source_sheet VARCHAR(255),
                    is_active BOOLEAN NOT NULL DEFAULT TRUE,
                    metadata JSONB DEFAULT '{}'::jsonb,
                    embedding vector(768), -- Kích thước vector của text-embedding-004
                    tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', content)) STORED,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            cur.execute("ALTER TABLE knowledge_chunks ADD COLUMN IF NOT EXISTS content_hash VARCHAR(64);")
            cur.execute("ALTER TABLE knowledge_chunks ADD COLUMN IF NOT EXISTS source_sha256 VARCHAR(64);")
            cur.execute("ALTER TABLE knowledge_chunks ADD COLUMN IF NOT EXISTS source_page INTEGER;")
            cur.execute("ALTER TABLE knowledge_chunks ADD COLUMN IF NOT EXISTS source_sheet VARCHAR(255);")
            cur.execute(
                "ALTER TABLE knowledge_chunks ADD COLUMN IF NOT EXISTS "
                "is_active BOOLEAN NOT NULL DEFAULT TRUE;"
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_knowledge_source_hash ON knowledge_chunks (module_name, doc_name, source_sha256);")
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_active_document "
                "ON knowledge_chunks (module_name, doc_name, is_active);"
            )
            # Tạo index tăng tốc tìm kiếm Vector và Từ khóa
            cur.execute("CREATE INDEX IF NOT EXISTS idx_knowledge_embedding ON knowledge_chunks USING hnsw (embedding vector_cosine_ops);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_knowledge_tsv ON knowledge_chunks USING gin(tsv);")

            # 2. Bảng định mức & đơn giá chuẩn (Cho Sizing & Pricing Agent)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS pricing_norms (
                    id SERIAL PRIMARY KEY,
                    item_code VARCHAR(50) UNIQUE NOT NULL,
                    category VARCHAR(50) NOT NULL, -- 'LICENSE', 'INFRA', 'MAN_DAY'
                    item_name VARCHAR(255) NOT NULL,
                    unit VARCHAR(50) NOT NULL,
                    unit_price NUMERIC(18, 2) NOT NULL,
                    sizing_rule JSONB DEFAULT '{}'::jsonb
                );
            """)
            cur.execute(
                "ALTER TABLE pricing_norms ADD COLUMN IF NOT EXISTS is_approved BOOLEAN NOT NULL DEFAULT FALSE;"
            )

    # 3. Tự động tạo các bảng checkpoints, checkpoint_blobs, checkpoint_writes của LangGraph
    with PostgresSaver.from_conn_string(CONN_STR) as checkpointer:
        checkpointer.setup()
    
    print("Khoi tao thanh cong PostgreSQL Schema (pgvector + LangGraph Checkpointer)!")

if __name__ == "__main__":
    init_database()