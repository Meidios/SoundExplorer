"""Offline sound vocabulary, query operators and natural-language constraints."""

import re
from dataclasses import replace

VOCABULARY = {
    "盔甲": "armor",
    "铠甲": "armor",
    "护甲": "armor",
    "板甲": "plate armor",
    "身体": "body",
    "武器": "weapon",
    "中世纪": "medieval",
    "骑士": "knight",
    "剑": "sword",
    "刀": "blade",
    "盾牌": "shield",
    "弓箭": "bow",
    "弓": "bow",
    "箭": "arrow",
    "拔剑": "sword draw",
    "金属": "metal",
    "铁": "iron",
    "钢": "steel",
    "皮革": "leather",
    "布料": "cloth",
    "衣物": "clothing",
    "盔甲移动": "armor movement",
    "移动": "movement",
    "碰撞": "impact",
    "撞击": "impact",
    "打击": "hit",
    "敲击": "knock",
    "摩擦": "rub",
    "刮擦": "scrape",
    "破碎": "break",
    "玻璃": "glass",
    "木头": "wood",
    "木质": "wood",
    "塑料": "plastic",
    "石头": "stone",
    "碎石": "gravel",
    "沙地": "sand",
    "泥土": "dirt",
    "草地": "grass",
    "混凝土": "concrete",
    "雪地": "snow",
    "脚步声": "footstep",
    "脚步": "footstep",
    "走路": "walk",
    "行走": "walk",
    "奔跑": "run",
    "跑步": "run",
    "跳跃": "jump",
    "落地": "land",
    "呼吸": "breath",
    "人声": "voice",
    "尖叫": "scream",
    "人群": "crowd",
    "挥动": "swing",
    "挥砍": "slash",
    "掠过": "whoosh",
    "呼啸": "whoosh",
    "枪声": "gun",
    "射击": "shot",
    "枪械": "gun",
    "步枪": "rifle",
    "手枪": "pistol",
    "爆炸": "explosion",
    "关门": "door close",
    "开门": "door open",
    "门": "door",
    "窗户": "window",
    "钥匙": "key",
    "锁": "lock",
    "汽车": "car",
    "车辆": "vehicle",
    "引擎": "engine",
    "发动机": "engine",
    "机械": "mechanical",
    "机器": "machine",
    "火车": "train",
    "飞机": "plane",
    "城市": "city",
    "街道": "street",
    "室内": "interior",
    "室外": "exterior",
    "森林": "forest",
    "环境声": "ambience",
    "环境": "ambience",
    "氛围": "ambience",
    "风声": "wind",
    "风": "wind",
    "雨声": "rain",
    "下雨": "rain",
    "雨": "rain",
    "雷声": "thunder",
    "海浪": "wave",
    "河流": "river",
    "水声": "water",
    "水花": "splash",
    "水滴": "drip",
    "水": "water",
    "火焰": "fire",
    "燃烧": "burn",
    "鸟叫": "bird",
    "鸟": "bird",
    "虫鸣": "insect",
    "动物": "animal",
    "狗": "dog",
    "猫": "cat",
    "马": "horse",
    "龙": "dragon",
    "魔法": "magic",
    "科幻": "sci fi",
    "激光": "laser",
    "电子": "electronic",
    "界面": "ui",
    "按钮": "button",
    "点击": "click",
    "提示音": "notification",
    "警报": "alarm",
    "循环": "loop",
    "拟音": "foley",
    "轻微": "light",
    "沉重": "heavy",
    "缓慢": "slow",
    "快速": "fast",
    "近距离": "close",
    "远距离": "distant",
    "静止": "idle",
    "吱嘎": "creak",
}
_WORDS = re.compile("|".join(sorted(VOCABULARY, key=len, reverse=True)))
_ENGLISH = {value: key for key, value in VOCABULARY.items()}
_REVERSE = re.compile(r"\b(?:" + "|".join(sorted(_ENGLISH, key=len, reverse=True)) + r")\b", re.I)
DURATION = re.compile(
    r"(?P<op>不超过|最多|小于|短于|少于|大于|长于|超过|至少|不少于|under|below|over|above|at most|at least|[<>]=?)?"
    r"\s*(?P<number>\d+(?:\.\d+)?)\s*(?P<units>毫秒|秒|ms\b|seconds?\b|secs?\b|s\b)"
    r"(?P<suffix>以内|以下|以上|之内)?",
    re.I,
)


def translate(text: str, *, reverse: bool = False) -> str:
    if reverse:
        return _REVERSE.sub(lambda m: _ENGLISH[m[0].lower()], text)
    return _WORDS.sub(lambda m: " " + VOCABULARY[m[0]] + " ", text).strip()


SYNONYMS = (
    "whoosh, swoosh, swish, pass by, fly by, 掠过, 呼啸",
    "impact, hit, slam, smash, strike, 撞击, 打击, 碰撞",
    "footstep, footfall, step, feet, walk, 脚步, 行走",
    "debris, rubble, fragments, scatter, 碎石, 碎片",
    "mechanical, mechanism, servo, gear, motor, 机械",
    "electricity, electric, spark, arc, zap, 电流, 电弧",
)


def alternatives(term, filters):
    if not filters.synonyms:
        return (term,)
    words = {term.casefold(): term}
    for line in filters.lexicon:
        parts = [word.strip() for word in re.split(r"[,，]", line) if word.strip()]
        if term.casefold() in {word.casefold() for word in parts}:
            words.update((word.casefold(), word) for word in parts)
    return tuple(words.values())


FIELD_TOKEN = re.compile(
    r'(?<![^\s|,，])(-?)(cat|catid|subcat|library|tag|path|name|artist|fmt|channels|sr|dur|bits|rating|color|personal|hidden|used|heard|added|missing):'
    r'("[^"]+"|[^\s|,，"]+)(?=[\s|,，]|$)|"[^"]*"?', re.I
)


COLORS = {"红色": "Red", "橙色": "Orange", "黄色": "Yellow", "绿色": "Green", "蓝色": "Blue", "紫色": "Purple"}
PERSONAL_FIELDS = ("rating", "color", "personal")
_SHORTCUT = re.compile(
    r'(?<![^\s|,，])(-?)(#[^"\s|,，]+|#"[^"]+"|@[^\s|,，"]+|[0-5](?:星(?:以上|以下)?|\*[+-]?)|未评分)(?=[\s|,，]|$)'
    r'|"[^"]*"?'
)
_TERM = re.compile(r'-?"[^"]*"?|[|,，]|[^\s|,，"]+')


def _tokens(text):
    negate = False
    for token in _TERM.findall(text):
        if token == "NOT":
            negate = True
        elif token in ("|", ",", "，", "OR"):
            yield "|"
        elif token != "AND":
            yield "-" + token.removeprefix("-") if negate else token
            negate = False


def personal_tokens(text):
    """Yield offsets into the original query so individual filters can be removed losslessly."""
    for match in _SHORTCUT.finditer(text):
        if not (value := match[2]):
            continue
        if value.startswith("#"):
            key, value = "personal", value[1:].strip('"')
        elif value.startswith("@"):
            key, value = "color", value[1:]
            value = COLORS.get(value, value.title())
            if value not in COLORS.values():
                continue
        else:
            key = "rating"
            op = ">=" if value.endswith(("以上", "+")) else "<=" if value.endswith(("以下", "-")) else ""
            value = "0" if value == "未评分" else op + value[0]
        yield match.span(), bool(match[1]), key, value


def expand_personal(text):
    for (start, end), negative, key, value in reversed(list(personal_tokens(text))):
        prefix = "-" if negative else ""
        text = text[:start] + f'{prefix}{key}:"{value}"' + text[end:]
    return text


def extract_fields(text):
    fields = []

    def collect(match):
        negative, key, value = match.groups()
        if not key:
            return match[0]
        fields.append((bool(negative), key.lower(), value.strip('"')))
        return " "

    return FIELD_TOKEN.sub(collect, expand_personal(text)), fields


def interpret(text, filters, *, original=False):
    """Return the text and field values used by both SQL and the inspector preview."""
    changes: dict[str, object] = {}
    # Quoted commas belong to the phrase. Keep literal terms such as "dark magic"
    # out of natural-language attribute extraction (dark is also a brightness filter).
    literals = []

    def operator(match):
        token = match[0]
        if token in (",", "，"):
            return " | "
        if not filters.natural:
            return token
        literals.append(token)
        return "\0"

    text = re.sub(r'(?<![^\s|,，])(?:-|NOT\s+)(?:"[^"]*"?|[^\s|,，"]+)|"[^"]*"?|[,，]',
                  operator, text.replace("\0", " "))
    if filters.natural:

        def duration(m):
            seconds = float(m["number"]) / (1000 if m["units"].lower() in ("毫秒", "ms") else 1)
            op = (m["op"] or m["suffix"] or "").lower()
            if op in ("大于", "长于", "超过", "至少", "不少于", "over", "above", "at least", ">", ">=", "以上"):
                changes["min_seconds"] = seconds
            elif op:
                changes["max_seconds"] = seconds
            else:
                changes["min_seconds"] = seconds * 0.9
                changes["max_seconds"] = seconds * 1.1
            return " "

        text = DURATION.sub(duration, text)
        for pattern, key, value in (
            (r"单声道|\bmono\b", "channels", 1),
            (r"立体声|双声道|\bstereo\b", "channels", 2),
            (r"明亮|\bbright\b", "brightness", (50, 100)),
            (r"低沉|\bdark\b", "brightness", (0, 30)),
            (r"嘈杂|\bnoisy\b", "noisiness", (60, 100)),
            (r"安静|\bquiet\b", "rms", (-120, -35)),
            (r"响亮|\bloud\b", "rms", (-18, 6)),
            (r"谐波丰富|\btonal\b", "harmonicity", (60, 100)),
        ):
            text, count = re.subn(pattern, " ", text, flags=re.I)
            if count:
                changes[key] = value
        fmt = re.search(r"(?<![a-z])(?:wav|flac|mp3|aiff|ogg)(?![a-z])", text, re.I)
        if fmt:
            changes["fmt"] = fmt[0].upper()
            text = text[: fmt.start()] + " " + text[fmt.end() :]
        text = re.sub(
            r"帮我|我想要|给我|找一下|查找|搜索|找|一些|一个|一段|音效|声音|格式|的|，|、|\b(?:find|show me|sounds?|effects?|with|a|an|the)\b",
            " ",
            text,
            flags=re.I,
        )
        text = re.sub(r"或者|或|\bor\b", " | ", text, flags=re.I)
        text = re.sub(r"以及|和|\band\b", " ", text, flags=re.I)
        text = re.sub(r"不要|排除|不含|去掉|\b(?:without|except|not)\b", " -", text, flags=re.I)
    if literals:
        saved = iter(literals)
        text = re.sub("\0", lambda _: next(saved), text)
    if not original and (filters.translate or filters.natural):
        text = re.sub(r"-\s+", "-", translate(text))
    text = re.sub(r"\s+", " ", text.strip())
    if filters.any_term:
        text = " | ".join(token for token in _tokens(text) if token != "|")
    return text, replace(filters, **changes)


def resolved_terms(text, filters):
    raw, fields = extract_fields(text)
    translated, resolved = interpret(raw, filters)
    groups, excluded = term_groups(translated)
    if filters.translate or filters.natural:
        native, _ = interpret(raw, filters, original=True)
        if native != translated:
            local, omit = term_groups(native)
            groups.extend(group for group in local if group not in groups)
            excluded.extend(term for term in omit if term not in excluded)
    return groups, excluded, resolved, fields


def term_groups(text):
    groups = []
    group: list[tuple[str, bool]] = []
    excluded = []
    for token in _tokens(text):
        if token == "|":
            if group:
                groups.append(group)
                group = []
        elif token.startswith("-"):
            if value := token.removeprefix("-").strip('"'):
                excluded.append(value)
        elif token.strip('"'):
            group.append((token.strip('"'), token.startswith('"') and token.endswith('"')))
    if group:
        groups.append(group)
    return groups, excluded


def phrase_pattern(term: str) -> str:
    """Match adjacent words in clip names and personal tags like the file index."""
    words = re.findall(r"[^\W_]+", term)
    body = r"[\W_]+".join(words) if words else re.escape(term)
    return r"(?<![^\W_])" + body + r"(?![^\W_])"


def near_word(word: str, term: str) -> bool:
    """Substring or one insertion, deletion, substitution or adjacent swap."""
    if term in word:
        return True
    if len(term) < 4 or abs(len(word) - len(term)) > 1:
        return False
    if len(word) < len(term):
        word, term = term, word
    i = next((n for n in range(len(term)) if word[n] != term[n]), len(term))
    if len(word) != len(term):
        return word[i + 1 :] == term[i:]
    return word[i + 1 :] == term[i + 1 :] or (
        word[i : i + 2] == term[i : i + 2][::-1] and word[i + 2 :] == term[i + 2 :]
    )


def fuzzy_match(value, term):
    value = value.casefold()
    return term in value or any(near_word(word, term) for word in re.findall(r"[^\W_]+", value))
