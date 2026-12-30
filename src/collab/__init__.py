"""协作台 collab：让 Cursor、Codex、Antigravity 用收件箱互相调用 CLI。"""

# 打包元数据、命令行、MCP 服务和 macOS 构建脚本共用此版本号。
# 发版时同步更新 CHANGELOG.md 并打 v<版本号> 标签。
__version__ = "2.0.0rc1"

__all__ = ["schema", "runners", "api_channel"]
