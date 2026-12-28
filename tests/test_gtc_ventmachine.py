"""Unit tests for GTC Ventmachine Modbus transport, Climate 2026.11+ contract, and metadata."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
import socket
import struct
import sys
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
COMP_DIR = ROOT / "custom_components" / "gtc_ventmachine"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _build_modbus_read_response(func: int, values: list[int]) -> bytes:
    byte_count = len(values) * 2
    pdu = struct.pack(f">BB{len(values)}H", func, byte_count, *values)
    mbap = struct.pack(">HHHB", 0x0000, 0x0000, len(pdu) + 1, 1)
    return mbap + pdu


class _FakeFragmentedSocket:
    """Fake TCP socket that returns Modbus responses split into tiny chunks."""

    def __init__(self, responses: list[bytes], chunk_size: int = 3) -> None:
        self._responses = bytearray(b"".join(responses))
        self._chunk_size = chunk_size
        self.sent_packets: list[bytes] = []
        self.nodelay_set = False

    def setsockopt(self, level: int, optname: int, value: int) -> None:
        if level == socket.IPPROTO_TCP and optname == socket.TCP_NODELAY and value == 1:
            self.nodelay_set = True

    def sendall(self, data: bytes) -> None:
        self.sent_packets.append(data)

    def recv(self, bufsize: int) -> bytes:
        if not self._responses:
            return b""
        n = min(bufsize, self._chunk_size, len(self._responses))
        out = bytes(self._responses[:n])
        del self._responses[:n]
        return out

    def __enter__(self) -> _FakeFragmentedSocket:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _install_fake_ha(native_climate: bool = True) -> list[str]:
    """Install lightweight Home Assistant stubs for testing climate.py."""
    deprecation_warnings: list[str] = []

    ha_mod = types.ModuleType("homeassistant")
    comp_mod = types.ModuleType("homeassistant.components")
    climate_mod = types.ModuleType("homeassistant.components.climate")
    const_mod = types.ModuleType("homeassistant.const")
    helpers_mod = types.ModuleType("homeassistant.helpers")
    dr_mod = types.ModuleType("homeassistant.helpers.device_registry")
    entity_mod = types.ModuleType("homeassistant.helpers.entity")

    class Entity:
        _attr_should_poll = False

        async def async_added_to_hass(self) -> None:
            return None

        def async_on_remove(self, func: object) -> None:
            return None

        def async_write_ha_state(self) -> None:
            return None

    class ClimateEntity(Entity):
        if native_climate:
            native_temperature_unit = "°C"

            def __init_subclass__(cls, **kwargs: object) -> None:
                super().__init_subclass__(**kwargs)
                for deprecated_name in (
                    "_attr_temperature_unit",
                    "temperature_unit",
                    "_attr_current_temperature",
                    "current_temperature",
                    "_attr_target_temperature",
                    "target_temperature",
                ):
                    if deprecated_name in cls.__dict__:
                        deprecation_warnings.append(deprecated_name)

    class ClimateEntityFeature:
        TARGET_TEMPERATURE = 1
        FAN_MODE = 8
        TURN_OFF = 128
        TURN_ON = 256

    class HVACMode:
        OFF = "off"
        HEAT = "heat"

    class HVACAction:
        OFF = "off"
        HEATING = "heating"
        FAN = "fan"
        IDLE = "idle"

    class UnitOfTemperature:
        CELSIUS = "°C"

    climate_mod.ClimateEntity = ClimateEntity
    climate_mod.ClimateEntityFeature = ClimateEntityFeature
    climate_mod.HVACMode = HVACMode
    climate_mod.HVACAction = HVACAction
    const_mod.ATTR_TEMPERATURE = "temperature"
    const_mod.EVENT_HOMEASSISTANT_STOP = "homeassistant_stop"
    const_mod.UnitOfTemperature = UnitOfTemperature
    dr_mod.CONNECTION_NETWORK_MAC = "mac"
    helpers_mod.device_registry = dr_mod
    entity_mod.Entity = Entity

    sys.modules["homeassistant"] = ha_mod
    sys.modules["homeassistant.components"] = comp_mod
    sys.modules["homeassistant.components.climate"] = climate_mod
    sys.modules["homeassistant.const"] = const_mod
    sys.modules["homeassistant.helpers"] = helpers_mod
    sys.modules["homeassistant.helpers.device_registry"] = dr_mod
    sys.modules["homeassistant.helpers.entity"] = entity_mod

    return deprecation_warnings


def _poll_responses() -> list[bytes]:
    return [
        _build_modbus_read_response(0x04, [1 | 64, 0, 0, 0, 0, 215] + [0] * 7),
        _build_modbus_read_response(0x04, [4, 0, 0, 0, 0, 3]),
        _build_modbus_read_response(0x04, [230, 45]),
        _build_modbus_read_response(0x04, [0, 0]),
        _build_modbus_read_response(0x04, [1200, 1100]),
        _build_modbus_read_response(0x03, [225, 4, 3]),
    ]


class TestGTCHubTransport(unittest.IsolatedAsyncioTestCase):
    """Tests for GTCVentHub MBAP reassembly, retry, and availability debounce."""

    def setUp(self) -> None:
        _install_fake_ha(native_climate=True)
        self.hub_mod = importlib.import_module("custom_components.gtc_ventmachine.hub")

    async def test_fragmented_tcp_frames_and_tx_id_zero(self) -> None:
        fake_sock = _FakeFragmentedSocket(_poll_responses(), chunk_size=2)
        hub = self.hub_mod.GTCVentHub("192.0.2.10", 502, 1)

        with (
            patch("socket.create_connection", return_value=fake_sock),
            patch("time.sleep"),
        ):
            ok = await hub.async_update()

        self.assertTrue(ok)
        self.assertTrue(hub.online)
        self.assertTrue(fake_sock.nodelay_set)
        self.assertEqual(len(fake_sock.sent_packets), 6)
        for pkt in fake_sock.sent_packets:
            tx_id, proto = struct.unpack(">HH", pkt[:4])
            self.assertEqual(tx_id, 0x0000)
            self.assertEqual(proto, 0x0000)
        self.assertEqual(hub.data["in_7"], 215)
        self.assertEqual(hub.data["in_31"], 225)
        self.assertEqual(hub.data["in_32"], 4)

    async def test_single_timeout_recovers_on_immediate_retry_without_warning(self) -> None:
        fake_sock = _FakeFragmentedSocket(_poll_responses(), chunk_size=5)
        hub = self.hub_mod.GTCVentHub("192.0.2.10", 502, 1)

        with (
            patch(
                "socket.create_connection",
                side_effect=[socket.timeout("timed out"), fake_sock],
            ),
            patch("time.sleep"),
            self.assertNoLogs(self.hub_mod._LOGGER, level="WARNING"),
        ):
            ok = await hub.async_update()

        self.assertTrue(ok)
        self.assertTrue(hub.online)

    async def test_availability_debounce_and_single_offline_warning(self) -> None:
        hub = self.hub_mod.GTCVentHub("192.0.2.10", 502, 1)
        notifications = 0

        def _listener() -> None:
            nonlocal notifications
            notifications += 1

        hub.register_listener(_listener)

        with (
            patch("socket.create_connection", side_effect=socket.timeout("timed out")),
            patch("time.sleep"),
        ):
            with self.assertNoLogs(self.hub_mod._LOGGER, level="WARNING"):
                self.assertFalse(await hub.async_update())
                self.assertTrue(hub.online)
                self.assertFalse(await hub.async_update())
                self.assertTrue(hub.online)
            self.assertEqual(notifications, 0)

            with self.assertLogs(self.hub_mod._LOGGER, level="WARNING") as cm:
                self.assertFalse(await hub.async_update())
            self.assertFalse(hub.online)
            self.assertEqual(len(cm.output), 1)
            self.assertEqual(notifications, 1)

            with self.assertNoLogs(self.hub_mod._LOGGER, level="WARNING"):
                self.assertFalse(await hub.async_update())
            self.assertFalse(hub.online)
            self.assertEqual(notifications, 1)

        fake_sock = _FakeFragmentedSocket(_poll_responses(), chunk_size=16)
        with (
            patch("socket.create_connection", return_value=fake_sock),
            patch("time.sleep"),
            self.assertLogs(self.hub_mod._LOGGER, level="INFO") as info_cm,
        ):
            self.assertTrue(await hub.async_update())
        self.assertTrue(hub.online)
        self.assertTrue(any("back online" in msg for msg in info_cm.output))
        self.assertEqual(notifications, 2)

    async def test_half_open_gateway_grace_window_120s(self) -> None:
        hub = self.hub_mod.GTCVentHub("192.0.2.10", 502, 1)

        # Initial successful poll at t = 1000.0s
        first_sock = _FakeFragmentedSocket(_poll_responses(), chunk_size=32)
        with (
            patch("socket.create_connection", return_value=first_sock),
            patch("time.sleep"),
            patch("time.monotonic", return_value=1000.0),
        ):
            self.assertTrue(await hub.async_update())
        self.assertTrue(hub.online)

        # Simulate 85s half-open TCP slot hold (< 120s): stays online with 0 warnings
        for ts in (1010.0, 1025.0, 1040.0, 1060.0, 1085.0):
            with (
                patch("socket.create_connection", side_effect=socket.timeout("timed out")),
                patch("time.sleep"),
                patch("time.monotonic", return_value=ts),
                self.assertNoLogs(self.hub_mod._LOGGER, level="WARNING"),
            ):
                self.assertFalse(await hub.async_update())
                self.assertTrue(hub.online)

        # Gateway releases half-open slot at t = 1090.0s -> seamless recovery
        rec_sock = _FakeFragmentedSocket(_poll_responses(), chunk_size=32)
        with (
            patch("socket.create_connection", return_value=rec_sock),
            patch("time.sleep"),
            patch("time.monotonic", return_value=1090.0),
            self.assertNoLogs(self.hub_mod._LOGGER, level="WARNING"),
        ):
            self.assertTrue(await hub.async_update())
        self.assertTrue(hub.online)

        # Sustained outage >= 120s (from 1090.0s to 1215.0s, >= 3 polls) -> marks offline
        for ts in (1110.0, 1150.0):
            with (
                patch("socket.create_connection", side_effect=socket.timeout("timed out")),
                patch("time.sleep"),
                patch("time.monotonic", return_value=ts),
                self.assertNoLogs(self.hub_mod._LOGGER, level="WARNING"),
            ):
                self.assertFalse(await hub.async_update())
                self.assertTrue(hub.online)

        with (
            patch("socket.create_connection", side_effect=socket.timeout("timed out")),
            patch("time.sleep"),
            patch("time.monotonic", return_value=1215.0),
            self.assertLogs(self.hub_mod._LOGGER, level="WARNING") as warn_cm,
        ):
            self.assertFalse(await hub.async_update())
        self.assertFalse(hub.online)
        self.assertEqual(len(warn_cm.output), 1)

    async def test_power_off_two_step_pulse(self) -> None:
        hub = self.hub_mod.GTCVentHub("192.0.2.10", 502, 1)
        written: list[tuple[int, int]] = []

        async def _fake_write(address: int, value: int) -> bool:
            written.append((address, value))
            return True

        hub.async_write = _fake_write  # type: ignore[method-assign]
        with patch("asyncio.sleep"):
            ok = await hub.async_set_power(False)
        self.assertTrue(ok)
        self.assertEqual(written, [(2, 1), (2, 0)])


class TestGTCClimateContract(unittest.IsolatedAsyncioTestCase):
    """Tests for HA 2026.11+ native_* ClimateEntity contract and HA 2025.8 fallback."""

    def _reload_climate(self, native_climate: bool) -> tuple[types.ModuleType, list[str]]:
        for mod_name in list(sys.modules):
            if mod_name.startswith("custom_components.gtc_ventmachine"):
                del sys.modules[mod_name]
        warnings = _install_fake_ha(native_climate=native_climate)
        mod = importlib.import_module("custom_components.gtc_ventmachine.climate")
        return mod, warnings

    async def test_ha_2026_11_native_climate_has_zero_deprecations(self) -> None:
        climate_mod, warnings = self._reload_climate(native_climate=True)
        self.assertEqual(warnings, [])
        self.assertEqual(climate_mod.PARALLEL_UPDATES, 1)

        hub_mod = importlib.import_module("custom_components.gtc_ventmachine.hub")
        hub = hub_mod.GTCVentHub("192.0.2.10", 502, 1)
        hub.data = {
            "in_7": 65486,
            "in_31": 225,
            "in_2": 65,
            "in_3": 0,
            "in_25": 3,
            "in_32": 3,
        }
        entry = types.SimpleNamespace(entry_id="entry123")

        entity = climate_mod.GTCClimate(hub, entry)
        self.assertEqual(entity._attr_native_temperature_unit, "°C")
        self.assertEqual(entity.native_current_temperature, -5.0)
        self.assertEqual(entity.native_target_temperature, 22.5)
        self.assertEqual(entity.hvac_mode, "heat")
        self.assertEqual(entity.hvac_action, "heating")
        self.assertEqual(entity.fan_mode, "3")
        self.assertNotIn("_attr_temperature_unit", climate_mod.GTCClimate.__dict__)
        self.assertNotIn("current_temperature", climate_mod.GTCClimate.__dict__)
        self.assertNotIn("target_temperature", climate_mod.GTCClimate.__dict__)

        writes: list[tuple[int, int]] = []

        async def _fake_write(addr: int, val: int) -> bool:
            writes.append((addr, val))
            return True

        hub.async_write = _fake_write  # type: ignore[method-assign]
        await entity.async_set_temperature(temperature=24.5)
        self.assertEqual(writes, [(31, 245)])

    async def test_ha_2025_8_legacy_climate_fallback(self) -> None:
        climate_mod, _ = self._reload_climate(native_climate=False)
        hub_mod = importlib.import_module("custom_components.gtc_ventmachine.hub")
        hub = hub_mod.GTCVentHub("192.0.2.10", 502, 1)
        hub.data = {"in_7": 195, "in_31": 210}
        entry = types.SimpleNamespace(entry_id="entry123")

        entity = climate_mod.GTCClimate(hub, entry)
        self.assertEqual(entity._attr_temperature_unit, "°C")
        self.assertEqual(entity.current_temperature, 19.5)
        self.assertEqual(entity.target_temperature, 21.0)


class TestRepositoryHygiene(unittest.TestCase):
    """Validate manifest, translations parity, and brand icons layout."""

    def test_manifest_translations_and_brand_icons(self) -> None:
        manifest = json.loads((COMP_DIR / "manifest.json").read_text(encoding="utf-8"))
        keys = list(manifest.keys())
        self.assertEqual(keys[:2], ["domain", "name"])
        self.assertEqual(keys[2:], sorted(keys[2:]))

        def _flat(data: dict[str, object], prefix: str = "") -> set[str]:
            out: set[str] = set()
            for k, v in data.items():
                nk = f"{prefix}.{k}" if prefix else k
                if isinstance(v, dict):
                    out |= _flat(v, nk)
                else:
                    out.add(nk)
            return out

        strings = json.loads((COMP_DIR / "strings.json").read_text(encoding="utf-8"))
        en = json.loads((COMP_DIR / "translations" / "en.json").read_text(encoding="utf-8"))
        ru = json.loads((COMP_DIR / "translations" / "ru.json").read_text(encoding="utf-8"))
        self.assertEqual(_flat(strings), _flat(en))
        self.assertEqual(_flat(strings), _flat(ru))

        self.assertTrue((COMP_DIR / "brand" / "icon.png").is_file())
        self.assertTrue((COMP_DIR / "brand" / "icon@2x.png").is_file())
        self.assertFalse((COMP_DIR / "icon.png").exists())
        self.assertFalse((COMP_DIR / "brand" / "logo.png").exists())


if __name__ == "__main__":
    unittest.main()


