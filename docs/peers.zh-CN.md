# 在两台电脑之间派单与验收

适用于 Collab 1.0 开发预览。请使用同一所有者管理的可信设备，每台准备独立的源码目录和工作区。单机收件箱默认不连接其他设备。

## 已配对时，直接用浮窗

1. 在绑定的项目里打开「跨设备」。展开设备栏，可查看本机身份、另一端的名称、设备编号末八位、连接状态和可执行的任务。同名设备按编号区分。
2. 点「＋ 派单」。选设备、任务并填写工单名称。文件检查支持粘贴文本或选择一个文件。先点「核对派单」，再确认目标和内容。离线时工单保存在发单设备，连接恢复后投递。
3. 接单设备在「待我处理」查看申请。已授权的文件检查自动执行。Cursor 每轮都需要点「本次允许 Cursor」并确认，也可拒绝。折叠胶囊轮播的「跨机」数字包含待确认、待核对和待验收的轮次。
4. 发单设备点开工单。查看执行报告、输入摘要、文件清单及时间线，再点「标记已查收」。查收与验收分开记录。在线时可选择「通过本轮」「要求修改」或「拒绝」，后两项需要填写意见。再次确认的编号必须对应正在查看的轮次与交付。
5. 执行设备会收到验收结论。重发保留同一工单和原始输入，新开一轮。可用详情里的轮次菜单回看先前交付。Cursor 会生成新样题，旧许可不会沿用。

在 Linux 桌面，双击左上角的 Collab 图标或文字即可收起，再双击胶囊的标题或状态即可展开。按住标题并移动超过系统的拖动阈值才能拖动窗口。首次显示和展开都会给桌面面板留出空间。

| 任务 | 发给另一台电脑的内容 | 执行与交付 |
| --- | --- | --- |
| 文件检查 | 工单信息、选定文件或文本的实际字节，最多 512 KiB | 只检查字节。返回 `report.json` 和 `report.txt`，列出 SHA-256、字节数、编码与适用时的行数。发单端独立复算。 |
| Cursor 只读测试 | 工单信息和受限动作编号 | 执行设备生成三数求和题。模型只收到内置题目。只接纳核对无误的数字答案，交付 `answer.txt`、`proof.json`。使用已登录的模型服务，可能消耗额度。 |

文件路径、执行目录、Shell 命令、模型名和自由提示词均无跨机输入入口。文件名仍可能被用户手动写进工单名称。原始内容会留在两台电脑的私有队列里，请自行判断是否适合跨机传输。此预览尚未接入远程编辑、渲染、移动端或第三方中继。

## 初次准备

- 两端使用相同的本地开发版本和 Python 3.9 以上版本。只从源码准备独立副本，不要复制任何正在使用的工作区、登录资料、消息、密钥或 `.collab_peers`。
- 下面用 A 代表能主动连接的电脑，B 代表 SSH 目标。只需 A 可以使用系统 OpenSSH 以已验证的别名免交互登录 B。Tailscale、局域网和其他可达的私网都可作为网络路径。示例别名为 `lab-node`，B 的目录为 `~/collab-peer-preview`。两端 `/usr/bin/python3` 应可用。不要关闭 SSH 主机身份校验。
- 每个预览工作区绑定一个已存在的本机项目。双方共享随机项目 UID，各自持有不同的节点 ID。本机的项目名称和设备标签只用于显示。相同项目名不会自动建立互通。
- Linux 浮窗要求图形会话、PyGObject、GTK 3、WebKitGTK 4.1。没有桌面时可使用前台 `peer daemon`，或先在本机启动 `overlay serve`，再用本机浏览器访问预览端口。
- Linux Cursor 样题使用标准用户级安装、可用的 Bubblewrap、系统多架构运行库目录及 CLI 已有的私有登录文件。仅在空白只读挂载中执行 Ask。新建的临时家目录退出即释放，CLI 和登录文件只读，未挂载用户的工作区、插件目录或 SSH 目录。模型服务需要网络。macOS 作为 Cursor 执行端时要求 CLI 内置沙箱可用。无此条件的设备仍可收发文件检查单。

### 在 A 初始化

在独立的源码目录运行。以后打开新终端时，先回到对应目录并重新设置 `COLLAB_ROOT`。

```sh
umask 077
export COLLAB_ROOT="$PWD"
./bin/collab peer init --project default --label "工作电脑"
./bin/collab peer info
```

记录输出中的 `uid` 和 `id`。如节点已初始化，只使用 `peer info`。安装在外置盘时，启动前确认原目录可用。

### 在 B 加入项目

将 A 的 `uid` 填入变量。需要接收 Cursor 样题的设备才添加 `--enable-cursor-test`。

```sh
cd "$HOME/collab-peer-preview"
umask 077
export COLLAB_ROOT="$PWD"
PROJECT_UID="替换为 A 的 uid"
./bin/collab peer init --project default --label "实验电脑" --uid "$PROJECT_UID" --enable-cursor-test
./bin/collab peer info
```

### 在 A 核对并配对

将 B 的完整 `id` 填入变量。系统 SSH 别名和目标目录只在发起配对的终端录入。按下述设置，两端都能发文件检查单，只有 A 能向 B 申请 Cursor 样题。

```sh
export COLLAB_ROOT="$PWD"
NODE_B="替换为 B 的 id"
./bin/collab peer pair --host lab-node --directory collab-peer-preview --peer "$NODE_B" --send-cursor-test
./bin/collab peer list
```

仅用文件检查时，省略 `--send-cursor-test`。反向开放需要 A 初始化时也允许只读样题，并在配对时明确指定 `--receive-cursor-test`。每对电脑只登记一次，不需要反向 SSH 登录。接入第三台时给它独立的目录和节点 ID，显式登记需要互通的每一对节点。不会经第三台设备自动转发。

### 启动两端

请在配对后启动两端预览。18892 是各自的本机端口。无需在路由器上开放端口或把 HTTP 服务改为监听网卡。默认预览不创建系统登录项。

macOS 需要 Xcode 命令行工具。保留 App 相对路径，便于定位对应工作区。

```sh
export COLLAB_ROOT="$PWD"
COLLAB_PEER_PREVIEW=1 COLLAB_PREVIEW_PORT=18892 ./macos/build.sh
open "macos/build/Collab Devices.app"
```

Linux 在桌面会话中运行。

```sh
cd "$HOME/collab-peer-preview"
./linux/collab-peer-preview
```

无图形界面时任选一种前台模式。只运行一次即可。

```sh
export COLLAB_ROOT="$PWD"
./bin/collab peer daemon
```

```sh
export COLLAB_ROOT="$PWD"
COLLAB_CODEX_PROBE=0 COLLAB_AGY_LIVE_QUOTA_DISABLE=1 COLLAB_CODEX_SESSIONS_DIR="$PWD/.preview-sessions" \
  ./bin/collab overlay serve --root "$PWD" --port 18892
```

浮窗和命令行共用本机队列。已有浮窗维护连接时，无需另起 `peer daemon` 或手动 `peer sync`。增加新连接后重开主动连接端预览。Linux 退出托盘后，独立 HTTP 后端可能仍在运行。如需完全停用，请在对应的预览目录执行 `COLLAB_ROOT="$PWD" ./bin/collab overlay stop` 并停止手动运行的前台进程。

## 故障与恢复

| 看到的状态 | 如何处理 |
| --- | --- |
| 没有跨设备入口 | 核对工作区、项目、初始化情况及预览端口。普通单机安装不显示入口。 |
| 离线或等待同步 | 核对 SSH 别名、主机指纹、项目 UID 与两端版本。只恢复原连接，保留原队列。 |
| 执行器未启动 | 邮件可以到达，任务暂不执行。在接单端打开预览或启动前台执行器。 |
| 取消待确认 | 未发出的工单在本机取消。已投递的单等对端确认。若对端已完成，保留真实交付。 |
| 需核对 | 进程中断或结果未知时不会自动重试。执行端确认进程确已结束且没有可交付结果后，才能把该轮结为失败。无法确认时保留原状态。模型额度需要另查。 |
| 确认过期或内容不符 | 重开对应轮次，重新核实交付。确认令牌十分钟有效并且只用一次。若复核仍失败，保留原数据排查。 |

Cursor 每次许可的开工窗口为五分钟，执行时间上限为 140 秒。每条连接按方向逐条确认，重连时先处理积压事件，再领取新任务。工单和待发送事件在同一 SQLite 事务中更新。传输中断可能导致重投，重复消息不触发重复执行。进程崩溃后无法确认的执行保留为「需核对」。不会自动改派其他机器。

## 队列与撤权

`.collab_peers/` 应仅对当前账号开放，目录权限 0700，队列权限 0600。队列包含配对密钥、路由、输入、报告和验收历史，未另行做落盘加密。不要将其放进 Git、共享盘同步任务或对外反馈包。每一端都有独立副本。只读模型题的证据用于核对答案和轮次，无法单独证明对端运行了哪种模型。

`peer list` 列出设备、连接状态和近期任务。`peer show --help` 展示定位具体轮次所需的参数。CLI 的查收、验收同时要求完整交付编号和清单摘要。对端发来的文本不会作为本机命令执行。

如需终止配对，在对应目录执行以下命令，并在另一端对称撤销。撤权保留历史，停止后续收发。已送达的内容和底层 SSH 权限需要分别管理。当前预览不会复用已撤权的旧身份，重新建立连接请使用新的独立节点。

```sh
export COLLAB_ROOT="$PWD"
./bin/collab peer revoke --peer "$NODE_B"
```

## 本地回归

仓库中的专项用例使用临时工作区和本机管道。下面的命令不会拨真实 SSH 或调用模型。

```sh
PYTHONPATH=src python3 -B -m unittest collab.test_peer_actions collab.test_peer_wire collab.test_peer_cursor collab.test_peers
```

界面回归需要 Node.js，以及能被 Node.js 解析到的 Playwright 和对应浏览器。它启动两个回环浮窗，用模拟的 Cursor 适配器验证同名设备选择、离线、折叠、查收、退回、重发和取消。可用 `COLLAB_UI_SCREENSHOTS` 指定独立截图目录。

```sh
node tests/peer-ui/check.cjs webkit
node tests/peer-ui/check.cjs chromium
```

Linux 原生手势回归需要 GTK 3、WebKitGTK 4.1、PyGObject、Xvfb、xauth、xprop、libXtst、dbus-run-session 和 xfwm4。脚本创建临时用户目录、隔离的 X11 显示器和本地测试服务，检查小屏幕上的标题双击、拖动、轻微抖动、筛选按钮以及收起与展开后的实际窗口尺寸。

```sh
/usr/bin/python3 -B tests/peer-ui/linux_gestures.py
```

实机验收另行进行。应核对两端节点身份、指定的执行器、每轮的开工次数、交付编号、清单摘要及双方看到的验收意见。需要测试断线时，仅断开测试会话，保持网络及其他连接不变。
