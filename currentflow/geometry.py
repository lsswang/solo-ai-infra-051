"""浮标流向聚合的数学核心与调度策略判定。

方位角约定（全系统唯一标尺）：
    方向角 ``theta`` 为罗盘方位，单位度，**正北 = 0，顺时针为正**
    （东 = 90，南 = 180，西 = 270），任意角先按模 360 归一。

加权环向均值（矢量合成）：
    E = Σ w_i sin θ_i   （东向分量）
    N = Σ w_i cos θ_i   （北向分量）
    W = Σ w_i
    R = hypot(E, N)
    φ = atan2(E, N) 归一到 [0, 360)
    ρ = R / W ∈ [0, 1]  （相干度，即“可信强弱”）

该定义天然满足：
* 相差整周的等价角结果不变（先模 360）；
* 跨零度两侧的等权读数在正北汇合（不会被算术平均拐到正南）；
* 全部角度同加偏移 δ：(E,N) 整体旋转 δ，反算时减去 δ 即复原，ρ 不变；
* 同窗权重同乘任意正倍数 k：(E,N,W,R) 同乘 k，φ 与 ρ 不变；
* 完全等权反向抵消：R = 0、ρ = 0，判为不可靠，direction 置 None，
  绝不虚构单一指向。

可靠界限是一条公开、单一、可核的常数：``RELIABLE_RHO_MIN = 0.02``。
判定使用 fsum 稳定求和后的 ρ 与该常数直接比较（``ρ >= 0.02`` 即可靠），
不引入随输入次序变化的状态。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence

# ---- 判定常量（自洽且可核的可靠界限） ---------------------------------------

RELIABLE_RHO_MIN: float = 0.02
"""相干度可靠下限：ρ >= 0.02 才允许给出主导流向。

两条对向射线的权重比 a:b 满足 ρ = |a-b|/(a+b)。
51:49 恰在界上（ρ=0.02），100:104 为 0.0196078（不可靠），
100:105 为 0.0243902（可靠）——邻近样本被同一条线稳定分开。
"""

# ---- 结论与落点枚举 ---------------------------------------------------------

VERDICT_RELIABLE = "RELIABLE"
VERDICT_UNRELIABLE = "UNRELIABLE"
VERDICT_NO_DATA = "NO_DATA"

LANDING_DISPATCHED = "DISPATCHED"            # 正式签派
LANDING_WAIT_QUOTA = "WAIT_QUOTA"            # 候补：本周航次额不足/被扣完
LANDING_WAIT_BAN = "WAIT_BAN"                # 候补：临时禁航令生效
LANDING_STOP_WINDOW = "STOP_WINDOW"         # 不予签派：窗口依据不成立

REASON_UNRELIABLE = "窗口流向不可靠：完全/近于反向抵消，相干度低于可靠界限，禁止虚构主导方向"
REASON_NO_DATA = "窗口内没有正权重有效观测（仅零权缺测或空窗）"
REASON_NORMAL = "窗口可靠流向未偏离海区常态方向，属于正常域，无需复测"
REASON_ANOMALY = "窗口可靠流向偏离海区常态方向超过异常容差，触发补测"
REASON_QUOTA = "该片海区本周科考船航次额已用尽（含调度核减），申请转入候补"
REASON_BAN = "该片海区存在生效中的临时禁航令，申请转入候补"


def norm360(angle_deg: float) -> float:
    """把任意方位角归一到 [0, 360)；整周等价角得到同一值。"""
    return float(angle_deg) % 360.0


def circular_distance_deg(a: float, b: float) -> float:
    """两个方位角之间的环向最短偏差（度），值域 [0, 180]。"""
    d = abs((float(a) - float(b)) % 360.0)
    return min(d, 360.0 - d)


@dataclass(frozen=True)
class WindowEval:
    """一个时窗的定稿流向评估（不可变快照）。"""

    window_id: int
    n_records: int                 # 入库记录总数（含零权缺测）
    n_valid: int                   # 参与合成的正权重记录数
    total_weight: float            # W = Σ w（fsum）
    east: float                    # E
    north: float                   # N
    resultant: float               # R
    coherence: float               # ρ = R/W，可信强弱（旋转/缩放不变）
    direction: Optional[float]     # 主导流向（度，[0,360)）；不可靠/无数据时为 None
    verdict: str                   # RELIABLE / UNRELIABLE / NO_DATA
    threshold: float               # 当时使用的可靠界限
    reason: str

    @property
    def has_direction(self) -> bool:
        return self.verdict == VERDICT_RELIABLE and self.direction is not None

    def offset_from_normal(self, normal_bearing: float) -> float:
        """与海区常态方向的环向偏差（度）。无方向时返回 inf。"""
        if not self.has_direction:
            return math.inf
        return circular_distance_deg(self.direction, normal_bearing)

    def is_anomalous(self, normal_bearing: float, anomaly_tol: float) -> bool:
        """可靠且偏离常态超过容差（严格大于；恰在容差内算正常域）。"""
        return self.has_direction and self.offset_from_normal(normal_bearing) > anomaly_tol

    def basis_snapshot(self) -> dict:
        """可写入任务台账的“当时依据”快照。"""
        return {
            "window_id": self.window_id,
            "n_records": self.n_records,
            "n_valid": self.n_valid,
            "total_weight": self.total_weight,
            "direction_deg": self.direction,
            "coherence": self.coherence,
            "verdict": self.verdict,
            "threshold": self.threshold,
            "reason": self.reason,
        }


def aggregate_terms(window_id: int, n_records: int,
                    e_terms: Sequence[float], n_terms: Sequence[float],
                    w_terms: Sequence[float]) -> WindowEval:
    """对已收集的 ``w·sinθ / w·cosθ / w`` 三项乘积列表做 fsum 结算。

    全量流式扫描与单窗重扫共用本函数，保证两条路线数学完全一致；
    fsum 的正确舍入结果与列表次序无关。
    """
    if not w_terms:
        return WindowEval(
            window_id=window_id, n_records=n_records, n_valid=0,
            total_weight=0.0, east=0.0, north=0.0, resultant=0.0,
            coherence=0.0, direction=None, verdict=VERDICT_NO_DATA,
            threshold=RELIABLE_RHO_MIN, reason=REASON_NO_DATA,
        )

    w_sum = math.fsum(w_terms)
    e_sum = math.fsum(e_terms)
    n_sum = math.fsum(n_terms)
    resultant = math.hypot(e_sum, n_sum)
    rho = resultant / w_sum if w_sum > 0.0 else 0.0

    if rho >= RELIABLE_RHO_MIN:
        # atan2(E,N)：以正北为零、顺时针为正的罗盘方位。
        phi = math.degrees(math.atan2(e_sum, n_sum)) % 360.0
        return WindowEval(
            window_id=window_id, n_records=n_records, n_valid=len(w_terms),
            total_weight=w_sum, east=e_sum, north=n_sum, resultant=resultant,
            coherence=rho, direction=phi, verdict=VERDICT_RELIABLE,
            threshold=RELIABLE_RHO_MIN,
            reason=f"相干度 ρ={rho:.6f} ≥ 界限 {RELIABLE_RHO_MIN:g}，"
                   f"存在稳定主导流向 φ={phi:.6f}°",
        )

    return WindowEval(
        window_id=window_id, n_records=n_records, n_valid=len(w_terms),
        total_weight=w_sum, east=e_sum, north=n_sum, resultant=resultant,
        coherence=rho, direction=None, verdict=VERDICT_UNRELIABLE,
        threshold=RELIABLE_RHO_MIN,
        reason=f"{REASON_UNRELIABLE}（ρ={rho:.6f} < {RELIABLE_RHO_MIN:g}）",
    )


def aggregate_pairs(pairs: Iterable[tuple[float, float]], window_id: int = 0,
                    n_records: Optional[int] = None) -> WindowEval:
    """从 (方向角, 正权重) 序列聚合一个时窗。

    三个求和项各自走 ``math.fsum``（Shewchuk 精确部分和算法的正确舍入结果），
    因此求和结果与输入次序、分批方式无关；单窗重扫时也不存在反复增删的
    浮点消去漂移。
    """
    e_terms: list[float] = []
    n_terms: list[float] = []
    w_terms: list[float] = []
    total_seen = 0

    for angle, weight in pairs:
        total_seen += 1
        try:
            w = float(weight)
        except (TypeError, ValueError):
            continue
        # 零权/负权一律视为缺测，不参与矢量合成（负权不是合法观测）。
        if not math.isfinite(w) or w <= 0.0:
            continue
        a = norm360(float(angle))
        rad = math.radians(a)
        e_terms.append(w * math.sin(rad))
        n_terms.append(w * math.cos(rad))
        w_terms.append(w)

    return aggregate_terms(window_id, total_seen if n_records is None else n_records,
                           e_terms, n_terms, w_terms)


# ---- 调度策略：纯函数，单侧条件切换可核 -------------------------------------

@dataclass(frozen=True)
class PolicyInput:
    """一次签派判定的全部外部条件（任一条件单独切换都可对照）。"""

    eval: WindowEval
    normal_bearing: float
    anomaly_tol: float
    quota_remaining: int
    ban_active: bool
    ban_order_no: Optional[str] = None
    ban_reason: Optional[str] = None


@dataclass(frozen=True)
class Decision:
    landing: str
    reason_code: str
    reason_text: str
    need_resurvey: bool
    offset_deg: Optional[float]
    policy: PolicyInput

    @property
    def dispatchable(self) -> bool:
        return self.landing == LANDING_DISPATCHED


def decide(policy: PolicyInput) -> Decision:
    """按固定优先级给出签派落点。

    优先级：窗口依据（不可靠/无数据/正常域） → 临时禁航令 → 航次额。
    每条阻断路径都返回中文事由，供候补台账与验收断言核对。
    """
    ev = policy.eval
    offset: Optional[float] = None

    if ev.verdict == VERDICT_NO_DATA:
        return Decision(LANDING_STOP_WINDOW, "NO_DATA", REASON_NO_DATA,
                        False, None, policy)

    if ev.verdict == VERDICT_UNRELIABLE or ev.direction is None:
        return Decision(LANDING_STOP_WINDOW, "UNRELIABLE", ev.reason,
                        False, None, policy)

    offset = ev.offset_from_normal(policy.normal_bearing)
    if offset <= policy.anomaly_tol:
        return Decision(
            LANDING_STOP_WINDOW, "NORMAL_DOMAIN",
            f"{REASON_NORMAL}：φ={ev.direction:.6f}°，常态="
            f"{policy.normal_bearing:g}°，环向偏差={offset:.6f}° ≤ 容差"
            f"{policy.anomaly_tol:g}°",
            False, offset, policy)

    # 窗口依据成立（可靠且异常），再看外部调度条件。
    if policy.ban_active:
        order = policy.ban_order_no or "未编号禁航令"
        detail = f"{REASON_BAN}：禁航令 {order}"
        if policy.ban_reason:
            detail += f"（事由：{policy.ban_reason}）"
        return Decision(LANDING_WAIT_BAN, "BAN_ACTIVE", detail,
                        True, offset, policy)

    if policy.quota_remaining <= 0:
        return Decision(
            LANDING_WAIT_QUOTA, "QUOTA_EXHAUSTED",
            f"{REASON_QUOTA}：剩余航次额=0",
            True, offset, policy)

    return Decision(
        LANDING_DISPATCHED, "DISPATCH",
        f"窗口可靠且异常：φ={ev.direction:.6f}°，距常态 {offset:.6f}° "
        f"> 容差 {policy.anomaly_tol:g}°；禁航无、剩余航次额="
        f"{policy.quota_remaining}，准予正式签派",
        True, offset, policy)


def rotate_eval_direction(phi: float, delta_deg: float) -> float:
    """把聚合方向按零点偏移反算：φ_复原 = (φ_旋转后 - δ) mod 360。"""
    return norm360(float(phi) - float(delta_deg))
