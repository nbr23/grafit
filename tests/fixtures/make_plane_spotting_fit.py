"""Generate plane-spotting FIT fixtures.

`build()` produces two variants, built in-memory by the conftest fixtures at test
time — the binaries are never committed (they're gitignored; running this as a
script writes them next to it for ad-hoc inspection only):

- plane_spotting.fit      — self-describing (developer_data_id + a field_description
                            per developer field): the shape these files *would* have
                            if the recorder wrote the descriptors.
- plane_spotting_raw.fit  — the real-world shape: NO developer_data_id and no lap
                            field_descriptions (only the orphan `active` RECORD-field
                            descriptor), so it only decodes via grafit's schema
                            injection. Mirrors the files a real Fenix produces.

Both carry an early `session` named "Plane Spotting" (grafit's detector keys off it),
a lap definition with the developer fields, three lap data messages (two distinct
sightings + the trailing session_end duplicate), and a short heartbeat record stream.
"""

import struct
import uuid
from pathlib import Path

from fitparse.records import Crc

ENUM, UINT8, UINT16, UINT32, STRING, FLOAT32, BYTE = (
    0x00,
    0x02,
    0x84,
    0x86,
    0x07,
    0x88,
    0x0D,
)

FILE_ID, SESSION, LAP, RECORD, FIELD_DESCRIPTION, DEVELOPER_DATA_ID = 0, 18, 19, 20, 206, 207
# Invented application id: the decoder ignores it, it just has to be present and stable.
APP_ID = uuid.UUID("0f4d3c2b-1a69-4e57-b8d0-2c7e91a4f6bd")

# RECORD heartbeat field the recorder writes to coax out the lap descriptors.
HEARTBEAT = (15, "active", UINT8, 1, "")

# (def_num, name, base_type, size, units) — mirrors the recorder's field list plus
# the aircraft_lat/lon fields.
DEV_FIELDS = [
    (0, "callsign", STRING, 9, ""),
    (1, "icao24", STRING, 8, ""),
    (2, "registration", STRING, 12, ""),
    (3, "type", STRING, 8, ""),
    (4, "user_lat", FLOAT32, 4, "deg"),
    (5, "user_lon", FLOAT32, 4, "deg"),
    (6, "distance", FLOAT32, 4, "km"),
    (7, "altitude", FLOAT32, 4, "m"),
    (8, "route", STRING, 12, ""),
    (9, "operator", STRING, 32, ""),
    (10, "description", STRING, 32, ""),
    (11, "owner_country", STRING, 32, ""),
    (12, "telemetry", STRING, 24, ""),
    (13, "aircraft_lat", FLOAT32, 4, "deg"),
    (14, "aircraft_lon", FLOAT32, 4, "deg"),
    (16, "category", STRING, 4, ""),
]

LAP_NATIVE = [(253, UINT32, 4), (2, UINT32, 4), (254, UINT16, 2), (24, ENUM, 1)]
T0 = 1150940993  # FIT epoch seconds (2026-06-20)


def definition(local, global_num, native, dev=None):
    out = bytearray([0x40 | (0x20 if dev else 0x00) | local, 0x00, 0x00])
    out += struct.pack("<H", global_num)
    out.append(len(native))
    for def_num, base, size in native:
        out += bytes([def_num, size, base])
    if dev:
        out.append(len(dev))
        for def_num, size in dev:
            out += bytes([def_num, size, 0])
    return bytes(out)


def fit_string(value, size):
    raw = (value or "").encode("utf-8")[: size - 1]
    return raw + b"\x00" * (size - len(raw))


def session_msg():
    out = bytearray(definition(5, SESSION, [(253, UINT32, 4), (110, STRING, 24)]))
    out += bytes([5]) + struct.pack("<I", T0) + fit_string("Plane Spotting", 24)
    return bytes(out)


def field_descriptions(specs):
    out = bytearray(
        definition(
            2,
            FIELD_DESCRIPTION,
            [(0, UINT8, 1), (1, UINT8, 1), (2, UINT8, 1), (3, STRING, 32), (8, STRING, 16)],
        )
    )
    for def_num, name, base, _size, units in specs:
        out += bytes([2, 0, def_num, base]) + fit_string(name, 32) + fit_string(units, 16)
    return bytes(out)


def lap_data(timestamp, start_time, message_index, trigger, sighting):
    out = bytearray([3])
    out += struct.pack("<I", timestamp)
    out += struct.pack("<I", start_time)
    out += struct.pack("<H", message_index)
    out += bytes([trigger])
    for _def_num, name, base, size, _units in DEV_FIELDS:
        value = sighting[name]
        out += struct.pack("<f", value) if base == FLOAT32 else fit_string(value, size)
    return bytes(out)


def laps():
    out = bytearray(definition(3, LAP, LAP_NATIVE, [(f[0], f[3]) for f in DEV_FIELDS]))
    out += lap_data(T0, T0, 0, 0, SIGHTING_A)
    out += lap_data(T0 + 60, T0 + 1, 1, 0, SIGHTING_B)
    out += lap_data(T0 + 65, T0 + 61, 2, 7, SIGHTING_B)
    return bytes(out)


def heartbeat_records():
    out = bytearray(definition(4, RECORD, [(253, UINT32, 4)], [(HEARTBEAT[0], HEARTBEAT[3])]))
    out += bytes([4]) + struct.pack("<I", T0 + 2) + bytes([1])
    out += bytes([4]) + struct.pack("<I", T0 + 3) + bytes([2])
    return bytes(out)


# Synthetic scene: the observer stands at Newark Liberty Airport (EWR)
SIGHTING_A = {
    "callsign": "AFR064",
    "icao24": "39d2b2",
    "registration": "F-HUVS",
    "type": "A359",
    "user_lat": 40.6895,
    "user_lon": -74.1745,
    "distance": 11.52166,
    "altitude": 868.68,
    "route": "CDG-EWR",
    "operator": "Air France",
    "description": "AIRBUS A350-900",
    "owner_country": "France",
    "telemetry": "106.5/198/-6.2/0727",
    "aircraft_lat": 40.7792,
    "aircraft_lon": -74.2609,
    "category": "A5",
}
SIGHTING_B = {
    "callsign": "BAW117",
    "icao24": "400abc",
    "registration": "G-XWBA",
    "type": "B78X",
    "user_lat": 40.6895,
    "user_lon": -74.1745,
    "distance": 5.04,
    "altitude": 3048.0,
    "route": "JFK-LHR",
    "operator": "British Airways",
    "description": "BOEING 787-10",
    "owner_country": "United Kingdom",
    "telemetry": "120.0/45/2.5/1234",
    "aircraft_lat": 40.7333,
    "aircraft_lon": -74.0970,
    "category": "A5",
}


def build(self_describing=True):
    records = bytearray()
    records += definition(0, FILE_ID, [(0, ENUM, 1), (1, UINT16, 2), (4, UINT32, 4)])
    records += bytes([0, 4]) + struct.pack("<H", 1) + struct.pack("<I", T0)
    records += session_msg()
    if self_describing:
        records += definition(1, DEVELOPER_DATA_ID, [(1, BYTE, 16), (3, UINT8, 1)])
        records += bytes([1]) + APP_ID.bytes + bytes([0])
        records += field_descriptions(DEV_FIELDS + [HEARTBEAT])
    records += laps()
    if not self_describing:
        # plane2.fit shape: the orphan RECORD-field descriptor only, no developer_data_id.
        records += field_descriptions([HEARTBEAT])
    records += heartbeat_records()

    header = struct.pack("<BBHI", 12, 0x20, 2192, len(records)) + b".FIT"
    crc = Crc.calculate(header + records)
    return header + bytes(records) + struct.pack("<H", crc)


if __name__ == "__main__":
    base = Path(__file__).parent
    (base / "plane_spotting.fit").write_bytes(build(self_describing=True))
    (base / "plane_spotting_raw.fit").write_bytes(build(self_describing=False))
    print("wrote plane_spotting.fit (self-describing) and plane_spotting_raw.fit (injection-only)")
