"""演练共用的检查记录器与环境/内存工具。"""

from __future__ import annotations

import gc
import os
import resource
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DRILL_DIR = PROJECT_ROOT / ".drill"
SCALE_DB = DRILL_DIR / "drill_scale.db"


@dataclass
class CheckReport:
    results: list[tuple[str, bool, str]] = field(default_factory=list)
    failures: list[tuple[str, str]] = field(default_factory=list)
    started: float = field(default_factory=time.perf_counter)

    def section(self, title: str) -> None:
        print(f"\n{'=' * 78}\n{title}\n{'=' * 78}", flush=True)

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.results.append((name, bool(ok), detail))
        mark = "PASS" if ok else "FAIL"
        line = f"  [{mark}] {name}"
        if detail:
            line += f"  | {detail}"
        print(line, flush=True)
        if not ok:
            self.failures.append((name, detail))
        return bool(ok)

    def summary(self) -> int:
        n_pass = sum(1 for _, ok, _ in self.results if ok)
        print(f"\n检查项合计 {len(self.results)}：通过 {n_pass}，失败 {len(self.failures)}")
        return len(self.failures)


def vm_rss_kb() -> int:
    """读取当前进程常驻内存（KiB）。"""
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except OSError:
        pass
    return 0


def peak_rss_kb() -> int:
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)  # Linux: KiB


def gc_and_rss() -> int:
    gc.collect()
    return vm_rss_kb()


def banner() -> None:
    print("""\
##############################################################################
#  浮标流向聚合 · 单窗修订 · 补测排程  本地可重演验收演练                    #
#  纯标准库 + SQLite；独立 Decimal 90 位标尺；810,000 条 / 12,500 时窗      #
##############################################################################""", flush=True)
    print(f"python={sys.version.split()[0]}  cwd={os.getcwd()}", flush=True)
