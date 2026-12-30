# 功能卡、验收证据与错误回放

在独立源码根用 Python 3.9 或更高版本运行。核验模块仅用标准库，适用于 macOS 和 Linux。模块只读取指定卡、本次证据或错误索引，不启动程序，不使用网络，也不写入提示、授权、工单或仓库状态。唯一的追加入口是显式调用 Python 函数 `append_error`。

## 快速自测

```sh
export PYTHONPATH=src
python3 -B -m unittest -v collab.test_verification
python3 -B -m collab.verification template legacy-history
python3 -B -m collab.verification template workbench-shell
```

`template` 先核对功能卡，生成全部标为 `untested` 的 JSON 空表。它不会把预期填进实际结果。检查单张卡即可，无需扫描其他项目。

- [旧浮层历史](cards/legacy-history.json) 用实际 WebKit 操作合成工单，覆盖按组分页、仅查一条、混排、重试和过期响应。
- [工作台外壳](cards/workbench-shell.json) 要求 macOS 的模拟与 Swift 解析测试和独立 Linux 设备的真实 GTK/WebKit 测试。核对框停在取消。本人鉴权、macOS 真窗口和生产运行需单独验收。

## 一张功能卡

以 `docs/verification` 为默认根。可传 `--root` 指向独立验收包的物理目录。卡与证据必须在同一根，验收包内的卡要和评审确定的源码版本逐字节一致。

```text
cards/<card_id>.json
runs/<task>/<run>/<delivery>/<card_id>/evidence.json
runs/<task>/<run>/<delivery>/<card_id>/<test-id>.log
runs/<task>/<run>/<delivery>/<card_id>/<image>.png
errors.jsonl
errors/<bug-id>/<proof>.log
```

直接复制现有卡作为起点。每个对象采用固定字段，拒绝未知字段、重复 JSON 键、浮点数、布尔值冒充整数和额外测试。ID 用英文字母或数字起始，后续可用字母、数字、下划线和短横线，共 1 至 96 位。每份 JSON 最多 256 KiB，UTF-8，无 BOM。普通文本限 512 个可打印字符，选择器限 160 个。

| 卡字段 | 约定 |
| --- | --- |
| `schema`、`card_id`、`revision` | 格式版本固定为整数 1，卡 ID 等于文件名去掉扩展名，修订号为正整数。改动预期、测试或证据要求时递增修订号。 |
| `series`、`component`、`risk` | 产品系列如 `2.0`，组件 ID，风险 `standard` 或 `high`。高风险必须有独立复验的设备检查。 |
| `feature`、`entry`、`preconditions` | 功能边界、用户可重复到达的入口、非空前提列表。注明合成数据、测试环境和明确未覆盖的范围。 |
| `selectors` | 非空语义选择器列表。使用稳定 ID、`[data-…]`、`[aria-…]`，或 `role=`、`label=`、`native=`、`bridge=`、`api=`、`event=`。禁止按第几个元素定位。 |
| `tests` | 1 至 16 项。整张卡至少包含一次真实浏览器或设备检查。测试 ID 不重复，证据顺序和卡一致。 |

每个测试只含以下字段。

| 测试字段 | 约定 |
| --- | --- |
| `id`、`mode`、`platform` | `synthetic` 指桩或模拟，`browser` 指实际浏览器操作合成数据，`device` 指真实设备上运行实际组件。平台为 `macos`、`linux` 或 `any`，设备模式必须指定平台。 |
| `command` | 按实际参数顺序记录命令数组，如 `["node","tests/peer-ui/history.cjs","webkit"]`。最多 64 项，使用相对路径和普通参数。仅额外允许绝对解释器路径 `/usr/bin/python3`。拒绝隐藏目录、上级穿越及 shell 表达式。 |
| `cases` | 1 至 32 项，每项为 `category`、`action`、`expected`、`marker`。整张卡必须覆盖 `positive`、`negative`、`permission`、`race`。分别写明操作、可判定预期和日志里唯一的成功断言。 |
| `screens` | 最多 16 个文件名到整数尺寸的映射，如 ${"offline.png":[1440,900]}`。实际浏览器检查至少一张。独立设备脚本没有截图能力时可用 ${}`，必须有真实操作日志。文件名为 ID 加 `.png`。 |

`marker` 用脚本在断言成功后输出的完整一行，如 `webkit PASS failure + retry, stale response after reset discarded`。Python `unittest -v` 用测试方法名，要求对应行以 `... ok` 结尾，最后的 `Ran N tests` 与成功项数量一致且有 `OK`。同一项出现两次、出现 `FAILED`、`SKIPPED`、`LOGOUT`、`DENIED` 等冲突行均阻断。失败的登录或权限请求需如实记录在 `failures`。若测试目标是验证主动拒绝，成功断言应在确认未执行、无额外副作用后单独输出。

## 一次验收

从受信任的本轮调度记录取得 `task`、`run`、`delivery`、精确版本和开始秒数 `since`。多个项目或来源可能复用工单号时，在上游分配带项目和来源区分的唯一验收任务 ID。不得根据待检证据反推这些值。每次重试单独建目录，保留旧交付与失败日志。

1. 在合成环境运行经过审查的固定测试。保留实际命令、两路输出、运行版本、操作者、起止时间和截图。先人工检查脱敏，避免真实历史、私有路径、密钥或真实用户画面进入验收包。
2. 以 `template` 生成的空表为准填写 `evidence.json`。测试的 `id`、`mode`、`command` 与卡一致。填写 `operator`，在 `environment` 中注明实际 `platform`、`runtime` 和 `fixture`。`started` 和 `finished` 用整数 Unix 秒，满足 `since ≤ started ≤ finished ≤ 当前时间`。
3. 每个 `observations` 条目保留卡的 `expected`，将真实输出的断言填入 `actual`。`artifacts` 使用文件名到原始字节 SHA-256 小写十六进制的映射，每项必须包含 `<test-id>.log` 和该项全部截图。日志最多 1 MiB，每张 PNG 最多 12 MiB，按卡校验尺寸、分块及 CRC。
4. 如实记录 `exit_code` 和 `status`。只有 `passed`、退出码 0、全部断言与产物核对一致，且 `failures`、`untested` 均为空才可能通过。未运行的项保留 `untested`，失败或受阻时记 `failed` 或 `blocked`，写明失败与未测范围。
5. 可信采集者在封存时把 `evidence.json` 原始字节的 SHA-256 单独记录为 `receipt`，验收方从独立记录取得。核验时重新从待检目录生成回执会失去校验来源的作用。高风险另从任务分工记录取得 `--author` 与 `--reviewer`，两者必须不同，设备检查的 `operator` 须为指定复验者。

工具核实文件与已知回执、轮次和卡的匹配关系。操作者身份、测试是否真实执行、截图内容和同数据视觉比较仍须由可信采集者及独立审查者确认。`verified` 只表示此卡的证据已通过核对，不批准任何系统操作或自动合入。

### 复制示例

以下脚本在临时目录举例采集旧历史卡。只在隔离的 2.0 候选源码和已准备好本地 Playwright、WebKit 的环境中运行。`CANDIDATE_VERSION` 填实际候选构建号，`REVIEW_OPERATOR` 填实际测试员 ID。示例专用的三个固定 ID 仅属于本次新建的临时根，接入工单时从可信调度记录传入。

```sh
set -eu
export PYTHONPATH=src
: "${CANDIDATE_VERSION:?需要实际候选构建号}"
: "${REVIEW_OPERATOR:?需要测试员 ID}"
ROOT=$(mktemp -d)
ROOT=$(cd "$ROOT" && pwd -P)
export ROOT
mkdir "$ROOT/cards"
cp docs/verification/cards/legacy-history.json "$ROOT/cards/"
export OUT="$ROOT/runs/history-probe/run-01/delivery-01/legacy-history"
mkdir -p "$OUT"
export STARTED=$(date +%s)
export ENGINE=$(node -p '"Node " + process.version + " / Playwright " + require("playwright/package.json").version + " WebKit"')
EXIT_CODE=0
COLLAB_UI_SCREENSHOTS="$OUT" node tests/peer-ui/history.cjs webkit >"$OUT/history.log" 2>&1 || EXIT_CODE=$?
export EXIT_CODE
export FINISHED=$(date +%s)
printf '%s\n' "$ROOT"
```

检查合成输出和截图后，用下面的独立采集示例保存清单。只从实际输出提取 `webkit PASS` 行。失败也保留清单，核验器会返回非零状态。

```sh
RECEIPT=$(python3 -B - <<'PY'
import hashlib, json, os, sys
from pathlib import Path
from collab.verification import template

env = os.environ
out = Path(env["OUT"])
form = template(env["ROOT"], "legacy-history")
form.update(task="history-probe", run="run-01", delivery="delivery-01",
            version=env["CANDIDATE_VERSION"])
check, = form["checks"]
check.update(operator=env["REVIEW_OPERATOR"], started=int(env["STARTED"]),
             finished=int(env["FINISHED"]), exit_code=int(env["EXIT_CODE"]),
             environment=dict(platform={"darwin": "macos", "linux": "linux"}[sys.platform],
                              runtime=env["ENGINE"], fixture="history_fixture.py"))
lines = (out / "history.log").read_text().splitlines()
markers = [line for line in lines if line.startswith("webkit PASS ")]
for obs, marker in zip(check["observations"], markers):
    obs["actual"] = marker
for name in check["artifacts"]:
    if (out / name).is_file():
        check["artifacts"][name] = hashlib.sha256((out / name).read_bytes()).hexdigest()
if len(markers) == len(check["observations"]):
    form["untested"] = []
if check["exit_code"] or form["untested"] or not all(check["artifacts"].values()):
    check["status"] = "failed"
    form["failures"] = ["history"]
else:
    check["status"] = "passed"
raw = json.dumps(form, ensure_ascii=False, indent=2).encode("utf-8")
with (out / "evidence.json").open("xb") as file:
    file.write(raw)
print(hashlib.sha256(raw).hexdigest())
PY
)
printf '%s\n' "$RECEIPT"
python3 -B -m collab.verification --root "$ROOT" check legacy-history \
  --task history-probe --run run-01 --delivery delivery-01 \
  --version "$CANDIDATE_VERSION" --since "$STARTED" --receipt "$RECEIPT"
```

工作台外壳用同一份 `template workbench-shell` 记录两次检查。各自在对应系统执行以下固定入口，并分别保存 `native-shell.log`、`native-gtk.log`。核验时使用 `check workbench-shell`，在上述绑定参数之外传入 `--author "$AUTHOR" --reviewer "$REVIEWER"`。Linux 设备上准备 GTK 3、WebKitGTK 4.1、PyGObject、Xvfb 和 D-Bus。脚本使用临时显示与本地合成页面。

```sh
python3 -B tests/workbench/native_shell.py -v
/usr/bin/python3 -B tests/workbench/native_gtk.py
```

目录逐级拒绝软链接与 `..`，文件必须是单链接的普通文件。校验器只按限定格式的 ID 和卡上预先声明的文件名开文件，不跟随清单中的任意地址。日志过滤常见凭证格式、私有路径与控制码。请在封存前检查其他敏感内容，尤其是截图。


## 错误历史与回放

`append_error(root, event)` 在独占锁内核验历史和证据，向 `errors.jsonl` 追加一行并同步到磁盘。旧行不重写。缺失证据、历史损坏、顺序错误或半行写入都会阻断后续追加，应先保留原件并查明原因。单行最多 16 KiB，历史最多 4 MiB，一次复核的日志总量最多 64 MiB。超限时另建归档根保留旧记录。

每条事件的公共字段为 `schema=1`、`id`、`component`、`failure_type`、`test`、`at`、`event`、`summary`。同一错误的组件、失败类型和测试名固定，时间为非递减 Unix 秒。`test` 可用点分测试名。按下表顺序追加，只有 `retry` 可以插入未解决阶段。

| 事件 | 额外字段 | 用途 |
| --- | --- | --- |
| `observed` | `seed`、`actions`、`proof` | 非负随机种子、最多 64 个动作 ID、最初失败日志。 |
| `reproduced` | `proof` | 用最小回归测试重现失败，留下独立日志。 |
| `fixed` | `change` | 修复提交或本地变更 ID。 |
| `verified` | `proof` | 同名回归测试的详细成功输出。接受完整 `unittest -v` 的成功记录或 `PASS <完整测试名>` 行。 |
| `proposed` | `layer` | 建议分层为 `test`、`lint`、`architecture` 或 `guide`。建议只进入 `review_required`，由人或主责审查并另行实施。 |
| `retry` | `proof`、`pattern`、`reason` | 保存可验证的偶发现象、复现规律、重试原因与新失败日志，原有失败继续有效。 |

`proof` 是对应脱敏日志的 SHA-256。先把日志保存为 `errors/<id>/<proof>.log`，再追加记录。同一错误不能把一份日志当作两个阶段的证据。观察和复现时保留可识别的 `FAIL` 或 `ERROR` 行。索引只输出分类、状态和待审核 ID，不传递原始建议正文。下例把可信测试器已经保留的原始失败日志登记为首次观察。

```python
from hashlib import sha256
from pathlib import Path
from time import time
from collab.verification import append_error

def record_failure(root, original_log):
    raw = Path(original_log).read_bytes()
    proof = sha256(raw).hexdigest()
    folder = Path(root) / "errors" / "late-01"
    folder.mkdir(parents=True, exist_ok=False)
    with (folder / (proof + ".log")).open("xb") as file:
        file.write(raw)
    return append_error(root, dict(
        schema=1, id="late-01", component="verification", failure_type="stale-run",
        test="collab.test_verification.Evidence.test_replay_late_result_against_deliberately_broken_binding",
        at=int(time()), event="observed", summary="上一轮回执被错误接受",
        seed=0, actions=["collect", "retry", "deliver-old"], proof=proof))
```

以下命令按组件、失败类型和回归测试生成索引。第二条与第三条命令只运行本地已审核的测试代码，不解释或执行历史中的动作或命令。

```sh
PYTHONPATH=src python3 -B -m collab.verification --root "$ROOT" index
PYTHONPATH=src python3 -B -m unittest -v collab.test_verification.History
PYTHONPATH=src python3 -B -m unittest -v \
  collab.test_verification.Evidence.test_replay_late_result_against_deliberately_broken_binding
```

最小回放依次采集 r1、重试到 r2、把 r1 的结果迟送到 r2。测试先验证真实实现会拒绝，再在内存中临时移除轮次检查，要求同一断言抓住这个错误。退出替换范围后再次验证拒绝。此过程不改源码、不调用真实模型、不触发系统鉴权。
