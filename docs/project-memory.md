# Collab 项目记忆第一版

新会话用项目摘要定位本轮任务，按引用查看原始需求、已经确认的决定和交付证据。一次性执行器由发件方选择需要随单传入的决定，离开 MCP 也能读懂本单目标。

## 八层与记录归属

| 层 | 记录与入口 |
|---|---|
| 执行 | 现有 call、权限、工作目录和各次 run。派单可附已确认决定的文本快照。 |
| 摘要 | context 保留有界的进度摘要，按需列出当前决定和待确认项。 |
| 项目 | 有版本关系的已确认决定。新决定可显式取代旧决定，历史仍可追溯。 |
| 协作 | 复用工单、关联留言和项目成员身份。 |
| 反馈 | 查收、accept/revise/reject 和测试、合并证据分别保留各自来源。 |
| 缓冲 | 候选决定可确认或驳回。提出建议本身不会改变当前决定。 |
| 原始需求与设计 | 显式录入与项目相关的原话和来源标识，允许引用已有工单。个人聊天由用户选择摘录。 |
| 产物 | 保持现有快照、工单产物和 Git 的存储方式，按消息 ID 接回 show/pickup。 |

## 数据与可见性

SQLite 按项目保存正式录入的原文、候选和决定，以及可重建的工单检索索引。重建只更新索引。同步使用稳定 ID 和事务，可重复运行并反映源记录的更新和删除。正文索引仅采集 Collab 管理的内容。外部文件、Git 提交或对话位置可作为文本来源标识，读取工具不按任意路径读取。

每次检索、展开、生成摘要或随单传递都校验项目成员和来源可见性。第一版新录入的设计记录由创建者明确作为项目共享材料发布，只能引用同项目公开来源。私密工单沿用既有读取入口；第一版 SQLite 工单索引只收项目公开工单。确认、驳回和替代都保留操作人及来源。计数、摘要和搜索片段遵守同一范围。

## 第一版接口契约

`collab.memory` 模块提供以下函数。结果为可 JSON 序列化的 dict，记录至少有 id、kind、text、status，列表返回 items。调用失败用 ValueError 或 PermissionError。root 为 Path。

* `query(root, project, agent, *, search=None, ref=None, limit=12)`。默认返回有效决定和候选概览，可按 ref 展开，或在公开工单和项目记忆中搜索，支持中文两字词。工单搜索结果带回原始消息 ID。
* `record(root, project, agent, *, kind, text, source=None, supersedes=None)`。kind 为 source 或 candidate；candidate 的 source 必须为同项目原文或公开消息的 ID，返回新记录。supersedes 可指向当前有效决定。
* `resolve(root, project, agent, *, ref, verdict)`。候选创建者可 confirm 或 reject。确认与替代在同一事务中完成，冲突须显式报告；重复同一操作保持一致。
* `brief(root, project, agent, refs)` 返回有界的字符串，只接受有效决定并标出其 ID，供发件方构建一次性的任务输入。

CLI 暴露 memory query/record/resolve。MCP 通过 collab_context 的可选 memory 查询参数和锁定身份的专用写操作使用同一实现。普通 context、旧工单和未使用记忆的调用沿用既有行为。CLI 和 MCP 内联派单支持显式传入决定 ID，派单时生成快照，重跑同一工单仍使用原任务文件。外部输入文件若与自动附加不兼容，明确提示改用内联正文。

## 验收

使用临时项目完成一次完整接力：记录原话、提出候选、确认、携带决定派单，再用另一个会话查找和展开。验证两字中文查询、替代后历史可读、同一工单重复同步、私密或跨项目引用被拒，以及无记忆参数的旧入口。记录实现差异和测试结果。

## 新会话如何使用

在协作目录运行以下命令，使用自己的注册身份替换示例中的 codex。

```sh
./bin/collab context --project default --agent codex
./bin/collab memory query --project default --agent codex
./bin/collab memory query --project default --agent codex --search '快照'
```

普通 context 给出工单进展。memory query 给出待确认候选和生效决定，用 `--ref <id>` 展开记录，随后用其中的 source ID 回查原话或公开工单。MCP 客户端可在一次 `collab_context` 调用中设置 `include_memory=true`。CLI 派单时可用 `--memory-ref <决定 ID>`，MCP 使用 `memory_refs` 数组。

工作区根目录的 `memory.sqlite3` 保存正式录入的记录。备份协作目录时应包含该库，通过 SQLite 的备份接口获取运行中数据库的一致副本。现有工单文件和交付快照仍需一起保留。第一版使用项目内子串匹配支持中文短词，检索速度取决于项目规模。
