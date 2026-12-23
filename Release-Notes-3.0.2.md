# SoundExplorer 3.0.2

Windows x64 免费正式版。安装包为 `SoundExplorer-3.0.2-Setup.exe`。

## 用 MCP 批量选材、整理 Collection

- 查看每个资料库的授权状态和已保存的 MCP 权限。客户端可以看到资料库名称，只有已授权的资料库允许检索素材。
- 在 SoundExplorer 中批量选中一页搜索结果或指定的多条素材，支持跨库选择。
- 按名称新建 Collection，将选中的素材或指定素材批量加入集合，自动跳过重复项。可按名称或 ID 在新标签页打开指定集合。

在 **Settings → Integrations** 勾选 **Control selections and tabs** 可控制选中和打开集合。新建集合和加入素材需要单独勾选 **Create and add to collections**，默认关闭。选好允许访问的资料库后点击 **Save**。

## MCP 客户端管理

**Settings → Integrations → MCP clients** 分别显示 Codex 和 DeepSeek Harness 的安装状态、已注册的 MCP 版本、服务路径和配置文件位置。悬停可查看完整路径。旧版程序缺少版本信息时显示 **Version unknown**。

首次接入点 **Install**。仍指向其他目录的旧版服务时点 **Update**，原路径失效时点 **Repair**。完成后按提示重启对应客户端。

## 升级

3.0.1 用户可在 **Settings → Updates** 点击 **Check for updates**。3.0.0 的入口在 **Settings → Help & About**。2.0.14 及更早版本请手动下载安装包。

保存工作，退出 SoundExplorer 和正在使用 MCP 的客户端，再运行安装包。覆盖安装到原目录会同步更新 MCP。重新打开 SoundExplorer 并重启客户端即可加载新工具。

客户端会验证更新清单签名、安装包大小和 SHA-256。手动下载可用 `SHA256SUMS.txt` 核对文件。Windows 安装包未使用 Authenticode 签名。
