"""一键验收演练：`python -m currentflow.acceptance`

同一次本地演练盯紧三边：
  第一边  聚合数学正确性（跨零度/旋转/缩放/反向/弱胜/重播/修订，对 Decimal 标尺 ≤1e-7°）
  第二边  调度台（额度扣减、禁航阻断、单侧切换、幂等不占额、历史翻查）
  第三边  810,000 条 / 12,500 窗：三遍汇总+调度 each < 8s；20 回修订 each < 50ms；
          峰值内存增量 ≤ 74 MiB（在独立子进程中测量，标尺干净）

退出码：0 = 三边全过；1 = 第一/二边有失败；2 = 第三边规模腿失败。
"""

from __future__ import annotations

import json
import subprocess
import sys
import time

from .drill_common import PROJECT_ROOT, CheckReport, banner
from .part1_geometry_checks import run_part1
from .part2_schedule_checks import run_part2


def _run_scale_leg(rep: CheckReport) -> bool:
    rep.section("第三边 · 810,000 条 / 12,500 窗 性能与内存（规模子进程）")
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-m", "currentflow.acceptance", "--scale-worker"],
        cwd=str(PROJECT_ROOT), capture_output=True, text=True, timeout=300)
    print(proc.stdout, flush=True)
    if proc.stderr.strip():
        print("\n[scale-stderr]\n" + proc.stderr, flush=True)

    payload = None
    for line in proc.stdout.splitlines():
        if line.startswith("@@SCALE_JSON@@"):
            payload = json.loads(line[len("@@SCALE_JSON@@"):])
    if payload is None:
        rep.check("P3-00 规模子进程输出 JSON 结果", False,
                  f"exit={proc.returncode}，未找到结果标记")
        return False

    c = payload.get("counts", {})
    m = payload.get("memory", {})
    rs = payload.get("ruler_sample", {})

    rep.check(
        "P3-01 数据铺设精确为 810,000 观测 / 12,500 窗 / 810,000 唯一观测号",
        c.get("obs_rows") == 810_000 and c.get("distinct_windows") == 12_500
        and c.get("distinct_obs_ids") == 810_000
        and c.get("records_loaded") == 810_000,
        f"obs={c.get('obs_rows')} windows={c.get('distinct_windows')} "
        f"oids={c.get('distinct_obs_ids')} load={c.get('records_loaded')}")

    run_times = payload.get("run_times_s", [])
    rep.check(
        "P3-02 预热后整批汇总+调度连跑三遍，每遍 < 8 秒",
        len(run_times) == 3 and all(t < 8.0 for t in run_times)
        and payload.get("max_run_s", 99) < 8.0,
        f"三遍耗时(s)={run_times} max={payload.get('max_run_s')}；"
        f"（装载 {payload.get('load_s')}s / 定稿 {payload.get('finalize_all_s')}s / "
        f"预热调度 {payload.get('warm_cycle_s')}s，不计入闸门）")

    rev_ms = payload.get("rev_times_ms", [])
    rep.check(
        "P3-03 20 回单窗晚到补传修订，每次刷新到可调度状态 < 50ms 且版次/留底正确",
        len(rev_ms) == 20 and all(t < 50.0 for t in rev_ms)
        and payload.get("max_rev_ms", 999) < 50.0
        and all(d.get("corrected") == 6 and d.get("version_no") == 2
                for d in payload.get("rev_details", [])),
        f"20 次修订耗时(ms) max={payload.get('max_rev_ms')} "
        f"p95≈{sorted(rev_ms)[18] if len(rev_ms) >= 19 else '-'} "
        f"全部={rev_ms}")

    rep.check(
        "P3-04 峰值内存增量 ≤ 74 MiB（子进程 ru_maxrss 相对启动基线）",
        m.get("peak_increment_mib", 1e9) <= 74.0,
        f"基线={m.get('rss_base_mib')}MiB 暖机后={m.get('rss_after_warm_mib')}MiB "
        f"峰值={m.get('rss_peak_mib')}MiB 增量={m.get('peak_increment_mib')}MiB/74")

    rep.check(
        "P3-05 规模库锚点窗 Decimal 标尺抽验：可靠方向环差 ≤1e-7°，判定全部一致",
        not rs.get("verdict_mismatch") and rs.get("max_err_deg", 1e9) <= 1e-7,
        f"抽样={rs.get('n')} 窗 最大环差={rs.get('max_err_deg'):.3e}° "
        f"判定不一致={rs.get('verdict_mismatch')}")

    rep.check(
        "P3-06 规模调度落账完整且三遍重跑任务数不增长（幂等不重复占额）",
        c.get("tasks_after_warm", 0) > 0
        and len(set(c.get("tasks_during_runs", []))) == 1
        and c.get("tasks_during_runs") == [c.get("tasks_after_warm")] * 3,
        f"预热建任务={c.get('tasks_after_warm')}（新建 {c.get('new_tasks_warm')}），"
        f"三遍后任务数={c.get('tasks_during_runs')}")

    elapsed = time.perf_counter() - t0
    print(f"\n[drill] 规模腿墙钟 {elapsed:.1f}s；子进程 ok={payload.get('ok')}", flush=True)
    if payload.get("error"):
        print(payload["error"], flush=True)
    return bool(payload.get("ok"))


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--scale-worker" in argv:
        from .scale_worker import scale_worker_main
        return scale_worker_main()

    banner()
    rep = CheckReport()
    run_part1(rep)
    run_part2(rep)
    scale_ok = _run_scale_leg(rep)

    n_fail = rep.summary()
    print("\n" + "#" * 78)
    if n_fail == 0 and scale_ok:
        print("#  验收结论：三边全部站住 —— ACCEPTANCE PASS")
        print("#  1) 聚合对高精标尺环向偏差 ≤1e-7°，不可靠区准确；")
        print("#  2) 额度/禁航/单侧切换/幂等/历史翻查全部到位；")
        print("#  3) 810k/12500 三遍 <8s、20 修订 <50ms、内存增量 ≤74MiB。")
        print("#" * 78)
        return 0
    print(f"#  验收结论：ACCEPTANCE FAIL（检查失败 {n_fail} 项；规模腿 ok={scale_ok}）")
    print("#" * 78)
    return 1 if n_fail else 2


if __name__ == "__main__":
    sys.exit(main())
