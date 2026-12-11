"""浮标流向聚合、单窗修订与补测排程软件（本地可重演，纯标准库 + SQLite）。

模块入口：
    python -m currentflow.acceptance          # 运行三边一体验收演练
    python -m currentflow.acceptance --scale-worker   # 内部规模腿（子进程）

核心模块：
    geometry  环向矢量聚合、可靠界限、签派策略纯函数
    ruler     Decimal 90 位独立高精标尺
    store     SQLite 紧凑原始留存 / 去重 / 窗版本留底
    schedule  航次额 + 禁航令联动的补测签派台账
    synth     810,000 条 / 12,500 窗确定性合成数据
"""

__version__ = "1.0.0"
