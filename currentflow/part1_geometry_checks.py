"""验收第一边：跨零度 / 整周等价 / 整体旋转 / 权重缩放 / 完全反向 /
微弱胜出 / 重播去重 / 重分批 / 零权缺测 / 单窗补传留底。

所有“可靠方向”都与 ruler.py 的 Decimal 90 位独立标尺比较，
环向偏差阈值 1e-7 度；不可靠区必须准确给出 direction=None。
"""

from __future__ import annotations

import math
import random
from decimal import Decimal

from .drill_common import CheckReport
from .geometry import (
    VERDICT_RELIABLE, VERDICT_UNRELIABLE,
    circular_distance_deg, norm360,
)
from .ruler import reference_aggregate
from .store import Record, Store

ANGLE_TOL_DEG = 1e-7
INVARIANT_TOL = 1e-12


def _ruler_err(ev, decimal_pairs) -> tuple[float, dict]:
    ref = reference_aggregate(decimal_pairs)
    if ev.direction is None or ref["direction_deg"] is None:
        err = 0.0 if ev.direction is None and ref["direction_deg"] is None else math.inf
    else:
        err = circular_distance_deg(ev.direction, float(ref["direction_deg"]))
    return err, ref


def run_part1(rep: CheckReport) -> None:
    rep.section("第一边 · 流向聚合正确性（独立高精标尺，阈值 1e-7°）")
    store = Store(":memory:")

    # ---- 1. 跨零度对称等权：必须在正北汇合，而不是算术平均拐到正南 --------
    cn_pairs = [(Decimal("359.5"), Decimal("1")), (Decimal("0.5"), Decimal("1"))]
    r = store.submit_records([
        Record("CN-1", 1001, 359.5, 1.0),
        Record("CN-2", 1001, 0.5, 1.0)], batch_id="P1-CN")
    ev_cn = r.versions[-1].eval
    err, ref_cn = _ruler_err(ev_cn, cn_pairs)
    rep.check(
        "P1-01 跨零度对称等权读数汇聚正北（不翻南）且对齐标尺",
        ev_cn.verdict == VERDICT_RELIABLE and err <= ANGLE_TOL_DEG
        and circular_distance_deg(ev_cn.direction, 0.0) <= ANGLE_TOL_DEG,
        f"φ={ev_cn.direction:.10f}°(标尺={float(ref_cn['direction_deg']):.10f}) "
        f"环差={err:.2e}° ρ={ev_cn.coherence:.10f}")

    # ---- 2. 相差整周的等价角 ------------------------------------------------
    wc_pairs_dec = [(Decimal("1439.5"), Decimal("1")), (Decimal("-719.5"), Decimal("1"))]
    store.submit_records([
        Record("WC-1", 1002, 1439.5, 1.0),    # 359.5 + 4*360? 1439.5-3*360=359.5
        Record("WC-2", 1002, -719.5, 1.0)],   # -719.5 + 2*360 = 0.5
        batch_id="P1-WC")
    ev_wc = store.latest_version(1002).eval
    err_wc, ref_wc = _ruler_err(ev_wc, wc_pairs_dec)
    pair_diff = circular_distance_deg(ev_wc.direction, ev_cn.direction)
    rep.check(
        "P1-02 角度相差整周（含负周）结果与原角完全一致",
        ev_wc.verdict == VERDICT_RELIABLE and err_wc <= ANGLE_TOL_DEG
        and pair_diff <= INVARIANT_TOL
        and abs(ev_wc.coherence - ev_cn.coherence) <= INVARIANT_TOL,
        f"φ={ev_wc.direction:.10f} 对原窗环差={pair_diff:.2e} "
        f"标尺环差={err_wc:.2e}")

    # ---- 3. 整体旋转零点偏移，反算复原；ρ 不变 -----------------------------
    base = [(30.0, 1.0), (35.0, 2.0), (25.0, 1.5), (40.0, 1.0)]
    base_dec = [(Decimal(str(a)), Decimal(str(w))) for a, w in base]
    store.submit_records([Record(f"ROT-B{j}", 1003, a, w)
                           for j, (a, w) in enumerate(base)], batch_id="P1-ROT0")
    ev_base = store.latest_version(1003).eval
    err_b, ref_b = _ruler_err(ev_base, base_dec)
    rep.check("P1-03a 基底窗对齐标尺", err_b <= ANGLE_TOL_DEG
              and ev_base.verdict == VERDICT_RELIABLE,
              f"φ={ev_base.direction:.10f} 标尺={float(ref_b['direction_deg']):.10f} "
              f"err={err_b:.2e}")

    rot_ok = True
    rot_detail = []
    for idx, delta in enumerate((47.3, -130.7)):
        wid = 1004 + idx
        recs = [Record(f"ROT-R{idx}-{j}", wid, a + delta, w)
                for j, (a, w) in enumerate(base)]
        store.submit_records(recs, batch_id=f"P1-ROT{idx}")
        ev_r = store.latest_version(wid).eval
        recovered = norm360(ev_r.direction - delta)
        rec_err = circular_distance_deg(recovered, ev_base.direction)
        dec_pairs = [(Decimal(str(a + delta)), Decimal(str(w))) for a, w in base]
        err_r, _ = _ruler_err(ev_r, dec_pairs)
        rho_diff = abs(ev_r.coherence - ev_base.coherence)
        ok = (ev_r.verdict == VERDICT_RELIABLE and rec_err <= ANGLE_TOL_DEG
              and err_r <= ANGLE_TOL_DEG and rho_diff <= 1e-10)
        rot_ok &= ok
        rot_detail.append(f"δ={delta:+g} 复原环差={rec_err:.2e} 标尺={err_r:.2e} "
                          f"Δρ={rho_diff:.2e}")
    rep.check("P1-03b 全角同加/同减定角后反算复原且可信强弱不变", rot_ok,
              "；".join(rot_detail))

    # 跨正北样本整体转 180°（变成跨正南），聚合应指向正南，再反算回正北。
    store.submit_records([
        Record("ROT-CN-1", 1006, 179.5, 1.0),
        Record("ROT-CN-2", 1006, 180.5, 1.0)], batch_id="P1-ROT-CN180")
    ev_rcn = store.latest_version(1006).eval
    recovered_cn = norm360(ev_rcn.direction - 180.0)
    rep.check(
        "P1-03c 跨正北组整体转180°指向正南、反算回正北（重现并修复叙事缺陷）",
        ev_rcn.verdict == VERDICT_RELIABLE
        and circular_distance_deg(ev_rcn.direction, 180.0) <= ANGLE_TOL_DEG
        and circular_distance_deg(recovered_cn, 0.0) <= ANGLE_TOL_DEG,
        f"旋转后 φ={ev_rcn.direction:.10f}（应≈180），反算={recovered_cn:.10f}（应≈0）")

    # ---- 4. 同窗权重任意正倍数缩放：方向与可信度不变 -----------------------
    scale_base = [(10.0, 1.0), (20.0, 2.0), (30.0, 0.5)]
    store.submit_records([Record(f"SCL-B{j}", 1007, a, w)
                           for j, (a, w) in enumerate(scale_base)], batch_id="P1-SCL0")
    ev_sb = store.latest_version(1007).eval
    scale_ok = True
    scale_detail = []
    for idx, k in enumerate((7.3, 1e6, 1e-9, 1e12)):
        wid = 1008 + idx
        store.submit_records([Record(f"SCL-K{idx}-{j}", wid, a, w * k)
                              for j, (a, w) in enumerate(scale_base)],
                             batch_id=f"P1-SCL{k}")
        ev_k = store.latest_version(wid).eval
        d_err = circular_distance_deg(ev_k.direction, ev_sb.direction)
        rho_d = abs(ev_k.coherence - ev_sb.coherence)
        ok = ev_k.verdict == VERDICT_RELIABLE and d_err <= 1e-9 and rho_d <= 1e-10
        scale_ok &= ok
        scale_detail.append(f"k={k:g} 方向环差={d_err:.2e} Δρ={rho_d:.2e}")
    rep.check("P1-04 权重同乘任意正倍数（含极端量级）方向与ρ不变", scale_ok,
              "；".join(scale_detail))

    # ---- 5. 完全等权反向抵消：必须不可靠且无方向，禁止虚构 ------------------
    for wid, a1, a2, tag in ((1020, 0.0, 180.0, "0/180"),
                             (1021, 37.0, 217.0, "37/217")):
        store.submit_records([
            Record(f"OPP-{tag}-1", wid, a1, 1.0),
            Record(f"OPP-{tag}-2", wid, a2, 1.0)], batch_id=f"P1-OPP-{wid}")
        ev_o = store.latest_version(wid).eval
        ref_o = reference_aggregate([(Decimal(str(a1)), Decimal("1")),
                                     (Decimal(str(a2)), Decimal("1"))])
        rep.check(
            f"P1-05 完全等权反向抵消({tag})标不可靠且不输出主导方向",
            ev_o.verdict == VERDICT_UNRELIABLE and ev_o.direction is None
            and ev_o.coherence < 1e-10 and ref_o["verdict"] == VERDICT_UNRELIABLE,
            f"ρ={ev_o.coherence:.2e} direction={ev_o.direction} 标尺ρ={float(ref_o['rho']):.2e}")

    # ---- 6. 可靠界限两侧邻近样本的稳定区分（公开阈值 ρ=0.02） --------------
    # 100:104 对向 -> ρ=4/204=0.0196078431 界下；100:105 -> ρ=5/205=0.0243902 界上；
    # 51:49 恰在界上 ρ=0.02，按文档化 >= 约定归可靠，锁定边界行为。
    edge_cases = [
        (1022, "EDGE-LOW", 0.0, 180.0, 100.0, 104.0, VERDICT_UNRELIABLE,
         4.0 / 204.0, None),
        (1023, "EDGE-HIGH", 0.0, 180.0, 100.0, 105.0, VERDICT_RELIABLE,
         5.0 / 205.0, 180.0),
        (1024, "EDGE-EXACT", 0.0, 180.0, 51.0, 49.0, VERDICT_RELIABLE,
         0.02, 0.0),
    ]
    for wid, tag, a1, a2, w1, w2, expect_v, expect_rho, expect_phi in edge_cases:
        store.submit_records([
            Record(f"{tag}-A", wid, a1, w1),
            Record(f"{tag}-B", wid, a2, w2)], batch_id=f"P1-{tag}")
        ev_e = store.latest_version(wid).eval
        rho_ok = abs(ev_e.coherence - expect_rho) <= 1e-12
        if expect_phi is None:
            phi_ok = ev_e.direction is None
            phi_detail = "direction=None"
        else:
            phi_err = circular_distance_deg(ev_e.direction, expect_phi)
            phi_ok = phi_err <= ANGLE_TOL_DEG
            phi_detail = f"φ={ev_e.direction:.10f} 期望≈{expect_phi:g} 环差={phi_err:.2e}"
        rep.check(
            f"P1-06 阈值邻近样本 {tag}（ρ期望={expect_rho:.10f}）稳定判定",
            ev_e.verdict == expect_v and rho_ok and phi_ok,
            f"判定={ev_e.verdict} ρ={ev_e.coherence:.12f}（期望{expect_rho:.12f}） {phi_detail}")

    # ---- 7. 打乱次序 / 重分批块 / 同号重播去重 / 穿插零权缺测 ---------------
    rng = random.Random(424242)
    canon = [(round(rng.uniform(0.0, 360.0), 3),
              round(rng.uniform(0.2, 4.0), 3)) for _ in range(40)]
    canon_dec = [(Decimal(str(a)), Decimal(str(w))) for a, w in canon]

    # 7a 原始顺序单批
    store.submit_records([Record(f"ORD-{j:03d}", 1030, a, w)
                           for j, (a, w) in enumerate(canon)], batch_id="P1-ORD")
    ev_ord = store.latest_version(1030).eval
    err_ord, _ = _ruler_err(ev_ord, canon_dec)

    # 7b 洗牌后切成 5 个批次（每块 8 条），逐批补入
    idx = list(range(40))
    random.Random(77).shuffle(idx)
    for b in range(5):
        chunk = idx[b * 8:(b + 1) * 8]
        store.submit_records([Record(f"SHU-{j:03d}", 1031, canon[j][0], canon[j][1])
                               for j in chunk], batch_id=f"P1-SHU-B{b}")
    ev_shu = store.latest_version(1031).eval
    err_shu, _ = _ruler_err(ev_shu, canon_dec)

    # 7c 首批 40 条；随后把同一批 40 条原样重播，并混入 10 条零权缺测
    store.submit_records([Record(f"REP-{j:03d}", 1032, a, w)
                           for j, (a, w) in enumerate(canon)], batch_id="P1-REP-INIT")
    ev_rep_v1 = store.get_version(1032, 1).eval
    replay_batch = [Record(f"REP-{j:03d}", 1032, a, w)
                    for j, (a, w) in enumerate(canon)]
    replay_batch += [Record(f"ZERO-{j:02d}", 1032, rng.uniform(0, 360), 0.0)
                     for j in range(10)]
    rep_rep = store.submit_records(replay_batch, batch_id="P1-REP-REPLAY")
    ev_rep_v2 = store.latest_version(1032).eval
    err_rep, ref_rep = _ruler_err(ev_rep_v2, canon_dec)

    row_count = store.conn.execute(
        "SELECT COUNT(*) c FROM obs WHERE window_id=1032").fetchone()["c"]
    expected_w = math.fsum(w for _a, w in canon)
    rep.check(
        "P1-07a 乱序/重分批后方向与高精标尺吻合且与原序逐位一致",
        err_ord <= ANGLE_TOL_DEG and err_shu <= ANGLE_TOL_DEG
        and ev_ord.direction == ev_shu.direction
        and abs(ev_ord.coherence - ev_shu.coherence) == 0.0,
        f"标尺环差 有序={err_ord:.2e} 洗牌分批={err_shu:.2e} "
        f"φ_ord={ev_ord.direction:.10f} φ_shu={ev_shu.direction:.10f}")
    rep.check(
        "P1-07b 同号重播幂等去重（不重复计权）+ 零权缺测被忽略",
        rep_rep.duplicated == 40 and rep_rep.added == 10
        and rep_rep.zero_missing == 10 and row_count == 50
        and ev_rep_v2.n_valid == 40
        and ev_rep_v2.total_weight == expected_w
        and ev_rep_v2.direction == ev_rep_v1.direction
        and ev_rep_v2.coherence == ev_rep_v1.coherence
        and err_rep <= ANGLE_TOL_DEG,
        f"重播计数 dup={rep_rep.duplicated} add={rep_rep.added} zero={rep_rep.zero_missing} "
        f"窗内行数={row_count} n_valid={ev_rep_v2.n_valid} "
        f"W={ev_rep_v2.total_weight:.12f} 期望fsum={expected_w:.12f} "
        f"标尺环差={err_rep:.2e}")

    # ---- 8. 单窗晚到补传修订：立即生效 + 旧版留底可查 ----------------------
    v1_angles = [116.0, 119.0, 121.0, 124.0, 118.0, 122.0, 120.0, 123.0]
    store.submit_records([Record(f"RV-{j}", 1040, a, 1.0)
                           for j, a in enumerate(v1_angles)], batch_id="P1-REV-V1")
    ev_rv1 = store.get_version(1040, 1).eval
    v2_angles = [58.0, 61.0, 59.0, 62.0, 57.0, 60.0, 61.0, 59.0]
    rep_rev = store.submit_records([Record(f"RV-{j}", 1040, a, 1.0)
                                    for j, a in enumerate(v2_angles)],
                                   batch_id="P1-REV-V2-LATE")
    ev_rv2 = store.latest_version(1040).eval
    versions = store.list_versions(1040)
    ref_v1 = reference_aggregate([(Decimal(str(a)), Decimal("1")) for a in v1_angles])
    ref_v2 = reference_aggregate([(Decimal(str(a)), Decimal("1")) for a in v2_angles])
    err_rv1 = circular_distance_deg(ev_rv1.direction, float(ref_v1["direction_deg"]))
    err_rv2 = circular_distance_deg(ev_rv2.direction, float(ref_v2["direction_deg"]))
    rep.check(
        "P1-08 单窗补传修订立即生效（v2≈60°）且旧版 v1≈120° 留底",
        rep_rev.corrected == 8 and len(versions) == 2
        and ev_rv2.verdict == VERDICT_RELIABLE
        and circular_distance_deg(ev_rv2.direction, 60.0) <= 1.0
        and err_rv2 <= ANGLE_TOL_DEG
        and err_rv1 <= ANGLE_TOL_DEG
        and circular_distance_deg(ev_rv1.direction, 120.0) <= 1.0
        and store.get_version(1040, 1).eval.direction == ev_rv1.direction,
        f"v1 φ={ev_rv1.direction:.6f}(标尺err={err_rv1:.2e})；"
        f"v2 φ={ev_rv2.direction:.6f}(标尺err={err_rv2:.2e})；版本数={len(versions)}")

    store.close()
