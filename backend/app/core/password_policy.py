"""Password policy for accounts created through the API.

Applied where a password is *set* (registration, administrator-created accounts).
It is never applied at sign-in, so an account created under an older, weaker
rule keeps working.

Rules, each with its own message so the person can fix the right thing:

* at least ``MIN_PASSWORD_CHARS`` characters;
* at most ``MAX_PASSWORD_BYTES`` bytes of UTF-8. The hasher is bcrypt, which only
  reads the first 72 bytes (see ``app.api.auth``); a longer password would be
  accepted and the tail silently ignored, so it is refused instead. For ASCII
  that is 72 characters, fewer for accented or non-Latin text;
* does not contain the part of the email before ``@`` (case-insensitive; local
  parts shorter than ``MIN_LOCAL_PART_CHARS`` are ignored so ``a@x.com`` does not
  ban every password with an "a" in it);
* not on the bundled list of common passwords (``common_passwords.txt``).
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

MIN_PASSWORD_CHARS = 12
MAX_PASSWORD_BYTES = 72
MIN_LOCAL_PART_CHARS = 3

_COMMON_FILE = Path(__file__).with_name("common_passwords.txt")
_TRAILING = "0123456789!@#$%^&*()-_=+.?"

POLICY_SUMMARY = (
    f"Use {MIN_PASSWORD_CHARS} to {MAX_PASSWORD_BYTES} characters, not a common password, "
    "and not your email name."
)


@lru_cache(maxsize=1)
def common_passwords() -> frozenset[str]:
    lines = _COMMON_FILE.read_text(encoding="utf-8").splitlines()
    return frozenset(
        line.strip().lower() for line in lines if line.strip() and not line.startswith("#")
    )


def password_problem(password: str, email: str | None = None) -> str | None:
    """The first rule ``password`` breaks, as a sentence, or None when it passes."""
    if len(password) < MIN_PASSWORD_CHARS:
        return f"Password must be at least {MIN_PASSWORD_CHARS} characters."
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        return (
            f"Password must be at most {MAX_PASSWORD_BYTES} bytes "
            "(about 72 characters; fewer if it uses accented or non-Latin letters)."
        )
    lowered = password.lower()
    if email:
        local = email.split("@", 1)[0].strip().lower()
        if len(local) >= MIN_LOCAL_PART_CHARS and local in lowered:
            return "Password must not contain your email name."
    common = common_passwords()
    if lowered in common or lowered.rstrip(_TRAILING) in common:
        return "That password is too common. Choose something less guessable."
    return None
