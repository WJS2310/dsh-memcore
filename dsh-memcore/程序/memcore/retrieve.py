"""检索管线 · 精简版

四路召回：BM25 / Working Cache / 同事件扩展 / bigram 相似。
RRF 按名次融合 → 过滤 → 主结果+联想分流 → 带命中理由输出。
保留 flashback 的 content_hit 闸门与 abstain（不硬凑），以及 context() 连续记忆。
删除：卦象关联、河图邻近、干支共振三路，以及所有私密/解密判断。

匹配可信度：看查询词里有没有命中"稀缺锚点"（出现 ≤anchor_max_df 条的 bigram）。
稀缺词是这件事的身份证（如"汪曾/菌子"全库仅 22/11 条含），命中 ≥min_anchors 个
即判 confirmed——不数比例，所以问句里的外壳词（记不记得/上次/我们聊过）再多也不稀释它。
命中不足标 partial（零散相关）。全部未确认时整体警告，绝不把零散相关当答案。
coverage 仍计算保留作参考展示，但不再作确认判据。
"""
from typing import Optional

from .config import MemcoreConfig
from .similar import BM25Index, similarity, bigrams
from .grouping import gather_fragments, join_fragments, build_group_map


class MemcoreRetriever:
    def __init__(self, db, cache, config: MemcoreConfig):
        self.db = db
        self.cache = cache
        self.config = config
        self.bm25 = BM25Index(title_boost=config.title_boost)
        self._index_fp = None

    # ═══ 索引 ═══
    def _ensure_index(self, scope: str):
        docs = self.db.indexable_docs(scope)
        fp = (len(docs), sum(len(t) for _, t in docs))
        if fp != self._index_fp:
            self.bm25.refresh(docs, fingerprint=fp)
            self._index_fp = fp

    # ═══ 主入口 ═══
    def retrieve(self, query: str, scope: str, top_k: Optional[int] = None,
                 include_associative: bool = False):
        """返回 list（主结果）或 {"primary","associative","flashback"}。
        主结果为空时退回结构候选，不颗粒无收。"""
        top_k = top_k or self.config.top_k
        self._ensure_index(scope)

        # R1 解析
        tokens = [t for t in self._tokenize(query) if len(t) >= 2][:12]

        # R2 四路召回
        bm = self._r2_bm25(query, scope, tokens)
        working = self._r2_working(scope, tokens)
        paths = {
            "fts_bm25": bm,
            "working": working,
            "event": self._r2_event(bm + working),
            "similar": self._r2_similar(query, scope),
        }

        # R3 RRF 按名次融合
        fused = self._rrf(paths)

        # R4 过滤
        fused = self._filter(fused, scope)

        # R5 分流：有文本锚点的进主结果；纯结构路（≥2 路）进联想
        text_anchors = ("fts_bm25", "working")
        anchored = [it for it in fused if any(p in it["paths"] for p in text_anchors)]
        structural = [it for it in fused
                      if not any(p in it["paths"] for p in text_anchors)
                      and len(it["paths"]) >= 2]
        if anchored:
            primary_raw, assoc_raw = anchored, structural
        else:
            primary_raw, assoc_raw = structural, []

        primary = self._assemble(primary_raw[:top_k], query)
        assoc = self._assemble(assoc_raw[:3], query)

        # 没有任何一条达到覆盖阈值 → 明确警告，不能让零散相关被当成答案
        confirmed = [h for h in primary if h["match"] == "confirmed"]
        warning = ""
        if primary and not confirmed:
            warning = ("未找到完整记忆；以下仅为零散词句相关，"
                       "不构成对本次提问的回答，请勿据此作答。")

        if include_associative:
            return {
                "primary": primary,
                "associative": assoc,
                "flashback": self.flashback(query, scope, limit=5),
                "warning": warning,
                "confirmed": len(confirmed),
            }
        # 兼容旧调用（返回 list）：用带 warning 属性的列表子类，可直接当 list 用
        class HitList(list):
            pass
        out = HitList(primary)
        out.warning = warning
        out.confirmed = len(confirmed)
        return out

    # ═══ R1 分词 ═══
    @staticmethod
    def _tokenize(text: str) -> list:
        parts = __import__("re").split(r'[，。！？、；：、“”‘’（）\s,\.!?;:]+', text)
        out = []
        for part in parts:
            part = part.strip()
            if not part:
                continue
            out.append(part)
            for i in range(len(part) - 1):
                out.append(part[i:i + 2])
        return out

    # ═══ R2-1 BM25 ═══
    def _r2_bm25(self, query: str, scope: str, tokens: list) -> list:
        ranked = self.bm25.search(query, limit=50)
        if not ranked:
            hits = self.db.fts_search(query, scope, limit=50)
            if len(hits) < 3:
                seen = {h["cid"] for h in hits}
                for tok in tokens[:4]:
                    for h in self.db.fts_search(tok, scope, limit=20):
                        if h["cid"] not in seen:
                            hits.append(h)
                            seen.add(h["cid"])
            ranked = [(h["cid"], round(float(h.get("sal_base") or 0.3)
                                       + min(sum(1 for t in tokens if t and t in h["text"]), 5) * 0.1, 3))
                      for h in hits[:50]]
            ranked.sort(key=lambda x: -x[1])
        return ranked

    # ═══ R2-2 Working Cache ═══
    def _r2_working(self, scope: str, tokens: list) -> list:
        out = []
        for rec in self.cache.query(scope):
            text = rec.get("text") or ""
            overlap = sum(1 for t in tokens if t and t in text)
            if overlap == 0:
                continue
            out.append((rec["cid"], round(overlap / max(len(tokens), 1) + 0.2, 3)))
        out.sort(key=lambda x: -x[1])
        return out[:50]

    # ═══ R2-3 同事件扩展 ═══
    def _r2_event(self, seeds: list) -> list:
        out, seen = [], set()
        for cid, s in seeds[:6]:
            eid = self.db.get_eid_of_cid(cid)
            if not eid:
                continue
            for other in self.db.get_cids_in_eid(eid):
                if other != cid and other not in seen:
                    out.append((other, round(s * 0.6, 3)))
                    seen.add(other)
        out.sort(key=lambda x: -x[1])
        return out

    # ═══ R2-4 bigram 相似度 ═══
    def _r2_similar(self, query: str, scope: str) -> list:
        out = []
        for cid, text in self.db.indexable_docs(scope):
            s = similarity(query, text)
            if s >= 0.35:
                out.append((cid, s))
        out.sort(key=lambda x: -x[1])
        return out[:40]

    # ═══ R3 RRF ═══
    def _rrf(self, paths: dict) -> list:
        k = self.config.rrf_k
        acc = {}
        for name, ranked in paths.items():
            w = self.config.path_weights.get(name, 0.1)
            for rank, (cid, base) in enumerate(ranked):
                item = acc.setdefault(cid, {"cid": cid, "score": 0.0, "paths": {}})
                item["score"] += w / (k + rank + 1)
                item["paths"][name] = round(item["paths"].get(name, 0.0) + base, 3)
        fused = list(acc.values())
        fused.sort(key=lambda x: -x["score"])
        return fused

    # ═══ R4 过滤 ═══
    def _filter(self, fused: list, scope: str) -> list:
        out = []
        for item in fused:
            rec = self.db.get_by_cid(item["cid"])
            if not rec or rec.get("superseded") or rec.get("scope") != scope:
                continue
            if (rec.get("layer") or "working") not in ("working", "active", "archived"):
                continue
            item["rec"] = rec
            out.append(item)
        return out

    # ═══ 匹配可信度 ═══
    # 语气词/结构助词：不承载事件信息，含这些字的 bigram 不算入覆盖率分母
    # （否则"当时说了啥"这种口语尾巴会稀释真查询的覆盖率）
    _PARTICLES = set("吗呢吧啊呀哦嗯嘛哈呗喽的了着过")

    @classmethod
    def coverage(cls, query: str, text: str) -> float:
        """参考值：实词 bigram 落在候选文本的比例。只作展示，不作确认判据。
        分母只算实词：含语气词/助词的 bigram 剔除。"""
        qs = [t for t in set(bigrams(query))
              if len(t) >= 2 and not any(c in cls._PARTICLES for c in t)]
        if not qs:
            return 0.0
        tb = set(bigrams(text))
        return round(sum(1 for t in qs if t in tb) / len(qs), 3)

    def anchors(self, query: str, text: str) -> list[tuple[str, int]]:
        """稀缺锚点：查询实词 bigram 里，全库出现 ≤anchor_max_df 条的词，
        且确实落在这条候选文本里。返回 [(词, df), ...]，按 df 升序（越稀有越前）。
        这些词是事件的身份证——问句外壳怎么变都不影响，只看内核稀缺词在不在。"""
        max_df = getattr(self.config, "anchor_max_df", 30)
        qs = [t for t in set(bigrams(query))
              if len(t) >= 2 and not any(c in self._PARTICLES for c in t)]
        tb = set(bigrams(text))
        df = self.bm25.df
        hits = [(t, df.get(t, 0)) for t in qs
                if t in tb and df.get(t, 0) <= max_df]
        return sorted(hits, key=lambda x: x[1])

    # 对话原文才带邻居：纪要本身已把一件事写全，前后是别的纪要，带了反而稀释
    @staticmethod
    def _is_dialogue(rec: dict) -> bool:
        text = rec.get("text") or ""
        sid = rec.get("sid") or ""
        return text.startswith(("[本地对话]", "[QQ对话]")) or sid.startswith("auto-")

    def confirm_reason(self, anchors: list, cov: float, matched: bool) -> str:
        """给模型看的确认理由：凭什么确认 / 为什么只是零散相关。"""
        if matched:
            if anchors:
                top = anchors[:3]
                words = "、".join("『%s』" % t for t, _ in top)
                dfs = "/".join(str(d) for _, d in top)
                return "确认：命中稀缺词 %s（全库仅 %s 条含）" % (words, dfs)
            return "确认：问句词 %d%% 落在记忆里，只是这些词本身被聊得多" % round(cov * 100)
        return "未确认：只碰上常见词，没有足够的稀缺锚点"

    # ═══ R6 组装 ═══
    def _assemble(self, fused: list, query: str) -> list:
        results = []
        min_anchors = getattr(self.config, "min_anchors", 2)
        strong_cov = getattr(self.config, "strong_coverage", 0.60)
        for item in fused:
            rec = item["rec"]
            text = rec.get("text") or ""
            # 长纪要写入时被切成多段，命中首段时把同条纪要的后续段拼回来，
            # 否则模型只看到问题、看不到答案。coverage 用完整文本算，
            # 因为答案词往往落在后续段里。
            frags = gather_fragments(self.db, rec["cid"])
            full_text = join_fragments(frags) if len(frags) > 1 else text
            cov = self.coverage(query, full_text)
            anchors = self.anchors(query, full_text)
            # 双通道确认：稀缺锚点够（内核词在），或覆盖率高（词被聊多但真命中）
            confirmed = len(anchors) >= min_anchors or cov >= strong_cov
            hit = {
                "cid": rec["cid"],
                "text": text,
                "score": round(item["score"], 5),
                "paths": item["paths"],
                "layer": rec.get("layer"),
                "created_at": rec.get("created_at"),
                "coverage": cov,
                "anchors": [t for t, _ in anchors],
                "match": "confirmed" if confirmed else "partial",
                "explain": self.explain(item) + " ｜ " + self.confirm_reason(anchors, cov, confirmed),
            }
            if len(frags) > 1:
                hit["full_text"] = full_text
                hit["frag_count"] = len(frags)
            # 对话原文：固定带前后各 1 条邻居（共 2 条），一次看全问答现场。
            # 纪要不带——它已把一件事写全，前后是别的纪要，带了是噪音。
            if self._is_dialogue(rec):
                nb = self.db.get_neighbors(rec["cid"], rec["scope"],
                                           rec["sid"], rec["msg_ts"] or 0)
                if nb:
                    hit["neighbors"] = nb
            results.append(hit)
        return results

    @staticmethod
    def explain(item: dict) -> str:
        names = sorted(item["paths"].items(), key=lambda kv: -kv[1])[:3]
        zh = {
            "fts_bm25": "文本命中", "working": "工作缓存",
            "event": "同事件链", "similar": "语义相似",
        }
        return " · ".join(f"{zh.get(n, n)}({v})" for n, v in names)

    # ═══ 记忆闪回：闸门 + abstain ═══
    FLASH_WEIGHTS = {"similar": 1.0, "event": 0.9}
    FLASH_ZH = {"similar": "语义相近", "event": "同一事件"}

    def flashback(self, query: str, scope: str, limit: int = 5) -> list:
        """每条候选按多路实分统一排序，带「为什么想起它」。
        content_hit 闸门：必须至少有语义相似或同事件之一，否则不闪回。"""
        self._ensure_index(scope)
        seeds = {c for c, _ in self.bm25.search(query, limit=3)}
        seed_events = set()
        for cid in seeds:
            eid = self.db.get_eid_of_cid(cid)
            if eid:
                seed_events.add(eid)

        cands = {}
        min_anchors = getattr(self.config, "min_anchors", 2)
        strong_cov = getattr(self.config, "strong_coverage", 0.60)
        all_layers = self.db.get_all_layers(scope)
        # 一次建好所有段的拼接映射（批量 SQL），避免逐条查库
        group_map = build_group_map(self.db, all_layers)
        for rec in all_layers:
            cid = rec["cid"]
            text = rec.get("text") or ""
            # 同主检索：长纪要先用拼接后的完整文本判断，
            # 否则答案在后半段时会被首段的低覆盖率误挡
            full_text, frag_count = group_map.get(cid, (text, 1))
            # 双通道闸门：与主检索同判据。闪回是"凭空浮现"，内核稀缺词
            # 或高覆盖率都没有就绝不硬凑——零散相关最容易被误当成答案。
            if len(self.anchors(query, full_text)) < min_anchors \
                    and self.coverage(query, full_text) < strong_cov:
                continue
            parts = {}
            sv = similarity(query, full_text)
            if sv >= 0.3:
                parts["similar"] = sv
            if self.db.get_eid_of_cid(cid) in seed_events:
                parts["event"] = 0.85
            # 内容闸门：两路都没有就不闪回
            if not parts:
                continue
            score = sum(self.FLASH_WEIGHTS[k] * v for k, v in parts.items())
            score *= 0.7 + 0.3 * float(rec.get("sal_base") or 0.3)
            cands[cid] = {"rec": rec, "score": round(score, 4),
                          "parts": parts, "full_text": full_text,
                          "frag_count": frag_count}

        out = []
        for cid, item in sorted(cands.items(), key=lambda kv: -kv[1]["score"])[:limit]:
            rec = item["rec"]
            reasons = sorted(item["parts"].items(), key=lambda kv: -kv[1])[:2]
            hit = {
                "cid": cid,
                "text": rec.get("text") or "",
                "flash_score": item["score"],
                "reason": " · ".join(f"{self.FLASH_ZH[k]} {v}" for k, v in reasons),
                "created_at": rec.get("created_at"),
            }
            if item["frag_count"] > 1:
                hit["full_text"] = item["full_text"]
                hit["frag_count"] = item["frag_count"]
            if self._is_dialogue(rec):
                nb = self.db.get_neighbors(rec["cid"], rec["scope"],
                                           rec["sid"], rec["msg_ts"] or 0)
                if nb:
                    hit["neighbors"] = nb
            out.append(hit)
        return out

    # ═══ 连续记忆 ═══
    def context(self, scope: str, sid: str = None, limit: int = 12) -> dict:
        """每轮对话直接拼 prompt 的连续上下文。rows 按时间正序（最旧→最新）。"""
        rows = self.db.context_rows(scope, sid, limit)
        out_rows, event_keys = [], []
        for rec in reversed(rows):
            out_rows.append({
                "cid": rec["cid"],
                "text": rec.get("text") or "",
                "sid": rec.get("sid"),
                "event_key": rec.get("event_key"),
                "created_at": rec.get("created_at"),
            })
            if rec["event_key"] not in event_keys:
                event_keys.append(rec["event_key"])
        events = []
        for key in event_keys:
            ev = self.db.get_event_by_key(key)
            if ev:
                events.append({
                    "event_key": key,
                    "cids": ev.get("cids", "").split(",") if ev.get("cids") else [],
                })
            else:
                events.append({"event_key": key, "cids": []})
        return {"scope": scope, "sid": sid, "rows": out_rows, "events": events}
