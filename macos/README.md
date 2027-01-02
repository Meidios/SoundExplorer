# Native macOS package / macOS 原生安装包

Run the **macOS PKG** workflow manually on a reviewed commit. Choose both architectures or a single native runner. This workflow has read-only repository access. It produces test artifacts, without publishing releases or changing Windows checks.

手动选择审核过的提交运行 **macOS PKG**，可同时验证两种架构或只选其中一种。工作流仅有仓库读取权限，产物供测试使用，不发布 Release，不改变现有 Windows 检查。

## Build / 构建

Use a clean checkout, Xcode command line tools, uv, Python 3.13 and OpenSSL 3. Intel may need Rust to build dependencies. Use a native system for each architecture.

在干净的工作目录中使用 Xcode 命令行工具、uv、Python 3.13 和 OpenSSL 3。Intel 可能还要用 Rust 编译部分依赖。在每种处理器的原生系统上分别构建。

~~~
export OPENSSL_DIR="$(brew --prefix openssl@3)"
uv sync --locked --dev --no-install-project
source .venv/bin/activate
bash macos/package.sh
~~~

## Scope and verification / 范围与验证

- Choose the PKG in dist that matches the machine architecture. The application installs at /Applications/SoundExplorer.app. The app is ad hoc signed. The PKG has no Developer ID signature and is not notarized. Treat artifacts as test builds. Verify the release policy before distribution.
- The workflow uses a disposable Mac. It checks the installed paths, signature integrity, bundle version, Mach-O deployment targets, interrupted scans, two native window launches, authorized library access through the packaged MCP command, and denied operations. It uses synthetic WAVs. Do not run the installation check over an existing installation.
- Use the installed command /Applications/SoundExplorer.app/Contents/MacOS/SoundExplorer.MCP with a local MCP client. User data defaults to ~/Library/Application Support/SoundExplorer. Back up existing data first. To remove the test application, quit it and move that specific app to the Trash. Keep the user data.
- The Windows updater and REAPER installation workflow are outside the scope of this package.

在 dist 中选择与本机架构相符的 PKG。程序固定安装到 /Applications/SoundExplorer.app。应用仅有临时签名，安装包没有开发者签名，未做 Apple 公证。产物仅供测试，正式分发前应单独确认签名和发布策略。

工作流在一次性 Mac 环境中检查安装目标、签名完整性、版本、各组件系统要求、扫描中断恢复和两次原生窗口启动，并用安装后的 MCP 命令验证授权库及拒绝操作。声音使用合成 WAV。请勿覆盖已有正式安装测试。

客户端可指定 /Applications/SoundExplorer.app/Contents/MacOS/SoundExplorer.MCP。默认数据目录是 ~/Library/Application Support/SoundExplorer。请先备份，撤回测试时退出程序，只移除对应应用，保留用户数据。此包不涉及 Windows 更新助手及 REAPER 安装流程。
