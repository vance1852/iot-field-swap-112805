"""跨季接续：保留畦、入地许可、设备状态与交验请求的状态库。

服务本身是无状态分析器；合作社的季节台账以 JSON 文件持久化。
``carry_over`` 把上一季已签区间、保留畦、许可与设备状态带入新季，
许可标记为需要续期，开放的交验/补作请求继续跟踪，历史签条原样
保留（配合 :class:`edgework.handover.HandoverLedger` 的追溯链）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class SeasonStore:
    data: dict[str, Any]
    path: Path | None = None

    @property
    def season_id(self) -> str:
        return str(self.data.get("season_id", "unknown-season"))

    @property
    def field_id(self) -> str:
        return str(self.data.get("field_id", "F1"))

    @property
    def retained_beds(self) -> list[dict[str, Any]]:
        return list(self.data.get("retained_beds", []))

    @property
    def permits(self) -> list[dict[str, Any]]:
        return list(self.data.get("entry_permits", []))

    @property
    def device_status(self) -> dict[str, Any]:
        return dict(self.data.get("device_status", {}))

    @property
    def requests(self) -> list[dict[str, Any]]:
        return list(self.data.get("acceptance_requests", []))

    @property
    def signed_intervals(self) -> list[dict[str, Any]]:
        return list(self.data.get("signed_intervals", []))

    def save(self, path: str | Path | None = None) -> Path:
        target = Path(path) if path is not None else self.path
        if target is None:
            raise ValueError("未指定季节状态文件路径")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        self.path = target
        return target

    @classmethod
    def load(cls, path: str | Path) -> "SeasonStore":
        target = Path(path)
        data = json.loads(target.read_text(encoding="utf-8"))
        return cls(data=data, path=target)

    @classmethod
    def empty(cls, season_id: str, field_id: str = "F1") -> "SeasonStore":
        return cls(
            data={
                "season_id": season_id,
                "field_id": field_id,
                "retained_beds": [],
                "entry_permits": [],
                "device_status": {},
                "acceptance_requests": [],
                "signed_intervals": [],
            }
        )

    def carry_over(
        self,
        new_season_id: str,
        *,
        renew_permits: bool = False,
    ) -> "SeasonStore":
        """生成新一季状态：保留畦与签条原样继承，许可进入续期待办。"""
        new_data: dict[str, Any] = {
            "season_id": new_season_id,
            "field_id": self.field_id,
            "carried_from": self.season_id,
            "retained_beds": [dict(bed) for bed in self.retained_beds],
            "entry_permits": [],
            "device_status": {
                device: dict(status) for device, status in self.device_status.items()
            },
            "acceptance_requests": [dict(req) for req in self.requests],
            "signed_intervals": [dict(item) for item in self.signed_intervals],
            "carryover_notes": [],
        }
        for permit in self.permits:
            carried = dict(permit)
            carried["season"] = new_season_id
            if renew_permits:
                carried["status"] = "renewed"
            else:
                carried["status"] = "carried_pending_renewal"
            carried["carried_from_permit"] = permit.get("id")
            new_data["entry_permits"].append(carried)
        if not renew_permits:
            new_data["carryover_notes"].append(
                "上一季入地许可已带入新季，排产前必须完成续期核验"
            )
        # 设备状态里的“读回未知/待核查”不能在跨季后自动转好。
        for device, status in new_data["device_status"].items():
            if isinstance(status, dict) and status.get("readback_status") == "unknown":
                status["status"] = "needs_readback_check"
                new_data["carryover_notes"].append(
                    f"设备 {device} 上次机具读回为 unknown，新季启用前须先核查实际下放状态"
                )
        return SeasonStore(data=new_data)

    def add_request(self, request: dict[str, Any]) -> None:
        self.data.setdefault("acceptance_requests", []).append(request)

    def summary(self) -> dict[str, Any]:
        return {
            "season_id": self.season_id,
            "field_id": self.field_id,
            "carried_from": self.data.get("carried_from"),
            "retained_bed_count": len(self.retained_beds),
            "retained_beds": self.retained_beds,
            "permit_count": len(self.permits),
            "entry_permits": self.permits,
            "device_status": self.device_status,
            "open_requests": self.requests,
            "signed_interval_count": len(self.signed_intervals),
            "carryover_notes": self.data.get("carryover_notes", []),
        }
