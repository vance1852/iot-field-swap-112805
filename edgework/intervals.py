"""一维度量区间代数。

现场合成数据里的所有空间信息（trace 区间、留种带、请求畦段、计划段、
交验段）都落在同一个横坐标 ``x``（米）上。覆盖分级、间隙、避让和
对账都建立在这些闭区间之上；二维走廊/转向包络由 :mod:`edgework.geometry`
在区间运算之上组合。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Iterator, Sequence


@dataclass(frozen=True, order=True)
class Span:
    """闭区间 ``[lo, hi]``，长度单位与现场数据一致（米）。"""

    lo: float
    hi: float

    def __post_init__(self) -> None:
        if self.hi < self.lo:
            raise ValueError(f"区间端点颠倒: [{self.lo}, {self.hi}]")

    @classmethod
    def parse(cls, value: Sequence[float] | "Span") -> "Span":
        if isinstance(value, Span):
            return value
        return cls(float(value[0]), float(value[1]))

    @property
    def length(self) -> float:
        return self.hi - self.lo

    @property
    def mid(self) -> float:
        return (self.lo + self.hi) / 2.0

    def as_list(self) -> list[float]:
        return [round(self.lo, 9), round(self.hi, 9)]

    def contains(self, x: float, *, inclusive: bool = True) -> bool:
        if inclusive:
            return self.lo <= x <= self.hi
        return self.lo < x < self.hi

    def intersects(self, other: "Span", *, touch: bool = True) -> bool:
        """是否相交；``touch=False`` 时端点相接不算相交。"""
        if touch:
            return self.lo <= other.hi and other.lo <= self.hi
        return self.lo < other.hi and other.lo < self.hi

    def intersection(self, other: "Span") -> "Span | None":
        lo = max(self.lo, other.lo)
        hi = min(self.hi, other.hi)
        return Span(lo, hi) if lo <= hi else None

    def union(self, other: "Span") -> "Span":
        if not self.intersects(other, touch=True):
            raise ValueError("只能合并相交或相接的区间")
        return Span(min(self.lo, other.lo), max(self.hi, other.hi))

    def dilate(self, delta: float) -> "Span":
        """向两侧各扩张 ``delta``（误差/安全余量包络）。"""
        return Span(self.lo - delta, self.hi + delta)

    def erode(self, delta: float) -> "Span | None":
        """向内侧收缩 ``delta``；收缩后为空则返回 ``None``。

        坐标漂移有误差界 ``e`` 时，只有 ``[a+e, b-e]`` 内的区域在任意
        漂移下都确定位于记录段之内。
        """
        lo, hi = self.lo + delta, self.hi - delta
        return Span(lo, hi) if lo <= hi else None

    def gap_to(self, other: "Span") -> float:
        """两个不相交区间之间的净距；相交/相接时为 0。"""
        if self.intersects(other, touch=True):
            return 0.0
        return max(0.0, max(other.lo - self.hi, self.lo - other.hi))

    def clip(self, domain: "Span") -> "Span | None":
        return self.intersection(domain)


def parse_intervals(raw: Sequence[Any]) -> list["Span"]:
    """解析配置中的区间集合。

    兼容两种登记形态：单个扁平区间 ``[9, 11]``（site.json 的
    ``protected``）与区间列表 ``[[9, 11], [13, 16]]``。
    """
    if not raw:
        return []
    first = raw[0]
    if isinstance(first, (int, float)):
        return [Span.parse(raw)]  # type: ignore[arg-type]
    return [Span.parse(item) for item in raw]


def merge_spans(spans: Iterable[Span], *, gap: float = 0.0) -> list[Span]:
    """合并相交、相接或间距不超过 ``gap`` 的区间，返回有序并集。"""
    ordered = sorted((Span.parse(s) for s in spans), key=lambda s: (s.lo, s.hi))
    merged: list[Span] = []
    for span in ordered:
        if not merged:
            merged.append(span)
            continue
        last = merged[-1]
        if span.lo <= last.hi + gap:
            merged[-1] = Span(last.lo, max(last.hi, span.hi))
        else:
            merged.append(span)
    return merged


def subtract_spans(base: Span, holes: Iterable[Span]) -> list[Span]:
    """从 ``base`` 中挖去 ``holes``（先合并孔），返回剩余有序区间。"""
    result: list[Span] = [base]
    for hole in merge_spans(holes):
        next_result: list[Span] = []
        for piece in result:
            cut = piece.intersection(hole)
            if cut is None:
                next_result.append(piece)
                continue
            if cut.lo > piece.lo:
                next_result.append(Span(piece.lo, cut.lo))
            if cut.hi < piece.hi:
                next_result.append(Span(cut.hi, piece.hi))
        result = next_result
    return result


def union_length(spans: Iterable[Span]) -> float:
    return sum(span.length for span in merge_spans(spans))


def iter_ranges(spans: Iterable[Span]) -> Iterator[Span]:
    yield from merge_spans(spans)


def overlap_spans(left: Iterable[Span], right: Iterable[Span]) -> list[Span]:
    """两组区间的两两交集合集。"""
    hits: list[Span] = []
    for a in left:
        for b in right:
            cut = Span.parse(a).intersection(Span.parse(b))
            if cut is not None:
                hits.append(cut)
    return merge_spans(hits)
