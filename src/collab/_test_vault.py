"""Fixture for synthetic test nodes only. No production switch can enable this backend."""

import tempfile
from pathlib import Path
from unittest.mock import patch

from collab import peer_vault


def install(folder):
    target = Path(folder)
    target.mkdir(mode=0o700, exist_ok=True)

    def vault(action, account, value):
        path = target / account
        if action == "lookup":
            return path.read_bytes() if path.exists() else None
        if action == "store":
            with path.open("xb") as handle:
                handle.write(value)
        if action == "delete":
            path.unlink(missing_ok=True)

    stub = patch.object(peer_vault, "_backend", vault)
    stub.start()
    return stub


def mock_vault(case):
    temporary = tempfile.TemporaryDirectory()
    case.addCleanup(temporary.cleanup)
    case.test_vault = temporary.name
    case.addCleanup(install(temporary.name).stop)



def seed_grants(store, peer, send, receive):
    import json
    with store.tx() as db:
        row = db.execute("SELECT outbound,inbound FROM links WHERE id=?", (peer,)).fetchone()
        out = json.dumps(list(dict.fromkeys(json.loads(row[0]) + send)))
        inc = json.dumps(list(dict.fromkeys(json.loads(row[1]) + receive)))
        db.execute("UPDATE links SET outbound=?,inbound=? WHERE id=?", (out, inc, peer))


def seed_pair(store, peer, label, key, send, receive, host=None, directory=None):
    store._register(peer, label, key, host, directory)
    seed_grants(store, peer, send, receive)
