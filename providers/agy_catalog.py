"""Hermes' Gemini model choices come from the account's live ACP catalog, never from a pinned ID."""

from dataclasses import dataclass
import re

from providers.agy_policy import AgyError

# Antigravity names its Gemini tiers after chemical elements (gemini-4-hydrogen < carbon < neon < argon):
# a lighter element is a lighter, cheaper tier. Orchestrators and third-party models are not tiers.
_TIER = re.compile(r"gemini-(\d+(?:\.\d+)*)-([a-z]+)")
_ATOMIC_NUMBER = {name: number for number, name in enumerate((
    "hydrogen", "helium", "lithium", "beryllium", "boron", "carbon", "nitrogen", "oxygen", "fluorine", "neon",
    "sodium", "magnesium", "aluminium", "silicon", "phosphorus", "sulfur", "chlorine", "argon", "potassium",
    "calcium", "scandium", "titanium", "vanadium", "chromium", "manganese", "iron", "cobalt", "nickel", "copper",
    "zinc", "gallium", "germanium", "arsenic", "selenium", "bromine", "krypton",
), start=1)} | {"aluminum": 13, "xenon": 54, "radon": 86}


@dataclass(frozen=True)
class Catalog:
    """``entries`` keep the native order; ``default`` is the model a fresh ACP session starts on, if ACP said."""

    entries: tuple[tuple[str, str], ...]
    default: str | None

    def __post_init__(self):
        if not self.entries or (self.default is not None and self.default not in self):
            raise AgyError("protocol")

    def require_default(self):
        """Only a caller with no model of its own needs this; without one ACP named, refuse explicitly."""
        if self.default is None:
            raise AgyError("unsupported_model")
        return self.default

    def __contains__(self, model):
        return any(name == model for name, _ in self.entries)

    def lightest(self):
        """The lightest element tier; the newest version breaks a tie. No tier → explicit refusal."""
        tiers = []
        for name, _ in self.entries:
            match = _TIER.fullmatch(name)
            if match and match[2] in _ATOMIC_NUMBER:
                version = tuple(int(part) for part in match[1].split("."))
                tiers.append((-_ATOMIC_NUMBER[match[2]], version, name))
        if not tiers:
            raise AgyError("unsupported_model")
        return max(tiers)[2]
