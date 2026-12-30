"""Emit the Codex weekly window as a Collab command quota snapshot."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from collab.codex_probe import probe_codex

if __name__ == "__main__":
    reading = probe_codex()
    if not reading or reading["quota_week_remaining_pct"] is None:
        sys.exit("Codex did not return a weekly quota")
    print(json.dumps({
        "updated_at": reading["updated_at"],
        "plan_type": reading["plan_type"],
        "status_note": "已读取 Codex 每周额度",
        "cycles": [{
            "id": "week",
            "remaining_pct": reading["quota_week_remaining_pct"],
            "reset_at": reading["reset_week_at"],
        }],
    }))
