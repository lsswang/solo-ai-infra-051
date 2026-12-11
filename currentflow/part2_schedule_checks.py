"""验收第二边 · 海区补测调度台。

同一套申请对照三种单侧条件切换：
A. 只改窗口读数（可靠异常 -> 正常域 / -> 不可靠），签派落点翻转；
B. 窗口结论不动，只把海区周航次额扣完 -> 候补并载明事由；
C. 窗口结论不动，只拉响临时禁航令 -> 候补并载明事由；
另验证其他开放海区合规窗继续获派、重复跑批不重复占额、
旧任务凭编号与窗口版次回查当时依据。
"""

from __future__ import annotations

from dataclasses import replace

from .drill_common import CheckReport
from .geometry import (
    LANDING_DISPATCHED, LANDING_STOP_WINDOW, LANDING_WAIT_BAN, LANDING_WAIT_QUOTA,
    PolicyInput, decide,
)
from .schedule import Scheduler
from .store import Record, Store

NOW = 1_800_000_000.0
WK = "2026-W50"


def _window(store: Store, wid: int, records: list[tuple], prefix: str,
            batch: str) -> None:
    store.submit_records(
        [Record(f"{prefix}-{j}", wid, a, w) for j, (a, w) in enumerate(records)],
        batch_id=batch, now=NOW)


def _cluster(center: float, spread: float = 3.0, n: int = 6,
             weight: float = 1.0) -> list[tuple[float, float]]:
    offsets = [-spread, -spread * 0.5, 0.0, spread * 0.5, spread, spread * 0.25]
    return [(center + offsets[j % len(offsets)], weight) for j in range(n)]


def run_part2(rep: CheckReport) -> None:
    rep.section("第二边 · 补测排程（额度 / 禁航 / 单侧切换 / 幂等 / 历史翻查）")
    st = Store(":memory:")
    sch = Scheduler(st, now_provider=lambda: NOW)

    # 海区政策：常态方向 + 异常容差 + 本周航次额。
    st.register_area("SEA-FLIP", "翻转对照海区(常态正北)", 0.0, 30.0, 5, WK)
    st.register_area("SEA-Q", "额度耗尽海区", 90.0, 30.0, 2, WK)
    st.register_area("SEA-QZ", "人工核减海区", 90.0, 30.0, 5, WK)
    st.register_area("SEA-BAN", "禁航演练海区", 180.0, 30.0, 10, WK)
    st.register_area("SEA-OK", "开放合规海区", 270.0, 30.0, 100, WK)

    # ============ A. 同一份申请 APP-FLIP：只改窗口读数，落点翻转 ============
    wid_flip = 2001
    st.register_window(wid_flip, "SEA-FLIP")
    # v1：围绕 120° 的可靠异常流向（相对常态正北偏差 120° > 30°）。
    _window(st, wid_flip,
            [(116, 1), (119, 1), (121, 1), (124, 1), (118, 1), (122, 1),
             (120, 1), (123, 1)], "FLIP", "FLIP-V1")
    st.register_application("APP-FLIP", "SEA-FLIP", wid_flip,
                            note="同一份对照申请", now=NOW)

    sr1 = sch.sign("APP-FLIP", now=NOW)
    rep.check("P2-01 初始可靠异常窗 + 开放额度 -> 正式签派并占用 1 额",
              sr1.created and sr1.task_id == "TASK-APP-FLIP-V1"
              and sr1.decision.landing == LANDING_DISPATCHED
              and st.quota_remaining("SEA-FLIP", WK) == 4,
              f"task={sr1.task_id} landing={sr1.decision.landing} "
              f"剩余额={st.quota_remaining('SEA-FLIP', WK)}")

    basis1 = sch.task_basis("TASK-APP-FLIP-V1")
    rep.check("P2-02 旧任务凭编号可查当时依据（v1 流向≈120° 快照冻结）",
              basis1 is not None and basis1["window_version_no"] == 1
              and abs(basis1["dir_deg"] - 120.0) < 1.0
              and basis1["verdict"] == "RELIABLE",
              f"dir={basis1['dir_deg'] if basis1 else None:.4f} "
              f"ver={basis1['window_version_no'] if basis1 else None}")

    # A1 修订为跨正北对称的正常域读数（φ≈0，偏差≈0 ≤ 30°）。
    _window(st, wid_flip,
             [(358.0, 1), (359.0, 1), (0.0, 1), (1.0, 1), (2.0, 1),
              (358.5, 1), (1.5, 1), (0.5, 1)], "FLIP", "FLIP-V2-NORMAL")
    d2, wv2 = sch.evaluate("APP-FLIP", now=NOW)
    rep.check("P2-03 仅改读数使窗口回归正常域 -> 同一申请落点翻转为不予签派",
              d2.landing == LANDING_STOP_WINDOW and d2.reason_code == "NORMAL_DOMAIN"
              and wv2.version_no == 2 and "正常域" in d2.reason_text
              and st.get_task("TASK-APP-FLIP-V2") is None
              and st.count_tasks("SEA-FLIP") == 1,
              f"landing={d2.landing}/{d2.reason_code} v={wv2.version_no} "
              f"φ={wv2.eval.direction:.4f} | {d2.reason_text[:60]}")

    # A2 再修订为完全反向抵消 -> 不可靠，严禁方向。
    _window(st, wid_flip,
            [(0.0, 1)] * 4 + [(180.0, 1)] * 4, "FLIP", "FLIP-V3-CANCEL")
    d3, wv3 = sch.evaluate("APP-FLIP", now=NOW)
    rep.check("P2-04 仅改读数使窗口跌入完全反向不可靠 -> 落点再次翻转且无方向",
              d3.landing == LANDING_STOP_WINDOW and d3.reason_code == "UNRELIABLE"
              and wv3.eval.direction is None and wv3.version_no == 3
              and "不可靠" in d3.reason_text,
              f"landing={d3.landing}/{d3.reason_code} ρ={wv3.eval.coherence:.2e}")

    # 旧任务依据不受后续修订影响。
    basis1b = sch.task_basis_by_app_version("APP-FLIP", 1)
    latest_decision = st.latest_decision("APP-FLIP")
    rep.check("P2-05 窗口历经 v2/v3 后，v1 旧任务依据仍可按(申请,版次)回查",
              basis1b is not None and basis1b["task_id"] == "TASK-APP-FLIP-V1"
              and abs(basis1b["dir_deg"] - 120.0) < 1.0
              and latest_decision["landing"] == LANDING_STOP_WINDOW,
              f"旧任务 dir={basis1b['dir_deg']:.4f}；申请最新落点="
              f"{latest_decision['landing']}")

    # ============ B. 额度扣完：同海区合规窗转入候补，重复跑不占额 ============
    for wid, app in ((2011, "APP-Q1"), (2012, "APP-Q2"), (2013, "APP-Q3")):
        st.register_window(wid, "SEA-Q")
        _window(st, wid, _cluster(0.0, 3.0, 6), f"Q{wid}", f"Q-{wid}-V1")
        st.register_application(app, "SEA-Q", wid, now=NOW)

    q_apps = ["APP-Q1", "APP-Q2", "APP-Q3"]
    q_results = sch.run_cycle_bulk(app_ids=q_apps, now=NOW)
    qmap = dict(zip(q_apps, q_results))
    rep.check("P2-06 额度=2 时两个合规窗获派、第三个申请转入候补并载明事由",
              qmap["APP-Q1"].created and qmap["APP-Q2"].created
              and qmap["APP-Q3"].decision.landing == LANDING_WAIT_QUOTA
              and "航次额" in qmap["APP-Q3"].decision.reason_text
              and st.quota_remaining("SEA-Q", WK) == 0
              and st.count_tasks("SEA-Q") == 2,
              f"Q1={qmap['APP-Q1'].task_id} Q2={qmap['APP-Q2'].task_id} "
              f"Q3={qmap['APP-Q3'].decision.reason_code} 剩余="
              f"{st.quota_remaining('SEA-Q', WK)}")

    # 再跑同一批：幂等，不重复占额。
    q_results2 = sch.run_cycle_bulk(
        app_ids=q_apps, now=NOW)
    qmap2 = dict(zip(q_apps, q_results2))
    dispatch_ledger_q = st.conn.execute(
        "SELECT COUNT(*) c FROM quota_ledger WHERE area_id='SEA-Q' AND kind='DISPATCH'"
    ).fetchone()["c"]
    rep.check("P2-07 同一版次重复调度幂等：任务不重建、额度不重复扣",
              not qmap2["APP-Q1"].created and not qmap2["APP-Q2"].created
              and qmap2["APP-Q1"].task_id == qmap["APP-Q1"].task_id
              and st.count_tasks("SEA-Q") == 2 and dispatch_ledger_q == 2
              and st.ledger_sum("SEA-Q", WK) == -2
              and qmap2["APP-Q3"].decision.landing == LANDING_WAIT_QUOTA,
              f"Q1created={qmap2['APP-Q1'].created} 台账DISPATCH行={dispatch_ledger_q} "
              f"额度台账合计={st.ledger_sum('SEA-Q', WK)}")

    # 人工把 SEA-QZ 的 5 额扣完：先有一份已签派申请，再核减 4，新申请候补。
    st.register_window(2021, "SEA-QZ")
    _window(st, 2021, _cluster(200.0, 4.0, 6), "QZ1", "QZ1-V1")
    st.register_application("APP-QZ", "SEA-QZ", 2021, now=NOW)
    sz1 = sch.sign("APP-QZ", now=NOW)
    rem_after_dispatch = st.quota_remaining("SEA-QZ", WK)
    rem_after_cut = st.adjust_quota("SEA-QZ", -4, note="本周航次额临时核减4艘", now=NOW)
    st.register_window(2022, "SEA-QZ")
    _window(st, 2022, _cluster(210.0, 4.0, 6), "QZ2", "QZ2-V1")
    st.register_application("APP-QZ2", "SEA-QZ", 2022, now=NOW)
    d_qz2, _ = sch.evaluate("APP-QZ2", now=NOW)
    old_qz = sch.task_basis_by_app_version("APP-QZ", 1)
    rep.check("P2-08 窗口结论不动、仅人工扣完航次额 -> 新申请候补载明核减事由，"
              "旧签派任务仍可查",
              sz1.created and rem_after_dispatch == 4 and rem_after_cut == 0
              and d_qz2.landing == LANDING_WAIT_QUOTA
              and "航次额" in d_qz2.reason_text
              and old_qz is not None and old_qz["quota_remaining_after"] == 4,
              f"签派后剩余={rem_after_dispatch} 核减后={rem_after_cut} "
              f"QZ2落点={d_qz2.landing}；旧任务快照剩余after="
              f"{old_qz['quota_remaining_after'] if old_qz else None}")

    # ============ C. 禁航令阻断（窗口结论不动），解除后可签派 ===============
    st.register_window(2031, "SEA-BAN")
    _window(st, 2031, _cluster(0.0, 3.0, 6), "BAN1", "BAN1-V1")
    st.register_application("APP-BAN1", "SEA-BAN", 2031, now=NOW)
    sb1 = sch.sign("APP-BAN1", now=NOW)  # 禁航令下达前先合规签派一份
    st.issue_ban("BAN-2026W50-01", "SEA-BAN", "禁航令〔2026〕第07号",
                 "海区军事演习，禁止一切科考船进入", NOW - 3600, NOW + 86400)

    st.register_window(2032, "SEA-BAN")
    _window(st, 2032, _cluster(5.0, 3.0, 6), "BAN2", "BAN2-V1")
    st.register_application("APP-BAN2", "SEA-BAN", 2032, now=NOW)
    d_ban, wv_ban2 = sch.evaluate("APP-BAN2", now=NOW)
    rep.check("P2-09 仅拉响生效禁航令（窗口仍可靠异常）-> 申请候补并载明令号事由",
              sb1.created and d_ban.landing == LANDING_WAIT_BAN
              and d_ban.reason_code == "BAN_ACTIVE"
              and "禁航令〔2026〕第07号" in d_ban.reason_text
              and "军事演习" in d_ban.reason_text
              and st.active_ban("SEA-BAN", NOW) is not None,
              f"BAN1任务={sb1.task_id}；BAN2落点={d_ban.landing} | "
              f"{d_ban.reason_text[:70]}")

    # 解除禁航后同一申请立即可以签派。
    st.lift_ban("BAN-2026W50-01", now=NOW + 7200)
    sb2 = sch.sign("APP-BAN2", now=NOW + 7200)
    rep.check("P2-10 禁航解除后同一申请正常签派（阻断是条件驱动而非永久否决）",
              sb2.created and sb2.task_id == "TASK-APP-BAN2-V1"
              and sb2.decision.landing == LANDING_DISPATCHED,
              f"task={sb2.task_id} created={sb2.created}")

    # ============ 单侧条件切换矩阵：同一 Eval，一次只改一个条件 =============
    ev_open = st.latest_version(2032).eval          # 可靠异常（≈5°，常态180，偏差≈175）
    ev_unrel = st.latest_version(2001).eval          # v3 不可靠
    ev_normal = st.get_version(2001, 2).eval       # v2 正常域
    p0 = PolicyInput(eval=ev_open, normal_bearing=180.0, anomaly_tol=30.0,
                     quota_remaining=5, ban_active=False)
    d_open = decide(p0)
    d_q = decide(replace(p0, quota_remaining=0))
    d_b = decide(replace(p0, ban_active=True, ban_order_no="BAN-X", ban_reason="演练"))
    d_u = decide(replace(p0, eval=ev_unrel))
    # 正常域样本来自 SEA-FLIP（常态正北 0°、容差 30°），需连同其海区政策一起切换。
    d_n = decide(replace(p0, eval=ev_normal, normal_bearing=0.0, anomaly_tol=30.0))
    matrix_ok = (
        d_open.landing == LANDING_DISPATCHED
        and d_q.landing == LANDING_WAIT_QUOTA and d_q.reason_code == "QUOTA_EXHAUSTED"
        and d_b.landing == LANDING_WAIT_BAN and d_b.reason_code == "BAN_ACTIVE"
        and d_u.landing == LANDING_STOP_WINDOW and d_u.reason_code == "UNRELIABLE"
        and d_n.landing == LANDING_STOP_WINDOW and d_n.reason_code == "NORMAL_DOMAIN")
    rep.check("P2-11 纯策略矩阵：同一窗口依据下单侧切换额度/禁航/判定，落点逐一翻转",
              matrix_ok,
              f"open={d_open.landing} | quota0={d_q.landing} | ban={d_b.landing} | "
              f"unreliable={d_u.reason_code} | normal={d_n.reason_code}")

    # ============ 其他开放海区合规窗继续获派，且不串占额度 ==================
    st.register_window(2041, "SEA-OK")
    _window(st, 2041, _cluster(90.0, 3.0, 6), "OK1", "OK1-V1")   # 常态270，偏差180
    st.register_application("APP-OK1", "SEA-OK", 2041, now=NOW)
    st.register_window(2042, "SEA-OK")
    _window(st, 2042, _cluster(2.0, 3.0, 6), "OK2", "OK2-V1")    # 偏差≈88
    st.register_application("APP-OK2", "SEA-OK", 2042, now=NOW)

    all_apps = ["APP-FLIP", "APP-Q1", "APP-Q2", "APP-Q3", "APP-QZ", "APP-QZ2",
                "APP-BAN1", "APP-BAN2", "APP-OK1", "APP-OK2"]
    board1 = sch.run_cycle_bulk(app_ids=all_apps, now=NOW + 1000, log_decisions=True)
    board_map = dict(zip(all_apps, board1))
    board2 = sch.run_cycle_bulk(app_ids=all_apps, now=NOW + 2000)

    total_tasks = st.count_tasks()
    dispatch_rows = st.conn.execute(
        "SELECT COUNT(*) c FROM quota_ledger WHERE kind='DISPATCH'").fetchone()["c"]
    ok_tasks = st.count_tasks("SEA-OK")
    ok_ledger = st.ledger_sum("SEA-OK", WK)
    # 任务清单：FLIP-v1, Q1, Q2, QZ, BAN1, BAN2, OK1, OK2 = 8
    rep.check(
        "P2-12 全台并跑：开放海区 OK1/OK2 获派，阻断海区不牵连，总额度账各自独立",
        board_map["APP-OK1"].created and board_map["APP-OK2"].created
        and board_map["APP-OK1"].task_id == "TASK-APP-OK1-V1"
        and board_map["APP-OK2"].task_id == "TASK-APP-OK2-V1"
        and ok_tasks == 2 and ok_ledger == -2
        and st.quota_remaining("SEA-OK", WK) == 98
        and st.quota_remaining("SEA-Q", WK) == 0
        and st.quota_remaining("SEA-QZ", WK) == 0
        and st.quota_remaining("SEA-FLIP", WK) == 4
        and st.quota_remaining("SEA-BAN", WK) == 8,
        f"SEA-OK任务={ok_tasks} 台账合计={ok_ledger} 剩余={st.quota_remaining('SEA-OK', WK)}；"
        f"各区剩余 FLIP/Q/QZ/BAN="
        f"{st.quota_remaining('SEA-FLIP', WK)}/"
        f"{st.quota_remaining('SEA-Q', WK)}/"
        f"{st.quota_remaining('SEA-QZ', WK)}/"
        f"{st.quota_remaining('SEA-BAN', WK)}")

    rep.check(
        "P2-13 全台再跑一遍：任务总数与 DISPATCH 台账行数均不增长（全局不重复占额）",
        total_tasks == 8 and dispatch_rows == 8
        and st.count_tasks() == 8
        and st.conn.execute(
            "SELECT COUNT(*) c FROM quota_ledger WHERE kind='DISPATCH'").fetchone()["c"] == 8
        and all(not r.created for r in board2 if r.task_id is not None),
        f"任务总数={st.count_tasks()}（首轮后={total_tasks}） DISPATCH台账={dispatch_rows}")

    # 历史翻查：OK 任务与 FLIP 旧版依据逐字段可查。
    ok1_basis = sch.task_basis("TASK-APP-OK1-V1")
    flip_task = sch.task_basis_by_app_version("APP-FLIP", 1)
    rep.check(
        "P2-14 历史翻查到位：任务编号/申请+版次均可取回当时方向、ρ、判定与政策快照",
        ok1_basis is not None and abs(ok1_basis["dir_deg"] - 90.0) < 2.0
        and ok1_basis["normal_bearing"] == 270.0
        and ok1_basis["anomaly_tol"] == 30.0
        and flip_task is not None and flip_task["window_version_no"] == 1
        and flip_task["reason_code"] == "DISPATCH",
        f"OK1 dir={ok1_basis['dir_deg'] if ok1_basis else None:.3f} "
        f"policy=({ok1_basis['normal_bearing'] if ok1_basis else None},"
        f"{ok1_basis['anomaly_tol'] if ok1_basis else None})；"
        f"FLIP旧任务状态={flip_task['state'] if flip_task else None}")

    st.close()
