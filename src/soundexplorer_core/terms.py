"""Small local audio vocabulary. Concept IDs survive many-to-one English mappings."""

import re
from dataclasses import dataclass

# Source matches are longest-first. Right hand sides are prompts, not interchangeable synonyms.
TERMS = {
    "wood block": "木鱼|木块|木梆|木梆子|woodblock",
    "wooden": "木质|木制|木头|木头的|木材|木|wood",
    "drum sticks": "鼓棒|鼓槌|响棒",
    "metallic": "金属质感|金属感|金属|铁质|metal",
    "plastic": "塑料|塑胶", "glass": "玻璃", "stone": "石头|石块|石材",
    "knocking": "敲击声|敲击|敲打|敲|敲门声|轻敲|knock",
    "impact": "碰撞声|撞击声|撞击|冲击声|碰撞|砸|重击",
    "snare drum": "军鼓|小军鼓|小鼓|snare",
    "kick drum": "底鼓|低音鼓|大鼓|地鼓|kick|bass drum",
    "hi-hat": "踩镲|踩嚓|hihat|hi hat", "open hi-hat": "开镲|开踩镲",
    "cymbal": "吊镲|镲片|镲|钹|铜钹|crash cymbal",
    "hand clap": "拍手声|拍手|鼓掌|clap", "finger snap": "响指|打响指",
    "tom drum": "通鼓|桶鼓|嗵鼓|tom", "drum": "鼓声|鼓",
    "percussion": "打击乐器|打击乐|打击|perc", "shaker": "沙锤|沙铃|沙筒",
    "conga": "康加鼓|康佳鼓|康嘎鼓", "djembe": "非洲鼓|金贝鼓",
    "sound effects": "特效声|特效音|fx|sfx", "tambourine": "铃鼓|手鼓", "cowbell": "牛铃", "chime": "风铃|钟声|铃声",
    "marimba": "马林巴|马林巴琴", "xylophone": "木琴", "kalimba": "卡林巴|拇指琴",
    "flute": "长笛|笛子|笛声|笛音|竹笛|笛", "guitar": "吉他|吉它",
    "electric guitar": "电吉他", "piano": "钢琴|琴声", "violin": "小提琴",
    "strings": "弦乐|弦乐器", "bass guitar": "贝司|贝斯|电贝司", "synthesizer": "合成器|synth",
    "synth pad": "铺底音色|合成器铺底|音垫|pad", "pizzicato": "拨弦",
    "vocal": "人声|歌声|演唱|唱歌|人唱歌|vox", "speech": "说话|对白|讲话",
    "footsteps": "脚步声|脚步|走路声", "door": "开门声|关门声|门声|门",
    "birds chirping": "鸟鸣声|鸟叫声|鸟叫|鸟鸣|鸟声|鸟类|鸟|birdsong|birds|bird",
    "rain": "雨声|下雨|雨", "thunder": "雷声|打雷", "wind": "风声|刮风",
    "water": "流水|水声|水滴", "ocean waves": "海浪声|海浪", "forest": "森林|树林",
    "crowd": "人群|人群声", "ambient sound": "环境音效|环境声|环境音|氛围声|ambience",
    "siren": "警笛|警报声", "engine": "发动机|引擎", "car": "汽车|车声",
    "sword": "挥剑|刀剑|剑|刀", "explosion": "爆炸声|爆炸",
    "gunshot": "枪声|开枪|枪响", "whoosh": "呼啸声|掠过|嗖声|转场",
    "hollow": "空腔感|空心|空洞|中空|空腔", "warm": "温暖|暖",
    "bright": "明亮|偏亮|清亮|亮", "dark": "偏暗|暗淡|暗|闷|发闷",
    "thin": "单薄|偏薄|薄", "thick": "厚重|厚实|厚", "crisp": "清脆|利落|干脆",
    "dull": "沉闷|钝", "high pitched": "音调高|高音|尖锐|尖",
    "low pitched": "音调低|低沉|低音", "deep": "深沉|浑厚", "punchy": "有冲击力|有力度|结实",
    "short": "短促|很短|偏短|短一点|短", "long": "长一些|很长|长",
    "soft": "柔软|柔和|轻柔|轻", "hard": "坚硬|硬", "dry": "干声|干燥|偏干|干",
    "sustain": "延音|持续音", "short decay": "尾音短|短尾音|衰减快|收得快",
    "long decay": "尾音长|长尾音|衰减慢", "reverb": "混响|湿声|空间感",
    "echo": "回声|延迟声|带延迟|回音", "distorted": "失真|破音",
    "single hit": "单击|单次音|单发|one shot", "loop": "循环|节奏型|节拍",
    "white noise": "白噪声|白噪音", "noise": "噪声|噪音",
    "fast attack": "起音快|音头快|起音时间短|启动很快|起音很快|快速起音|音头明显|音头清晰|音头突出|音头很硬|起音利落",
    "slow attack": "起音慢|音头慢|起音柔和|音头弱|慢起音|渐起",
    "compressor": "压缩器|压限器", "limiter": "限制器", "envelope": "包络|adsr",
    "game": "游戏|游戏中", "combat": "战斗|格斗", "weapon": "武器",
}
ATTACK = {
    "onset": ("sharp attack transient", "音头|起音|起始瞬态|瞬态|transient|onset|drum attack|attack transient"),
    "time": ("attack time", "启动时间|起动时间|起音时间|起始时间|攻击时间|启动时长|attack time"),
    "combat": ("attack sound effect", "攻击音效|攻击声|进攻|攻击|出招|attack sound|attack sfx"),
}
NAMES = {**TERMS, **{p: aliases for p, aliases in ATTACK.values()}}
LOOKUP = {word: prompt for prompt, values in NAMES.items() for word in (prompt, *values.split("|"))}
WORDS = sorted(LOOKUP, key=len, reverse=True)
PATTERN = re.compile("|".join(
    r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])" if w.isascii() else re.escape(w) for w in WORDS
) + r"|[a-z0-9]+(?:[.-][a-z0-9]+)*|[\u3400-\u9fff]")
SKIP = re.compile(r"我想要|我想找|帮我找|我需要|找一个|找一些|有没有|比较|一点|一些|类似|听起来|声音|音色|音效|一个|一段|的|很|有|要|带|和|感|像|声|请|找|里")
BARE = re.compile(r"(?<![a-z0-9])attack(?![a-z0-9])")


@dataclass(frozen=True)
class Prompt:
    positive: str
    negative: str
    sense: str
    unknown: str
    concepts: tuple[str, ...]


def interpret(text, sense="auto"):
    text = text.lower().strip().replace("_", " ")
    if sense == "auto":
        sense = ""
        if BARE.search(text):
            if re.search(r"压缩|限制器|包络|启动|起动|时间|毫秒|compress|limiter|adsr|envelope|\btime\b|\d\s*ms", text):
                sense = "time"
            elif re.search(r"战斗|游戏|攻击|武器|挥剑|招式|game|combat|sword|weapon|attack (?:sound|sfx)", text):
                sense = "combat"
            elif re.search(r"起音|音头|瞬态|鼓|乐器|敲|吉他|钢琴|snare|drum|kick|transient|onset|fast|slow|guitar|piano", text):
                sense = "onset"
            else:
                sense = "broad"
    if sense in ATTACK:
        text = re.sub(r"(?<![a-z0-9])attack(?: time| sound effect| sound| sfx| transient)?(?![a-z0-9])",
                      " " + ATTACK[sense][0] + " ", text)
    positive: list[str] = []
    negative: list[str] = []
    unknown: list[str] = []
    for part in re.split(r"[,，、。;；]+", text):
        sides = re.split(r"排除|不要|别太|去掉|不含|不带|避免|没有|不要有|\bwithout\b|\bexclude\b", part)
        for i, side in enumerate(sides):
            target = negative if i else positive
            for match in PATTERN.finditer(side):
                token = match.group()
                prompt = LOOKUP.get(token, token)
                if prompt.isascii():
                    if prompt not in target:
                        target.append(prompt)
                else:
                    unknown.append(token)
    for key, (word, _) in ATTACK.items():
        if word in positive:
            sense = key
    return Prompt(" ".join(positive), " ".join(negative), sense, SKIP.sub("", "".join(unknown)), tuple(positive))


def lexical(prompt, name, tags=""):
    """Score matching concepts, keeping parameter labels separate from combat effects."""
    def score(field):
        field = re.sub(r"[_\W]+", " ", field.lower())
        hits = 0
        for key in prompt.concepts:
            if key in ("a", "of", "the", "sound", "an", "and", "with"):
                continue
            words = [key, *NAMES.get(key, "").split("|")]
            if any(w and ((" " + w + " " in " " + field + " ") if w.isascii() else w in field) for w in words):
                hits += 1
        return hits
    value = score(name) * 2 + score(tags)
    if prompt.sense == "broad" or prompt.sense in ATTACK:
        # An isolated label can mean any sense. Context changes weight, never eligibility.
        tokens = re.sub(r"[_\W]+", " ", (name + " " + tags).lower())
        if BARE.search(tokens) or any(t in tokens for t in ("起音", "音头", "启动时间", "起动时间", "攻击", "瞬态", "transient", "onset")):
            value += 1
    if prompt.unknown and prompt.unknown in name + " " + tags:
        value += 1
    return value
