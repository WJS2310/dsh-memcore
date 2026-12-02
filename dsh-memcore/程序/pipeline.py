# -*- coding: utf-8 -*-
"""记忆系统 · 双线灌入器 v1.0（精简内核）

用法：
    python pipeline.py          # 全量重建（清库→纪要线+自动线灌入→自检→巩固）

真源 → 缓存 的关系：
    纪要 md + DSH 会话文件 = 唯一真源（永不修改）
    memcore.db = 可重建的检索缓存（脏了就删，重跑本脚本即得）

内核已精简：卦象/干支/加密/看板/媒体/身份层全部移除，
只保留 bigram BM25 + RRF + 事件链 + 去重强化 + abstain 闸门。

依赖：
    memcore/   （零第三方依赖，随包）
    zstandard  （pip install zstandard，自动线读 .zstd 会话流用）
"""
import sys, os, io, json, re, glob, hashlib
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# ════════════════ CONFIG（路径全部跟随本文件夹，搬到哪都能跑） ════════════════
# 写入池根：默认跟随插件包（../写入池），可由设置页通过 MEMCORE_POOL 改到任意位置。
# 支持整个池挪走、改名叫「日记」都行 —— 只认下面两个子目录里的 *.md / *.zstd，
# 文件名随意。空目录/路径不存在时不炸，由下面的配置检查给出中文提示。
POOL_DIR = os.environ.get("MEMCORE_POOL") or os.path.join(HERE, "..", "写入池")
POOL_DIR = os.path.abspath(POOL_DIR)
DIARY_DIR = os.path.join(POOL_DIR, "纪要池提取")
SESSION_DIR = os.path.join(POOL_DIR, "原文池提取")

CONFIG = {
    "data_dir": os.environ.get("MEMCORE_DATA") or os.path.join(HERE, "data"),  # 记忆库存放目录
    "scope": "user",                               # 工作区（多用户时按人拆，永不混用）
    # 两行真源目录：放进对应文件夹即可，自动扫描，不用改配置
    "diary_files": sorted(glob.glob(os.path.join(DIARY_DIR, "*.md"))),
    "session_files": sorted(glob.glob(os.path.join(SESSION_DIR, "*.zstd"))),
    "diary_sid": "diary",                          # 纪要线 sid
    "auto_sid_prefix": "auto-",                    # 自动线 sid 前缀（按天 auto-MMDD）
    "auto_weight": 0.6,                            # 自动线降权系数（实验定稿 0.6）
    "merge_window_sec": 600,                       # 同角色连续消息合并窗（秒）
    "max_seg_len": 900,                            # 单段长度上限
    "auto_days": 0,                                # 0=原文全量灌入（原文兜底覆盖全历史）
    # 默认增量追加；MEMCORE_REBUILD=1 时全量重建（清库重灌），由「重新跑入库」按钮传入
    "rebuild": os.environ.get("MEMCORE_REBUILD", "") == "1",
}
# ═════════════════════════════════════════════════════════════════

if not CONFIG["diary_files"] and not CONFIG["session_files"]:
    sys.exit("[配置未完成] 写入池为空：把纪要 md 放进 写入池/纪要池提取/，\n"
             "把会话 .zstd 放进 写入池/原文池提取/。")

sys.path.insert(0, os.path.join(HERE, "pylibs"))   # 若用本地 zstandard 目录
import zstandard as zstd                            # noqa: E402

import memcore.memory as mm                         # noqa: E402
from memcore.config import MemcoreConfig            # noqa: E402
from memcore.db import MemcoreDB                    # noqa: E402
from memcore.cache import WorkingCache              # noqa: E402
from memcore.memory import MemcoreWriter            # noqa: E402
from memcore.consolidate import MemcoreConsolidator # noqa: E402

DATA = CONFIG["data_dir"]
os.makedirs(DATA, exist_ok=True)
# 增量制：库永不删除，只追加。进度记在 ingest_state.json。
STATE_PATH = os.path.join(DATA, "ingest_state.json")
if CONFIG.get("rebuild"):                      # 仅手动强制时使用，默认 False
    for f in glob.glob(os.path.join(DATA, "memcore.db*")):
        os.remove(f)
    if os.path.exists(STATE_PATH):
        os.remove(STATE_PATH)

def load_state():
    if os.path.exists(STATE_PATH):
        try:
            return json.load(open(STATE_PATH, encoding="utf-8"))
        except Exception:
            pass
    return {"sessions": {}, "diary_counts": {}}

def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

state = load_state()

# 进度格式迁移：旧的按文件名记的 sessions → 全局 last_ts
if not state.get("last_ts") and state.get("sessions"):
    state["last_ts"] = max(
        (int(v.get("last_ts", 0)) for v in state["sessions"].values()),
        default=0)
    print(f"[迁移] 会话进度从按文件名转为按时间戳：last_ts={state['last_ts']}")
    state.pop("sessions", None)

# ---------- 时钟注入：让引擎按记忆的真实发生时间计算 ----------
class Clock:
    def __init__(self): self.dt = datetime.now()
    def set_ms(self, ms): self.dt = datetime.fromtimestamp(ms / 1000)
    def set_dt(self, dt): self.dt = dt
    def time(self): return int(self.dt.timestamp())
    def now(self): return self.dt

clock = Clock()
mm.time = clock
mm.datetime = clock

cfg = MemcoreConfig(db_path=os.path.join(DATA, "memcore.db"))
db = MemcoreDB(cfg)

# ── 首次迁移：库里已有数据但无 state（从全量版切过来）→ 从库反推进度 ──
if not state.get("sessions") and not state.get("auto_cids"):
    existing = db.count()
    if existing:
        max_ts = db.conn.execute(
            "SELECT max(created_at) FROM records WHERE sid LIKE ?",
            (CONFIG["auto_sid_prefix"] + "%",)).fetchone()[0]
        if max_ts:
            state["last_ts"] = int(max_ts) * 1000
        state["auto_cids"] = [r["cid"] for r in db.conn.execute(
            "SELECT cid FROM records WHERE sid LIKE ?",
            (CONFIG["auto_sid_prefix"] + "%",)).fetchall()]
        # 纪要文本哈希也从库反推，避免重灌
        state["diary_hashes"] = [hashlib.sha1(r["text"].encode("utf-8")).hexdigest()[:16]
                                 for r in db.conn.execute(
                                     "SELECT text FROM records WHERE sid=?",
                                     (CONFIG["diary_sid"],)).fetchall()]
        print(f"[迁移] 已有库 {existing} 条，进度从库反推（last_ts={max_ts}），不重复灌入")

cache = WorkingCache()
writer = MemcoreWriter(db, cache, cfg)
consolidator = MemcoreConsolidator(db, cache, cfg)

# ══════════════ 纪要线解析 ══════════════
ITEM_RE = re.compile(
    r'^-\s*\*\*(\d{2})-(\d{2})\s+(\d{1,2}):(\d{2})(?:-(\d{1,2}):(\d{2}))?\s+([^*]+)\*\*\s*[：:]\s*(.*)$')

def parse_diary(path):
    """纪要 md → [(datetime, text), ...]
    格式：文件头 ### 含日期；条目 - **MM-DD HH:MM 标题**：正文；
    无时间戳附录（1. 2. …）归到前一条目 +5 分钟。"""
    items, diary_date, last_dt, extra_idx = [], None, None, 0
    for raw in open(path, encoding="utf-8"):
        s = raw.strip()
        if not s:
            continue
        m = re.match(r'^###\s+(.*)$', s)
        if m:
            d = re.search(r'(\d{4})-(\d{2})-(\d{2})', m.group(1))
            if d:
                diary_date = tuple(int(x) for x in d.groups())
            continue
        im = ITEM_RE.match(s)
        if im:
            year = diary_date[0] if diary_date else datetime.now().year
            dt = datetime(year, int(im.group(1)), int(im.group(2)),
                          int(im.group(3)), int(im.group(4)))
            items.append((dt, f"{im.group(7)}：{im.group(8)}"))
            last_dt, extra_idx = dt, 0
            continue
        if s.startswith("- **"):
            continue
        if re.match(r'^\d+[\.、]', s) and last_dt:
            extra_idx += 1
            items.append((last_dt + timedelta(minutes=5 * extra_idx), s))
    return items

# ══════════════ 自动线解析（DSH 会话事件流） ══════════════
QQ_USER_RE = re.compile(r'^\[QQ[^\]]*\]\s*[^：:]*[：:]\s*(.*?)\s*（回 QQ 用.*$', re.S)
QQ_AI_RE = re.compile(r'^\[QQ\]\s*(.*?)\s*\[/QQ\]\s*$', re.S)

# DSH 采样注入：既可能是整条消息，也可能拼在对外文本中间。逐行剥掉。
# 整行剥掉的调度/采样提示
SYS_LINE_RE = re.compile(
    r'^(?:<system-reminder>|Time sampled while preparing|'
    r'Browser time zone for this request:|Elapsed since the preceding|'
    r'Current runtime context\.|Reply\b|[≤><=]\d+\.$)')
# 行首粘着的表情评分前缀（如 ~30. Good.*[某人发来一个表情…]*）
# 只砍前缀，保留后面的表情描写——那是对话的真实内容
GOOD_LINE_RE = re.compile(r'^~\d+(?:\.\d+)?\.\s*Good\.')

def strip_sysmsg(txt):
    """剥掉拼在文本内的系统注入，只留真实对话内容。

    DSH 采样结构：用户输入 → 采样提示 → 草稿回复 → ~N. Good.（评分）→ 正式回复。
    ~N. Good. 之前的草稿是被淘汰的版本，不是正文；之后才是采纳的回复。
    所以以 GOOD 行为分界：只保留它的后半段 + 它之前的用户输入段。
    """
    lines = [ln.strip() for ln in txt.split("\n")]
    good_idx = next((i for i, s in enumerate(lines) if GOOD_LINE_RE.match(s)), None)

    if good_idx is not None:
        # GOOD 行之后 = 正式回复，全部保留（含表情描写）
        after = lines[good_idx + 1:]
        m = GOOD_LINE_RE.match(lines[good_idx])
        # GOOD 行本身可能粘着正式回复第一行（~30. Good.*[表情]*）
        # 把评分标记砍掉，保留粘着的内容
        tail = GOOD_LINE_RE.sub('', lines[good_idx]).strip()
        if tail:
            after = [tail] + after
        # GOOD 之前：保留用户输入段，但剥掉采样提示/草稿段
        # 草稿段从 Reply/采样指令开始，到 GOOD 之前结束——整段剥掉
        before = []
        for s in lines[:good_idx]:
            if SYS_LINE_RE.match(s):
                # 遇到第一条采样指令 = 用户输入结束、草稿开始，之前的全留
                break
            before.append(s)
        kept = before + after
    else:
        # 没有 GOOD 分界：按行剥掉调度提示即可
        kept = [s for s in lines if not SYS_LINE_RE.match(s)]

    return "\n".join(s for s in kept if s).strip()

def parse_session(path, since_ms):
    """.zstd 事件流 → [(ts_ms, role, kind, text), ...]
    只取 user/assistant 的对外 text 块；reasoning（思考过程）与系统注入绝不入库。"""
    stats = {"reasoning": 0, "sysmsg": 0, "kept": 0}
    events = []
    with open(path, "rb") as f:
        reader = zstd.ZstdDecompressor().stream_reader(f)
        text = io.TextIOWrapper(reader, encoding="utf-8", errors="replace")
        for line in text:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            typ, ts = obj.get("type"), obj.get("time")
            if typ not in ("user/message", "assistant/message") or not ts or ts < since_ms:
                continue
            if typ == "user/message":
                src = ((obj.get("data") or {}).get("source") or {}).get("kind", "")
                # 白名单：只有真人说话和 QQ 桥接消息是对话内容。
                # 其余 source.kind（runtime-context / time-context /
                # compact-checkpoint / skill-catalog / see-now / agent 汇报…
                # 等各类插件与系统注入）都不是真人的话，整条跳过。
                if src not in ("user", "plugin:dsh-qq-bridge"):
                    stats["sysmsg"] += 1
                    continue
                kind = "qq" if "qq-bridge" in src else "local"
                txt = " ".join(c.get("text", "") for c in obj["data"].get("content", [])
                               if c.get("type") == "text").strip()
                # DSH 系统上下文：以下都是伪装成 user/message 的系统注入，
                # 不是真人的话，整条拦掉（这些内容常与对话粘在一起，
                # 逐行剥不干净，所以整条跳过最稳）
                low = txt.lower()
                SYS_MSG_MARKERS = (
                    "automatically generated checkpoint", "<compacted-summary>",
                    "the following information describes your current session",
                    "replaces earlier versions of this context",
                    "current working directory:", "current runtime context.",
                    "<system-reminder>",
                )
                if any(m in low for m in SYS_MSG_MARKERS):
                    stats["sysmsg"] += 1
                    continue
                cleaned = strip_sysmsg(txt)
                if cleaned != txt:
                    stats["sysmsg"] += 1
                txt = cleaned
                if kind == "qq":
                    m = QQ_USER_RE.match(txt)
                    if m:
                        txt = m.group(1)
                if not txt:
                    continue
                events.append((ts, "user", kind, txt))
                stats["kept"] += 1
            else:
                msg = obj.get("data", {}).get("message", {})
                texts = []
                for c in msg.get("content", []):
                    if c.get("type") == "reasoning":          # 思考过程：拦截
                        stats["reasoning"] += 1
                    elif c.get("type") == "text" and c.get("text", "").strip():
                        texts.append(c["text"].strip())
                txt = " ".join(texts).strip()
                cleaned = strip_sysmsg(txt)
                if cleaned != txt:
                    stats["sysmsg"] += 1
                txt = cleaned
                if not txt:
                    continue
                m = QQ_AI_RE.match(txt)
                if m:
                    txt, kind = m.group(1), "qq"
                else:
                    kind = "qq" if txt.startswith("[QQ]") else "local"
                events.append((ts, "AI", kind, txt))
                stats["kept"] += 1
    return events, stats

def merge(events, window_ms, max_len):
    """同角色/同来源、间隔≤窗内合并；超长强制断段；纯表情 AI 段并入前段。"""
    segs, cur = [], None
    for ts, role, kind, txt in events:
        if (cur and cur["role"] == role and cur["kind"] == kind
                and ts - cur["end"] <= window_ms
                and len(cur["text"]) + len(txt) < max_len):
            cur["text"] += "\n" + txt
            cur["end"] = ts
        else:
            if cur:
                segs.append(cur)
            cur = {"ts": ts, "end": ts, "role": role, "kind": kind, "text": txt}
    if cur:
        segs.append(cur)
    out = []
    for s in segs:
        if out and s["role"] == "AI" and len(s["text"]) <= 3:
            out[-1]["text"] += " " + s["text"]
            out[-1]["end"] = s["end"]
        else:
            out.append(s)
    return out

# ══════════════ 主流程 ══════════════
def text_hash(t):
    return hashlib.sha1(t.encode("utf-8")).hexdigest()[:16]

print("═══ 线1：纪要灌入（增量：按文本哈希跳过已灌条目）═══")
diary_hashes = set(state.get("diary_hashes", []))
n_diary, n_diary_new = 0, 0
for path in CONFIG["diary_files"]:
    items = parse_diary(path)
    for dt, txt in items:
        h = text_hash(txt)
        n_diary += 1
        if h in diary_hashes:
            continue                      # 已灌过，跳过（含附录编号条目）
        clock.set_dt(dt)
        writer.write(txt, CONFIG["scope"], CONFIG["diary_sid"])
        diary_hashes.add(h)
        n_diary_new += 1
    state["diary_counts"][os.path.basename(path)] = len(items)
    print(f"  {os.path.basename(path)} → {len(items)} 条，本次新增 {n_diary_new} 条")
state["diary_hashes"] = list(diary_hashes)
print(f"  纪要小计 {n_diary} 条")
print("  注：纪要池每次只放新纪要；完整档案另存别处，不进写入池")
diary_text = {r["cid"]: r["text"] for r in db.get_all_layers(CONFIG["scope"])
              if r["sid"] == CONFIG["diary_sid"]}

print("\n═══ 线2：自动线灌入（增量 + 降权）═══")
window = CONFIG["merge_window_sec"] * 1000
n_auto, total_segs = 0, 0
auto_cids_before = set(state.get("auto_cids", []))
# 进度按消息时间戳记（不按文件名），文件叫什么、放几个都不影响
since = int(state.get("last_ts", 0))
for path in CONFIG["session_files"]:
    key = os.path.basename(path)
    events, stats = parse_session(path, since)
    segs = merge(events, window, CONFIG["max_seg_len"])
    total_segs += len(segs)
    print(f"  {key}：since={datetime.fromtimestamp(since/1000) if since else '开头'}"
          f" → 新增 {stats['kept']} 条消息 → {len(segs)} 段"
          f"（拦截 reasoning {stats['reasoning']} / 注入 {stats['sysmsg']}）")
    for s in segs:
        clock.set_ms(s["ts"])
        day = datetime.fromtimestamp(s["ts"] / 1000).strftime("%m%d")
        tag = "[QQ对话]" if s["kind"] == "qq" else "[本地对话]"
        # 人称视角：模型检索时看到「我：」就知道是自己的旧话，「用户：」是对方说的。
        # 换谁用都对号入座，不用写死任何名字。
        who = "用户：" if s["role"] == "user" else "我："
        writer.write(f"{tag}{who}{s['text']}", CONFIG["scope"],
                     CONFIG["auto_sid_prefix"] + day)
    if events:
        since = max(since, max(e[0] for e in events))
    n_auto += len(segs)
state["last_ts"] = since

auto_cids_after = {r["cid"] for r in db.conn.execute(
    "SELECT cid FROM records WHERE sid LIKE ?",
    (CONFIG["auto_sid_prefix"] + "%",)).fetchall()}
# 降权只作用于本次新增的自动线记录（上次 cid 集合外的才算新增）
new_cids = [c for c in auto_cids_after if c not in auto_cids_before]
for cid in new_cids:
    db.conn.execute(
        "UPDATE records SET sal_base=round(sal_base*?,3) WHERE cid=?",
        (CONFIG["auto_weight"], cid))
db.conn.commit()
state["auto_cids"] = list(auto_cids_after)
print(f"  自动线小计 {n_auto} 段，本次新增 {len(new_cids)} 条降权 ×{CONFIG['auto_weight']}")

# ── 自检 ──
# 增量模式下快照取的是灌入前状态，只校验"已存在的纪要正文没被改"
changed_text = sum(1 for cid, old in diary_text.items()
                   if (r := db.get_by_cid(cid)) and r["text"] != old)
# 注入残留只查独占一行的 DSH 格式，不误伤对话里提到这些词的内容
leak_rows = [r for r in db.get_all_layers(CONFIG["scope"])
             if any(SYS_LINE_RE.match(ln.strip()) for ln in r["text"].split("\n"))]
leak = len(leak_rows)
ok = changed_text == 0 and leak == 0
print(f"\n═══ 自检：旧纪要正文被改 {changed_text} | 注入残留 {leak}"
      f" → {'✓ 通过' if ok else '✗ 异常，检查解析器'}")

summ = consolidator.run(CONFIG["scope"], force=True)
layers = summ.get("step3_layers", {})
print(f"═══ 巩固：事件 {summ['step2_events']} 个"
      f" | 提升 {layers.get('promote', 0)} / 归档 {layers.get('archive', 0)}"
      f" / 回迁 {layers.get('restore', 0)} | 总记录 {db.count()}")

save_state(state)
print(f"进度已保存：{STATE_PATH}")

print(f"\n完成。记忆库：{DATA}\\memcore.db")
db.close()
