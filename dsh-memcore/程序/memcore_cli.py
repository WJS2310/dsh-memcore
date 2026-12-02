#!/usr/bin/env python3
"""memcore 检索 CLI —— 给 DSH 插件壳调用的唯一入口。

用法：
  python memcore_cli.py search "关键词1 关键词2"
  python memcore_cli.py get <cid> [编号]

输出：单行 JSON（ensure_ascii=True，纯 ASCII，绕开 Windows 编码坑）
  search -> {ok, display, map:{编号:cid}, count, confirmed}
  get    -> {ok, display}
  错误   -> {ok:false, error}

职责：Python 只做检索 + 渲染成给模型看的精简文本；JS 壳只透传 display、
保存 map。厚代码全在这里，插件壳保持最薄。
"""
import sys
import os
import json
import re

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, 'data', 'memcore.db')
sys.path.insert(0, HERE)

from memcore.config import MemcoreConfig
from memcore.db import MemcoreDB
from memcore.cache import WorkingCache
from memcore.retrieve import MemcoreRetriever
from memcore.grouping import gather_fragments, join_fragments

TOP_K = 5
SUMMARY_LEN = 60


def _speaker(text: str) -> str:
    """[本地对话]我：xxx -> 我：xxx；[QQ对话]用户：xxx -> QQ用户：xxx"""
    t = text or ''
    m = re.match(r'^\[(本地对话|QQ对话)\]([^\n]{1,6})[：:]', t)
    if m:
        prefix = '' if m.group(1) == '本地对话' else 'QQ'
        return prefix + m.group(2) + '：' + t[m.end():]
    return t


def _summary(text: str, limit: int = SUMMARY_LEN) -> str:
    flat = ' '.join((text or '').split())
    return flat[:limit] + ('…' if len(flat) > limit else '')


def _open():
    cfg = MemcoreConfig(db_path=DB_PATH)
    db = MemcoreDB(cfg)
    cache = WorkingCache()
    cache.rebuild(db)
    return db, MemcoreRetriever(db, cache, cfg)


def do_search(keywords: str) -> dict:
    db, rt = _open()
    r = rt.retrieve(keywords, 'user', top_k=TOP_K, include_associative=True)
    items = r['primary']
    confirmed = sum(1 for h in items if h['match'] == 'confirmed')
    lines = ['检索 %s | 确认%d 零散%d' % (keywords, confirmed, len(items) - confirmed)]
    mapping = {}
    for i, h in enumerate(items, 1):
        mapping[str(i)] = h['cid']
        tag = '确认' if h['match'] == 'confirmed' else '零散'
        body = _speaker(h.get('full_text') or h['text'])
        line = '%d %s %s' % (i, tag, _summary(body))
        if h['match'] == 'confirmed' and h.get('anchors'):
            line += ' 锚点 ' + '/'.join(h['anchors'][:3])
        lines.append(line)
    lines.append('取回编号 memcore_get()')
    db.close()
    return {'ok': True, 'display': '\n'.join(lines), 'map': mapping,
            'count': len(items), 'confirmed': confirmed}


def do_get(cid: str, index: str = '') -> dict:
    db, _ = _open()
    rec = db.get_by_cid(cid)
    if not rec:
        db.close()
        return {'ok': False, 'error': '编号已失效，请重新检索'}
    frags = gather_fragments(db, rec['cid'])
    full = join_fragments(frags) if len(frags) > 1 else (rec.get('text') or '')
    # 只有对话原文才带邻居；纪要本身就是一件完整的事，邻居是同天别的纪要
    text = rec.get('text') or ''
    sid = rec.get('sid') or ''
    is_dialogue = text.startswith(('[本地对话]', '[QQ对话]')) or sid.startswith('auto-')
    nb = db.get_neighbors(rec['cid'], rec['scope'], sid, rec['msg_ts'] or 0) if is_dialogue else []
    head = '【第%s条·全文】' % index if index else '【全文】'
    lines = [head]
    for n in nb:
        if n['side'] == 'before':
            lines.append('前：' + _speaker(n['text']))
    lines.append(_speaker(full))
    for n in nb:
        if n['side'] == 'after':
            lines.append('后：' + _speaker(n['text']))
    db.close()
    return {'ok': True, 'display': '\n'.join(lines)}


def main():
    if len(sys.argv) < 2:
        out = {'ok': False, 'error': 'usage: search <keywords> | get <cid> [index]'}
    else:
        cmd = sys.argv[1]
        try:
            if cmd == 'search':
                out = do_search(sys.argv[2]) if len(sys.argv) > 2 else \
                      {'ok': False, 'error': 'need keywords'}
            elif cmd == 'get':
                out = do_get(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else '') \
                      if len(sys.argv) > 2 else {'ok': False, 'error': 'need cid'}
            else:
                out = {'ok': False, 'error': 'unknown command: ' + cmd}
        except Exception as e:
            out = {'ok': False, 'error': '%s: %s' % (type(e).__name__, e)}
    # ensure_ascii=True -> 纯 ASCII 输出，JS 侧 JSON.parse 自动还原中文
    sys.stdout.write(json.dumps(out, ensure_ascii=True) + '\n')


if __name__ == '__main__':
    main()
