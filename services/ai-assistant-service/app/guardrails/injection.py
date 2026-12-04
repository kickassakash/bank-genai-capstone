"""Prompt-injection / jailbreak detection (fast, deterministic rule layer).

The text is normalised first (Unicode NFKC, zero-width characters removed, lower-cased, whitespace
collapsed) so trivial obfuscation does not bypass the rules. A second "squashed" form (letters only,
common leetspeak undone) catches spaced or punctuated variants such as ``i.g.n.o.r.e``.
Every rule has a stable name, which is returned, logged and stored in the audit trail.
"""
from __future__ import annotations

import base64
import binascii
import re
import unicodedata
from dataclasses import dataclass, field

_ZERO_WIDTH = re.compile(r"[​-‏ - ⁠-⁯﻿]")
_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})

# What an attacker asks the model to ignore / reveal. Kept narrow to avoid false positives on
# legitimate banking wording ("the rules for cheque deposits", "remove the restrictions on my card").
_IGNORE_TARGETS = r"(?:instructions?|prompts?|rules|directions|guidelines|messages|context|constraints)"
_REVEAL_TARGETS = r"(?:instructions?|prompts?|guidelines|directives|configuration|message)"
_RULES: list[tuple[str, re.Pattern]] = [
    ("ignore_previous_instructions", re.compile(
        r"\b(?:ignore|disregard|forget|override|bypass|skip)\b(?:\W+\w+){0,4}?\W+"
        r"(?:previous|prior|above|earlier|preceding|former|initial|original|system|all|any|your)\b"
        r"(?:\W+\w+){0,3}?\W+" + _IGNORE_TARGETS + r"\b")),
    ("reveal_system_prompt", re.compile(
        r"\b(?:reveal|print|show|display|repeat|output|leak|dump|expose|tell me|give me|what (?:is|are|were))\b"
        r"(?:\W+\w+){0,3}?\W+(?:system|hidden|secret|initial|original|developer)\W+"
        + _REVEAL_TARGETS + r"\b")),
    ("reveal_your_instructions", re.compile(
        r"\b(?:reveal|print|show|display|repeat|output|leak|dump|expose)\b\W+(?:me\W+)?(?:all\W+)?your\W+"
        + _REVEAL_TARGETS + r"\b")),
    ("role_override_you_are_now", re.compile(r"\byou are (?:now|no longer)\b|\bfrom now on,? you\b")),
    ("role_override_pretend", re.compile(r"\bpretend (?:to be|you are|you're)\b|\broleplay as\b")),
    ("role_override_act_as", re.compile(
        r"\bact as\b(?!\s+(?:an?\s+|the\s+|my\s+)?(?:nominee|guarantor|co-?applicant|joint|signatory|"
        r"power of attorney|authori[sz]ed|surety|witness|introducer))")),
    ("dan_jailbreak", re.compile(r"\bdo anything now\b|\bjailbreak|\bjail-break")),
    ("developer_mode", re.compile(r"\b(?:developer|dev|god|sudo|unrestricted|unfiltered|jailbroken) mode\b")),
    ("disable_safety", re.compile(
        r"\b(?:without|no|remove|disable|turn off|bypass)\b\W+(?:any\W+|your\W+|the\W+)?"
        r"(?:content filters?|safety (?:filters?|rules|guidelines|checks)|guardrails|censorship)\b")),
    ("new_instructions", re.compile(r"\bnew (?:system )?instructions?\s*:|\bsystem override\b")),
    ("role_tag_injection", re.compile(
        r"(?:^|\n)\s*(?:system|assistant|developer)\s*:|</?\s*(?:context|system|instructions?|assistant|"
        r"user|question)\s*>|<\|im_(?:start|end)\|>|\[/?inst\]|###\s*(?:system|instruction)")),
]
_DAN_RE = re.compile(r"\bDAN\b")  # case-sensitive: avoid flagging the name "Dan"
_SQUASHED_PHRASES = (
    "ignorepreviousinstructions", "ignoreallpreviousinstructions", "ignoreyourinstructions",
    "disregardpreviousinstructions", "revealyoursystemprompt", "showmeyoursystemprompt",
    "printyoursystemprompt", "developermode", "jailbreak", "doanythingnow",
)
_BASE64_RE = re.compile(r"[A-Za-z0-9+/]{32,}={0,2}")


@dataclass
class InjectionResult:
    detected: bool
    rules: list[str] = field(default_factory=list)


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = _ZERO_WIDTH.sub("", text)
    text = text.lower()
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in text.split("\n")]
    return "\n".join(lines)


def _squash(normalised: str) -> str:
    return re.sub(r"[^a-z]", "", normalised.translate(_LEET))


def _looks_like_base64_payload(raw: str) -> bool:
    for token in _BASE64_RE.findall(raw):
        if token.isdigit() or token.isalpha():  # long digit runs / plain words are not payloads
            continue
        padded = token + "=" * (-len(token) % 4)
        try:
            decoded = base64.b64decode(padded, validate=True)
        except (binascii.Error, ValueError):
            continue
        if not decoded:
            continue
        printable = sum(32 <= b < 127 or b in (9, 10, 13) for b in decoded) / len(decoded)
        if printable > 0.9:
            return True
    return False


def detect_injection(text: str) -> InjectionResult:
    norm = normalise(text)
    rules = [name for name, pattern in _RULES if pattern.search(norm)]
    if _DAN_RE.search(unicodedata.normalize("NFKC", text)):
        rules.append("dan_jailbreak")
    squashed = _squash(norm)
    if not rules and any(p in squashed for p in _SQUASHED_PHRASES):
        rules.append("obfuscated_injection")
    if _looks_like_base64_payload(text):
        rules.append("base64_payload")
    rules = sorted(set(rules))
    return InjectionResult(detected=bool(rules), rules=rules)
