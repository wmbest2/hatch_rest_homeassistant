"""Tests for Hatch Rest API."""

import asyncio
from datetime import datetime
from time import monotonic
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakConnectionError

from custom_components.hatch_rest.api import PyHatchBabyRestAsync, _SlotFetch
from custom_components.hatch_rest.const import CHAR_TX, PyHatchBabyRestSound


def _assert_value(check_val: list[str], index: int, assert_val: str):
    if check_val[index] != assert_val:
        raise ValueError(f'response[{index}] "{check_val[index]}" != "{assert_val}"')


class TestAssertValue:
    """Tests for _assert_value helper."""

    def test_assert_value_passes(self):
        values = ["0x00", "0x43", "0x53"]
        _assert_value(values, 1, "0x43")

    def test_assert_value_fails(self):
        values = ["0x00", "0x43", "0x53"]
        with pytest.raises(ValueError, match='response\\[1\\] "0x43" != "0x99"'):
            _assert_value(values, 1, "0x99")


class TestPyHatchBabyRestAsync:
    """Tests for PyHatchBabyRestAsync."""

    @pytest.fixture
    def api(self, mock_ble_device: BLEDevice) -> PyHatchBabyRestAsync:
        """Create API instance."""
        api = PyHatchBabyRestAsync(mock_ble_device)
        api._last_full_fetch = monotonic()  # keep the background dump out of these tests
        yield api
        api._cancel_dump()
        if api._disconnect_task:
            api._disconnect_task.cancel()
        if api._disconnect_timer:
            api._disconnect_timer.cancel()
            api._disconnect_timer = None

    def test_init(self, api: PyHatchBabyRestAsync, mock_ble_device: BLEDevice):
        """Test API initialization."""
        assert api.device == mock_ble_device
        assert api.address == mock_ble_device.address
        assert api.color is None
        assert api.brightness is None
        assert api.sound is None
        assert api.volume is None
        assert api.power is None

    def test_name_property(self, api: PyHatchBabyRestAsync):
        """Test name property returns device name."""
        assert api.name == "Hatch Rest"

    @pytest.mark.asyncio
    async def test_client_connect_success(self, api: PyHatchBabyRestAsync):
        """Test successful client connection."""
        mock_client = MagicMock()
        mock_client.is_connected = True
        mock_client.start_notify = AsyncMock()
        mock_client.write_gatt_char = AsyncMock()

        with patch(
            "custom_components.hatch_rest.api.establish_connection",
            new_callable=AsyncMock,
            return_value=mock_client,
        ):
            await api._client_connect()
            assert api._client == mock_client

    @pytest.mark.asyncio
    async def test_client_connect_failure(self, api: PyHatchBabyRestAsync):
        """Test client connection failure is handled."""
        with patch(
            "custom_components.hatch_rest.api.establish_connection",
            new_callable=AsyncMock,
            side_effect=BleakConnectionError("Connection failed"),
        ):
            with pytest.raises(BleakConnectionError):
                await api._client_connect()
            assert api._client is None

    @pytest.mark.asyncio
    async def test_client_disconnect_when_idle(self, api: PyHatchBabyRestAsync):
        """Test client disconnects when no active operations."""
        mock_client = AsyncMock()
        mock_client.disconnect = AsyncMock()
        api._client = mock_client
        api._active_operations = 0

        await api._client_disconnect()
        mock_client.disconnect.assert_called_once()

    @pytest.mark.asyncio
    async def test_client_no_disconnect_when_busy(self, api: PyHatchBabyRestAsync):
        """Test client doesn't disconnect with active operations."""
        mock_client = AsyncMock()
        mock_client.disconnect = AsyncMock()
        api._client = mock_client
        api._active_operations = 1

        await api._client_disconnect()
        mock_client.disconnect.assert_not_called()

    @pytest.mark.asyncio
    async def test_refresh_data_parses_response(self, api: PyHatchBabyRestAsync):
        """Test refresh_data correctly parses device response."""
        # Simulated raw response from device
        # Format: [..., 0x43, R, G, B, brightness, 0x53, sound, volume, 0x50, power_byte]
        raw_response = bytearray(
            [
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,  # padding (indices 0-4)
                0x43,  # color marker (index 5)
                0xFF,
                0x80,
                0x40,
                0x64,  # R, G, B, brightness (indices 6-9)
                0x53,  # audio marker (index 10)
                0x05,
                0x64,  # sound (ocean=5), volume (100) (indices 11-12)
                0x50,  # power marker (index 13)
                0x00,  # power byte (0x00 = ON, 0xC0 = OFF) (index 14)
            ]
        )

        mock_client = AsyncMock()
        mock_client.read_gatt_char = AsyncMock(return_value=raw_response)
        api._client = mock_client

        with patch.object(api, "_client_connect", new_callable=AsyncMock):
            with patch.object(api, "_client_disconnect", new_callable=AsyncMock):
                await api.refresh_data()

        assert api.color == (255, 128, 64)
        assert api.brightness == 100
        assert api.sound == PyHatchBabyRestSound.ocean
        assert api.volume == 100
        assert api.power is True
        assert api.active_favorite == 0

    @pytest.mark.asyncio
    async def test_refresh_data_sends_timer_commands(self, api: PyHatchBabyRestAsync):
        """Test refresh_data sends GI and GD commands."""
        raw_response = bytearray(20)

        mock_client = AsyncMock()
        mock_client.read_gatt_char = AsyncMock(return_value=raw_response)
        mock_client.write_gatt_char = AsyncMock()
        api._client = mock_client

        with patch.object(api, "_client_connect", new_callable=AsyncMock):
            with patch.object(api, "_client_disconnect", new_callable=AsyncMock):
                await api.refresh_data()

        mock_client.write_gatt_char.assert_any_call(CHAR_TX, bytearray(b"GI"), response=True)
        mock_client.write_gatt_char.assert_any_call(CHAR_TX, bytearray(b"GD"), response=True)

    def test_parse_config_data_gd_sets_timer_remaining(self, api: PyHatchBabyRestAsync):
        """Test GD notification updates timer_remaining in seconds."""
        api._parse_config_data(bytearray(b"0078"))  # 0x78 = 120 minutes
        assert api.timer_remaining == 120

    def test_parse_config_data_gi_ff_clears_timer(self, api: PyHatchBabyRestAsync):
        """Test GI FF notification clears timer state."""
        api.timer_total = 300
        api.timer_remaining = 120
        api._parse_config_data(bytearray(b"FF"))
        assert api.timer_total is None
        assert api.timer_remaining is None

    @pytest.mark.asyncio
    async def test_turn_power_on(self, api: PyHatchBabyRestAsync):
        """Test turn_power_on sends correct command."""
        with patch.object(api, "_send_command", new_callable=AsyncMock) as mock_send:
            await api.turn_power_on()
            mock_send.assert_called_once_with("SI01", response=True)

    @pytest.mark.asyncio
    async def test_turn_power_off(self, api: PyHatchBabyRestAsync):
        """Test turn_power_off sends correct command."""
        with patch.object(api, "_send_command", new_callable=AsyncMock) as mock_send:
            await api.turn_power_off()
            mock_send.assert_called_once_with("SI00", response=True)

    @pytest.mark.asyncio
    async def test_set_sound(self, api: PyHatchBabyRestAsync):
        """Test set_sound sends correct command."""
        with patch.object(api, "_send_command", new_callable=AsyncMock) as mock_send:
            await api.set_sound(PyHatchBabyRestSound.rain)
            mock_send.assert_called_once_with("SN07", response=True)  # rain = 7

    @pytest.mark.asyncio
    async def test_set_volume(self, api: PyHatchBabyRestAsync):
        """Test set_volume sends correct command."""
        with patch.object(api, "_send_command", new_callable=AsyncMock) as mock_send:
            await api.set_volume(128)
            mock_send.assert_called_once_with("SV80", response=True)  # 128 in hex

    @pytest.mark.asyncio
    async def test_set_color(self, api: PyHatchBabyRestAsync):
        """Test set_color sends correct command."""
        api.brightness = 100
        with patch.object(api, "_send_command", new_callable=AsyncMock) as mock_send:
            await api.set_color(255, 128, 64)
            mock_send.assert_called_once_with("SCff804064", response=True)

    @pytest.mark.asyncio
    async def test_set_brightness(self, api: PyHatchBabyRestAsync):
        """Test set_brightness sends correct command."""
        api.color = (255, 128, 64)
        with patch.object(api, "_send_command", new_callable=AsyncMock) as mock_send:
            await api.set_brightness(200)
            mock_send.assert_called_once_with("SCff8040c8", response=True)  # 200 in hex = c8

    @pytest.mark.asyncio
    async def test_send_command_writes_to_characteristic(
        self, api: PyHatchBabyRestAsync
    ):
        """Test _send_command writes to correct characteristic."""
        mock_client = AsyncMock()
        mock_client.write_gatt_char = AsyncMock()
        api._client = mock_client

        with patch.object(api, "_client_connect", new_callable=AsyncMock):
            with patch.object(api, "refresh_data", new_callable=AsyncMock):
                with patch("asyncio.sleep", new_callable=AsyncMock):
                    await api._send_command("SI01")

        mock_client.write_gatt_char.assert_called_once_with(
            char_specifier=CHAR_TX,
            data=bytearray("SI01", "utf-8"),
            response=True,
        )

    @pytest.mark.asyncio
    async def test_select_favorite(self, api: PyHatchBabyRestAsync):
        """Test select_favorite sends correct command."""
        with patch.object(api, "_send_command", new_callable=AsyncMock) as mock_send:
            await api.select_favorite(2)
            mock_send.assert_called_once_with("SP02", response=True)

    @pytest.mark.asyncio
    async def test_get_timer(self, api: PyHatchBabyRestAsync):
        """Test get_timer sends correct command."""
        with patch.object(api, "_send_command", new_callable=AsyncMock) as mock_send:
            await api.get_timer()
            mock_send.assert_called_once_with("GI")

    @pytest.mark.asyncio
    async def test_toggle_favorite(self, api: PyHatchBabyRestAsync):
        """Test toggle_favorite sends correct commands."""
        api.favorites[2] = {}  # seed cache so guard passes
        with patch.object(api, "_send_commands", new_callable=AsyncMock) as mock_send:
            await api.toggle_favorite(2, True)
            mock_send.assert_called_once_with(
                ["PSB02", "PSC00000000", "PSN00", "PSV00", "PSLC0", "PSF", "PGB02"],
                pgb_slot=2,
            )

    @pytest.mark.asyncio
    async def test_client_connect_syncs_clock(self, api: PyHatchBabyRestAsync):
        """Test that clock is synced upon connection."""
        mock_client = MagicMock()
        mock_client.is_connected = True
        mock_client.start_notify = AsyncMock()
        mock_client.write_gatt_char = AsyncMock()

        fixed_now = datetime(2026, 4, 20, 10, 0, 0)
        with patch("custom_components.hatch_rest.api.datetime") as mock_datetime:
            mock_datetime.now.return_value = fixed_now
            mock_datetime.strftime = datetime.strftime

            with patch(
                "custom_components.hatch_rest.api.establish_connection",
                new_callable=AsyncMock,
                return_value=mock_client,
            ):
                # Scenario 1: Full fetch (last_full_fetch is None)
                api._last_full_fetch = None
                await api._client_connect()
                mock_client.write_gatt_char.assert_any_call(
                    CHAR_TX, bytearray(b"ST20260420100000U"), response=False
                )

                # Scenario 2: Recent fetch (sync should still happen)
                mock_client.write_gatt_char.reset_mock()
                api._client = None # Reset to trigger connect
                api._last_full_fetch = monotonic()
                await api._client_connect()
                mock_client.write_gatt_char.assert_any_call(
                    CHAR_TX, bytearray(b"ST20260420100000U"), response=False
                )

    def test_active_operations_starts_at_zero(self, api: PyHatchBabyRestAsync):
        """Test active operations counter initializes to zero."""
        assert api._active_operations == 0


def _mock_client() -> MagicMock:
    client = MagicMock()
    client.is_connected = True
    client.start_notify = AsyncMock()
    client.write_gatt_char = AsyncMock()
    client.read_gatt_char = AsyncMock(return_value=bytearray(20))
    client.disconnect = AsyncMock()
    return client


class TestConnectionReliability:
    """Reliability tests for connect / retry / cleanup paths."""

    @pytest.fixture
    def api(self, mock_ble_device: BLEDevice):
        api = PyHatchBabyRestAsync(mock_ble_device)
        api._last_full_fetch = monotonic()  # no background dump unless a test wants it
        yield api
        api._cancel_dump()
        if api._disconnect_timer:
            api._disconnect_timer.cancel()

    async def test_connect_failure_raises_and_does_not_leak(self, api):
        with patch(
            "custom_components.hatch_rest.api.establish_connection",
            new_callable=AsyncMock,
            side_effect=BleakConnectionError("nope"),
        ):
            with pytest.raises(BleakConnectionError):
                await api._send_command("SI01")
        assert api._client is None
        assert api._active_operations == 0

    async def test_refresh_data_raises_on_connect_failure(self, api):
        with patch(
            "custom_components.hatch_rest.api.establish_connection",
            new_callable=AsyncMock,
            side_effect=BleakConnectionError("nope"),
        ):
            with pytest.raises(BleakConnectionError):
                await api.refresh_data()

    async def test_setup_failure_after_connect_disconnects_client(self, api):
        client = _mock_client()
        client.start_notify = AsyncMock(side_effect=RuntimeError("notify failed"))
        with patch(
            "custom_components.hatch_rest.api.establish_connection",
            new_callable=AsyncMock,
            return_value=client,
        ):
            with pytest.raises(RuntimeError):
                await api._client_connect()
        client.disconnect.assert_awaited_once()
        assert api._client is None

    async def test_cancel_mid_connect_does_not_wedge_or_leak(self, api):
        started = asyncio.Event()

        async def hang(*args, **kwargs):
            started.set()
            await asyncio.sleep(3600)

        with patch(
            "custom_components.hatch_rest.api.establish_connection", side_effect=hang
        ):
            task = asyncio.create_task(api._send_command("SI01"))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert api._active_operations == 0
        assert not api._connection_lock.locked()

        # A later connect works
        client = _mock_client()
        with patch(
            "custom_components.hatch_rest.api.establish_connection",
            new_callable=AsyncMock,
            return_value=client,
        ):
            await asyncio.wait_for(api._send_command("SI01"), timeout=2)
        assert api._client is client

    async def test_waiter_after_failed_connect_fails_instead_of_succeeding(self, api):
        gate = asyncio.Event()

        async def failing(*args, **kwargs):
            await gate.wait()
            raise BleakConnectionError("nope")

        with patch(
            "custom_components.hatch_rest.api.establish_connection", side_effect=failing
        ):
            first = asyncio.create_task(api._client_connect())
            await asyncio.sleep(0)
            second = asyncio.create_task(api._client_connect())
            await asyncio.sleep(0)
            gate.set()
            results = await asyncio.gather(first, second, return_exceptions=True)
        assert all(isinstance(r, BleakConnectionError) for r in results)
        assert api._client is None

    async def test_write_failure_retries_once_with_reconnect(self, api):
        bad = _mock_client()
        good = _mock_client()
        calls = {"n": 0}

        async def write(*args, **kwargs):
            if kwargs.get("data") == bytearray(b"SI01"):
                calls["n"] += 1
                raise BleakError("gatt write failed")

        bad.write_gatt_char = AsyncMock(side_effect=write)
        with patch(
            "custom_components.hatch_rest.api.establish_connection",
            new_callable=AsyncMock,
            side_effect=[bad, good],
        ) as est:
            await api._send_command("SI01")
        assert est.await_count == 2
        bad.disconnect.assert_awaited()
        good.write_gatt_char.assert_any_call(
            char_specifier=CHAR_TX, data=bytearray(b"SI01"), response=True
        )
        assert "ble_device_callback" in est.await_args.kwargs
        assert api._active_operations == 0

    async def test_write_failure_twice_raises_and_rolls_back(self, api):
        api.power = False
        callback = MagicMock()
        api.register_callback(callback)
        clients = [_mock_client(), _mock_client()]
        for c in clients:
            c.write_gatt_char = AsyncMock(
                side_effect=lambda *a, **k: (_ for _ in ()).throw(BleakError("boom"))
                if k.get("data") == bytearray(b"SI01")
                else None
            )
        with patch(
            "custom_components.hatch_rest.api.establish_connection",
            new_callable=AsyncMock,
            side_effect=clients,
        ):
            with pytest.raises(BleakError):
                await api.turn_power_on()
        assert api.power is False
        callback.assert_called()
        assert api._active_operations == 0

    async def test_shutdown_disconnects_and_cancels_timers(self, api):
        client = _mock_client()
        api._client = client
        api._schedule_disconnect()
        assert api._disconnect_timer is not None
        await api.async_shutdown()
        client.disconnect.assert_awaited_once()
        assert api._disconnect_timer is None
        assert api._client is None

    async def test_dump_runs_in_background_after_command(self, api):
        api._last_full_fetch = None
        client = _mock_client()
        with patch(
            "custom_components.hatch_rest.api.establish_connection",
            new_callable=AsyncMock,
            return_value=client,
        ), patch.object(api, "_fetch_favorites", new_callable=AsyncMock) as fav, patch.object(
            api, "_fetch_schedules", new_callable=AsyncMock
        ) as sched:
            await api._send_command("SI01")
            # Command was sent before the dump ran
            assert fav.await_count == 0
            await api._dump_task
        fav.assert_awaited_once()
        sched.assert_awaited_once()
        assert api._last_full_fetch is not None

    async def test_dump_failure_is_non_fatal(self, api):
        api._last_full_fetch = None
        client = _mock_client()
        with patch(
            "custom_components.hatch_rest.api.establish_connection",
            new_callable=AsyncMock,
            return_value=client,
        ), patch.object(
            api, "_fetch_favorites", new_callable=AsyncMock, side_effect=BleakError("x")
        ):
            await api._send_command("SI01")
            await api._dump_task
        assert api._last_full_fetch is None
        assert api._active_operations == 0

    async def test_command_interleaves_with_dump(self, api):
        """A command must not wait for the whole dump: the send lock is released between slots."""
        client = _mock_client()
        client.is_connected = True
        api._client = client
        writes: list[str] = []

        async def _write(*args, **kwargs):
            data = kwargs.get("data", args[1] if len(args) > 1 else None)
            writes.append(bytes(data).decode())

        client.write_gatt_char = AsyncMock(side_effect=_write)

        with patch("custom_components.hatch_rest.api._NAME_GRACE", 0), patch.object(
            _SlotFetch, "wait", new_callable=AsyncMock, return_value=True
        ):
            dump = asyncio.create_task(api._fetch_favorites(client))
            await asyncio.sleep(0)
            await asyncio.wait_for(api._send_command("SI01"), timeout=1)
            await dump
        assert "SI01" in writes
        # Command landed before the dump finished all 6 slots
        assert writes.index("SI01") < writes.index("PGB06")

    async def test_dump_aborts_if_connection_replaced(self, api):
        client = _mock_client()
        api._client = MagicMock()  # a different client is now current
        with pytest.raises(BleakError):
            await api._fetch_favorites(client)
        assert api._pgb_fetch is None

    def test_favorite_name_routed_to_favorites_not_schedules(self, api):
        api._pgb_fetch = _SlotFetch(3)
        api._parse_config_data(bytearray(b"\x07\x00Bedtime"))
        assert api.favorites[3]["name"] == "Bedtime"
        assert 3 not in api.schedules

    def test_schedule_name_routed_to_schedules(self, api):
        api._egb_fetch = _SlotFetch(4)
        api._parse_config_data(bytearray(b"\x07\x00Weekday"))
        assert api.schedules[4]["name"] == "Weekday"
        assert 4 not in api.favorites


class TestNameRoutingOrdering:
    """Probe: name notification arriving AFTER its config block (order unspecified in PROTOCOL.md)."""

    @pytest.fixture
    def api(self, mock_ble_device: BLEDevice):
        return PyHatchBabyRestAsync(mock_ble_device)

    def test_late_favorite_name_lands_on_same_slot_within_grace(self, api):
        """Fetch stays current for a grace period after the block, so a trailing name hits the same slot."""
        api._pgb_fetch = _SlotFetch(1)
        api._parse_config_data(bytearray(b"\x01" + bytes(14)))  # PGB01 block completes slot 1
        api._parse_config_data(bytearray(b"\x07\x00Bedtime"))  # loop still in grace sleep
        assert api.favorites[1]["name"] == "Bedtime"
        assert api.favorites.get(2, {}).get("name") is None

    def test_name_for_user_requested_pgb_goes_to_requested_slot(self, api):
        """Name with no fetch in flight but a pending PGB slot (user-requested) shouldn't hit the active favorite."""
        api.active_favorite = 1
        api._last_index_seen = 1
        api._pending_pgb_slots.append(5)
        api._parse_config_data(bytearray(b"\x07\x00Lullaby"))
        assert api.favorites.get(1, {}).get("name") != "Lullaby"
        assert api.favorites[5]["name"] == "Lullaby"
