"""SkyWatch plane-spotting sightings.

SkyWatch (a Connect IQ watch-app) logs each aircraft sighting as a lap in a
"Plane Spotting" FIT activity, with the aircraft data in lap developer fields.

A Connect IQ bug means those files never carry the developer_data_id /
field_description records that name and type developer fields, so the lap fields
can't be decoded normally (see CLAUDE.md). `register_dev_fields` injects the
known schema into a FitFile so they decode; `is_plane_spotting_file` gates that
(and the extraction) to genuine SkyWatch activities so no other activity is ever
injected or misparsed. `extract_sighting` then maps the dev fields into a flat
plane_sighting row (splitting the packed telemetry/route strings, nulling the
watch's 0.0 unknown-value sentinels, and carrying message_index/lap_trigger so
the trailing session_end duplicate lap stays filterable downstream).
"""

from fitparse import FitFile
from fitparse.base import BASE_TYPES
from fitparse.records import DevField
from fitparse.utils import FitParseError

_STRING, _FLOAT32, _UINT8 = 0x07, 0x88, 0x02
HEARTBEAT_FIELD = "active"
SPORT_PROFILE_NAME = "Plane Spotting"
_DEV_DATA_INDEX = 0

# field id -> (name, FIT base type), mirroring skywatch SightingLog.mc. Field 15 is
# the RECORD heartbeat (`active`); the rest are the lap sighting fields. Injected
# into fitparse for files that don't self-describe (reaching into fitparse
# internals — grafit and the fork are co-maintained).
_DEV_PROFILE = {
    0: ("callsign", _STRING),
    1: ("icao24", _STRING),
    2: ("registration", _STRING),
    3: ("type", _STRING),
    4: ("user_lat", _FLOAT32),
    5: ("user_lon", _FLOAT32),
    6: ("distance", _FLOAT32),
    7: ("altitude", _FLOAT32),
    8: ("route", _STRING),
    9: ("operator", _STRING),
    10: ("description", _STRING),
    11: ("owner_country", _STRING),
    12: ("telemetry", _STRING),
    13: ("aircraft_lat", _FLOAT32),
    14: ("aircraft_lon", _FLOAT32),
    15: (HEARTBEAT_FIELD, _UINT8),
    16: ("category", _STRING),
}

DEV_FIELDS = frozenset(name for name, _bt in _DEV_PROFILE.values() if name != HEARTBEAT_FIELD)

_SIGNATURE = ("icao24", "callsign")


def is_plane_spotting_file(fit_path):
    """True only for a genuine SkyWatch activity, so no other activity is injected
    with — or misparsed against — the SkyWatch schema. SkyWatch writes its session
    (named "Plane Spotting") before any record/lap; normal activities write the
    session last, so reaching a record/lap first means it isn't SkyWatch."""
    try:
        fit = FitFile(str(fit_path), check_developer_data=False)
        for msg in fit.get_messages():
            if msg.name == "file_id":
                if msg.get_value("type") != "activity":
                    return False
            elif msg.name == "session":
                return msg.get_value("sport_profile_name") == SPORT_PROFILE_NAME
            elif msg.name in ("record", "lap"):
                return False
    except FitParseError:
        return False
    return False


def register_dev_fields(fit):
    """Seed the SkyWatch developer-field schema so a file lacking the
    developer_data_id/field_description records still decodes. A file that does
    carry them overrides this — its developer_data_id resets the index."""
    fit._append_dev_data_id(_DEV_DATA_INDEX)
    fields = fit.dev_types[_DEV_DATA_INDEX]["fields"]
    for def_num, (name, base_type_id) in _DEV_PROFILE.items():
        fields[def_num] = DevField(
            dev_data_index=_DEV_DATA_INDEX,
            def_num=def_num,
            type=BASE_TYPES[base_type_id],
            name=name,
            units=None,
            native_field_num=None,
        )


def _clean(value):
    if isinstance(value, str):
        return value.strip() or None
    return value


def _to_float(token):
    try:
        return float(token.strip())
    except (ValueError, AttributeError):
        return None


def _split_telemetry(value):
    parts = (value.split("/") if value else []) + ["", "", "", ""]
    return _to_float(parts[0]), _to_float(parts[1]), _to_float(parts[2]), _clean(parts[3])


# Dev fields must carry a value on every lap, so the watch writes 0.0 for unknown
# coordinates, distance and altitude (see SightingLog.mc). Null them here so a
# GPS-less sighting doesn't put markers on Null Island or a 0 km "closest" row in
# the stats. An exact 0.0 on a single axis is kept — only the full pair is the
# sentinel.
def _coord_pair(lat, lon):
    if lat == 0.0 and lon == 0.0:
        return None, None
    return lat, lon


def _nonzero(value):
    return None if value == 0.0 else value


def _split_route(value):
    value = _clean(value)
    if not value or "-" not in value:
        return value, None, None
    dep, _, arr = value.partition("-")
    return value, _clean(dep), _clean(arr)


def is_skywatch_dev_field(field_data):
    """SkyWatch developer fields (sighting + heartbeat) — intercepted before overflow."""
    return field_data.field_type == "devfield" and (
        field_data.name in DEV_FIELDS or field_data.name == HEARTBEAT_FIELD
    )


def extract_sighting(message, file_hash, timestamp):
    """Return a plane_sighting row for a SkyWatch lap, or None for an ordinary lap."""
    dev = {
        fd.name: fd.value
        for fd in message.fields
        if fd.field_type == "devfield" and fd.name in DEV_FIELDS
    }
    if not any(key in dev for key in _SIGNATURE):
        return None

    route, dep, arr = _split_route(dev.get("route"))
    speed, track, vertical_rate, squawk = _split_telemetry(dev.get("telemetry"))
    user_lat, user_lon = _coord_pair(dev.get("user_lat"), dev.get("user_lon"))
    aircraft_lat, aircraft_lon = _coord_pair(dev.get("aircraft_lat"), dev.get("aircraft_lon"))

    return {
        "file_hash": file_hash,
        "timestamp": timestamp,
        "message_index": message.get_value("message_index"),
        "lap_trigger": message.get_value("lap_trigger"),
        "callsign": _clean(dev.get("callsign")),
        "icao24": _clean(dev.get("icao24")),
        "registration": _clean(dev.get("registration")),
        "aircraft_type": _clean(dev.get("type")),
        "category": _clean(dev.get("category")),
        "user_lat": user_lat,
        "user_lon": user_lon,
        "aircraft_lat": aircraft_lat,
        "aircraft_lon": aircraft_lon,
        "distance_km": _nonzero(dev.get("distance")),
        "altitude_m": _nonzero(dev.get("altitude")),
        "route": route,
        "dep": dep,
        "arr": arr,
        "operator": _clean(dev.get("operator")),
        "description": _clean(dev.get("description")),
        "owner_country": _clean(dev.get("owner_country")),
        "speed_ms": speed,
        "track_deg": track,
        "vertical_rate_ms": vertical_rate,
        "squawk": squawk,
    }
