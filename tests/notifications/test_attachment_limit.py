"""The attachment limit follows the provider: Brevo rejects attachments of 4 MB or more."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from app.core.config import BREVO_MAX_ATTACHMENT_BYTES, Settings


def brevo(settings: Settings, **overrides: object) -> Settings:
    values: dict[str, object] = {"EMAIL_PROVIDER": "brevo", "EMAIL_API_KEY": SecretStr("xkeysib-test")}
    values.update(overrides)
    return settings.model_copy(update=values)


def test_brevo_stays_below_its_own_4_mb_limit() -> None:
    assert BREVO_MAX_ATTACHMENT_BYTES < 4 * 1024 * 1024


def test_the_default_limit_is_capped_for_brevo(settings: Settings) -> None:
    assert settings.EMAIL_MAX_ATTACHMENT_BYTES == 10_485_760
    assert brevo(settings).email_attachment_limit_bytes == BREVO_MAX_ATTACHMENT_BYTES


def test_a_lower_configured_limit_is_kept_for_brevo(settings: Settings) -> None:
    assert brevo(settings, EMAIL_MAX_ATTACHMENT_BYTES=1_000_000).email_attachment_limit_bytes == 1_000_000


@pytest.mark.parametrize("provider", ["smtp"])
def test_other_providers_use_the_configured_limit(settings: Settings, provider: str) -> None:
    configured = settings.model_copy(update={"EMAIL_PROVIDER": provider})
    assert configured.email_attachment_limit_bytes == configured.EMAIL_MAX_ATTACHMENT_BYTES
