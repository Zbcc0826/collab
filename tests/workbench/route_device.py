"""Pinned SSH fixture for independent review. Requires explicit opt-in via four preview settings.

Use a previously verified, isolated Linux checkout. These are test-only settings,
not overlay settings. Never point this at a running node or a business project.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import two_machines


def main():
    if not __debug__:
        raise SystemExit("Assertions required")
    os.umask(0o077)
    opt = SimpleNamespace(host=os.environ["QA_SSH_HOST"], preview=os.environ["QA_PREVIEW_DIR"],
                          build=os.environ["QA_PREVIEW_BUILD"], baseline=Path(os.environ["QA_V1_CHECKOUT"]),
                          cases=("22","21","12","11"))
    out = Path("qa-routes")
    out.mkdir(mode=0o700)
    receipts = []

    def capture(mac, linux):
        assert mac["platform"] == "macos" and linux["platform"] == "linux"
        assert mac["version"] == linux["version"] and mac["id"] != linux["id"]
        assert mac["peer"] == linux["id"] and linux["peer"] == mac["id"]
        assert mac["out"] == linux["in"] and linux["out"] == mac["in"]
        assert mac["out"]["agent"] == "cursor-cli" and linux["out"]["agent"] == "codex"
        assert mac["out"]["run"] != linux["out"]["run"]
        assert mac["out"]["snapshot"] != linux["out"]["snapshot"]
        for item in (mac, linux):
            name = "route-" + item["platform"] + ".json"
            data = (json.dumps(item, sort_keys=True, indent=2) + "\n").encode()
            with (out/name).open("xb") as stream:
                stream.write(data)
            print("SHA256", name, hashlib.sha256(data).hexdigest(), flush=True)
            receipts.append(item["platform"])

    two_machines.run(opt, capture=capture)
    assert receipts == ["macos","linux"]
    for name in receipts:
        print("PASS", name, "paired owner dispatch, pickup and independent tests")
    print("PASS v1 on either or both devices, file and review intact, no unsupported dispatch")


if __name__ == "__main__":
    main()
