"""Persistent delivery leases. Producers retain the original task until acknowledged."""
import time


class DeliveryStore:
    def init_deliveries(self):
        self._conn.execute("""CREATE TABLE IF NOT EXISTS delivery_queue(
            key TEXT PRIMARY KEY, source TEXT NOT NULL, state TEXT NOT NULL,
            attempts INTEGER NOT NULL, retry_at REAL NOT NULL, expires REAL NOT NULL)""")
        self._conn.execute("""CREATE TABLE IF NOT EXISTS delivery_history(
            source TEXT NOT NULL, state TEXT NOT NULL, stamp REAL NOT NULL)""")
        self._conn.execute("CREATE INDEX IF NOT EXISTS history_stamp ON delivery_history(stamp)")

    def claim_delivery(self, key, source, expires):
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute("""INSERT OR IGNORE INTO delivery_queue
                VALUES(?,?,'pending',0,0,?)""", (key, source, expires))
            row = self._conn.execute("SELECT * FROM delivery_queue WHERE key=?", (key,)).fetchone()
            if row["state"] in ("confirmed", "cancelled", "expired"):
                return row["state"]
            if now >= expires:
                self._conn.execute("UPDATE delivery_queue SET state='expired' WHERE key=?", (key,))
                return "expired"
            if row["state"] == "unknown" and row["attempts"] >= 3:
                return "waiting"
            if row["retry_at"] > now:
                return "waiting"
            self._conn.execute("""UPDATE delivery_queue SET state='sending',
                attempts=attempts+1,retry_at=? WHERE key=?""", (now + 60, key))
            return "send"

    def record_delivery(self, source, status, key=None):
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute("INSERT INTO delivery_history VALUES (?,?,?)", (source, status, now))
            self._conn.execute("DELETE FROM delivery_queue WHERE expires < ? AND state IN ('confirmed','cancelled','expired')", (now-30*86400,))
            self._conn.execute("DELETE FROM delivery_history WHERE stamp < ?", (now-30*86400,))
            if key:
                self._conn.execute("""UPDATE delivery_queue SET state=?,
                    retry_at=?+min(900,20*(1 << min(attempts-1,6)))
                    WHERE key=? AND state='sending'""", (status, now, key))

    def delivery_expired(self, key):
        with self._lock:
            return bool(self._conn.execute(
                "SELECT 1 FROM delivery_queue WHERE key=? AND state='expired'", (key,)
            ).fetchone())

    def cancel_delivery(self, key):
        with self._lock, self._conn:
            self._conn.execute("UPDATE delivery_queue SET state='cancelled' WHERE key=?", (key,))

    def delivery_stats(self):
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute("""UPDATE delivery_queue SET state='expired'
                WHERE expires<=? AND state NOT IN ('cancelled','confirmed') AND (state != 'sending' OR retry_at<=?)""", (now, now))
            recent = dict(self._conn.execute("""SELECT state,count(*) FROM delivery_history
                WHERE stamp>=? GROUP BY state""", (now-86400,)))
            active = dict(self._conn.execute("SELECT state,count(*) FROM delivery_queue GROUP BY state"))
        return active, recent
