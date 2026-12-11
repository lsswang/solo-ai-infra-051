"""按窗紧凑留存原始读数的 SQLite 存储路线。

选型理由（对应任务中的两条架构路线）：
* 不做各窗常驻增量矢量累计，而是原样紧凑保存每条读数（obs 表），
  修订某窗时只重扫该窗全部读数并用 fsum 重算 —— 常驻占用低、
  求和无反复增删的浮点消去漂移；
* 观测号 ``obs_id`` 为主键 + ``ON CONFLICT``/先查后写实现精确去重，
  重播同一观测号（载荷相同）幂等忽略，载荷不同则按更正更新；
* 每次“有效修订”追加一条不可变 ``window_versions``（含方向、ρ、
  判定、内容指纹），旧版永久留底，任务凭 (app_id, version_no)
  可回查当时依据。

810k 行规模下的内存纪律：批量写入按块生成/绑定，不全量物化记录列表；
全量汇总用覆盖索引流式扫描、逐窗分组结算。
"""

from __future__ import annotations

import hashlib
import math
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator, Optional, Sequence

from .geometry import (
    RELIABLE_RHO_MIN, WindowEval, aggregate_pairs, aggregate_terms,
)

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA temp_store=MEMORY;
PRAGMA cache_size=-8000;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS areas (
    area_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    normal_bearing REAL NOT NULL,
    anomaly_tol REAL NOT NULL,
    quota_total INTEGER NOT NULL,
    week_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bans (
    ban_id TEXT PRIMARY KEY,
    area_id TEXT NOT NULL REFERENCES areas(area_id),
    order_no TEXT NOT NULL,
    reason TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    starts_at REAL NOT NULL,
    ends_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS windows (
    window_id INTEGER PRIMARY KEY,
    area_id TEXT REFERENCES areas(area_id),
    latest_version_no INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS obs (
    obs_id TEXT PRIMARY KEY,
    window_id INTEGER NOT NULL,
    angle_deg REAL NOT NULL,
    weight REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_obs_window ON obs(window_id);
-- 覆盖索引：全量汇总的 (window_id, weight, angle_deg) 扫描可仅走索引。
CREATE INDEX IF NOT EXISTS idx_obs_window_cov ON obs(window_id, weight, angle_deg);
CREATE TABLE IF NOT EXISTS window_versions (
    version_id INTEGER PRIMARY KEY AUTOINCREMENT,
    window_id INTEGER NOT NULL,
    version_no INTEGER NOT NULL,
    batch_id TEXT,
    n_records INTEGER NOT NULL,
    n_valid INTEGER NOT NULL,
    total_weight REAL NOT NULL,
    east REAL NOT NULL,
    north REAL NOT NULL,
    resultant REAL NOT NULL,
    coherence REAL NOT NULL,
    direction REAL,
    verdict TEXT NOT NULL,
    reason TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    created_ts REAL NOT NULL,
    UNIQUE(window_id, version_no)
);
CREATE TABLE IF NOT EXISTS applications (
    app_id TEXT PRIMARY KEY,
    area_id TEXT NOT NULL,
    window_id INTEGER NOT NULL,
    note TEXT,
    created_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS quota_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    area_id TEXT NOT NULL,
    week_id TEXT NOT NULL,
    delta INTEGER NOT NULL,
    kind TEXT NOT NULL,
    ref TEXT UNIQUE,
    note TEXT,
    ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    app_id TEXT NOT NULL,
    area_id TEXT NOT NULL,
    window_id INTEGER NOT NULL,
    window_version_no INTEGER NOT NULL,
    idem_key TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    reason_text TEXT NOT NULL,
    dir_deg REAL,
    coherence REAL,
    verdict TEXT NOT NULL,
    offset_deg REAL,
    normal_bearing REAL NOT NULL,
    anomaly_tol REAL NOT NULL,
    ban_id TEXT,
    ban_order TEXT,
    quota_remaining_after INTEGER,
    created_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    app_id TEXT NOT NULL,
    window_version_no INTEGER,
    landing TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    reason_text TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decisions_app ON decisions(app_id, id);
CREATE INDEX IF NOT EXISTS idx_tasks_appver ON tasks(app_id, window_version_no);
CREATE INDEX IF NOT EXISTS idx_ledger_area ON quota_ledger(area_id, week_id);
CREATE INDEX IF NOT EXISTS idx_bans_area ON bans(area_id, active);
"""


@dataclass(frozen=True)
class Record:
    """一笔合法/缺测观测。weight=0 表示零权缺测。"""

    obs_id: object
    window_id: int
    angle_deg: float
    weight: float = 1.0


@dataclass
class IngestReport:
    added: int = 0
    duplicated: int = 0
    corrected: int = 0
    zero_missing: int = 0
    dirty_windows: list[int] = None
    versions: list["WindowVersion"] = None

    def __post_init__(self):
        if self.dirty_windows is None:
            self.dirty_windows = []
        if self.versions is None:
            self.versions = []

    @property
    def changed(self) -> bool:
        return self.added + self.corrected > 0


@dataclass(frozen=True)
class WindowVersion:
    window_id: int
    version_no: int
    batch_id: Optional[str]
    eval: WindowEval
    content_hash: str
    created_ts: float

    @property
    def task_basis(self) -> dict:
        d = self.eval.basis_snapshot()
        d["version_no"] = self.version_no
        d["content_hash"] = self.content_hash
        return d


def _content_hash(rows: Sequence[tuple]) -> str:
    """对窗内全部读数（按观测号排序）取指纹；任何读数更正都会改变。"""
    h = hashlib.sha256()
    for oid, angle, weight in rows:
        h.update(f"{oid}\t{repr(float(angle))}\t{repr(float(weight))}\n".encode("utf-8"))
    return h.hexdigest()


class Store:
    def __init__(self, path: str = ":memory:"):
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self._seq = 0

    def close(self) -> None:
        self.conn.close()

    def checkpoint(self, truncate: bool = True) -> None:
        """把 WAL 合并回主库；规模阶段间调用以控制 WAL 体积与缓存压力。"""
        mode = "TRUNCATE" if truncate else "PASSIVE"
        try:
            self.conn.execute(f"PRAGMA wal_checkpoint({mode})")
            self.conn.commit()
        except sqlite3.DatabaseError:
            pass

    # ---- 基础注册 ---------------------------------------------------------

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        self.conn.commit()

    def register_area(self, area_id: str, name: str, normal_bearing: float,
                      anomaly_tol: float, quota_total: int, week_id: str = "2026-W50") -> None:
        self.conn.execute(
            "INSERT INTO areas(area_id,name,normal_bearing,anomaly_tol,quota_total,week_id) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(area_id) DO UPDATE SET "
            "name=excluded.name, normal_bearing=excluded.normal_bearing, "
            "anomaly_tol=excluded.anomaly_tol, quota_total=excluded.quota_total, "
            "week_id=excluded.week_id",
            (area_id, name, float(normal_bearing), float(anomaly_tol),
             int(quota_total), week_id))
        self.conn.commit()

    def register_window(self, window_id: int, area_id: Optional[str] = None) -> None:
        self.conn.execute(
            "INSERT INTO windows(window_id,area_id,latest_version_no) VALUES(?,?,0) "
            "ON CONFLICT(window_id) DO UPDATE SET area_id=COALESCE(excluded.area_id, windows.area_id)",
            (int(window_id), area_id))
        self.conn.commit()

    def bulk_register_windows(self, window_area: Iterable[tuple[int, Optional[str]]]) -> None:
        self.conn.execute("BEGIN")
        self.conn.executemany(
            "INSERT INTO windows(window_id,area_id,latest_version_no) VALUES(?,?,0) "
            "ON CONFLICT(window_id) DO UPDATE SET area_id=COALESCE(excluded.area_id, windows.area_id)",
            list(window_area))
        self.conn.commit()

    def register_application(self, app_id: str, area_id: str, window_id: int,
                              note: str = "", now: Optional[float] = None) -> None:
        self.conn.execute(
            "INSERT INTO applications(app_id,area_id,window_id,note,created_ts) "
            "VALUES(?,?,?,?,?) ON CONFLICT(app_id) DO UPDATE SET note=excluded.note",
            (app_id, area_id, int(window_id), note, now if now is not None else time.time()))
        self.conn.commit()

    def bulk_register_applications(self, apps: Iterable[tuple[str, str, int, str]]) -> None:
        """批量注册 ``(app_id, area_id, window_id, note)``，单事务。"""
        self.conn.execute("BEGIN")
        self.conn.executemany(
            "INSERT INTO applications(app_id,area_id,window_id,note,created_ts) "
            "VALUES(?,?,?,?,?) ON CONFLICT(app_id) DO UPDATE SET note=excluded.note",
            [(aid, area, wid, note, time.time()) for aid, area, wid, note in apps])
        self.conn.commit()

    # ---- 大批量紧凑装载（预热用，不走逐条查重） -----------------------------

    def bulk_load(self, records: Iterable[tuple], chunk_size: int = 5000) -> int:
        """高速装载 ``(obs_id, window_id, angle_deg, weight)`` 元组流。

        调用方负责保证 obs_id 唯一（合成数据稠密编号）。按块绑定，
        不把 810k 条记录物化成一个大列表。返回写入条数。
        """
        self.conn.execute("BEGIN")
        total = 0
        chunk: list[tuple] = []
        for rec in records:
            chunk.append(rec)
            if len(chunk) >= chunk_size:
                self.conn.executemany(
                    "INSERT INTO obs(obs_id,window_id,angle_deg,weight) VALUES(?,?,?,?)",
                    chunk)
                total += len(chunk)
                chunk.clear()
        if chunk:
            self.conn.executemany(
                "INSERT INTO obs(obs_id,window_id,angle_deg,weight) VALUES(?,?,?,?)", chunk)
            total += len(chunk)
        self.conn.commit()
        return total

    # ---- 通用摄入：精确去重 + 更正 + 零权缺测 ------------------------------

    def submit_records(self, records: Iterable[Record | tuple],
                       batch_id: Optional[str] = None,
                       now: Optional[float] = None,
                       finalize: bool = True) -> IngestReport:
        """摄入一个补传批次；重播同号同载荷计为重复，同号异载荷计为更正。

        摄入后对所有受影响窗立即重扫定稿（追加新版本），保证“晚到补传
        立刻生效”。返回逐项计数与新定稿版本。
        """
        rep = IngestReport()
        now = time.time() if now is None else now
        if batch_id is None:
            self._seq += 1
            batch_id = f"BATCH-{int(now * 1000)}-{self._seq}"

        self.conn.execute("BEGIN")
        dirty: set[int] = set()
        for rec in records:
            if isinstance(rec, Record):
                oid, wid, ang, w = rec.obs_id, rec.window_id, rec.angle_deg, rec.weight
            else:
                oid, wid, ang, w = rec
            oid_s = str(oid)
            wid = int(wid)
            ang_f = float(ang)
            w_f = float(w)
            if w_f <= 0.0 or not math.isfinite(w_f):
                rep.zero_missing += 1

            row = self.conn.execute(
                "SELECT window_id,angle_deg,weight FROM obs WHERE obs_id=?",
                (oid_s,)).fetchone()
            if row is None:
                self.conn.execute(
                    "INSERT INTO obs(obs_id,window_id,angle_deg,weight) VALUES(?,?,?,?)",
                    (oid_s, wid, ang_f, w_f))
                rep.added += 1
                dirty.add(wid)
            elif (int(row["window_id"]) == wid
                  and float(row["angle_deg"]) == ang_f
                  and float(row["weight"]) == w_f):
                rep.duplicated += 1  # 同一观测号重播且载荷一致：幂等忽略
            else:
                old_wid = int(row["window_id"])
                self.conn.execute(
                    "UPDATE obs SET window_id=?,angle_deg=?,weight=? WHERE obs_id=?",
                    (wid, ang_f, w_f, oid_s))
                rep.corrected += 1
                dirty.add(old_wid)
                dirty.add(wid)
        self.conn.commit()

        rep.dirty_windows = sorted(dirty)
        if finalize:
            for wid in rep.dirty_windows:
                rep.versions.append(self.finalize_window(wid, batch_id=batch_id, now=now))
        return rep

    # ---- 单窗重扫与版本定稿 -----------------------------------------------

    def _fetch_window_rows(self, window_id: int) -> list[tuple]:
        return [(r["obs_id"], r["angle_deg"], r["weight"])
                for r in self.conn.execute(
                    "SELECT obs_id,angle_deg,weight FROM obs WHERE window_id=? "
                    "ORDER BY obs_id", (int(window_id),)).fetchall()]

    def finalize_window(self, window_id: int, batch_id: Optional[str] = None,
                        now: Optional[float] = None) -> WindowVersion:
        """从原始读数完整重扫单窗，计算评估并追加不可变版本。"""
        now = time.time() if now is None else now
        wid = int(window_id)
        rows = self._fetch_window_rows(wid)
        ev = aggregate_pairs(((a, w) for _oid, a, w in rows),
                             window_id=wid, n_records=len(rows))
        chash = _content_hash(rows)
        row = self.conn.execute(
            "SELECT COALESCE(MAX(version_no),0) AS v FROM window_versions WHERE window_id=?",
            (wid,)).fetchone()
        version_no = int(row["v"]) + 1

        self.conn.execute(
            "INSERT INTO window_versions(window_id,version_no,batch_id,n_records,"
            "n_valid,total_weight,east,north,resultant,coherence,direction,verdict,"
            "reason,content_hash,created_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (wid, version_no, batch_id, ev.n_records, ev.n_valid, ev.total_weight,
             ev.east, ev.north, ev.resultant, ev.coherence, ev.direction,
             ev.verdict, ev.reason, chash, now))
        self.conn.execute(
            "INSERT INTO windows(window_id,area_id,latest_version_no) VALUES(?,?,?) "
            "ON CONFLICT(window_id) DO UPDATE SET latest_version_no=excluded.latest_version_no",
            (wid, None, version_no))
        self.conn.commit()
        return WindowVersion(wid, version_no, batch_id, ev, chash, now)

    def finalize_all(self, batch_id: str = "BULK-V1") -> dict[int, WindowVersion]:
        """对 windows 表中全部时窗逐窗重扫定稿（预热/整批汇总用）。"""
        wids = [r["window_id"] for r in self.conn.execute(
            "SELECT window_id FROM windows ORDER BY window_id").fetchall()]
        out: dict[int, WindowVersion] = {}
        for wid in wids:
            out[wid] = self.finalize_window(wid, batch_id=batch_id)
        return out

    def aggregate_all(self) -> dict[int, WindowEval]:
        """整批汇总：覆盖索引流式扫描 + 逐窗 fsum 结算，返回最新评估映射。

        不写库；这是验收中被反复计时的“整批汇总”路径，也是无漂移重算标尺。
        """
        out: dict[int, WindowEval] = {}
        cur_wid: Optional[int] = None
        e_terms: list[float] = []
        n_terms: list[float] = []
        w_terms: list[float] = []
        n_records = 0

        cur = self.conn.execute(
            "SELECT window_id,angle_deg,weight FROM obs "
            "WHERE weight > 0 ORDER BY window_id")
        for wid, ang, w in cur:
            wid = int(wid)
            if wid != cur_wid:
                if cur_wid is not None:
                    out[cur_wid] = _settle(cur_wid, n_records, e_terms, n_terms, w_terms)
                cur_wid = wid
                e_terms, n_terms, w_terms = [], [], []
                n_records = 0
            n_records += 1  # 仅统计正权行；零权行不在扫描结果中
            a = float(ang) % 360.0
            rad = math.radians(a)
            wf = float(w)
            e_terms.append(wf * math.sin(rad))
            n_terms.append(wf * math.cos(rad))
            w_terms.append(wf)
        if cur_wid is not None:
            out[cur_wid] = _settle(cur_wid, n_records, e_terms, n_terms, w_terms)
        return out

    # ---- 查询 / 审计 -------------------------------------------------------

    def latest_version(self, window_id: int) -> Optional[WindowVersion]:
        row = self.conn.execute(
            "SELECT * FROM window_versions WHERE window_id=? "
            "ORDER BY version_no DESC LIMIT 1", (int(window_id),)).fetchone()
        return self._row_to_version(row) if row else None

    def get_version(self, window_id: int, version_no: int) -> Optional[WindowVersion]:
        row = self.conn.execute(
            "SELECT * FROM window_versions WHERE window_id=? AND version_no=?",
            (int(window_id), int(version_no))).fetchone()
        return self._row_to_version(row) if row else None

    def list_versions(self, window_id: int) -> list[WindowVersion]:
        rows = self.conn.execute(
            "SELECT * FROM window_versions WHERE window_id=? ORDER BY version_no",
            (int(window_id),)).fetchall()
        return [self._row_to_version(r) for r in rows]

    def get_application(self, app_id: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM applications WHERE app_id=?",
                                 (app_id,)).fetchone()

    def list_applications(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM applications ORDER BY app_id").fetchall()

    def get_area(self, area_id: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM areas WHERE area_id=?",
                                 (area_id,)).fetchone()

    def list_areas(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM areas ORDER BY area_id").fetchall()

    def window_area(self, window_id: int) -> Optional[str]:
        row = self.conn.execute("SELECT area_id FROM windows WHERE window_id=?",
                                 (int(window_id),)).fetchone()
        return row["area_id"] if row and row["area_id"] is not None else None

    def latest_version_no(self, window_id: int) -> int:
        row = self.conn.execute("SELECT latest_version_no FROM windows WHERE window_id=?",
                                (int(window_id),)).fetchone()
        return int(row["latest_version_no"]) if row else 0

    def active_ban(self, area_id: str, now: float) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM bans WHERE area_id=? AND active=1 "
            "AND starts_at <= ? AND ends_at >= ? ORDER BY starts_at DESC LIMIT 1",
            (area_id, now, now)).fetchone()

    def issue_ban(self, ban_id: str, area_id: str, order_no: str, reason: str,
                  starts_at: float, ends_at: float) -> None:
        self.conn.execute(
            "INSERT INTO bans(ban_id,area_id,order_no,reason,active,starts_at,ends_at) "
            "VALUES(?,?,?,?,1,?,?) ON CONFLICT(ban_id) DO UPDATE SET active=1,"
            "starts_at=excluded.starts_at, ends_at=excluded.ends_at, reason=excluded.reason",
            (ban_id, area_id, order_no, reason, starts_at, ends_at))
        self.conn.commit()

    def lift_ban(self, ban_id: str, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        self.conn.execute("UPDATE bans SET active=0, ends_at=? WHERE ban_id=?",
                          (now, ban_id))
        self.conn.commit()

    def quota_remaining(self, area_id: str, week_id: str) -> int:
        row = self.conn.execute(
            "SELECT a.quota_total AS total, COALESCE((SELECT SUM(delta) FROM quota_ledger "
            "WHERE area_id=a.area_id AND week_id=?),0) AS used_delta "
            "FROM areas a WHERE a.area_id=?", (week_id, area_id)).fetchone()
        if row is None:
            raise KeyError(f"未注册海区: {area_id}")
        return int(row["total"]) + int(row["used_delta"])

    def adjust_quota(self, area_id: str, delta: int, note: str = "调度室核减",
                     now: Optional[float] = None) -> int:
        """插入航次额调整台账（delta 为负表示扣减），返回扣减后剩余。"""
        now = time.time() if now is None else now
        area = self.get_area(area_id)
        if area is None:
            raise KeyError(f"未注册海区: {area_id}")
        self.conn.execute(
            "INSERT INTO quota_ledger(area_id,week_id,delta,kind,ref,note,ts) "
            "VALUES(?,?,?, 'ADJUST', NULL, ?, ?)",
            (area_id, area["week_id"], int(delta), note, now))
        self.conn.commit()
        return self.quota_remaining(area_id, area["week_id"])

    def record_decision(self, app_id: str, version_no: Optional[int], landing: str,
                        reason_code: str, reason_text: str,
                        now: Optional[float] = None) -> None:
        self.conn.execute(
            "INSERT INTO decisions(app_id,window_version_no,landing,reason_code,reason_text,ts) "
            "VALUES(?,?,?,?,?,?)",
            (app_id, version_no, landing, reason_code, reason_text,
             time.time() if now is None else now))
        self.conn.commit()

    def latest_decision(self, app_id: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM decisions WHERE app_id=? ORDER BY id DESC LIMIT 1",
            (app_id,)).fetchone()

    def get_task(self, task_id: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM tasks WHERE task_id=?",
                                 (task_id,)).fetchone()

    def find_task_for_app_version(self, app_id: str, version_no: int) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM tasks WHERE app_id=? AND window_version_no=? "
            "ORDER BY created_ts DESC, task_id DESC LIMIT 1",
            (app_id, int(version_no))).fetchone()

    def count_tasks(self, area_id: Optional[str] = None, week_id: Optional[str] = None) -> int:
        if area_id is None:
            return int(self.conn.execute("SELECT COUNT(*) c FROM tasks").fetchone()["c"])
        if week_id is None:
            return int(self.conn.execute(
                "SELECT COUNT(*) c FROM tasks WHERE area_id=?", (area_id,)).fetchone()["c"])
        return int(self.conn.execute(
            "SELECT COUNT(*) c FROM tasks t JOIN areas a ON a.area_id=t.area_id "
            "WHERE t.area_id=? AND a.week_id=?", (area_id, week_id)).fetchone()["c"])

    def ledger_sum(self, area_id: str, week_id: str) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(delta),0) s FROM quota_ledger WHERE area_id=? AND week_id=?",
            (area_id, week_id)).fetchone()
        return int(row["s"])

    def _row_to_version(self, r: sqlite3.Row) -> WindowVersion:
        ev = WindowEval(
            window_id=int(r["window_id"]), n_records=int(r["n_records"]),
            n_valid=int(r["n_valid"]), total_weight=float(r["total_weight"]),
            east=float(r["east"]), north=float(r["north"]),
            resultant=float(r["resultant"]), coherence=float(r["coherence"]),
            direction=None if r["direction"] is None else float(r["direction"]),
            verdict=r["verdict"], threshold=RELIABLE_RHO_MIN, reason=r["reason"])
        return WindowVersion(int(r["window_id"]), int(r["version_no"]),
                            r["batch_id"], ev, r["content_hash"], float(r["created_ts"]))


def _settle(window_id: int, n_records: int, e_terms: list[float],
            n_terms: list[float], w_terms: list[float]) -> WindowEval:
    """流式分组结算的薄封装，与单窗重扫共用 geometry.aggregate_terms。"""
    return aggregate_terms(window_id, n_records, e_terms, n_terms, w_terms)
