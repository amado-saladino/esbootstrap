"""Local JSON state file used to resume runs and detect drift."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


class State:
    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {"steps": {}, "nodes": {}, "resources": {}}
        if path.exists():
            self.data = json.loads(path.read_text())

    @classmethod
    def for_config(cls, state_dir: str, nlb_name: str) -> "State":
        Path(state_dir).mkdir(parents=True, exist_ok=True)
        return cls(Path(state_dir) / f"{nlb_name}.state.json")

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True))
        os.replace(tmp, self.path)  # atomic

    # leader is chosen once and never re-rolled
    @property
    def leader(self) -> str | None:
        return self.data.get("leader")

    def set_leader(self, instance_id: str) -> None:
        if self.leader is None:
            self.data["leader"] = instance_id
            self.save()

    def step_done(self, name: str) -> bool:
        return self.data["steps"].get(name) == "done"

    def mark_step(self, name: str, status: str) -> None:
        self.data["steps"][name] = status
        self.save()

    def set_resource(self, key: str, value: Any) -> None:
        self.data["resources"][key] = value
        self.save()
