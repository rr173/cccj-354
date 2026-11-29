"""有理数域上的精确线性代数。

只回答一个问题：某个单位向量 e_c（某个受保护未知量）是否能表示为
已公开行 + 待发行 的有理线性组合。能表示 = 该未知量被唯一解出 = 必须拒绝。

不使用非负性、整数性或任何外部信息做进一步推断。
"""
from __future__ import annotations

from fractions import Fraction


class RowBasis:
    """带来源追踪的行阶梯基。

    每个基向量都记录它作为原始插入行的线性组合的系数
    （combo: 行标签 -> 有理系数），从而在被解出时能给出
    造成冲突的具体公开号 / 待发编号。
    """

    def __init__(self) -> None:
        # 主元列 -> (基向量, 该基向量用原始行表示的系数)
        self._pivots: dict[object, tuple[dict[object, Fraction], dict[str, Fraction]]] = {}

    @staticmethod
    def _axpy(dst: dict, alpha: Fraction, src: dict, sign: int) -> None:
        """dst <- dst + sign * alpha * src （稀疏字典，原地）。"""
        for key, val in src.items():
            new = dst.get(key, Fraction(0)) + sign * alpha * val
            if new:
                dst[key] = new
            else:
                dst.pop(key, None)

    def insert(self, label: str, vec: dict[object, Fraction]) -> None:
        """插入一行；与其它行的线性相关行自动丢弃。"""
        v = {c: x for c, x in vec.items() if x}
        combo: dict[str, Fraction] = {label: Fraction(1)}
        # 不变式：v == sum(combo[l] * row_l)
        while v:
            col = min(v)
            piv = self._pivots.get(col)
            if piv is None:
                self._pivots[col] = (v, combo)
                return
            bvec, bcombo = piv
            alpha = v[col] / bvec[col]
            self._axpy(v, alpha, bvec, -1)
            self._axpy(combo, alpha, bcombo, -1)
        # 零向量：与已有行线性相关，无需入基

    def express(self, target: dict[object, Fraction]) -> dict[str, Fraction] | None:
        """若 target 在行空间内，返回系数 combo 使 target == sum(combo[l] * row_l)；
        否则返回 None。"""
        v = {c: x for c, x in target.items() if x}
        combo: dict[str, Fraction] = {}
        # 不变式：v == target - sum(combo[l] * row_l)
        while v:
            col = min(v)
            piv = self._pivots.get(col)
            if piv is None:
                return None
            bvec, bcombo = piv
            alpha = v[col] / bvec[col]
            self._axpy(v, alpha, bvec, -1)
            self._axpy(combo, alpha, bcombo, +1)
        return combo
