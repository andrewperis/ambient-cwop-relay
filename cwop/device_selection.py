"""Fail-closed selectors for in-memory synthetic Ambient device lists.

These are pure adapter boundaries, not Ambient clients. The REST selector uses
only an explicitly configured MAC address and returns only the matched lastData.
"""
import re
from typing import Mapping

from .core import ValidationError, normalize_ambient

_MAC = re.compile(r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}\Z')


def select_ambient_rest_last_data(devices, *, mac_address, now, normalizer=normalize_ambient):
    """Select exactly one REST ``/v1/devices`` record by configured MAC.

    The MAC must be six colon-separated hexadecimal octets. Matching is
    case-insensitive only after validating both configured and returned values.
    Top-level ``info`` and ``dateutc``, IDs, names and positions are deliberately
    ignored; freshness comes only from the required ``lastData.dateutc`` passed
    to the normalizer.
    """
    if not isinstance(mac_address, str) or not _MAC.fullmatch(mac_address):
        raise ValidationError('invalid configured Ambient MAC address')
    if not isinstance(devices, (list, tuple)):
        raise ValidationError('malformed Ambient REST device list')
    wanted = mac_address.lower()
    matches = []
    seen = set()
    for device in devices:
        if not isinstance(device, Mapping):
            raise ValidationError('malformed Ambient REST device record')
        candidate = device.get('macAddress')
        if not isinstance(candidate, str) or not _MAC.fullmatch(candidate):
            raise ValidationError('malformed Ambient REST device MAC address')
        folded = candidate.lower()
        if folded in seen:
            raise ValidationError('duplicate Ambient REST device MAC address')
        seen.add(folded)
        if folded == wanted:
            matches.append(device)
    if not matches:
        raise ValidationError('configured Ambient REST device not found')
    payload = matches[0].get('lastData')
    if not isinstance(payload, Mapping):
        raise ValidationError('malformed selected Ambient REST lastData')
    return normalizer(payload, now=now)


def select_ambient_last_data(devices, *, device_id, now):
    """Select exactly one explicitly identified device and normalize lastData.

    Names, coordinates, station identifiers and arbitrary metadata are never
    copied or used to choose a device. Errors intentionally contain no raw input.
    """
    if not isinstance(device_id, str) or not device_id.strip():
        raise ValidationError('invalid synthetic device identifier')
    if not isinstance(devices, (list, tuple)):
        raise ValidationError('malformed synthetic device list')
    matches = []
    for device in devices:
        if not isinstance(device, Mapping):
            raise ValidationError('malformed synthetic device record')
        candidate = device.get('deviceId')
        if candidate == device_id:
            matches.append(device)
    if not matches:
        raise ValidationError('synthetic device not found')
    if len(matches) != 1:
        raise ValidationError('synthetic device identifier is ambiguous')
    last_data = matches[0].get('lastData')
    if not isinstance(last_data, Mapping):
        raise ValidationError('malformed synthetic lastData')
    # Pass only the measurement payload onward; no device metadata survives.
    return normalize_ambient(last_data, now=now)
