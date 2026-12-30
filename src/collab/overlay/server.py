"""协作台群聊浮层本地 HTTP 服务（仅监听 127.0.0.1，提供状态查询与工单、项目控制）。"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shlex
import signal
import stat
import subprocess
import sys
import threading
import time
from contextlib import suppress
from http.client import HTTPConnection, HTTPException
import socketserver
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse, urlsplit

from collab import mail, projects, pulse, registry, runners, schema
from collab.overlay import data as overlay_data
from collab.overlay import history, peer_api, scene_api

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18790
UI_HTML_PATH = Path(__file__).resolve().parent / "ui.html"
ASSETS_DIR = Path(__file__).resolve().parent / "assets"
ALLOWED_ASSET_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".webp": "image/webp",
}


def resolve_port(explicit_port: int | None = None) -> int:
    """解析端口，优先命令行参数，其次 COLLAB_OVERLAY_PORT，默认 18790。"""
    raw: Any = explicit_port
    if raw is None:
        env_val = (os.environ.get("COLLAB_OVERLAY_PORT") or "").strip()
        raw = env_val if env_val else DEFAULT_PORT
    try:
        port = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"端口必须是整数：{raw}") from exc
    if not 0 <= port <= 65535:
        raise ValueError(f"端口必须在 0 到 65535 之间：{port}")
    return port


def _allowed_hosts(port: int) -> set[str]:
    allowed = {
        f"127.0.0.1:{port}",
        f"localhost:{port}",
    }
    if port == 80:
        allowed.update({"127.0.0.1", "localhost"})
    return allowed


def _check_host_and_origin(host_hdr: str | None, origin_hdr: str | None, port: int) -> tuple[bool, str]:
    allowed = _allowed_hosts(port)
    if not host_hdr or host_hdr.strip().lower() not in allowed:
        return False, f"非法 Host：{host_hdr}"
    if origin_hdr:
        parsed = urlparse(origin_hdr.strip())
        if parsed.scheme != "http" or (parsed.netloc or "").lower() not in allowed:
            return False, f"禁止跨域 Origin：{origin_hdr}"
    return True, ""


def _read_safe_asset_from_dir(
    name: str,
    content_type: str,
    base_dir: Path,
) -> tuple[int, str | None, bytes | str]:
    """使用 dir_fd + O_NOFOLLOW 从单一目录安全读取普通静态资源文件。"""
    try:
        dir_st = os.lstat(base_dir)
    except FileNotFoundError:
        return 404, None, "静态资源不存在"
    except OSError:
        return 403, None, "无法访问静态资源"

    if stat.S_ISLNK(dir_st.st_mode):
        return 403, None, "禁止访问符号链接"
    if not stat.S_ISDIR(dir_st.st_mode):
        return 403, None, "非法静态资源目录"

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(base_dir, dir_flags)
    except FileNotFoundError:
        return 404, None, "静态资源不存在"
    except OSError:
        return 403, None, "无法访问静态资源"

    try:
        try:
            st = os.lstat(name, dir_fd=dir_fd)
        except FileNotFoundError:
            return 404, None, "静态资源不存在"
        except OSError:
            return 403, None, "无法访问静态资源"

        if stat.S_ISLNK(st.st_mode):
            return 403, None, "禁止访问符号链接"
        if not stat.S_ISREG(st.st_mode):
            return 403, None, "仅允许访问普通文件"

        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(name, flags, dir_fd=dir_fd)
        except FileNotFoundError:
            return 404, None, "静态资源不存在"
        except OSError:
            return 403, None, "禁止访问该静态资源"

        try:
            with os.fdopen(fd, "rb") as fh:
                fst = os.fstat(fh.fileno())
                if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
                    return 403, None, "仅允许访问普通文件"
                body = fh.read()
        except OSError:
            return 500, None, "读取静态资源失败"
        return 200, content_type, body
    finally:
        os.close(dir_fd)


def _read_safe_asset(
    raw_name: str,
    assets_dir: Path | None = None,
    *,
    root: Path | None = None,
) -> tuple[int, str | None, bytes | str]:
    """优先从 <COLLAB_ROOT>/avatars/、其次从内置 src/collab/overlay/assets/ 读取 .png/.webp 文件。"""
    name = unquote(raw_name)
    if not name:
        return 404, None, "静态资源不存在"
    if (
        "\x00" in name
        or "/" in name
        or "\\" in name
        or name in (".", "..")
        or Path(name).name != name
    ):
        return 403, None, "非法静态资源路径"

    content_type = ALLOWED_ASSET_TYPES.get(Path(name).suffix.lower())
    if content_type is None:
        return 403, None, "仅允许访问 .png 或 .webp 图片"

    search_dirs: list[Path] = []
    if root is not None:
        search_dirs.append(root.resolve() / "avatars")
    fallback_dir = assets_dir if assets_dir is not None else ASSETS_DIR
    if fallback_dir not in search_dirs:
        search_dirs.append(fallback_dir)

    for base_dir in search_dirs:
        status_code, ct, result = _read_safe_asset_from_dir(name, content_type, base_dir)
        if status_code != 404:
            return status_code, ct, result
    return 404, None, "静态资源不存在"


def make_handler_class(
    root: Path,
    *,
    daily_cache_path: Path | None = None,
    assets_dir: Path | None = None,
    quiet: bool = False,
) -> type[BaseHTTPRequestHandler]:
    """构造绑定指定协作工作区的请求处理器。"""
    approvals = scene_api.Approvals()
    inbox_index = history.InboxIndex()
    workbench = None
    view_lock = threading.Lock()

    def workbench_service():
        nonlocal workbench
        from collab.overlay.workbench_api import Workbench
        with view_lock:
            if workbench is None:
                workbench = Workbench(root)
            return workbench

    class OverlayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            # send_error also emits a diagnostic through this hook. Log the response once.
            if quiet or fmt != '"%s" %s %s':
                return
            method = self.command or "-"
            code = str(args[1])
            if (method in ("GET", "HEAD") and code.isdecimal() and 200 <= int(code) < 400
                    and os.environ.get("COLLAB_OVERLAY_ACCESS_LOG") != "1"):
                return
            target = getattr(self, "path", "")
            try:
                path = urlsplit(target).path or "-"
            except ValueError:
                path = "-"
            request = f"{method} {path}"
            request = "".join(char if char.isprintable() else ascii(char)[1:-1] for char in request)
            print(f"[{projects.now_iso()}] {request} {code}", file=sys.stderr, flush=True)

        def _send_bytes(self, code: int, content_type: str, body: bytes, *, etag: str | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            if etag is not None:
                self.send_header("ETag", etag)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            if self.path.split("?", 1)[0] == "/workbench":
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Security-Policy", "default-src 'self'; base-uri 'none'; "
                                 "frame-ancestors 'none'; object-src 'none'; form-action 'none'")
            self.send_header("Connection", "close")
            # 关闭浮窗或切换页面时，客户端可能已丢弃在途的轮询，不能再发送第二次响应。
            with suppress(BrokenPipeError, ConnectionResetError):
                self.end_headers()
                self.wfile.write(body)

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(code, "application/json; charset=utf-8", raw)

        def _read_json_body(self) -> dict[str, Any]:
            host, port = self.server.server_address
            hosts = self.headers.get_all("Host") or []
            origins = self.headers.get_all("Origin") or []
            if len(hosts) != 1 or len(origins) != 1:
                raise PermissionError("Host 或 Origin 与监听地址不符")
            seen_host = hosts[0].strip()
            seen_origin = origins[0].strip()
            allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
            if port == 80:
                allowed.update({"127.0.0.1", "localhost"})
            # Host 和 Origin 必须是同一个本机地址，不能一个写 127.0.0.1、另一个写 localhost。
            if seen_host not in allowed or seen_origin != f"http://{seen_host}":
                raise PermissionError("Host 或 Origin 与监听地址不符")
            if self.headers.get_content_type() != "application/json":
                raise TypeError("需要 application/json")
            sizes = self.headers.get_all("Content-Length") or []
            if (self.headers.get("Transfer-Encoding") is not None or len(sizes) != 1
                    or not sizes[0].isascii() or not sizes[0].isdigit()):
                raise ValueError("无效的请求长度")
            size = int(sizes[0])
            limit = 4 * ((scene_api.MAX_UPLOAD + 2) // 3) + 8192 if self.path == "/api/scene-call" else 8192
            if self.path == "/api/peer":
                limit = 710 * 1024
            if self.path.startswith("/api/workbench/"):
                limit = 24 * 1024
            if size > limit:
                raise OverflowError("请求过大")
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError("请求不完整")
            if self.path.startswith("/api/workbench/"):
                from collab import owner_store
                body = owner_store.unpack(raw.decode("utf-8"))
            else:
                body = json.loads(raw.decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("请求必须是 JSON 对象")
            return body

        def _run_call(self, body: dict[str, Any]) -> None:
            msg_id = body.get("id")
            if not isinstance(msg_id, str) or not msg_id.strip():
                self._send_json(400, {"ok": False, "error": "缺少有效的 id 参数"})
                return
            msg_id = msg_id.strip()
            force = body.get("force", False)
            if not isinstance(force, bool):
                self._send_json(400, {"ok": False, "error": "force 必须是布尔值"})
                return
            expected_run_id = body.get("expected_run_id")
            if expected_run_id is not None:
                if not isinstance(expected_run_id, str) or not expected_run_id.strip():
                    self._send_json(400, {"ok": False, "error": "expected_run_id 必须是非空字符串"})
                    return
                expected_run_id = expected_run_id.strip()
            try:
                res = runners.start_detached_run(
                    root,
                    msg_id,
                    force=force,
                    expected_run_id=expected_run_id,
                    require_expected_run_id=force,
                    **({"approve_plan": body["approve_plan"]} if "approve_plan" in body else {}),
                )
            except runners.RunConflict as exc:
                self._send_json(409, {"ok": False, "error": str(exc), "error_code": exc.code, "run_id": exc.run_id})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except RuntimeError:
                self._send_json(409, {"ok": False, "error": "请求处理失败"})
            except Exception:
                self._send_json(500, {"ok": False, "error": "请求处理失败"})
            else:
                self._send_json(200, {
                    "ok": True,
                    "id": msg_id,
                    "run_id": res["run_id"],
                    "state": res["state"],
                    "status": res["message"]["status"],
                    "reused": False,
                })

        def _cancel_call(self, body: dict[str, Any]) -> None:
            raw_run_id = body.get("run_id")
            if raw_run_id is not None and not isinstance(raw_run_id, str):
                self._send_json(400, {"ok": False, "error": "run_id 必须是字符串"})
                return
            run_id = raw_run_id.strip() if isinstance(raw_run_id, str) and raw_run_id.strip() else None
            try:
                msg = runners.cancel_call(root, body.get("id"), body.get("reason", ""), run_id=run_id)
            except runners.RunConflict as exc:
                self._send_json(409, {"ok": False, "error": str(exc)})
            except ValueError:
                self._send_json(400, {"ok": False, "error": "请求处理失败"})
            except RuntimeError:
                self._send_json(409, {"ok": False, "error": "请求处理失败"})
            except Exception:
                self._send_json(500, {"ok": False, "error": "请求处理失败"})
            else:
                self._send_json(200, {"ok": True, "id": msg["id"], "status": msg["status"]})

        def _followup_call(self, body: dict[str, Any]) -> None:
            msg_id = body.get("id")
            if not isinstance(msg_id, str) or not msg_id.strip():
                self._send_json(400, {"ok": False, "error": "缺少有效的 id 参数"})
                return
            raw_run_id = body.get("run_id")
            if raw_run_id is not None and not isinstance(raw_run_id, str):
                self._send_json(400, {"ok": False, "error": "run_id 必须是字符串"})
                return
            raw_snap_id = body.get("snapshot_id")
            if raw_snap_id is not None and not isinstance(raw_snap_id, str):
                self._send_json(400, {"ok": False, "error": "snapshot_id 必须是字符串"})
                return
            run_id = raw_run_id.strip() if isinstance(raw_run_id, str) and raw_run_id.strip() else None
            snap_id = raw_snap_id.strip() if isinstance(raw_snap_id, str) and raw_snap_id.strip() else None
            try:
                res = runners.ack_delivery(
                    root,
                    msg_id.strip(),
                    run_id=run_id,
                    snapshot_id=snap_id,
                    acked_by="user",
                )
            except runners.RunConflict as exc:
                self._send_json(409, {"ok": False, "error": str(exc), "error_code": exc.code})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except RuntimeError:
                self._send_json(409, {"ok": False, "error": "请求处理失败"})
            except Exception:
                self._send_json(500, {"ok": False, "error": "请求处理失败"})
            else:
                run_rec = res["run"]
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "id": res["id"],
                        "run_id": res["run_id"],
                        "snapshot_id": run_rec.get("snapshot_id"),
                        "already_acked": bool(res["already_acked"]),
                        "acked_at": run_rec.get("acked_at"),
                        "acked_by": run_rec.get("acked_by"),
                        "delivery_state": "picked_up",
                    },
                )

        def do_POST(self) -> None:
            path = urlparse(self.path or "/").path
            if path.startswith("/api/workbench/"):
                from collab.overlay import owner_api
                owner_api.serve(self)
                return
            if path not in ("/api/peer", "/api/run", "/api/cancel", "/api/followup", "/api/projects", "/api/projects/update",
                            "/api/scene-call", "/api/scene-review", "/api/scene-revise"):
                self._send_json(404, {"ok": False, "error": "未知路径"})
                return
            try:
                body = self._read_json_body()
                if path == "/api/peer":
                    self._send_json(200, peer_api.post(root, body))
                    return
                if path == "/api/scene-call":
                    self._send_json(200, scene_api.post(root, body))
                    return
                if path == "/api/scene-review":
                    self._send_json(200, scene_api.review(root, body, approvals))
                    return
                if path == "/api/scene-revise":
                    from collab import plans
                    if set(body) != {"id", "expected_run_id", "previous_plan", "shot"}:
                        raise ValueError("请指定上一轮、计划和新镜头")
                    plan = plans.revise(root, body["id"], body["expected_run_id"], body["previous_plan"],
                                        {"action": "video.render", "shot": body["shot"]})
                    self._send_json(200, {"ok": True, "plan": plan})
                    return
                if path == "/api/run":
                    self._run_call(body)
                    return
                if path == "/api/cancel":
                    self._cancel_call(body)
                    return
                if path == "/api/followup":
                    self._followup_call(body)
                    return
                if path == "/api/projects/update":
                    kwargs: dict[str, Any] = {}
                    if "name" in body:
                        kwargs["name"] = body["name"]
                    if "collaborators" in body:
                        kwargs["collaborators"] = body["collaborators"]
                    if "cwd" in body:
                        kwargs["cwd"] = body["cwd"]
                    if "archived" in body:
                        kwargs["archived"] = body["archived"]
                    if "scene" in body:
                        kwargs["scene"] = body["scene"]
                    project = projects.update_project(root, body.get("id") or "", **kwargs)
                    self._send_json(200, {"ok": True, "project": project})
                    return
                collaborators = body.get("collaborators")
                if collaborators is not None and not isinstance(collaborators, list):
                    raise ValueError("协作者必须是数组")
                options = {"scene": body["scene"]} if "scene" in body else {}
                project = projects.create_project(root, body.get("name"), collaborators, cwd=body.get("cwd"), **options)
                self._send_json(200, {"ok": True, "project": project})
            except PermissionError as exc:
                self._send_json(403, {"ok": False, "error": str(exc)})
            except TypeError as exc:
                self._send_json(415, {"ok": False, "error": str(exc)})
            except OverflowError as exc:
                self._send_json(413, {"ok": False, "error": str(exc)})
            except (ValueError, RecursionError, json.JSONDecodeError) as exc:
                if (path in ("/api/projects", "/api/projects/update", "/api/peer") or path.startswith("/api/scene-")) and isinstance(exc, ValueError):
                    self._send_json(400, {"ok": False, "error": str(exc)})
                else:
                    self._send_json(400, {"ok": False, "error": "请求处理失败"})
            except sqlite3.Error:
                self._send_json(503, {"ok": False, "error": "设备队列不可用，请检查磁盘并重试"})
            except RuntimeError:
                self._send_json(409, {"ok": False, "error": "请求处理失败"})
            except OSError as exc:
                if path.startswith("/api/scene-") and isinstance(exc, FileNotFoundError) and exc.filename is None:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                else:
                    self._send_json(500, {"ok": False, "error": "请求处理失败"})

        def do_GET(self) -> None:
            port = self.server.server_address[1]
            ok_origin, err_msg = _check_host_and_origin(
                self.headers.get("Host"),
                self.headers.get("Origin"),
                port,
            )
            if not ok_origin:
                self._send_json(403, {"ok": False, "error": err_msg})
                return

            parsed = urlparse(self.path or "/")
            path = parsed.path
            qs = parse_qs(parsed.query, keep_blank_values=path == "/api/worktree_diff")
            first = lambda key: (qs.get(key) or [None])[0]

            try:
                if path in ("/", "/index.html"):
                    html = UI_HTML_PATH.read_bytes()
                    self._send_bytes(200, "text/html; charset=utf-8", html)
                    return

                if path.startswith(("/workbench", "/api/workbench/")):
                    from collab.overlay import workbench_api
                    if path in workbench_api.ASSETS:
                        asset, mime = workbench_api.ASSETS[path]
                        self._send_bytes(200, mime + "; charset=utf-8", UI_HTML_PATH.with_name(asset).read_bytes())
                    elif path.startswith(workbench_api.PREFIX):
                        workbench_api.serve(self, workbench_service, parsed)
                    else:
                        self._send_json(404, {"ok": False, "error": "未知路径"})
                    return

                if path in ("/peers.js", "/peer_work.js", "/peers.css"):
                    mime = "text/javascript" if path.endswith(".js") else "text/css"
                    self._send_bytes(200, mime + "; charset=utf-8", UI_HTML_PATH.with_name(path[1:]).read_bytes())
                    return
                if path == "/api/peer":
                    mode = first("history")
                    if mode and mode not in ("week", "older"):
                        raise ValueError("页面无效")
                    self._send_json(200, peer_api.dashboard(
                        root, first("project"), first("before"), first("todo") == "1",
                        grouped=first("grouped") == "1", device=first("device"),
                        direction=first("direction"), query=first("query"),
                        window=history.Window(mode, first("cursor")) if mode else None))
                    return
                if path.startswith("/assets/"):
                    status_code, content_type, result = _read_safe_asset(
                        path[len("/assets/"):],
                        assets_dir=assets_dir,
                        root=root,
                    )
                    if status_code == 200 and content_type is not None and isinstance(result, bytes):
                        self._send_bytes(200, content_type, result)
                    else:
                        self._send_json(status_code, {"ok": False, "error": str(result)})
                    return

                if path in ("/api/scene-detail", "/api/scene-file", "/api/peer-file"):
                    ref = {k: first(k) for k in ("call_id", "run_id", "delivery_id", "manifest_digest")}
                    try:
                        if path == "/api/peer-file":
                            peer_api.serve_file(self, root, qs)
                        elif path == "/api/scene-detail":
                            self._send_json(200, scene_api.detail(root, ref, approvals))
                        else:
                            scene_api.serve_file(self, root, ref, first("slot") or "")
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    except (ValueError, FileNotFoundError) as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                    except PermissionError:
                        self._send_json(403, {"ok": False, "error": "无权查看交付"})
                    return

                if path == "/api/scenes":
                    from collab import scenes
                    self._send_json(200, scenes.catalog())
                    return
                if path == "/api/projects":
                    include_archived = (first("include_archived") or "").strip() in ("1", "true", "yes")
                    rows = projects.list_projects(root, include_archived=include_archived)
                    agent_rows = [
                        {
                            "id": agent,
                            "name": row["display_name"],
                            "enabled": row["enabled"],
                            "wake_mode": row.get("wake_mode", schema.registry.DEFAULT_WAKE_MODE),
                        }
                        for agent, row in schema.registry.read(root).items()
                    ]
                    payload = {"ok": True, "projects": rows, "agents": agent_rows}
                    payload.update(peer_api.summary(root))
                    self._send_json(200, payload)
                    return

                if path == "/api/context":
                    load_raw = first("load") or ""
                    load_ids = [part for part in load_raw.split(",") if part] or None
                    limit_raw = first("limit")
                    limit = int(limit_raw) if limit_raw else mail.DEFAULT_LIMIT
                    payload = mail.build_context(
                        root,
                        first("project") or projects.DEFAULT_ID,
                        first("agent") or "",
                        load_ids=load_ids,
                        limit=limit,
                        thread_id=first("thread"),
                        kind=first("kind"),
                        since=first("since"),
                        search=first("search"),
                    )
                    self._send_json(200, payload)
                    return

                if path == "/api/messages":
                    window = None
                    if first("history"):
                        window = history.Window(first("history"), first("cursor"), index=inbox_index,
                                                mixed=first("mixed"), pickup=first("pickup"), item=first("item"))
                    payload = overlay_data.build_messages_payload(
                        root,
                        to=first("to"),
                        sender=first("from"),
                        kind=first("kind"),
                        status=first("status"),
                        project=first("project"),
                        viewer=first("viewer"),
                        window=window,
                    )
                    # Validate the exact response after permissions and filters have been applied.
                    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    tag = '"' + hashlib.sha256(raw).hexdigest() + '"'
                    if self.headers.get("If-None-Match") == tag:
                        self.send_response(304)
                        self.send_header("ETag", tag)
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Connection", "close")
                        self.end_headers()
                    else:
                        self._send_bytes(200, "application/json; charset=utf-8", raw, etag=tag)
                    return

                if path == "/api/preview":
                    msg_id = first("id") or ""
                    slot = first("slot") or ""
                    if not msg_id or not slot:
                        self._send_json(400, {"ok": False, "error": "缺少 id 或 slot 参数"})
                        return
                    payload = overlay_data.read_safe_preview(root, msg_id, slot, run_id=first("run_id"))
                    self._send_json(200, payload)
                    return

                if path == "/api/worktree_diff":
                    msg_id = first("id")
                    if not msg_id:
                        self._send_json(400, {"ok": False, "error": "缺少 id 参数"})
                        return
                    try:
                        max_bytes_raw = first("max_bytes")
                        max_bytes = overlay_data.DEFAULT_WORKTREE_DIFF_MAX_BYTES
                        if max_bytes_raw is not None:
                            if not max_bytes_raw.isdecimal():
                                raise ValueError("max_bytes 必须是正整数")
                            max_bytes = int(max_bytes_raw)
                            if max_bytes <= 0:
                                raise ValueError("max_bytes 必须是正整数")
                        payload = overlay_data.read_worktree_diff(
                            root, msg_id, run_id=first("run_id"), max_bytes=max_bytes,
                        )
                    except FileNotFoundError as exc:
                        self._send_json(404, {"ok": False, "error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                    else:
                        self._send_json(200, payload)
                    return

                if path == "/api/summary":
                    proj_id = first("project") or projects.DEFAULT_ID
                    refresh_flag = (first("refresh") or "").strip().lower() in ("1", "true", "yes")
                    payload = projects.read_project_summary(root, proj_id, refresh=refresh_flag)
                    self._send_json(200, {"ok": True, **payload})
                    return

                if path == "/api/quota":
                    probe = (os.environ.get("COLLAB_CODEX_PROBE") or "1").strip() != "0"
                    payload = overlay_data.build_quota_payload(
                        root,
                        daily_cache_path=daily_cache_path,
                        probe_codex=probe,
                        inbox_index=inbox_index,
                    )
                    self._send_json(200, payload)
                    return

                if path == "/api/health":
                    self._send_json(200, {"ok": True, "workspace": str(root)})
                    return

                if path == "/api/inbox-pulse":
                    # 严格只读（commit=False），绝不推进调度基线
                    payload = pulse.check_pulse(
                        root,
                        agent=first("agent"),
                        project=first("project"),
                        commit=False,
                        cached_header=inbox_index.pulse_header,
                    )
                    if first("compact") == "1":
                        payload = {key: payload[key] for key in ("ok", "message", "next_interval_human") if key in payload}
                    else:
                        payload = dict(payload, workspace=str(root))
                    self._send_json(200, payload)
                    return

                self._send_json(404, {"ok": False, "error": "未知路径"})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": "请求处理失败"})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": "请求处理失败"})

    return OverlayHandler


class OverlayServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        root: Path,
        port: int = DEFAULT_PORT,
        *,
        daily_cache_path: Path | None = None,
        quiet: bool = False,
    ) -> None:
        handler_cls = make_handler_class(root, daily_cache_path=daily_cache_path, quiet=quiet)
        super().__init__((DEFAULT_HOST, port), handler_cls)
        self.root = root

    def server_bind(self) -> None:
        """绑定端口，但跳过标准库对主机名的反向解析。

        HTTPServer.server_bind 会调用 socket.getfqdn，在反查慢的机器上能卡几十秒，
        浮层因此迟迟不发布 PID 文件。浮层只监听回环地址，直接用绑定地址作 server_name。
        """
        socketserver.TCPServer.server_bind(self)
        host, bound_port = self.server_address[:2]
        self.server_name = host
        self.server_port = bound_port


def serve_overlay(root: Path, port: int | None = None) -> int:
    """前台启动浮层与本机工作台。端口非法或被占用时打印错误并返回非零。"""
    resolved_root = root.resolve()
    resolved_port = resolve_port(port)
    try:
        server = OverlayServer(resolved_root, resolved_port)
    except OSError as exc:
        print(f"启动浮层服务失败（{DEFAULT_HOST}:{resolved_port}）：{exc}", file=sys.stderr)
        return 1
    actual_port = server.server_address[1]
    my_pid = os.getpid()
    previous_sigterm = None
    peer_runtime = owner = None

    def shutdown_on_sigterm(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        if threading.current_thread() is threading.main_thread():
            previous_sigterm = signal.signal(signal.SIGTERM, shutdown_on_sigterm)
        _write_pid_file(resolved_root, my_pid, actual_port)
        print(f"collab-overlay listening on http://{DEFAULT_HOST}:{actual_port} (workspace={resolved_root})", flush=True)
        from collab.overlay.owner_api import Owner
        owner = server.owner = Owner(resolved_root)
        owner.start()
        if peer_api.project(resolved_root):
            from collab.peer_link import Runtime
            peer_runtime = Runtime(resolved_root)
            peer_runtime.start(desktop=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if owner:
            owner.close()
        if peer_runtime:
            peer_runtime.close()
        if previous_sigterm is not None:
            signal.signal(signal.SIGTERM, previous_sigterm)
        try:
            server.server_close()
        finally:
            _remove_pid_file_if_owned(resolved_root, my_pid)
    return 0


def _pid_file(root: Path) -> Path:
    return root / ".collab_overlay.pid"


def _read_pid_file(path: Path) -> tuple[int, dict[str, Any]]:
    info = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(info, dict):
        raise ValueError("PID 文件应包含 JSON 对象")
    try:
        return int(info.get("pid") or 0), info
    except (TypeError, OverflowError) as exc:
        raise ValueError("PID 文件中的 PID 无效") from exc


def _write_pid_file(root: Path, pid: int, port: int) -> None:
    resolved_root = root.resolve()
    pid_path = _pid_file(resolved_root)
    tmp = pid_path.with_name(f".collab_overlay.pid.{pid}.{threading.get_ident()}.tmp")
    info = {"pid": pid, "port": port, "host": DEFAULT_HOST, "root": str(resolved_root)}
    with registry.locked(resolved_root):
        try:
            tmp.write_text(json.dumps(info, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(tmp, pid_path)
        finally:
            with suppress(OSError):
                tmp.unlink()


def _remove_pid_file_if_owned(root: Path, expected_pid: int) -> None:
    try:
        resolved_root = root.resolve()
        pid_path = _pid_file(resolved_root)
        # Serialize the ownership check and unlink with PID file replacements.
        with registry.locked(resolved_root):
            pid, _ = _read_pid_file(pid_path)
            if pid == expected_pid:
                pid_path.unlink()
    except (OSError, ValueError):
        pass


def _log_file(root: Path) -> Path:
    return root / ".collab_overlay.log"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return exc.errno == errno.EPERM


def _overlay_health_matches(root: Path, port: int) -> bool:
    try:
        connection = HTTPConnection(DEFAULT_HOST, resolve_port(port), timeout=0.5)
        try:
            connection.request("GET", "/api/health")
            response = connection.getresponse()
            if response.status != 200:
                return False
            data = json.loads(response.read(4097))
        finally:
            connection.close()
        return isinstance(data, dict) and data.get("ok") is True and data.get("workspace") == str(root.resolve())
    except (OSError, HTTPException, ValueError):
        return False


def _inspect_overlay_pid(pid: int, root: Path | None = None, port: int | None = None) -> str:
    """区分浮层进程、无关进程、已退出进程与无法检查的进程。"""
    if pid <= 0 or not _pid_alive(pid):
        return "dead"
    try:
        proc = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        cmd = ""
    else:
        cmd = proc.stdout.strip() if proc.returncode == 0 else ""
    if not cmd:
        if not _pid_alive(pid):
            return "dead"
        if root is not None and port is not None and _overlay_health_matches(root, port):
            return "match"
        return "unknown"
    if not ("collab" in cmd and "overlay" in cmd and "serve" in cmd):
        return "mismatch"
    if root is not None:
        resolved_root = root.resolve()
        try:
            tokens = shlex.split(cmd)
        except ValueError:
            tokens = []
        if "--root" in tokens:
            root_index = tokens.index("--root") + 1
            if root_index < len(tokens) and Path(tokens[root_index]).expanduser().resolve() == resolved_root:
                return "match"
            return "mismatch"
        if "--root" in cmd and f"--root {resolved_root} " not in f"{cmd} ":
            return "mismatch"
    return "match"


def _pid_is_collab_overlay(pid: int, root: Path | None = None) -> bool:
    return _inspect_overlay_pid(pid, root) == "match"


def _build_open_app_cmd(resolved_root: Path, app_path: Path, port: int) -> list[str]:
    open_cmd = [
        "/usr/bin/open",
        "-n",
        str(app_path),
        "--env",
        f"COLLAB_ROOT={resolved_root}",
        "--env",
        f"COLLAB_OVERLAY_PORT={port}",
    ]
    for env_key in ("COLLAB_BUNDLE_ID", "COLLAB_LAUNCH_LABEL"):
        env_val = (os.environ.get(env_key) or "").strip()
        if env_val:
            open_cmd.extend(["--env", f"{env_key}={env_val}"])
    return open_cmd


def _wait_for_overlay_pid(
    pid_path: Path, resolved_root: Path, default_port: int, *, timeout_sec: float,
    expected_pid: int | None = None,
) -> tuple[int, int] | None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        with suppress(OSError, ValueError):
            pid, info = _read_pid_file(pid_path)
            if pid > 0 and (expected_pid is None or pid == expected_pid):
                actual_port = int(info.get("port", default_port))
                if expected_pid is not None or _inspect_overlay_pid(pid, resolved_root, port=actual_port) == "match":
                    return pid, actual_port
        time.sleep(0.05)
    return None


def start_overlay_daemon(root: Path, port: int | None = None) -> int:
    """以后台独立会话启动协作台浮层服务（macOS 优先交由单应用 CollabOverlay.app 托管）。"""
    resolved_root = root.resolve()
    resolved_port = resolve_port(port)
    pid_path = _pid_file(resolved_root)
    if pid_path.is_file() and stop_overlay_daemon(resolved_root) != 0:
        return 1

    app_path = resolved_root / "macos" / "build" / "CollabOverlay.app"
    no_app = (os.environ.get("COLLAB_OVERLAY_NO_APP") or "").strip().lower() in ("1", "true", "yes")
    if sys.platform == "darwin" and not no_app and app_path.is_dir():
        open_cmd = _build_open_app_cmd(resolved_root, app_path, resolved_port)
        try:
            opened = subprocess.run(
                open_cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5.0,
            )
        except (OSError, subprocess.SubprocessError):
            opened = None
        if opened is not None and opened.returncode == 0:
            matched = _wait_for_overlay_pid(pid_path, resolved_root, resolved_port, timeout_sec=8.0)
            if matched is not None:
                pid, actual_port = matched
                print(
                    f"collab-overlay started (pid={pid}, url=http://{DEFAULT_HOST}:{actual_port}, "
                    f"managed_by={app_path})"
                )
                return 0
            print(
                f"已唤起 {app_path} 但等待浮层服务 PID 超时，已取消直接拉起以避免端口竞争；"
                f"详情：{_log_file(resolved_root)}",
                file=sys.stderr,
            )
            return 1

    log_path = _log_file(resolved_root)
    env = os.environ.copy()
    env["COLLAB_ROOT"] = str(resolved_root)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])  # 指向包含 collab/ 包的目录（源码布局为 src/）
    with open(log_path, "a", encoding="utf-8") as log_fh:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "collab",
                "overlay",
                "serve",
                "--root",
                str(resolved_root),
                "--port",
                str(resolved_port),
            ],
            cwd=str(resolved_root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            start_new_session=True,
        )
    deadline = time.monotonic() + 5.0
    while True:
        if proc.poll() is not None:
            print(f"启动浮层服务失败（端口 {resolved_port} 可能已被占用），可改用 --port 指定端口；详情：{log_path}", file=sys.stderr)
            return 1
        with suppress(OSError, ValueError):
            pid, info = _read_pid_file(pid_path)
            if pid == proc.pid:
                actual_port = info.get("port", resolved_port)
                break
        if time.monotonic() >= deadline:
            with suppress(OSError):
                proc.terminate()
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=1.0)
            print(f"启动浮层服务超时，服务未写入 PID 文件；详情：{log_path}", file=sys.stderr)
            return 1
        time.sleep(0.05)
    desktop_note = ""
    if sys.platform == "darwin" and not no_app and app_path.is_dir():
        open_cmd = _build_open_app_cmd(resolved_root, app_path, actual_port)
        try:
            subprocess.Popen(
                open_cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            desktop_note = f", desktop_app={app_path}"
        except OSError:
            pass
    elif sys.platform.startswith("linux") and not no_app:
        from collab.overlay import linux_desktop
        launcher = linux_desktop.start(resolved_root, int(actual_port))
        if launcher:
            desktop_note = f", desktop_app={launcher}"
    print(f"collab-overlay started (pid={proc.pid}, url=http://{DEFAULT_HOST}:{actual_port}{desktop_note})")
    return 0


def stop_overlay_daemon(root: Path) -> int:
    """停止本实例后台运行的协作台浮层服务。"""
    resolved_root = root.resolve()
    pid_path = _pid_file(resolved_root)
    if not pid_path.is_file():
        print("collab-overlay 未在运行。")
        return 0
    try:
        with registry.locked(resolved_root):
            try:
                pid, _ = _read_pid_file(pid_path)
            except (FileNotFoundError, ValueError):
                pid = 0
            if pid <= 0:
                pid_path.unlink(missing_ok=True)
    except OSError as exc:
        print(f"停止失败：{exc}", file=sys.stderr)
        return 1

    status = _inspect_overlay_pid(pid, resolved_root) if pid > 0 else "dead"
    if sys.platform.startswith("linux") and status in ("match", "dead"):
        from collab.overlay import linux_desktop
        linux_desktop.stop(resolved_root)
    if status == "match":
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError as exc:
            print(f"停止失败：{exc}", file=sys.stderr)
            return 1
        else:
            deadline = time.monotonic() + 2.5
            while _pid_alive(pid):
                if time.monotonic() >= deadline:
                    print(f"停止浮层服务超时（pid={pid}），已保留 {pid_path.name}。", file=sys.stderr)
                    return 1
                time.sleep(0.05)
        _remove_pid_file_if_owned(resolved_root, pid)
        print(f"collab-overlay stopped (pid={pid})")
        return 0
    if status == "unknown":
        print(f"无法检查浮层进程（pid={pid}，进程可能仍存活或检查权限受限），已保留 {pid_path.name}。", file=sys.stderr)
        return 1
    if pid > 0:
        _remove_pid_file_if_owned(resolved_root, pid)
    print("collab-overlay 进程已不存在或已换号，已清理 PID 文件。")
    return 0


def status_overlay_daemon(root: Path) -> int:
    """查看后台浮层服务运行状态。"""
    resolved_root = root.resolve()
    pid_path = _pid_file(resolved_root)
    if not pid_path.is_file():
        print("collab-overlay 未运行。")
        return 0
    try:
        pid, info = _read_pid_file(pid_path)
        port = info.get("port", DEFAULT_PORT)
    except (OSError, ValueError):
        print("PID 文件损坏。")
        return 1
    status = _inspect_overlay_pid(pid, resolved_root, port=port) if pid > 0 else "dead"
    if status == "match":
        print(f"collab-overlay running (pid={pid}, url=http://{DEFAULT_HOST}:{port})")
    elif status == "unknown":
        print(f"collab-overlay 状态未知（pid={pid} 存活但无权检查进程信息，url=http://{DEFAULT_HOST}:{port}）。")
    else:
        print("collab-overlay 未运行（残留 PID 文件）。")
    return 0
