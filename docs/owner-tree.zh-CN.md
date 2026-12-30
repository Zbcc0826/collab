# 本机授权工作树

`owner_tree` 供本机所有者流程内部调用。只有本机交付经过单独的系统确认，才可调用 `apply`。不能从远端事件或模型回复直接调用。远端交付仍保留在原有隔离副本，审批后导出也不改变这个约束。

## 准备输入

```python
from collab import owner_tree, peer_project

paths = {
    "files": ["src/constants.py"],
    "writable": ["src/calc.py", "obsolete.txt", "docs/example.md"],
    "tests": ["tests/test_calc.py", "tests/calc.test.js"],
}
prepared = owner_tree.prepare(root, project, paths)
payload = peer_project.build(prompt, criteria, **prepared["bundle"])
```

只接受项目表中唯一、未归档项目的 `cwd`，须为本地 Git 根。支持普通仓库和已关联的标准 Git 工作树。仓库与本项目的工作树存放位置不得相互包含。沿用本机工作树读取边界，目录必须在用户主目录或协作根内。调用方不能覆盖目录、分支、命令、测试入口或运行环境。

`prepare` 返回 `bundle`、`base` 和 `signature`。读取起点为准备时仓库的 HEAD 提交。按树对象逐级核对路径，再从 Git 原始对象取 UTF-8 文本。暂存、工作区和未跟踪内容都不会进入输入。调用方应使用实际任务与验收条件再次执行 `peer_project.build`，确保整个请求不超过 96 KiB。

| 选择字段 | 允许的操作 |
| --- | --- |
| `files` | 只读。必须存在于起点。 |
| `writable` | 列出 1 至 16 个可新增、修改或删除的相对路径。已存在的内容自动加入 `bundle.files`，未存在的路径仅列在 `bundle.writable`。 |
| `tests` | 1 至 8 个已提交的只读测试，使用既有 unittest 或 Node 测试命名。 |

三组选择互不重叠，已有源文件合计不超过 32 个，每个文件最多 48 KiB。拒绝敏感路径与内容、符号链接、Git 子模块、隐藏目录、路径大小写冲突或二进制内容。测试与只读源文件的不可修改性由输入和交付校验保证。此模块不执行测试，不启动任何模型。

## 另行确认并写入

1. 首次系统确认绑定项目、所选路径、本机执行者、任务内容、起始提交及 `signature`。确认返回时再次准备并比对签名，输入变化时作废旧确认。
2. 查收后，先校验完整交付与测试报告。写入确认应绑定本机身份、项目、工单、轮次、输入签名及确切改动。可用 `peer_model.digest(peer_project._json(changes))` 固定改动摘要。签名只反映输入一致性，不具备授权效力。
3. 第二次确认返回后核对审批仍然有效且改动未变，再调用 `owner_tree.apply(root, project, call_id, run_id, paths, signature, changes)`。`changes` 是相对文件名到完整文本的映射，删除用 `None`。禁止夹带测试、更改只读文件、重复未变内容或超出 80 KiB。

`apply` 重做输入检查并调用 `peer_project.updated`。批准的完整提交号只用于创建新分支和新的独立工作树。Git 必须在源仓库的管理目录内登记分支、引用和工作树。原项目的工作文件、原分支指向及暂存区不变。新工作树包含通常的完整提交内容，只有所选改动写入其中。未选择的文件不会被加入派单输入。写入前后都核对授权范围内的文件与所有测试，最终核对 Git 状态与改动路径完全一致。工作树保留未提交状态，不自动提交、合入、推送或清理。

目录固定为 `projects/<project>/worktrees/<call_id>/<run_id>`。同一目录、分支或尝试记录已经存在时拒绝覆盖。每个阶段都会在该目录旁的 `.owner-<run_id>.jsonl` 追加记录，记录包含标识、基线、摘要和阶段，不包含文件正文、命令输出或绝对路径。`complete` 表示工作树写入并核验成功，不代表项目已合入。`failed` 或缺少终态时可能留下分支、部分文件或工作树。请人工核对，禁止自动重试或清除。原始 Git 错误不会进入提示。

Git 使用固定参数和隔离环境，禁用外部过滤器配置、用户级 Git 配置、钩子、文件监视器、子模块递归及远端协议。遇到替代对象库、配置包含、非标准管理目录、reftable、换行转换导致原文不符或新增文件被忽略等情形，可能无法完成写入。只应登记可信的本机仓库。能够同时篡改本机目录或 Git 内部文件的同一系统用户不在隔离范围内。

## 接入工作树视图

调用成功后由主流程把返回的工作树元数据保存到该轮本机所有者任务。`workbench_trees._calls` 可按下列形状把本机记录映射到现有受管树查询，保留真实工单和轮次标识。

```python
message = {
    "kind": "call", "id": call_id, "project": project, "to": agent, "subject": subject,
    "call": {"worktree": True, "cwd": meta["repo_root"]},
    "runs": [{"run_id": run_id, "status": run_status, "worktree": meta}],
}
```

仅纳入本机持久化的真实执行记录。与既有收件箱统一检查工单、轮次唯一性，聚合及详情按相同入口查找。重复身份停止读取，不按标题、分支或最新轮次猜测关联。不得从日志、远程元数据或浏览器传入的路径构造记录。未完成的写入仅显示失败或待核对状态。

独立回归可运行 `PYTHONPATH=src python3 -B -m unittest collab.test_owner_tree`。用例只在临时目录建立合成项目和 Git 仓库。
