"""The dial guard: what is checked is exactly what is dialled.

``is_allowed`` used to compare digits only while the raw string was sent, so a
string that merely contained the listed digits (a SIP address, trailing text)
passed the check and was dialled as written. Every string below got through.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from synthiq_caller.legs.fake_twilio import FakeTwilio
from synthiq_caller.legs.twilio_media import NumberNotAllowed, PhoneConfig, TwilioMediaLeg
from synthiq_caller.numbers import is_allowed, is_e164
from synthiq_caller.phone_batch import checked_target
from synthiq_caller.phone_server import main as phone_main

LISTED = "+441111111111"
FROM = "+442222222222"
ENV = {"TWILIO_ACCOUNT_SID": "AC1", "TWILIO_AUTH_TOKEN": "t"}  # noqa: S105 - test values

BYPASSES = [
    "sip:+441111111111@other.example",
    "sips:+441111111111@other.example",
    "client:441111111111",
    "+441111111111abc",
    "+441111111111\n",
    "+441111111111 ",
    " +441111111111",
    "\t+441111111111",
    "441111111111",
    "00441111111111",
    "+44 1111 111111",
    "+44-1111-111111",
    "+441111111111,+449999999999",
    "+441111111111;ext=1",
    "+４４１１１１１１１１１１",  # fullwidth digits
    "+٤٤١١١١١١١١١١١",  # Arabic-Indic digits
    "01111111111",
    "",
]


@pytest.mark.parametrize("number", BYPASSES)
def test_no_string_but_the_listed_one_is_allowed(number: str) -> None:
    assert not is_allowed(number, (LISTED,))
    assert not is_e164(number)


def test_the_listed_string_is_allowed_and_a_listed_entry_may_be_spaced() -> None:
    assert is_allowed(LISTED, (LISTED,))
    assert is_allowed(LISTED, ("+44 1111 111111",))
    assert is_e164(LISTED)
    assert not is_allowed(LISTED, ())


def test_an_entry_that_is_not_a_full_number_permits_nothing() -> None:
    # An entry the operator wrote loosely is not turned into permission for a
    # string that merely contains it.
    for entry in ("sip:+441111111111@other.example", "441111111111", "00441111111111", ""):
        assert not is_allowed(LISTED, (entry,))
        assert not is_allowed(entry, (entry,))


@pytest.mark.parametrize("number", [b for b in BYPASSES if b])
def test_the_batch_refuses_each_bypass_as_to(number: str) -> None:
    with pytest.raises(SystemExit, match="not written as"):
        checked_target(number, LISTED, {})


@pytest.mark.parametrize("number", [b for b in BYPASSES if b])
async def test_the_leg_never_sends_a_bypass_to_the_carrier(number: str) -> None:
    fake = FakeTwilio(agent_lines=[0.2])
    leg = TwilioMediaLeg(
        PhoneConfig(
            to_number=number,
            from_number=FROM,
            public_url="http://127.0.0.1:1",
            listen_host="127.0.0.1",
            listen_port=0,
            allowed_to=(LISTED,),
        ),
        fake,
        auth_token="t",  # noqa: S106
    )
    with pytest.raises(NumberNotAllowed):
        await leg.connect()
    assert fake.created == []


@pytest.mark.parametrize("from_number", ["sip:+442222222222@other.example", "442222222222", ""])
async def test_the_leg_refuses_a_caller_number_that_is_not_strict(from_number: str) -> None:
    fake = FakeTwilio(agent_lines=[0.2])
    leg = TwilioMediaLeg(
        PhoneConfig(
            to_number=LISTED,
            from_number=from_number,
            public_url="http://127.0.0.1:1",
            listen_host="127.0.0.1",
            listen_port=0,
            allowed_to=(LISTED,),
        ),
        fake,
        auth_token="t",  # noqa: S106
    )
    with pytest.raises(NumberNotAllowed, match="caller number"):
        await leg.connect()
    assert fake.created == []


@pytest.mark.parametrize("allowed", [None, ()])
async def test_a_leg_with_no_list_dials_nothing(allowed: tuple[str, ...] | None) -> None:
    fake = FakeTwilio(agent_lines=[0.2])
    leg = TwilioMediaLeg(
        PhoneConfig(
            to_number=LISTED,
            from_number=FROM,
            public_url="http://127.0.0.1:1",
            listen_host="127.0.0.1",
            listen_port=0,
            allowed_to=allowed,
        ),
        fake,
        auth_token="t",  # noqa: S106
    )
    with pytest.raises(NumberNotAllowed, match="not on the list"):
        await leg.connect()
    assert fake.created == []


async def test_a_dry_run_leg_needs_no_list_but_still_strict_numbers() -> None:
    fake = FakeTwilio(agent_lines=[0.2])
    leg = TwilioMediaLeg(
        PhoneConfig(
            to_number="sip:+441111111111@other.example",
            from_number=FROM,
            public_url="http://127.0.0.1:1",
            listen_host="127.0.0.1",
            listen_port=0,
            dry_run=True,
        ),
        fake,
        auth_token="t",  # noqa: S106
    )
    with pytest.raises(NumberNotAllowed, match="not written as"):
        await leg.connect()
    assert fake.created == []


def single_call_arguments(tmp_path: Path, to: str, from_number: str = FROM) -> list[str]:
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"name": "x", "steps": [{"when": "help", "clips": ["a.wav"]}]}))
    clips = tmp_path / "clips"
    clips.mkdir(exist_ok=True)
    return [
        "--scenario", str(scenario), "--clips", str(clips), "--out", str(tmp_path / "r"),
        "--from", from_number, "--to", to, "--public-url", "https://caller.example.com",
        "--allowed-numbers", LISTED,
    ]  # fmt: skip


@pytest.mark.parametrize("number", [b for b in BYPASSES if b])
def test_the_single_call_command_refuses_each_bypass_as_to(
    tmp_path: Path, number: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        phone_main(single_call_arguments(tmp_path, number), env=ENV)
    assert stopped.value.code == 2
    assert "--to" in capsys.readouterr().err
    assert not (tmp_path / "r").exists()


@pytest.mark.parametrize("number", ["sip:+442222222222@other.example", "442222222222"])
def test_the_single_call_command_refuses_a_bad_from(
    tmp_path: Path, number: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        phone_main(single_call_arguments(tmp_path, LISTED, number), env=ENV)
    assert stopped.value.code == 2
    assert "--from" in capsys.readouterr().err
    assert not (tmp_path / "r").exists()
