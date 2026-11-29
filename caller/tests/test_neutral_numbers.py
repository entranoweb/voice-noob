"""No phone number in the repository's test material may be one that could ring.

Scenarios, fixtures and tests are public and are read by people who dial. Every
UK number in them must sit in a range Ofcom reserves for drama (it is never
allocated to a subscriber); every North American number must use the fictional
555 exchange or the unassigned 555 area code. The ranges are Ofcom's page "Telephone numbers for use in TV and
radio drama programmes": https://www.ofcom.org.uk/phones-and-broadband/phone-numbers/numbers-for-drama
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
# Scenarios, fixtures and tests. ``caller/src`` is code (help text, dry-run defaults)
# and is reviewed with the code that owns it.
SCANNED = (
    ROOT / "caller" / "scenarios",
    ROOT / "caller" / "tests",
    ROOT / "caller" / "docs",
    ROOT / "caller" / "baselines",
    ROOT / "caller" / "ci",
    ROOT / "backend" / "tests",
)
SUFFIXES = {".py", ".json", ".md", ".txt", ".yml", ".yaml", ".toml", ".example"}
SKIP_DIRS = {
    ".venv",
    ".git",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    "runs",
    "clips",
}
THIS_FILE = Path(__file__).resolve()

# National significant form (leading 0), digits only: (prefix, first, last) of the
# digits after the prefix, as Ofcom lists them.
UK_DRAMA = (
    ("0113", "4960000", "4960999"),
    ("0114", "4960000", "4960999"),
    ("0115", "4960000", "4960999"),
    ("0116", "4960000", "4960999"),
    ("0117", "4960000", "4960999"),
    ("0118", "4960000", "4960999"),
    ("0121", "4960000", "4960999"),
    ("0131", "4960000", "4960999"),
    ("0141", "4960000", "4960999"),
    ("0151", "4960000", "4960999"),
    ("0161", "4960000", "4960999"),
    ("020", "79460000", "79460999"),
    ("0191", "4980000", "4980999"),
    ("028", "96496000", "96496999"),
    ("029", "20180000", "20180999"),
    ("01632", "960000", "960999"),
    ("07700", "900000", "900999"),
    ("08081", "570000", "570999"),
    ("0909", "8790000", "8790999"),
    ("03069", "990000", "990999"),
)

# A phone-shaped run: an E.164 / spaced international number, a UK national number
# (leading 0), or a North American 3-3-4 number. Lookarounds keep out ids, floats
# and timestamps.
CANDIDATE = re.compile(
    r"""
      (?<![\w.+/-])\+\d[\d ()\-]{5,20}\d(?![\w{])
    | (?<![\w.+/:-])0\d{9,10}(?![\w*#])
    | (?<![\w.+/:-])0\d{3,4}[ -]\d{3}[ -]?\d{3,4}(?!\d)
    | (?<![\w.+/:-])\(0\d{3,4}\)[ -]?\d{3}[ -]?\d{3,4}(?!\d)
    | (?<![\w.+/:-])\(?[2-9]\d{2}\)?[ .-]\d{3}[ .-]\d{4}(?!\d)
    """,
    re.VERBOSE,
)


def ascii_digits(raw: str) -> str:
    """Fullwidth and Arabic-Indic digits read as the digits they are (dial-guard tests use them)."""
    return "".join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in raw)


def drama_or_fictional(raw: str) -> bool:
    text = ascii_digits(raw).replace("(0)", "")
    digits = re.sub(r"\D", "", text)
    if text.lstrip().startswith("+1"):
        # A +1 number is dialable only with ten digits after the 1; a shorter one is
        # a fragment (a search term, a placeholder) that cannot ring.
        return len(digits) != 11 or "555" in (digits[1:4], digits[4:7])
    if re.fullmatch(r"\(?[2-9]\d{2}\)?[ .-]\d{3}[ .-]\d{4}", raw):
        return "555" in (digits[:3], digits[3:6])
    if text.lstrip().startswith("+44"):
        digits = "0" + digits[2:]
    elif text.lstrip().startswith("+"):
        return False
    return any(
        digits.startswith(prefix)
        and len(digits) == len(prefix) + len(first)
        and first <= digits[len(prefix) :] <= last
        for prefix, first, last in UK_DRAMA
    )


def offenders(text: str) -> list[str]:
    return [m.group(0) for m in CANDIDATE.finditer(text) if not drama_or_fictional(m.group(0))]


def files() -> list[Path]:
    found: list[Path] = []
    for base in SCANNED:
        for path in base.rglob("*"):
            if not path.is_file() or path.resolve() == THIS_FILE:
                continue
            parts = set(path.relative_to(ROOT).parts)
            if parts & SKIP_DIRS or path.suffix not in SUFFIXES:
                continue
            found.append(path)
    return sorted(found)


@pytest.mark.parametrize(
    "number",
    [
        "+44 20 7946 0123",
        "+442079460123",
        "020 7946 0123",
        "07700 900123",
        "07700900999",
        "+44 (0)7700-900-123",
        "+447700900000",
        "01632 960001",
        "(415) 555-0123",
        "+４４７７００９００１２３",  # fullwidth digits of a drama number
        "+٤٤٧٧٠٠٩٠٠١٢٣",  # Arabic-Indic digits of a drama number
        "+14155551234",
        "(555) 010-0042",
        "+15551234567",
        "+1234567890",
    ],
)
def test_reserved_numbers_are_accepted(number: str) -> None:
    assert offenders(f"call {number} now") == []


# Every sample below is flagged by the scanner and cannot belong to anyone.
@pytest.mark.parametrize(
    "number",
    [
        "+441111111111",  # UK 01111: no such area code (geographic codes here are 011x, x 3-8)
        "+441111123456",  # same unused 01111 prefix, other digits
        "07700901000",  # 07700 9 outside Ofcom's 900000-900999 drama block: flagged, never accepted
        "0999 123 4567",  # UK 0999: not an allocated prefix in the 09 range
        "01111 123456",  # UK 01111 national form: unused prefix
        "+10115501234",  # NANP: area code starting 0 is invalid (first digit must be 2-9)
        "+12130551234",  # NANP: exchange starting 0 is invalid, so no line can have it
        "(213) 055-1234",  # NANP national form: exchange starts with 0
        "213-155-0123",  # NANP: exchange starts with 1, invalid
        "+４４１１１１１２３４５６",  # fullwidth digits of an unused 01111 number
        "+33123456789012345",  # 17 digits: over the 15-digit E.164 maximum
        "+49123456789012345",  # 17 digits: over the 15-digit E.164 maximum
    ],
)
def test_other_numbers_are_flagged(number: str) -> None:
    assert offenders(f"call {number} now") == [number]


def test_ids_floats_and_timestamps_are_not_numbers() -> None:
    sample = '"2026-11-13T093013Z_cqfx_06_phone" 0.0007838800083845854 1700000000 e10_I1_T1 12.5'
    assert offenders(sample) == []


def test_the_scan_sees_the_repository() -> None:
    assert len(files()) > 100


def test_no_number_outside_the_drama_ranges() -> None:
    found = {
        str(path.relative_to(ROOT)): hits
        for path in files()
        if (hits := offenders(path.read_text(encoding="utf-8", errors="ignore")))
    }
    assert not found, "numbers outside Ofcom's drama ranges (use 07700 900xxx): " + ", ".join(
        f"{name} x{len(hits)}" for name, hits in found.items()
    )
