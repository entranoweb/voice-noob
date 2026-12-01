"""E.164 validation for phone numbers accepted from a user.

Inbound routing matches the carrier's ``To`` (always ``+`` and digits, for
example ``+447700900123``) against the stored number, so a number stored in any
other shape can never match and its calls silently reach no agent. Surrounding
whitespace is the only formatting removed; anything else is refused.
"""

import re
from typing import Annotated

from pydantic import AfterValidator

E164_PATTERN = re.compile(r"^\+[1-9]\d{1,14}$")
E164_MESSAGE = (
    "Phone number must be in E.164 format: a '+', then the country code and number, "
    "digits only, at most 15 digits (for example +447700900123)"
)


def validate_e164(value: str) -> str:
    """Return the number stripped of surrounding whitespace, or raise ValueError."""
    number = value.strip()
    if not E164_PATTERN.fullmatch(number):
        raise ValueError(E164_MESSAGE)
    return number


E164Number = Annotated[str, AfterValidator(validate_e164)]
