"""The sems_cn integration."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_SCAN_INTERVAL,
    CONF_STATION_ID,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    PLATFORMS,
)
from .sems_api import SemsApi, SemsRateLimitedError

_LOGGER: logging.Logger = logging.getLogger(__package__)

_MISSING = object()

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


# ---------------------------------------------------------------------------
# Public data shape (kept compatible with sensor.py / switch.py)
# ---------------------------------------------------------------------------
#
# sensors read from ``coordinator.data.inverters[sn]`` with simple key
# access (e.g. ``inverters[sn]["pac"]``, ``inverters[sn]["etotal"]``).
# The new SEMS+ plant API returns "factor groups" (arrays of
# {"code", "data", "unit", ...}), so the coordinator flattens them into
# the legacy key shape. This preserves all existing entity unique_ids.


@dataclass(slots=True)
class SemsRuntimeData:
    """Runtime data stored on the config entry."""

    api: SemsApi
    coordinator: SemsDataUpdateCoordinator


type SemsConfigEntry = ConfigEntry[SemsRuntimeData]


@dataclass(slots=True)
class SemsData:
    """Coordinator payload shape consumed by sensors / switch."""

    inverters: dict[str, dict[str, Any]]  # SN → flattened factor dict
    # Raw plant API responses, kept verbatim for the diagnostics
    # download endpoint. Not consumed by sensors (they read the
    # flattened ``inverters`` dict), but useful when investigating
    # missing factors or unexpected values.
    raw_telecounting: dict[str, list[dict[str, Any]]]
    raw_telemetry: dict[str, list[dict[str, Any]]]
    raw_all_status: dict[str, list[dict[str, Any]]]  # station_id → device entries
    homekit: dict[str, Any] | None = None  # always None for SEMS+ plant API
    currency: str | None = None  # not exposed by plant API


async def async_setup(hass: HomeAssistant, config: dict):
    """Set up the sems_cn component."""
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SemsConfigEntry) -> bool:
    """Set up sems_cn from a config entry."""
    api = SemsApi(hass, entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD])
    coordinator = SemsDataUpdateCoordinator(hass, api, entry)
    entry.runtime_data = SemsRuntimeData(api=api, coordinator=coordinator)

    await coordinator.async_config_entry_first_refresh()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: SemsConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


# ---------------------------------------------------------------------------
# Cumulative counter zero guard
# ---------------------------------------------------------------------------


def _parse_number(value: Any) -> Decimal | None:
    """Parse a numeric API value; return None for empty/unparsable values."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


@dataclass(slots=True)
class _CounterZeroGuard:
    """Last known-good value for one cumulative counter."""

    name: str
    value: Any = None
    period: Any = None
    holding: bool = False

    def apply(self, sn: str, flat: dict[str, Any], period: Any = None) -> None:
        """Replace a transient zero with the last known-good value."""
        if period is not None and self.period != period:
            self.period = period
            self.value = None
            self.holding = False

        current = flat.get(self.name)
        parsed = _parse_number(current)
        if parsed is None:
            # Absent, empty, or unparsable: never overwrite the cached value.
            return
        if parsed == 0:
            if self.value is None:
                return
            if not self.holding:
                self.holding = True
                _LOGGER.warning(
                    "Ignoring transient zero %s for inverter %s; keeping %s",
                    self.name,
                    sn,
                    self.value,
                )
            flat[self.name] = self.value
            return

        self.holding = False
        self.value = current


class _EnergyZeroGuard:
    """Zero guards for the cumulative counters of one inverter."""

    def __init__(self) -> None:
        self.etotal = _CounterZeroGuard("etotal")
        self.eday = _CounterZeroGuard("eday")
        self.month_total = _CounterZeroGuard("thismonthetotle")
        self.hour_total = _CounterZeroGuard("hour_total")

    def apply(self, sn: str, flat: dict[str, Any], today: date) -> None:
        """Guard every cumulative counter in a flattened inverter dict.

        SEMS+ occasionally reports ``0`` for cumulative counters even while
        the inverter status is online/running. Because the energy and hour
        sensors use ``total_increasing``, Home Assistant interprets that drop
        as a meter reset and adds the previous total to long-term statistics
        a second time. Hold the last positive value instead. ``eday`` and
        ``thismonthetotle`` legitimately reset to ``0`` when the local day or
        month rolls over, so their guards are scoped to that period.
        """
        self.etotal.apply(sn, flat)
        self.hour_total.apply(sn, flat)
        self.eday.apply(sn, flat, today)
        self.month_total.apply(sn, flat, (today.year, today.month))


# ---------------------------------------------------------------------------
# Coordinator
# ---------------------------------------------------------------------------


class SemsDataUpdateCoordinator(DataUpdateCoordinator[SemsData]):
    """Polls the SEMS+ plant API and flattens results into SemsData."""

    def __init__(self, hass: HomeAssistant, api: SemsApi, entry: ConfigEntry) -> None:
        self.api = api
        self.station_id = entry.data.get(CONF_STATION_ID)
        self._energy_guards: dict[str, _EnergyZeroGuard] = {}
        update_interval = timedelta(
            seconds=entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=update_interval,
        )

    async def _async_update_data(self) -> SemsData:
        """Refresh all station/inverter data and flatten to the legacy shape."""
        try:
            data = await self.hass.async_add_executor_job(self._refresh)
        except SemsRateLimitedError as err:
            raise UpdateFailed(
                f"SEMS API rate limited (retry after {err.retry_after}s)"
            ) from err
        except Exception as err:
            raise UpdateFailed(f"Error communicating with API: {err}") from err

        if not data["inverters"]:
            raise UpdateFailed(
                "SEMS API returned no inverter data — check station id or login."
            )
        return SemsData(
            inverters=data["inverters"],
            raw_telecounting=data.get("raw_telecounting", {}),
            raw_telemetry=data.get("raw_telemetry", {}),
            raw_all_status=data.get("raw_all_status", {}),
            homekit=None,
            currency=None,
        )

    # ----- sync refresh, run in executor ------------------------------------

    def _refresh(self) -> dict[str, Any]:
        """Pull stations, devices, telecounting, telemetry. Flatten to
        ``{sn: legacy_key_dict}`` so sensors don't need changes."""
        stations = self.api.get_stations()
        if not stations:
            return {
                "inverters": {},
                "raw_telecounting": {},
                "raw_telemetry": {},
                "raw_all_status": {},
            }

        if self.station_id:
            stations = [
                station for station in stations if station.get("id") == self.station_id
            ]

        inverters: dict[str, dict[str, Any]] = {}
        raw_telecounting: dict[str, list[dict[str, Any]]] = {}
        raw_telemetry: dict[str, list[dict[str, Any]]] = {}
        raw_all_status: dict[str, list[dict[str, Any]]] = {}
        today = dt_util.now().date()
        for station in stations:
            station_id = station.get("id")
            if not isinstance(station_id, str):
                continue
            devices = self.api.get_devices(station_id)
            if not devices:
                continue
            raw_all_status[station_id] = devices
            for entry in devices:
                if entry.get("deviceType") != "INVERTER":
                    continue
                # Read the group-level status from the first
                # statusDetailList entry. The same status is repeated
                # inside detailMap[sn].status but reading it from the
                # group avoids one level of indirection.
                status_group = entry.get("statusDetailList") or []
                if not status_group:
                    _LOGGER.debug(
                        "device entry for station %s has empty statusDetailList; "
                        "status will be missing",
                        station_id,
                    )
                    status_value: Any = None
                else:
                    raw_status = status_group[0].get("status")
                    if raw_status is None:
                        _LOGGER.debug(
                            "statusDetailList[0] has no 'status' field for "
                            "station %s — inverter entry: %s",
                            station_id,
                            entry,
                        )
                    status_value = raw_status

                sn_list = status_group[0].get("snList") if status_group else None
                if not sn_list:
                    _LOGGER.debug(
                        "station %s device entry has no snList[0]; entry: %s",
                        station_id,
                        entry,
                    )
                    continue
                sn = sn_list[0]

                # Per-inverter refresh.
                telecounting = self.api.get_telecounting(sn, station_id) or []
                telemetry = self.api.get_telemetry(sn, station_id) or []
                # /information is best-effort: get_information is
                # 24h-cached on the client and returns None on any
                # failure, so the coordinator never blocks on it.
                information = self.api.get_information(sn, station_id) or []

                flat = _flatten_inverter(
                    sn=sn,
                    station=station,
                    status=status_value,
                    telecounting_groups=telecounting,
                    telemetry_groups=telemetry,
                    information_factors=information,
                )
                guard = self._energy_guards.setdefault(sn, _EnergyZeroGuard())
                guard.apply(sn, flat, today)
                inverters[sn] = flat
                raw_telecounting[sn] = telecounting
                raw_telemetry[sn] = telemetry

        return {
            "inverters": inverters,
            "raw_telecounting": raw_telecounting,
            "raw_telemetry": raw_telemetry,
            "raw_all_status": raw_all_status,
        }


# ---------------------------------------------------------------------------
# Flatten helpers: new plant API factor groups → legacy flat dict
# ---------------------------------------------------------------------------


def _flatten_factors(groups: list[dict]) -> dict[str, Any]:
    """Return ``{factor_code: value}`` for every factor in every group.

    Useful as a fallback for ``get_value_from_path``. Does not collapse
    duplicate codes; later groups overwrite earlier ones.
    """
    flat: dict[str, Any] = {}
    for group in groups or []:
        for factor in group.get("factors") or []:
            code = factor.get("code")
            if not code:
                continue
            flat[code] = factor.get("data")
    return flat


def _find_factor(groups: list[dict], code: str) -> Any:
    """Return ``data`` for the first factor whose ``code`` matches, else None."""
    for group in groups or []:
        for factor in group.get("factors") or []:
            if factor.get("code") == code:
                return factor.get("data")
    return None


def _flatten_inverter(
    *,
    sn: str,
    station: dict,
    status: Any,
    telecounting_groups: list[dict],
    telemetry_groups: list[dict],
    information_factors: list[dict] | None = None,
) -> dict[str, Any]:
    """Build the legacy per-inverter dict shape from plant-API groups.

    Maps new factor codes → old field names that the existing sensors
    read. Everything not in this map (newly exposed data) is still
    available via the flat-factor helper at the bottom.
    """
    tc = _flatten_factors(telecounting_groups)
    tl = _flatten_factors(telemetry_groups)
    # /information returns a flat (un-grouped) list of factor entries
    # {code, data, ...}, not a list of groups. Flatten it the same way
    # but without the inner ``factors`` wrapper.
    info: dict[str, Any] = {}
    for entry in information_factors or []:
        code = entry.get("code")
        if code:
            info[code] = entry.get("data")

    def num(value: Any) -> Any:
        """Pass-through; legacy sensors handle string→Decimal themselves."""
        return value

    def factor_value(factors: dict[str, Any], code: str) -> Any:
        """Return a factor value, preserving the difference between absent and null."""
        return factors[code] if code in factors else _MISSING

    def first_non_empty_factor(*values: Any) -> Any:
        """Return the first non-empty factor, while preserving present empties.

        Some values, notably pAc, can be exposed by both telemetry and
        telecounting. Prefer the first usable value, but if all present values
        are null/empty, return a present empty value so power normalization can
        turn it into 0 W. If no source contains the factor, keep it missing.
        """
        first_empty = _MISSING
        for value in values:
            if value is _MISSING:
                continue
            if first_empty is _MISSING:
                first_empty = value
            if value is not None and value != "":
                return value
        return first_empty

    def zero_when_empty(value: Any) -> Any:
        """Return 0 for present-but-empty live electrical measurements."""
        if value is _MISSING:
            return value
        if value is None or value == "":
            return "0"
        return value

    def zero_when_offline(value: Any) -> Any:
        """Treat present-but-empty cumulative counters as missing while the
        inverter is offline.

        When the inverter is offline the plant API sometimes returns "0" or
        empty strings for cumulative counters like proPvStatsTotal. For
        total_increasing energy sensors this would otherwise be reported as
        0, which Home Assistant's Energy dashboard interprets as a meter
        reset and inflates the previous total as a one-off generation spike.

        Normalize such offline zeros to None so sensors report unavailable
        instead. Counters for an inverter that is running (or whose status
        is unknown) pass through unchanged, so a brand-new install with a
        legitimate etotal of 0 still publishes 0.
        """
        if value is _MISSING:
            return value
        if status != 0:
            return value
        if value is None or value == "" or value == "0" or value == 0:
            return None
        return value

    def kw_to_w(value: Any) -> Any:
        """Convert a kW / kVar value to W / var so the legacy sensor
        (whose native_unit_of_measurement is WATT / VAR) reads the same
        magnitude the old gopsapi API returned.

        The plant API reports active / reactive / per-MPPT power in kW,
        whereas the legacy API returned watts. Multiplying by 1000 keeps
        the value stable for users who upgrade from v1.x.

        When the inverter is offline, the plant API returns null or an empty
        string for live power factors such as pAc while still declaring the
        unit as kW. Treat present-but-empty power factors as zero so Home
        Assistant shows 0 W instead of an unavailable power entity. Missing
        factors and unparsable non-empty values pass through unchanged.
        """
        value = zero_when_empty(value)
        if value is _MISSING:
            return value
        if value == "0":
            return value
        try:
            return str(float(value) * 1000.0)
        except (TypeError, ValueError):
            return value

    flat: dict[str, Any] = {
        "sn": sn,
        "name": sn,  # legacy used inverter name; fall back to SN
        "status": num(status),
        # telecounting (power & history)
        "capacity": num(tc.get("ratedPower")),
        "eday": zero_when_offline(num(tc.get("proPvStatsToday"))),
        "etotal": zero_when_offline(num(tc.get("proPvStatsTotal"))),
        "hour_total": zero_when_offline(num(tl.get("hTotal"))),
        "thismonthetotle": zero_when_offline(num(tc.get("proPvStatsMonth"))),
        # telemetry (live operating data) — kW / kVar factors converted to W / var
        "pac": kw_to_w(
            first_non_empty_factor(factor_value(tl, "pAc"), factor_value(tc, "pAc"))
        ),
        "qac": kw_to_w(factor_value(tl, "qAc")),
        "temperature": num(tl.get("Temperature")),
        "gridpf": num(tl.get("gridPF")),
        "fac": zero_when_empty(factor_value(tl, "Fac")),
        # Three-phase voltages / currents (AC group)
        "vac1": zero_when_empty(factor_value(tl, "PHASE-A:Vac")),
        "vac2": zero_when_empty(factor_value(tl, "PHASE-B:Vac")),
        "vac3": zero_when_empty(factor_value(tl, "PHASE-C:Vac")),
        "iac1": zero_when_empty(factor_value(tl, "PHASE-A:Iac")),
        "iac2": zero_when_empty(factor_value(tl, "PHASE-B:Iac")),
        "iac3": zero_when_empty(factor_value(tl, "PHASE-C:Iac")),
        # MPPT PV inputs (PV group)
        "vpv1": zero_when_empty(factor_value(tl, "MPPT-1:Vpv")),
        "vpv2": zero_when_empty(factor_value(tl, "MPPT-2:Vpv")),
        "ipv1": zero_when_empty(factor_value(tl, "MPPT-1:Ipv")),
        "ipv2": zero_when_empty(factor_value(tl, "MPPT-2:Ipv")),
        "ppv1": kw_to_w(factor_value(tl, "MPPT-1:Ppv")),
        "ppv2": kw_to_w(factor_value(tl, "MPPT-2:Ppv")),
        # Pass-through for any MPPT-3 / MPPT-4 on 4-MPPT inverters.
        "vpv3": zero_when_empty(factor_value(tl, "MPPT-3:Vpv")),
        "vpv4": zero_when_empty(factor_value(tl, "MPPT-4:Vpv")),
        "ipv3": zero_when_empty(factor_value(tl, "MPPT-3:Ipv")),
        "ipv4": zero_when_empty(factor_value(tl, "MPPT-4:Ipv")),
        "ppv3": kw_to_w(factor_value(tl, "MPPT-3:Ppv")),
        "ppv4": kw_to_w(factor_value(tl, "MPPT-4:Ppv")),
        # Battery (single-battery fallback path for hybrid inverters)
        "vbattery1": num(tl.get("batteryVoltage")),
        "ibattery1": num(tl.get("batteryCurrent")),
        "soc": num(tl.get("soc")),
        "soh": num(tl.get("soh")),
        "pbattery": kw_to_w(factor_value(tl, "pBattery")),
        # Station-level fields the legacy sensors used to read from
        # ``inverter_full``.
        "station_id": station.get("id"),
        "station_name": station.get("name"),
        "installed_power": station.get("installedPower"),
        # Static per-inverter metadata from /information (cached 24h
        # by SemsApi). modelType is e.g. "GW10K-SDT-30", safetyVersion
        # is e.g. "V1.08.08". Both are absent on the plant API's
        # /telemetry response, so the device card used to show
        # "unknown" for model/sw_version before this field existed.
        "model_type": num(info.get("modelType")),
        "safety_version": num(info.get("safetyVersion")),
    }

    # Drop None values so legacy sensors' ``empty_value`` logic still works
    # for fields the new API doesn't return (e.g. income sensors).
    return {k: v for k, v in flat.items() if v is not None and v is not _MISSING}


# Type alias to make type inference working for pylance
type SemsCoordinator = SemsDataUpdateCoordinator
