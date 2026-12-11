"""核心保证的快速 pytest 套件（不铺设 810k 数据；规模闸门见 acceptance）。

运行：``pytest -q`` 或 ``python -m pytest -q``。
"""

from __future__ import annotations

import math
import random
from dataclasses import replace
from decimal import Decimal

from currentflow.geometry import (
    LANDING_DISPATCHED, LANDING_STOP_WINDOW, LANDING_WAIT_BAN, LANDING_WAIT_QUOTA,
    PolicyInput, VERDICT_RELIABLE, VERDICT_UNRELIABLE,
    aggregate_pairs, circular_distance_deg, norm360, decide,
)
from currentflow.ruler import reference_aggregate
from currentflow.schedule import Scheduler
from currentflow.store import Record, Store


def _err_vs_ruler(ev, pairs_decimal) -> float:
    ref = reference_aggregate(pairs_decimal)
    assert ev.verdict == ref["verdict"]
    if ev.direction is None:
        assert ref["direction_deg"] is None
        return 0.0
    return circular_distance_deg(ev.direction, float(ref["direction_deg"]))


def test_cross_north_symmetric_converges_north():
    s = Store(":memory:")
    rep = s.submit_records([Record("a", 1, 359.5, 1.0), Record("b", 1, 0.5, 1.0)])
    e = rep.versions[-1].eval
    err = _err_vs_ruler(e, [(Decimal("359.5"), Decimal("1")),
                            (Decimal("0.5"), Decimal("1"))])
    assert e.verdict == VERDICT_RELIABLE
    assert circular_distance_deg(e.direction, 0.0) < 1e-7
    assert err < 1e-7


def test_whole_cycle_equivalence():
    s = Store(":memory:")
    s.submit_records([Record("a", 1, 359.5, 1), Record("b", 1, 0.5, 1)], batch_id="x")
    e0 = s.latest_version(1).eval
    s.submit_records([Record("c", 2, 1439.5, 1), Record("d", 2, -719.5, 1)], batch_id="y")
    e1 = s.latest_version(2).eval
    assert circular_distance_deg(e0.direction, e1.direction) < 1e-12
    assert abs(e0.coherence - e1.coherence) < 1e-12


def test_rotation_and_weight_scale_invariant():
    pairs = [(30.0, 1.0), (35.0, 2.0), (25.0, 1.5), (40.0, 1.0)]
    s = Store(":memory:")
    s.submit_records([Record(f"b{j}", 1, a, w) for j, (a, w) in enumerate(pairs)])
    base = s.latest_version(1).eval
    for idx, delta in enumerate((47.3, -130.7)):
        wid = 2 + idx
        s.submit_records([Record(f"r{idx}-{j}", wid, a + delta, w)
                          for j, (a, w) in enumerate(pairs)])
        er = s.latest_version(wid).eval
        assert er.verdict == VERDICT_RELIABLE
        assert circular_distance_deg(norm360(er.direction - delta), base.direction) < 1e-9
        assert abs(er.coherence - base.coherence) < 1e-10
    for idx, k in enumerate((7.3, 1e6, 1e-9, 1e12)):
        wid = 4 + idx
        s.submit_records([Record(f"s{idx}-{j}", wid, a, w * k)
                          for j, (a, w) in enumerate(pairs)])
        ek = s.latest_version(wid).eval
        assert ek.verdict == VERDICT_RELIABLE
        assert circular_distance_deg(ek.direction, base.direction) < 1e-9
        assert abs(ek.coherence - base.coherence) < 1e-10


def test_exact_opposite_is_unreliable_no_direction():
    ev = aggregate_pairs([(0.0, 1.0), (180.0, 1.0)])
    assert ev.verdict == VERDICT_UNRELIABLE and ev.direction is None
    assert ev.coherence < 1e-10


def test_threshold_boundary_stable():
    low = aggregate_pairs([(0, 100), (180, 104)])
    high = aggregate_pairs([(0, 100), (180, 105)])
    exact = aggregate_pairs([(0, 51), (180, 49)])
    assert low.verdict == VERDICT_UNRELIABLE and low.direction is None
    assert high.verdict == VERDICT_RELIABLE
    assert circular_distance_deg(high.direction, 180.0) < 1e-7
    assert exact.verdict == VERDICT_RELIABLE and abs(exact.coherence - 0.02) < 1e-12


def test_dedup_replay_zeros_and_revision_audit():
    rng = random.Random(7)
    canon = [(round(rng.uniform(0, 360), 3), round(rng.uniform(0.2, 4), 3))
             for _ in range(30)]
    s = Store(":memory:")
    s.submit_records([Record(f"O{j}", 1, a, w) for j, (a, w) in enumerate(canon)])
    v1 = s.get_version(1, 1).eval
    replay = [Record(f"O{j}", 1, a, w) for j, (a, w) in enumerate(canon)]
    replay += [Record(f"Z{j}", 1, 123.0, 0.0) for j in range(5)]
    rep = s.submit_records(replay)
    v2 = s.latest_version(1).eval
    assert rep.duplicated == 30 and rep.added == 5 and rep.zero_missing == 5
    assert s.conn.execute("SELECT COUNT(*) c FROM obs WHERE window_id=1").fetchone()["c"] == 35
    assert v2.total_weight == math.fsum(w for _a, w in canon)
    assert v2.direction == v1.direction and v2.coherence == v1.coherence

    # 修订同号读数 -> 追加新版本（v3）生效，旧版 v1 留底。
    s.submit_records([Record(f"O{j}", 1, a + 90.0, w)
                      for j, (a, w) in enumerate(canon)])
    assert s.latest_version(1).version_no == 3
    assert len(s.list_versions(1)) == 3
    assert s.get_version(1, 1).eval.direction == v1.direction


def _sched_world():
    s = Store(":memory:")
    now = 1_800_000_000.0
    s.register_area("A", "a", 0.0, 30.0, 2, "W")
    s.register_window(1, "A")
    s.submit_records([Record(f"F{j}", 1, 120.0 + j, 1.0) for j in range(8)], now=now)
    s.register_application("APP", "A", 1, now=now)
    return s, Scheduler(s, now_provider=lambda: now), now


def test_schedule_flip_quota_ban_idempotent_history():
    s, sch, now = _sched_world()
    r1 = sch.sign("APP", now=now)
    assert r1.created and r1.task_id == "TASK-APP-V1"
    assert s.quota_remaining("A", "W") == 1

    # 窗口改为跨正北附近的正常域读数 -> 同一申请落点翻转停派。
    s.submit_records([Record(f"F{j}", 1, (j - 4) * 0.5, 1.0) for j in range(8)], now=now)
    d, wv = sch.evaluate("APP", now=now)
    assert d.landing == LANDING_STOP_WINDOW and d.reason_code == "NORMAL_DOMAIN"
    assert wv.version_no == 2
    basis = sch.task_basis("TASK-APP-V1")
    assert basis["window_version_no"] == 1 and abs(basis["dir_deg"] - 123.5) < 2.0

    # 额度总额 2：APP 已占 1；APP2 为可靠异常窗，签派后额度归零。
    s.register_window(2, "A")
    s.submit_records([Record(f"Q{j}", 2, 120.0 + j, 1.0) for j in range(6)], now=now)
    s.register_application("APP2", "A", 2, now=now)
    r2 = sch.sign("APP2", now=now)
    assert r2.created and s.quota_remaining("A", "W") == 0

    # APP3 同区合规窗因额度耗尽转入候补并载明事由。
    s.register_window(3, "A")
    s.submit_records([Record(f"Q3{j}", 3, 120.0 + j, 1.0) for j in range(6)], now=now)
    s.register_application("APP3", "A", 3, now=now)
    d3, _ = sch.evaluate("APP3", now=now)
    assert d3.landing == LANDING_WAIT_QUOTA and "航次额" in d3.reason_text

    apps = ["APP", "APP2", "APP3"]
    cycle1 = sch.run_cycle_bulk(app_ids=apps, now=now, collect_results=True)
    m = dict(zip(apps, cycle1))
    cycle2 = sch.run_cycle_bulk(app_ids=apps, now=now, collect_results=True)
    m2 = dict(zip(apps, cycle2))
    assert m2["APP2"].created is False and m2["APP2"].task_id == m["APP2"].task_id
    assert s.count_tasks("A") == 2
    assert s.ledger_sum("A", "W") == -2

    # 禁航令阻断独立海区。
    s.register_area("B", "b", 180.0, 30.0, 5, "W")
    s.register_window(4, "B")
    s.submit_records([Record(f"B{j}", 4, 5.0 + j, 1.0) for j in range(6)], now=now)
    s.register_application("APPB", "B", 4, now=now)
    s.issue_ban("BN", "B", "令001", "演习", now - 10, now + 100)
    db, _ = sch.evaluate("APPB", now=now)
    assert db.landing == LANDING_WAIT_BAN and "令001" in db.reason_text


def test_policy_matrix_single_condition_switch():
    ev = aggregate_pairs([(0, 1)] * 6 + [(10, 1)] * 6, window_id=1)  # ≈5°，对常态180异常
    p = PolicyInput(eval=ev, normal_bearing=180.0, anomaly_tol=30.0,
                    quota_remaining=3, ban_active=False)
    assert decide(p).landing == LANDING_DISPATCHED
    assert decide(replace(p, quota_remaining=0)).landing == LANDING_WAIT_QUOTA
    assert decide(replace(p, ban_active=True, ban_order_no="X")).landing == LANDING_WAIT_BAN
    ev_bad = aggregate_pairs([(0, 1), (180, 1)], window_id=2)
    assert decide(replace(p, eval=ev_bad)).reason_code == "UNRELIABLE"
    ev_normal = aggregate_pairs([(-1.0, 1), (0.0, 1), (1.0, 1)], window_id=3)
    assert decide(replace(p, eval=ev_normal, normal_bearing=0.0)).reason_code == "NORMAL_DOMAIN"
