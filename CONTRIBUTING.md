# 参与 SoundExplorer / Contributing

可以用中文或英文。Feature requests belong in [Issues](https://github.com/Meidios/SoundExplorer/issues). For a code change, fork `main`, keep the PR focused, and include reproduction steps and test results.

## 先提 Issue 还是直接发 PR？

- **功能建议**：先搜索已有 Issue。描述你在做什么、哪一步受阻、希望看到什么结果。涉及交互、库格式、依赖、权限或安装更新的改动，先讨论方案。
- **Bug**：附上 SoundExplorer 版本、Windows 版本、最短复现步骤、预期和实际结果。播放问题请补充音频后端、采样率、声道数和设备类型。
- **小修复、翻译或文档**：可以直接提 PR。每个 PR 只解决一个问题，不要顺带升级依赖、调整版本号或提交发行产物。

不要公开素材库、工程、日志原件、绝对路径、账户信息或未获授权的音频。尽量用合成信号复现问题。提交代码或资源前请确认有权公开，并保留第三方声明。

提交原创贡献即表示你有权按项目的 [GPL-3.0-only](LICENSE)（仅限第 3 版）提供该贡献。引入或更新依赖、字体、图标或数据时，请注明来源、版本、许可与修改情况，按[发布检查](docs/source-downloads.md#release-checklist)更新第三方声明和离线许可文本。

By submitting original contributions, you agree to license them under GPL-3.0-only. Identify third-party material separately and preserve its upstream terms.

## 提交代码

1. 从 `main` 创建个人分支，目标分支选 `Meidios/SoundExplorer:main`。未完成的改动可以先提 Draft。
2. 阅读[模块边界与数据约束](docs/architecture.md)。用独立的临时库和素材副本验证，不要用工作库试验元数据写回或迁移。
3. 在 Windows x64、Python 3.13 环境下，从项目根目录运行以下命令。修复 Bug 时优先补一项能复现问题的回归测试。

```powershell
uv sync --locked --dev
uv run --locked ruff check src tests scripts soundexplorer.py mcp_stdio.py
uv run --locked python -m mypy
uv run --locked python -m pytest -ra --tb=short
```

4. 填写 [PR 模板](https://github.com/Meidios/SoundExplorer/blob/main/.github/pull_request_template.md)。注明没跑的检查和原因。仅改文档时说明核对过的内容和链接即可。

| 改动 | 请提供的证据 |
| --- | --- |
| 播放、处理、导出 | 输入格式、操作参数、预期和实际的帧数、声道顺序或电平差异 |
| 元数据、库迁移 | 写前写后对比，以及写入失败、取消或重开时的结果 |
| UI | 同尺寸的前后截图或短录屏，注明缩放比例和语言，遮盖文件名和路径 |
| MCP、REAPER、安装和更新 | 授权与拒绝两条路径、失败处理和回退方式；不要附带真实配置或安装包 |

## 审查与合并

维护者先核对改动范围、依赖和检查脚本，再决定是否批准运行外部贡献者的工作流。不要在带有签名环境或真实素材的机器上直接执行陌生 PR。

AI 审查是可选的第二意见。仓库启用 Codex Code Review 后，维护者可在 PR 中评论 `@codex review`，按[审查规则](https://github.com/Meidios/SoundExplorer/blob/main/AGENTS.md)检查回归。修订后以最新提交为准。AI 不负责批准、合并或发布，是否合并由维护者决定。
