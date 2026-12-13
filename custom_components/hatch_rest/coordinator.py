"""Hatch Rest coordinator."""

from datetime import datetime, timedelta
import logging
from time import monotonic

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .api import PyHatchBabyRestAsync
from .const import DOMAIN, PyHatchBabyRestSound

_LOGGER = logging.getLogger(__name__)

# Debounce for the post-advertisement deep refresh, with a cap so a device that
# advertises continuously can't postpone the refresh forever.
DEBOUNCE_DELAY = 10
DEBOUNCE_MAX_DELAY = 60


class HatchBabyRestUpdateCoordinator(DataUpdateCoordinator):
    """Hatch Rest data update coordinator."""

    def __init__(
        self,
        hass: HomeAssistant,
        unique_id: str | None,
        hatch_rest_device: PyHatchBabyRestAsync,
        update_interval: timedelta,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=update_interval,
        )
        self.unique_id = unique_id
        self.hatch_rest_device = hatch_rest_device
        self._last_data: dict[
            str, int | tuple[int, int, int] | bool | PyHatchBabyRestSound | None | datetime
        ] = {}

        self._refresh_timer = None
        self._advertisement_hint: bool = False
        self._debounce_started: float | None = None
        self.device_available: bool = True

        # Register callback for real-time updates from connections
        self.hatch_rest_device.register_callback(self._handle_api_update)

        # Register callback for passive advertisements
        self._address = self.hatch_rest_device.address.upper()
        self._cancel_bluetooth_advertisements = bluetooth.async_register_callback(
            self.hass,
            self._handle_advertisement,
            {"address": self._address, "connectable": True},
            bluetooth.BluetoothScanningMode.PASSIVE,
        )
        # Mark the device unavailable when HA stops seeing it
        self._cancel_unavailable_tracking = bluetooth.async_track_unavailable(
            self.hass, self._handle_unavailable, self._address, connectable=True
        )

    @callback
    def _handle_advertisement(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        """Handle an advertisement from the device."""
        _LOGGER.debug("Received advertisement for %s", service_info.address)
        if not self.device_available:
            self.device_available = True
            self.async_update_listeners()
        # Set a hint flag so we know this change came from an advertisement
        self._advertisement_hint = True
        self.hatch_rest_device.update_from_advertisement(service_info)
        self._advertisement_hint = False

    @callback
    def _handle_unavailable(self, service_info: bluetooth.BluetoothServiceInfoBleak) -> None:
        """Handle the device no longer being seen by any adapter/proxy."""
        _LOGGER.debug("Device %s is no longer present", service_info.address)
        self.device_available = False
        self.async_update_listeners()

    async def async_shutdown(self) -> None:
        """Cancel timers/subscriptions and release the BLE connection."""
        if self._refresh_timer:
            self._refresh_timer()
            self._refresh_timer = None
        self._debounce_started = None
        self._cancel_bluetooth_advertisements()
        self._cancel_unavailable_tracking()
        self.hatch_rest_device.remove_callback(self._handle_api_update)
        await super().async_shutdown()
        await self.hatch_rest_device.async_shutdown()

    def _handle_api_update(self) -> None:
        """Handle pushed updates from the API."""
        _LOGGER.debug("API pushed an update, updating coordinator data")
        self.async_set_updated_data(self.get_current_data())

        # If the update was triggered by a passive advertisement, schedule a deep refresh
        # to catch timer or favorite changes that aren't in the advertisement.
        if self._advertisement_hint:
            self._schedule_deep_refresh()

    def _schedule_deep_refresh(self) -> None:
        """Schedule a deep refresh after a debounce period."""
        if self._refresh_timer:
            self._refresh_timer()
            self._refresh_timer = None

        @callback
        def _fire(_now):
            self.hass.async_create_task(self._debounced_refresh())

        # Debounce to let manual/app changes settle before HA connects, but never
        # push the refresh out further than DEBOUNCE_MAX_DELAY from the first hint.
        now = monotonic()
        if self._debounce_started is None:
            self._debounce_started = now
        remaining_cap = DEBOUNCE_MAX_DELAY - (now - self._debounce_started)
        delay = max(0, min(DEBOUNCE_DELAY, remaining_cap))
        self._refresh_timer = async_call_later(self.hass, delay, _fire)
        _LOGGER.debug("Scheduled debounced deep refresh in %.0fs", delay)

    async def _debounced_refresh(self) -> None:
        """Perform the debounced refresh."""
        self._refresh_timer = None
        self._debounce_started = None
        # Don't trigger if we are already communicating with the device
        if self.hatch_rest_device._active_operations > 0:
            _LOGGER.debug("Skipping debounced refresh, device already busy")
            return

        _LOGGER.debug("Executing debounced deep refresh")
        await self.async_refresh()

    def get_current_data(
        self,
    ) -> dict[str, int | tuple[int, int, int] | bool | PyHatchBabyRestSound | None | datetime]:
        """Get the current state of the Hatch Rest device."""
        timer_expires_at = self.hatch_rest_device._timer_expires_at
        timer_end_time = None
        if timer_expires_at is not None:
            # Convert monotonic time to UTC datetime
            from homeassistant.util import dt as dt_util
            from time import monotonic
            
            remaining = timer_expires_at - monotonic()
            timer_end_time = dt_util.utcnow() + timedelta(seconds=remaining)

        data: dict[
            str, int | tuple[int, int, int] | bool | PyHatchBabyRestSound | None | datetime
        ] = {
            "brightness": self.hatch_rest_device.brightness,
            "color": self.hatch_rest_device.color,
            "power": self.hatch_rest_device.power,
            "sound": self.hatch_rest_device.sound,
            "volume": self.hatch_rest_device.volume,
            "timer_total": self.hatch_rest_device.timer_total,
            "timer_remaining": self.hatch_rest_device.timer_remaining,
            "timer_end_time": timer_end_time,
        }
        _LOGGER.debug("Data updated: %s", data)
        return data

    async def _async_update_data(
        self,
    ) -> dict[str, int | tuple[int, int, int] | bool | PyHatchBabyRestSound | None]:
        _LOGGER.debug("Starting coordinator async update")
        self._last_data = self.data if self.data else {}
        try:
            await self.hatch_rest_device.refresh_data()
        except Exception as e:
            _LOGGER.warning("Hatch Rest update failed: %r", e)
            # Stale data is kept on self.data; entities go unavailable.
            raise UpdateFailed(f"Device update failed: {e}") from e
        return self.get_current_data()


class HatchBabyRestEntity(CoordinatorEntity[HatchBabyRestUpdateCoordinator]):
    """Hatch Rest entity."""

    def __init__(self, coordinator: HatchBabyRestUpdateCoordinator) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._hatch_rest_device = coordinator.hatch_rest_device
        self._attr_unique_id = coordinator.unique_id

    @property
    def available(self) -> bool:
        """Unavailable if the device isn't seen or the last refresh failed."""
        return self.coordinator.device_available and super().available

    @property
    def device_info(self) -> DeviceInfo:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return device specific attributes."""
        if not all((self._hatch_rest_device.address, self.unique_id)):
            raise ValueError("Missing bluetooth address for hatch rest device")

        assert self._hatch_rest_device.address
        assert self.unique_id

        return DeviceInfo(
            connections={(dr.CONNECTION_BLUETOOTH, self._hatch_rest_device.address)},
            identifiers={(DOMAIN, self.unique_id)},
            manufacturer="Hatch",
            model="Rest",
            name=self.device_name,
        )

    @property
    def device_name(self):
        """Return the name of the device."""
        return self._hatch_rest_device.name
