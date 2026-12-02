# -*- coding: utf-8 -*-
"""dsh-memcore · Python ↔ 插件壳 的唯一桥接入口（文件交换版）

用法（一律带 --out）：
    python bridge.py --out <结果文件> search "关键词1 关键词2"
    python bridge.py --out <结果文件> get <cid> [编号]
    python bridge.py --out <结果文件> ingest [写入池路径] [append|rebuild]
    python bridge.py --out <结果文件> selftest [写入池路径]
    python bridge.py --out <结果文件> count

为什么用文件交换而不是 stdout：
    实测过，DSH 沙箱里「父进程接管子进程 stdio 管道」会 spawn EPERM；
    改成 stdio:'ignore' + Python 自己写结果文件、Node 读文件 → 退出码 0。
    所以这里**绝不往 stdout 写任何东西**，所有结果都落 --out 指定的文件。

输出：单个 JSON 文件（ensure_ascii=True，纯 ASCII，绕开 Windows 编码坑）
    search -> {ok, display, map:{编号:cid}, count, confirmed}
    get    -> {ok, display}
    ingest   -> {ok, 说, 日志, 原条数, 现条数, 新增数, 总数}
    selftest -> {ok, 项:[{项,ok,说明}], 说}
    count    -> {ok, 条数}
    任何异常 -> {ok:false, error, trace}
"""
import sys
import os
import json
import io
import traceback
import contextlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "pylibs"))

DB_PATH = os.path.join(HERE, "data", "memcore.db")


def 写结果(路径, 对象):
    tmp = 路径 + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(对象, f, ensure_ascii=True)
    os.replace(tmp, 路径)


条数缓存 = os.path.join(HERE, "data", "memcore_count.json")


def 写条数缓存(条数, 库路径=None):
    """把库条数写进一个小 JSON，给设置页实时显示「记忆库现有 X 条」。
    库条数只在入库时变化，缓存足够；Node 侧直接读文件，不用起 Python。"""
    try:
        os.makedirs(os.path.dirname(条数缓存), exist_ok=True)
        对象 = {"条数": 条数, "库": 库路径 or DB_PATH}
        tmp = 条数缓存 + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(对象, f, ensure_ascii=True)
        os.replace(tmp, 条数缓存)
    except Exception:
        pass


def 读条数():
    """给 count 命令用：读真实库条数并刷新缓存。"""
    from memcore.config import MemcoreConfig
    from memcore.db import MemcoreDB
    实际库 = os.path.join(os.environ.get("MEMCORE_DATA") or os.path.join(HERE, "data"),
                         "memcore.db")
    try:
        db = MemcoreDB(MemcoreConfig(db_path=实际库))
        n = db.count()
        db.close()
        写条数缓存(n, 实际库)
        return {"ok": True, "条数": n}
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


# ---------- 检索 / 取回 ----------

def 检索(关键词):
    import memcore_cli
    # 跟随 MEMCORE_DATA（自检可能指向临时/空库），默认才是包内库
    memcore_cli.DB_PATH = os.path.join(
        os.environ.get("MEMCORE_DATA") or os.path.join(HERE, "data"), "memcore.db")
    return memcore_cli.do_search(关键词)


def 取回(cid, 编号):
    import memcore_cli
    memcore_cli.DB_PATH = os.path.join(
        os.environ.get("MEMCORE_DATA") or os.path.join(HERE, "data"), "memcore.db")
    return memcore_cli.do_get(cid, 编号)


# ---------- 入库 ----------

def 入库(池路径, 模式="append"):
    """跑一遍 pipeline.py，把 print 日志和异常都收进结果文件。

    模式 append  = 增量追加（默认，不清库，按 ingest_state 跳过已灌条目）；
    模式 rebuild = 全量重建（先清库+清进度，再从写入池重灌）。
    pipeline.py 是脚本风格，用 runpy 在同一进程里执行；
    写入池 / 库 / 重建开关都通过环境变量传进去。
    """
    import runpy
    from memcore.config import MemcoreConfig
    from memcore.db import MemcoreDB

    if 池路径:
        os.environ["MEMCORE_POOL"] = os.path.abspath(池路径)
    os.environ.setdefault("MEMCORE_DATA", os.path.join(HERE, "data"))
    # ★ 重建开关：pipeline.py 的 CONFIG["rebuild"] 读这个环境变量
    os.environ["MEMCORE_REBUILD"] = "1" if 模式 == "rebuild" else "0"

    日志 = io.StringIO()
    结果 = {"ok": True, "说": "", "日志": ""}
    # 实际库路径：pipeline 可能被 MEMCORE_DATA 指到别的库，前后条数必须读同一个
    实际库 = os.path.join(os.environ.get("MEMCORE_DATA") or os.path.join(HERE, "data"),
                         "memcore.db")

    def 现有条数():
        try:
            db = MemcoreDB(MemcoreConfig(db_path=实际库))
            n = db.count()
            db.close()
            return n
        except Exception:
            return None

    try:
        原条数 = 现有条数()          # ★ 入库前先记一份，给增量前后对比用
        with contextlib.redirect_stdout(日志), contextlib.redirect_stderr(日志):
            runpy.run_path(os.path.join(HERE, "pipeline.py"), run_name="__main__")
        现条数 = 现有条数()
        结果["原条数"] = 原条数
        结果["现条数"] = 现条数
        结果["总数"] = 现条数
        if 原条数 is not None and 现条数 is not None:
            结果["新增数"] = max(0, 现条数 - 原条数)
        写条数缓存(现条数, 实际库)   # 给设置页「记忆库现有 X 条」用
        结果["说"] = "重建完成" if 模式 == "rebuild" else "增量入库完成"
    except SystemExit as e:
        # pipeline.py 空池时会 sys.exit(中文提示) —— 不算崩溃，照样把原因递出去
        结果["ok"] = False
        结果["说"] = str(e) or "入库中止"
    except Exception as e:
        结果["ok"] = False
        结果["说"] = "%s: %s" % (type(e).__name__, e)
        结果["trace"] = traceback.format_exc()
    finally:
        结果["日志"] = 日志.getvalue()[-8000:]
    return 结果


# ---------- 插件自检（不碰记忆、不灌库，只体检） ----------

def 自检(池路径):
    """逐项体检：解释器 / 内核 / 库 / 表结构 / 依赖 / 写入池 / 格式 / WAL / 检索工具。
    每项给「✓ 正常 / ✗ 异常」，不抛错、不改库。空库空池是分享出去的正常起点，只提示不报警。
    """
    import sqlite3
    import importlib
    import glob as gl

    项 = []

    def 加(name, ok, 说明):
        项.append({"项": name, "ok": bool(ok), "说明": 说明})

    # 1. 解释器（能跑到这儿本身就说明 Python 活着）
    加("Python 核心", True, "解释器正常（%s）" % sys.version.split()[0])

    # 2. 内核模块
    try:
        for m in ("memcore.db", "memcore.retrieve", "memcore_cli"):
            importlib.import_module(m)
        加("内核模块", True, "memcore / 检索 / CLI 全部可导入")
    except Exception as e:
        加("内核模块", False, "%s: %s" % (type(e).__name__, e))

    # 3. zstandard 独立检查（入库读 .zstd 必需；空池时也不能跳过——分享出去常是空池）
    try:
        zmod = importlib.import_module("zstandard")
        加("zstandard 依赖", True, "可导入（v%s）—— 原文池入库需要它" % getattr(zmod, "__version__", "?"))
    except Exception as e:
        加("zstandard 依赖", False, "导入失败：%s: %s —— 原文 .zstd 无法入库" % (type(e).__name__, e))

    # 4. 记忆库：存在？5 张表齐不齐？FTS 有效？多少条？
    库 = os.environ.get("MEMCORE_DATA") or os.path.join(HERE, "data")
    库文件 = os.path.join(库, "memcore.db")
    if not os.path.exists(库文件):
        加("记忆库", False, "库文件不存在：%s" % 库文件)
    else:
        try:
            c = sqlite3.connect("file:" + 库文件 + "?mode=ro", uri=True)
            n = c.execute("select count(*) from records").fetchone()[0]
            表 = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
            需要 = {"records", "records_fts", "events", "dirty", "cid_index"}
            缺 = 需要 - 表
            加("记忆库", True,
               ("库在但是空的（正常起点：先入库）" if n == 0 else "库在，共 %d 条记忆" % n))
            if 缺:
                加("库表结构", False, "缺表：%s —— 检索会静默降级" % ", ".join(sorted(缺)))
            else:
                try:
                    c.execute("select count(*) from records_fts").fetchone()
                    加("库表结构", True, "5 张表齐全，FTS 索引可查")
                except Exception as e:
                    加("库表结构", False, "FTS 索引不可查：%s" % e)
            c.close()
        except Exception as e:
            加("记忆库", False, "库读不了：%s: %s" % (type(e).__name__, e))

    # 5. WAL 残留（拷包前要先关 DSH，否则可能拿到未 checkpoint 的半截库）
    残留 = [f for f in ("memcore.db-wal", "memcore.db-shm")
            if os.path.exists(os.path.join(库, f))]
    加("WAL 残留", True,
       ("发现 %s —— 拷包/换机器前先关 DSH" % "、".join(残留)) if 残留 else "无 WAL 伴随文件，拷包安全")

    # 6. 写入池：路径在？两种子目录各几份文件？格式对不对？
    池 = os.path.abspath(池路径) if 池路径 else os.path.join(HERE, "..", "写入池")
    os.environ["MEMCORE_POOL"] = 池     # 顺手给后续入库用（同一进程）
    纪要 = os.path.join(池, "纪要池提取")
    原文 = os.path.join(池, "原文池提取")
    md = sorted(gl.glob(os.path.join(纪要, "*.md"))) if os.path.isdir(纪要) else []
    zst = sorted(gl.glob(os.path.join(原文, "*.zstd"))) if os.path.isdir(原文) else []
    if not md and not zst:
        加("写入池", True, "池里还没有文件（正常起点：放 md / zstd 进来）")
    else:
        加("写入池", True, "纪要 %d 份 · 原文 %d 份" % (len(md), len(zst)))

    # 7. 纪要格式抽检：只认「### 日期」+「- **MM-DD HH:MM 标题**：正文」。
    #    别的写法会被 parse_diary 静默忽略 —— 正文看着入库成功其实一条没进，必须报警。
    if md:
        import re as _re
        item_re = _re.compile(r'^- \*\*(\d{2})-(\d{2}) (\d{2}):(\d{2}) (.*?)\*\*：(.*)$')
        能解析 = 0
        非空行 = 0
        with open(md[0], encoding="utf-8", errors="replace") as f:
            for raw in f:
                s = raw.strip()
                if not s:
                    continue
                非空行 += 1
                if s.startswith("###") or item_re.match(s) or s.startswith("- **") or _re.match(r'^\d+[\.、]', s):
                    能解析 += 1
        if 非空行 and 能解析 == 0:
            加("纪要格式", False,
               "首份 md（%s）没有一行符合格式：需 `### 年-月-日` + `- **MM-DD HH:MM 标题**：正文`，否则会被静默忽略" % os.path.basename(md[0]))
        else:
            加("纪要格式", True,
               "首份 md 可解析 %d/%d 行（抽检；只认 ### 日期 + - **时间 标题**：正文）" % (能解析, 非空行))
    else:
        加("纪要格式", True, "没有纪要文件可验（只有原文池也能入库）")

    # 8. 原文格式：抽第一份 zstd 试解压
    if zst:
        try:
            with open(zst[0], "rb") as f:
                zmod.ZstdDecompressor().decompress(f.read(4096), max_output_size=1 << 20)
            加("原文格式", True, "原文 zstd 可解压（抽查首份）")
        except Exception as e:
            加("原文格式", False, "原文 zstd 解不开：%s: %s" % (type(e).__name__, e))
    else:
        加("原文格式", True, "没有原文文件可验（跳过）")

    # 9. 检索工具：拿一个通用词试跑一次（空库也返回 ok，只是 0 条）
    try:
        r = 检索("记忆")
        加("检索工具", bool(r.get("ok")),
           ("检索可用（命中 %s 条）" % r.get("count")) if r.get("ok") else ("检索失败：%s" % r.get("error")))
    except Exception as e:
        加("检索工具", False, "%s: %s" % (type(e).__name__, e))

    坏 = [x for x in 项 if not x["ok"]]
    return {
        "ok": not 坏,
        "项": 项,
        "说": "自检完成：%d 项正常%s" % (len(项) - len(坏), ("，%d 项异常" % len(坏)) if 坏 else ""),
    }


# ---------- 入口 ----------

def main(argv):
    if "--out" not in argv:
        return  # 没给 --out 就什么都不做（绝不往 stdout 写）
    i = argv.index("--out")
    if i + 1 >= len(argv):
        return
    结果文件 = argv[i + 1]
    余 = argv[:i] + argv[i + 2:]

    try:
        if not 余:
            out = {"ok": False, "error": "缺命令：search / get / ingest / selftest"}
        else:
            命令 = 余[0]
            if 命令 == "search":
                if len(余) < 2:
                    out = {"ok": False, "error": "search 需要关键词"}
                else:
                    out = 检索(余[1])
            elif 命令 == "get":
                if len(余) < 2:
                    out = {"ok": False, "error": "get 需要 cid"}
                else:
                    out = 取回(余[1], 余[2] if len(余) > 2 else "")
            elif 命令 == "ingest":
                # 参数顺序：ingest <写入池路径> <模式 append|rebuild>
                out = 入库(余[1] if len(余) > 1 else "",
                         余[2] if len(余) > 2 else "append")
            elif 命令 == "selftest":
                out = 自检(余[1] if len(余) > 1 else "")
            elif 命令 == "count":
                out = 读条数()
            else:
                out = {"ok": False, "error": "未知命令：" + 命令}
    except Exception as e:
        out = {"ok": False, "error": "%s: %s" % (type(e).__name__, e),
               "trace": traceback.format_exc()}
    写结果(结果文件, out)


if __name__ == "__main__":
    main(sys.argv[1:])
