"""Deterministic TTML Compiler, XML Validator, Format Downgrader, and AMLL Parser."""

from .amll_parser import ParsedTTML, parse_ttml_to_canonical
from .patch_applier import apply_semantic_patch
from .ttml_compiler import compile_lrc, compile_plain, compile_ttml
from .validator import ValidationResult, validate_ttml

__all__ = [
    "ParsedTTML",
    "ValidationResult",
    "apply_semantic_patch",
    "compile_lrc",
    "compile_plain",
    "compile_ttml",
    "parse_ttml_to_canonical",
    "validate_ttml",
]
