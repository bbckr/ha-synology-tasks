"""API client for Synology DSM."""

from __future__ import annotations

import logging
from functools import partial
from typing import TYPE_CHECKING

import requests
from homeassistant.exceptions import HomeAssistantError

from .const import (
    API_DEVICE_ID,
    API_DEVICE_NAME,
    API_ENABLE_DEVICE_TOKEN,
    API_ENABLE_SYNO_TOKEN,
    API_ERROR_CODE_INVALID_SESSION,
    API_ERROR_CODE_OTP_REQUIRED,
    API_EVENT_SCHEDULER,
    API_LOGIN,
    API_METHOD_EVENT_SCHEDULER,
    API_METHOD_LOGIN,
    API_METHOD_TASK_SCHEDULER,
    API_OTP_CODE,
    API_SID,
    API_SORT_BY_NAME,
    API_SORT_DIRECTION_ASC,
    API_SYNO_TOKEN,
    API_TASK_LIMIT,
    API_TASK_OFFSET,
    API_TASK_SCHEDULER,
    API_UNKNOWN,
    API_VERSION_EVENT_SCHEDULER,
    API_VERSION_LOGIN,
    API_VERSION_TASK_SCHEDULER,
    API_WEBAPI_ENDPOINT,
    API_YES,
    CONFIG_DEVICE_ID,
    DATA_CODE_KEY,
    DATA_DEVICE_ID_KEY,
    DATA_DEVICE_ID_KEY_V7,
    DATA_ERROR_KEY,
    DATA_KEY,
    DATA_SID_KEY,
    DATA_SUCCESS_KEY,
    DATA_SYNOTOKEN_KEY,
    DATA_TASKS_KEY,
    DEVICE_TOKEN_NAME,
    PROTOCOL_HTTP,
    PROTOCOL_HTTPS,
    SERVICE_DATA_TASK_NAME,
)
from .models import (
    SynologyAuthData,
    SynologyResponse,
    SynologyTask,
    SynologyTaskData,
    Task,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


class SynologyDSM:
    """Synology DSM API client."""

    def __init__(
        self,
        hass: HomeAssistant,
        dsm_entry: ConfigEntry,
        tasks_entry: ConfigEntry | None = None,
    ) -> None:
        """Initialize the API client."""
        self.hass = hass
        # The synology_tasks config entry, used to persist the device_id
        # token issued by DSM so future logins can skip the OTP prompt.
        # Only unset for the one-off login test performed during the
        # config flow, before the entry exists yet.
        self._tasks_entry = tasks_entry

        host = dsm_entry.data.get("host")
        port = dsm_entry.data.get("port")
        ssl = dsm_entry.data.get("ssl", True)

        self._verify_ssl = dsm_entry.data.get("verify_ssl", True)
        self._username = dsm_entry.data.get("username")
        self._password = dsm_entry.data.get("password")
        self._url = f"{(ssl and PROTOCOL_HTTPS) or PROTOCOL_HTTP}://{host}:{port}{API_WEBAPI_ENDPOINT}"

        self._session = None
        self._sid = None
        self._synotoken = None
        self._device_id = (
            tasks_entry.data.get(CONFIG_DEVICE_ID) if tasks_entry else None
        )

    async def get_tasks(self) -> list[Task]:
        """Get list of tasks."""
        params = {
            "api": API_TASK_SCHEDULER,
            "method": API_METHOD_TASK_SCHEDULER,
            "version": API_VERSION_TASK_SCHEDULER,
            "sort_by": API_SORT_BY_NAME,
            "sort_direction": API_SORT_DIRECTION_ASC,
            "limit": API_TASK_LIMIT,
            "offset": API_TASK_OFFSET,
        }

        try:
            response = await self.hass.async_add_executor_job(
                self._sync_request, params
            )
        except SynologyOTPRequiredError:
            raise
        except Exception as err:
            _LOGGER.exception("Error getting tasks")
            raise SynologyTaskRunError from err

        tasks_data: SynologyTaskData = response.get(DATA_KEY, {})
        tasks: list[SynologyTask] = tasks_data.get(DATA_TASKS_KEY, [])
        return [Task.from_api(task) for task in tasks]

    async def run_task(self, task_name: str) -> None:
        """Run a task by name."""
        params = {
            "api": API_EVENT_SCHEDULER,
            "method": API_METHOD_EVENT_SCHEDULER,
            "version": API_VERSION_EVENT_SCHEDULER,
            SERVICE_DATA_TASK_NAME: task_name,
        }

        _LOGGER.debug(
            "Running task via DSM API: task_name=%s, api=%s, method=%s",
            task_name,
            API_EVENT_SCHEDULER,
            API_METHOD_EVENT_SCHEDULER,
        )

        try:
            response = await self.hass.async_add_executor_job(
                self._sync_request, params
            )
            _LOGGER.debug(
                "DSM run_task response for '%s': success=%s",
                task_name,
                response.get(DATA_SUCCESS_KEY),
            )
        except SynologyOTPRequiredError:
            raise
        except Exception as err:
            _LOGGER.exception("Error running task '%s'", task_name)
            raise SynologyTaskRunError from err

    async def async_test_login(self) -> None:
        """Log in without an OTP code, e.g. to probe whether one is needed."""
        await self.hass.async_add_executor_job(self._sync_login)

    async def async_login_with_otp(self, otp_code: str) -> str | None:
        """
        Log in using a one-time OTP code and request a device token.

        Used by the config flow (initial setup and reauth) to complete
        DSM's 2-step verification once and obtain a device_id that lets
        subsequent logins skip the interactive OTP prompt. Returns the
        issued device_id, if any.
        """
        return await self.hass.async_add_executor_job(self._sync_login, otp_code)

    def _sync_login(self, otp_code: str | None = None) -> str | None:
        """Login to the DSM, returning the device_id if one was issued."""
        if self._session is None:
            self._session = requests.Session()

        params = {
            "api": API_LOGIN,
            "version": API_VERSION_LOGIN,
            "method": API_METHOD_LOGIN,
            API_ENABLE_SYNO_TOKEN: API_YES,
            "account": self._username,
            "passwd": self._password,
        }
        if otp_code:
            # Completing the OTP challenge: also request a device token so
            # future logins can authenticate as this trusted device instead.
            params[API_OTP_CODE] = otp_code
            params[API_ENABLE_DEVICE_TOKEN] = API_YES
            params[API_DEVICE_NAME] = DEVICE_TOKEN_NAME
        elif self._device_id:
            params[API_DEVICE_ID] = self._device_id

        response = self._sync_request(params, is_login=True)
        data: SynologyAuthData = response.get(DATA_KEY, {})
        self._sid = data.get(DATA_SID_KEY)
        self._synotoken = data.get(DATA_SYNOTOKEN_KEY)

        # DSM API < 7 returns "did"; API >= 7 returns "device_id" instead.
        device_id = data.get(DATA_DEVICE_ID_KEY) or data.get(DATA_DEVICE_ID_KEY_V7)
        if device_id:
            self._device_id = device_id
            self._persist_device_id(device_id)
        return device_id

    def _persist_device_id(self, device_id: str) -> None:
        """Persist the device_id token on the synology_tasks config entry."""
        if self._tasks_entry is None:
            return
        # This runs in an executor thread; hand the update back to the
        # event loop instead of calling config_entries directly from here.
        self.hass.add_job(
            partial(
                self.hass.config_entries.async_update_entry,
                self._tasks_entry,
                data={**self._tasks_entry.data, CONFIG_DEVICE_ID: device_id},
            )
        )

    def _sync_request(
        self, params: dict | None = None, *, is_login: bool = False
    ) -> SynologyResponse:
        """Do a request to the DSM."""
        if not is_login and (not self._sid or not self._synotoken or not self._session):
            self._sync_login()

        params[API_SYNO_TOKEN] = self._synotoken
        if not is_login:
            # Some DSM builds need the session id explicit in the request,
            # not just carried implicitly via the session's cookie jar.
            params[API_SID] = self._sid

        response: SynologyResponse | None = None
        try:
            r = self._session.get(self._url, params=params, verify=self._verify_ssl)
            response = r.json()
        except Exception as err:
            _LOGGER.exception("Unable to get response form DSM")
            raise SynologyDSMAPIError from err

        if not response.get(DATA_SUCCESS_KEY, False):
            error_code = response.get(DATA_ERROR_KEY, {}).get(
                DATA_CODE_KEY, API_UNKNOWN
            )
            # Session expired (e.g. after ~20 min): re-login and retry once
            if (
                not is_login
                and error_code == API_ERROR_CODE_INVALID_SESSION
                and self._sid
            ):
                _LOGGER.debug(
                    "DSM session expired (error %s), re-logging in and retrying",
                    error_code,
                )
                self._sid = None
                self._synotoken = None
                self._sync_login()
                params[API_SYNO_TOKEN] = self._synotoken
                r = self._session.get(self._url, params=params, verify=self._verify_ssl)
                response = r.json()
                if response.get(DATA_SUCCESS_KEY, False):
                    return response
                error_code = response.get(DATA_ERROR_KEY, {}).get(
                    DATA_CODE_KEY, API_UNKNOWN
                )
            _LOGGER.error("Error requesting: %s", r.text)
            error_message = f"Received error code: {error_code}"
            if is_login and error_code == API_ERROR_CODE_OTP_REQUIRED:
                # No (valid) device_id on file: DSM wants an interactive
                # OTP. Let callers trigger the config flow's reauth step
                # instead of surfacing this as a generic API error.
                raise SynologyOTPRequiredError(error_message)
            raise SynologyDSMAPIError(error_message)

        return response


class SynologyTaskRunError(HomeAssistantError):
    """Error to indicate the task run failed."""


class SynologyDSMAPIError(HomeAssistantError):
    """Error to indicate the DSM API error."""


class SynologyOTPRequiredError(SynologyDSMAPIError):
    """
    Error to indicate DSM requires 2-step verification to log in.

    Raised when logging in without a stored device_id (or with one DSM no
    longer trusts) is rejected with the OTP-required error code, so the
    device_id has to be re-established via the config flow's reauth step.
    """
