"""Whitelist matching with layered identity verification.

Runs only on processes the safety gate marked EVALUABLE. A process is allowed
only if its name is whitelisted AND it passes identity verification:

1. Explicit rule pinning (``expected_path_contains`` and/or ``expected_sha256``),
   when configured by the administrator.
2. Built-in anti-impersonation path heuristics for default-whitelisted binaries
   (``chrome.exe``, ``msedge.exe``, ``explorer.exe``) when no explicit pinning
   is set — rejecting executables launched from user-writable staging folders
   such as ``Downloads``, ``Desktop``, ``Temp``, ``Public``, or ``Recycle.Bin``.

This defeats the classic evasion of renaming ``game.exe`` to ``chrome.exe``
even when an administrator has not manually pinned a SHA-256 hash.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from labsentinel_agent.enforce.identity import HashCache, ProcessInfo
from labsentinel_shared.rules import DEFAULT_WHITELIST, AppRule, RuleSet

# Directory segments where legitimate browser/shell binaries are never installed.
# Paths are normalized to lowercase forward slashes with leading/trailing slashes
# before substring matching, so "/downloads/" matches "C:\Users\u\Downloads\chrome.exe"
# without false positives on unrelated names.
SUSPICIOUS_PATH_SEGMENTS: tuple[str, ...] = (
    "/downloads/",
    "/desktop/",
    "/documents/",
    "/appdata/local/temp/",
    "/temp/",
    "/tmp/",
    "/users/public/",
    "/$recycle.bin/",
    "/music/",
    "/videos/",
    "/pictures/",
)


def is_suspicious_executable_path(
    exe_path: str | None,
    *,
    segments: tuple[str, ...] = SUSPICIOUS_PATH_SEGMENTS,
) -> str | None:
    """Return the matched suspicious path segment, or None if the path looks normal."""
    if not exe_path:
        return None
    normalized = "/" + exe_path.strip().replace("\\", "/").lower().lstrip("/")
    for seg in segments:
        if seg in normalized:
            return seg
    return None


class MatchVerdict(StrEnum):
    ALLOWED = "allowed"
    NOT_WHITELISTED = "not_whitelisted"
    IMPERSONATION = "impersonation"  # whitelisted name but failed identity check


@dataclass(frozen=True)
class MatchResult:
    verdict: MatchVerdict
    reason: str

    @property
    def is_violation(self) -> bool:
        return self.verdict is not MatchVerdict.ALLOWED


class WhitelistMatcher:
    def __init__(self, hash_cache: HashCache | None = None) -> None:
        self._hashes = hash_cache or HashCache()

    def check(self, proc: ProcessInfo, ruleset: RuleSet) -> MatchResult:
        name = (proc.name or "").strip().lower()
        allowed_names = ruleset.effective_whitelist_names()
        if name not in allowed_names:
            return MatchResult(MatchVerdict.NOT_WHITELISTED, f"'{name}' not in whitelist")

        # Find a rule with pinned identity for this name, if any.
        rule = self._find_rule(name, ruleset)
        if rule is None or (rule.expected_sha256 is None and rule.expected_path_contains is None):
            # Built-in anti-impersonation heuristic for default-whitelisted
            # binaries (browsers / shell) when no explicit pinning is set.
            if name in DEFAULT_WHITELIST:
                hit_seg = is_suspicious_executable_path(proc.exe_path)
                if hit_seg is not None:
                    return MatchResult(
                        MatchVerdict.IMPERSONATION,
                        f"'{name}' launched from suspicious path segment "
                        f"'{hit_seg}' ('{proc.exe_path}')",
                    )
            return MatchResult(MatchVerdict.ALLOWED, f"'{name}' whitelisted by name")

        # Path check.
        if rule.expected_path_contains is not None:
            path = (proc.exe_path or "").replace("\\", "/").lower()
            if rule.expected_path_contains.replace("\\", "/").lower() not in path:
                return MatchResult(
                    MatchVerdict.IMPERSONATION,
                    f"'{name}' path mismatch (expected to contain "
                    f"'{rule.expected_path_contains}', got '{proc.exe_path}')",
                )

        # Hash check.
        if rule.expected_sha256 is not None:
            if not proc.exe_path:
                return MatchResult(
                    MatchVerdict.IMPERSONATION, f"'{name}' has no path to verify hash"
                )
            actual = self._hashes.sha256(proc.exe_path)
            if actual is None:
                return MatchResult(
                    MatchVerdict.IMPERSONATION, f"'{name}' could not be hashed for verification"
                )
            if actual != rule.expected_sha256:
                return MatchResult(
                    MatchVerdict.IMPERSONATION,
                    f"'{name}' SHA-256 mismatch (expected {rule.expected_sha256[:12]}…, "
                    f"got {actual[:12]}…)",
                )

        return MatchResult(MatchVerdict.ALLOWED, f"'{name}' verified")

    @staticmethod
    def _find_rule(name: str, ruleset: RuleSet) -> AppRule | None:
        for rule in ruleset.app_whitelist:
            if rule.process_name == name:
                return rule
        # Default-whitelisted names have no explicit rule object.
        if name in DEFAULT_WHITELIST:
            return None
        return None
