# SoundExplorer 搜索语法速查

List 和 Create 主搜索框右侧的书本图标可以打开速查表。Create 高级搜索的每一层也能用这些写法，留空的层沿用主搜索。

## 中文搜索

搜索框支持直接输入中文，也可以中英混搜。例如 `木头，wood dur:<2s` 匹配“木头”或“wood”，只保留短于 2 秒的文件。中文逗号和英文逗号都能分组。

| 想找什么 | 可以这样搜 |
| --- | --- |
| 文件名中含“木头” | 输入 `name:木头`。直接输入 `木头` 还会搜索描述、标签等文字 |
| 用中文找英文素材 | 在「高级搜索」勾选「中译英」，输入 `金属撞击`，同时匹配 `metal impact`。内置词表覆盖常用声音术语 |
| 用中文指定时长和声道 | 在「高级搜索」勾选「自然语言」，输入 `2 秒以内的立体声金属撞击` |
| 用中英文术语找素材 | 打开「中英术语」，输入 `空心木块敲击`，核对英文词并检索名称、描述和标签。输入 `Attack` 可匹配音头、启动时间及攻击音效，也可手选侧重点 |

字段名和运算符仍按原语法输入，例如 `name:`、`dur:`。

## 组合搜索

```text
ice hit, fire hit, explosion, magic impact -"dark magic"
```

这条查询匹配四组中的任意一组，再从全部结果里排除相邻的 `dark magic`。例如 `Ice_Short_Hit.wav` 和 `Fire Hit.wav` 会命中，`Dark_Magic_Impact.wav` 和 `Dark-Magic-Explosion.wav` 会被排除。同一文件命中多组时只进入一次候选池。

| 输入 | 匹配方式 |
| --- | --- |
| `ice hit` | 同时包含两个词，顺序不限，默认按词前缀搜索。也可写 `ice AND hit` |
| `"ice hit"` | 按顺序匹配相邻的完整词，英文双引号内的逗号保留在同一组 |
| `ice hit, fire hit` | 匹配任意一组。分隔符支持英文逗号、中文逗号、竖线和大写 `OR` |
| `-far` | 排除包含 far 的素材，也可写 `NOT far` |
| `-"dark magic"` | 排除整个短语。写成 `-dark -magic` 会分别排除两个词，范围更大 |
| `ice, fire -far fmt:WAV` | 两组都排除 far，并且都只取 WAV 文件 |

逗号只给关键词分组。减号排除、字段、Personal 和 Take 条件都作用于当前输入框里的全部组。若 Create 里某层另填了查询，需要在该层写上希望保留的筛选条件。

List 高级搜索的「任一词（OR）」会让空格也表示任选一个词。想保留组内全部词，请使用默认的「全部词（AND）」。自然语言模式下，给 `"dark magic"` 加引号可避免把 dark 当作亮度条件。

## Personal 个人标记

| 输入 | 匹配方式 |
| --- | --- |
| `#foley` 或 `personal:foley` | 个人标签含 foley |
| `#"metal hit"` | 标签值中包含空格 |
| `#foley -#far` | 包含 foley，排除 far |
| `@Red`、`@红色` 或 `color:Red` | 红色。可用 Red、Orange、Yellow、Green、Blue、Purple 或相应的中文颜色名加 @ |
| `@红色 @Blue` | 红色或蓝色 |
| `4*` 或 `4星` | 恰好 4 星 |
| `4*+`、`4星以上` 或 `rating:>=4` | 至少 4 星 |
| `4*-`、`4星以下` 或 `rating:<=4` | 最多 4 星，包含未评分 |
| `未评分`、`0*` 或 `rating:0` | 只看未评分 |
| `hidden:yes`、`hidden:no`、`hidden:all` | 依次为只看隐藏、只看可见、全部。默认只看可见 |
| `used:yes heard:no` | 用过但没试听过。两项都可以填 yes 或 no |

## UCS、来源和文件属性

| 输入 | 匹配方式 |
| --- | --- |
| `cat:WEAPONS subcat:ARMOR` | UCS 分类和子分类 |
| `catid:WEAPArmr` | 指定 CatID |
| `library:FOLEY` | 文件元数据中的音效库名称 |
| `name:impact tag:steel` | 文件名含 impact，内嵌关键词含 steel |
| `artist:"Jane Doe" -path:"old takes"` | 按作者筛选，排除路径中含 old takes 的文件 |
| `added:7d` | 最近 7 天内添加 |
| `missing:ucs`、`missing:description`、`missing:keywords` | 分别查找缺少 CatID、描述或关键词的文件 |
| `fmt:WAV channels:mono` | WAV 单声道。声道可填 mono、stereo 或数字 |
| `sr:>=96k bits:24` | 采样率至少 96 kHz，位深为 24 位 |
| `dur:<2s` | 整个文件短于 2 秒 |

## 单次音（Take）

| 输入 | 匹配方式 |
| --- | --- |
| `takes:>=5` | 一个文件里至少有 5 个 Take |
| `takes:2-8` | 每个文件有 2 到 8 个 Take，包含两端 |
| `take:200ms-1s` | 至少一个 Take 在 200 毫秒到 1 秒之间，不计前后留白 |
| `ice hit, fire hit takes:>=3 take:<0.5s` | 冰或火的打击音，文件内至少 3 个 Take，且其中至少一个短于 0.5 秒 |

数字比较支持 `<`、`<=`、`=`、`>=`、`>`。首次查询 Take 时可能需要读取素材，先写关键词可以减少需要分析的文件。
