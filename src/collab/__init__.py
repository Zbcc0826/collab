"""协作台 collab：让 Cursor、Codex、Antigravity 用收件箱互相调用 CLI。"""

# 版本号的唯一来源：pyproject.toml 通过 setuptools 动态读取这里，`collab --version` 也输出它。
# 发版时同步更新 CHANGELOG.md 并打 v<版本号> 标签。
__version__ = "0.1.0"

__all__ = ["schema", "runners", "api_channel"]
