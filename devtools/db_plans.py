"""Dev-only: seed a large database and time the hot queries (sidebar, file list/tree, knowledge
search, folder lookups) with EXPLAIN ANALYZE. Usage: python devtools/db_plans.py --pg URL"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent.db import Database  # noqa: E402

QUERIES = {
    "sidebar (500 newest chats + status)": """SELECT c.id, c.title, c.model, c.project_id, c.created_at, c.updated_at,
        (SELECT g.status FROM generations g WHERE g.conversation_id=c.id AND g.status IN ('running','waiting_approval')
         ORDER BY g.created_at DESC LIMIT 1) AS active_status,
        EXISTS (SELECT 1 FROM scheduled_tasks t WHERE t.conversation_id=c.id) AS is_task
        FROM conversations c ORDER BY c.updated_at DESC LIMIT 500""",
    "sidebar title search": "SELECT id FROM conversations c WHERE c.title ILIKE '%chat 17%' ORDER BY c.updated_at DESC LIMIT 500",
    "open chat (messages)": "SELECT * FROM messages WHERE conversation_id='c00042' ORDER BY id",
    "file list of a project (v4: lateral counts)": """SELECT f.id, coalesce(c.n,0), coalesce(c.e,0) FROM files f
        LEFT JOIN LATERAL (SELECT count(*) AS n, count(ch.embedding) AS e FROM chunks ch WHERE ch.file_id = f.id) c ON true
        WHERE f.project_id = 'p3' ORDER BY f.path, f.filename""",
    "file list of a project (v3: correlated subqueries)": """SELECT f.id, (SELECT count(*) FROM chunks c WHERE c.file_id=f.id),
        (SELECT count(*) FROM chunks c WHERE c.file_id=f.id AND c.embedding IS NOT NULL) FROM files f
        WHERE f.project_id = 'p3' ORDER BY f.created_at DESC""",
    "folders of a scope": "SELECT path FROM folders WHERE COALESCE(project_id,'')='p3' ORDER BY path",
    "files inside a folder (zip / delete)": "SELECT id FROM files f WHERE COALESCE(f.project_id,'')='p3' AND (f.path='docs/3' OR f.path LIKE 'docs/3/%') ORDER BY f.path, f.filename",
    "resolve a path": "SELECT id FROM files f WHERE (f.project_id='p3' OR f.project_id IS NULL) AND f.path='docs/3/sub' AND f.filename='file-3.md'",
    "name free check": "SELECT EXISTS (SELECT 1 FROM files WHERE COALESCE(project_id,'')='p3' AND path='docs/3' AND filename='x.md')",
    "knowledge search (keyword)": """SELECT c.id FROM chunks c JOIN files f ON f.id=c.file_id
        WHERE (c.tsv @@ plainto_tsquery('simple','lantern festival') OR c.content ILIKE ANY(ARRAY['%lantern%','%festival%']))
        AND (f.project_id='p3' OR f.project_id IS NULL)
        ORDER BY ts_rank_cd(c.tsv, plainto_tsquery('simple','lantern festival')) DESC LIMIT 30""",
}


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pg", default="postgresql://postgres@127.0.0.1:54329/postgres")
    a = ap.parse_args()
    name = "lk_plans"
    with psycopg.connect(a.pg, autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        c.execute(f'CREATE DATABASE "{name}"')
    url = a.pg.rsplit("/", 1)[0] + "/" + name
    db = Database(url)
    await db.open()
    await db.migrate()
    await db.close()
    out = {}
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("INSERT INTO projects (id, name) SELECT 'p' || i, 'Project ' || i FROM generate_series(0, 19) i")
        c.execute("""INSERT INTO conversations (id, title, project_id, updated_at)
                     SELECT 'c' || lpad(i::text, 5, '0'), 'chat ' || i, CASE WHEN i % 3 = 0 THEN 'p' || (i % 20) END,
                            now() - i * interval '1 minute' FROM generate_series(0, 4999) i""")
        c.execute("""INSERT INTO messages (conversation_id, role, content)
                     SELECT 'c' || lpad((i % 5000)::text, 5, '0'), CASE WHEN i % 2 = 0 THEN 'user' ELSE 'assistant' END,
                            'message ' || i || ' about lanterns and the festival' FROM generate_series(0, 199999) i""")
        c.execute("""INSERT INTO generations (id, conversation_id, status) SELECT 'g' || i, 'c' || lpad((i % 5000)::text, 5, '0'), 'done'
                     FROM generate_series(0, 19999) i""")
        c.execute("""INSERT INTO folders (project_id, path) SELECT 'p' || (i % 20), 'docs/' || i FROM generate_series(0, 399) i""")
        c.execute("""INSERT INTO folders (project_id, path) SELECT 'p' || (i % 20), 'docs/' || i || '/sub' FROM generate_series(0, 399) i""")
        c.execute("INSERT INTO folders (project_id, path) SELECT DISTINCT 'p' || i, 'docs' FROM generate_series(0, 19) i")
        c.execute("""INSERT INTO files (id, filename, path, s3_key, status, project_id)
                     SELECT 'f' || i, 'file-' || i || '.md', 'docs/' || (i % 400) || CASE WHEN i % 2 = 0 THEN '/sub' ELSE '' END,
                            'k' || i, 'ready', 'p' || (i % 20) FROM generate_series(0, 9999) i""")
        c.execute("""INSERT INTO chunks (file_id, ord, content) SELECT 'f' || (i % 10000), i / 10000,
                     'chunk ' || i || CASE WHEN i % 50 = 0 THEN ' lantern festival notes' ELSE ' ordinary text' END
                     FROM generate_series(0, 199999) i""")
        c.execute("ANALYZE")
        for label, q in QUERIES.items():
            times = []
            for _ in range(5):
                t0 = time.perf_counter()
                c.execute(q).fetchall()
                times.append((time.perf_counter() - t0) * 1000)
            plan = c.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + q).fetchone()[0][0]
            out[label] = {"ms_median_of_5": round(sorted(times)[2], 2), "planning_ms": round(plan["Planning Time"], 2),
                          "execution_ms": round(plan["Execution Time"], 2), "top_node": plan["Plan"]["Node Type"]}
            print(f"{label:55s} {out[label]['ms_median_of_5']:8.2f} ms  ({plan['Plan']['Node Type']})")
    with psycopg.connect(a.pg, autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    print(json.dumps(out))


if __name__ == "__main__":
    asyncio.run(main())
