"""Config flow for Synology Tasks integration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant import config_entries
from homeassistant.components.synology_dsm.const import DOMAIN as SYNOLOGY_DOMAIN
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr

from .const import (
    CONF_OTP_CODE,
    CONFIG_DEVICE_ID,
    CONFIG_DEVICE_IDENTIFIERS,
    CONFIG_DEVICE_MANUFACTURER,
    CONFIG_DEVICE_MODEL,
    CONFIG_DEVICE_NAME,
    CONFIG_DEVICE_SW_VERSION,
    CONFIG_DSM_ENTRY_ID,
    DOMAIN,
    REASON_INVALID_DSM_ENTRY,
    REASON_INVALID_OTP_CODE,
    REASON_NO_DSM_INSTANCES,
    REASON_UNKNOWN,
    STEP_OTP,
    STEP_REAUTH_CONFIRM,
    STEP_USER,
)
from .synology import SynologyDSM, SynologyOTPRequiredError

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.data_entry_flow import FlowResult

_LOGGER = logging.getLogger(__name__)


def _get_dsm_entry(hass: HomeAssistant, dsm_entry_id: str) -> ConfigEntry:
    """Get the synology_dsm config entry by id, raising if invalid."""
    if (
        not (
            dsm_entry := next(
                (
                    entry
                    for entry in hass.config_entries.async_entries(SYNOLOGY_DOMAIN)
                    if entry.entry_id == dsm_entry_id
                ),
                None,
            )
        )
        or not dsm_entry.state.recoverable
    ):
        raise InvalidDSMEntryError
    return dsm_entry


class SynologyTasksConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Synology Tasks."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._data: dict[str, Any] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure the initial Synology Tasks integration."""
        # Only configure against Synology DSM instances that are setup
        # through the Home Assistant Core Synology DSM integration.
        dsm_entries = {
            entry.entry_id: entry.title
            for entry in self.hass.config_entries.async_entries(SYNOLOGY_DOMAIN)
            if entry.state.recoverable
        }

        if not dsm_entries:
            # No Synology DSM instances configured through the Home Assistant
            # Core Synology DSM integration, abort.
            return self.async_abort(reason=REASON_NO_DSM_INSTANCES)

        # Get the user to select a pre-configured Synology DSM instance.
        if user_input is None:
            return self.async_show_form(
                step_id=STEP_USER,
                data_schema=self.add_suggested_values_to_schema(
                    config_entries.vol.Schema(
                        {
                            config_entries.vol.Required(
                                CONFIG_DSM_ENTRY_ID
                            ): config_entries.vol.In(dsm_entries),
                        }
                    ),
                    user_input or {},
                ),
            )

        try:
            dsm_entry = _get_dsm_entry(self.hass, user_input[CONFIG_DSM_ENTRY_ID])
        except InvalidDSMEntryError as err:
            return self.async_abort(reason=err.reason)

        await self.async_set_unique_id(user_input[CONFIG_DSM_ENTRY_ID])
        self._abort_if_unique_id_configured()

        self._data = {**user_input, **_dsm_device_info(self.hass, user_input)}

        # DSM 2FA accounts reject a device_id-less login with an OTP-required
        # error; probe for that up front so we only ask for an OTP code when
        # the account actually needs one.
        try:
            await SynologyDSM(self.hass, dsm_entry).async_test_login()
        except SynologyOTPRequiredError:
            return await self.async_step_otp()
        except Exception:
            _LOGGER.exception("Unexpected error during config flow")
            return self.async_abort(reason=REASON_UNKNOWN)

        return self._async_create_entry(dsm_entry.title)

    async def async_step_otp(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Complete DSM's 2-step verification and obtain a device_id."""
        errors: dict[str, str] = {}

        if user_input is not None:
            dsm_entry = _get_dsm_entry(self.hass, self._data[CONFIG_DSM_ENTRY_ID])
            api = SynologyDSM(self.hass, dsm_entry)
            try:
                device_id = await api.async_login_with_otp(user_input[CONF_OTP_CODE])
            except SynologyOTPRequiredError:
                errors["base"] = REASON_INVALID_OTP_CODE
            except Exception:
                _LOGGER.exception("Unexpected error during OTP verification")
                errors["base"] = REASON_UNKNOWN
            else:
                self._data[CONFIG_DEVICE_ID] = device_id
                return self._async_create_entry(dsm_entry.title)

        return self.async_show_form(
            step_id=STEP_OTP,
            data_schema=config_entries.vol.Schema(
                {config_entries.vol.Required(CONF_OTP_CODE): str}
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> FlowResult:
        """Handle reauth when DSM no longer trusts our device_id."""
        self._data = dict(entry_data)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask for a fresh OTP code to re-establish a trusted device_id."""
        errors: dict[str, str] = {}

        if user_input is not None:
            reauth_entry = self._get_reauth_entry()
            dsm_entry = _get_dsm_entry(self.hass, self._data[CONFIG_DSM_ENTRY_ID])
            api = SynologyDSM(self.hass, dsm_entry)
            try:
                device_id = await api.async_login_with_otp(user_input[CONF_OTP_CODE])
            except SynologyOTPRequiredError:
                errors["base"] = REASON_INVALID_OTP_CODE
            except Exception:
                _LOGGER.exception("Unexpected error during reauth")
                errors["base"] = REASON_UNKNOWN
            else:
                return self.async_update_reload_and_abort(
                    reauth_entry,
                    data={**reauth_entry.data, CONFIG_DEVICE_ID: device_id},
                )

        return self.async_show_form(
            step_id=STEP_REAUTH_CONFIRM,
            data_schema=config_entries.vol.Schema(
                {config_entries.vol.Required(CONF_OTP_CODE): str}
            ),
            errors=errors,
        )

    def _async_create_entry(self, title: str) -> FlowResult:
        """Create the config entry for the Synology Tasks integration."""
        return self.async_create_entry(title=title, data=self._data)


def _dsm_device_info(hass: HomeAssistant, user_input: dict[str, Any]) -> dict[str, Any]:
    """Get the device info for the selected Synology DSM instance, if any."""
    device_registry = dr.async_get(hass)
    dsm_devices = dr.async_entries_for_config_entry(
        device_registry, user_input[CONFIG_DSM_ENTRY_ID]
    )
    if not dsm_devices:
        return {}

    # Use the first device (there should typically be only one)
    device_info = dsm_devices[0]
    return {
        CONFIG_DEVICE_IDENTIFIERS: device_info.identifiers,
        CONFIG_DEVICE_NAME: device_info.name,
        CONFIG_DEVICE_MANUFACTURER: device_info.manufacturer,
        CONFIG_DEVICE_MODEL: device_info.model,
        CONFIG_DEVICE_SW_VERSION: device_info.sw_version,
    }


class InvalidDSMEntryError(HomeAssistantError):
    """Error to indicate the DSM entry is invalid."""

    reason = REASON_INVALID_DSM_ENTRY
