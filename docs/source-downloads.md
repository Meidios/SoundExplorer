# 各版本源码 / Release sources

请按安装包的版本号下载 `SoundExplorer-版本号-Source.zip`。压缩包包含对应版本的应用源码、资源、REAPER 脚本、依赖锁文件、构建与安装脚本、测试和许可文件。自 3.6.22 起，安装包和源码包的 SHA-256 列在同版发行页的 `SHA256SUMS.txt` 中。3.6.17 至 3.6.21 的原安装包摘要见对应源码包内的 `SOURCE.txt`。第三方组件源码见包内 `THIRD_PARTY_NOTICES.md`、`THIRD_PARTY_LICENSES.txt` 和 `uv.lock`。

| Windows 版本 | 对应源码 | 源码 ZIP 的 SHA-256 |
| --- | --- | --- |
| [3.6.22](https://github.com/Meidios/SoundExplorer/releases/tag/v3.6.22) | [3.6.22 Source.zip](https://github.com/Meidios/SoundExplorer/releases/download/v3.6.22/SoundExplorer-3.6.22-Source.zip) | [SHA256SUMS.txt](https://github.com/Meidios/SoundExplorer/releases/download/v3.6.22/SHA256SUMS.txt) |
| [3.6.21](https://github.com/Meidios/SoundExplorer/releases/tag/v3.6.21) | [3.6.21 Source.zip](https://github.com/Meidios/SoundExplorer/releases/download/v3.6.21/SoundExplorer-3.6.21-Source.zip) | `b950fb3c016e65af5a685d193f4f4da3cdc169445b34e7c7c559c8f754a7bde4` |
| [3.6.20](https://github.com/Meidios/SoundExplorer/releases/tag/v3.6.20) | [3.6.20 Source.zip](https://github.com/Meidios/SoundExplorer/releases/download/v3.6.20/SoundExplorer-3.6.20-Source.zip) | `9f72e7a28e91333edd2bc4d7b435c4c00f603a0abe5d9776146d7c48a5638b61` |
| [3.6.19](https://github.com/Meidios/SoundExplorer/releases/tag/v3.6.19) | [3.6.19 Source.zip](https://github.com/Meidios/SoundExplorer/releases/download/v3.6.19/SoundExplorer-3.6.19-Source.zip) | `f0a52b062543ae24a021a88e79266bbc2904f9d475b120936b68c05977239ee3` |
| [3.6.18](https://github.com/Meidios/SoundExplorer/releases/tag/v3.6.18) | [3.6.18 Source.zip](https://github.com/Meidios/SoundExplorer/releases/download/v3.6.18/SoundExplorer-3.6.18-Source.zip) | `988ec2f6e952cc1c8407256203d99ef0de29f08aedb3615ca4bbe0c140ff4e5e` |
| [3.6.17](https://github.com/Meidios/SoundExplorer/releases/tag/v3.6.17) | [3.6.17 Source.zip](https://github.com/Meidios/SoundExplorer/releases/download/v3.6.17/SoundExplorer-3.6.17-Source.zip) | `04110c255bf1009014c7cb068f76fa93bc96a557680e72c90386e3e8c31f090c` |

```powershell
Get-FileHash .\SoundExplorer-3.6.22-Source.zip -Algorithm SHA256
```

3.6.17 至 3.6.21 这五版的源码和许可文件是发行后补充的，未替换安装包或签名更新清单。原 `SHA256SUMS.txt` 仅列安装包。历史构建脚本按原样保留，不会自动添加后来补充的许可文件。旧版的开发环境和测试前提见各包内 README。

**其余 14 个历史版本**：3.0.0、3.0.1、3.0.2、3.1.0、3.6.1、3.6.5–3.6.9、3.6.12–3.6.14、3.6.16 尚无经过核验的完整源码包。`main` 不是这些版本的替代下载。

**English:** Use the named `-Source.zip` asset for your exact installer version. From 3.6.22, verify both assets against the `SHA256SUMS.txt` on that release. The automatic GitHub **Source code** links through `v3.6.21` contain distribution notes, not the application. The five archives for 3.6.17–3.6.21 preserve the original build inputs, with licensing and public documentation supplied separately. Earlier releases do not yet have verified source archives. The [development branch](https://github.com/Meidios/SoundExplorer/tree/main) can differ from released software.

## Release checklist

1. Review dependency, asset and native library changes. Update [third-party notices](../THIRD_PARTY_NOTICES.md), source URLs and the pinned inputs in `scripts/collect_licenses.py`. From the locked Windows environment, refresh the [offline collection](../THIRD_PARTY_LICENSES.txt) when needed:

   ```powershell
   uv sync --locked --dev
   .\.venv\Scripts\python.exe -B scripts/collect_licenses.py --inno "$env:LOCALAPPDATA\Programs\Inno Setup 6"
   ```

   This maintenance step needs network access. Check the diff, including CPython and Inno Setup versions, before committing it. Ordinary builds use the checked-in license files.

2. Use a clean source tree for a new version. Run `.\scripts\build_release.ps1 -VerifyOnly` to verify the build in isolation. Review the ZIP contents before publishing. Check that Setup includes `licenses\LICENSE`, `licenses\THIRD_PARTY_NOTICES.md`, `licenses\THIRD_PARTY_LICENSES.txt` and `licenses\SOURCE.txt`. The latter points to the official versioned source URL; distributors of modified builds must provide their own matching source and update the URL.
3. For release, build with `.\scripts\build_release.ps1 -Isolated`. Publish `SoundExplorer-<version>-Setup.exe`, `SoundExplorer-<version>-Source.zip` and `SHA256SUMS.txt` **from the same build** on the `v<version>` release, alongside the notes and signed update manifest. Keep the source available wherever the installer is offered. Do not publish the verification build or reuse an old tag for different code.
4. Link the ZIP beside the installer on the release page, update this index and the README, then verify the public downloads and both SHA-256 values. Keep past releases and their matching source files accessible.
