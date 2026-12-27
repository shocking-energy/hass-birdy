"""A failed start-up must be retried, and must leave nothing running.

25 Dec 2026, David's site: the Pi rebooted before DNS was up, the token
refresh in `HaMaster.async_start()` failed once, `async_setup_entry`
re-raised the raw error, and Home Assistant never tried again. HA ran for
12 hours publishing nothing. HA retries a setup only when it raises
`ConfigEntryNotReady`.

`__init__.py` needs Home Assistant, which isn't a test dependency, so HA
and the package's own sub-modules are stubbed before it is loaded.
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path

import pytest

BIRDY = Path(__file__).resolve().parents[1] / "custom_components" / "birdy_ha"
PKG = "birdy_ha_init_under_test"


class ConfigEntryNotReady(Exception):
    pass


class _Transport:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class _Master:
    """Stands in for HaMaster. `fail_with` makes async_start raise."""

    fail_with: BaseException | None = None
    made: list["_Master"] = []

    def __init__(self, hass, entry):
        self.transport = _Transport()
        self.started = False
        self.stopped = False
        _Master.made.append(self)

    async def async_start(self):
        if _Master.fail_with is not None:
            raise _Master.fail_with
        self.started = True

    async def async_stop(self):
        self.stopped = True


class _Coordinator:
    fail_with: BaseException | None = None

    def __init__(self, hass, master):
        self.master = master

    async def async_config_entry_first_refresh(self):
        if _Coordinator.fail_with is not None:
            raise _Coordinator.fail_with


class _SettingsCoordinator(_Coordinator):
    async def async_config_entry_first_refresh(self):
        return None


def _load_init():
    def stub(name, **attrs):
        mod = types.ModuleType(name)
        mod.__path__ = []
        for k, v in attrs.items():
            setattr(mod, k, v)
        sys.modules[name] = mod
        return mod

    saved = {k: v for k, v in sys.modules.items()
             if k.startswith("homeassistant") or k.startswith(PKG)}

    class Platform:
        SENSOR = "sensor"; BINARY_SENSOR = "binary_sensor"; SWITCH = "switch"
        NUMBER = "number"; TIME = "time"; SELECT = "select"

    stub("homeassistant")
    stub("homeassistant.config_entries", ConfigEntry=object)
    stub("homeassistant.const", Platform=Platform)
    stub("homeassistant.core", HomeAssistant=object)
    stub("homeassistant.exceptions", ConfigEntryNotReady=ConfigEntryNotReady)

    spec = importlib.util.spec_from_file_location(
        PKG, BIRDY / "__init__.py", submodule_search_locations=[str(BIRDY)])
    mod = importlib.util.module_from_spec(spec)
    sys.modules[PKG] = mod
    stub(f"{PKG}._lib_patches", apply_all=lambda: None)
    stub(f"{PKG}.const", DOMAIN="birdy_ha", FEATURE_CONTROL_ENTITIES=True,
         CONTROL_ENTITY_OVERRIDE_ENV="BIRDY_HA_CONTROLS_ENABLED",
         CONTROL_ENTITY_NAMES={})
    stub(f"{PKG}.coordinator", BirdyCoordinator=_Coordinator,
         BirdySettingsCoordinator=_SettingsCoordinator)
    stub(f"{PKG}.runtime", HaMaster=_Master)
    try:
        spec.loader.exec_module(mod)
    finally:
        # Leave sys.modules as the other test files expect to find it.
        for k in [k for k in sys.modules
                  if k.startswith("homeassistant") or k.startswith(PKG)]:
            del sys.modules[k]
        sys.modules.update(saved)
    return mod


init = _load_init()


class _Entries:
    def __init__(self):
        self.forwarded = False

    async def async_forward_entry_setups(self, entry, platforms):
        self.forwarded = True


class _Hass:
    def __init__(self):
        self.data = {}
        self.config_entries = _Entries()


class _Entry:
    entry_id = "e1"


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    _Master.fail_with = None
    _Master.made = []
    _Coordinator.fail_with = None

    async def no_icon(hass):
        return None

    monkeypatch.setattr(init, "_register_icon_static_path", no_icon)
    monkeypatch.setattr(init, "_migrate_entity_names", lambda hass, entry: None)


def _setup(hass):
    return asyncio.run(init.async_setup_entry(hass, _Entry()))


def test_network_failure_at_startup_asks_ha_to_retry():
    """The 25 Dec failure: DNS not up, so the token refresh raised OSError."""
    _Master.fail_with = OSError(None, "Could not contact DNS servers")
    hass = _Hass()
    with pytest.raises(ConfigEntryNotReady) as err:
        _setup(hass)
    assert "Could not contact DNS servers" in str(err.value)
    assert isinstance(err.value.__cause__, OSError)
    assert hass.data == {}
    assert hass.config_entries.forwarded is False


def test_any_startup_error_is_retried_not_fatal():
    """An unattended box must never be left dead by one bad start."""
    for exc in (RuntimeError("No inverter found on the LAN."),
                asyncio.TimeoutError(), ValueError("unexpected")):
        _Master.fail_with = exc
        with pytest.raises(ConfigEntryNotReady):
            _setup(_Hass())


def test_failed_master_is_stopped_and_its_dongle_connection_closed():
    """The retry builds a new HaMaster; the dongle serves one client."""
    _Master.fail_with = OSError("down")
    with pytest.raises(ConfigEntryNotReady):
        _setup(_Hass())
    (master,) = _Master.made
    assert master.stopped is True
    assert master.transport.closed is True


def test_cleanup_copes_with_no_transport_and_a_stop_that_raises():
    _Master.fail_with = OSError("down")

    async def bad_stop(self):
        raise RuntimeError("stop blew up")

    orig = _Master.async_stop
    _Master.async_stop = bad_stop
    try:
        with pytest.raises(ConfigEntryNotReady):
            _setup(_Hass())
    finally:
        _Master.async_stop = orig

    master = _Master(None, None)
    master.transport = None
    asyncio.run(init._abandon_master(master))   # must not raise
    assert master.stopped is True


def test_first_refresh_failure_stops_the_running_master():
    """Otherwise the retry's poll loop runs beside the first one."""
    _Coordinator.fail_with = ConfigEntryNotReady("first refresh failed")
    hass = _Hass()
    with pytest.raises(ConfigEntryNotReady):
        _setup(hass)
    (master,) = _Master.made
    assert master.started is True
    assert master.stopped is True
    assert master.transport.closed is True
    assert hass.data == {}


def test_clean_startup_is_unchanged():
    hass = _Hass()
    assert _setup(hass) is True
    (master,) = _Master.made
    assert master.started is True and master.stopped is False
    assert master.transport.closed is False
    assert hass.data["birdy_ha"]["e1"]["master"] is master
    assert hass.config_entries.forwarded is True
