"""切段重组：把写入时被 W1 切开的长纪要，在检索时拼回完整原文。

背景：一条 800 字纪要写入时被切成 4~5 段，共享 event_key 和 created_at。
检索只有首段分数高，答案散落在后续段里。本模块按"同 event + 同时间戳 +
rowid 连续 + 续段无新标题"把它们拼回一段完整文本。

不改写入核心、不加字段，只读现有 records 表。
"""
import re

# 纪要标题：冒号前是短主题词，不含方括号/标点（区别于 "[本地对话]我：" 这类说话人标记）
_DIARY_TITLE = re.compile(r'^[^\[\]（）()：:。！？\n]{1,20}[：:]')


def is_new_note(text: str) -> bool:
    """这段是否是一条新纪要的开头（而非上一段的续段）。

    两个条件缺一不可：
    1. 以纪要标题开头（排除 [本地对话]/[QQ对话] 说话人前缀）
    2. 段长 ≥ 150 字——W1 按 200 字切段，末段常很短；
       续段正文里如果出现「暗号：」这类冒号结构，光靠标题会误判成新纪要。
    """
    return bool(_DIARY_TITLE.match(text or '')) and len(text or '') >= 150


def gather_fragments(db, cid: str) -> list:
    """返回与 cid 属于同一条纪要的所有段（按 rowid 顺序）。
    判定：同 event_key、同 created_at、rowid 连续、从命中段向前向后扩展，
    遇到"新纪要标题"就停（那说明到了另一条纪要）。
    """
    rec = db.get_by_cid(cid)
    if not rec:
        return []
    eid = rec.get('event_key')
    ts = rec.get('created_at')
    if not eid or ts is None:
        return [rec]

    # 取同 event + 同时间戳的全部段，按写入顺序
    rows = db.conn.execute(
        "SELECT rowid,* FROM records WHERE event_key=? AND created_at=? ORDER BY rowid",
        (eid, ts)).fetchall()
    rows = [dict(r) for r in rows]
    target_rowid = next((r['rowid'] for r in rows if r['cid'] == cid), None)
    if target_rowid is None:
        return [rec]

    # 以命中段为起点，向前/向后扩展，遇到新纪要标题就停
    idx = next(i for i, r in enumerate(rows) if r['rowid'] == target_rowid)
    lo, hi = idx, idx
    while lo > 0 and not is_new_note(rows[lo - 1]['text']):
        lo -= 1
    while hi < len(rows) - 1 and not is_new_note(rows[hi + 1]['text']):
        hi += 1
    return rows[lo:hi + 1]


def join_fragments(frags: list) -> str:
    """把切段拼回完整文本。段尾段头是句子被切断处，直接拼接即可。"""
    return ''.join(f.get('text') or '' for f in frags)


def build_group_map(db, records: list) -> dict:
    """批量版：一次遍历给 records 里每条 cid 建好拼接文本。
    flashback 这类要扫全库的场景用，避免逐条查库（13000 次 SQL）。
    返回 {cid: (full_text, frag_count)}，单段的记 (text, 1)。
    """
    # 按 (event_key, created_at) 分桶，一次 SQL 取回所有候选段
    buckets = {}
    for rec in records:
        key = (rec.get('event_key'), rec.get('created_at'))
        if key[0] is None or key[1] is None:
            continue
        buckets.setdefault(key, []).append(rec)

    result = {}
    for (eid, ts) in buckets:
        rows = db.conn.execute(
            "SELECT cid,text FROM records WHERE event_key=? AND created_at=? ORDER BY rowid",
            (eid, ts)).fetchall()
        rows = [dict(r) for r in rows]
        # 该桶里只有一段都不用拼；多段才按"新标题"边界分组
        if len(rows) <= 1:
            for rec in buckets[(eid, ts)]:
                result[rec['cid']] = (rec.get('text') or '', 1)
            continue
        # 逐个起点扩展，结果按 cid 缓存
        order = [r['cid'] for r in rows]
        pos = {c: i for i, c in enumerate(order)}
        for rec in buckets[(eid, ts)]:
            idx = pos.get(rec['cid'])
            if idx is None:
                result[rec['cid']] = (rec.get('text') or '', 1)
                continue
            lo = idx
            while lo > 0 and not is_new_note(rows[lo - 1]['text']):
                lo -= 1
            hi = idx
            while hi < len(rows) - 1 and not is_new_note(rows[hi + 1]['text']):
                hi += 1
            frags = rows[lo:hi + 1]
            result[rec['cid']] = (join_fragments(frags), len(frags))
    for rec in records:
        if rec['cid'] not in result:
            result[rec['cid']] = (rec.get('text') or '', 1)
    return result
