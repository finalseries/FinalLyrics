"""Validate compiled TTML and optionally compare its lines to the timing backbone."""

from dataclasses import dataclass, field
from io import StringIO
from xml.etree import ElementTree as ET

from ..models import CanonicalLine
from ._xml import AMLL, ITUNES, NAMESPACES, TTML, attr, interval, local


@dataclass(slots=True)
class ValidationResult:
    valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def validate_ttml(
    xml_text: str, expected_skeleton: list[CanonicalLine] | None = None
) -> ValidationResult:
    errors: list[str] = []
    namespaces = {}
    try:
        # ElementTree drops xmlns declarations from attributes. Only collect
        # those in scope at the root, before any child can rebind a prefix.
        events = ET.iterparse(StringIO(xml_text), events=("start-ns", "start"))
        for event, item in events:
            if event == "start":
                break
            prefix, uri = item
            namespaces[prefix] = uri
        for _ in events:
            pass
        root = events.root
    except (ET.ParseError, ValueError) as exc:
        return ValidationResult(False, [f"Invalid XML: {exc}"])

    if root.tag != f"{{{TTML}}}tt":
        errors.append("Expected TTML <tt> root")
    for prefix, uri in NAMESPACES.items():
        if namespaces.get(prefix) != uri:
            errors.append(f"Missing or incorrect {prefix or 'default'} namespace")
    if not any(
        node.get("key") == "timingTier" and node.get("value", "").strip()
        for node in root.iter(f"{{{AMLL}}}meta")
    ):
        errors.append("Missing timingTier provenance")

    count = 0
    seen = set()
    for node in root.iter():
        tag = local(node.tag)
        expected = None
        if tag == "p":
            key = node.get(f"{{{ITUNES}}}key")
            count += 1
            label = f"p #{count} ({key})"
            if not key:
                errors.append(f"{label}: missing itunes:key")
            elif key in seen:
                errors.append(f"{label}: duplicate itunes:key")
            seen.add(key)
            if expected_skeleton is not None and count <= len(expected_skeleton):
                expected = expected_skeleton[count - 1]
                if key != expected.id:
                    errors.append(f"{label}: expected itunes:key {expected.id}")
        elif tag == "span" and any(attr(node, k) is not None for k in ("begin", "end", "dur")):
            label = f"span in p #{count}"
        else:
            continue

        try:
            start, end = interval(node)
        except (ValueError, OverflowError) as exc:
            errors.append(f"{label}: {exc}")
            continue
        if start > end:
            errors.append(f"{label}: begin exceeds end")
        if expected and (start, end) != (expected.begin_ms, expected.end_ms):
            errors.append(
                f"{label}: timestamp mismatch, expected "
                f"({expected.begin_ms}, {expected.end_ms}), got ({start}, {end})"
            )

    if expected_skeleton is not None and count != len(expected_skeleton):
        errors.append(f"Line count mismatch: expected {len(expected_skeleton)}, got {count}")
    return ValidationResult(not errors, errors)
