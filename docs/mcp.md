# SoundExplorer MCP 与 REAPER

## 接入

1. 打开 SoundExplorer，在 **Settings > Integrations** 确认 **Enable agent connections** 已开启（默认开启）。逐个勾选允许访问的资料库。初次启用时没有默认授权的库。
2. 在同一页的 **MCP clients** 找到 Codex 或 DeepSeek Harness，首次接入点 **Install**。两个客户端分别注册。注册立即写入客户端配置，取消设置不会撤销注册。资料库和功能权限需单独保存。
3. **Control selections and tabs** 允许展示候选、选中素材和波形片段、打开 Collection。**Create and add to collections** 允许新建集合和加入素材，默认关闭。**Control local playback** 控制本地试听。需要访问工程时再勾选 **Connect to REAPER**。点 **Save** 并重启刚配置的客户端。交互操作需保持 SoundExplorer 运行。
4. 在新会话中让 Agent 调用 `get_library_permissions` 检查已保存的授权，再用 `list_libraries` 查看可检索资料库和共享集合，用 `search_sounds` 搜索一条已知素材。桌面端与客户端启动的 MCP 服务都需要更新到支持这些工具的版本。
5. 如果需要 REAPER，在 **Integrations > REAPER** 核对 **Resource folder**，点 **Install bridge & auto-start**。保存设置，启动或重启 REAPER 一次。回到设置页点 **Test bridge connection** 核对工程名和轨道数。以后打开 REAPER 会自动启动 Bridge。

## 不打开主界面检索

「设置 → 集成」中的「允许智能体连接」和「关闭主程序后仍允许后台检索」默认开启。首次使用时，勾选允许访问的音效库并保存。升级后请重连 MCP 客户端。旧版未授权任何库且各项权限均为出厂默认值时，升级会开启这两个开关。已有设置的开关保留原值，缺少的开关采用新默认值。在新版手动关闭并保存后，重启仍保持关闭。

- 新会话优先连接已有的桌面端。找不到桌面端时，第一次支持的请求才启动独立的无窗口工作进程。每个客户端连接独立。通信走本地管道，无外部检索 API。
- 通过 `get_library_permissions` 查看当前 `backend`。后台返回 `background`，可用 `list_libraries`、`search_sounds`、`inspect_sounds`、`find_similar`、`register_reference_wav`、`find_similar_reference` 和 `search_loop_slices`。`get_context` 返回空选区。库和原文件只读。试听、回显、选材、用文件对话框选择参考 WAV、音频导出、改集合与 REAPER 操作需打开桌面端、重连并另行授权。
- 工作进程在每次请求结束后计时。空闲 90 秒释放检索会话，客户端断开也会清理。客户端持有的 MCP 标准输入输出连接可保持待命，下次请求自动启动新会话。断线、闲置退出或权限变更后，重新取得授权列表并重新检索，丢弃旧编号。

## 用用户提供的 WAV 离线匹配

「设置 → 集成 → 允许 AI 离线匹配参考 WAV 和 Loop 切片」默认开启。关闭后参考音匹配、相似检索及切片检索工具不可用，普通文字检索继续遵从原权限。调用前检查 `get_library_permissions` 的 `offline_matching`、授权库和后端。后台不播放、不导出音频。

1. 本地客户端读取用户明确提供的 WAV 字节，使用工具适配器编码为 Base64，调用 `register_reference_wav(wav_base64, start_frame?, end_frame?)`。MCP 不接受文件路径。输入上限 8 MiB，所选区间不超过 30 秒和 800 万个样本（含声道）。只保留当前连接最新的参考特征。上传新参考、权限变化、重连后请重新获取编号。
2. 在同一条连接里，用 `find_similar_reference(reference_id, libraries?, query?, limit?)` 匹配已完成常规分析的整文件。用 `search_loop_slices(reference_id?, libraries?, query?, limit?, offset?)` 查已完成二次分析且文件和参数仍有效的片段。省略参考编号时按名称与切片标签查找，如 `short bright` 或 `短音 明亮`。距离越小越相似。没有命中时检查分析进度、当前切片参数和库授权。
3. 片段保留 `asset_id`、`segment_id`、`sample_rate`、`start_frame`、`end_frame`，区间左闭右开。不要把同名文件、片段和已确认的 Clip 混用。有桌面端和工作区权限时可用 `select_segment` 定位。音频交接仍需要单独授权和人工确认。
4. 本地 AI 能读取用户所附文件但不便传递大段 Base64 时，也可在安装目录运行 `SoundExplorer.MCP.exe --match-wav "参考.wav" --limit 5`，可选 `--mode files`、`--mode slices`、`--library "Default DB"`、`--start-frame` 和 `--end-frame`。此命令使用后台授权，向本地工作进程传入字节。输出 JSON 供本次挑选，连接关闭后无可复用的会话编号。需要后续操作请使用持续 MCP 连接。
5. 所有匹配使用本机声学特征，不向外部服务发送音频。聊天软件如何处理附件取决于客户端。只在客户端已能访问所选 WAV 时使用这条流程。

## 本地采样检索与原音交接

客户端独立索引仍限于用户在该客户端登记的目录。管理器连接丢失或某库撤权后，放弃该连接的所有句柄，不得把该库目录自动加入独立索引。短预览只供试听。

1. 用 `get_library_permissions` 核对授权库和 `permissions.workspace`。用 `get_context` 读取当前素材或选区。在同一条 stdio 连接内调用所有工具。句柄随连接失效，文件名不能作主键。
2. `search_sounds` 的 `match_mode` 默认 `auto`，遇到中文时使用桌面自然语言解析。可以指定 `natural`、`prefix` 或 `exact`（原来的全文搜索）。示例为 `{"query":"2秒以内的立体声金属撞击"}`。显式时长和声道限制仍生效。
3. 外部参考用 `register_reference_audio`，由用户在本机对话框中选择 WAV。可给源帧 `{"start_frame":22081,"end_frame":48013}`，省略则默认从开头到文件末尾。限制为 30 秒和 800 万个采样值。只保留本连接最后一个参考特征向量。客户端不能传路径。用 `find_similar_reference` 传 `reference_id` 与常规检索条件，检索已分析的整文件。参考不会入库。库内整文件用 `find_similar`，库内片段用 `find_similar_segments`。
4. `asset_id` 表示来源文件，`segment_id` 表示搜索命中的片段，`clip_id` 表示可编辑的精确选区。用 `show_results` 回显排序和理由。同文件多段在同一行标出，`select_results` 只选去重的整文件。需要单段时用 `select_segment`，再用 `get_context` 回读 Clip。较早的结果页可能已过期。
5. 等用户挑好素材，调用 `get_candidate_selection` 取 `selection_id` 和按表格顺序排列的 `items`（1 至 8 个来源）。单选且波形已加载时保留选区。多选默认整文件。表格顺序与点击顺序可能不同，选中状态本身不代表导出许可。
6. 导出需要在设置中另开 `Allow confirmed source WAV exports to Transfer`，对应 `permissions.handoff`，默认关闭。调用 `prepare_audio_transfer` 传 `{"selection_id":"selection_…","asset_ids":["asset_2","asset_1"]}`，或改传有序的 `clip_ids`。两种列表只能给一种，缺省使用表格顺序。所有来源必须与当前选择一致。同一文件可先通过 `create_clips` 生成多段。选区以源帧 `[start_frame,end_frame)` 表示，包含起点且不包含终点。每层至多 30 秒，整批解码数据至多 128 MiB。
7. 用 `commit_audio_transfer` 传 `{"transfer_id":"transfer_…"}`。每次均需用户在桌面核对实际来源、层序、帧范围和目标目录后确认。只接受 PCM U8/16/24/32 和 FLOAT/DOUBLE，保持采样率、通道顺序和样本值。逐层校验后整批发布。文件的容器头、标签和辅助元数据不作保留保证。
8. 仅在 `status=success` 后，按 `files` 顺序，在双方约定的本地 Transfer 根目录下读取 `directory/file_name`，校验文件 `sha256`、`sample_rate`、`channels` 和 `frames`。来源路径不进入回执。相对锚点为 `anchor_frame - start_frame`。客户端须校验路径始终位于约定根目录内。传输副本在撤权后仍然存在。
9. 选材快照有效期为 120 秒。新快照会替换旧快照，新预案会替换旧预案。撤权、换库、改选区、修改来源或 Clip 时放弃原预案。取消和重复提交均不能自动重试。连接中断且结果未知时，先核对 Transfer 中的原预案目录。

## REAPER 自启

- **选对目录**。已保存的资源目录优先。首次打开设置时，SoundExplorer 会尝试识别正在运行的便携版，否则显示 `%APPDATA%\REAPER`。可从 REAPER 的 **Options > Show REAPER resource path in explorer/finder** 确认。用 **Browse…** 选择含 `reaper.ini` 的目录，不要选它下面的 `Scripts`。
- **安装与更新**。安装按钮立即更新该目录的 `Scripts\__startup.lua`，取消设置不会撤销。首次修改已有非空脚本前，会在旁边保留一份 `__startup.lua.soundexplorer-*.bak`。启动段让 REAPER 注册并运行软件自带的 `integrations\reaper\SoundExplorer_Bridge.lua`。原位置升级后重启 REAPER 即可。移动 SoundExplorer 后，再点一次安装来更新路径。
- **权限与连接**。自启与 **Connect to REAPER** 互相独立。启用 MCP 和 REAPER 权限并保存后才能从 SoundExplorer 测试或访问工程。请只在一个 REAPER 实例中运行连接同一数据目录的 Bridge。如果已有手写的启动命令，请先检查其是否重复。
- **关闭自启**。点 **Disable auto-start** 只移除 SoundExplorer 管理的启动段。重启 REAPER 后生效，当前会话也可在 Actions 中停止 Bridge。卸载或更换资源目录前，可先在原目录关闭自启。
- **手动运行**。需要临时使用时，可点 **Open bridge folder**，在 REAPER 的 **Actions > Show action list > New action > Load ReaScript** 中选择 `SoundExplorer_Bridge.lua` 并运行。已配置自启时无需此步骤。

## 客户端配置

| 客户端 | 默认文件 | 注册位置 |
| --- | --- | --- |
| Codex | `%USERPROFILE%\.codex\config.toml` | `mcp_servers.soundexplorer` |
| DeepSeek Harness 桌面版 | `%USERPROFILE%\.dsh\profiles\desktop\cordis.patch.yml` | `mcp-manager` 的 `config.servers.soundexplorer` |

客户端使用自定义目录时，启动 SoundExplorer 前设置相同的 `CODEX_HOME` 或 `DSH_HOME`。**Config** 显示实际配置文件，**Server** 显示已注册的 MCP 程序或开发脚本。悬停可查看完整路径。标题显示当前 SoundExplorer 版本，每行的版本来自已注册的磁盘文件。早期程序缺少版本信息时显示 **Version unknown**。点 **Refresh** 可重新检查。

| 当前状态 | 操作 |
| --- | --- |
| 尚未注册 | **Install** 将随软件提供的 MCP 注册到对应客户端。 |
| 注册的服务版本较旧，或仍指向另一个有效目录 | **Update** 将启动路径切换到当前 SoundExplorer 随附的 MCP。 |
| 注册路径失效 | **Repair** 将失效的启动路径改为当前路径。 |
| **Installed** | 已指向本机当前副本。原目录覆盖升级会一同替换 MCP，重启对应客户端即可加载新版。 |

安装、更新或修复成功后，按行内提示重启相应客户端。客户端正在运行的进程可能仍使用旧版。若同名服务指向其他程序、服务已禁用、配置损坏或 Harness 的全局配置覆盖桌面设置，请按提示检查客户端配置。注册版本更高时先升级 SoundExplorer。当前目录的 MCP 文件缺失或版本不匹配时，请重新安装 SoundExplorer。

其他客户端可点 **Copy MCP configuration**，将 `soundexplorer` 条目合并到客户端的 `mcpServers` 配置。对于使用独立字段的客户端，选择 stdio，分别填写剪贴板中的 command、args 和可选 env。无需 HTTP 地址。

安装版运行同目录下的 `SoundExplorer.MCP.exe`。开发版先在仓库执行 `uv sync --locked --dev`，然后用 `.venv\Scripts\python.exe soundexplorer.py` 启动界面。安装和复制配置都会指向该解释器和 `mcp_stdio.py` 的绝对路径。

使用测试目录时，主程序、MCP 进程与 REAPER 要使用相同的 `SOUNDEXPLORER_DATA_HOME`。安装和复制配置会带上主程序的覆盖值。日常安装无需设置。切勿让测试实例连接生产工程。

## 批量选材与 Collection

> 查一下哪些资料库已授权。在授权库里搜索 metal impact，挑 8 条不同素材，在 SoundExplorer 里选中。新建“金属撞击”集合，把选中的素材加入并打开集合。

1. `get_library_permissions` 返回每个资料库的名称与 `authorized` 状态，以及 `permissions` 中的工作区、集合写入、试听、音频分享、REAPER 和导出开关。客户端可以看到未勾选库的名称。素材搜索、选择和加入集合只允许访问已授权库。权限在 **Settings > Integrations** 修改并保存。
2. 调用 `search_sounds` 后，向 `select_results` 传 `{"search_id":"search_..."}` 选中当前返回页，或传 `{"asset_ids":["asset_1","asset_3"]}` 选中指定素材，可跨页。当前表格里能找到全部素材时直接选中，否则在新候选页选中。重复文件合并，这次选中会跳过自动播放。用 `get_context` 回读 `selected_count`，单选看 `asset`，多选看按表格顺序返回的 `selected_assets`，最多回读前 100 条。含未授权素材的选择会隐藏整批。
3. `create_collection` 接收 `{"name":"金属撞击"}`。去除首尾空白后按名称精确匹配，同名时返回原 `collection_id` 和 `created: false`。已有集合也可从 `list_libraries` 的 `collections` 取得 `id`。
4. 调用 `add_to_collection`，例如 `{"collection_id":7,"use_selection":true}`。素材来源在 `use_selection: true`、`search_id` 和 `asset_ids` 中任选一种，每次 1 至 100 条。当前选中行在写入前改变时请求会失败。整批按源文件去重并校验，写入整文件引用。回执中的 `added` 和 `already_present` 分别是新增数和原有数。
5. `open_collection` 和 `add_to_collection` 都可用 `collection_id` 或精确的 `name` 指定目标，二选一。`open_collection` 新开一个清空搜索条件的集合标签页，加载完成后返回授权范围内的可见文件数 `files`。侧栏显示整个集合的总数。继续在集合内检索可用 `search_sounds` 的 `collection_id`。

## 选取片段并送入 REAPER

可以直接给 Agent 这条指令。

> 从已授权的库检索 metal impact，挑 5 条不同文件。用 transient 在每条里找第一次撞击，保留 20 ms 前导，以 onset 同步。打开候选页并框选第一条。读取 REAPER 工程，将 5 条对齐到编辑光标并分别放到我选中的 5 条轨道。先展示方案，等我确认后执行。

1. 用 `search_sounds` 传入 `{"query":"metal impact | metal slam","exclude":["music"],"limit":20}`。空格表示组合条件，竖线表示或，双引号表示短语。用 `libraries`、`collection_id`、`favorites_only`、`cat_id`、`category`、`channels` 指定范围。按相同条件和递增的 `offset` 继续读，默认每页 20，最多 100。扫描中索引可能变化，每页都是一次新查询。
2. 用 `inspect_sounds` 批量读取已索引字段或用 `find_similar` 按参考素材检索。素材有至少五项有效的加权特征时可排序，分数越低越接近。MCP 用按文件名升序取前 2048 条已分析匹配的特征估计中位数和四分位距，只读索引，顺序可能与使用全库统计的界面不同。分析未就绪时不要推断缺失的数值。
3. 对候选调用 `analyze_regions`。整文件时长筛选使用秒，事件时长筛选使用毫秒。长文件里的短事件应在这一步筛。静音分段用 `silence`，识别新攻击用 `transient`，连续稳定窗口用 `continuous`，循环候选用 `loop_candidate`。后两者返回按稳定度排序的窗口，循环候选增加首尾包络差惩罚，仍需试听接缝。单次最多 400 万个约 2 ms 的分析块，超长录音可按 `start_frame` 和 `end_frame` 分段。检测按跨声道最大绝对值，onset 为首块中首次过门限的帧，RMS 为各通道能量平均，频谱重心取峰值附近。整文件索引的 RMS 和 Peak 仍为先折叠到单声道后的指标。
4. 把上一步返回的真实 ID 代入 `create_clips`。一个请求最多 100 段。下例中的 ID 均为占位值。

```json
{
  "clips": [
    {
      "asset_id": "asset_...",
      "region_id": "region_...",
      "snap_to": "onset",
      "pre_roll_ms": 20,
      "post_roll_ms": 150
    }
  ]
}
```

没有 Region 时可指定 `start_frame`、`end_frame` 或 `start_sec`、`end_sec`。省略两端会选整条音频。源帧从零开始，终点不包含在内。留白会裁到文件边界。显式 `anchor_frame` 必须落在选区内。修改用 `update_clip`，提供 `clip_id` 和当前 `revision`，已在波形显示的片段仅在用户没有换选时同步更新。

5. 用 `show_results` 展示一页 `search_id`、有序 `asset_ids` 或 `clip_ids`，三者任选一种。对应的 `reasons` 可填选材理由。候选按文件合并，可在文件名提示中查看排序、理由和文件级试听或传送状态。波形顶部的彩条表示建议片段，点选后可手动调整。输入新查询时临时页转为普通搜索页。
6. 用 `select_clip` 框选。用 `audition` 指定一个 Clip 或素材，action 支持 play、loop、stop。手工调整后，读取 `get_context` 返回的实际 selection 和素材 ID，再用 `create_clips` 固定这次选择。手工调整不覆盖已创建的 Clip。
7. 用 `get_reaper_context` 取得工程、轨道、Marker、选中 Item、编辑光标和时间选区。调用 `prepare_reaper_transfer` 预检。例如两层相差 80 ms 的自定义编排如下。

```json
{
  "project_id": "{...}",
  "mode": "custom",
  "source_mode": "reference",
  "base_position": "edit_cursor",
  "items": [
    {"clip_id": "clip_...", "track_id": "{...}", "offset_ms": 0},
    {"clip_id": "clip_...", "track_id": "{...}", "offset_ms": 80}
  ]
}
```

8. 获准后仅提交 `commit_reaper_transfer` 的 `plan_id`。桌面端会显示批次确认。引用模式可在确认框中授权当前连接后续写入。render 需要开启 **Allow approved WAV exports**，每批仍需确认。计划五分钟过期，工程切换、版本变化、源文件变化或 Clip 修订后重新准备。

| 模式 | 定位规则 |
| --- | --- |
| single | 单条插入。未显式指定轨道时只允许一条选中轨道 |
| sequence | 同轨排列。interval_sec 控制同步点间距，省略时首尾衔接 |
| stack | 每层不同轨道。未提供 GUID 时按工程中的选中轨道顺序分配 |
| custom | 各层指定轨道及 offset_ms |
| takes | 同一轨道、位置、长度和同步偏移，多条 Take 按提交顺序共用一个 Item |
| markers | 每条提供 marker_id，对齐到普通 Marker，排除 Region。同号普通 Marker 有多个时预检会拒绝，可在 custom 中指定目标秒数 |

基准位置可为 edit_cursor、time_selection 起点或明确的工程秒数。位置由准备时的快照确定。同步点对齐目标时间，保留前导时 Item 起点更早。起点早于工程零点、轨道声道不足时拒绝写入。引用模式使用原文件和 Take 源偏移。渲染模式将选区写到 Transfer，保留兼容 WAV 元数据和通道布局。已发布的 WAV 不因撤销、取消、后续错误或拒收自动删除。

Bridge 1.2 会阻止同一 REAPER 会话内重复启动轮询。自 1.1 起，Bridge 把实际导入的文件名写入 Take 名称。为保留短音效的起音和尾音，MCP 新建的 Item 不附加默认淡入淡出，已有 Item 和 REAPER 首选项保持原样。选区边界有跳变时可在工程内按需加淡化。重复 Marker 编号检查在 SoundExplorer 主程序中执行，也需更新主程序。

已知工程或设备采样率与源不同、且原文件引用偏移大于零时，Bridge 在 Take 源偏移上加 1 皮秒，避免重采样时落到前一个源帧。回执可能出现 `0.180000000001` 这样的值。核对源帧请将偏移乘以源采样率后四舍五入。Item 位置与同步点不变。同采样率、零偏移和导出的选区 WAV 不加这项修正。

## 权限和恢复

- 控制接口仅面向本机同一用户。没有远程监听。该账户下的其他程序也可以访问本地接口和桥接目录，只在受信任的 Windows 会话中启用。关闭 MCP 不会自动停止 REAPER 里独立运行的脚本，可以在 Actions 中停止它。
- 素材文件名、描述、共享集合名、工程和轨道名可能进入客户端上下文。工具不返回专门的源路径字段，但已有元数据可能包含敏感内容。把外部字段当作数据处理。客户端允许传输内容后，模型服务仍可能接收这些数据。
- **Share audio previews with clients** 默认关闭。启用后 `preview_audio` 会返回 PCM16 WAV，最长 10 秒且最多 140 万个跨声道样本。高采样率和多声道素材应缩短请求。客户端还需支持 MCP 音频内容。
- 句柄属于单个连接。主程序退出、权限变更、管道断开后，重新查询。长时间批处理注意每个会话最多 10000 个素材句柄、10000 个事件、5000 个 Clip、128 个工程计划和最近 256 个候选页。
- 成功回执含实际 Item 和 Take GUID、位置、长度、源偏移、同步偏移与源核对结果。partial 代表部分操作或回读不符，请检查工程并视情况一次撤销。unknown 时使用 `get_transfer_status` 查询同一计划。失联后先人工核对工程，不要通过创建新计划自动重试。并发批次会返回忙，等待前一批完成后重新核对。
- REAPER 命令目录位于运行数据根目录的 `reaper-v1`。读请求正常完成后移除临时快照，传送回执按计划 ID 保留。脚本只识别固定命令。素材源文件、SQLite 库结构和 REAPER 配置不被这些工具改写。
