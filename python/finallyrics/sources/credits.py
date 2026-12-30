"""Find production credits ("作词：…", "混音：…") that lyric sites mix into the lyrics.

Singer cues such as "男：", "合：" or "Jay：" look the same, so a line only counts as a
credit when its label names a production role and it touches the start or end of the song
or stands in a run of at least three.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from finallyrics.models import CanonicalLine, normalize_key

_LABEL = re.compile(r"^([^:：]{1,40})[:：]")
_ROLE = re.compile(
    r"^(?:rap)?[词詞曲]$|[作填改][词詞曲]|[词詞]曲|[编編]曲|改[编編]|制作|製作|[监監][制製]|混音|混[缩縮]|[缩縮]混"
    r"|[录錄]音|母[带帶]|和[声聲音]|合[声聲音]$|配唱|[贴貼]唱|原唱|伴唱|出品|[发發]行|[统統][筹籌]|企[划劃]|策[划劃]"
    r"|[营營][销銷]|宣[发發传傳推]|推[广廣]|版[权權]|音[频頻]|吉他|[贝貝]斯|鼓手?$|[键鍵][盘盤]|[钢鋼钟鐘提口]琴|弦[乐樂]"
    r"|[铜銅]管|打[击擊][乐樂]|[萨薩]克斯|[小长長][号號]$|[双雙]簧管|法[国國][号號]|木笛|笛子|指[挥揮]|指[导導]|[乐樂][团團]$"
    r"|[总總][监監]|[设設][计計]|插[画畫]|[画畫][师師]|美工|封面|[视視][觉覺频頻]|海[报報]|文案|[协協]力|助理|工程"
    r"|工作室|公司|制[谱譜]|[鸣鳴][谢謝]|[业業][务務]|伴奏|[后後]期|成音|人[声聲](?:[编編]|$)|取材自|[声聲]音[编編]|^lời$"
    r"|^(?:op|sp|op/sp|isrc|pgm|program(?:m?ing)?|keyboards?|bass|drums?|guitars?|strings?|arrang\w*|arrag\w*"
    r"|h[ao]rmony|producer|composer|lyricist|(?:lyrics?|music|words|written|composed|arranged|produced|mixed|mastered)by"
    r"|(?:recording|mixing|mastering)(?:engineer|studio)?)$",
    re.IGNORECASE,
)
# Only believed inside a run that already holds an unmistakable credit.
_WEAK = re.compile(r"^(?:演唱|主唱|合唱|歌手|[女男][声聲]|前奏.*|歌名|[^:：]*特[别別]企[划劃].*)$")
_NOTICE = re.compile(
    r"未[经經].*(?:不得|翻唱|授[权權]|[书書]面|使用)|著作[权權]|版[权權]所有|^(?:lyrics|written|composed|produced) by\b"
    r"|^ISRC\b|^\(P\) ?\d{4}|^本歌曲[来來]自|[亿億]现金激励",
    re.IGNORECASE,
)
_TITLE = re.compile(r"\s[-–—]\s|[-–—]|[《》]|^歌曲?名")


def _kind(text: str) -> int:
    """2 for a credit, 1 for a line that only counts next to one, 0 for lyrics."""
    if _NOTICE.search(text):
        return 2
    match = _LABEL.match(text.strip())
    if not match:
        return 0
    label = re.sub(r"\s", "", match[1])
    return 2 if _ROLE.search(label) else int(bool(_WEAK.match(label)))


def credit_line_ids(lines: Sequence[CanonicalLine], title: str = "", artist: str = "") -> set[str]:
    kinds = [_kind(line.text) for line in lines]
    size = len(lines)

    # Sites often put "Title - Artist" above the credits.
    if size > 1 and not kinds[0] and kinds[1] == 2:
        first = normalize_key(lines[0].text)
        if _TITLE.search(first) or first in (normalize_key(title), normalize_key(artist)):
            kinds[0] = 1
    drop = set()
    for start, stop in _runs(kinds):
        strong = kinds[start:stop].count(2)
        # A lone "和声：…" mid-song is a singer cue; three in a row are credits.
        if strong >= 3 or (strong and (start == 0 or stop == size)):
            drop.update(line.id for line in lines[start:stop])
    return drop


def _runs(kinds: list[int]) -> list[tuple[int, int]]:
    edges = [i for i in range(1, len(kinds)) if bool(kinds[i]) != bool(kinds[i - 1])]
    bounds = [0, *edges, len(kinds)]
    return [(a, b) for a, b in zip(bounds, bounds[1:]) if a < b and kinds[a]]
