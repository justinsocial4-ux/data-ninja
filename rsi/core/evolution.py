import sqlite3
import os
import logging
from datetime import datetime
from typing import Optional, List, Dict

logger = logging.getLogger(__name__)

class EvolutionEngine:
    """
    Persistent memory for the Data Ninja.
    Remembers human-approved matches to ensure 100% accuracy on recurring data.
    V3: Adds audit trail, stale detection, and CRUD operations for memory hygiene.
    """
    def __init__(self, db_path: str = "data/db/evolution.db"):
        self.db_path = db_path
        self._init_db()

    def _init_db(self):
        # Ensure parent directories exist
        db_dir = os.path.dirname(self.db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir, exist_ok=True)

        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        # Core mapping table
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS mapping_memory (
                source_val TEXT,
                target_id TEXT,
                match_key TEXT,
                object_type TEXT,
                last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_verified TIMESTAMP,
                verified_exists BOOLEAN DEFAULT 1,
                PRIMARY KEY (source_val, match_key, object_type)
            )
        ''')

        # Audit trail — every remember/forget/stale action is logged
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_val TEXT,
                target_id TEXT,
                match_key TEXT,
                object_type TEXT,
                confidence REAL,
                match_type TEXT,
                action TEXT,
                reason TEXT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Migrate existing DBs: add columns if they don't exist
        try:
            cursor.execute("SELECT last_verified FROM mapping_memory LIMIT 1")
        except sqlite3.OperationalError:
            cursor.execute("ALTER TABLE mapping_memory ADD COLUMN last_verified TIMESTAMP")
            cursor.execute("ALTER TABLE mapping_memory ADD COLUMN verified_exists BOOLEAN DEFAULT 1")
            logger.info("Migrated mapping_memory: added last_verified, verified_exists")

        conn.commit()
        conn.close()

    def _log_audit(self, conn, source_val: str, target_id: str, match_key: str,
                   object_type: str, action: str, reason: str = "",
                   confidence: float = None, match_type: str = ""):
        """Write an entry to the audit log."""
        conn.execute('''
            INSERT INTO audit_log (source_val, target_id, match_key, object_type,
                                   confidence, match_type, action, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (source_val, target_id, match_key, object_type,
              confidence, match_type, action, reason))

    def remember(self, source_val: str, target_id: str, match_key: str, object_type: str,
                 confidence: float = None, match_type: str = ""):
        """Save a successful mapping to memory with audit trail."""
        if not source_val or not target_id:
            return

        normalized = str(source_val).lower().strip()
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute('''
                INSERT OR REPLACE INTO mapping_memory
                    (source_val, target_id, match_key, object_type, last_seen, verified_exists)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, 1)
            ''', (normalized, target_id, match_key, object_type))
            self._log_audit(conn, normalized, target_id, match_key, object_type,
                           action="remember", confidence=confidence, match_type=match_type)
            conn.commit()
        finally:
            conn.close()

    def recall(self, source_val: str, match_key: str, object_type: str) -> Optional[str]:
        """Retrieve a remembered SFDC ID for a given source value."""
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.execute('''
                SELECT target_id FROM mapping_memory
                WHERE source_val = ? AND match_key = ? AND object_type = ?
                  AND verified_exists = 1
            ''', (str(source_val).lower().strip(), match_key, object_type))
            row = cursor.fetchone()
            return row[0] if row else None
        finally:
            conn.close()

    def forget(self, source_val: str, match_key: str = None, object_type: str = None,
               reason: str = "manual") -> int:
        """Remove mapping(s) from memory. Returns count of removed mappings."""
        normalized = str(source_val).lower().strip()
        conn = sqlite3.connect(self.db_path)
        try:
            # Get matching rows for audit before deleting
            where = "WHERE source_val = ?"
            params = [normalized]
            if match_key:
                where += " AND match_key = ?"
                params.append(match_key)
            if object_type:
                where += " AND object_type = ?"
                params.append(object_type)

            rows = conn.execute(
                f"SELECT source_val, target_id, match_key, object_type FROM mapping_memory {where}",
                params
            ).fetchall()

            for row in rows:
                self._log_audit(conn, row[0], row[1], row[2], row[3],
                               action="forget", reason=reason)

            conn.execute(f"DELETE FROM mapping_memory {where}", params)
            conn.commit()
            count = len(rows)
            if count:
                logger.info(f"Forgot {count} mapping(s) for '{source_val}' ({reason})")
            return count
        finally:
            conn.close()

    def list_mappings(self, object_type: str = None, search: str = None,
                      limit: int = 100) -> List[Dict]:
        """List stored mappings with optional filters."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            query = "SELECT * FROM mapping_memory WHERE 1=1"
            params = []

            if object_type:
                query += " AND object_type = ?"
                params.append(object_type)
            if search:
                query += " AND source_val LIKE ?"
                params.append(f"%{search.lower()}%")

            query += " ORDER BY last_seen DESC LIMIT ?"
            params.append(limit)

            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def mark_stale(self, target_ids: List[str], reason: str = "stale_removed") -> int:
        """Mark mappings as stale (target no longer exists in SFDC)."""
        if not target_ids:
            return 0

        conn = sqlite3.connect(self.db_path)
        try:
            count = 0
            for tid in target_ids:
                rows = conn.execute(
                    "SELECT source_val, target_id, match_key, object_type FROM mapping_memory WHERE target_id = ?",
                    (tid,)
                ).fetchall()

                for row in rows:
                    self._log_audit(conn, row[0], row[1], row[2], row[3],
                                   action="stale_removed", reason=reason)
                    count += 1

                conn.execute(
                    "UPDATE mapping_memory SET verified_exists = 0, last_verified = CURRENT_TIMESTAMP WHERE target_id = ?",
                    (tid,)
                )

            conn.commit()
            if count:
                logger.info(f"Marked {count} mapping(s) as stale")
            return count
        finally:
            conn.close()

    def mark_verified(self, target_ids: List[str]):
        """Mark mappings as verified (target confirmed to exist)."""
        if not target_ids:
            return

        conn = sqlite3.connect(self.db_path)
        try:
            for tid in target_ids:
                conn.execute(
                    "UPDATE mapping_memory SET last_verified = CURRENT_TIMESTAMP, verified_exists = 1 WHERE target_id = ?",
                    (tid,)
                )
            conn.commit()
        finally:
            conn.close()

    def get_stats(self) -> Dict:
        """Get summary statistics about evolution memory."""
        conn = sqlite3.connect(self.db_path)
        try:
            total = conn.execute("SELECT COUNT(*) FROM mapping_memory").fetchone()[0]
            verified = conn.execute("SELECT COUNT(*) FROM mapping_memory WHERE verified_exists = 1").fetchone()[0]
            stale = conn.execute("SELECT COUNT(*) FROM mapping_memory WHERE verified_exists = 0").fetchone()[0]
            by_object = conn.execute(
                "SELECT object_type, COUNT(*) FROM mapping_memory GROUP BY object_type"
            ).fetchall()
            audit_count = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]

            return {
                "total_mappings": total,
                "verified": verified,
                "stale": stale,
                "by_object": {row[0]: row[1] for row in by_object},
                "audit_entries": audit_count,
            }
        finally:
            conn.close()

    def get_audit_log(self, limit: int = 50, action: str = None) -> List[Dict]:
        """Retrieve recent audit log entries."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            query = "SELECT * FROM audit_log WHERE 1=1"
            params = []
            if action:
                query += " AND action = ?"
                params.append(action)
            query += " ORDER BY timestamp DESC LIMIT ?"
            params.append(limit)

            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
