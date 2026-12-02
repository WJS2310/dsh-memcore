"""配置中心 · 精简版

只保留检索与写入真正用到的参数。
已删除：干支表、五行表、河图、64 卦词典、情感词、卦象关系权重、加密关键词。
"""
from dataclasses import dataclass, field
from typing import Dict


@dataclass
class MemcoreConfig:
    db_path: str = "memcore.db"

    # 写入
    max_text_len: int = 500              # W1 切段上限
    simhash_hamming_threshold: int = 3   # W4 近似去重阈值
    simhash_min_len: int = 100           # 短于此长度只做精确去重（短文本指纹易撞，防正文被吞）
    event_window_sec: int = 180          # 同会话 3 分钟内复用 event_key
    event_anchor_sim: float = 0.2        # 跨会话接回旧事件的 bigram 相似度
    sal_reinforce: float = 0.1           # 重复命中时的权重加成

    # 检索
    top_k: int = 12
    rrf_k: int = 60
    title_boost: float = 3.0         # BM25 标题 bigram 词频倍数（纪要标题加权，1.0=不加权）
    # 确认判据（稀缺锚点，11-29 定稿；替换旧的 min_coverage 比例判据）
    anchor_max_df: int = 30             # 出现 ≤30 条的 bigram 算"稀缺锚点"（事件身份证）
    min_anchors: int = 2                # 命中 ≥2 个稀缺锚点 → confirmed
    strong_coverage: float = 0.60       # 或覆盖率 ≥0.6 → confirmed（词被聊多但不稀释真命中）
    min_coverage: float = 0.40          # 保留作参考值展示，不再作确认判据
    path_weights: Dict[str, float] = field(default_factory=lambda: {
        "fts_bm25": 1.0,
        "working": 1.2,
        "event": 0.6,
        "similar": 0.8,
    })

    # 巩固
    consolidate_interval_sec: int = 1800

    # 遗忘机制（原版保留项：只降权分层，不删除）
    forget_days: int = 730              # sal 半衰期 = forget_days/2 = 365 天
    archive_threshold: float = 0.01     # sal 低于此值 → archived（仍参与检索，仅排后面）
    restore_window_days: int = 7        # archived 被触碰后回迁 active 的窗口
