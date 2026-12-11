"""验收第三边的规模腿：在独立子进程中铺设 810,000 条 / 12,500 窗，
预热后整批汇总+调度跑 3 遍计时，再做 20 回单窗晚到修订并逐次计时，
同时用进程高水位 RSS 给出“峰值内存增量”。

结果以末行 ``@@SCALE_JSON@@<json>`` 输出，由 acceptance 父进程解析并并入总闸。
"""

from __future__ import annotations

import gc
import json
import os
import resource
import shutil
import sys
import time
import traceback
from decimal import Decimal
from pathlib import Path

from . import synth
from .drill_common import DRILL_DIR, SCALE_DB, peak_rss_kb, vm_rss_kb
from .geometry import circular_distance_deg
from .ruler import reference_aggregate
from .schedule import Scheduler
from .store import Record, Store


def _reset_db(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()


def _ruler_sample(store: Store) -> dict:
    """对规模库中的锚点窗 + 确定性普通窗做 Decimal 标尺抽验。"""
    sample_wids = [
        synth.CROSS_NORTH_WINDOWS[0], synth.CROSS_NORTH_WINDOWS[1],
        synth.CANCEL_WINDOWS[0], synth.CANCEL_WINDOWS[1],
        synth.EDGE_BELOW_WINDOW, synth.EDGE_ABOVE_WINDOW,
        1000, 2500, 4000, 6250, 8000, 10000, 11234, 11999,
    ]
    max_err = 0.0
    verdict_mismatch = []
    per_window = []
    for wid in sample_wids:
        rows = store.conn.execute(
            "SELECT angle_deg, weight FROM obs WHERE window_id=? ORDER BY obs_id",
            (wid,)).fetchall()
        pairs = [(r["angle_deg"], r["weight"]) for r in rows]
        ref = reference_aggregate(pairs)
        ev = store.latest_version(wid).eval
        if ev.verdict != ref["verdict"]:
            verdict_mismatch.append((wid, ev.verdict, ref["verdict"]))
        err = 0.0
        if ev.direction is not None and ref["direction_deg"] is not None:
            err = circular_distance_deg(ev.direction, float(ref["direction_deg"]))
            max_err = max(max_err, err)
        per_window.append({"window": wid, "prod": ev.verdict,
                           "ref": ref["verdict"], "err_deg": err,
                           "rho": ev.coherence})
    return {"n": len(sample_wids), "max_err_deg": max_err,
            "verdict_mismatch": verdict_mismatch, "per_window": per_window}


def run_scale_worker() -> dict:
    DRILL_DIR.mkdir(parents=True, exist_ok=True)
    _reset_db(SCALE_DB)

    gc.collect()
    base_rss_kb = vm_rss_kb()
    t_start = time.perf_counter()

    store = Store(str(SCALE_DB))
    # 32 个海区：常态方向按区号铺开，容差 35°，周航次额给足（阻断逻辑在第二边专测）。
    for k in range(synth.N_AREAS):
        store.register_area(
            f"SEA-{k:02d}", f"规模海区{k:02d}",
            synth.area_normal_bearing(k), 35.0, 100_000, synth.WEEK_ID)
    # 窗 -> 海区：wid % 32，与 synth.area_of_window 一致（AREA- 前缀仅用于生成器概念）。
    store.bulk_register_windows(
        ((wid, f"SEA-{wid % synth.N_AREAS:02d}") for wid in range(synth.N_WINDOWS)))

    t0 = time.perf_counter()
    n_loaded = store.bulk_load(synth.iter_scale_records())
    t_load = time.perf_counter() - t0

    apps = [(synth.scale_app_id(wid), f"SEA-{wid % synth.N_AREAS:02d}", wid,
             "规模演练申请") for wid in range(synth.N_WINDOWS)]
    store.bulk_register_applications(apps)

    cnt_obs = store.conn.execute("SELECT COUNT(*) c FROM obs").fetchone()["c"]
    cnt_win = store.conn.execute("SELECT COUNT(DISTINCT window_id) c FROM obs").fetchone()["c"]
    cnt_oid = store.conn.execute("SELECT COUNT(DISTINCT obs_id) c FROM obs").fetchone()["c"]

    # 预热：逐窗重扫定稿 v1（12,500 版本）+ 首轮整批调度（建立任务与额度台账）。
    t0 = time.perf_counter()
    versions = store.finalize_all(batch_id="SCALE-V1")
    t_finalize = time.perf_counter() - t0
    store.checkpoint()
    gc.collect()
    print(f"[scale-mem] after finalize: RSS={vm_rss_kb()/1024:.1f}MiB "
          f"peak={peak_rss_kb()/1024:.1f}MiB", flush=True)

    sched = Scheduler(store, now_provider=lambda: synth.SCALE_NOW)
    t0 = time.perf_counter()
    warm_stats = sched.run_cycle_bulk(now=synth.SCALE_NOW, collect_results=False)
    t_warm_cycle = time.perf_counter() - t0
    store.checkpoint()
    n_tasks_warm = store.count_tasks()
    n_dispatch_warm = int(warm_stats["created"])
    del warm_stats
    gc.collect()
    rss_after_warm_kb = vm_rss_kb()
    print(f"[scale-mem] after warm cycle: RSS={rss_after_warm_kb/1024:.1f}MiB "
          f"peak={peak_rss_kb()/1024:.1f}MiB tasks={n_tasks_warm}", flush=True)

    # 高精标尺抽样（在修订前，锚点窗仍是 v1）。
    t0 = time.perf_counter()
    ruler_sample = _ruler_sample(store)
    t_ruler = time.perf_counter() - t0

    # ---- 三遍计时：整批汇总（重扫 810k）+ 整批调度（幂等周期） -----------
    run_times: list[float] = []
    run_task_counts: list[int] = []
    all_app_ids = [synth.scale_app_id(w) for w in range(synth.N_WINDOWS)]
    for _run in range(3):
        t0 = time.perf_counter()
        evals = store.aggregate_all()
        stats = sched.run_cycle_bulk(
            app_ids=all_app_ids, evals=evals, now=synth.SCALE_NOW,
            collect_results=False)
        dt = time.perf_counter() - t0
        run_times.append(dt)
        run_task_counts.append(store.count_tasks())
        assert len(evals) == synth.N_WINDOWS, "汇总窗数不符"
        assert stats["processed"] == synth.N_WINDOWS, "调度申请数不符"
        del evals, stats
        gc.collect()
    print(f"[scale-mem] after 3 timed runs: RSS={vm_rss_kb()/1024:.1f}MiB "
          f"peak={peak_rss_kb()/1024:.1f}MiB", flush=True)

    # ---- 20 回单窗晚到补传修订：提交+重扫定稿+刷新调度判定，逐次计时 ----
    rev_ms: list[float] = []
    rev_details = []
    for k, wid in enumerate(synth.REV_TARGETS):
        rows = store.conn.execute(
            "SELECT obs_id, angle_deg, weight FROM obs WHERE window_id=? "
            "ORDER BY obs_id LIMIT 6", (wid,)).fetchall()
        delta = (k + 1) * 2.5
        recs = [Record(r["obs_id"], wid,
                      (float(r["angle_deg"]) + delta) % 360.0,
                      float(r["weight"])) for r in rows]
        t0 = time.perf_counter()
        rep = store.submit_records(recs, batch_id=f"LATE-REV-{k:02d}",
                                   now=synth.SCALE_NOW + 1000 + k)
        decision, wv = sched.evaluate(synth.scale_app_id(wid),
                                      now=synth.SCALE_NOW + 1000 + k)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        rev_ms.append(dt_ms)
        rev_details.append({"window": wid, "corrected": rep.corrected,
                            "version_no": wv.version_no,
                            "landing": decision.landing, "ms": round(dt_ms, 3)})
        assert rep.corrected == 6, f"修订更正数异常 wid={wid}"
        assert wv.version_no == 2, f"修订后版次应为2 wid={wid} got {wv.version_no}"
        assert store.get_version(wid, 1) is not None, "旧版 v1 必须留底"

    store.checkpoint()
    gc.collect()
    peak_kb = peak_rss_kb()
    base_mib = base_rss_kb / 1024.0
    peak_mib = peak_kb / 1024.0
    inc_mib = (peak_kb - base_rss_kb) / 1024.0
    print(f"[scale-mem] final: RSS={vm_rss_kb()/1024:.1f}MiB peak={peak_mib:.1f}MiB "
          f"increment={inc_mib:.1f}MiB", flush=True)

    max_run = max(run_times)
    max_rev = max(rev_ms)
    ok = (
        n_loaded == synth.N_RECORDS == 810_000
        and cnt_obs == 810_000 and cnt_win == 12_500 and cnt_oid == 810_000
        and len(versions) == 12_500
        and max_run < 8.0
        and max_rev < 50.0
        and inc_mib <= 74.0
        and not ruler_sample["verdict_mismatch"]
        and ruler_sample["max_err_deg"] <= 1e-7
        and all(d["corrected"] == 6 and d["version_no"] == 2 for d in rev_details)
    )

    result = {
        "ok": ok,
        "elapsed_total_s": time.perf_counter() - t_start,
        "load_s": round(t_load, 3),
        "finalize_all_s": round(t_finalize, 3),
        "warm_cycle_s": round(t_warm_cycle, 3),
        "ruler_sample_s": round(t_ruler, 3),
        "counts": {"records_loaded": n_loaded, "obs_rows": cnt_obs,
                   "distinct_windows": cnt_win, "distinct_obs_ids": cnt_oid,
                   "versions": len(versions), "tasks_after_warm": n_tasks_warm,
                   "new_tasks_warm": n_dispatch_warm,
                   "tasks_during_runs": run_task_counts},
        "run_times_s": [round(t, 4) for t in run_times],
        "max_run_s": round(max_run, 4),
        "rev_times_ms": [round(x, 3) for x in rev_ms],
        "max_rev_ms": round(max_rev, 3),
        "rev_details": rev_details,
        "memory": {"rss_base_mib": round(base_mib, 2),
                   "rss_after_warm_mib": round(rss_after_warm_kb / 1024.0, 2),
                   "rss_peak_mib": round(peak_mib, 2),
                   "peak_increment_mib": round(inc_mib, 2),
                   "limit_mib": 74.0},
        "ruler_sample": ruler_sample,
        "db_path": str(SCALE_DB),
    }
    store.close()
    return result


def scale_worker_main() -> int:
    print("[scale] 规模腿启动：810,000 条 / 12,500 窗（独立进程内存标尺）", flush=True)
    try:
        result = run_scale_worker()
    except Exception:
        traceback.print_exc()
        result = {"ok": False, "error": traceback.format_exc()}
    print("@@SCALE_JSON@@" + json.dumps(result, ensure_ascii=False), flush=True)
    print(f"[scale] 规模腿结论 ok={result.get('ok')}", flush=True)
    return 0 if result.get("ok") else 2
