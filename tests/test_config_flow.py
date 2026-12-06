"""Config flow tests that need Home Assistant installed (skipped otherwise)."""

from __future__ import annotations

import base64
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

try:
    from homeassistant import config_entries
    from homeassistant.data_entry_flow import AbortFlow
except ImportError:  # pragma: no cover - isolated client test environment
    config_entries = None

if config_entries is not None:
    sys.path.insert(0, str(Path(__file__).parents[1]))
    from custom_components.meural import config_flow, netgear_auth


def _jwt(claims: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{body}.signature"


def _result(**kwargs) -> "netgear_auth.AuthResult":
    values = {
        "access_token": "access",
        "refresh_token": "refresh",
        "expires_at": 1.0,
        "trust_id": "trust",
    }
    return netgear_auth.AuthResult(**{**values, **kwargs})


def _flow(source: str, existing_unique_ids: list[str]) -> "config_flow.ConfigFlow":
    """Build a flow with Home Assistant's entry bookkeeping stubbed out."""
    flow = config_flow.ConfigFlow()
    flow.hass = MagicMock()
    flow.context = {"source": source}
    entries = [MagicMock(unique_id=unique_id) for unique_id in existing_unique_ids]
    flow._async_current_entries = MagicMock(return_value=entries)
    flow._get_reauth_entry = MagicMock(return_value=entries[0] if entries else None)
    flow.hass.config_entries.async_entry_for_domain_unique_id = MagicMock(
        side_effect=lambda domain, unique_id: next(
            (entry for entry in entries if entry.unique_id == unique_id), None
        )
    )

    async def set_unique_id(unique_id, **kwargs):
        flow.context["unique_id"] = unique_id

    flow.async_set_unique_id = set_unique_id
    flow.async_update_reload_and_abort = MagicMock(return_value={"type": "abort"})
    return flow


@unittest.skipIf(config_entries is None, "Home Assistant is not installed")
class FinishAuthenticationTest(unittest.IsolatedAsyncioTestCase):
    """Which account a completed sign-in is filed under."""

    async def test_new_account_creates_entry(self) -> None:
        flow = _flow(config_entries.SOURCE_USER, [])
        flow._email = "user@example.com"

        result = await flow._finish_authentication(_result())

        self.assertEqual("create_entry", result["type"])
        self.assertEqual("user@example.com", result["title"])
        self.assertNotIn("password", result["data"])

    async def test_same_account_in_other_case_is_already_configured(self) -> None:
        flow = _flow(config_entries.SOURCE_USER, ["User@Example.com"])
        flow._email = "user@example.COM "

        with self.assertRaises(AbortFlow) as raised:
            await flow._finish_authentication(_result())

        self.assertEqual("already_configured", raised.exception.reason)

    async def test_reauth_accepts_same_email_in_other_case(self) -> None:
        flow = _flow(config_entries.SOURCE_REAUTH, ["User@Example.com"])
        flow._email = "user@example.com"

        await flow._finish_authentication(_result())

        flow.async_update_reload_and_abort.assert_called_once()
        data = flow.async_update_reload_and_abort.call_args.kwargs["data"]
        self.assertEqual("User@Example.com", data["email"])

    async def test_reauth_rejects_other_account(self) -> None:
        flow = _flow(config_entries.SOURCE_REAUTH, ["user@example.com"])
        flow._email = "someone-else@example.com"

        with self.assertRaises(AbortFlow) as raised:
            await flow._finish_authentication(_result())

        self.assertEqual("wrong_account", raised.exception.reason)
        flow.async_update_reload_and_abort.assert_not_called()


@unittest.skipIf(config_entries is None, "Home Assistant is not installed")
class MobileFinishTest(unittest.IsolatedAsyncioTestCase):
    """The mobile sign-in result cannot be filed under a different account."""

    async def _finish(self, typed_email: str, result) -> tuple:
        flow = _flow(config_entries.SOURCE_REAUTH, ["user@example.com"])
        flow._email = typed_email
        flow._mobile_cognito_access_token = "x" * 120
        flow._mobile_trust_id = "trust"
        authenticator = MagicMock()
        authenticator.exchange_cognito_token = AsyncMock(return_value=result)
        with (
            patch.object(config_flow, "async_get_clientsession"),
            patch.object(
                config_flow.netgear_auth,
                "NetgearAuthenticator",
                return_value=authenticator,
            ),
        ):
            return flow, await self._run(flow)

    @staticmethod
    async def _run(flow):
        try:
            return await flow.async_step_mobile_finish()
        except AbortFlow as err:
            return err

    async def test_token_naming_other_account_is_rejected(self) -> None:
        result = _result(id_token=_jwt({"email": "attacker@example.com"}))

        flow, outcome = await self._finish("user@example.com", result)

        self.assertIsInstance(outcome, AbortFlow)
        self.assertEqual("wrong_account", outcome.reason)
        flow.async_update_reload_and_abort.assert_not_called()

    async def test_token_naming_same_account_is_accepted(self) -> None:
        result = _result(id_token=_jwt({"email": "User@Example.com"}))

        flow, _ = await self._finish("user@example.com", result)

        flow.async_update_reload_and_abort.assert_called_once()

    async def test_tokens_without_email_fall_back_to_typed_email(self) -> None:
        flow, _ = await self._finish("user@example.com", _result())

        flow.async_update_reload_and_abort.assert_called_once()

    async def test_abort_is_not_reported_as_unexpected_error(self) -> None:
        result = _result(id_token=_jwt({"email": "attacker@example.com"}))

        _, outcome = await self._finish("user@example.com", result)

        # An "unknown" form error would come back as a dict, not an abort.
        self.assertNotIsInstance(outcome, dict)


@unittest.skipIf(config_entries is None, "Home Assistant is not installed")
class ChallengeRetryTest(unittest.IsolatedAsyncioTestCase):
    """A rejected code can be retried once, then sign-in starts over."""

    async def test_second_rejected_code_ends_the_flow(self) -> None:
        flow = _flow(config_entries.SOURCE_USER, [])
        flow._email = "user@example.com"
        flow._pending_challenge = netgear_auth.PendingChallenge(
            username="user@example.com",
            session="session",
            name="EMAIL_OTP",
            parameters={},
            attempt=1,
            trust_id="trust",
        )
        flow._authenticator = MagicMock()
        flow._authenticator.complete_challenge = AsyncMock(
            side_effect=netgear_auth.InvalidChallenge("bad code")
        )

        first = await flow.async_step_challenge({"verification_code": "111111"})
        second = await flow.async_step_challenge({"verification_code": "222222"})

        self.assertEqual("form", first["type"])
        self.assertEqual({"base": "invalid_code"}, first["errors"])
        self.assertEqual("abort", second["type"])
        self.assertEqual("challenge_expired", second["reason"])

    async def test_account_action_required_ends_the_flow(self) -> None:
        flow = _flow(config_entries.SOURCE_USER, [])
        authenticator = MagicMock()
        authenticator.authenticate = AsyncMock(
            side_effect=netgear_auth.AccountActionRequired("new password")
        )
        with (
            patch.object(config_flow, "async_get_clientsession"),
            patch.object(
                config_flow.netgear_auth,
                "NetgearAuthenticator",
                return_value=authenticator,
            ),
        ):
            result = await flow.async_step_password_login(
                {"email": "user@example.com", "password": "secret"}
            )

        self.assertEqual("abort", result["type"])
        self.assertEqual("account_action_required", result["reason"])


if __name__ == "__main__":
    unittest.main()
