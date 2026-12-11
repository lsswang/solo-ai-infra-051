"""独立高精标尺：用 Decimal 泰勒级数重算环向聚合，与生产路径完全分离。

生产路径走 ``math``（libm double + fsum），本标尺只依赖标准库 ``decimal``，
以 90 位精度自行实现 sin/cos/atan2，作为验收中 1e-7 度环向偏差的裁判。

注意：验收用例的角度均为十进制有限小数字面量（如 "359.5"、"0.5"），
调用方应优先传 ``Decimal`` 或字符串；传 float 时按其最短十进制表示
``Decimal(str(x))`` 入算，与用例书写值一致。
"""

from __future__ import annotations

from decimal import Decimal, getcontext
from typing import Iterable, Sequence

from .geometry import RELIABLE_RHO_MIN, VERDICT_RELIABLE, VERDICT_UNRELIABLE, VERDICT_NO_DATA

getcontext().prec = 90

# 约 100 位的圆周率。
PI = Decimal(
    "3.14159265358979323846264338327950288419716939937510"
    "58209749445923078164062862089986280348253421170679"
)
TWO_PI = 2 * PI
EPS = Decimal("1e-80")


def D(x) -> Decimal:
    if isinstance(x, Decimal):
        return x
    if isinstance(x, int):
        return Decimal(x)
    return Decimal(str(x))


def d_sin(x) -> Decimal:
    x = D(x)
    # 归约到 [-π, π]。
    k = int(x / TWO_PI)  # Decimal.__int__ 向零取整；角度先归一为非负
    r = x - Decimal(k) * TWO_PI
    if r > PI:
        r -= TWO_PI
    elif r < -PI:
        r += TWO_PI
    term = r
    total = r
    n = 0
    while abs(term) > EPS:
        n += 1
        term *= -r * r / (Decimal(2 * n) * Decimal(2 * n + 1))
        total += term
    return total


def d_cos(x) -> Decimal:
    x = D(x)
    k = int(x / TWO_PI)
    r = x - Decimal(k) * TWO_PI
    if r > PI:
        r -= TWO_PI
    elif r < -PI:
        r += TWO_PI
    term = Decimal(1)
    total = Decimal(1)
    n = 0
    while abs(term) > EPS:
        n += 1
        term *= -r * r / (Decimal(2 * n - 1) * Decimal(2 * n))
        total += term
    return total


def _atan_series_small(z: Decimal) -> Decimal:
    """|z| <= 0.5 时的 atan 幂级数。"""
    term = z
    total = z
    k = 0
    while abs(term) > EPS:
        term *= -z * z * Decimal(2 * k + 1) / Decimal(2 * k + 3)
        total += term
        k += 1
    return total


def d_atan(z) -> Decimal:
    z = D(z)
    if z == 0:
        return Decimal(0)
    sign = Decimal(1)
    if z < 0:
        sign = Decimal(-1)
        z = -z
    if z > 1:
        # atan(z) = π/2 - atan(1/z)
        return sign * (PI / 2 - d_atan(1 / z))
    if z > Decimal("0.5"):
        # atan(z) = π/4 + atan((z-1)/(z+1))，右端自变量 ∈ (-0.5, 0]
        return sign * (PI / 4 + _atan_series_small((z - 1) / (z + 1)))
    return sign * _atan_series_small(z)


def d_atan2(y, x) -> Decimal:
    """二维 atan2，返回弧度 [-π, π]。"""
    y, x = D(y), D(x)
    if x > 0:
        return d_atan(y / x)
    if x < 0:
        if y >= 0:
            return d_atan(y / x) + PI
        return d_atan(y / x) - PI
    if y > 0:
        return PI / 2
    if y < 0:
        return -PI / 2
    return Decimal(0)


def reference_aggregate(pairs: Iterable[tuple]) -> dict:
    """高精度参考聚合。

    参数 pairs 为 (angle, weight) 序列，angle/weight 可用 Decimal、字符串或数值。
    返回 ``{"direction_deg": Decimal|None, "rho": Decimal, "verdict": str,
    "E": Decimal, "N": Decimal, "W": Decimal, "n_valid": int}``。
    """
    e_sum = Decimal(0)
    n_sum = Decimal(0)
    w_sum = Decimal(0)
    n_valid = 0
    for angle, weight in pairs:
        w = D(weight)
        if not w.is_finite() or w <= 0:
            continue
        a = D(angle) % Decimal(360)
        rad = a * PI / Decimal(180)
        e_sum += w * d_sin(rad)
        n_sum += w * d_cos(rad)
        w_sum += w
        n_valid += 1

    if w_sum == 0:
        return {"direction_deg": None, "rho": Decimal(0),
                "verdict": VERDICT_NO_DATA, "E": e_sum, "N": n_sum,
                "W": w_sum, "n_valid": 0}

    r = (e_sum * e_sum + n_sum * n_sum).sqrt()
    rho = r / w_sum
    if rho >= D(RELIABLE_RHO_MIN):
        phi = (d_atan2(e_sum, n_sum) * Decimal(180) / PI) % Decimal(360)
        verdict = VERDICT_RELIABLE
        direction = phi
    else:
        direction = None
        verdict = VERDICT_UNRELIABLE

    return {"direction_deg": direction, "rho": rho, "verdict": verdict,
            "E": e_sum, "N": n_sum, "W": w_sum, "n_valid": n_valid}


def circular_diff_decimal(a: Decimal, b: Decimal) -> Decimal:
    d = abs((a - b) % Decimal(360))
    return min(d, Decimal(360) - d)
