"""SQLite 存储：聊天历史、提醒、校园截止清单和个人清单。"""
import json
import sqlite3
import threading
import time
from pathlib import Path


from .delivery import DeliveryStore


class DB(DeliveryStore):
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._lock = threading.Lock()
        self._init_tables()

    def _init_tables(self):
        with self._lock, self._conn:
            c = self._conn
            c.execute("BEGIN IMMEDIATE")
            self.init_deliveries()
            c.execute("""CREATE TABLE IF NOT EXISTS campus_tasks(
                source TEXT, position INTEGER, due_at REAL, title TEXT, context TEXT, url TEXT,
                PRIMARY KEY(source,position))""")
            c.execute("CREATE INDEX IF NOT EXISTS task_due ON campus_tasks(due_at)")
            c.execute(
                """CREATE TABLE IF NOT EXISTS chat_history(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session TEXT NOT NULL,      -- 'group:123' / 'private:456'
                    role TEXT NOT NULL,         -- user / assistant
                    content TEXT NOT NULL,
                    ts REAL NOT NULL)"""
            )
            c.execute("CREATE INDEX IF NOT EXISTS idx_session ON chat_history(session, id)")
            c.execute(
                """CREATE TABLE IF NOT EXISTS reminders(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    target TEXT NOT NULL,
                    fire_at REAL NOT NULL,
                    content TEXT NOT NULL,
                    owner TEXT NOT NULL)"""
            )
            c.execute(
                """CREATE TABLE IF NOT EXISTS deadline_snapshots(
                    source TEXT PRIMARY KEY,
                    updated_at REAL NOT NULL,
                    partial INTEGER NOT NULL,
                    items TEXT NOT NULL)"""
            )
            c.execute(
                """CREATE TABLE IF NOT EXISTS notice_tags(
                    owner INTEGER NOT NULL,
                    key TEXT NOT NULL,
                    label TEXT NOT NULL,
                    PRIMARY KEY(owner, key))"""
            )
            c.execute(
                """CREATE TABLE IF NOT EXISTS checklists(
                    id INTEGER PRIMARY KEY,
                    owner INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    deadline TEXT,
                    note TEXT NOT NULL DEFAULT '')"""
            )
            columns = {row["name"] for row in c.execute("PRAGMA table_info(checklists)")}
            if "deadline" not in columns:
                c.execute("ALTER TABLE checklists ADD COLUMN deadline TEXT")
            if "note" not in columns:
                c.execute("ALTER TABLE checklists ADD COLUMN note TEXT NOT NULL DEFAULT ''")
            c.execute("CREATE INDEX IF NOT EXISTS idx_checklists_owner ON checklists(owner, id)")
            c.execute(
                """CREATE TABLE IF NOT EXISTS checklist_items(
                    checklist_id INTEGER NOT NULL REFERENCES checklists(id),
                    position INTEGER NOT NULL CHECK(position > 0),
                    text TEXT NOT NULL,
                    done INTEGER NOT NULL DEFAULT 0 CHECK(done IN (0, 1)),
                    PRIMARY KEY(checklist_id, position))"""
            )
            c.execute(
                """CREATE TABLE IF NOT EXISTS feature_settings(
                    scope TEXT NOT NULL,
                    name TEXT NOT NULL,
                    value TEXT NOT NULL,
                    PRIMARY KEY(scope, name))"""
            )

            for row in c.execute("SELECT source,items FROM deadline_snapshots"):
                self._replace_tasks(row["source"], json.loads(row["items"]))

    def _replace_tasks(self, source, items):
        self._conn.execute("DELETE FROM campus_tasks WHERE source=?", (source,))
        self._conn.executemany("INSERT INTO campus_tasks VALUES (?,?,?,?,?,?)", [
            (source, i, task["due_at"], task["title"], task.get("context",""), task.get("url",""))
            for i, task in enumerate(items)
        ])

    def feature_value(self, scope: str, name: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM feature_settings WHERE scope=? AND name=?", (scope, name),
            ).fetchone()
        return row["value"] if row is not None else None

    def set_feature_value(self, scope: str, name: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO feature_settings(scope, name, value) VALUES (?, ?, ?)
                   ON CONFLICT(scope, name) DO UPDATE SET value=excluded.value""",
                (scope, name, value),
            )

    def create_checklist(self, owner: int, title: str, items: list[str], *,
                         deadline: str | None = None, note: str = "") -> int:
        with self._lock, self._conn:
            result = self._conn.execute(
                "INSERT INTO checklists(owner, title, deadline, note) VALUES (?, ?, ?, ?)",
                (owner, title, deadline, note),
            )
            checklist_id = result.lastrowid
            self._conn.executemany(
                "INSERT INTO checklist_items(checklist_id, position, text) VALUES (?, ?, ?)",
                ((checklist_id, position, text) for position, text in enumerate(items, 1)),
            )
        return checklist_id

    def list_checklists(self, owner: int, limit: int, offset: int) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT c.id, c.title, c.deadline, COUNT(i.position) AS total,
                          COALESCE(SUM(i.done), 0) AS completed
                   FROM checklists c
                   LEFT JOIN checklist_items i ON i.checklist_id=c.id
                   WHERE c.owner=?
                   GROUP BY c.id
                   ORDER BY c.id DESC
                   LIMIT ? OFFSET ?""",
                (owner, limit, offset),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_pending_checklists(self, owner: int, limit: int) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT c.id, c.title, c.deadline, COUNT(i.position) AS total,
                          SUM(i.done) AS completed
                   FROM checklists c
                   JOIN checklist_items i ON i.checklist_id=c.id
                   WHERE c.owner=?
                   GROUP BY c.id
                   HAVING SUM(i.done) < COUNT(i.position)
                   ORDER BY c.deadline IS NULL, c.deadline, c.id DESC
                   LIMIT ?""",
                (owner, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_checklist(self, owner: int, checklist_id: int) -> dict | None:
        with self._lock:
            rows = self._conn.execute(
                """SELECT c.title, c.deadline, c.note, i.position, i.text, i.done
                   FROM checklists c
                   LEFT JOIN checklist_items i ON i.checklist_id=c.id
                   WHERE c.owner=? AND c.id=?
                   ORDER BY i.position""",
                (owner, checklist_id),
            ).fetchall()
        if not rows:
            return None
        return {
            "title": rows[0]["title"],
            "deadline": rows[0]["deadline"],
            "note": rows[0]["note"],
            "items": [dict(row) for row in rows if row["position"] is not None],
        }

    def set_checklist_item(self, owner: int, checklist_id: int, position: int, done: bool) -> bool:
        with self._lock, self._conn:
            result = self._conn.execute(
                """UPDATE checklist_items SET done=?
                   WHERE checklist_id=? AND position=? AND EXISTS (
                       SELECT 1 FROM checklists c WHERE c.id=checklist_items.checklist_id AND c.owner=?
                   )""",
                (done, checklist_id, position, owner),
            )
        return bool(result.rowcount)

    def notice_tags(self, owner: int) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, label FROM notice_tags WHERE owner=? ORDER BY rowid", (owner,)
            ).fetchall()
        return {row["key"]: row["label"] for row in rows}

    def add_notice_tag(self, owner: int, key: str, label: str):
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO notice_tags(owner, key, label) VALUES (?, ?, ?)",
                (owner, key, label),
            )

    def remove_notice_tag(self, owner: int, key: str) -> bool:
        with self._lock, self._conn:
            result = self._conn.execute(
                "DELETE FROM notice_tags WHERE owner=? AND key=?", (owner, key)
            )
        return bool(result.rowcount)

    def save_deadline_snapshot(self, source: str, items: list[dict], *, partial: bool):
        payload = json.dumps(items, ensure_ascii=False)
        with self._lock, self._conn:
            self._replace_tasks(source, items)
            self._conn.execute(
                """INSERT INTO deadline_snapshots(source, updated_at, partial, items)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(source) DO UPDATE SET updated_at=excluded.updated_at,
                       partial=excluded.partial, items=excluded.items""",
                (source, time.time(), partial, payload),
            )

    def deadline_snapshots(self) -> dict:
        with self._lock:
            sources = {r["source"]: (r["updated_at"], bool(r["partial"]), [])
                       for r in self._conn.execute("SELECT source, updated_at, partial FROM deadline_snapshots")}
            for row in self._conn.execute("SELECT * FROM campus_tasks ORDER BY source,position"):
                if row["source"] in sources:
                    sources[row["source"]][2].append({k: row[k] for k in ("due_at","title","context","url")})
            return sources

    # ---------- 聊天历史 ----------
    def recent(self, session: str, n: int) -> list[tuple[str, str]]:
        """取某个会话最近 n 条 (role, content)，按时间正序"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT role, content FROM chat_history WHERE session=? "
                "ORDER BY id DESC LIMIT ?",
                (session, n),
            ).fetchall()
        return list(reversed([(r["role"], r["content"]) for r in rows]))

    def add_message(self, session: str, role: str, content: str):
        with self._lock:
            self._conn.execute(
                "INSERT INTO chat_history(session, role, content, ts) VALUES(?,?,?,?)",
                (session, role, content, time.time()),
            )
            self._conn.commit()

    def trim(self, session: str, keep: int = 200):
        """防止某个会话的历史无限增长"""
        with self._lock:
            self._conn.execute(
                "DELETE FROM chat_history WHERE session=? AND id NOT IN "
                "(SELECT id FROM chat_history WHERE session=? ORDER BY id DESC LIMIT ?)",
                (session, session, keep),
            )
            self._conn.commit()

    # ---------- 提醒 ----------
    def add_reminder(self, target: str, fire_at: float, content: str, owner: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO reminders(target, fire_at, content, owner) VALUES(?,?,?,?)",
                (target, fire_at, content, owner),
            )
            self._conn.commit()
            return cur.lastrowid

    def due_reminders(self, now: float) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM reminders WHERE fire_at<=? ORDER BY fire_at", (now,)
            ).fetchall()
        return [dict(r) for r in rows]

    def list_reminders(self, owner: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM reminders WHERE owner=? ORDER BY fire_at", (owner,)
            ).fetchall()
        return [dict(r) for r in rows]

    def reminder_pending(self, rid):
        with self._lock:
            return bool(self._conn.execute("SELECT 1 FROM reminders WHERE id=?", (rid,)).fetchone())

    def delete_reminder(self, rid: int):
        with self._lock:
            self._conn.execute("DELETE FROM reminders WHERE id=?", (rid,))
            self._conn.commit()
