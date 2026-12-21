"""v2 data in backups (skills, projects, model tags, project links) and the 003 migration on a v1 database."""
from __future__ import annotations

import psycopg

from agent import backup
from agent.db import MIGRATIONS_DIR, Database
from agent.skills import SkillStore
from tests.conftest import drop_db, make_db, new_conv
from tests.test_files_backup import wait_file


async def test_backup_covers_v2_tables(client, app_server):
    sk = (await client.post("/api/skills", json={"name": "backup-skill", "description": "Kept in backups.", "body": "B"})).json()
    p = (await client.post("/api/projects", json={"name": "Backup project", "instructions": "PI", "skill_mode": "custom",
                                                  "skill_ids": [sk["id"]], "use_global_files": False})).json()
    cid = await new_conv(client, title="in project", project_id=p["id"])
    r = await client.post("/api/files", files={"file": ("pf.txt", b"project file for backup", "text/plain")}, data={"project_id": p["id"]})
    f = r.json()
    await wait_file(client, f["id"], app_server)
    await client.put("/api/providers/env1/tags", json={"model": "mock-embed", "tags": ["embedding", "chat"]})
    url = make_db("lanternkeep_backup_v2")
    try:
        data = (await client.get("/api/backup/export")).json()
        assert data["version"] == 4
        assert any(s["name"] == "backup-skill" for s in data["skills"]) and any(s["builtin"] for s in data["skills"])
        assert any(x["id"] == p["id"] for x in data["projects"])
        assert {"project_id": p["id"], "skill_id": sk["id"]} in data["project_skills"]
        assert any(m["model"] == "mock-embed" for m in data["model_tags"])
        assert next(c for c in data["conversations"] if c["id"] == cid)["project_id"] == p["id"]
        assert next(x for x in data["files"] if x["id"] == f["id"])["project_id"] == p["id"]

        db = Database(url)
        await db.open()
        await db.migrate()
        await SkillStore(db).sync_builtins()
        builtin_count = await db.fetchval("SELECT count(*) FROM skills WHERE builtin")
        counts = await backup.import_merge(db, data)
        assert counts["projects"] == len(data["projects"]) and counts["project_skills"] >= 1 and counts["model_tags"] >= 1
        assert counts["skills"] == len([s for s in data["skills"] if not s["builtin"]])
        assert await db.fetchval("SELECT count(*) FROM skills WHERE builtin") == builtin_count  # not duplicated
        assert await db.fetchval("SELECT project_id FROM conversations WHERE id=%s", (cid,)) == p["id"]
        assert await db.fetchval("SELECT project_id FROM files WHERE id=%s", (f["id"],)) == p["id"]
        row = await db.fetchrow("SELECT * FROM projects WHERE id=%s", (p["id"],))
        assert row["instructions"] == "PI" and row["skill_mode"] == "custom" and row["use_global_files"] is False
        again = await backup.import_merge(db, data)
        assert not any(again.get(k) for k in ("projects", "skills", "project_skills", "model_tags", "conversations"))
        # a v1 backup (no v2 keys) still imports
        v1 = {k: v for k, v in data.items() if k not in ("skills", "projects", "project_skills", "model_tags")}
        v1["version"] = 1
        for c in v1["conversations"]:
            c.pop("project_id", None)
        await backup.import_merge(db, v1)
        await db.close()
    finally:
        drop_db("lanternkeep_backup_v2")
        await client.delete(f"/api/projects/{p['id']}?chats=delete&files=delete")
        await client.delete(f"/api/skills/{sk['id']}")
        await client.put("/api/providers/env1/tags", json={"model": "mock-embed", "tags": None})


async def test_migration_003_on_v1_database():
    url = make_db("lanternkeep_mig_v1")
    try:
        with psycopg.connect(url, autocommit=True) as c:  # a database exactly as v1 left it
            c.execute("CREATE TABLE schema_migrations (version integer PRIMARY KEY, name text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())")
            for path in sorted(MIGRATIONS_DIR.glob("00[12]_*.sql")):
                c.execute(path.read_text(encoding="utf-8"))
                c.execute("INSERT INTO schema_migrations (version, name) VALUES (%s,%s)", (int(path.name[:3]), path.stem[4:]))
            c.execute("INSERT INTO conversations (id, title) VALUES ('old', 'v1 chat')")
            c.execute("INSERT INTO files (id, filename, s3_key, status) VALUES ('f1', 'old.txt', 'k', 'ready')")
        db = Database(url)
        await db.open()
        applied = await db.migrate()
        assert applied == [3, 4, 5, 6]
        assert await db.migrate() == []
        row = await db.fetchrow("SELECT title, project_id FROM conversations WHERE id='old'")
        assert row == {"title": "v1 chat", "project_id": None}
        assert await db.fetchval("SELECT project_id FROM files WHERE id='f1'") is None
        await db.close()
    finally:
        drop_db("lanternkeep_mig_v1")
