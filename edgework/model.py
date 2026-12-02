"""领域对象与配置装载。

配置分两层：

* ``fixtures/site.json`` 是随仓库提交的场地与设备约定（田块跨度、
  留种带、入口名、机具幅宽与最小转向尺度）；
* ``config/edge.json`` 是边缘作业服务的运行策略（入口几何、升降区、
  车辆台账、误差与安全余量），可以按合作社实际政策调整而不改代码。

事件 values 全部是位置式数组，这里按事件类型解析为带 ``cursor`` 的
消息对象；**代次号一律取消息自身携带的值**，绝不按回放顺序重新推断
当前挂接代次——这是晚到回执不串代的根本保证。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .intervals import Span, parse_intervals


# ---------------------------------------------------------------- 配置


@dataclass(frozen=True)
class FieldConfig:
    field_id: str
    width: float
    lat: float
    protected: list[Span]
    access: list[str]

    @property
    def domain(self) -> Span:
        """登记的作业横坐标范围 ``[0, width]``。"""
        return Span(0.0, self.width)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FieldConfig":
        field = data["field"]
        protected_raw = field.get("protected", [])
        protected = parse_intervals(protected_raw)
        return cls(
            field_id=field["id"],
            width=float(field["width"]),
            lat=float(field.get("lat", 0.0)),
            protected=protected,
            access=list(field.get("access", [])),
        )


@dataclass(frozen=True)
class ImplementConfig:
    implement_id: str
    width: float
    turn: float


@dataclass(frozen=True)
class EntranceConfig:
    entrance_id: str
    gate_x: float
    direction: int  # +1：进门后 x 增大；-1：进门后 x 减小
    name: str = ""
    lift_zone: str | None = None

    def __post_init__(self) -> None:
        if self.direction not in (-1, 1):
            raise ValueError("入口方向必须是 +1 或 -1")


@dataclass(frozen=True)
class LiftZone:
    zone_id: str
    interval: Span
    name: str = ""


@dataclass(frozen=True)
class DeviceConfig:
    device_id: str
    name: str
    status: str
    current_implement: str | None = None
    current_generation: int = 0
    default_error: float | None = None
    capabilities: tuple[str, ...] = ()
    note: str = ""


@dataclass(frozen=True)
class BedRegistryEntry:
    bed_id: str
    interval: Span
    entrance: str
    crop: str = ""
    note: str = ""


@dataclass(frozen=True)
class Policy:
    default_position_error: float = 0.5
    safety_margin: float = 0.2
    use_max_observed_error: bool = True
    require_lift_zone: bool = True
    touch_is_conflict: bool = True


@dataclass(frozen=True)
class ServiceConfig:
    field: FieldConfig
    implements: dict[str, ImplementConfig]
    entrances: dict[str, EntranceConfig]
    lift_zones: dict[str, LiftZone]
    devices: dict[str, DeviceConfig]
    beds: list[BedRegistryEntry]
    policy: Policy
    source_paths: tuple[Path, Path | None] = (Path("fixtures/site.json"), None)

    def implement(self, implement_id: str | None) -> ImplementConfig | None:
        if implement_id is None:
            return None
        return self.implements.get(implement_id)

    def entrance(self, entrance_id: str) -> EntranceConfig | None:
        return self.entrances.get(entrance_id)

    def device(self, device_id: str) -> DeviceConfig | None:
        return self.devices.get(device_id)


def _load_json(path: str | Path) -> dict[str, Any]:
    with Path(path).open(encoding="utf-8") as handle:
        return json.load(handle)


def load_config(
    site_path: str | Path = "fixtures/site.json",
    edge_path: str | Path | None = "config/edge.json",
) -> ServiceConfig:
    """装载场地约定与可选的服务策略覆盖配置。"""
    site_path = Path(site_path)
    site_data = _load_json(site_path)
    field = FieldConfig.from_dict(site_data)
    implements = {
        key: ImplementConfig(
            implement_id=key,
            width=float(value["width"]),
            turn=float(value["turn"]),
        )
        for key, value in site_data.get("implements", {}).items()
    }

    edge_data: dict[str, Any] = {}
    edge_file: Path | None = None
    if edge_path is not None:
        edge_file = Path(edge_path)
        if edge_file.exists():
            edge_data = _load_json(edge_file)

    policy_data = edge_data.get("policy", {})
    policy = Policy(
        default_position_error=float(
            policy_data.get("default_position_error", 0.5)
        ),
        safety_margin=float(policy_data.get("safety_margin", 0.2)),
        use_max_observed_error=bool(
            policy_data.get("use_max_observed_error", True)
        ),
        require_lift_zone=bool(policy_data.get("require_lift_zone", True)),
        touch_is_conflict=bool(policy_data.get("touch_is_conflict", True)),
    )

    entrances: dict[str, EntranceConfig] = {}
    for key, value in edge_data.get("entrances", {}).items():
        entrances[key] = EntranceConfig(
            entrance_id=key,
            gate_x=float(value["gate_x"]),
            direction=int(value.get("direction", 1)),
            name=str(value.get("name", key)),
            lift_zone=value.get("lift_zone"),
        )
    # 站点登记了入口但策略文件未给几何时，给一个保守的端点默认值。
    for name in field.access:
        entrances.setdefault(
            name,
            EntranceConfig(
                entrance_id=name,
                gate_x=0.0 if name == "north" else field.width,
                direction=1 if name == "north" else -1,
                name=f"{name} 入口（默认端点几何）",
            ),
        )

    lift_zones = {
        item["id"]: LiftZone(
            zone_id=item["id"],
            interval=Span.parse(item["interval"]),
            name=str(item.get("name", item["id"])),
        )
        for item in edge_data.get("lift_zones", [])
    }

    devices = {
        key: DeviceConfig(
            device_id=key,
            name=str(value.get("name", key)),
            status=str(value.get("status", "unknown")),
            current_implement=value.get("current_implement"),
            current_generation=int(value.get("current_generation", 0)),
            default_error=(
                float(value["default_error"])
                if value.get("default_error") is not None
                else None
            ),
            capabilities=tuple(value.get("capabilities", [])),
            note=str(value.get("note", "")),
        )
        for key, value in edge_data.get("devices", {}).items()
    }

    beds = [
        BedRegistryEntry(
            bed_id=item["id"],
            interval=Span.parse(item["interval"]),
            entrance=str(item.get("entrance", "")),
            crop=str(item.get("crop", "")),
            note=str(item.get("note", "")),
        )
        for item in edge_data.get("bed_registry", [])
    ]

    return ServiceConfig(
        field=field,
        implements=implements,
        entrances=entrances,
        lift_zones=lift_zones,
        devices=devices,
        beds=beds,
        policy=policy,
        source_paths=(site_path, edge_file),
    )


# ---------------------------------------------------------------- 消息


@dataclass(frozen=True)
class Message:
    cursor: int
    kind: str
    values: list[Any]
    raw: dict[str, Any] = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class AttachMsg:
    cursor: int
    device: str
    implement: str
    generation: int


@dataclass(frozen=True)
class LowerMsg:
    cursor: int
    device: str
    generation: int
    x: float


@dataclass(frozen=True)
class TraceMsg:
    cursor: int
    device: str
    generation: int
    interval: Span
    error: float


@dataclass(frozen=True)
class IssuedMsg:
    cursor: int
    field_id: str
    plan_id: str
    interval: Span


@dataclass(frozen=True)
class AcceptedMsg:
    cursor: int
    device: str
    assignment: str
    entrance: str


@dataclass(frozen=True)
class ConnectionMsg:
    cursor: int
    device: str
    generation: int
    online: bool


@dataclass(frozen=True)
class RequestMsg:
    cursor: int
    device: str
    entrance: str
    interval: Span


@dataclass(frozen=True)
class ReadbackMsg:
    cursor: int
    device: str
    assignment: str
    status: str


@dataclass(frozen=True)
class CheckMsg:
    cursor: int
    field_id: str
    interval: Span
    claimed_area: float | None = None


PARSE_ERRORS: tuple[type[Exception], ...] = (KeyError, IndexError, TypeError, ValueError)


def parse_message(record: dict[str, Any]) -> Message:
    """把一行 ndjson 解析为 :class:`Message`；结构非法时抛出 ValueError。"""
    cursor = int(record["cursor"])
    kind = str(record["event"])
    values = record["values"]
    if not isinstance(values, list):
        raise ValueError(f"cursor={cursor} 的 values 必须是数组")
    return Message(cursor=cursor, kind=kind, values=values, raw=record)


def parse_typed(msg: Message) -> Any:
    """按事件类型把原始消息转成强类型对象；未知事件保留 :class:`Message`。"""
    v = msg.values
    try:
        if msg.kind == "attach":
            return AttachMsg(msg.cursor, str(v[0]), str(v[1]), int(v[2]))
        if msg.kind == "lower":
            return LowerMsg(msg.cursor, str(v[0]), int(v[1]), float(v[2]))
        if msg.kind == "trace":
            return TraceMsg(
                msg.cursor, str(v[0]), int(v[1]), Span.parse(v[2]), float(v[3])
            )
        if msg.kind == "issued":
            return IssuedMsg(msg.cursor, str(v[0]), str(v[1]), Span.parse(v[2]))
        if msg.kind == "accepted":
            return AcceptedMsg(msg.cursor, str(v[0]), str(v[1]), str(v[2]))
        if msg.kind == "offline":
            return ConnectionMsg(msg.cursor, str(v[0]), int(v[1]), False)
        if msg.kind == "online":
            return ConnectionMsg(msg.cursor, str(v[0]), int(v[1]), True)
        if msg.kind == "request":
            return RequestMsg(msg.cursor, str(v[0]), str(v[1]), Span.parse(v[2]))
        if msg.kind == "readback":
            return ReadbackMsg(msg.cursor, str(v[0]), str(v[1]), str(v[2]))
        if msg.kind == "field_checked":
            claimed = float(v[2]) if len(v) > 2 and v[2] is not None else None
            return CheckMsg(msg.cursor, str(v[0]), Span.parse(v[1]), claimed)
    except PARSE_ERRORS as exc:  # 数据行结构不符契约
        raise ValueError(f"cursor={msg.cursor} event={msg.kind} 解析失败: {exc}") from exc
    return msg
