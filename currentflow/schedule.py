"""海区补测调度台：把已定稿窗口判定与航次额、禁航令联动成正式签派任务。

关键语义：
* ``evaluate(app_id)`` 只读当前最新定稿版本（或显式钉住 version_no），
  经纯函数 ``geometry.decide`` 给出落点：DISPATCHED / WAIT_QUOTA /
  WAIT_BAN / STOP_WINDOW，并写 decisions 流水；
* ``sign`` 仅在 DISPATCHED 时落 tasks 台账并按 ``(app_id, version_no)``
  幂等扣减航次额 —— 同一申请同一版次重复跑批绝不重复占额；
* 任务行保存当时窗口方向/ρ/判定/偏差与海区政策快照，
  旧任务可凭 task_id 或 (app_id, version_no) 回查当时依据；
* ``run_cycle_bulk`` 供 810k 规模整批调度：海区/额度/禁航一次性载入，
  任务与台账批量提交，单进程内顺序分配额度。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

from .geometry import (Decision, PolicyInput, WindowEval, decide)
from .store import Store, WindowVersion


@dataclass
class SignResult:
    decision: Decision
    task_id: Optional[str]
    created: bool           # 本次是否新建任务（False=幂等命中旧任务/未签派）
    task_row: Optional[object] = None


class Scheduler:
    def __init__(self, store: Store, now_provider=time.time):
        self.store = store
        self.now_provider = now_provider

    # ---- 单申请对照（验收第二部分的主角） ----------------------------------

    def _policy_for(self, area_row, ev: WindowEval, now: float) -> PolicyInput:
        ban = self.store.active_ban(area_row["area_id"], now)
        remaining = self.store.quota_remaining(area_row["area_id"], area_row["week_id"])
        return PolicyInput(
            eval=ev,
            normal_bearing=float(area_row["normal_bearing"]),
            anomaly_tol=float(area_row["anomaly_tol"]),
            quota_remaining=int(remaining),
            ban_active=ban is not None,
            ban_order_no=ban["order_no"] if ban else None,
            ban_reason=ban["reason"] if ban else None)

    def evaluate(self, app_id: str, version_no: Optional[int] = None,
                 now: Optional[float] = None, log: bool = True) -> tuple[Decision, WindowVersion]:
        """评估一份申请对某窗口版次（默认最新定稿）的当前签派落点。"""
        now = self.now_provider() if now is None else now
        app = self.store.get_application(app_id)
        if app is None:
            raise KeyError(f"未注册补测申请: {app_id}")
        wid = int(app["window_id"])
        if version_no is None:
            wv = self.store.latest_version(wid)
        else:
            wv = self.store.get_version(wid, int(version_no))
        if wv is None:
            raise KeyError(f"窗口 {wid} 没有任何定稿版本（指定 version={version_no}）")

        area = self.store.get_area(app["area_id"])
        if area is None:
            raise KeyError(f"申请 {app_id} 指向未注册海区 {app['area_id']}")

        policy = self._policy_for(area, wv.eval, now)
        decision = decide(policy)
        if log:
            self.store.record_decision(
                app_id, wv.version_no, decision.landing,
                decision.reason_code, decision.reason_text, now=now)
        return decision, wv

    def sign(self, app_id: str, version_no: Optional[int] = None,
             now: Optional[float] = None) -> SignResult:
        """评估并在可签派时正式落任务、扣额度；同一(申请,版次)幂等。

        幂等优先于当下政策：若该申请该版次已有正式任务（额度正是它
        此前占用的），重跑直接回旧任务，绝不重复占额；窗口修订到新版次
        后 idem 键变化，才按新结论重新判定。
        """
        now = self.now_provider() if now is None else now
        decision, wv = self.evaluate(app_id, version_no=version_no, now=now, log=True)

        app = self.store.get_application(app_id)
        area = self.store.get_area(app["area_id"])
        idem_key = f"{app_id}@{wv.version_no}"
        task_id = f"TASK-{app_id}-V{wv.version_no}"

        existing = self.store.conn.execute(
            "SELECT * FROM tasks WHERE idem_key=?", (idem_key,)).fetchone()
        if existing is not None:
            return SignResult(decision, existing["task_id"], False, existing)

        if not decision.dispatchable:
            return SignResult(decision, None, False, None)

        ban = self.store.active_ban(area["area_id"], now)
        remaining_after = self.store.quota_remaining(area["area_id"], area["week_id"]) - 1
        ev = wv.eval
        offset = ev.offset_from_normal(float(area["normal_bearing"]))
        conn = self.store.conn
        conn.execute("BEGIN")
        try:
            conn.execute(
                "INSERT INTO tasks(task_id,app_id,area_id,window_id,window_version_no,"
                "idem_key,state,reason_code,reason_text,dir_deg,coherence,verdict,"
                "offset_deg,normal_bearing,anomaly_tol,ban_id,ban_order,quota_remaining_after,"
                "created_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, app_id, area["area_id"], int(app["window_id"]), wv.version_no,
                 idem_key, "DISPATCHED", decision.reason_code, decision.reason_text,
                 ev.direction, ev.coherence, ev.verdict, offset,
                 float(area["normal_bearing"]), float(area["anomaly_tol"]),
                 ban["ban_id"] if ban else None,
                 ban["order_no"] if ban else None, remaining_after, now))
            # 扣减航次额：台账 -1，ref=task_id 使重跑/重试不会重复占额。
            conn.execute(
                "INSERT INTO quota_ledger(area_id,week_id,delta,kind,ref,note,ts) "
                "VALUES(?,?, -1, 'DISPATCH', ?, '签派任务占用航次额', ?)",
                (area["area_id"], area["week_id"], task_id, now))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        row = self.store.get_task(task_id)
        return SignResult(decision, task_id, True, row)

    # ---- 整批调度（规模验收路径） ------------------------------------------

    def run_cycle_bulk(self, app_ids: Optional[list[str]] = None,
                       evals: Optional[dict[int, WindowEval]] = None,
                       now: Optional[float] = None,
                       log_decisions: bool = False,
                       collect_results: bool = True):
        """对一批申请跑完整调度周期。

        ``evals`` 传入 ``Store.aggregate_all()`` 的实时汇总，避免再查版本表；
        不传则逐窗取最新定稿。额度在本周期内顺序分配，且与库内台账一致。

        ``collect_results=False`` 时走规模计时用的轻量路径：已签派的
        (申请,版次) 直接幂等计数，不构造上万 SignResult/Decision 对象，
        返回统计字典；验收第二边的对照场景使用默认的完整结果列表。
        """
        now = self.now_provider() if now is None else now
        conn = self.store.conn

        areas = {r["area_id"]: r for r in self.store.list_areas()}
        apps = {r["app_id"]: (r["area_id"], int(r["window_id"]))
                for r in conn.execute(
                    "SELECT app_id,area_id,window_id FROM applications").fetchall()}
        if app_ids is None:
            app_ids = sorted(apps.keys())

        # 各海区当前剩余额度（台账已含历史签派占用与人工核减）。
        remaining: dict[str, int] = {
            aid: self.store.quota_remaining(aid, a["week_id"]) for aid, a in areas.items()}

        # 当前生效禁航令（一次性载入）。
        bans: dict[str, object] = {}
        for r in conn.execute(
                "SELECT * FROM bans WHERE active=1 AND starts_at<=? AND ends_at>=?",
                (now, now)).fetchall():
            bans[r["area_id"]] = r

        existing_idem = {r["idem_key"]
                         for r in conn.execute("SELECT idem_key FROM tasks")}
        results: list[SignResult] = [] if collect_results else None
        task_rows: list[tuple] = []
        ledger_rows: list[tuple] = []
        decision_rows: list[tuple] = []
        new_idem: set[str] = set()
        stats = {"processed": 0, "created": 0, "idempotent": 0, "blocked": 0}

        for app_id in app_ids:
            stats["processed"] += 1
            app = apps.get(app_id)
            if app is None:
                raise KeyError(f"未注册补测申请: {app_id}")
            aid, wid = app
            area = areas.get(aid)
            if area is None:
                raise KeyError(f"申请 {app_id} 指向未注册海区 {aid}")
            if evals is not None and wid in evals:
                ev = evals[wid]
                version_no = self.store.latest_version_no(wid)
            else:
                wv = self.store.latest_version(wid)
                if wv is None:
                    raise KeyError(f"窗口 {wid} 无定稿版本")
                ev = wv.eval
                version_no = wv.version_no

            idem_key = f"{app_id}@{version_no}"
            task_id = f"TASK-{app_id}-V{version_no}"
            is_existing = idem_key in existing_idem or idem_key in new_idem

            # 规模轻量路径：幂等命中无需重建策略对象。
            if not collect_results and is_existing:
                stats["idempotent"] += 1
                continue

            ban = bans.get(aid)
            policy = PolicyInput(
                eval=ev, normal_bearing=float(area["normal_bearing"]),
                anomaly_tol=float(area["anomaly_tol"]),
                quota_remaining=remaining[aid],
                ban_active=ban is not None,
                ban_order_no=ban["order_no"] if ban else None,
                ban_reason=ban["reason"] if ban else None)
            decision = decide(policy)

            if log_decisions:
                decision_rows.append(
                    (app_id, version_no, decision.landing, decision.reason_code,
                     decision.reason_text, now))

            if idem_key in existing_idem:
                # 同一申请同一版次的正式任务已存在：幂等回查，不重建、不扣额。
                stats["idempotent"] += 1
                if collect_results:
                    results.append(SignResult(decision, task_id, False, None))
            elif idem_key in new_idem:
                stats["idempotent"] += 1
                if collect_results:
                    results.append(SignResult(decision, task_id, False, None))
            elif decision.dispatchable:
                offset = ev.offset_from_normal(float(area["normal_bearing"]))
                remaining_after = remaining[aid] - 1
                task_rows.append((
                    task_id, app_id, aid, wid, version_no, idem_key, "DISPATCHED",
                    decision.reason_code, decision.reason_text, ev.direction,
                    ev.coherence, ev.verdict, offset,
                    float(area["normal_bearing"]), float(area["anomaly_tol"]),
                    ban["ban_id"] if ban else None,
                    ban["order_no"] if ban else None, remaining_after, now))
                ledger_rows.append((aid, area["week_id"], -1, "DISPATCH", task_id,
                                    "整批调度签派占用航次额", now))
                new_idem.add(idem_key)
                remaining[aid] = remaining_after
                stats["created"] += 1
                if collect_results:
                    results.append(SignResult(decision, task_id, True, None))
            else:
                # 窗口依据不成立 / 禁航 / 额度不足：本轮不产生任务，落点为候补或停派。
                stats["blocked"] += 1
                if collect_results:
                    results.append(SignResult(decision, None, False, None))

        if task_rows:
            conn.execute("BEGIN")
            try:
                conn.executemany(
                    "INSERT INTO tasks(task_id,app_id,area_id,window_id,window_version_no,"
                    "idem_key,state,reason_code,reason_text,dir_deg,coherence,verdict,"
                    "offset_deg,normal_bearing,anomaly_tol,ban_id,ban_order,quota_remaining_after,"
                    "created_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    task_rows)
                conn.executemany(
                    "INSERT INTO quota_ledger(area_id,week_id,delta,kind,ref,note,ts) "
                    "VALUES(?,?,?,?,?,?,?)", ledger_rows)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        if decision_rows:
            conn.executemany(
                "INSERT INTO decisions(app_id,window_version_no,landing,reason_code,"
                "reason_text,ts) VALUES(?,?,?,?,?,?)", decision_rows)
            conn.commit()
        return results if collect_results else stats

    # ---- 历史翻查 ----------------------------------------------------------

    def task_basis(self, task_id: str) -> Optional[dict]:
        """凭任务编号回查当时依据（任务行本身即不可变快照）。"""
        row = self.store.get_task(task_id)
        return dict(row) if row is not None else None

    def task_basis_by_app_version(self, app_id: str, version_no: int) -> Optional[dict]:
        row = self.store.find_task_for_app_version(app_id, version_no)
        return dict(row) if row is not None else None
