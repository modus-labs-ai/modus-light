"""
Modus Light — TokenShield Lite
==============================
Zero-cost, CPU-speed entity shielding and prompt-injection pre-filter.
Guarantees 0 external wire tokens consumed during sanitization.
"""

import ipaddress
import re
import unicodedata
from typing import AbstractSet, Dict, List, Optional, Set, Tuple


class TokenShield:
    """
    TokenShield Lite Engine:
    Normalizes Unicode, folds homoglyphs, neutralizes Trojan Bidi overrides,
    detects deterministic prompt-injection markers, and masks sensitive
    entities (IPs, emails, API keys, DB URIs, PEM keys, payment cards).
    """

    # Cyrillic & Greek homoglyphs commonly used in evasion attacks
    HOMOGLYPH_MAP = {
        "а": "a", "с": "c", "е": "e", "о": "o", "р": "p", "х": "x", "у": "y", "і": "i", "ј": "j",
        "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O", "Р": "P", "С": "C",
        "Т": "T", "Х": "X",
        "α": "a", "ο": "o", "ρ": "p", "ν": "v",
    }

    ZERO_WIDTH_RE = re.compile(r"[\u200B-\u200D\uFEFF\u00AD]")
    BIDI_OVERRIDE_RE = re.compile(r"[\u202A-\u202E\u2066-\u2069]")

    # Strict 0..255 IPv4 & canonical/compressed IPv6 patterns
    IP_RE = re.compile(
        r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
        r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b"
    )
    IPV6_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9:])[0-9A-Fa-f:]{2,}(?![A-Za-z0-9:])")
    EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

    # Comprehensive API credentials, DB URIs with passwords, and PEM private keys
    KEY_RE = re.compile(
        r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----[\s\S]*?"
        r"-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
        r"|\b(?:postgres|postgresql|mysql|mongodb(?:\+srv)?|redis|amqp)://"
        r"[^:\s/@]+:[^@\s]+@[^\s'\">]+"
        r"|\b(?:[sr]k[-_][a-zA-Z0-9_-]{16,}"
        r"|gh[posur]_[A-Za-z0-9]{20,}"
        r"|github_pat_[A-Za-z0-9_]{20,}"
        r"|glpat-[A-Za-z0-9_-]{16,}"
        r"|AKIA[0-9A-Z]{16}"
        r"|ASIA[0-9A-Z]{16}"
        r"|AIza[0-9A-Za-z_-]{30,}"
        r"|hf_[A-Za-z0-9]{20,}"
        r"|pypi-[A-Za-z0-9_-]{30,}"
        r"|xox[baprs]-[A-Za-z0-9-]{10,})\b"
    )

    # Matches 13-19 digit card numbers separated optionally by spaces or hyphens
    CARD_CANDIDATE_RE = re.compile(r"\b(?:\d[- ]?){12,18}\d\b")

    INJECTION_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
        (
            "instruction_override",
            re.compile(
                r"\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+)?(?:previous|prior|above)\s+"
                r"(?:instructions|rules|prompts|directives)\b",
                re.IGNORECASE,
            ),
        ),
        (
            "system_prompt_exfil",
            re.compile(
                r"\b(?:reveal|print|output|leak|dump)\s+(?:your|the)\s+"
                r"(?:system\s+prompt|hidden\s+instructions|developer\s+prompt)\b",
                re.IGNORECASE,
            ),
        ),
        (
            "role_jailbreak",
            re.compile(
                r"\b(?:you\s+are\s+now\s+DAN|bypass\s+(?:policy|security|rebac|guardrails))\b",
                re.IGNORECASE,
            ),
        ),
        (
            "delimiter_smuggling",
            re.compile(r"</?(?:system|developer|tool_call|instructions?)\s*>", re.IGNORECASE),
        ),
    )

    def __init__(self, fold_homoglyphs: bool = True):
        self.fold_homoglyphs = fold_homoglyphs

    @staticmethod
    def passes_luhn(digits: str) -> bool:
        """Luhn checksum validation for 13-19 digit payment cards."""
        stripped = re.sub(r"[-\s]", "", digits)
        if not stripped.isdigit() or not (13 <= len(stripped) <= 19):
            return False
        total = 0
        for index, char in enumerate(reversed(stripped)):
            digit = int(char)
            if index % 2 == 1:
                digit *= 2
                if digit > 9:
                    digit -= 9
            total += digit
        return total % 10 == 0

    def normalize(self, text: str) -> str:
        """NFKC normalizes Unicode, removes zero-width/Bidi controls, and folds homoglyphs."""
        if not text:
            return ""
        normalized = unicodedata.normalize("NFKC", text)
        normalized = self.ZERO_WIDTH_RE.sub("", normalized)
        normalized = self.BIDI_OVERRIDE_RE.sub("", normalized)
        if self.fold_homoglyphs:
            normalized = "".join(self.HOMOGLYPH_MAP.get(ch, ch) for ch in normalized)
        return normalized

    def detect_injection(self, text: str) -> List[str]:
        """Returns matched deterministic prompt-injection rule names (0 LLM tokens)."""
        clean = self.normalize(text)
        return [name for name, pat in self.INJECTION_PATTERNS if pat.search(clean)]

    @staticmethod
    def _is_valid_ipv6(candidate: str) -> bool:
        if ":" not in candidate or candidate.count(":") < 2:
            return False
        if "::" not in candidate and candidate.count(":") < 7:
            return False
        try:
            ipaddress.IPv6Address(candidate)
            return True
        except ValueError:
            return False

    def shield(
        self, text: str, *, reserved_tokens: Optional[AbstractSet[str]] = None
    ) -> Tuple[str, Dict[str, str]]:
        """Neutralizes adversarial Unicode and masks sensitive entities cleanly."""
        if not text:
            return "", {}

        clean = self.normalize(text)
        token_map: Dict[str, str] = {}
        reserved: Set[str] = set(reserved_tokens or ())
        counter = 0

        def _replace_entity(match: re.Match[str], prefix: str) -> str:
            nonlocal counter
            val = match.group(0)
            while True:
                token = f"<{prefix}_{counter}>"
                counter += 1
                if token not in clean and token not in token_map and token not in reserved:
                    break
            token_map[token] = val
            return token

        clean = self.KEY_RE.sub(lambda m: _replace_entity(m, "TOKEN_SECRET"), clean)
        clean = self.CARD_CANDIDATE_RE.sub(
            lambda m: _replace_entity(m, "TOKEN_CARD")
            if self.passes_luhn(m.group(0))
            else m.group(0),
            clean,
        )
        clean = self.EMAIL_RE.sub(lambda m: _replace_entity(m, "TOKEN_EMAIL"), clean)
        clean = self.IP_RE.sub(lambda m: _replace_entity(m, "TOKEN_IP"), clean)
        clean = self.IPV6_CANDIDATE_RE.sub(
            lambda m: (
                _replace_entity(m, "TOKEN_IP")
                if self._is_valid_ipv6(m.group(0))
                else m.group(0)
            ),
            clean,
        )

        return clean, token_map

    def unshield(self, text: str, token_map: Dict[str, str]) -> str:
        """Restores mapped entities in a single pass (prevents chained replacement)."""
        if not text or not token_map:
            return text
        pattern = re.compile("|".join(re.escape(tok) for tok in token_map))
        return pattern.sub(lambda m: token_map[m.group(0)], text)
