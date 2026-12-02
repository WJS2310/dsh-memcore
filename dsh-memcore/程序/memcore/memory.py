"""写入管线 · 精简版

保留：W1 切句 → W3.5 事件归属 → W4 去重强化 → W6 权重 → W7 事务落盘 → W8 写穿缓存。
删除：隐私扫描、卦象标注、加密、干支共振、私密封存/解封。

注意：本模块用 `time.time()` 与 `datetime.now()`，
pipeline.py 通过 `mm.time = clock` / `mm.datetime = clock` 注入记忆真实发生时间。
"""
import time
import uuid
import zlib
from datetime import datetime
from typing import Optional

from .config import MemcoreConfig
from .similar import similarity


class MemcoreWriter:
    def __init__(self, db, cache, config: MemcoreConfig):
        self.db = db
        self.cache = cache
        self.config = config

    # ═══ 主入口 ═══
    def write(self, text: str, scope: str, sid: str,
              skip_dedup: bool = False) -> str:
        """完整写入管线，返回首段 cid。同一次写入的多段共享 event_key。"""
        text = (text or "").strip()
        if not text:
            raise ValueError("text 不能为空")

        segments = self._w1_segment(text)
        first_cid = None
        shared_event = None
        for i, seg in enumerate(segments):
            cid = self._write_one(
                seg, scope, sid,
                skip_dedup=skip_dedup or i > 0,
                event_key=shared_event,
            )
            if first_cid is None:
                first_cid = cid
            if shared_event is None:
                rec = self.db.get_by_cid(cid)
                shared_event = rec["event_key"] if rec else None
        return first_cid

    # ═══ 单段写入 ═══
    def _write_one(self, text: str, scope: str, sid: str,
                   skip_dedup: bool, event_key: Optional[str]) -> str:
        now_ts = int(time.time())

        # W3.5 event_key：同会话 3 分钟复用 / 跨会话按 bigram 相似度接回旧事件
        if event_key is None:
            event_key = self._event_key(scope, sid, text, now_ts)

        # W4 去重：精确文本永远查；simhash 近似只对长文本做。
        # 短文本（<simhash_min_len）bigram 少、指纹极易撞——实测一句 67 字的
        # 正文被一条完全无关的短句（距离 3）吞掉。所以短文本只做精确去重。
        sim = self._simhash(text)
        if not skip_dedup:
            exact = self.db.find_exact_text(text, scope)
            if exact:
                return self._reinforce(exact["cid"], now_ts)
            min_len = getattr(self.config, "simhash_min_len", 100)
            if len(text) >= min_len:
                near = self.db.find_near_simhash(sim, scope,
                                                 self.config.simhash_hamming_threshold)
                if near:
                    return self._reinforce(near["cid"], now_ts)

        # W6 权重
        sal = round(min(0.9, 0.3 + (0.05 if len(text) > 40 else 0)), 3)

        # W7 落盘（单事务）
        cid = str(uuid.uuid4())[:12]
        record = {
            "cid": cid,
            "scope": scope,
            "sid": sid,
            "text": text,
            "scene_text": text[:self.config.max_text_len],
            "media_type": "text",
            "feature_json": None,
            "simhash": sim,
            "sal_base": sal,
            "event_key": event_key,
            "layer": "working",
            "superseded": 0,
            "created_at": now_ts,
            "last_touch": now_ts,
            "msg_ts": now_ts,
        }
        self.db.insert_record(record)

        # W8 写穿 Working Cache
        self.cache.add(record)
        return cid

    # ── W1 切句 ──
    def _w1_segment(self, text: str) -> list:
        if len(text) <= self.config.max_text_len:
            return [text]
        parts, buf = [], ""
        for ch in text:
            buf += ch
            if ch in "。！？!?；;\n" and len(buf) >= self.config.max_text_len * 0.4:
                parts.append(buf.strip())
                buf = ""
            elif len(buf) >= self.config.max_text_len:
                parts.append(buf.strip())
                buf = ""
        if buf.strip():
            parts.append(buf.strip())
        return [p for p in parts if p] or [text[:self.config.max_text_len]]

    # ── event_key ──
    def _event_key(self, scope: str, sid: str, text: str, now_ts: int) -> str:
        recent = self.db.conn.execute(
            "SELECT event_key, created_at FROM records "
            "WHERE scope=? AND sid=? AND superseded=0 "
            "ORDER BY created_at DESC LIMIT 1", (scope, sid)).fetchone()
        if recent and now_ts - recent["created_at"] < self.config.event_window_sec:
            return recent["event_key"]

        for rec in self.db.get_recent(scope, limit=20):
            if similarity(text, rec["text"]) >= self.config.event_anchor_sim:
                return rec["event_key"]
        return f"ev_{uuid.uuid4().hex[:10]}"

    # ── 强化 ──
    def _reinforce(self, cid: str, now_ts: int) -> str:
        rec = self.db.get_by_cid(cid)
        if rec:
            new_sal = min(1.0, float(rec["sal_base"]) + self.config.sal_reinforce)
            self.db.update_fields(
                cid, sal_base=round(new_sal, 3), last_touch=now_ts,
                touch_count=int(rec.get("touch_count") or 0) + 1)
            self.cache.touch(cid)
        return cid

    # ── simhash（64bit，bigram 词项）──
    def _simhash(self, text: str) -> int:
        norm = "".join(ch for ch in text if not ch.isspace()).lower()
        grams = [norm[i:i + 2] for i in range(max(len(norm) - 1, 0))] or [norm]
        v = [0] * 64
        for g in grams:
            h = zlib.crc32(g.encode("utf-8")) & 0xFFFFFFFF
            for i in range(64):
                v[i] += 1 if (h >> i) & 1 else -1
        out = 0
        for i in range(64):
            if v[i] > 0:
                out |= 1 << i
        if out >= 1 << 63:
            out -= 1 << 64
        return out
