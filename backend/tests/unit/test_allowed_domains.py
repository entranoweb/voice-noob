"""An agent's embed allow-list is validated when it is saved."""

import pytest

from app.api.agents import UpdateEmbedSettingsRequest
from app.core.allowed_domains import (
    MAX_ALLOWED_DOMAINS,
    merge_allowed_domains,
    normalize_allowed_domains,
)


@pytest.mark.parametrize(
    "bad",
    [
        "https://x.example/path",
        "https://x.example",
        "x.example/path",
        "x.example:8443",
        "*",
        "*.com",
        "a.*.example.com",
        "",
        "   ",
        "bad host.example",
        "-bad.example",
        "exa_mple.com",
    ],
)
def test_save_rejects_entry_that_is_not_a_host(bad: str) -> None:
    with pytest.raises(ValueError, match="Allowed domain"):
        merge_allowed_domains([bad], [])


def test_save_normalises_and_dedupes() -> None:
    assert merge_allowed_domains(
        ["Shop.Example.COM", " shop.example.com ", "*.Example.com", "bücher.example"], []
    ) == ["shop.example.com", "*.example.com", "xn--bcher-kva.example"]


def test_unset_stays_unset() -> None:
    assert UpdateEmbedSettingsRequest().allowed_domains is None
    assert UpdateEmbedSettingsRequest(allowed_domains=[]).allowed_domains == []


def test_count_is_capped() -> None:
    too_many = [f"h{i}.example.com" for i in range(MAX_ALLOWED_DOMAINS + 1)]
    with pytest.raises(ValueError, match="At most"):
        normalize_allowed_domains(too_many)


def test_stored_entries_are_kept_even_if_invalid_new_ones_are_not() -> None:
    stored = ["https://old.example/x", "ok.example.com"]
    assert merge_allowed_domains(["ok.example.com"], stored) == ["ok.example.com"]
    assert merge_allowed_domains(["https://old.example/x"], stored) == ["https://old.example/x"]
    with pytest.raises(ValueError, match="Allowed domain"):
        merge_allowed_domains(["https://old.example/x", "https://new.example/y"], stored)


def test_legacy_list_over_the_cap_can_shrink_but_not_grow() -> None:
    stored = [f"h{i}.example.com" for i in range(MAX_ALLOWED_DOMAINS + 5)]
    assert len(merge_allowed_domains(stored[:-1], stored)) == MAX_ALLOWED_DOMAINS + 4
    with pytest.raises(ValueError, match="At most"):
        merge_allowed_domains([*stored, "new.example.com"], stored)
