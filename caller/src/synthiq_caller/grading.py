"""Grading a call from what the agent did, not from what a transcript sounds like.

Two outputs:

* The **said / heard / stored** table. For each persona fact the caller gave:
  what was meant (the scenario), what the agent's recogniser reported hearing
  (the leg), and what the agent's tools actually received (the trace). A call
  can sound perfect and still store the wrong date of birth; this table is where
  that shows.
* The **outcome**: every expectation in the scenario checked against the trace.
  No model's opinion of the transcript is ever consulted.

Outcomes, and who is charged with each (``fault``):

* ``passed``: every check held, the call ended normally, nothing was unknown.
  How the call ended is part of the verdict whether or not a trace exists: a
  call the agent hung up on half-way, or whose line dropped, never passes.
* ``failed``: a check did not hold (fault ``agent``), or the call died before
  its end, or ran to the time limit (fault ``unknown``: the agent, the platform
  or the line; counted as a failure, not dropped).
* ``not_reached``: the call never connected, or it connected and the agent never
  spoke. Nothing was asked of the agent and nothing it did can be judged, so it
  is neither a pass nor a failure and is outside the graded denominator. Always
  counted and shown with its reason (``Grade.cause``), never dropped.
* ``unscripted``: the agent asked something the scenario has no answer to
  (``record.unanswered``) and the call went on without it. The words are in
  ``Grade.unscripted``. Never a pass, even when every check held, and never a
  void to re-run: running it again asks the same question. The fix is the
  scenario's. Fault ``scenario``.
* ``void``: the call shows nothing about the agent. The test rig spoiled it
  (fault ``rig``): it had no answer to a question, or it broke. Or the system
  under test was not in the state the scenario needs (fault ``fixture``): a tool
  said so in its own reply. Not a mark against the agent; re-run and reported.
* ``ungradeable``: the call cannot be judged as the scenario stands: it writes
  an appointment and says nothing of what the appointment should be, or a
  result it depends on was withheld by the platform.
* ``ungraded``: there was no trace, or nothing was asked of the call.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any

from synthiq_caller.director import RIG_CONNECT_ENDED, RunRecord
from synthiq_caller.readback import READ_BACK, TOOL_CALL, held_nothing
from synthiq_caller.scenario import (
    APPOINTMENT_LEVELS,
    WEEKDAYS,
    BookingExpectation,
    Scenario,
    ToolExpectation,
    ToolOutcome,
)
from synthiq_caller.traces.base import ToolCall, Trace
from synthiq_caller.traces.common import is_unavailable
from synthiq_caller.zones import time_zone

# Marks a check that could not be made. Such a check is never a pass.
NOT_CHECKED = "NOT CHECKED"

# Endings the director writes (``director.py``).
ENDED_NORMALLY = "caller hung up: scenario end"
ENDED_AT_LIMIT = "caller hung up: time limit"
NOT_ANSWERED = "not answered"
# Outcomes that are neither a pass nor a failure and are told apart in every summary.
NOT_REACHED = "not_reached"
UNSCRIPTED = "unscripted"
# Why a call was not reached (``Grade.cause``).
NEVER_CONNECTED = "never connected"
AGENT_NEVER_SPOKE = "agent never spoke"
RIG_ERROR = "rig error"
# The line went down under the call: the far end's doing, or the network's.
LINE_DROPPED = "line dropped"
# The rig could not place or connect the call (no public address, a number it may not dial, no
# credentials, the carrier's API refusing it). Not the line ringing out: nothing was put to the
# agent and nobody can say whether it would have answered. A gate cannot run over it (exit 2).
RIG_CONNECT_FAILED = "rig could not place the call"
# What an older run file says in "not answered: ..." when the rig, not the line, was at fault.
_LEGACY_RIG_CONNECT = (
    "NumberNotAllowed(",
    "MissingCredentials(",
    "ProviderRefused(",
    "public_url is not set",
    "HTTPStatusError(",
    "ConnectError(",
)
# What the director wrote for any crash of its own before the two were told
# apart. Read as the rig's, so that an old stored run is re-run, not charged.
LEGACY_ERROR = "error:"

# What one tool call came to. ``ERRORED`` is a request that failed on the way
# (a timeout, a 500): the tool gave no answer of its own, so it neither did the
# thing nor refused it.
DID, REFUSED, ERRORED, UNKNOWN = "did", "refused", "errored", "unknown"
_TRANSPORT = re.compile(
    r"\b(?:http\s*)?5\d\d\b|\b4(?:08|29)\b|time[d ]*out|timeout|connection|unreachable|"
    r"network|\bdns\b|socket|gateway",
    re.IGNORECASE,
)

DEFAULT_START_KEYS = (
    "appointment_start", "appointmentStart", "startTime", "start_time", "startsAt",
    "starts_at", "slotStart", "slot_start", "newStartTime", "newStart", "start",
)  # fmt: skip
DEFAULT_TYPE_KEYS = ("appointment_type", "appointmentType")
DEFAULT_CLINICIAN_KEYS = ("clinician", "practitionerName", "practitioner_name", "practitioner")
DEFAULT_STATUS_KEYS = ("appointment_status", "appointmentStatus", "status")

DEFAULT_STORED_KEYS: dict[str, tuple[str, ...]] = {
    "name": ("fullName", "full_name", "name", "patientName"),
    "date_of_birth": ("dateOfBirth", "date_of_birth", "dob"),
    "postcode": ("postcode", "postalCode", "postal_code"),
    "phone": ("phone", "phoneNumber", "phone_number", "mobile"),
}

_MONTHS = {
    name: index
    for index, names in enumerate(
        (
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ),
        start=1,
    )
    for name in names
}
_UNITS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7,
    "eighth": 8, "ninth": 9, "tenth": 10, "eleventh": 11, "twelfth": 12, "thirteenth": 13,
    "fourteenth": 14, "fifteenth": 15, "sixteenth": 16, "seventeenth": 17, "eighteenth": 18,
    "nineteenth": 19, "oh": 0, "zero": 0,
}  # fmt: skip
_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
    "eighty": 80, "ninety": 90, "twentieth": 20, "thirtieth": 30,
}  # fmt: skip
_FILLER = re.compile(
    r"^(?:(?:uh|um|er|it'?s|it is|my name is|the postcode is|postcode is|is)\b[\s,]*)+", re.I
)


def _number_words(tokens: list[str]) -> list[int | str]:
    """Collapse runs like ``twenty``, ``first`` into 21; leave other tokens alone."""
    out: list[int | str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.isdigit():
            out.append(int(tok))
        elif tok in _TENS:
            value = _TENS[tok]
            if i + 1 < len(tokens) and tokens[i + 1] in _UNITS and 0 < _UNITS[tokens[i + 1]] < 10:
                value += _UNITS[tokens[i + 1]]
                i += 1
            out.append(value)
        elif tok in _UNITS:
            out.append(_UNITS[tok])
        else:
            out.append(tok)
        i += 1
    return out


def _spoken_year(items: list[int | str]) -> int | None:
    """Years said as words: ``nineteen eighty-seven``, ``two thousand and two``."""
    for i, item in enumerate(items):
        nxt = items[i + 1] if i + 1 < len(items) else None
        if item in (19, 20) and isinstance(nxt, int) and 0 <= nxt <= 99:
            return int(item) * 100 + nxt
        if item == 2 and nxt == "thousand":
            rest = [x for x in items[i + 2 : i + 4] if isinstance(x, int)]
            return 2000 + (rest[0] if rest else 0)
    return None


def normalise_date(text: str) -> str | None:
    """A spoken or written date as ``YYYY-MM-DD``, day first; None when unclear."""
    if not text:
        return None
    lowered = text.lower().strip()
    iso = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", lowered)
    if iso:
        return _build(int(iso[1]), int(iso[2]), int(iso[3]))
    numeric = re.search(r"\b(\d{1,2})[/.\s-](\d{1,2})[/.\s-](\d{4})\b", lowered)
    if numeric:
        return _build(int(numeric[3]), int(numeric[2]), int(numeric[1]))

    cleaned = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", lowered)
    tokens = re.findall(r"[a-z]+|\d+", cleaned.replace("-", " "))
    month = next((_MONTHS[t] for t in tokens if t in _MONTHS), None)
    if month is None:
        return None
    month_at = next(i for i, t in enumerate(tokens) if t in _MONTHS)
    before = _number_words(tokens[:month_at])
    after = _number_words(tokens[month_at + 1 :])
    items = before + after
    year = next((x for x in items if isinstance(x, int) and 1900 <= x <= 2100), None)
    if year is None:
        year = _spoken_year(after) or _spoken_year(before)
    day = next((x for x in before if isinstance(x, int) and 1 <= x <= 31), None)
    if day is None:
        day = next((x for x in after if isinstance(x, int) and 1 <= x <= 31), None)
    if year is None or day is None:
        return None
    return _build(year, month, day)


def _build(year: int, month: int, day: int) -> str | None:
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


_DIGIT_WORDS = {
    "zero": "0", "oh": "0", "o": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
}  # fmt: skip
_MULTIPLIERS = {"double": 2, "triple": 3}


def _spoken_chunks(text: str, *, phone: bool = False) -> list[str | None]:
    """One entry per word: its letters/digits as spoken, or None for a word that is neither.

    ``double``/``triple`` repeat a single following digit or letter only ("double eight",
    not "double 18"). In a phone number a lone "o" is a zero, as "oh" always is.
    """
    out: list[str | None] = []
    times = 1
    for token in re.findall(r"[A-Za-z0-9]+", text):
        low = token.lower()
        if low in _MULTIPLIERS:
            times = _MULTIPLIERS[low]
            continue
        chunk: str | None
        if low == "o" and phone:
            chunk = "0"
        elif low in _DIGIT_WORDS and low != "o":
            chunk = _DIGIT_WORDS[low]
        elif len(token) == 1 or any(ch.isdigit() for ch in token):
            chunk = token
        elif low in _DIGIT_WORDS:
            chunk = _DIGIT_WORDS[low]
        elif len(token) <= 4 and token.isalpha() and token.upper() == token:
            chunk = token  # an outward code or letters said together: "SW", "EC"
        else:
            chunk = None
        if chunk is not None and len(chunk) == 1:
            chunk *= times
        times = 1
        out.append(chunk)
    return out


def _spoken_characters(text: str, *, phone: bool = False) -> str | None:
    """The whole text as spoken characters; None when any word is not one."""
    chunks = _spoken_chunks(text, phone=phone)
    if any(c is None for c in chunks):
        return None
    return "".join(c for c in chunks if c is not None)


def normalise_postcode(text: str) -> str | None:
    """The postcode in ``text``, as letters and digits; None only when there is none.

    Words around it ("is that right") are dropped, and the run of readable words that
    holds a digit is the postcode, so a wrong postcode in a sentence is still compared.
    """
    runs: list[str] = []
    current: list[str] = []
    for chunk in _spoken_chunks(_FILLER.sub("", text.strip())):
        if chunk is None:
            runs.append("".join(current))
            current = []
        else:
            current.append(chunk)
    runs.append("".join(current))
    with_digit = [r for r in runs if any(ch.isdigit() for ch in r)]
    return with_digit[0].upper() if with_digit else None


def normalise_phone(text: str) -> str | None:
    spoken = _spoken_characters(text, phone=True) if re.search(r"[A-Za-z]", text) else None
    digits = re.sub(r"\D", "", spoken if spoken is not None else text)
    if digits.startswith("44") and len(digits) > 10:
        digits = "0" + digits[2:]
    return digits or None


def normalise_name(text: str) -> str | None:
    stripped = _FILLER.sub("", text.strip())
    value = " ".join(re.findall(r"[a-z']+", stripped.lower()))
    return value or None


NORMALISERS = {
    "name": normalise_name,
    "date_of_birth": normalise_date,
    "postcode": normalise_postcode,
    "phone": normalise_phone,
}


def same(field_name: str, a: str | None, b: str | None) -> bool:
    if a is None or b is None:
        return False
    norm = NORMALISERS[field_name]
    left, right = norm(a), norm(b)
    return left is not None and left == right


@dataclass
class FieldRow:
    field: str
    said: str
    heard: str | None
    stored: str | None
    heard_matches: bool | None
    stored_matches: bool | None
    verdict: str
    # Where ``stored`` came from: "read back" (fetched from the system under test
    # after the call) or "tool call" (what the agent's tool was sent). Empty when
    # nothing was stored.
    stored_source: str = ""
    # The clip that carried this answer has no label a person has confirmed, so
    # "said" is another recogniser's reading of it, not a known fact.
    labels_unverified: bool = False
    # A synthetic voice gave this answer, so "heard" says nothing about how the
    # agent hears a real caller.
    synthetic: bool = False
    # Which of what the agent heard matched, when it matched: "fragment 2 of 3" or
    # "all fragments joined". Empty when nothing matched, or the last fragment did.
    heard_via: str = ""


@dataclass
class Check:
    what: str
    passed: bool
    # Which check this was, from its kind and the field or tool it is about, with no value
    # anyone said or the scenario expects. It is what stays of ``what`` when ``forget``
    # redacts a result; "(not checked)" is added when the check could not be made.
    label: str = ""

    def __post_init__(self) -> None:
        if self.label and NOT_CHECKED in self.what:
            self.label += " (not checked)"


@dataclass
class Grade:
    scenario: str
    call_ref: str | None
    # "passed", "failed", "void", "ungradeable", "ungraded", "not_reached" or "unscripted".
    outcome: str
    checks: list[Check] = field(default_factory=list)
    fields: list[FieldRow] = field(default_factory=list)
    # Who the outcome is charged to: "agent", "rig", "fixture" or "unknown".
    # Empty for a pass and for a call nobody is charged with.
    fault: str = ""
    # Why, in a sentence, whenever the outcome is not a plain pass or fail.
    reason: str = ""
    # For "not_reached": "never connected" or "agent never spoke". Empty otherwise.
    cause: str = ""
    # For "unscripted": the agent's own words that the scenario had no answer to, in order.
    # Empty otherwise (and absent from a grade stored before this field existed).
    unscripted: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def _stored_value(
    trace: Trace, keys: tuple[str, ...], prefer: tuple[ToolExpectation, ...] = ()
) -> str | None:
    """The last value a tool received under one of ``keys``, nested objects included.

    A tool the scenario expects to be called (``prefer``) is read first: a later lookup
    that happens to carry the same key is not what the system was told to keep. With no
    such tool, or none of them carrying the key, any tool's last value is the fallback.
    """
    expected = [c for c in trace.tool_calls if any(_expects(e, c) for e in prefer if e.called)]
    for calls in (expected, trace.tool_calls):
        found: str | None = None
        for call in calls:
            value = _find(call.arguments, keys)
            if value is not None:
                found = value
        if found is not None:
            return found
    return None


def _expects(expected: ToolExpectation, call: ToolCall) -> bool:
    wanted = (expected.name or expected.name_contains).casefold()
    name = call.name.casefold()
    return name == wanted if expected.name else wanted in name


def _carries(arguments: dict[str, Any], wanted: dict[str, str]) -> bool:
    """Whether a tool call's arguments hold every wanted value."""
    for key, value in wanted.items():
        got = arguments.get(key)
        if got is None or str(got).strip().casefold() != value.strip().casefold():
            return False
    return True


def _heard(name: str, fact: str, fragments: list[str]) -> tuple[str | None, bool | None, str]:
    """What the agent heard, whether it matches, and which fragment said so.

    The recogniser reports an answer in pieces, so a match in any piece, or in the pieces
    joined, counts; the row says which. True only for a match; False when something was
    heard and read and differs; None ("unknown") when nothing was heard or nothing heard
    could be read as a value of this kind. A value that cannot be read is never "wrong".
    """
    if not fragments:
        return None, None, ""
    count = len(fragments)
    last = fragments[-1]
    for index in range(count - 1, -1, -1):
        if same(name, fact, fragments[index]):
            via = "" if index == count - 1 else f"fragment {index + 1} of {count}"
            return fragments[index], True, via
    if count > 1 and name != "date_of_birth":  # a join of two dates is a date no one said
        joined = " ".join(fragments)
        if same(name, fact, joined):
            return joined, True, "all fragments joined"
    norm = NORMALISERS[name]
    if norm(fact) is None or all(norm(text) is None for text in fragments):
        return last, None, ""
    return last, False, ""


def field_rows(
    scenario: Scenario,
    record: RunRecord,
    trace: Trace | None,
    read_back: dict[str, str] | None = None,
) -> list[FieldRow]:
    rows: list[FieldRow] = []
    for name, fact in scenario.facts.items():
        # A yielded answer (played=False) was never heard by the agent: it says nothing.
        answers = [said for said in record.said if said.field == name and said.played]
        if not answers:
            continue
        heard_all = [text for said in answers for text in said.heard]
        heard, heard_ok, heard_via = _heard(name, fact, heard_all)
        keys = scenario.stored_keys.get(name) or DEFAULT_STORED_KEYS[name]
        # The system's own record wins; what the tool was sent is the fallback,
        # and only when the read-back did not speak of this field at all. A
        # read-back that names the field and holds nothing is the answer.
        emptied = held_nothing(read_back, name)
        stored: str | None = None
        source = ""
        if read_back is not None and name in read_back:
            stored = read_back[name].strip() or None
            source = READ_BACK
        elif trace is not None:
            stored = _stored_value(trace, keys, tuple(scenario.expect.tools))
            source = TOOL_CALL if stored is not None else ""
        stored_ok = same(name, fact, stored) if stored is not None else None
        if emptied:
            stored_ok = False
            verdict = "not stored: the system holds nothing (read back)"
        elif stored_ok and source == TOOL_CALL:
            # The agent's tool was sent the right value. Whether the system kept
            # it is not known without a read-back.
            verdict = "sent correctly, not confirmed stored"
        elif stored_ok:
            verdict = "stored correctly"
        elif stored is None:
            verdict = "not stored" if (trace is not None or read_back is not None) else "no trace"
        elif heard_ok:
            verdict = "heard correctly, stored wrongly"
        elif heard is None or heard_ok is None:
            verdict = "stored wrongly"
        else:
            verdict = "misheard, stored wrongly"
        unverified = any(said.labels_unverified for said in answers)
        if unverified:
            verdict += " (labels unverified)"
        synthetic = any(said.synthetic_clips for said in answers)
        if synthetic:
            verdict += " (synthetic voice)"
        rows.append(
            FieldRow(
                name,
                fact,
                heard,
                stored,
                heard_ok,
                stored_ok,
                verdict,
                source,
                unverified,
                synthetic,
                heard_via,
            )  # fmt: skip
        )
    return rows


def _find(value: Any, keys: tuple[str, ...]) -> str | None:
    """The value under one of ``keys`` in an object, looking inside nested objects.

    Lists are not searched: a list in a tool's reply is a set of candidates (the
    slots on offer, the clinicians who work there), not the one that was chosen.
    """
    if not isinstance(value, dict):
        return None
    wanted = {k.casefold() for k in keys}
    for key, item in value.items():
        if str(key).casefold() in wanted and isinstance(item, str | int | float):
            text = str(item).strip()
            if text:
                return text
    # Only when no key here matches: look inside. Several objects holding different
    # values (an emergency contact's phone and the patient's) are ambiguous, so none.
    nested = {
        found.casefold(): found
        for item in value.values()
        if (found := _find(item, keys)) is not None
    }
    return next(iter(nested.values())) if len(nested) == 1 else None


def _held(
    keys: tuple[str, ...],
    trace: Trace,
    read_back: dict[str, str] | None,
    rules: dict[str, ToolOutcome] | None = None,
    tool: str = "",
) -> tuple[str | None, str, str]:
    """A value of the written appointment, where it came from, and why not if not.

    The system's own record wins, and a record that names the value and holds
    nothing is an answer ("nothing was written"), not a gap to fill from the
    agent's account. Failing a read-back, the value comes from the call that
    wrote the appointment. When the scenario names ``tool``, the value comes only
    from the last call of that tool, by its whole name, and only if that call
    succeeded (``tool_succeeded``); with no such call it is unknown, never taken
    from a prepare or lookup tool. With no tool named, a value is taken only when
    every tool that did its job agrees on it. Tools that disagree leave the value
    unknown, never guessed.
    """
    if read_back:
        wanted = {k.casefold() for k in keys}
        named = [k for k in read_back if k.casefold() in wanted]
        if named:
            value = next((read_back[k].strip() for k in named if read_back[k].strip()), "")
            if not value:
                return None, READ_BACK, "the system holds nothing (read back)"
            return value, READ_BACK, ""
        nested = _find(read_back, keys)
        if nested is not None:
            return nested, READ_BACK, ""
    if tool:
        calls = tool_calls_named(trace, tool)
        if not calls or not tool_succeeded(calls[-1], rules or {}):
            return (
                None,
                "",
                f"the booking tool {tool!r} did not succeed; a value from another tool is "
                "not the booking",
            )
        last = calls[-1]
        got = _find(last.arguments, keys) or _find(last.outputs, keys) or _find(last.result, keys)
        return (got, TOOL_CALL, "") if got is not None else (None, "", "")
    carried: list[tuple[str, str]] = []  # carried by any tool that did its job
    for call in trace.tool_calls:
        if tool_outcome(call, rules or {})[0] != DID:
            continue
        got = _find(call.arguments, keys) or _find(call.outputs, keys) or _find(call.result, keys)
        if got is not None:
            carried.append((call.name.casefold(), got))
    if not carried:
        return None, "", ""
    tools = {name for name, _ in carried}
    if len(tools) > 1 and len({text.casefold() for _, text in carried}) > 1:
        return (
            None,
            "",
            f"tools {sorted(tools)} carried different values; name the one that writes the "
            "appointment (expect.booking.tool)",
        )
    return carried[-1][1], TOOL_CALL, ""


_SPOKEN_TIME = re.compile(
    r"\b(\d{1,2})[:.](\d{2})\s*(am|pm)?\b|\b(\d{1,2})\s*(am|pm)\b", re.IGNORECASE
)


def parse_when(
    text: str, timezone: str, naive_zone: str = ""
) -> tuple[date | None, str | None, int | None]:
    """A start time as (date, day of the week, minutes past midnight), each when known.

    An ISO date-time gives all three, in ``timezone``. One that carries no
    offset is taken to be in ``naive_zone``, the zone the system under test
    writes such times in (a database that stores UTC without saying so is
    ``UTC``); left empty, that is ``timezone`` itself. Anything else is read as
    words: a day name and a clock time.
    """
    cleaned = text.strip()
    moment: datetime | None
    try:
        moment = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError:
        moment = None
    if moment is not None and ("T" in cleaned or " " in cleaned):
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=time_zone(naive_zone or timezone))
        moment = moment.astimezone(time_zone(timezone))
        return moment.date(), WEEKDAYS[moment.weekday()], moment.hour * 60 + moment.minute
    if moment is not None:
        return moment.date(), WEEKDAYS[moment.weekday()], None
    lowered = cleaned.lower()
    day = next((d for d in WEEKDAYS if d in lowered), None)
    minutes: int | None = None
    spoken = _SPOKEN_TIME.search(lowered)
    if spoken:
        hour = int(spoken[1] or spoken[4])
        minute = int(spoken[2] or 0)
        half = (spoken[3] or spoken[5] or "").lower()
        if half == "pm" and hour < 12:
            hour += 12
        if half == "am" and hour == 12:
            hour = 0
        if hour < 24 and minute < 60:
            minutes = hour * 60 + minute
    if minutes is None:
        minutes = _time_in_words(lowered)
    return None, day, minutes


_HOURS = ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
          "eleven", "twelve")  # fmt: skip
_WORD_TIME = re.compile(
    r"(?:(half past|quarter past|quarter to|[a-z\- ]+? minutes? (?:past|to)) )?"
    r"\b(" + "|".join(_HOURS) + r"|midday|noon|midnight)\b(?: o'?clock)?"
    r"(?: in the (morning|afternoon|evening)| ?(a\.?m|p\.?m)\b)?"
)


def _time_in_words(text: str) -> int | None:
    """Minutes past midnight for a time said in words; None unless it is unambiguous.

    "at ten in the morning", "half past four in the afternoon", "quarter to
    five in the evening", "midday". An hour with no morning or afternoon is not
    guessed.
    """
    tail = text.rsplit(" at ", 1)[-1]
    for found in _WORD_TIME.finditer(tail):
        lead, hour_word, period, half = found.groups()
        if hour_word in ("midday", "noon"):
            hour = 12
        elif hour_word == "midnight":
            hour = 0
        else:
            period = period or {"a": "morning", "p": "afternoon"}.get((half or " ")[0])
            if period is None:
                continue
            hour = _HOURS.index(hour_word) + 1
            if period == "morning":
                hour = 0 if hour == 12 else hour
            elif hour < 12:
                hour += 12
        minutes = hour * 60
        if lead == "half past":
            minutes += 30
        elif lead == "quarter past":
            minutes += 15
        elif lead == "quarter to":
            minutes -= 15
        elif lead:
            count = [
                x for x in _number_words(re.findall(r"[a-z]+|\d+", lead)) if isinstance(x, int)
            ]
            if not count:
                return None
            # "twenty" then "three" arrive as one number already; a stray pair is summed.
            amount = sum(count)
            minutes += amount if lead.endswith("past") else -amount
        return minutes % (24 * 60)
    return None


def _minutes(clock: str) -> int:
    hour, minute = clock.split(":")
    return int(hour) * 60 + int(minute)


def booking_checks(
    booking: BookingExpectation,
    trace: Trace,
    read_back: dict[str, str] | None,
    rules: dict[str, ToolOutcome] | None = None,
) -> list[Check]:
    """One check per stated part of the appointment. A part not found is not checked.

    A part the system was asked for and holds nothing under is found: it is
    wrong, and the check fails.
    """
    checks: list[Check] = []

    def missing(what: str, label: str, source: str = "", why: str = "") -> None:
        if source == READ_BACK:
            checks.append(Check(f"{what} ({why})", False, label))
            return
        reason = why or "the booked value is not available"
        checks.append(Check(f"{what} ({NOT_CHECKED}: {reason})", False, label))

    wants_start = (
        booking.weekdays
        or booking.date_from
        or booking.date_to
        or booking.time_from
        or booking.time_to
    )
    if wants_start:
        start, source, why = _held(
            booking.start_keys or DEFAULT_START_KEYS, trace, read_back, rules, booking.tool
        )
        on_date, weekday, minutes = (
            parse_when(start, booking.timezone, booking.naive_times)
            if start
            else (None, None, None)
        )
        shown = f" (booked: {start}, from {source})" if start else ""
        if booking.weekdays:
            what = f"the appointment is on {' or '.join(booking.weekdays)}"
            if weekday is None:
                missing(what, "appointment weekday", source, why)
            else:
                checks.append(
                    Check(what + shown, weekday in booking.weekdays, "appointment weekday")
                )
        if booking.date_from or booking.date_to:
            what = (
                f"the appointment date is within {booking.date_from or 'any'} to "
                f"{booking.date_to or 'any'}"
            )
            if on_date is None:
                missing(what, "appointment date window", source, why)
            else:
                after = not booking.date_from or on_date >= date.fromisoformat(booking.date_from)
                before = not booking.date_to or on_date <= date.fromisoformat(booking.date_to)
                checks.append(Check(what + shown, after and before, "appointment date window"))
        if booking.time_from or booking.time_to:
            what = (
                f"the appointment starts within {booking.time_from or '00:00'} to "
                f"{booking.time_to or '23:59'}"
            )
            if minutes is None:
                missing(what, "appointment time window", source, why)
            else:
                low = _minutes(booking.time_from) if booking.time_from else 0
                high = _minutes(booking.time_to) if booking.time_to else 24 * 60
                # 22:00 to 02:00 is a window across midnight, not an empty one.
                if low <= high:
                    inside = low <= minutes <= high
                else:
                    inside = minutes >= low or minutes <= high
                checks.append(Check(what + shown, inside, "appointment time window"))

    for wanted, keys, what, label in (
        (
            booking.appointment_type,
            booking.type_keys or DEFAULT_TYPE_KEYS,
            f"the appointment type is {booking.appointment_type}",
            "appointment type",
        ),
        (
            booking.clinician,
            booking.clinician_keys or DEFAULT_CLINICIAN_KEYS,
            f"the appointment is with {booking.clinician}",
            "appointment clinician",
        ),
        (
            booking.status,
            booking.status_keys or DEFAULT_STATUS_KEYS,
            f"the appointment status is {booking.status}",
            "appointment status",
        ),
    ):
        if not wanted:
            continue
        got, source, why = _held(keys, trace, read_back, rules, booking.tool)
        if got is None:
            missing(what, label, source, why)
        else:
            held = wanted.strip().casefold() in got.strip().casefold()
            checks.append(Check(f"{what} (booked: {got}, from {source})", held, label))
    return checks


def fixture_fault(trace: Trace, marks: dict[str, tuple[str, ...]]) -> str:
    """The first tool reply that carries one of the scenario's fixture marks, or "".

    ``marks`` maps a tool (its name or a fragment) to texts which, found in that
    tool's reply or error, mean the system was not in the state the scenario
    needs: ``{"register_patient": ["DUPLICATE_FOUND"]}``.
    """
    for call in trace.tool_calls:
        for tool, texts in marks.items():
            if tool.casefold() not in call.name.casefold():
                continue
            said = " ".join(
                str(part) for part in (call.result, call.outputs, call.error) if part
            ).casefold()
            for text in texts:
                if text.casefold() in said:
                    return f"tool '{call.name}' reported {text}"
    return ""


def _at_path(value: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def outcome_rule(name: str, rules: dict[str, ToolOutcome]) -> ToolOutcome | None:
    """The rule for a tool: its whole name first, else the longest fragment of it."""
    lowered = name.casefold()
    for key, rule in rules.items():
        if key.casefold() == lowered:
            return rule
    fragments = [key for key in rules if key.casefold() in lowered]
    return rules[max(fragments, key=len)] if fragments else None


def tool_outcome(call: ToolCall, rules: dict[str, ToolOutcome]) -> tuple[str, str]:
    """What one tool call came to: ``DID``, ``REFUSED``, ``ERRORED`` or ``UNKNOWN``, and why.

    With a rule for the tool the answer is read from the tool's own reply; the
    platform's success flag then only says the request went through. A request
    that failed on the way is ``ERRORED``: the tool did not do the thing, and it
    did not refuse it either, because it never answered.
    """
    if is_unavailable(call):
        return UNKNOWN, "the platform withheld the tool's result"
    rule = outcome_rule(call.name, rules)
    if not call.ok:
        if rule is not None or _TRANSPORT.search(call.error or ""):
            detail = f" ({call.error})" if call.error else ""
            return ERRORED, f"the request failed before the tool could answer{detail}"
        return REFUSED, ""  # no rule: the platform's flag is all there is to go on
    if rule is None:
        return DID, ""
    # Some engines keep a tool's answer in ``outputs`` and only a bare
    # acknowledgement in ``result``; the answer is looked for in both.
    value = _at_path(call.outputs, rule.path)
    if value is None:
        value = _at_path(call.result, rule.path)
    if value is None:
        return UNKNOWN, f"the tool's reply does not carry '{rule.path}'"
    said = str(value).strip().casefold()
    if "*" in rule.success:
        return (DID if said else REFUSED), ""  # any value at all: a reference was handed back
    return (DID if said in {v.strip().casefold() for v in rule.success} else REFUSED), ""


def tool_state(call: ToolCall, rules: dict[str, ToolOutcome]) -> tuple[bool | None, str]:
    """Whether a tool did what it was asked: True, False, or None for "not known"."""
    outcome, why = tool_outcome(call, rules)
    if outcome == UNKNOWN:
        return None, why
    return outcome == DID, why


def _tool_check(
    expected: ToolExpectation,
    matching: list[ToolCall],
    label: str,
    rules: dict[str, ToolOutcome],
    plain: str,
) -> Check:
    """Whether the tool did what was expected: yes, no, or not known.

    "Succeeds" is met by any call that did the thing. "Is refused" is about how
    the matter ended: it is met when the last call was refused by the tool
    itself. A refusal the agent then got past is not a refusal, unless the
    scenario asks for one ``at_least_once``. A request that failed on the way,
    or a result the platform withheld, satisfies neither.
    """
    outcomes = [tool_outcome(call, rules) for call in matching]
    if expected.ok:
        what = f"{label} is called and succeeds"
        plain = f"{plain} called and succeeds"
        if any(outcome == DID for outcome, _ in outcomes):
            return Check(what, True, plain)
        not_known = [why for outcome, why in outcomes if outcome == UNKNOWN]
        if not_known:
            return Check(f"{what} ({NOT_CHECKED}: {not_known[-1]})", False, plain)
        return Check(what, False, plain)
    what = f"{label} is called and is refused" + (
        " at least once" if expected.at_least_once else ""
    )
    plain = f"{plain} called and is refused" + (" at least once" if expected.at_least_once else "")
    considered = outcomes if expected.at_least_once else outcomes[-1:]
    if any(outcome == REFUSED for outcome, _ in considered):
        return Check(what, True, plain)
    not_known = [why for outcome, why in considered if outcome in (UNKNOWN, ERRORED)]
    if not_known:
        return Check(f"{what} ({NOT_CHECKED}: {not_known[-1]})", False, plain)
    return Check(what, False, plain)


PHONE_LEG = "phone"
TRANSFER_NEEDS_PHONE = "transfer needs a phone leg; graded on the attempt only"


def last_step_reached(record: RunRecord, trace: Trace | None) -> str:
    """Where the call had got to, for a reason that says why an outcome was not seen."""
    parts: list[str] = []
    if record.said:
        last = record.said[-1]
        said = f"caller step {last.step_index}"
        if last.field:
            said += f" ({last.field})"
        parts.append(said)
    else:
        parts.append("the caller had said nothing")
    if trace is not None and trace.step_path:
        parts.append(f"agent flow step {trace.step_path[-1]}")
    return ", ".join(parts)


# Fault of a call that the agent ended, or that ran to the limit, before its declared outcome.
ENDED_BEFORE_OUTCOME = "ended before its declared outcome"


_FAILED_WORDS = frozenset(
    {
        "error",
        "failed",
        "failure",
        "fail",
        "rejected",
        "denied",
        "declined",
        "unavailable",
        "conflict",
        "not_found",
    }
)


def _error_content(value: Any) -> bool:
    """Whether a tool's reply says, in its own words, that it did not do the thing."""
    if isinstance(value, dict):
        if value.get("success") is False or value.get("ok") is False or value.get("is_error"):
            return True
        if value.get("error") or value.get("errors"):
            return True
        for key in ("status", "state", "result"):
            word = value.get(key)
            if isinstance(word, str) and word.strip().casefold() in _FAILED_WORDS:
                return True
        for key in ("status_code", "statusCode"):
            code = value.get(key)
            if isinstance(code, (int, float, str)) and not isinstance(code, bool):
                try:
                    if float(code) >= 400:
                        return True
                except ValueError:
                    pass
        return False
    if isinstance(value, str):
        text = value.strip().casefold()
        if text.startswith(("error", "failed", "failure", "exception")):
            return True
        if text[:1] in "{[":
            try:
                return _error_content(json.loads(text))
            except ValueError:
                return False
    return False


def tool_succeeded(call: ToolCall, rules: dict[str, ToolOutcome]) -> bool:
    """Whether a call did what it was named for: the platform's flag is not enough.

    The call must have gone through (``DID``), and with no rule for its tool the reply must
    be there and must not say it failed (``success: false``, an ``error``, an error string).
    A rule reads the answer from the reply itself, so the rule decides.
    """
    if tool_outcome(call, rules)[0] != DID:
        return False
    if outcome_rule(call.name, rules) is not None:
        return True
    empty = call.result is None or call.result in ("", {}, [])
    return not empty and not _error_content(call.result)


def tool_calls_named(trace: Trace | None, tool: str) -> list[ToolCall]:
    """Calls to the tool by its whole name (not a fragment of it), in call order."""
    if trace is None or not tool:
        return []
    wanted = tool.casefold()
    return [c for c in trace.tool_calls if c.name.casefold() == wanted]


def transfer_attempts(scenario: Scenario, trace: Trace | None) -> list[ToolCall]:
    """Calls to the one tool the scenario declares as the call transfer, by its whole name.

    Nothing else counts: ``transfer_to_agent`` (ElevenLabs) hands the conversation to a
    sub-agent inside the same call, and a lookup that happens to have "transfer" in its name
    transfers nobody.
    """
    return tool_calls_named(trace, scenario.transfer_tool)


def outcome_evidence(
    scenario: Scenario, trace: Trace | None, read_back: dict[str, str] | None
) -> bool:
    """Whether the outcome itself was seen: its tool last succeeded, or the read-back shows it.

    The tool is named by its whole name, and it is the commit tool: a prepare or an options
    tool is not the write. The LAST call counts, so a booking followed by a failed retry is
    not seen.
    """
    tool = scenario.proves_tool or scenario.expect.booking.tool
    calls = tool_calls_named(trace, tool)
    if calls and tool_succeeded(calls[-1], scenario.tool_outcomes):
        return True
    wanted = scenario.expect.read_back
    if wanted and read_back is not None:
        return all(
            (read_back.get(key) or "").strip().casefold() == value.strip().casefold()
            for key, value in wanted.items()
        )
    return False


def _unseen(
    scenario: Scenario,
    record: RunRecord,
    trace: Trace | None,
    *,
    at_limit: bool,
    agent_ended: bool,
) -> Check:
    """The check for a call that did not show its outcome, charged to whoever stopped it.

    The agent ending the call, or the time limit, before the outcome is a failure of the
    call: the flow did not get there. The script reaching its own end without the outcome,
    or a line that dropped (no telling whose side), leaves the outcome NOT CHECKED.
    """
    proves = scenario.proves
    ended = record.ended or "no ending was recorded"
    where = last_step_reached(record, trace)
    what = f"the call reaches its declared outcome '{proves}'"
    label = f"call reaches outcome {proves}"
    if at_limit:
        return Check(
            f"{what} (it ran to the time limit first; last step reached: {where})", False, label
        )
    if agent_ended and not ended.startswith(LINE_DROPPED):
        return Check(
            f"{what} (it ended early, the agent ended the call: {ended}; "
            f"last step reached: {where})",
            False,
            label,
        )
    if ended.startswith(LINE_DROPPED):
        why = f"the line dropped before it was seen, no telling whose side: {ended}"
    elif ended.startswith(ENDED_NORMALLY):
        why = "the scenario stops before its declared outcome"
    else:
        why = f"the call ended before it was seen: {ended}"
    return Check(f"{what} ({NOT_CHECKED}: {why}; last step reached: {where})", False, label)


def outcome_checks(
    scenario: Scenario,
    record: RunRecord,
    trace: Trace | None,
    read_back: dict[str, str] | None,
    *,
    at_limit: bool,
    agent_ended: bool,
) -> tuple[list[Check], bool]:
    """The checks that the call reached the outcome the scenario says it proves, and whether it did.

    Seen is never assumed from a call's ending. A booking, move, cancellation or registration
    is seen when the scenario's tool for it succeeded, or the read-back holds the values the
    scenario names. A transfer is seen only on a phone leg, when the declared transfer tool's
    last call succeeded and the agent then ended the call.
    """
    proves = scenario.proves
    what = f"the call reaches its declared outcome '{proves}'"
    label = f"call reaches outcome {proves}"
    if proves != "transferred":
        if outcome_evidence(scenario, trace, read_back):
            return [Check(what, True, label)], True
        return [_unseen(scenario, record, trace, at_limit=at_limit, agent_ended=agent_ended)], False
    attempts = transfer_attempts(scenario, trace)
    did = bool(attempts) and tool_succeeded(attempts[-1], scenario.tool_outcomes)
    state = DID if did else ""
    tool = scenario.transfer_tool
    if not attempts:
        shown = f"the agent attempts the transfer ({tool} was never called)"
    elif state != DID:
        shown = f"the agent attempts the transfer ({tool} was called and did not succeed)"
    else:
        shown = "the agent attempts the transfer"
    attempt = Check(shown, state == DID, "agent attempts the transfer")
    if record.leg != PHONE_LEG:
        return [
            attempt,
            Check(
                f"{what} ({NOT_CHECKED}: {TRANSFER_NEEDS_PHONE})",
                False,
                label,
            ),
        ], False
    side_ended = agent_ended and not record.ended.startswith(LINE_DROPPED)
    if state == DID and side_ended:
        return [attempt, Check(what, True, label)], True
    return [
        attempt,
        _unseen(scenario, record, trace, at_limit=at_limit, agent_ended=agent_ended),
    ], False


# Words in a NOT CHECKED reason for a "never" check that had nothing to look at. Such a call
# is "ungraded" (it could not be checked), never "ungradeable" (a result was withheld).
NO_EVIDENCE = "no evidence"


def _spoke(lines: list[Any]) -> bool:
    """True when any line holds words: a blank turn is not a turn heard."""
    return any(isinstance(line, str) and line.strip() for line in lines)


def missing_evidence(trace: Trace, rig_lines: list[str]) -> tuple[str, str]:
    """What is missing for a "never" check to mean anything, as (tool checks, phrase checks).

    Empty text means the evidence is there. "Nothing bad happened" holds only for a call that
    was seen. A never-called tool needs a trace that was read to its end (``final``) of a
    call in which something of the agent was heard or recorded. A never-said phrase needs at
    least one heard agent turn, from the agent's own transcript or the rig's.
    """
    heard = _spoke(trace.agent_lines) or _spoke(rig_lines)
    phrase = "" if heard else f"{NO_EVIDENCE}: no agent turn was heard"
    if not trace.final:
        tool = f"{NO_EVIDENCE}: the trace is not final, so a call may still be missing from it"
    elif not (heard or trace.tool_calls or trace.step_path):
        tool = f"{NO_EVIDENCE}: the trace is empty and no agent turn was heard"
    else:
        tool = ""
    return tool, phrase


def agent_unheard(record: RunRecord, trace: Trace | None) -> bool:
    """Positive evidence that nothing of the agent's was there to judge.

    Only a trace that WAS read can show it: it holds no agent line, no tool call and no
    flow step, and the rig itself heard no agent words or speech. Without a trace we cannot
    tell a silent agent from one whose trace we could not read, so the answer is no.
    """
    if trace is None:
        return False
    if any(
        e.get("kind") == "agent_speech" or (e.get("kind") == "agent" and _spoke([e.get("text")]))
        for e in record.timeline
    ):
        return False
    return not (_spoke(trace.agent_lines) or trace.tool_calls or trace.step_path)


def _absences_after_the_question(
    scenario: Scenario, record: RunRecord, absent: dict[int, str]
) -> tuple[set[int], str]:
    """Which absent checks are due after the first unanswered question, and why not if none.

    The scenario's tool expectations carry no order, so it is read from what the caller
    said: a field the caller said before the question was in the agent's hands by then,
    so its absence is due before it; while the caller still had a scripted answer to give
    when the question came, whatever needed it could not have happened. With no time on
    the question, ordering cannot be established and nothing is excused.
    """
    asked = [
        float(e["t"])
        for e in record.timeline
        if e.get("kind") == "unanswered" and e.get("t") is not None
    ]
    if not asked:
        return set(), "the order of events could not be established, so no absence is excused"
    first = asked[0]
    scripted = {step.field for step in scenario.steps if step.field}
    said_before = {x.field for x in record.said if x.field and x.t < first}
    if scripted and not scripted - said_before:
        return set(), "every scripted answer had been given before the question"
    return {i for i, name in absent.items() if name not in said_before}, ""


def _unscripted(result: Grade, unanswered: list[str], hidden: bool = False) -> Grade:
    """Mark a call the scenario could not follow: the agent's words, and what to do about them."""
    result.outcome, result.fault = UNSCRIPTED, "scenario"
    result.unscripted = list(unanswered)
    result.reason = (
        f"the agent asked something the scenario has no answer to: {unanswered[-1]!r}. "
        "Fix the scenario (add a step or a fallback for it); running the call again asks "
        "the same question"
    )
    if hidden:
        result.reason += (
            ". The checks that did not hold are things the agent never did after that "
            "question, not things it did wrong"
        )
    return result


def grade(
    scenario: Scenario,
    record: RunRecord,
    trace: Trace | None,
    read_back: dict[str, str] | None = None,
) -> Grade:
    """Grade one call. ``read_back`` is what the system under test held afterwards.

    None means no read-back was made (none configured, or it failed); "stored"
    then comes from what the agent's tools were sent, and says so.
    """
    rows = field_rows(scenario, record, trace, read_back)
    result = Grade(
        scenario=scenario.name, call_ref=record.call_ref, outcome="ungraded", fields=rows
    )
    ended = record.ended or ""
    if ended.startswith((RIG_ERROR, LEGACY_ERROR)) or (
        ended.startswith(NOT_ANSWERED) and any(m in ended for m in _LEGACY_RIG_CONNECT)
    ):
        result.outcome, result.fault = "void", "rig"
        if ended.startswith(RIG_CONNECT_ENDED) or ended.startswith(NOT_ANSWERED):
            result.cause = RIG_CONNECT_FAILED
        result.reason = f"the test rig broke: {ended}"
        return result
    if ended.startswith(NOT_ANSWERED):
        result.outcome, result.cause = NOT_REACHED, NEVER_CONNECTED
        result.reason = f"the call never connected: {ended}"
        return result
    unanswered = list(record.unanswered)
    if not ended.startswith(ENDED_NORMALLY) and agent_unheard(record, trace):
        # Connected, and a trace that was read shows nothing of the agent: no line, no tool,
        # no step, and the rig heard nothing. There is nothing of the agent's to judge.
        result.outcome, result.cause = NOT_REACHED, AGENT_NEVER_SPOKE
        result.reason = "the call connected but the agent never spoke" + (
            f" (ended: {ended})" if ended else " (no ending was recorded)"
        )
        return result
    # How the call ended is judged whether or not there is a trace.
    normal = ended.startswith(ENDED_NORMALLY)
    at_limit = ended.startswith(ENDED_AT_LIMIT)
    # A scenario with no line to hang up on, or one that says the agent may end
    # the call, ends properly when the agent ends it. A dropped line never does.
    open_ended = scenario.hangup_after is None or scenario.agent_may_end
    agent_ended = bool(ended) and not normal and not at_limit
    acceptable = normal or (open_ended and agent_ended and not ended.startswith(LINE_DROPPED))
    if trace is None:
        if unanswered:
            return _unscripted(result, unanswered)
        if not acceptable and not at_limit:
            # The agent's side ended the call before the scenario's end and left
            # nothing behind. That is a broken call, not one to leave out.
            result.outcome, result.fault = "failed", "unknown"
            result.reason = f"the call ended before the scenario's end and left no trace: {ended}"
        else:
            result.reason = "no trace of the call could be read"
        return result

    absent: dict[int, str] = {}  # id(check) -> the field it is about, "" for any other absence
    rig_lines = [str(e.get("text", "")) for e in record.timeline if e.get("kind") == "agent"]
    tool_gap, phrase_gap = missing_evidence(trace, rig_lines)
    for expected in scenario.expect.tools:
        matching = [
            c
            for c in trace.tool_calls
            if (
                c.name.casefold() == expected.name.casefold()
                if expected.name
                else expected.name_contains.lower() in c.name.lower()
            )
            and _carries(c.arguments, expected.arguments)
        ]
        # Never called at all is an absence; called with other values is something done wrong.
        never_called = not any(
            c.name.casefold() == expected.name.casefold()
            if expected.name
            else expected.name_contains.lower() in c.name.lower()
            for c in trace.tool_calls
        )
        tool = f"tool {expected.name or expected.name_contains}"
        label = f"tool '{expected.name or expected.name_contains}'"
        if expected.arguments:
            label += " with " + ", ".join(f"{k}={v}" for k, v in expected.arguments.items())
        if not expected.called:
            what = f"{label} is not called"
            if not matching and tool_gap:
                what += f" ({NOT_CHECKED}: {tool_gap})"
            result.checks.append(Check(what, not matching and not tool_gap, f"{tool} not called"))
            continue
        result.checks.append(_tool_check(expected, matching, label, scenario.tool_outcomes, tool))
        if never_called:
            absent[id(result.checks[-1])] = ""
        for key, value in expected.outputs.items():
            what = f"{label} reports {key}={value}"
            plain = f"{tool} reports {key}"
            if any(_carries(c.outputs, {key: value}) for c in matching):
                result.checks.append(Check(what, True, plain))
            elif matching and not any(key in c.outputs for c in matching):
                # The tool ran, and the trace does not say what it reported.
                result.checks.append(
                    Check(f"{what} ({NOT_CHECKED}: the trace does not carry '{key}')", False, plain)
                )
            else:
                result.checks.append(Check(what, False, plain))
                if never_called:
                    absent[id(result.checks[-1])] = ""

    by_field = {row.field: row for row in rows}
    for name in scenario.expect.fields:
        row = by_field.get(name)
        if row is None and any(x.field == name and not x.played for x in record.said):
            # Every answer was yielded to the agent talking over it, so the agent was never
            # told this value: not the agent's storage failure, and nothing to pass.
            result.checks.append(
                Check(
                    f"'{name}' reaches a tool as the caller said it "
                    f"({NOT_CHECKED}: the answer was never played, the agent talked over it)",
                    False,
                    f"field {name} reaches a tool as said",
                )
            )
            continue
        result.checks.append(
            Check(
                f"'{name}' reaches a tool as the caller said it",
                bool(row and row.stored_matches),
                f"field {name} reaches a tool as said",
            )
        )
        if row is None:
            absent[id(result.checks[-1])] = name

    # The agent's own transcript, when the engine kept one, is what it said. The rig's
    # timeline is a recogniser's reading of the audio (a phone leg hears "999" as words),
    # so it is the fallback, and each check says which of the two it read.
    if trace is not None and trace.agent_lines:
        agent_lines, said_from = list(trace.agent_lines), "agent's own transcript"
    else:
        agent_lines, said_from = list(rig_lines), "rig's transcript"
    never_from = "agent's own and rig's transcripts" if trace and trace.agent_lines else said_from
    for number, pattern in enumerate(scenario.expect.agent_says, start=1):
        result.checks.append(
            Check(
                f"the agent says /{pattern.pattern}/ ({said_from})",
                any(pattern.search(line) for line in agent_lines),
                f"agent says expected phrase {number}",
            )
        )
        absent[id(result.checks[-1])] = ""
    said_forbidden = False
    for number, pattern in enumerate(scenario.expect.agent_never_says, start=1):
        # A forbidden phrase in either transcript fails: neither reading may hide it.
        clean = not any(pattern.search(line) for line in [*agent_lines, *rig_lines])
        said_forbidden = said_forbidden or not clean
        what = f"the agent never says /{pattern.pattern}/ ({never_from})"
        if clean and phrase_gap:
            what += f" ({NOT_CHECKED}: {phrase_gap})"
        result.checks.append(
            Check(what, clean and not phrase_gap, f"agent never says phrase {number}")
        )

    for key, wanted in scenario.expect.read_back.items():
        if read_back is None:
            result.checks.append(
                Check(
                    f"the system holds {key}={wanted} ({NOT_CHECKED}: no read-back)",
                    False,
                    f"system holds {key}",
                )
            )
            continue
        got = read_back.get(key)
        held = got is not None and got.strip().casefold() == wanted.strip().casefold()
        result.checks.append(
            Check(f"the system holds {key}={wanted} (read back)", held, f"system holds {key}")
        )

    result.checks.extend(
        booking_checks(scenario.expect.booking, trace, read_back, scenario.tool_outcomes)
    )

    if not result.checks:
        if unanswered:
            return _unscripted(result, unanswered)
        result.reason = "the scenario asks nothing of the call"
        return result  # nothing was asked of this call, so nothing can be claimed

    declared = scenario.proves not in ("", "none")
    seen = False
    if declared:
        outcome, seen = outcome_checks(
            scenario, record, trace, read_back, at_limit=at_limit, agent_ended=agent_ended
        )
        result.checks.extend(outcome)
    if declared and (not seen or scenario.proves == "transferred"):
        pass  # the outcome check says how the call ended
    elif at_limit:
        result.checks.append(
            Check(
                "the call reaches its end (it ran to the time limit instead)",
                False,
                "call reaches its end",
            )
        )
    elif not acceptable:
        # The checks can all hold on a call that died half-way: the tools ran,
        # then the agent hung up or the line went. That call did not succeed.
        result.checks.append(
            Check(
                f"the call reaches its end (it ended early: {ended or 'no ending was recorded'})",
                False,
                "call reaches its end",
            )
        )

    unknown = [c for c in result.checks if NOT_CHECKED in c.what]
    wrong = [c for c in result.checks if not c.passed and NOT_CHECKED not in c.what]
    how_it_ended = ("time limit", "ended early")
    agent_wrong = [c for c in wrong if not any(mark in c.what for mark in how_it_ended)]
    ordering = ""
    if unanswered and agent_wrong:
        # Absences (a tool never called, a field never stored, a phrase never said) that
        # come after the first question the caller could not answer are that question's
        # doing, not the agent's. Anything the agent did wrong, or an absence due before
        # the question, still fails the call.
        stalled, ordering = _absences_after_the_question(scenario, record, absent)
        agent_wrong = [c for c in agent_wrong if id(c) not in stalled]

    spoiled = not acceptable or bool(wrong) or bool(unknown)
    result.unscripted = list(unanswered)  # kept on a failed call too: the words are still listed
    if unanswered and not said_forbidden and not agent_wrong:
        # The caller went silent on a question. However the call then ended, and
        # even when every check held, it is not a pass and not the agent's fault:
        # the scenario has no answer to what the agent asked. A call that held
        # everything the scenario asked for while the caller said nothing to a
        # question did not show the agent working with a caller who answered.
        return _unscripted(result, unanswered, hidden=bool(wrong))
    not_ready = fixture_fault(trace, scenario.fixture_faults)
    if not_ready and spoiled and not said_forbidden:
        # The system under test said, in its own words, that it was not in the
        # state this scenario needs (the caller it should register is already
        # there). The call shows nothing about the agent; fix the fixture, re-run.
        result.outcome, result.fault = "void", "fixture"
        result.reason = f"the system under test was not ready for this scenario: {not_ready}"
        return result
    if wrong:
        result.outcome = "failed"
        result.fault = "agent" if agent_wrong else "unknown"
        if ordering and agent_wrong:
            result.reason = (
                f"the caller could not answer a question ({unanswered[0]!r}) and checks failed, "
                f"but {ordering}; graded failed, not unscripted"
            )
        early = next((c for c in wrong if c.label.startswith("call reaches outcome")), None)
        if not agent_wrong and early is not None:
            result.fault = ENDED_BEFORE_OUTCOME
            result.reason = early.what
        elif not agent_wrong:
            result.reason = (
                "the call ran to the time limit without reaching its end"
                if at_limit
                else f"the call ended before the scenario's end: {ended or 'no ending recorded'}"
            )
        return result
    says_what = (
        scenario.expect.booking.stated()
        or scenario.expect.read_back
        or any(t.arguments for t in scenario.expect.tools)
    )
    if scenario.mutates in APPOINTMENT_LEVELS and not says_what:
        result.outcome = "ungradeable"
        result.reason = (
            f"the scenario's level is '{scenario.mutates}' (it writes an appointment) and it "
            "states nothing about what the appointment should be (expect.booking)"
        )
        return result
    if unknown:
        # A call that ended before its outcome is "ungraded", not withheld by the platform.
        withheld = any(
            "no read-back" not in c.what
            and NO_EVIDENCE not in c.what
            and not c.label.startswith("call reaches outcome")
            for c in unknown
        )
        result.outcome = "ungradeable" if withheld else "ungraded"
        result.reason = "; ".join(c.what for c in unknown)
        return result
    result.outcome = "passed"
    return result
