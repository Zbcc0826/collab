# 本机工作树查询与差异预览

## 查看一轮执行

在工作台选定项目、工单和具体轮次，再打开工作树。每轮独立关联 `projects/<project>/worktrees/<call_id>/<run_id>`。重发时保留原轮次，缺少轮次或身份重复的记录不提供预览。未使用 Git 的工单可以没有工作树。

- **起点**取创建这轮工作树时保存的 `base_commit`。即使 `base_ref` 写着 `HEAD`，起点仍固定在原提交。`ahead` 和 `behind` 分别表示当前 HEAD 独有、起点独有的提交数。
- **目标**取明确登记的本地分支。`target_ahead` 和 `target_behind` 以当前目标提交为参照。没有登记目标、目标不存在或浅克隆缺少完整历史时，未知计数显示为 `null`。这些数值不证明已经合入或通过评审。
- **修改**按 Git 短状态统计未提交变更。`changed_files` 含 `untracked_count`，同一文件暂存后又改动只计一次。忽略文件与子模块不在统计内。已提交但比起点新增的文件可出现在差异中，当前树仍可干净。
- **占用**取当前这轮的 `starting`、`running`、`cancelling` 状态。`busy` 未知时不可推断为空闲。同一仓库多个工作树指向同一分支时标注冲突。按项目筛选时也核对同一个源仓库内其他项目已登记轮次的 HEAD，不返回对方的路径或工单。其他仓库的同名分支不冲突。
- **目录状态**包括可读、缺失、已清理、阻断、待刷新，分别对应 `active`、`missing`、`removed`、`blocked`、`stale`。缺失时先核对挂载位置。阻断时检查工作树与仓库的双向链接、权限及 Git 配置。扫描超时、记录变化或失败时可重新刷新。只有本机通过检查的可读项才提供目录路径。

## 手动登记外部工作树

默认只读取 Collab 管理的轮次。若要同时查看手动工作树，确认项目 `cwd` 已指向希望登记的 Git 根，再在协作目录的 `projects/<项目 ID>/workbench-trees.json` 放入以下内容。将示例路径换为项目 `cwd` 的真实绝对路径。

```json
{
  "repo_root": "/已登记的项目目录/编辑器",
  "target_ref": "main",
  "include_external": true
}
```

登记文件必须由本机当前用户拥有，其他用户及同组用户不可写。建议文件权限为 `0600`。配置保留在本机，勿放入源码或发送给其他设备。删除此登记文件即可撤回外部工作树读取，刷新后列表更新。每次点击差异都会重新核验登记。

- `repo_root` 必填且须等于项目的 `cwd`。只接受主目录或当前协作根内的真实目录。工作树目录与 Git 元数据都须通过路径检查。普通主仓库和使用标准绝对 `gitdir` 链接的工作树受支持。
- `target_ref` 可省略。接受 `main` 或 `refs/heads/main` 这样的本地分支名。不会推测集成分支、抓取远端提交或访问 PR。
- `include_external` 默认开启，仅在已登记的根运行 `git worktree list`。设为 `false` 可以只给同源受管轮次指定目标分支。外部树没有 Collab 轮次、执行者或已知起始提交，不能据此认领、清理或合入。

## 本机调用约定

```python
from collab import workbench_trees

state = workbench_trees.snapshot(root, project=None)
# pending 为真时由调用方稍后用 refresh=False 再取。仅在用户手动刷新时传 True。
if not state["pending"]:
    for row in state["trees"]:
        if row["status"] == "active":
            info = workbench_trees.detail(
                root, row["project"], row["id"], row["call_id"], row["run_id"]
            )
            break
```

`snapshot` 返回 `trees`、`pending`、`scanned_at`、`issues`。时间为 Unix 秒。首次立即返回空列表和 `pending=True`。缓存按协作根及项目分开，保留 20 秒，最多 16 份。重复刷新合并，同一进程同时最多两次后台扫描。刷新中旧的可读项标作待刷新并隐藏路径。外部项目登记、收件箱、运行记录均只读，不触发注册表初始化或迁移。

`detail` 只接受项目与标识。`id` 为 `wt_` 加 32 位小写十六进制字符。受管树必须同时提供 `call_id` 与 `run_id`，外部树两项均为空。调用方不得提交路径或 Git 参数。冲突只取列表聚合结果。详情不缓存，当前工作树在写入时可能变化。若 HEAD 或配置在多条 Git 命令间变化，需要刷新后重试。

| 详情字段 | 含义 |
| --- | --- |
| `scope` | `run` 比较起点和当前工作区。外部 `head` 比较当前提交和工作区。尚无提交的 `unborn` 分别展示已暂存及未暂存内容。 |
| `files` | 相对路径与 Git 状态。含已提交差异和当前变更。未跟踪文件用 `??` 标识，仅展示名称。本人创建的工作树可以通过「查看本轮交付」核对新增文件在交付时的内容。工作树后来发生的变化要另行核对。 |
| `files_truncated` | 文件列表超过 1000 项时为真。 |
| `diff`、`truncated` | 文本差异最多 64 KiB。体积受限或部分文件不适合展示时标明省略。 |
| `warnings` | 当前工作树的异常与提示。无效请求、丢失绑定或无法安全预览时抛出 `ValueError`。 |

此接口用于本机所有者视图。禁止把结果原样转给其他 Agent 或设备。跨机树只消费独立授权的远端摘要和交付标识。

## 读取保护与验证

查询不运行 checkout、清理、合并、网络操作或模型。Git 使用固定参数列表与独立环境，不继承用户级 Git 配置，不运行外部 diff、textconv、文件监视器或钩子。遇到配置包含、过滤器、外部对象库、部分克隆等无法保证本地只读的配置时停止读取。每个 Git 子进程最多 2 秒，每次仓库检查共用 5 秒预算。扫描与预览各自限制并发。旧浮窗的受管轮次差异预览使用相同的路径与 Git 保护。

敏感文件名、非普通文件及过大文件不展示正文。常见令牌、密钥和口令会先脱敏再截断。此机制无法识别全部业务机密，也无法隔离能同时篡改本机 Git 内部文件的同一系统账户。请只登记可信仓库，不要直接共享工作台截图或原始差异。

在独立代码工作树中复验时可将临时目录设为 Git 发现边界，避免测试中的非 Git 目录误识别外层仓库。以下命令使用临时 HOME 和合成仓库。

```sh
sandbox="$(mktemp -d)" || exit 1
trap 'rmdir "$sandbox"' EXIT
HOME="$sandbox" TMPDIR="$sandbox" GIT_CEILING_DIRECTORIES="$sandbox" PYTHONPATH=src \
  python3 -B -m unittest collab.test_workbench_trees collab.test_worktree
```
