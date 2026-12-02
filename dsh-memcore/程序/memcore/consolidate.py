"""巩固管线 · 精简版（保留遗忘机制）

保留：dirty 增量 → 事件聚类 → sal 半衰期衰减 + working/active/archived 分层
      → 触碰回迁 → 清 dirty。
删除：卦象链、叙事、河图中心、用户画像。
遗忘 = 降权 + 挪层，记录永不删除，三层都参与检索。
"""
import time
import math

from .config import MemcoreConfig


class MemcoreConsolidator:
    def __init__(self, db, cache, config: MemcoreConfig):
        self.db = db
        self.cache = cache
        self.config = config
        self.last_run_ts = 0

    def should_run(self) -> bool:
        return (time.time() - self.last_run_ts) >= self.config.consolidate_interval_sec

    def run(self, scope: str, force: bool = False) -> dict:
        if not force and not self.should_run():
            return {"skipped": True}
        self.last_run_ts = time.time()

        # Step1 dirty 集合
        dirty = self.db.get_dirty()
        dirty_cids = [
            d["cid"] for d in dirty
            if (lambda r: r and (r.get("layer") or "") in ("working", "active", "archived"))(
                self.db.get_by_cid(d["cid"]) if d.get("cid") else None)
        ]

        # Step2 事件聚类
        clusters = self._cluster(dirty_cids)

        # Step3 sal 衰减 + 分层迁移（记忆模糊化，但不删除）
        moved = self._sal_decay_layer(scope)

        # Step4 清 dirty
        self.db.clear_dirty([d["cid"] for d in dirty if d.get("cid")])

        return {
            "step1_dirty": len(dirty_cids),
            "step2_events": len(clusters),
            "step3_layers": moved,
            "step4_cleared": len(dirty),
        }

    def _cluster(self, cids: list) -> dict:
        clusters = {}
        for cid in cids:
            rec = self.db.get_by_cid(cid)
            if not rec:
                continue
            key = rec.get("event_key") or f"{rec['sid']}:{rec['created_at']}"
            clusters.setdefault(key, []).append(rec)

        for key, recs in clusters.items():
            recs.sort(key=lambda r: r["created_at"])
            eid = f"ev_{key}_{recs[0]['created_at']}"
            self.db.insert_event(eid=eid, event_key=key,
                                 cids=[r["cid"] for r in recs])
        return clusters

    def _sal_decay_layer(self, scope: str) -> dict:
        """原版遗忘机制：sal 按半衰期衰减 + 三层迁移 + 触碰回迁。

        - working → active：sal≥0.5 / 被碰过 / 年龄≥0.5天
        - active → archived：sal<archive_threshold（仍留在库、仍参与检索）
        - archived → active：最近 restore_window_days 天内被触碰过
        记录永不删除；archived 只是权重低、排序靠后。
        """
        now = int(time.time())
        rows = self.db.get_all_layers(scope)
        moved = {"promote": 0, "archive": 0, "restore": 0}
        half_life = self.config.forget_days / 2.0

        for r in rows:
            age_days = max(0.0, (now - (r.get("created_at") or now)) / 86400.0)
            sal = float(r.get("sal_base") or 0.3) * math.pow(0.5, age_days / half_life)
            sal += 0.05 * min(int(r.get("touch_count") or 0), 5)
            sal = round(min(sal, 1.0), 4)

            layer = r.get("layer") or "working"
            if layer == "working" and (sal >= 0.5
                                       or (r.get("touch_count") or 0) >= 1
                                       or age_days >= 0.5):
                layer = "active"
                moved["promote"] += 1
            elif layer == "active" and sal < self.config.archive_threshold:
                layer = "archived"
                moved["archive"] += 1
            elif layer == "archived" and (
                    now - (r.get("last_touch") or 0)
                    < self.config.restore_window_days * 86400):
                layer = "active"
                moved["restore"] += 1

            self.db.update_fields(r["cid"], layer=layer, sal_base=sal)
            if layer == "working":
                self.cache.add(dict(r, layer="working"))
            else:
                self.cache.remove(r["cid"])
        return moved
