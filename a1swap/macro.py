"""Load and recognize the A1 full-size TL-Swap macro from the user's own kit.

The vendor macro is not distributed with this project. Only a fingerprint of
its normalized commands is stored, so an edited or different revision fails.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

MACRO_VARIANT = "a1_fullsize"
BEGIN_SENTINEL = "; [tl-swap-injected] BEGIN"
END_SENTINEL = "; [tl-swap-injected] END"
KIT_MACRO = Path("TL swap A1 kit") / "G-code for TL swap A1.txt"

# SHA-256 of the newline-joined command_signature() of the supplied macro.
MACRO_COMMAND_COUNT = 32
MACRO_SIGNATURE_SHA256 = "82ae692462bda7f9036b4b87dffb4958378cb9940d5ec58a7a3cd2eb3a29233b"


class MacroError(ValueError):
    """The vendor macro is missing, unreadable, or not the recognized revision."""


def default_macro_source() -> Path | None:
    """Find the supplied kit only at its known project location."""

    for root in (Path.cwd(), Path(__file__).resolve().parent.parent):
        source = root / KIT_MACRO
        if source.is_file():
            return source
    return None


def is_canonical_signature(signature: tuple[str, ...]) -> bool:
    """Compare normalized commands with the recognized vendor revision."""

    return (len(signature) == MACRO_COMMAND_COUNT
            and hashlib.sha256("\n".join(signature).encode()).hexdigest() == MACRO_SIGNATURE_SHA256)


def contains_canonical_macro(signature: tuple[str, ...]) -> bool:
    """Find the vendor command sequence without needing the kit itself."""

    size = MACRO_COMMAND_COUNT
    # The macro opens with a force-sensing G380 move after one mode command.
    # Hash only those windows; ordinary exports contain very few candidates.
    return any(signature[i + 1].startswith("G380")
               and is_canonical_signature(signature[i:i + size])
               for i in range(len(signature) - size + 1))


def load_canonical_macro(source: str | Path | None = None) -> str:
    """Read the unmodified macro from the kit and check its fingerprint."""

    path = Path(source) if source is not None else default_macro_source()
    if path is None:
        raise MacroError(f"TL-Swap macro not found; place the supplied kit at '{KIT_MACRO}' or use --macro")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise MacroError(f"cannot read TL-Swap macro: {exc}") from exc
    if not is_canonical_signature(command_signature(text)):
        raise MacroError("unrecognized TL-Swap macro; use the supplied A1 full-size file unchanged")
    return text


def command_signature(text: str) -> tuple[str, ...]:
    """Normalize executable G-code lines for tamper-resistant comparison.

    Comments and whitespace are intentionally ignored, while command words,
    coordinates, and feed rates remain part of the signature.  This permits
    harmless line-ending/comment changes but rejects a changed motion command.
    """

    commands: list[str] = []
    for line in text.splitlines():
        code = line.strip()
        if not code or code.startswith(";"):
            continue
        code = code.split(";", 1)[0].strip()
        if code:
            commands.append(" ".join(code.upper().split()))
    return tuple(commands)
