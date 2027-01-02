# SoundExplorer 3.6.22

SoundExplorer 是一款免费的 Windows x64 本地音效库管理工具。可以用关键词和 UCS 分类筛选素材，在 Space 音色地图中扫听，或将选区和分层音效拖入 DAW。

[下载 Windows 安装包](https://github.com/Meidios/SoundExplorer/releases/latest) · [下载 3.6.22 对应源码](https://github.com/Meidios/SoundExplorer/releases/download/v3.6.22/SoundExplorer-3.6.22-Source.zip) · [各版本源码](docs/source-downloads.md) · [GPL-3.0-only](LICENSE) · [产品介绍](https://www.meidios.cc/products/?app=soundexplorer) · [提交问题或建议](https://github.com/Meidios/SoundExplorer/issues) · [贡献指南 / PRs](CONTRIBUTING.md)

**安装与校验**：在 Releases 下载 `SoundExplorer-版本号-Setup.exe`，用 PowerShell 的 `Get-FileHash -Algorithm SHA256` 与同版 `SHA256SUMS.txt` 核对。升级前请先备份资料库。历版说明、安装包和签名更新清单均保留在[发行记录](https://github.com/Meidios/SoundExplorer/releases)中。

**获取源码**：请在对应发行页选 `SoundExplorer-版本号-Source.zip`，按[版本索引](docs/source-downloads.md)核对 SHA-256。`v3.6.21` 及之前标签自动生成的 **Source code** 不含应用源码。[main 开发版](https://github.com/Meidios/SoundExplorer/archive/refs/heads/main.zip)可能包含尚未发布的修改。

## License / 许可证

SoundExplorer 原创代码按 [GNU GPL 第 3 版](LICENSE)（仅限该版，`GPL-3.0-only`）授权，在法律允许的范围内不提供担保。第三方组件、字体、图标和数据保留各自条款，见[第三方许可声明](THIRD_PARTY_NOTICES.md)和[离线许可文本](THIRD_PARTY_LICENSES.txt)。使用软件不会自动改变你的录音、素材库或导出音频的许可。

Copyright (C) MEI (Meidios) and SoundExplorer contributors. SoundExplorer is free software: you can redistribute it and/or modify it under the GNU General Public License **version 3 only**. It comes without warranty to the extent permitted by law. For a Windows release, download the matching `-Source.zip` from [the version index](docs/source-downloads.md), not the development branch.

The [3.6.22 Windows build](docs/release-notes-3.6.22.md) starts without unpacking the GUI runtime on each launch. It also improves library switching and waveform rendering, and lets you add a folder or a library to a collection. To upgrade from 3.6.7 or earlier, run the installer manually once.

SoundExplorer is a local-first Windows sound-effects library manager built with Python and PySide6. It scans WAV, FLAC, MP3, AIFF, and AIF files; indexes professional metadata; previews audio; detects regions; and exports selections for use in a DAW.

In **Settings**, **Apply** saves changes and keeps the window open. **Cancel** discards edits made since the last successful Apply. **Save** commits the current settings and closes the window.

## Language / 语言

Choose **Settings → General → Language / 语言**, select **English** or **简体中文**, save and restart SoundExplorer. English is the default.

在「设置 → 常规 → Language / 语言」中选择简体中文，保存并重启。右侧 UCS 分类和浮窗保留英文名称，在全角括号内显示中文，例如 **WEAPONS （武器）** 和 **ARMOR （护甲）**。可用英文、中文或 CatID 搜索。自定义分类没有译名时显示原名。

## Background analysis

**Settings > General > Background analysis > Use GPU acceleration** is on by default. SoundExplorer keeps a compatible OpenCL GPU ready across batches and library switches. Eligible clips use the same upload for true-peak screening, spectral analysis, K-weighted loudness and harmonicity. The CPU verifies true peaks and applies the loudness gates. Short clips, very long prefixes, busy devices and unsupported drivers fall back to CPU processing for some or all of these calculations. Saving the setting applies it to subsequent files without a restart.

## MCP and REAPER

Open **Settings > Integrations** to register SoundExplorer with Codex or DeepSeek Harness Desktop in one click. For other clients, use **Copy MCP configuration**. Enable agent connections, choose libraries, save and restart the client. For REAPER, verify the resource folder, click **Install bridge & auto-start**, enable project access and save. Restart REAPER once. Both integrations and audio sharing start disabled. See [连接与工作流](docs/mcp.md) for permissions, examples and placement rules.

## Development

Requirements: Windows 10/11 x64, Python 3.13, and `uv`.

```powershell
uv sync --locked --dev
uv run --locked python -m pytest
uv run --locked python soundexplorer.py
```

For bug reports, feature proposals and pull requests, see [CONTRIBUTING.md](CONTRIBUTING.md). The source is on `main`; release tags through `v3.6.21` point to distribution notes only.

Runtime data is stored under `%LOCALAPPDATA%\SoundExplorer`. Exported regions default to `%USERPROFILE%\Documents\SoundExplorer\Transfer`. The source tree's legacy `data`, `Caches`, `Transfer`, `Old`, and `UCS` directories are not application resources and are never included in a release.

## Release

For a local check without application launch, use `./scripts/build_release.ps1 -VerifyOnly`. It runs tests, builds under a fresh temporary root and checks the frozen runtime, update helper, installer, source ZIP, notices and versions. Keep `dist/SoundExplorer.exe` and `dist/_internal/` together; the GUI no longer unpacks its dependencies on each launch. Add `-SkipInstaller` if Inno Setup 6 is unavailable. A normal release build cleans the project's output directories and runs a Windows startup probe. See [publishing and license checks](docs/source-downloads.md#release-checklist).

Download the Windows x64 installer from the [product page](https://www.meidios.cc/products/?app=soundexplorer) or [GitHub Releases](https://github.com/Meidios/SoundExplorer/releases/latest). See the [3.6.22 notes](docs/release-notes-3.6.22.md) and the [3.0 upgrade and rollback guide](docs/upgrade-rollback-3.0.md).

**When upgrading from 3.6.11, let queued imports finish first.** A single file still waiting in the old client's queue may need to be dropped into the library again after the upgrade. The source file stays intact. Version 3.6.12 saves queued requests for updates it initiates.

Startup checks run once per session by default. Click **Update** in the title bar to review the signed release notes, or use **Settings > Updates** to check manually or disable automatic checks. **Later** dismisses the offer without downloading. When a release is already available, **Check again** refreshes the version and download sources. Review the new offer before confirming. If a download fails, reopen the offer to see the error and retry.

In the installed Windows x64 app, **Restart & Update** verifies the package, saves the workspace, stops active library work, installs in place and reopens SoundExplorer. Saving and stopping have a combined two-minute limit. A timeout or an early helper exit cancels installation. Interrupted analysis and pending scans, including individual audio files, can resume when the library reopens. The installed 3.6.7 release and older clients still use their existing manual installation flow.

SoundExplorer reuses a matching installer from Downloads only after checking its size and SHA-256. The original file stays untouched. A successful update clears the cached package and manifest. The installed app checks for leftover files on startup, including retired update helpers. Pending updates remain available for retry.

For a separate offscreen trial, run `python -B scripts/check_rc.py "<fresh local -VerifyOnly output>" --long`. It runs the copied executable against a generated audio library and checks source-level exports. Use only your own trusted build. This command does not run Setup or open a desktop window.

## Finding and auditioning sounds

Choose **Settings > Appearance > Theme > SIGNAL / 04** for a square-edged dark workspace. The bright row identifies the current item in a selection. Other selected rows have a dark fill and a stripe on the left. The orange playhead and amber crossfades stay distinct from the accent color. The accent preview shows the preset, the color used after contrast adjustment and the text contrast ratio. Click **Apply** or **Save** to use the color. SIGNAL / 04 remembers its own accent. Graphite remains the default.

**Folders** shows every directory between an imported folder and its indexed sounds. Use the arrow to expand a branch. Click a folder name to browse its sounds and those in its subfolders. The count includes both. Hover over a name to see the full path.

Right-click a result and choose **Show in Library**, or click its cover in **Info**, to browse its entire imported folder with the sound selected. The original tab keeps its search and filters. For files outside registered folders, this opens the source library. **Show in Folder Tree** expands the path and highlights the file’s immediate folder without changing the search.

Select one or more results and drag them onto a collection in the sidebar. You can also right-click the selection and choose **Add to Collection** to pick an existing collection or create one with **New collection…**. Collections keep a reference to each original file, even when EQ is on. Adding the same file again skips the duplicate.

Open **UCS** in the inspector (Ctrl+U) and choose **This library** to see recognized categories, subcategories and file counts. Click a category or subcategory to show its files across the current library. This clears the previous query and filters. Use **All UCS** to browse the full catalog and apply a category within the current search. The gear menu manages the catalog.

Right-click any column heading and choose **Edit columns…** to show, hide or reorder columns. Right-click one or more files and choose **Edit Metadata…** (Ctrl+M) to edit their tags. **UCS…** fills the selected category fields for review. Batch edits default to **Fill blanks**. Choose **Replace** to overwrite existing values, then confirm the write.

Use **Settings > Appearance > Search results** to switch off match highlighting or choose text color and background color independently. Closing the application saves panel visibility, column order, widths, sorting, volume and Match. Saved layout slots stay separate.

- Switch between **List** and **Space** in the center of the title bar. Space maps files with at least five usable acoustic features. Search keeps their positions and dims excluded files. Zoom in to separate dense groups. Switch **Timbre** to **UCS** for category colors and click a legend entry to isolate it.
- Enable **Settings → Playback → Play automatically on selection** to audition files as you select them in List or drag through points in Space. Drag empty space or use the middle button to pan. Scroll to zoom. The first **Similar** waveform holds the reference while you compare neighbors with Up and Down. Spacebar controls playback. Esc resets the map.

- Use the book icon in the **List** or **Create** search field to open **Search syntax**. Copy the example or select individual expressions. See the [Chinese search reference](docs/search-syntax.zh-CN.md) for Personal, UCS, audio and Take filters.
- Try `ice hit, fire hit, explosion, magic impact -"dark magic"`. A file can match any of the four groups. Spaces require all words in a group by default. Quotes keep words together. A comma, Chinese comma, `|` or `OR` starts another group. Exclusions and field filters apply to all groups in that search. In Create, each item can have its own query. Blank items use the main search.
- Type `bodyarmo` or `bodyarmor m` to match word prefixes. The filter button opens Advanced search with saved presets, recent filters, UCS, tags and acoustic ranges.
- Enable Natural language for local rules such as `stereo metal under 2 seconds` or `2 秒以内的立体声金属撞击`. The preview displays the interpreted query. Translation uses a built-in Chinese and English sound vocabulary.
- Click a result waveform to audition from that point. The dice button plays a random sound from the current results. The reset arrow beside the pitch field restores forward playback at normal speed.
- With **Take** and **Play automatically on selection** enabled, click a file in **List** to audition its takes in order. Click a numbered take or use Left and Right to start elsewhere. Playback continues through the last take by default. Open the menu beside **Take** to choose **Play one take**, **Loop current take** or **Play takes in sequence**. If no take is detected, ordinary playback uses the whole file. Adjust detection, **Pre-roll** and **Post-roll** in **Settings → Region**. The menu beside **Take** also opens this page. Try the **Foley** preset for short hits.
- Right-click a gap in the waveform and choose **Start new take here**. The new take runs from the click to the next take or the end of the file. You can also start a take when detection found none. Right-click a take to split it, merge it with the next take or use a hand-drawn selection as its boundaries. **Undo take edit** restores the previous boundaries. Clear any `take:` or `takes:` filter before editing. Save the range with **Add Clip** before changing files or running detection again.
- Open **Loop Maker** on a Take or a waveform selection. Main playback stops and stays stopped when you close the editor. The window remembers its size and position. Drag **IN** or **OUT** to trim or drag inside to move. Use **Ctrl+Z** to undo and **Ctrl+Y** to redo. New loops default to a 150 ms **Cross Fade**, capped at one sixth of the selection. Scroll over **Cross Fade** for 10 ms steps or hold **Shift** for 1 ms steps. The cut points and output duration display seconds. You can enter more decimal places for sample-accurate edits.
- Set a target duration or check **Auto length**, then click **Find loops**. Multiple candidates share a crossfade so each can repeat or lead into any other. **Align duration** adjusts just the checked rows to the target output duration, accounting for overlap and playback speed. **Restore manual** returns to your edits before the search.
- Select a row and press **Space** to start or stop. **Sequential** cycles through checked rows from that row. **Random** starts there and shuffles each round. An unchecked row plays alone. Click the waveform or drag the ruler to cue or seek. The **Loop seam** view shows every channel together. Zoom with its menu or scroll over the seam.
- **Add Clips** saves checked rows. Enter a base name once and review the numbered names before saving. **Send to DAW** opens the REAPER placement preview. **Drag to DAW** delivers rendered files to an application that accepts audio drops. Both buttons include **every listed loop** in table order. For a single WAV, drag the candidate row directly to a DAW track, even if unchecked. The file keeps its row number and the candidate list stays intact.
- Click **L** or **R** on a stereo waveform to mute that channel and hear the other in the center. Click the same letter again to restore stereo. Choose a monitor mode above the EQ. Set the **Match** target and LFE downmix in **Settings > Playback**.
- EQ applies to previews and DAW drags. Drag a band for frequency and gain, scroll over it to change Q, or enter values directly. Lock keeps the bands when switching files. Processed drags create 32-bit float WAVs in Transfer. Monitor routing, channel mutes and loudness matching affect playback only. Use **Cover…** to choose artwork for a library.
- Drag in the upper 80% of the waveform to select a range, or Shift+drag anywhere. Click or press Esc to clear a selection. Drag from the bottom 20% inside the selection to send it to a DAW, or start outside the selection in a detected region to send that entire region.

## Create and edit layered sounds

- Open **Create** next to **List** and **Space**. Choose libraries, enter keywords and set the controls. For twenty five-layer mixes, set **Groups** to 20 and **Items** to 5. Click **Generate** or press **Enter** in a search field. Each mix uses distinct recordings. The workspace supports 1–128 groups of 2–8 layers. **Trim** caps the duration including start offsets and preserves shorter sounds. **Normalize** sets each non-silent mix to −1 dBFS peak.
- Enable **Advanced search** in **Create** to give each layer its own keywords. **Items** sets the number of search fields. A blank field uses the main search. You can leave the main search empty if every layer has keywords. Press **Enter** or click **Generate** to apply the searches.
- Create draws one Take from each recording when detection finds events. Take duration filters apply before the draw. Pre-roll and post-roll stop at adjacent Takes. A file without detected events remains available as one source. Parameter and preset changes stay in the editor until you generate again. Playback, saving and export use the cards on screen.
- **Transient Sync** is on by default. It lines up impact attacks with the energy crest of slower swells. A whoosh can start before a hit. Turn sync off to use random **Offset** and start-based trimming. The switch is saved with presets.
- **Create** and **Variation** keep separate results, controls, selections and undo histories. **Clear** empties the current batch and keeps the controls ready for another run. Undo restores the cleared batch.
- Right-click a layer in **Create** and choose **Show in List** to locate the source recording. Right-click a group and choose **Make variations…** to use the whole group as the original in **Variation**.
- You can also select 2–8 results in List. Click **Make variations** beside Loop Maker, drag the selection onto **Create**, or click **Make variations (N)** in an empty **Variation** panel. The context menu in both List and Clips also offers **Make variations…**. A count of four adds four groups beside the original.
- When Variation already has an Original, choose **Replace**, **Append** or **Cancel**. Append adds layers below the current ones, up to eight total, and leaves locked groups intact. You can also append a single result. Undo restores the previous batch.
- Drag a waveform in **Original** horizontally to move that layer. Right-click it and choose **Set layer offset…** to enter milliseconds. Negative values play earlier. Drag the name to send the layer to your DAW.
- Click a group’s padlock in **Create** or **Variation** to keep its mix through parameter changes, preset changes and the next **Generate** or **Roll again**. Unlock it to include it in the next change. The highest locked group number sets the minimum group count.
- In **Variation**, set the ranges and use the matrix to enable changes for each layer and parameter. **Playrate** changes pitch and duration together. **Pitch Shift** retains duration. Choose **Fixed** for a single value or 2–32 points for an envelope. Changes take effect immediately with the current random seed. A downward sweep marks updated layers. **Roll again** draws a new seed. **Save preset…** stores the controls. Drag vertically on numeric fields, type or scroll. Undo and redo are in the title bar after **View**.
- Click the group header and press **Space** for its mix, or use its play button. Click a layer and press **Space** to hear that layer alone. Double-click to audition directly. Use Ctrl-click to toggle groups or layers within a group, and Shift-click for a range. **Select all** includes the original. Shift-scroll moves horizontally.
- Drag a group header or selected layers to a DAW. Keep holding the mouse until the files are ready. Each layer is an aligned 32-bit float WAV. Choose separate tracks if the DAW asks how to import multiple files. For automatic track placement in REAPER, update the SoundExplorer Bridge in **Settings → Integrations**, restart REAPER and use **Send to DAW…**. Review the project, cursor position and tracks before confirming. Missing tracks are created during insertion. Multiple groups are placed in sequence.
- Right-click a group in either mode to send it to your DAW, export WAVs or save a compound Clip. These actions target the whole group you clicked, even if other groups or individual layers were selected.
- **Save compound Clip** creates a new Clip per selected group with a playable float WAV and its layer settings. To reopen a mix, right-click it in **Clips** and choose **Edit compound Clip…**. Keep the original recordings unchanged for layer editing. Saving and **Export WAV…** use complete groups even when auditioning just one layer. WAV export supports mixes and aligned stems.

## Metadata policy

- WAV Description is read from and written to the BWF `bext` chunk.
- UCS Category, SubCategory, CatID, and Library use ASWG iXML 1.1 and synchronized ID3/TXXX compatibility tags.
- WAV indexing also reads FoleyForge iXML fields from `UCS` and then `USER` when ASWG and ID3/TXXX omit a field. Opening an older library fills missing UCS fields and Keywords in the background. Keywords are available in the results, inspector, and full-text search. This updates only the search index and preserves the original audio files and cached analysis.
- MP3 uses ID3 and FLAC uses Vorbis comments.
- The SQLite database is an index. A source-file write is verified before the index is updated.

See [docs/architecture.md](docs/architecture.md) for boundaries and invariants.

## Bundled resources

The category table uses [Universal Category System 8.2.1](https://universalcategorysystem.com/). See the [Lucide notice](src/soundexplorer_ui/LICENSE-lucide.txt), [font notices](src/soundexplorer_ui/fonts/) and [third-party notices](THIRD_PARTY_NOTICES.md).
