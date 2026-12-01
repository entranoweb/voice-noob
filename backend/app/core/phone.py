"""E.164 validation for phone numbers accepted from a user.

Inbound routing matches the carrier's ``To`` (always ``+`` and digits, for
example ``+447700900123``) against the stored number, so a number stored in any
other shape can never match and its calls silently reach no agent.

Only visual separators (spaces, hyphens, dots, parentheses) are removed, so
``+1 (555) 123-4567`` is stored as ``+15551234567``. Digits are never added or
changed, and no country code is ever guessed.
"""

import re
from typing import Annotated

from pydantic import AfterValidator
from pydantic_core import PydanticCustomError

E164_PATTERN = re.compile(r"^\+[1-9][0-9]{1,14}$")
_SEPARATORS = str.maketrans("", "", " -.()")
E164_MESSAGE = (
    "Phone number must be in E.164 format: a '+', then the country code and number, "
    "digits only, at most 15 digits (for example +447700900123)"
)
NO_PLUS_MESSAGE = "Use international format with a leading + and country code, e.g. +447700900123"


def validate_e164(value: str) -> str:
    """Return the number with visual separators removed, or raise a validation error."""
    number = value.strip().translate(_SEPARATORS)
    if E164_PATTERN.fullmatch(number):
        return number
    if number.isascii() and number.isdigit():
        raise PydanticCustomError("phone_number_no_plus", NO_PLUS_MESSAGE)
    raise PydanticCustomError("phone_number_not_e164", E164_MESSAGE)


E164Number = Annotated[str, AfterValidator(validate_e164)]
