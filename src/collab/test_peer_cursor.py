"""No model or credentials required. Real CLI checks run separately on a provisioned node."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from collab import peer_cursor, peer_worker
from collab.peer_model import CURSOR, challenge, make_plan


class ProcessBoundary(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.binary = self.home/".local/share/cursor-agent/versions/test/cursor-agent"
        self.binary.parent.mkdir(parents=True)
        self.binary.touch()
        (self.binary.parent/"node").touch()
        self.auth = self.home/".config/cursor/auth.json"
        self.auth.parent.mkdir(parents=True)
        self.auth.touch(mode=0o600)
        self.prompt = "Synthetic only"

    @patch("collab.peer_cursor.sysconfig.get_config_var", return_value="x86_64-linux-gnu")
    def test_linux_uses_isolated_home_readonly_install_job_and_signin(self, _arch):
        with patch.dict(os.environ, {"HOME":str(self.home), "EXAMPLE":"private"}), \
                patch.object(sys,"platform","linux"), patch.object(peer_cursor,"BWRAP",sys.executable):
            with peer_cursor.invocation(str(self.binary), self.prompt) as (args, env, folder):
                self.assertIn("--unshare-all", args)
                self.assertIn("--die-with-parent",args)
                self.assertNotIn("--bind",args)
                self.assertNotIn("/usr/bin",args)
                self.assertNotIn("/usr/lib",args)
                self.assertNotIn("--approve-mcps",args)
                self.assertNotIn("--force",args)
                self.assertNotIn("disabled",args)
                self.assertEqual(args[args.index("--mode")+1], "ask")
                self.assertEqual(args[args.index("--workspace")+1],"/job")
                self.assertEqual(args[-1], self.prompt)
                self.assertNotIn("EXAMPLE",env)
                self.assertNotIn(str(self.home),env.values())
                self.assertNotIn(str(self.home),args)
                self.assertNotIn(str(self.home/".config"),args)
                for path in (str(self.binary.parent), str(self.auth),folder):
                    self.assertEqual(args[args.index(path)-1],"--ro-bind")
                self.assertEqual(stat.S_IMODE(Path(folder).stat().st_mode),0o500)
                self.assertFalse(list(Path(folder).iterdir()))
            self.assertFalse(Path(folder).exists())

    def test_linux_does_not_fall_back_when_missing_or_insecure(self):
        with patch.dict(os.environ, {"HOME":str(self.home)}),patch.object(sys,"platform","linux"):
            for tool,mode in ((str(self.home/"missing"),0o600),(sys.executable,0o644)):
                self.auth.chmod(mode)
                with self.assertRaises(ValueError), patch.object(peer_cursor,"BWRAP",tool):
                    with peer_cursor.invocation(str(self.binary),self.prompt):
                        self.fail()
            self.auth.chmod(0o600)
            with patch.object(peer_cursor,"BWRAP",sys.executable), self.assertRaises(ValueError):
                with peer_cursor.invocation(sys.executable,self.prompt):
                    self.fail()

    def test_macos_ask_has_no_user_workspace_or_disabled_sandbox(self):
        with patch.object(sys,"platform","darwin"), peer_cursor.invocation(str(self.binary),self.prompt) as ctx:
            args, env, folder = ctx
            self.assertEqual(args[args.index("--workspace")+1],folder)
            self.assertEqual(args[args.index("--sandbox")+1],"enabled")
            self.assertEqual(args[args.index("--mode")+1],"ask")
            self.assertNotIn("--force",args)
            self.assertNotIn("--approve-mcps",args)
            self.assertNotIn("COLLAB_ROOT",env)

    def test_model_input_no_peer_text_and_only_exact_answer_retained(self):
        plan = make_plan("p-"+"0"*28,"node_"+"1"*32,"node_"+"2"*32,"secret title",CURSOR,b"")
        prompt,expected = challenge(plan)
        self.assertNotIn("secret",prompt)
        self.assertEqual(peer_worker._answer(json.dumps({"type":"result","result":expected,
                                                        "irrelevant":"discard"})),expected)
        for invalid in ({}, {"type":"stream","result":expected},{"type":"result","result":12},
                        {"type":"result","result":expected,"is_error":True}):
            with self.assertRaises(ValueError):
                peer_worker._answer(json.dumps(invalid))

    def test_no_raw_stderr_in_errors(self):
        for text, exc in ((b"Workspace Trust Required",peer_worker.SetupFailure),
                          (b"Sandbox failed to start",peer_worker.SetupFailure),
                          (b"network unavailable",peer_worker.Interrupted),
                          (b"bwrap: error",peer_worker.SetupFailure),
                          (b"unknown",peer_worker.Interrupted)):
            with self.assertRaises(exc) as caught:
                peer_worker._classify(text+b" PRIVATE_PATH_AND_SECRET")
            self.assertNotIn("PRIVATE",str(caught.exception))

    def test_bounded_process_capture_and_cancel(self):
        for code,cancel,err in (
                ('print(\'{"type":"result","result":"42"}\')',False,None),
                ('import sys; sys.stderr.write("Workspace Trust Required");sys.exit(1)',False,peer_worker.SetupFailure),
                ('print("A"*200000)',False,peer_worker.Interrupted),
                ('import time; time.sleep(30)',True,peer_worker.Interrupted)):
            child = subprocess.Popen([sys.executable,"-B","-c",code],stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
            if err:
                with self.assertRaises(err):
                    peer_worker._collect(child,lambda:cancel)
            else:
                self.assertEqual(peer_worker._collect(child,lambda:cancel),"42")
            self.assertIsNotNone(child.poll())


if __name__ == "__main__":
    unittest.main()
