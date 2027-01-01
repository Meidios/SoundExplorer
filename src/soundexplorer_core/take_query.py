"""Duration constraints apply to the same unpadded event. Count refers to the whole recording."""
import math
import operator
import re
from dataclasses import dataclass

from .events import Take

_TOKEN = re.compile(r'"[^"]*"?|(?<![^\s|,，])(takes?):([^\s|,，"]*)', re.I)
_DURATION = r"(\d+(?:\.\d+)?|\.\d+)(ms|s)?"
_COMPARE = {"": operator.eq, "=": operator.eq, "<": operator.lt, "<=": operator.le,
            ">": operator.gt, ">=": operator.ge}


@dataclass(frozen=True)
class Condition:
    op: str
    value: float

    def matches(self, value: float) -> bool:
        return _COMPARE[self.op](value, self.value)


@dataclass(frozen=True)
class TakeFilter:
    duration: tuple[Condition, ...]
    count: tuple[Condition, ...]

    def accepts(self, start: int, end: int, rate: int) -> bool:
        return all(rule.matches((end - start) / rate) for rule in self.duration)

    def matches(self, takes: list[Take], rate: int) -> bool:
        if not all(rule.matches(len(takes)) for rule in self.count):
            return False
        return not self.duration or any(self.accepts(t.start, t.end, rate) for t in takes)


def split_take_query(text: str) -> tuple[str, TakeFilter | None]:
    if "take" not in text.lower():
        return text, None
    durations: list[Condition] = []
    counts: list[Condition] = []

    def parse(match: re.Match) -> str:
        if not match[1]:
            return match[0]
        count = match[1].lower() == "takes"
        pattern = r"(\d+)()" if count else _DURATION
        token = match[2].lower()
        exact = re.fullmatch(r"([<>]=?|=)?" + pattern, token)
        span = re.fullmatch(pattern + "-" + pattern, token)
        hint = "Use takes:>=5 or takes:2-8." if count else "Use take:<0.5s or take:200ms-1s."

        def number(value: str, unit: str) -> float:
            result = float(value) / (1000 if unit == "ms" else 1)
            if not math.isfinite(result):
                raise ValueError(hint)
            return result

        target = counts if count else durations
        if exact:
            target.append(Condition(exact[1] or "", number(exact[2], exact[3])))
        elif span:
            low, high = number(span[1], span[2] or span[4]), number(span[3], span[4] or span[2])
            if low > high:
                raise ValueError(hint)
            target.extend((Condition(">=", low), Condition("<=", high)))
        else:
            raise ValueError(hint)
        return " "

    cleaned = _TOKEN.sub(parse, text)
    if not durations and not counts:
        return text, None
    return cleaned.strip(), TakeFilter(tuple(durations), tuple(counts))
