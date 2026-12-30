"""Mac worktree acceptance using fixed test files. No live agent or real identity prompt.

The test-only runner replaces just the CLI. It executes the actual sandboxed
test entry points. The independent check and WT write follow the real flow.
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch

from device_preview import BODY, CHANGES, INPUT, MANIFEST, Preview, ROOT, git, prepare_home


def main():
    if not __debug__ or sys.platform != "darwin":
        raise SystemExit("Needs macOS and enabled assertions")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="collab-inventory-") as tmp, contextlib.ExitStack() as stack:
        home = Path(tmp).resolve()
        prepare_home(home, ROOT, "mac")
        from collab import owner_runner, owner_store, owner_view, peer_checks
        from collab.overlay import owner_api
        from collab.overlay.server import OverlayServer
        from collab.test_peer_direct import target

        node = Preview(home, ROOT, "mac", stack)
        repo = node.repo
        # The three target paths already have unpublished edits, including
        # one untracked name. They must neither travel nor be overwritten.
        (repo/"inventory.py").write_text("# staged draft\n")
        git(repo, "add", "inventory.py")
        (repo/"obsolete.txt").write_text("unstaged draft\n")
        (repo/"inventory.js").write_text("// untracked draft\n")
        def source_state():
            return (git(repo,"rev-parse","HEAD"), git(repo,"branch","--show-current"),
                    git(repo,"ls-files","--stage"), git(repo,"status","--porcelain"),
                    {p.name:p.read_bytes() for p in repo.iterdir() if p.is_file()})
        original = source_state()
        base = original[0]
        assert original[1] == "main" and "?? inventory.js" in original[3]
        tests = []

        # Record completed calls without substituting the sandbox or its results.
        real_run = peer_checks.run
        def observe(*args, **kwargs):
            result = real_run(*args, **kwargs)
            assert {r["runner"] for r in result} == {"node", "unittest"}
            assert all(r["state"] == "passed" and r["passed"] == r["total"] == 1 for r in result)
            tests.append(result)
            return result

        stack.enter_context(patch.object(peer_checks, "run", observe))
        stack.enter_context(patch.object(owner_runner, "targets", return_value=[
            target(node.grant, model="合成执行器")]))
        stack.enter_context(patch.object(owner_runner, "run", node.fake))
        stack.enter_context(patch.object(owner_api, "verify", node.confirm))
        server = stack.enter_context(OverlayServer(node.root, 0, quiet=True))
        owner = server.owner = owner_api.Owner(node.root)
        owner.start()
        stack.callback(owner.close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        stack.callback(server.shutdown)
        print(json.dumps(dict(url="http://127.0.0.1:%d" % server.server_address[1], task=BODY,
                              manifest=MANIFEST, version_id=node.version, base=base)), flush=True)
        for line in sys.stdin:
            stage = line.strip()
            count = ("reply", "pickup", "verify", "accept", "apply").index(stage) + 1
            assert node.calls == ["task"] and node.auth == count
            assert len(tests) == (1 if count < 3 else 2) and tests[0] == tests[-1]
            summary, = owner_view.messages(node.root, "default")["rows"]
            row = owner_store.fetch(node.root, "local", summary["id"])
            assert row["flow"] == "local" and row["agent"] == "codex"
            assert row["status"] == "complete" and row["snapshot_id"] and not summary["invalid"]
            msg = owner_store.payload(row)
            assert msg["base"] == base and msg["body"] == BODY
            assert owner_store.unpack(row["result"])["changes"] == CHANGES
            assert bool(row["picked"]) == (count >= 2)
            assert row["verification"] == ("passed" if count >= 3 else None)
            assert row["verdict"] == ("accept" if count >= 4 else None)
            assert row["material"] == ("ready" if count == 5 else None)
            roots = [r[9:] for r in git(repo,"worktree","list","--porcelain").splitlines()
                     if r.startswith("worktree ")]
            assert len(roots) == (2 if count == 5 else 1)
            assert source_state() == original
            assert not any(draft in row["payload"] for draft in ("staged draft","untracked draft"))
            for name, text in INPUT.items():
                assert msg["bundle"]["files" if name in CHANGES else "tests"][name] == text
            if count == 5:
                tree = Path(owner_store.unpack(row["tree"])["path"]).resolve(strict=True)
                assert home in tree.parents and repo not in tree.parents and repo != tree and str(tree) in roots
                assert git(tree, "rev-parse", "HEAD") == base and git(tree,"branch","--show-current") != "main"
                assert not git(tree, "diff", "--cached", "--name-only")
                actual = {r.split(maxsplit=1)[1] for r in git(tree,"status","--porcelain").splitlines()}
                assert actual == set(CHANGES)
                for name, content in {**INPUT, **CHANGES}.items():
                    if content is None:
                        assert not (tree/name).exists()
                    else:
                        assert (tree/name).read_text() == content
            print(json.dumps(dict(call=row["call_id"], run=row["run_id"], snapshot=row["snapshot_id"],
                                  decisions=node.auth, tests=tests[-1], checks=len(tests), launches=len(node.calls),
                                  worktrees=len(roots), unchanged=True)), flush=True)


if __name__ == "__main__":
    main()
