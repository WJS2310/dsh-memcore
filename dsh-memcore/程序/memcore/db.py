"""SQLite 真源层：schema + CRUD · 精简版

保留：records 核心字段、records_fts、events、cid_index、dirty。
删除：卦象/干支/河图/私密字段，hetu_center、user_profile、narratives、
entities、entity_relations 表，以及所有相关查询方法。
另：metrics 表与 log_metric() 于 2026-11-29 移除——原版只写不读的遥测，
精简版没有消费方，检索时白写一行还让库被无谓改动。
"""
import sqlite3
import time
import json
from .config import MemcoreConfig


class MemcoreDB:
    def __init__(self, config: MemcoreConfig):
        self.config = config
        self.conn = sqlite3.connect(config.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._setup()

    def _setup(self):
        c = self.conn
        c.executescript("""
            PRAGMA journal_mode = WAL;
            PRAGMA synchronous = NORMAL;

            CREATE TABLE IF NOT EXISTS records (
                cid TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                sid TEXT NOT NULL,
                text TEXT NOT NULL,
                scene_text TEXT,
                media_type TEXT DEFAULT 'text',
                feature_json TEXT,

                layer TEXT DEFAULT 'working',
                sal_base REAL DEFAULT 0.3,
                last_touch INTEGER,
                touch_count INTEGER DEFAULT 0,

                superseded INTEGER DEFAULT 0,
                event_key TEXT,
                simhash INTEGER,
                composite_tag TEXT,

                created_at INTEGER NOT NULL,
                msg_ts INTEGER
            );

            CREATE INDEX IF NOT EXISTS idx_layer ON records(layer, scope);
            CREATE INDEX IF NOT EXISTS idx_touch ON records(last_touch, sal_base);
            CREATE INDEX IF NOT EXISTS idx_event ON records(event_key);

            CREATE TABLE IF NOT EXISTS records_fts (
                cid TEXT,
                text TEXT,
                scene_text TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_fts_cid ON records_fts(cid);

            CREATE TABLE IF NOT EXISTS events (
                eid TEXT PRIMARY KEY,
                event_key TEXT NOT NULL,
                cids TEXT NOT NULL,
                event_type TEXT DEFAULT 'normal',
                created_at INTEGER,
                closed_at INTEGER
            );

            CREATE TABLE IF NOT EXISTS cid_index (
                cid TEXT NOT NULL,
                eid TEXT NOT NULL,
                PRIMARY KEY (cid, eid)
            );

            CREATE TABLE IF NOT EXISTS dirty (
                cid TEXT PRIMARY KEY,
                reason TEXT,
                marked_at INTEGER
            );
        """)
        c.commit()

    # ═══ CRUD ═══

    def insert_record(self, rec: dict):
        """单事务原子写入：records + fts 影子表 + dirty 标记。"""
        c = self.conn
        c.execute("""
            INSERT INTO records (
                cid, scope, sid, text, scene_text, media_type, feature_json,
                layer, sal_base, last_touch, touch_count,
                superseded, event_key, simhash, composite_tag,
                created_at, msg_ts
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            rec["cid"], rec["scope"], rec["sid"], rec["text"],
            rec.get("scene_text"), rec.get("media_type", "text"),
            rec.get("feature_json"),
            rec.get("layer", "working"), rec.get("sal_base", 0.3),
            rec.get("last_touch"), rec.get("touch_count", 0),
            rec.get("superseded", 0), rec.get("event_key"),
            rec.get("simhash"), rec.get("composite_tag"),
            rec["created_at"], rec.get("msg_ts"),
        ))
        c.execute("INSERT INTO records_fts (cid, text, scene_text) VALUES (?,?,?)",
                  (rec["cid"], rec["text"], rec.get("scene_text", "")))
        c.execute("INSERT OR REPLACE INTO dirty (cid, reason, marked_at) VALUES (?,?,?)",
                  (rec["cid"], "write", rec["created_at"]))
        c.commit()

    def fts_search(self, query: str, scope: str, limit: int = 50) -> list:
        """FTS 搜索（LIKE 兜底；中文短词靠 BM25 主路）。"""
        rows = self.conn.execute("""
            SELECT r.* FROM records r
            JOIN records_fts f ON r.cid = f.cid
            WHERE r.scope = ? AND r.superseded = 0
            AND (f.text LIKE ? OR f.scene_text LIKE ?)
            ORDER BY r.sal_base DESC
            LIMIT ?
        """, (scope, f"%{query}%", f"%{query}%", limit))
        return [dict(r) for r in rows]

    def get_by_cid(self, cid: str):
        row = self.conn.execute("SELECT * FROM records WHERE cid=?", (cid,)).fetchone()
        return dict(row) if row else None

    def update_fields(self, cid: str, **fields):
        if not fields:
            return
        sets = ",".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE records SET {sets} WHERE cid=?",
                          tuple(fields.values()) + (cid,))
        self.conn.commit()

    def update_fts(self, cid: str, text: str, scene_text: str = ""):
        """文本被改写后同步影子表，否则检索仍命中旧文本。"""
        self.conn.execute("DELETE FROM records_fts WHERE cid=?", (cid,))
        self.conn.execute(
            "INSERT INTO records_fts (cid, text, scene_text) VALUES (?,?,?)",
            (cid, text, scene_text or ""))
        self.conn.commit()

    def get_dirty(self) -> list:
        rows = self.conn.execute("SELECT * FROM dirty ORDER BY marked_at").fetchall()
        return [dict(r) for r in rows]

    def clear_dirty(self, cids: list):
        for cid in cids:
            self.conn.execute("DELETE FROM dirty WHERE cid=?", (cid,))
        self.conn.commit()

    def get_all_layers(self, scope: str,
                       layers: tuple = ("working", "active", "archived")) -> list:
        placeholders = ",".join(["?"] * len(layers))
        rows = self.conn.execute(
            f"SELECT * FROM records WHERE scope=? AND superseded=0 "
            f"AND layer IN ({placeholders})",
            (scope,) + tuple(layers)).fetchall()
        return [dict(r) for r in rows]

    def get_recent(self, scope: str, limit=10) -> list:
        rows = self.conn.execute(
            "SELECT * FROM records WHERE scope=? ORDER BY created_at DESC LIMIT ?",
            (scope, limit)).fetchall()
        return [dict(r) for r in rows]

    def list_scopes(self) -> list:
        rows = self.conn.execute(
            "SELECT DISTINCT scope FROM records WHERE superseded=0").fetchall()
        return [r["scope"] for r in rows]

    def indexable_docs(self, scope: str) -> list:
        """给 BM25 索引的文档：有效层、非被替代。"""
        rows = self.conn.execute(
            "SELECT cid, text FROM records WHERE scope=? AND superseded=0 "
            "AND layer IN ('working','active','archived')", (scope,)).fetchall()
        return [(r["cid"], r["text"]) for r in rows]

    def context_rows(self, scope: str, sid=None, limit: int = 12) -> list:
        """连续记忆：某会话（或整个 scope）最近的有效记录。"""
        if sid:
            rows = self.conn.execute(
                "SELECT * FROM records WHERE scope=? AND sid=? AND superseded=0 "
                "AND layer IN ('working','active','archived') "
                "ORDER BY created_at DESC, cid DESC LIMIT ?",
                (scope, sid, limit)).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM records WHERE scope=? AND superseded=0 "
                "AND layer IN ('working','active','archived') "
                "ORDER BY created_at DESC, cid DESC LIMIT ?",
                (scope, limit)).fetchall()
        return [dict(r) for r in rows]

    def get_neighbors(self, cid: str, scope: str, sid: str, msg_ts: int) -> list:
        """同会话内按时间紧邻的前后各 1 条（共 2 条，硬上限）。
        只取对话原文该带；纪要命中不调用。返回按时间正序的 dict 列表。"""
        before = self.conn.execute(
            "SELECT cid,text,msg_ts FROM records WHERE scope=? AND sid=? "
            "AND superseded=0 AND msg_ts<? ORDER BY msg_ts DESC LIMIT 1",
            (scope, sid, msg_ts)).fetchall()
        after = self.conn.execute(
            "SELECT cid,text,msg_ts FROM records WHERE scope=? AND sid=? "
            "AND superseded=0 AND msg_ts>? ORDER BY msg_ts ASC LIMIT 1",
            (scope, sid, msg_ts)).fetchall()
        out = []
        for r in list(reversed(before)) + list(after):
            d = dict(r)
            d["side"] = "before" if d["msg_ts"] < msg_ts else "after"
            out.append(d)
        return out

    def count(self, where: str = "", params: tuple = ()) -> int:
        sql = "SELECT COUNT(*) AS n FROM records"
        if where:
            sql += f" WHERE {where}"
        row = self.conn.execute(sql, params).fetchone()
        return int(row["n"])

    def find_exact_text(self, text: str, scope: str):
        row = self.conn.execute(
            "SELECT * FROM records WHERE text=? AND scope=? AND superseded=0 "
            "ORDER BY created_at ASC LIMIT 1", (text, scope)).fetchone()
        return dict(row) if row else None

    def find_near_simhash(self, simhash: int, scope: str, threshold: int):
        """取汉明距离最近的一条。"""
        rows = self.conn.execute(
            "SELECT * FROM records WHERE scope=? AND superseded=0 AND simhash IS NOT NULL "
            "AND layer IN ('working','active')", (scope,)).fetchall()
        best, best_d = None, threshold + 1
        for r in rows:
            d = _hamming(simhash, r["simhash"])
            if d < best_d:
                best, best_d = dict(r), d
        return best

    # ═══ event ═══

    def insert_event(self, eid: str, event_key: str, cids: list,
                     event_type: str = "normal"):
        ts = int(time.time())
        self.conn.execute("""
            INSERT OR REPLACE INTO events
            (eid, event_key, cids, event_type, created_at, closed_at)
            VALUES (?,?,?,?,?,?)
        """, (eid, event_key, json.dumps(cids), event_type, ts, ts))
        for cid in cids:
            self.conn.execute(
                "INSERT OR IGNORE INTO cid_index (cid, eid) VALUES (?,?)", (cid, eid))
        self.conn.commit()

    def get_event_by_key(self, event_key: str):
        row = self.conn.execute(
            "SELECT * FROM events WHERE event_key=? ORDER BY created_at DESC LIMIT 1",
            (event_key,)).fetchone()
        return dict(row) if row else None

    def get_cids_in_eid(self, eid: str) -> list:
        rows = self.conn.execute(
            "SELECT cid FROM cid_index WHERE eid=?", (eid,)).fetchall()
        return [r["cid"] for r in rows]

    def get_eid_of_cid(self, cid: str):
        row = self.conn.execute(
            "SELECT eid FROM cid_index WHERE cid=? LIMIT 1", (cid,)).fetchone()
        return row["eid"] if row else None

    def close(self):
        self.conn.close()


def _hamming(a: int, b: int) -> int:
    x = (a ^ b) & 0xFFFFFFFFFFFFFFFF
    return bin(x).count("1")
