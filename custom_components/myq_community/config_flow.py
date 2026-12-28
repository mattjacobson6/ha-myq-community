"""Config flow for myQ Community."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.core import callback
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.helpers.httpx_client import get_async_client

from .const import (
    CONF_EMAIL,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
)
from .myqcommunity import (
    AuthSession,
    MyQAuthError,
    MyQOtpError,
    MyQRequestError,
    PendingMfa,
    Token,
)

_LOGGER = logging.getLogger(__name__)


class MyQCommunityConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle the myQ Community config flow."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._auth: AuthSession | None = None
        self._pending: PendingMfa | None = None  # between steps
        self._email: str = ""
        self._step_error: str | None = None  # why the sign-in started over

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for credentials and start the login."""
        errors: dict[str, str] = {}
        if user_input is None and self._step_error:
            errors["base"], self._step_error = self._step_error, None
        if user_input is not None:
            self._email = user_input[CONF_EMAIL].strip()
            await self.async_set_unique_id(self._email.lower())
            if self.source == SOURCE_REAUTH:
                # Entries made by the unpatched version have no unique ID.
                if self._get_reauth_entry().data.get(CONF_EMAIL, "").lower() != self.unique_id:
                    return self.async_abort(reason="wrong_account")
            else:
                self._abort_if_unique_id_configured()
            await self._discard_pending()
            auth = AuthSession(http=get_async_client(self.hass))
            try:
                result = await auth.start_login(
                    user_input[CONF_EMAIL], user_input[CONF_PASSWORD]
                )
            except MyQAuthError:
                errors["base"] = "invalid_auth"
            except MyQRequestError as err:
                errors["base"] = "cannot_connect"
                _LOGGER.warning("Could not reach myQ Community to sign in: %s", err)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error contacting myQ Community")
                errors["base"] = "cannot_connect"
            else:
                if isinstance(result, Token):
                    return self._finish(result)
                self._auth = auth
                self._pending = result
                return await self.async_step_mfa()

        schema = vol.Schema(
            {
                vol.Required(CONF_EMAIL, default=self._email or ""): str,
                vol.Required(CONF_PASSWORD): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_mfa(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the one-time code sent by SMS or email."""
        errors: dict[str, str] = {}
        description_placeholders = {"destination": self._mfa_destination()}
        if user_input is not None:
            assert self._auth is not None and self._pending is not None
            try:
                token = await self._auth.finish_login(
                    self._pending, user_input["code"]
                )
            except MyQOtpError:
                errors["base"] = "invalid_code"
            except Exception as err:  # noqa: BLE001
                # This sign-in is over (its connection is
                # closed), so start again rather than ask for the code forever.
                _LOGGER.warning("myQ sign-in stopped at the code step: %s", err)
                await self._discard_pending()
                self._step_error = "login_expired"
                return await self.async_step_user()
            else:
                self._pending = None
                return self._finish(token)

        schema = vol.Schema({vol.Required("code"): str})
        return self.async_show_form(
            step_id="mfa",
            data_schema=schema,
            errors=errors,
            description_placeholders=description_placeholders,
        )

    def _mfa_destination(self) -> str:
        """Describe where the OTP was sent, if known."""
        challenge = self._pending.challenge if self._pending else None
        if challenge is None:
            return "your phone or email"
        if challenge.method == "email":
            return challenge.masked_email or "your email"
        return challenge.masked_phone or "your phone"

    async def _discard_pending(self) -> None:
        """Close a sign-in that is waiting for its code."""
        if self._pending is not None:
            pending, self._pending = self._pending, None
            await pending.aclose()

    @callback
    def async_remove(self) -> None:
        """Close the sign-in if the dialog is dismissed."""
        if self._pending is not None:
            self.hass.async_create_task(self._discard_pending())

    def _finish(self, token: Token) -> ConfigFlowResult:
        """Store the token and create (or update) the entry."""
        data = {CONF_EMAIL: self._email, "token": token.to_dict()}
        if self.source == SOURCE_REAUTH:
            # Reload, so the new login is used right away.
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(),
                unique_id=self.unique_id,
                data=data,
                reason="reauth_successful",
            )
        return self.async_create_entry(title=f"myQ Community ({self._email})", data=data)

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """Start re-authentication when the refresh token stops working."""
        self._email = entry_data.get(CONF_EMAIL, "")
        return await self.async_step_user()

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> MyQCommunityOptionsFlow:
        """Get the options flow."""
        return MyQCommunityOptionsFlow()


class MyQCommunityOptionsFlow(config_entries.OptionsFlowWithReload):
    """Options flow to adjust the polling interval; reloads when it changes."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current = self.config_entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
        )
        schema = vol.Schema(
            {
                vol.Required(CONF_SCAN_INTERVAL, default=current): vol.All(
                    vol.Coerce(int),
                    vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL),
                )
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)


