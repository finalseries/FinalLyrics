"""Apply annotations to copies of Stage 1 lines without retiming any word."""

from copy import deepcopy

from ..models import (
    VALID_SONG_PARTS,
    AgentDef,
    BgPatchHint,
    BgVocalSpan,
    CanonicalLine,
    SemanticPatch,
)


def _unwrapped(text: str) -> str:
    if (text.startswith("(") and text.endswith(")")) or (
        text.startswith("（") and text.endswith("）")
    ):
        return text[1:-1].strip()
    return text


def _split_words(line: CanonicalLine, hint: BgPatchHint) -> None:
    words = line.words
    target = _unwrapped(hint.text.strip())
    if not target:
        return

    # Compare only at word boundaries. A substring inside a word has no
    # corresponding Stage 1 boundary and cannot safely be split.
    starts = range(1) if hint.position == "prefix" else range(len(words))
    for start in starts:
        candidate = ""
        for stop in range(start + 1, len(words) + 1):
            candidate += words[stop - 1].text
            if hint.position == "suffix" and stop != len(words):
                continue
            if _unwrapped(candidate.strip()) != target:
                continue
            lead = words[:start] + words[stop:]
            text = "".join(word.text for word in lead).strip()
            if not text:
                return
            background = words[start:stop]
            line.bg = BgVocalSpan(
                background[0].begin_ms, background[-1].end_ms, candidate.strip(), background
            )
            line.words = lead
            line.text = text
            return


def _split_background(line: CanonicalLine, hint: BgPatchHint) -> None:
    target = hint.text.strip()
    if line.bg is not None or not target:
        return
    if line.words:
        _split_words(line, hint)
        return

    text = line.text.strip()
    if hint.position != "prefix" and text.endswith(target):
        lead = text.removesuffix(target).strip()
    elif hint.position != "suffix" and text.startswith(target):
        lead = text.removeprefix(target).strip()
    else:
        return
    if lead:
        line.text = lead
        line.bg = BgVocalSpan(line.begin_ms, line.end_ms, target)


def apply_semantic_patch(
    raw_skeleton: list[CanonicalLine], patch: SemanticPatch
) -> tuple[list[CanonicalLine], list[AgentDef]]:
    lines = deepcopy(raw_skeleton)
    indices = {line.id: i for i, line in enumerate(lines)}
    for section in patch.sections:
        if section.part not in VALID_SONG_PARTS:
            continue
        first = indices.get(section.start_line)
        last = indices.get(section.end_line)
        if first is not None and last is not None:
            for line in lines[first : last + 1]:
                line.song_part = section.part

    agents = {a.id: deepcopy(a) for a in patch.agents}
    for line in lines:
        line.agent = patch.line_agents.get(line.id) or line.agent or "v1"
        if line.agent not in agents:
            kind = "group" if line.agent == "v1000" else "person"
            agents[line.agent] = AgentDef(line.agent, kind)
        hint = patch.bg_spans.get(line.id)
        if hint:
            _split_background(line, hint)
    return lines, list(agents.values())
