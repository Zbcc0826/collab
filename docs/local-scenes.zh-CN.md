# 本机场景与逐轮验收

适用于 Collab 1.0。本文用独立工作区演示本机场景。已有的通用项目、收件箱、Call 分组和手动回执可以照常使用。这里的 A 和 B 是同一台电脑上的两个执行目录，示例仅在本机执行。跨机派单请另看[设备配对与逐轮验收](peers.zh-CN.md)。

## 从浮窗试一遍

1. 新建项目，选择「PV 与视频」。保留查视频参数、合成样片和独立复验。选择「空白」时可以零勾选，直接派人工单。
2. 点「派单」，选发起人与协作者、动作和镜头。核对任务要求、输入、子步骤和预期文件。投递后可选择稍后执行。只有明确确认的计划才会开工。
3. 在合成工单里展开「交付」。点击「复验这版」，检查复验单引用的轮次和交付编号，确认执行。复验器会在内存中重建样片，只交一份报告。
4. 回到原片的同一轮，点「刷新」。点选七个帧号并排看原片和复建片，从头播放五秒，再勾选画面确认。查收后可提交「通过本轮」。要求修改或拒绝时填写意见，说明具体帧号和期望效果。
5. 修改镜头时点「核对重跑」，切换镜头并核对差异。确认新开一轮后，仍可在同一工单内选择上一轮。新的一轮要单独复验、查收和判断。

预设决定候选工具。项目负责人可以在管理项目中调整勾选，关掉工具组只影响新计划。**已有通用项目启用场景后，新单只能选人工协作或受限动作，目前没有切回通用项目的入口。** 已派发的旧单保留原执行方式。需要立即停止旧计划时，请由本机所有者撤销对应的执行许可。

| 操作 | 读取 | 产出与限制 |
| --- | --- | --- |
| 人工单 | 文本 | 只投递收件箱。收件人按原流程提交回执 |
| `media.probe` | 一份本机 MP4 或同项目的成片 | `probe.json` 仅列出媒体参数、输入摘要和工具版本。只调用 ffprobe |
| `video.render` | 标准时间轴与合成素材 | H.264 MP4、时间轴、两份原图、预设、版本锁、逐帧证据、复验说明，共 8 份文件和清单 |
| `video.verify` | 完整交付包 | `verification.json`，含原片与复建片的时间戳、运动轨迹和七组 320 × 180 对照图。临时重建片不落盘 |
| 模型生成 | 暂未接入 | 即使勾选也不能执行，不会自动安装、付费或转云端 |

浮窗导入上限 8 MiB。命令行导入仅接受当前用户的普通文件，单文件最多 32 MiB，交付最多 32 份文件、合计 64 MiB。下载的 ZIP 解压到新目录后可供命令行复验。不要修改原包，编辑时间轴时另存副本。

## 本机条件

- 基础协作和空白项目只需 Python 3.9 以上版本。视频示例需要 ffprobe、带 libx264 的 FFmpeg，以及可用的进程隔离。工具从 `PATH` 或 `COLLAB_MEDIA_BIN` 指定的绝对目录读取。可以先运行 `./bin/collab scene list` 查看缺失项。仅探测项目只需 ffprobe。
- macOS 本地测试使用系统的 sandbox-exec、独立的媒体工具目录和同一发行包下的运行库。主程序和主要编解码库纳入版本锁。若安装布局不兼容，操作会停止。Linux 要求系统 `/usr/bin` 下的工具和 Bubblewrap。两端使用不同版本的 FFmpeg 时，可通过[独立复验单](peers.zh-CN.md)核对每一帧。
- 从**独立的源码副本**构建预览 App。选择空闲的本机端口。在副本中保留 App 的相对位置，应用按此定位工作区。构建命令不会安装登录项。

```sh
export COLLAB_ROOT="$PWD"
# 若 ffmpeg 和 ffprobe 不在 PATH，请先将 COLLAB_MEDIA_BIN 设为它们所在的目录。
./bin/collab scene list
COLLAB_PREVIEW_PORT=18891 ./macos/build.sh
open "macos/build/Collab Preview.app"
```

## 用命令行复跑

以下例子假定当前目录是独立副本，`COLLAB_ROOT` 指向该目录，且 agy、codex 都已启用。它们是这张工单的发起人与收件人。工具在本机运行，不会启动两者的模型。后续示例中大写变量代表上一步实际返回的值。

```sh
./bin/collab project create --name studio --preset video
./bin/collab project create --name notes --preset blank
./bin/collab post call --from agy --to codex --project notes \
  --subject '审片意见' --body '请写出第一个需要修改的帧号'

./bin/collab post call --from agy --to codex --project studio \
  --subject '第一条样片' --body '核对横移方向和首尾停留' \
  --action video.render --shot subject
```

把返回的首行保存为 `CALL`。查看 `plan_id`、动作、子步骤、输入、版本锁、联网与预算，确认后把本次摘要设为 `PLAN`。

```sh
./bin/collab scene inspect "$CALL"
./bin/collab run "$CALL" --approve-plan "$PLAN" --idempotency-key take-one
./bin/collab pickup "$CALL" --json
```

记录 `run_id`、`snapshot_id` 和 `delivery` 下的 `delivery_id`、`manifest_digest`，分别设为 `RUN`、`SNAP`、`DELIVERY`、`DIGEST`。用下面任一方式建复验单。每张复验单都有自己的工单和计划，需另外核对、执行。

```sh
# 原工作区内引用已交付的确切轮次
./bin/collab post call --from agy --to codex --project studio \
  --subject '复验本轮' --body '逐帧核对原片与复建片' \
  --action video.verify --source "$CALL" --source-run "$RUN"

# 导出并将完整的新目录交给另一个空工作区
./bin/collab scene export "$CALL" --run-id "$RUN" --dest "$HOME/take-one"
# 在已建好视频项目的 B 工作区执行，先将交付包复制到 B 可读取的本机目录
./bin/collab post call --from agy --to codex --project studio \
  --subject '从交付包复建' --body '不访问原工作目录' \
  --action video.verify --bundle "$HOME/take-one"
```

B 可以独立验证并输出报告。跨工作区报告回传未开放。原片的正式验收会在原项目中查找可见且引用一致的有效复验单。核对原片、同帧画面与复验报告后，在原工作区查收。仅在确已完整播放并决定通过时，才提交下面的通过命令。

```sh
./bin/collab pickup "$CALL" --run-id "$RUN" --snapshot-id "$SNAP" --ack
./bin/collab post review --from agy --to codex --target "$CALL" \
  --subject '原片验收' --verdict accept --comment '同帧对照和播放均符合要求' \
  --run-id "$RUN" --delivery-id "$DELIVERY" --manifest-digest "$DIGEST" \
  --owner-confirm --played
```

- 换镜头时可用 `./bin/collab scene revise "$CALL" --expected-run-id "$RUN" --previous-plan "$PLAN" --shot camera`。拿到新摘要，核对差异后用 `./bin/collab run "$CALL" --approve-plan "$NEW_PLAN" --force --expected-run-id "$RUN"`。复用旧计划时跳过修改，提供旧摘要。重投同一步使用同一幂等键，新轮要换键或省略。
- `timeline.json` 支持调整 `shot`、`start_x`、`end_x`。起止横坐标为 256 到 1024 内递增的偶数。把另存的文件交给 `--timeline`，可新建合成单或修改原计划。两份 YUV420 原图的尺寸和格式见交付包内的 `replay.md`。
- 只查参数可建 `--preset video --groups probe` 项目，使用 `--action media.probe --media "$HOME/sample.mp4"`。空白项目也能勾选探测工具。用 `./bin/collab project list --json` 核对 `config_rev`，再执行 `./bin/collab project scene studio --scene-rev 1 --preset video --groups probe`。版本已变化时要刷新再改。
- 通过 MCP 的锁定身份可用 `collab_guide(include_scenes=true)` 查看目录，用 `collab_post_call` 的 `intent` 申请固定动作。MCP 不接收任意本地导入路径，也不会代替本机用户批准执行或通过验收。

## 如何判断结果

标准样片为 5 秒、1280 × 720、24 fps、H.264、无音轨。帧号从 0 起。前后各 12 帧静止，中间 96 帧横移。主体运动时背景标记不动。镜头平移时主体固定在场景内，标记与主体一起移动。完整解码检查全部 120 帧的时间戳、运动方向与停留。第 0、11、12、59、107、108、119 帧附带原片及复建片对照图。位置误差上限 2 像素，仅适用于本例。清单逐文件核对字节和摘要，重编码无需得到字节相同的 MP4。

查收表示收到该轮。正式裁决绑定工单、轮次、交付编号和清单摘要。每轮只允许一个终态结论。修改意见可在同一 Call 下查看。任务说明、工具版本或冻结输入缺失、篡改和权限变化都会中止执行，不会自动采用新版。缺少复验、整片播放声明或已查收记录时，原片不能通过。

## 运行边界与兼容

- 仅信任本机账号和本机工作区。浮窗只监听回环地址，写入核对同源，裁决有十分钟有效、绑定单份交付的单次确认。CLI 的 `--owner-confirm` 与 `--played` 是操作者的明确声明。可以任意执行本机命令或改写工作区的同账号程序仍需信任，本版没有跨账号鉴权、远程凭据或防篡改审计。
- `COLLAB_SCENE_ACTIONS` 用逗号列出允许动作，例如 `media.probe`。`COLLAB_SCENE_DENY_STEPS` 用逗号列出禁止步骤，例如 `encode` 会同时禁用合成与包含重建的复验。对启动浮窗服务和 CLI 的环境分别设置。运行前和执行器认领后都会检查，未提供无隔离回退。
- 新式受限任务及其回执、裁决和回应为 `inbox/<agent>/<id>.collab2`，内容仍是 JSON。旧客户端只扫描 `*.json`，无法对这些任务批量查收。新版同时读取两种格式。人工单和旧式工单继续使用 `.json`。备份时保留完整工作区及原路径。回退时退出预览并回到原工作区，不要让两个版本共同管理同一目录。
- 文件位于 `projects/<project>/artifacts/<call>/runs/<run>/delivery/`，冻结输入位于同一工单的 `inputs/<plan>/`。历史交付不会在第 33 轮被清理。回执指向当轮的 `runs/<run>/output.txt`，文本摘要不能替代文件清单。

## 开发验证

默认测试不依赖媒体工具。设置 `COLLAB_TEST_VIDEO=1` 后增加真实合成、独立复验和本机进程限制测试。请在独立、可写的源码目录运行。

```sh
HOME="$PWD" PYTHONPATH=src COLLAB_TEST_VIDEO=1 python3 -B -m unittest discover -s src/collab -t src -p 'test_*.py'
```
