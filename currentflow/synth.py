"""确定性合成观测生成器：810,000 条观测铺进 12,500 个时窗。

布局（总数严格等于 810,000）：
* 时窗 0..9999 各 65 条 = 650,000；
* 时窗 10000..12499 各 64 条 = 160,000；合计 810,000。
* 观测号稠密全局唯一 ``O00000001 .. O08100000``。

每个时窗用 ``Random(固定种子 + 窗号*7919)`` 独立生成，重演结果逐字节一致。
其中埋入若干与验收叙事对应的特殊窗：跨正北对称、完全反向抵消、
阈值两侧的微弱胜出样本；其余为围绕各自基底方向的稳态乱流。
"""

from __future__ import annotations

import random
from typing import Iterator

N_WINDOWS = 12_500
RECORDS_FIRST = 10_000          # 前 10000 窗每窗 65 条
N_PER_FIRST = 65
N_PER_LAST = 64
N_RECORDS = RECORDS_FIRST * N_PER_FIRST + (N_WINDOWS - RECORDS_FIRST) * N_PER_LAST
assert N_RECORDS == 810_000

N_AREAS = 32
WEEK_ID = "2026-W50"
SCALE_NOW = 1_800_000_000.0

# 特殊窗号（规模库内的 regime 锚点，供标尺抽样与人工核对）。
CROSS_NORTH_WINDOWS = (101, 102, 303)
CANCEL_WINDOWS = (202, 203, 404, 405, 777, 1234, 5678, 9999)
EDGE_BELOW_WINDOW = 505         # 33:32 对向，ρ=1/65≈0.01538 < 0.02 -> 不可靠
EDGE_ABOVE_WINDOW = 506         # 34:31 对向，ρ=3/65≈0.04615 ≥ 0.02 -> 可靠
REV_TARGETS = tuple(500 + i * 600 for i in range(20))  # 20 个晚到修订目标窗


def area_of_window(window_id: int) -> str:
    return f"AREA-{int(window_id) % N_AREAS:02d}"


def area_normal_bearing(area_index: int) -> float:
    return (area_index * 37.0) % 360.0


def _window_readings(wid: int, n: int) -> list[tuple[float, float]]:
    """返回某窗 n 条 (angle_deg, weight)，角度不做模 360 以外的规范化。"""
    rng = random.Random(20261210 + wid * 7919)

    if wid in CROSS_NORTH_WINDOWS:
        # 对称夹在零度两侧：成对等权、偏角随序号缓增，必在正北汇合。
        out: list[tuple[float, float]] = []
        pairs = n // 2
        for p in range(pairs):
            off = 0.4 + p * 0.55 + rng.uniform(-0.04, 0.04)
            pw = 1.0 + rng.uniform(-0.015, 0.015)  # 同一对两侧同权，严格对称
            out.append(((-off) % 360.0, pw))
            out.append((off % 360.0, pw))
        if n % 2:
            out.append((0.0, 1.0))
        return out

    if wid in CANCEL_WINDOWS:
        # 两股方向正好相反、成对同权的乱流：每对矢量精确相消 -> ρ≈0 -> 不可靠。
        base = rng.uniform(0, 360)
        out = []
        pairs = n // 2
        for _p in range(pairs):
            pw = rng.uniform(0.97, 1.03)
            jitter = rng.uniform(-0.02, 0.02)
            a1 = (base + jitter) % 360.0
            a2 = (a1 + 180.0) % 360.0  # 与 a1 严格相差整 180°
            out.append((a1, pw))
            out.append((a2, pw))
        if n % 2:
            out.append((base % 360.0, rng.uniform(0.97, 1.03)))
        return out

    if wid == EDGE_BELOW_WINDOW:
        # 65 条布局下 33 正北 : 32 正南：ρ=1/65≈0.01538 < 0.02 -> 不可靠（接近抵消）。
        # 阈值两侧的精细邻近对照在验收 P1-06 用 100:104 / 100:105 精确给出。
        return [(0.0, 1.0)] * 33 + [(180.0, 1.0)] * 32

    if wid == EDGE_ABOVE_WINDOW:
        # 34 正北 : 31 正南：ρ=3/65≈0.04615 ≥ 0.02 -> 可靠，微弱胜出指向正北。
        return [(0.0, 1.0)] * 34 + [(180.0, 1.0)] * 31

    # 常规稳态窗：绕窗专属基底的小角高斯扰动 + 正权重（信号强度）。
    base = (wid * 137.50776405003785) % 360.0
    sigma = rng.uniform(2.0, 9.0)
    out = []
    for _j in range(n):
        # 包裹高斯：用 rng.gauss 后模 360，跨零度也连续。
        angle = (base + rng.gauss(0.0, sigma)) % 360.0
        weight = rng.uniform(0.5, 5.0)
        out.append((angle, weight))
    return out


def iter_scale_records() -> Iterator[tuple[str, int, float, float]]:
    """逐窗产出 ``(obs_id, window_id, angle_deg, weight)``，总数 810,000。"""
    obs_seq = 0
    for wid in range(N_WINDOWS):
        n = N_PER_FIRST if wid < RECORDS_FIRST else N_PER_LAST
        for angle, weight in _window_readings(wid, n):
            obs_seq += 1
            yield (f"O{obs_seq:08d}", wid, angle, weight)
    assert obs_seq == N_RECORDS


def scale_app_id(window_id: int) -> str:
    return f"APP-S{int(window_id):05d}"
