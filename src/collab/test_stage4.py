"""阶段 4 单测：集中式 CLI 适配器注册、安全渲染、一键自接入、无硬编码用户目录校验。"""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from collab import adapters, cli, registry, runners, schema, watch
from collab.overlay import data as overlay_data
from collab.overlay import server as overlay_server


class Stage4Case(unittest.TestCase):
    def setUp(self) -> None:
        from collab._test_vault import mock_vault
        mock_vault(self)
        self._repo = Path(__file__).resolve().parents[2]
        self._tmp = tempfile.TemporaryDirectory(dir=self._repo)
        self.root = Path(self._tmp.name)
        self._old_env = {
            k: os.environ.get(k)
            for k in (
                "COLLAB_ROOT",
                "COLLAB_CODEX_PROBE",
                "COLLAB_AGY_LIVE_QUOTA_DISABLE",
                "COLLAB_CODEX_SESSIONS_DIR",
            )
        }
        os.environ["COLLAB_ROOT"] = str(self.root)
        os.environ["COLLAB_CODEX_PROBE"] = "0"
        os.environ["COLLAB_AGY_LIVE_QUOTA_DISABLE"] = "1"
        os.environ["COLLAB_CODEX_SESSIONS_DIR"] = str(self.root / "no-codex-sessions")
        codex_probe_mod = __import__("collab.codex_probe", fromlist=["reset_runtime_state"])
        codex_probe_mod.reset_runtime_state()

    def tearDown(self) -> None:
        for k, val in self._old_env.items():
            if val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = val
        self._tmp.cleanup()

    def test_custom_runner_register_list_replace_remove_and_security(self) -> None:
        # 拒绝内置或保留名称、shell 包装器、危险跳过标志、未知占位符、缺输入占位符与空字节
        for bad_id in ("codex", "agy", "cursor-cli", "cursor", "api", "plan", "BadName"):
            with self.assertRaises(ValueError):
                adapters.register_runner(self.root, bad_id, ["mycli", "-p", "{prompt}"])

        for bad_argv in (
            ["bash", "-c", "{prompt}"],
            ["/bin/zsh", "-c", "{prompt}"],
            ["nice", "bash", "-c", "{prompt}"],
            ["timeout", "10", "sh", "-c", "{prompt}"],
            ["python3", "-c", "{prompt}"],
            ["python3", "{input_path}"],
            ["node", "-e", "{prompt}"],
            ["env", "FOO=1", "mycli", "{prompt}"],
            ["sudo", "mycli", "{prompt}"],
            ["mycli", "--force", "{prompt}"],
            ["mycli", "--yolo=true", "{prompt}"],
            ["mycli", "--dangerously-skip-permissions", "{prompt}"],
            ["mycli", "-p", "{evil}"],
            ["mycli", "--version"],
            ["mycli", "bad\x00arg", "{prompt}"],
        ):
            with self.assertRaises(ValueError):
                adapters.register_runner(self.root, "custom-bad", bad_argv)

        dummy_script = self.root / "dummy_bot.py"
        dummy_script.write_text("import sys; print(sys.argv[-1])\n", encoding="utf-8")
        rc = cli.main(
            [
                "runner",
                "register",
                "mybot",
                "--cmd",
                sys.executable,
                "--arg",
                str(dummy_script),
                "--arg",
                "{prompt}",
                "--readonly",
                "--desc",
                "测试自定义只读机器人",
            ]
        )
        self.assertEqual(rc, 0)
        self.assertIn("mybot", adapters.all_runnable_clis(self.root))

        # 重复注册默认拒绝；--replace 可更新
        with self.assertRaises(ValueError):
            adapters.register_runner(self.root, "mybot", ["mybot", "-p", "{prompt}"])
        updated = adapters.register_runner(
            self.root,
            "mybot",
            ["mybot", "--model", "{model}", "-p", "{prompt}"],
            readonly=False,
            default_model="fast-1",
            replace=True,
        )
        self.assertFalse(updated["readonly"])

        # list --json 同时返回内置与自定义条目
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cli.main(["runner", "list", "--json"]), 0)
        listed = json.loads(buf.getvalue())
        by_id = {row["id"]: row for row in listed}
        self.assertTrue(by_id["codex"]["builtin"])
        self.assertFalse(by_id["mybot"]["builtin"])

        # 禁止移除内置，允许移除自定义
        with self.assertRaises(ValueError):
            adapters.remove_runner(self.root, "codex")
        self.assertEqual(cli.main(["runner", "remove", "mybot"]), 0)
        self.assertNotIn("mybot", adapters.all_runnable_clis(self.root))

    def test_custom_runner_end_to_end_json_unwrap_and_prompt_with_force_word(self) -> None:
        worker_script = self.root / "fake_agent.py"
        worker_script.write_text(
            "import json, sys\n"
            "prompt = sys.argv[-1]\n"
            "print(json.dumps({'result': f'ECHO:{prompt.splitlines()[-1]}', 'is_error': False}, ensure_ascii=False))\n",
            encoding="utf-8",
        )
        argv_json = json.dumps([sys.executable, str(worker_script), "-p", "{prompt}"])
        self.assertEqual(
            cli.main(
                [
                    "runner",
                    "register",
                    "echo-bot",
                    "--argv-json",
                    argv_json,
                    "--readonly",
                    "--result-key",
                    "result",
                    "--desc",
                    "JSON回显测试",
                ]
            ),
            0,
        )

        # 任务正文包含 "--force" 不应误伤拦截（仅模板本身禁止）
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(
                [
                    "post",
                    "call",
                    "--from",
                    "agy",
                    "--to",
                    "codex",
                    "--cli",
                    "echo-bot",
                    "--subject",
                    "调用自定义CLI",
                    "--prompt",
                    "请不要传入 --force 并返回 hello",
                    "--force",
                ]
            )
        self.assertEqual(rc, 0)
        msg_id = buf.getvalue().splitlines()[0].strip()

        self.assertEqual(cli.main(["run", msg_id]), 0)
        _path, msg = schema.find_message(self.root, msg_id)
        self.assertEqual(msg["status"], "done")
        out_text = Path(msg["call"]["output_path"]).read_text(encoding="utf-8")
        self.assertIn("ECHO:请不要传入 --force 并返回 hello", out_text)

        # 确认 overlay 数据统计纳入自定义 CLI 调用
        quota_payload = overlay_data.build_quota_payload(self.root, probe_codex=False)
        self.assertEqual(quota_payload["distribution"]["by_from"]["agy"], 1)
        self.assertEqual(quota_payload["distribution"]["by_to"]["codex"], 1)

        # run_saved 运行期复核路径边界：若磁盘留言的 output_path 被篡改为 /tmp，拒绝执行
        tampered_buf = io.StringIO()
        with contextlib.redirect_stdout(tampered_buf):
            cli.main(
                [
                    "post",
                    "call",
                    "--from",
                    "agy",
                    "--to",
                    "codex",
                    "--cli",
                    "echo-bot",
                    "--subject",
                    "篡改路径防护",
                    "--prompt",
                    "ok",
                    "--force",
                ]
            )
        tampered_id = tampered_buf.getvalue().splitlines()[0].strip()
        msg_path, tampered_msg = schema.find_message(self.root, tampered_id)
        tampered_msg["call"]["output_path"] = "/tmp/escape.txt"
        registry.write_json(msg_path, tampered_msg)
        with self.assertRaises(ValueError):
            runners.run_saved(self.root, tampered_id)

    def test_watch_dispatch_respects_custom_runner_readonly_flag(self) -> None:
        script = self.root / "custom_ro_rw.py"
        script.write_text("import sys; print('OK:' + sys.argv[-1])\n", encoding="utf-8")

        self.assertEqual(
            cli.main(
                [
                    "agent",
                    "register",
                    "bot-rw",
                    "--short",
                    "Br",
                    "--wake",
                    "dispatch",
                    "--join",
                    "default",
                ]
            ),
            0,
        )
        adapters.register_runner(
            self.root,
            "rw-cli",
            [sys.executable, str(script), "{prompt}"],
            readonly=False,
        )
        adapters.register_runner(
            self.root,
            "ro-cli",
            [sys.executable, str(script), "{prompt}"],
            readonly=True,
        )

        # readonly=False 的自定义 CLI 在 allow_writes=False 下必须被 watch_once 拦截
        buf_rw = io.StringIO()
        with contextlib.redirect_stdout(buf_rw):
            cli.main(
                [
                    "post",
                    "call",
                    "--from",
                    "agy",
                    "--to",
                    "bot-rw",
                    "--cli",
                    "rw-cli",
                    "--subject",
                    "可写自定义",
                    "--prompt",
                    "write check",
                ]
            )
        id_rw = buf_rw.getvalue().splitlines()[0].strip()

        res_blocked = watch.watch_once(self.root, project="default", dispatch=True, allow_writes=False)
        self.assertEqual(res_blocked["dispatched"], [])
        self.assertTrue(any(s["id"] == id_rw and s["reason"] == "write_requires_approval" for s in res_blocked["skipped"]))

        # readonly=True 且 sandbox=read-only 允许自动派发执行
        buf_ro = io.StringIO()
        with contextlib.redirect_stdout(buf_ro):
            cli.main(
                [
                    "post",
                    "call",
                    "--from",
                    "agy",
                    "--to",
                    "bot-rw",
                    "--cli",
                    "ro-cli",
                    "--subject",
                    "只读自定义",
                    "--prompt",
                    "ro check",
                ]
            )
        id_ro = buf_ro.getvalue().splitlines()[0].strip()
        res_ok = watch.watch_once(self.root, project="default", dispatch=True, allow_writes=False)
        self.assertTrue(any(d["id"] == id_ro and d["status"] == "done" for d in res_ok["dispatched"]))

        # 显式 allow_writes=True 后可写自定义任务也放行
        res_rw_ok = watch.watch_once(self.root, project="default", dispatch=True, allow_writes=True)
        self.assertTrue(any(d["id"] == id_rw and d["status"] == "done" for d in res_rw_ok["dispatched"]))

    def test_new_agent_self_onboarding_and_bad_join_atomicity(self) -> None:
        # --join 不存在项目时必须在写 agents.json 之前失败
        rc_fail = cli.main(
            ["agent", "register", "ghost", "--short", "Gh", "--join", "no-such-project"]
        )
        self.assertEqual(rc_fail, 2)
        self.assertNotIn("ghost", registry.read(self.root))

        # --join 包含已归档项目时也必须整体回滚，不能留下只加入默认项目的半成品
        archived_proj = schema.projects.create_project(self.root, "已归档测试项目", ["agy"])
        schema.projects.update_project(self.root, archived_proj["id"], archived=True)
        rc_arch = cli.main(
            [
                "agent",
                "register",
                "ghost2",
                "--short",
                "G2",
                "--join",
                "default",
                "--join",
                archived_proj["id"],
            ]
        )
        self.assertEqual(rc_arch, 2)
        self.assertNotIn("ghost2", registry.read(self.root))
        self.assertNotIn("ghost2", schema.projects.get_project(self.root, "default")["collaborators"])

        # 正常一键注册并加入默认项目
        rc_ok = cli.main(
            [
                "agent",
                "register",
                "claude-helper",
                "--short",
                "Cl",
                "--wake",
                "dispatch",
                "--join",
                "default",
            ]
        )
        self.assertEqual(rc_ok, 0)
        agents = registry.read(self.root)
        self.assertEqual(agents["claude-helper"]["wake_mode"], "dispatch")
        self.assertIn("claude-helper", schema.projects.get_project(self.root, "default")["collaborators"])

        # 自助查看 guide --json
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cli.main(["guide", "--json"]), 0)
        guide = json.loads(buf.getvalue())
        self.assertEqual(Path(guide["workspace_root"]).resolve(), self.root.resolve())
        self.assertTrue(any(a["id"] == "claude-helper" for a in guide["agents"]))
        self.assertIn("--join default", guide["onboarding"]["register_identity"])

        # 新代理可立即主动向其他成员发 call
        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf):
            rc_call = cli.main(
                [
                    "post",
                    "call",
                    "--from",
                    "claude-helper",
                    "--to",
                    "cursor-cli",
                    "--cli",
                    "api",
                    "--model",
                    "demo-alias",
                    "--subject",
                    "新成员首条协作调用",
                    "--prompt",
                    "你好，这是来自新成员的任务。",
                ]
            )
        self.assertEqual(rc_call, 0)
        msg_id = out_buf.getvalue().splitlines()[0].strip()
        _path, msg = schema.find_message(self.root, msg_id)
        self.assertEqual(msg["from"], "claude-helper")

    def test_isolated_alternate_home_subprocess_and_no_hardcoded_user_paths(self) -> None:
        import re

        # 1) 源码/脚本/打包文档检查：git 仓扫描全部受控文件且禁止跟踪头像 PNG；运行副本仅扫源代码与模板文档
        path_leak_re = re.compile(r"/(?:Users|home|Volumes)/[A-Za-z0-9._-]+")
        hits: list[str] = []
        if (self._repo / ".git").exists():
            ls_res = subprocess.run(
                ["git", "-C", str(self._repo), "ls-files"],
                capture_output=True,
                text=True,
                check=True,
            )
            tracked_paths = [self._repo / rel for rel in ls_res.stdout.splitlines() if rel.strip()]
            self.assertEqual(
                [
                    p for p in tracked_paths
                    if (
                        "collab/overlay/assets/" in p.as_posix()
                        or p.relative_to(self._repo).parts[:1] == ("avatars",)
                    )
                    and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
                ],
                [],
            )
            candidates = tracked_paths
        else:
            candidates = [
                self._repo / "bin" / "collab",
                self._repo / "macos" / "build.sh",
                self._repo / "README.md",
                self._repo / "pyproject.toml",
                self._repo / "Agent_Description" / "TEMPLATE.md",
                self._repo / "Agent_Description" / "collab.md",
                *(p for p in (self._repo / "src" / "collab").rglob("*") if "__pycache__" not in p.parts),
                *(self._repo / "macos" / "Sources").rglob("*"),
            ]
        for path in candidates:
            if not path.is_file():
                continue
            if path.suffix in (".py", ".md", ".html", ".swift", ".sh", ".toml") or path.parts[-2:] == ("bin", "collab"):
                text = path.read_text(encoding="utf-8", errors="ignore")
                if path_leak_re.search(text):
                    hits.append(str(path.relative_to(self._repo)))
        self.assertEqual(hits, [], f"发现残留本机路径：{hits}")

        # 2) 使用完全独立的临时 HOME + COLLAB_ROOT 跑通完整新用户全流程子进程测试
        collab_bin = self._repo / "bin" / "collab"
        with tempfile.TemporaryDirectory(prefix="collab_alt_home_") as tmp_home_str:
            alt_home = Path(tmp_home_str).resolve()
            alt_ws = alt_home / "ws"
            alt_ws.mkdir(parents=True, exist_ok=True)
            worker = alt_ws / "echo_runner.py"
            worker.write_text("import sys; print('ALT_HOME:' + sys.argv[-1])\n", encoding="utf-8")

            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(alt_home),
                "COLLAB_ROOT": str(alt_ws),
                "COLLAB_CODEX_PROBE": "0",
                "COLLAB_AGY_LIVE_QUOTA_DISABLE": "1",
                "COLLAB_CODEX_SESSIONS_DIR": str(alt_home / "no_sessions"),
            }

            def run_cli(*argv: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, str(collab_bin), *argv],
                    cwd=str(alt_ws),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )

            p_res = run_cli("path")
            self.assertEqual(Path(p_res.stdout.strip()).resolve(), alt_ws)

            g_res = run_cli("guide", "--json")
            guide = json.loads(g_res.stdout)
            self.assertEqual(Path(guide["workspace_root"]).resolve(), alt_ws)

            run_cli("agent", "register", "qwen", "--short", "Qw", "--wake", "dispatch", "--join", "default")
            run_cli(
                "runner",
                "register",
                "qwen-cli",
                "--argv-json",
                json.dumps([sys.executable, str(worker), "{prompt}"]),
                "--readonly",
            )
            call_res = run_cli(
                "post",
                "call",
                "--from",
                "agy",
                "--to",
                "qwen",
                "--cli",
                "qwen-cli",
                "--subject",
                "可移植性验证",
                "--prompt",
                "portable-ok",
            )
            msg_id = call_res.stdout.splitlines()[0].strip()

            watch_res = run_cli("watch", "--project", "default", "--dispatch", "--once", "--json")
            watch_data = json.loads(watch_res.stdout)
            self.assertTrue(any(d["id"] == msg_id and d["status"] == "done" for d in watch_data["dispatched"]))

            ctx_res = run_cli("context", "--project", "default", "--agent", "qwen", "--json")
            ctx_data = json.loads(ctx_res.stdout)
            self.assertGreaterEqual(len(ctx_data["timeline"]), 1)

            pulse_res = run_cli("pulse", "--project", "default", "--json")
            self.assertTrue(json.loads(pulse_res.stdout)["ok"])

    def test_independent_api_bindings_and_security_boundaries(self) -> None:
        from collab import api_channel

        # 1) api serve 非回环地址无令牌时必须拒绝
        with self.assertRaises(ValueError):
            api_channel.BridgeServer(None, "0.0.0.0", 8787, None, root=self.root)

        # 2) watch.is_readonly_call 必须拦截 output_path 落在当前协作目录之外的任务
        outside = self.root.parent / "outside_watch.txt"
        self.assertFalse(
            watch.is_readonly_call({"cli": "api", "output_path": str(outside)}, root=self.root)
        )
        self.assertTrue(
            watch.is_readonly_call({"cli": "api", "output_path": str(self.root / "ok.txt")}, root=self.root)
        )

        # 3) 多个 (key, base_url, model) 独立绑定：同 provider 两模型共用 --key-env，另一 provider 用独立 --key-stdin 与 base_url
        old_priv = os.environ.get("COLLAB_PRIVATE_DIR")
        old_key = os.environ.get("PROV_SHARED_KEY")
        priv_tmp = tempfile.TemporaryDirectory(prefix="collab_priv_stage4_")
        try:
            os.environ["COLLAB_PRIVATE_DIR"] = str(Path(priv_tmp.name).resolve())
            os.environ["PROV_SHARED_KEY"] = "shared-prov-token-111"

            self.assertEqual(
                cli.main(
                    [
                        "api",
                        "add-model",
                        "m-fast",
                        "--model",
                        "model-a-fast",
                        "--base-url",
                        "https://provider-a.example/v1",
                        "--key-env",
                        "PROV_SHARED_KEY",
                    ]
                ),
                0,
            )
            self.assertEqual(
                cli.main(
                    [
                        "api",
                        "add-model",
                        "m-deep",
                        "--model",
                        "model-a-deep",
                        "--base-url",
                        "https://provider-a.example/v1",
                        "--key-env",
                        "PROV_SHARED_KEY",
                    ]
                ),
                0,
            )
            with patch("sys.stdin", io.StringIO("prov-b-secret-222\n")):
                self.assertEqual(
                    cli.main(
                        [
                            "api",
                            "add-model",
                            "m-other",
                            "--model",
                            "model-b-pro",
                            "--base-url",
                            "https://provider-b.example/v1",
                            "--key-stdin",
                        ]
                    ),
                    0,
                )

            seen_calls = []

            def fake_open(req, **kwargs):
                seen_calls.append(
                    (
                        req.full_url,
                        req.get_header("Authorization"),
                        json.loads(req.data.decode("utf-8"))["model"],
                    )
                )
                return io.BytesIO(json.dumps({"choices": [{"message": {"content": "API_OK"}}]}).encode("utf-8"))

            with patch("urllib.request.OpenerDirector.open", side_effect=fake_open):
                for alias in ("m-fast", "m-other"):
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        self.assertEqual(
                            cli.main(
                                [
                                    "post",
                                    "call",
                                    "--from",
                                    "agy",
                                    "--to",
                                    "codex",
                                    "--cli",
                                    "api",
                                    "--model",
                                    alias,
                                    "--subject",
                                    f"api-{alias}",
                                    "--prompt",
                                    "ping",
                                    "--force",
                                ]
                            ),
                            0,
                        )
                    mid = buf.getvalue().splitlines()[0].strip()
                    done = runners.run_saved(self.root, mid)
                    self.assertEqual(done["status"], "done")

            self.assertEqual(
                seen_calls,
                [
                    ("https://provider-a.example/v1/chat/completions", "Bearer shared-prov-token-111", "model-a-fast"),
                    ("https://provider-b.example/v1/chat/completions", "Bearer prov-b-secret-222", "model-b-pro"),
                ],
            )
        finally:
            if old_priv is None:
                os.environ.pop("COLLAB_PRIVATE_DIR", None)
            else:
                os.environ["COLLAB_PRIVATE_DIR"] = old_priv
            if old_key is None:
                os.environ.pop("PROV_SHARED_KEY", None)
            else:
                os.environ["PROV_SHARED_KEY"] = old_key
            priv_tmp.cleanup()

    def test_release_exports_env_isolation_and_overlay_pid_root_isolation(self) -> None:
        import importlib
        import collab
        from collab import api_channel

        # 1) 顶层导出全部真实可导入，无已移除的 plan 模块
        self.assertEqual(collab.__all__, ["schema", "runners", "api_channel"])
        for sym in collab.__all__:
            importlib.import_module(f"collab.{sym}")
            self.assertTrue(hasattr(collab, sym))

        # 2) load_default_api_config 禁止 COLLAB_API_* 与 OPENAI_* 跨变量族混用
        with self.assertRaises(RuntimeError):
            api_channel.load_default_api_config(
                environ={"COLLAB_API_BASE_URL": "https://provider-a.example/v1", "OPENAI_API_KEY": "sk-dummy-1234"}
            )
        base, key, model = api_channel.load_default_api_config(
            environ={"OPENAI_BASE_URL": "https://provider-b.example/v1/", "OPENAI_API_KEY": "openai-key-1234", "OPENAI_MODEL": "m2"}
        )
        self.assertEqual((base, key, model), ("https://provider-b.example/v1", "openai-key-1234", "m2"))

        # 3) BridgeServer.authorized 校验令牌
        bridge = api_channel.BridgeServer(None, "0.0.0.0", 8787, local_token="tok-xyz-999", root=self.root)
        self.assertTrue(bridge.authorized("Bearer tok-xyz-999"))
        self.assertFalse(bridge.authorized("Bearer wrong-tok"))
        self.assertFalse(bridge.authorized(None))

        # 4) overlay _pid_is_collab_overlay 按 root 精确隔离，避免前缀碰撞与跨实例误杀
        other_root = (self.root.parent / "other_ws").resolve()
        prefix_root = Path(f"{self.root.resolve()}2")
        fake_other = subprocess.CompletedProcess(
            args=["/bin/ps"],
            returncode=0,
            stdout=f"python3 -m collab overlay serve --root {other_root} --port 18791\n",
            stderr="",
        )
        fake_prefix = subprocess.CompletedProcess(
            args=["/bin/ps"],
            returncode=0,
            stdout=f"python3 -m collab overlay serve --root {prefix_root} --port 18792\n",
            stderr="",
        )
        fake_mine = subprocess.CompletedProcess(
            args=["/bin/ps"],
            returncode=0,
            stdout=f"python3 -m collab overlay serve --root {self.root.resolve()} --port 18790\n",
            stderr="",
        )
        with patch.object(overlay_server, "_pid_alive", return_value=True):
            with patch("subprocess.run", return_value=fake_other):
                self.assertFalse(overlay_server._pid_is_collab_overlay(12345, self.root))
            with patch("subprocess.run", return_value=fake_prefix):
                self.assertFalse(overlay_server._pid_is_collab_overlay(12345, self.root))
            with patch("subprocess.run", return_value=fake_mine):
                self.assertTrue(overlay_server._pid_is_collab_overlay(12345, self.root))


class OverlayPIDTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.pid_path = self.root / ".collab_overlay.pid"
        self.pid = 12345

    def test_pid_alive_distinguishes_permission_denied_and_missing_process(self) -> None:
        cases = (
            (PermissionError(errno.EPERM, "permission denied"), True),
            (ProcessLookupError(errno.ESRCH, "no such process"), False),
        )
        for error, alive in cases:
            with self.subTest(error=error), patch.object(os, "kill", side_effect=error) as kill:
                self.assertIs(overlay_server._pid_alive(self.pid), alive)
                kill.assert_called_once_with(self.pid, 0)

    def test_pid_alive_rejects_nonpositive_pids_without_signalling(self) -> None:
        with patch.object(os, "kill") as kill:
            self.assertFalse(overlay_server._pid_alive(0))
            self.assertFalse(overlay_server._pid_alive(-1))
        kill.assert_not_called()

    def test_stop_preserves_pid_file_for_uninspectable_process(self) -> None:
        overlay_server._write_pid_file(self.root, self.pid, 18790)
        original = self.pid_path.read_bytes()
        stderr = io.StringIO()
        with (
            patch.object(overlay_server, "_inspect_overlay_pid", return_value="unknown") as inspect,
            patch.object(os, "kill") as kill,
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(overlay_server.stop_overlay_daemon(self.root), 1)
        inspect.assert_called_once_with(self.pid, self.root)
        kill.assert_not_called()
        self.assertEqual(self.pid_path.read_bytes(), original)
        self.assertIn("已保留 .collab_overlay.pid", stderr.getvalue())

    def test_status_reports_uninspectable_process_as_unknown(self) -> None:
        overlay_server._write_pid_file(self.root, self.pid, 18791)
        stdout = io.StringIO()
        with (
            patch.object(overlay_server, "_inspect_overlay_pid", return_value="unknown"),
            contextlib.redirect_stdout(stdout),
        ):
            self.assertEqual(overlay_server.status_overlay_daemon(self.root), 0)
        self.assertIn(f"状态未知（pid={self.pid}", stdout.getvalue())
        self.assertIn("http://127.0.0.1:18791", stdout.getvalue())
        self.assertNotIn("残留 PID 文件", stdout.getvalue())
        self.assertNotIn("未运行", stdout.getvalue())

    def test_pid_file_cleanup_only_removes_matching_pid(self) -> None:
        overlay_server._write_pid_file(self.root, self.pid, 18790)
        newer_pid = self.pid + 1
        overlay_server._write_pid_file(self.root, newer_pid, 18791)
        original = self.pid_path.read_bytes()
        overlay_server._remove_pid_file_if_owned(self.root, self.pid)
        self.assertEqual(self.pid_path.read_bytes(), original)
        overlay_server._remove_pid_file_if_owned(self.root, newer_pid)
        self.assertFalse(self.pid_path.exists())

    def test_serve_writes_pid_file_after_binding_and_cleans_up_on_return(self) -> None:
        port = 18791
        previous_sigterm = signal.getsignal(signal.SIGTERM)
        with patch.object(overlay_server, "OverlayServer") as bind, contextlib.redirect_stdout(io.StringIO()):
            server = bind.return_value
            server.server_address = (overlay_server.DEFAULT_HOST, port)

            def bind_server(root, requested_port):
                self.assertEqual((root, requested_port), (self.root, 0))
                self.assertFalse(self.pid_path.exists())
                return server

            def serve_forever():
                info = json.loads(self.pid_path.read_text(encoding="utf-8"))
                self.assertEqual((info["pid"], info["port"]), (os.getpid(), port))

            bind.side_effect = bind_server
            server.serve_forever.side_effect = serve_forever
            self.assertEqual(overlay_server.serve_overlay(self.root, 0), 0)
        server.serve_forever.assert_called_once_with()
        server.server_close.assert_called_once_with()
        self.assertEqual(signal.getsignal(signal.SIGTERM), previous_sigterm)
        self.assertFalse(self.pid_path.exists())

    def test_overlay_server_binds_without_reverse_dns_lookup(self) -> None:
        # 绑定回环地址时不能做主机名反查：反查慢的机器上会让浮层卡几十秒才启动
        import socket

        try:
            with patch.object(socket, "getfqdn", side_effect=AssertionError("不应反查主机名")):
                with overlay_server.OverlayServer(self.root, 0) as server:
                    self.assertEqual(server.server_name, overlay_server.DEFAULT_HOST)
                    self.assertEqual(server.server_port, server.server_address[1])
                    self.assertGreater(server.server_port, 0)
        except PermissionError as exc:
            self.skipTest(f"Sandbox prevents binding a loopback socket: {exc}")

    def test_serve_publishes_bound_port_and_removes_pid_file_on_sigterm(self) -> None:
        try:
            with overlay_server.OverlayServer(self.root, 0):
                pass
        except PermissionError as exc:
            self.skipTest(f"Sandbox prevents binding a loopback socket: {exc}")

        src = Path(__file__).resolve().parents[1]
        env = {**os.environ, "PYTHONPATH": str(src)}
        command = [sys.executable, "-m", "collab", "overlay", "serve", "--root", str(self.root), "--port", "0"]
        with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
            try:
                # 正常一秒内就会发布；上限放宽是为了慢机器上不误报
                deadline = time.monotonic() + 30.0
                while not self.pid_path.is_file():
                    if proc.poll() is not None:
                        _, stderr = proc.communicate()
                        self.fail(f"Overlay exited before publishing its PID file: {stderr}")
                    if time.monotonic() >= deadline:
                        self.fail("Overlay did not publish its PID file")
                    time.sleep(0.05)

                info = json.loads(self.pid_path.read_text(encoding="utf-8"))
                self.assertEqual(info["pid"], proc.pid)
                self.assertEqual(info["host"], overlay_server.DEFAULT_HOST)
                self.assertEqual(info["root"], str(self.root))
                self.assertGreater(info["port"], 0)
                proc.terminate()
                stdout, stderr = proc.communicate(timeout=30.0)
                self.assertEqual(proc.returncode, 0, stderr)
                self.assertIn(f"http://{info['host']}:{info['port']}", stdout)
                self.assertFalse(self.pid_path.exists())
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)

    def test_serve_bind_failure_preserves_existing_pid_file(self) -> None:
        overlay_server._write_pid_file(self.root, self.pid, 18790)
        original = self.pid_path.read_bytes()

        def fail_bind(root, port):
            self.assertEqual((root, port), (self.root, 18790))
            self.assertEqual(self.pid_path.read_bytes(), original)
            raise OSError(errno.EADDRINUSE, "address already in use")

        with patch.object(overlay_server, "OverlayServer", side_effect=fail_bind), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(overlay_server.serve_overlay(self.root, 18790), 1)
        self.assertEqual(self.pid_path.read_bytes(), original)

    def test_stop_waits_for_pid_to_exit_before_removing_pid_file(self) -> None:
        overlay_server._write_pid_file(self.root, self.pid, 18790)
        alive = iter([True, True, False])

        def check_alive(pid):
            self.assertEqual(pid, self.pid)
            self.assertTrue(self.pid_path.is_file())
            return next(alive)

        with (
            patch.object(overlay_server, "_inspect_overlay_pid", return_value="match"),
            patch.object(overlay_server, "_pid_alive", side_effect=check_alive) as pid_alive,
            patch.object(overlay_server.time, "sleep") as sleep,
            patch.object(os, "kill") as kill,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(overlay_server.stop_overlay_daemon(self.root), 0)
        kill.assert_called_once_with(self.pid, signal.SIGTERM)
        self.assertEqual(pid_alive.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertFalse(self.pid_path.exists())
