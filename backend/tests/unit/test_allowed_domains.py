"""An agent's embed allow-list is validated when it is saved."""

import pytest
from pydantic import ValidationError

from app.api.agents import UpdateEmbedSettingsRequest
from app.core.allowed_domains import MAX_ALLOWED_DOMAINS, normalize_allowed_domains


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
    with pytest.raises(ValidationError) as exc:
        UpdateEmbedSettingsRequest(allowed_domains=[bad])
    assert "Allowed domain" in str(exc.value)


def test_save_normalises_and_dedupes() -> None:
    request = UpdateEmbedSettingsRequest(
        allowed_domains=[
            "Shop.Example.COM",
            " shop.example.com ",
            "*.Example.com",
            "bücher.example",
        ]
    )
    assert request.allowed_domains == ["shop.example.com", "*.example.com", "xn--bcher-kva.example"]


def test_unset_stays_unset() -> None:
    assert UpdateEmbedSettingsRequest().allowed_domains is None
    assert UpdateEmbedSettingsRequest(allowed_domains=[]).allowed_domains == []


def test_count_is_capped() -> None:
    too_many = [f"h{i}.example.com" for i in range(MAX_ALLOWED_DOMAINS + 1)]
    with pytest.raises(ValueError, match="At most"):
        normalize_allowed_domains(too_many)
