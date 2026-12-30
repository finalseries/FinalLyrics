"""XML names and time expressions shared by the TTML reader and writer."""

from xml.etree.ElementTree import Element

from ..models import parse_ttml_time

TTML = "http://www.w3.org/ns/ttml"
TTM = "http://www.w3.org/ns/ttml#metadata"
TTS = "http://www.w3.org/ns/ttml#styling"  # Declared only by files with ruby.
ITUNES = "http://music.apple.com/lyric-ttml-internal"
AMLL = "http://www.example.com/ns/amll"
NAMESPACES = {"": TTML, "ttm": TTM, "itunes": ITUNES, "amll": AMLL}


def local(name: str) -> str:
    return name.rsplit("}", 1)[-1]


def attr(element: Element, name: str) -> str | None:
    if name in element.attrib:
        return element.attrib[name]
    return next((v for k, v in element.items() if local(k) == name), None)


def interval(
    element: Element, default_begin: int | None = None, default_end: int | None = None
) -> tuple[int, int]:
    begin, end, dur = (attr(element, key) for key in ("begin", "end", "dur"))
    if any(value and value.strip().startswith("-") for value in (begin, end, dur)):
        raise ValueError("negative timestamp")
    start = parse_ttml_time(begin) if begin is not None else default_begin
    if start is None:
        raise ValueError("missing begin")
    if end is not None:
        return start, parse_ttml_time(end)
    if dur is not None:
        return start, start + parse_ttml_time(dur)
    if default_end is None:
        raise ValueError("missing end or dur")
    return start, default_end
