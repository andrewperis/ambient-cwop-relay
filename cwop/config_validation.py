"""Offline validation for explicitly supplied CWOP relay settings.

This module only validates a mapping. It does not load files or environment
variables, discover station/device identities, handle credentials, or enable I/O.
"""
from dataclasses import dataclass
import math
import re
from typing import Mapping

from .core import ValidationError
from .device_selection import _MAC

_STATION_ID = re.compile(r"[A-Z0-9]{3,6}\Z")
_REQUIRED = frozenset({
    "station_id", "ambient_mac", "latitude", "longitude",
    "max_age_seconds", "request_timeout_seconds",
})


@dataclass(frozen=True)
class RelaySettings:
    """Validated values supplied directly by the caller; not operational approval."""
    station_id: str
    ambient_mac: str
    latitude: float
    longitude: float
    max_age_seconds: float
    request_timeout_seconds: float


def _number(value, *, name, minimum, maximum):
    # bool is an int subclass, but is not a meaningful numeric setting here.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError("invalid relay configuration")
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        raise ValidationError("invalid relay configuration") from None
    if not math.isfinite(number) or not minimum <= number <= maximum:
        raise ValidationError("invalid relay configuration")
    return number


def validate_settings(values: Mapping) -> RelaySettings:
    """Validate complete, explicit, offline settings without echoing input values.

    Safe numeric bounds: geographic coordinates, observation age up to 10 minutes,
    and request timeout from 0.1 to 10 seconds. No defaults or identity inference.
    Unknown keys (including credential-like keys) are rejected, never retained.
    """
    if not isinstance(values, Mapping) or set(values) != _REQUIRED:
        raise ValidationError("invalid relay configuration")
    station_id = values.get("station_id")
    mac = values.get("ambient_mac")
    if (not isinstance(station_id, str) or not _STATION_ID.fullmatch(station_id)
            or not isinstance(mac, str) or not _MAC.fullmatch(mac)):
        raise ValidationError("invalid relay configuration")
    return RelaySettings(
        station_id=station_id,
        ambient_mac=mac.lower(),
        latitude=_number(values["latitude"], name="latitude", minimum=-90, maximum=90),
        longitude=_number(values["longitude"], name="longitude", minimum=-180, maximum=180),
        max_age_seconds=_number(values["max_age_seconds"], name="max_age_seconds", minimum=1, maximum=600),
        request_timeout_seconds=_number(values["request_timeout_seconds"], name="request_timeout_seconds", minimum=0.1, maximum=10),
    )
