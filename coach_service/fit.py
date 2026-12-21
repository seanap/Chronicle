"""Bounded FIT reader for single-session runs. Identifiers and positions stay local."""

import datetime as dt
import hashlib
import io
import os
import struct
import zipfile
from zoneinfo import ZoneInfo

def _timezone():
    if os.getenv("CHRONICLE_MANAGED") == "true":
        from chronicle.config import Settings

        return Settings.from_env().timezone
    return os.getenv("COACH_TZ") or os.getenv("TIMEZONE") or "America/New_York"


TZ = ZoneInfo(_timezone())
EPOCH = 631065600
MAX_BYTES = 32_000_000
MAX_SAMPLES = 172_801
DECODER = 3


class ExcludedSport(ValueError):
    """An intact non-running session is excluded, not a broken import."""


def _crc_entry(value):
    for _ in range(8):
        value = (value >> 1) ^ (0xA001 if value & 1 else 0)
    return value


_CRC = [_crc_entry(i) for i in range(256)]


def crc(data):
    value = 0
    for byte in data:
        value = (value >> 8) ^ _CRC[(value ^ byte) & 255]
    return value


def original(blob):
    if not isinstance(blob, bytes) or not 0 < len(blob) <= MAX_BYTES:
        raise ValueError("invalid file size")
    if blob.startswith(b"PK"):
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            entries = [x for x in archive.infolist() if x.filename.lower().endswith(".fit")]
            if len(entries) != 1 or entries[0].file_size > MAX_BYTES:
                raise ValueError("expected one FIT")
            # Never extract paths from uploaded archives.
            with archive.open(entries[0]) as stream:
                blob = stream.read(MAX_BYTES + 1)
    if not 0 < len(blob) <= MAX_BYTES:
        raise ValueError("invalid FIT size")
    return blob


def unpack(blob):
    b = original(blob)
    if len(b) < 14 or b[8:12] != b".FIT" or b[0] not in (12, 14):
        raise ValueError("bad FIT header")
    pos = b[0]
    end = pos + int.from_bytes(b[4:8], "little")
    if end + 2 != len(b) or crc(b) or (pos == 14 and b[12:14] != b"\0\0" and crc(b[:14])):
        raise ValueError("FIT length or CRC")
    definitions = {}
    last = None
    while pos < end:
        header = b[pos]
        pos += 1
        compressed = header & 128
        key = (header >> 5) & 3 if compressed else header & 15
        if not compressed and header & 64:
            if pos + 5 > end or b[pos + 1] not in (0, 1):
                raise ValueError("bad definition")
            endian = "big" if b[pos + 1] else "little"
            msg = int.from_bytes(b[pos + 2 : pos + 4], endian)
            count = b[pos + 4]
            pos += 5
            if pos + 3 * count > end:
                raise ValueError("truncated fields")
            fields = list(struct.iter_unpack("BBB", b[pos : pos + 3 * count]))
            pos += 3 * count
            extra = 0
            if header & 32:
                if pos == end:
                    raise ValueError("missing developer fields")
                count = b[pos]
                pos += 1
                if pos + 3 * count > end:
                    raise ValueError("truncated developer fields")
                extra = sum(b[pos + 1 : pos + 3 * count : 3])
                pos += 3 * count
            definitions[key] = endian, msg, fields, extra
            continue
        if key not in definitions:
            raise ValueError("undefined message")
        endian, msg, fields, extra = definitions[key]
        values = {}
        if compressed:
            if last is None:
                raise ValueError("missing time anchor")
            values[253] = last + ((header - last) & 31)
        for number, size, kind in fields:
            if compressed and number == 253:
                continue
            kind &= 31
            if size in (1, 2, 4, 8) and kind in (0, 1, 2, 3, 4, 5, 6, 10, 11, 12, 14, 15, 16):
                signed = kind in (1, 3, 5, 14)
                value = int.from_bytes(b[pos : pos + size], endian, signed=signed)
                null = 0 if kind in (10, 11, 12, 16) else (1 << (8 * size - int(signed))) - 1
                if value != null:
                    values[number] = value
            pos += size
        pos += extra
        if pos > end:
            raise ValueError("bad record length")
        last = values.get(253, last)
        if msg in (0, 18, 19, 20, 21, 23, 34):
            yield msg, values


def scale(value, by):
    return None if value is None else round(value / by, 4)


def fingerprint(value):
    if value is not None and str(value).isdigit():
        return hashlib.sha256(str(value).encode()).hexdigest()
    return None


def parse(blob):
    records, sessions, laps, stops, events = [], [], [], [], []
    product = serial = firmware = offset = None
    for msg, values in unpack(blob):
        if msg == 0:
            product, serial = values.get(2), fingerprint(values.get(3))
        elif msg == 23 and values.get(0) == 0:
            product = values.get(4, product)
            serial = fingerprint(values.get(3)) or serial
            firmware = scale(values.get(5), 100)
        elif msg == 34 and 253 in values and 5 in values:
            seconds = values[5] - values[253]
            if abs(seconds) <= 14 * 3600 and seconds % 60 == 0:
                offset = dt.timezone(dt.timedelta(seconds=seconds))
        elif msg == 18:
            sessions.append(values)
            if len(sessions) > 1:
                raise ValueError("multisport")
        elif msg == 19 and 2 in values:
            laps.append(values)
        elif msg == 21 and values.get(0) == 0 and 253 in values:
            if values.get(1) in (1, 4, 8, 9):
                stops.append(values[253])
                events.append((values[253], False))
            elif values.get(1) == 0:
                events.append((values[253], True))
        elif msg == 20 and 253 in values:
            altitude = values.get(78, values.get(2))
            records.append(
                dict(
                    t=values[253],
                    m=scale(values.get(5), 100),
                    z=None if altitude is None else altitude / 5 - 500,
                    hr=values.get(3),
                    W=values.get(7),
                    spm=None if 4 not in values else 2 * (values[4] + values.get(53, 0) / 128),
                    gct=scale(values.get(41), 10),
                    balance=scale(values.get(84), 100),
                    vo=scale(values.get(39), 10),
                    vr=scale(values.get(83), 100),
                    step=scale(values.get(85), 10000),
                    speed=scale(values.get(73, values.get(6)), 1000),
                    temp_c=values.get(13),
                )
            )
            # Positions are stored only in the local compressed payload. The
            # read-only query vocabulary never accepts these fields as columns.
            if 0 in values and 1 in values:
                records[-1]["position"] = [values[0] * 180 / 2**31, values[1] * 180 / 2**31]
        if len(records) > MAX_SAMPLES or len(laps) > 10000 or len(events) > 20000:
            raise ValueError("FIT limits exceeded")
    if len(sessions) != 1 or 5 not in sessions[0] or 2 not in sessions[0]:
        raise ValueError("missing session")
    session = sessions[0]
    if session[5] != 1:
        raise ExcludedSport()
    if len(records) < 2:
        raise ValueError("missing records")
    start = session[2]
    utc = dt.datetime.fromtimestamp(start + EPOCH, dt.timezone.utc)
    local = utc.astimezone(TZ)
    zone = TZ.key
    if offset is not None and offset.utcoffset(None) != local.utcoffset():
        # A FIT activity offset is recorded at the end. Prefer a known
        # timezone across a DST transition within this session.
        finish = dt.datetime.fromtimestamp(records[-1]["t"] + EPOCH, TZ)
        if finish.utcoffset() != offset.utcoffset(None):
            local, zone = utc.astimezone(offset), "FIT end offset"
    for row in records:
        row["t"] -= start
    if (
        records[0]["t"] < -60
        or records[-1]["t"] > MAX_SAMPLES
        or any(a["t"] >= b["t"] for a, b in zip(records, records[1:]))
    ):
        raise ValueError("nonmonotonic or implausible time")
    elapsed = scale(session.get(7), 1000)
    distance = scale(session.get(9), 100)
    indoor = session.get(6) == 1
    flags = []
    if any(b["t"] - a["t"] > 1 for a, b in zip(records, records[1:])):
        flags.append("sparse_or_gap")
    if any(start <= t < start + records[-1]["t"] for t in stops):
        flags.append("stopped")
    if elapsed is None or distance is None or records[0]["t"] > 2 or abs(records[-1]["t"] - elapsed) > 3:
        flags.append("partial")
    if (
        distance is not None
        and records[-1]["m"] is not None
        and abs(distance - records[-1]["m"]) > max(10, distance * 0.01)
    ):
        flags.append("calibration_difference" if indoor else "distance_difference")
    meta = dict(
        id=str(start),
        date=local.date().isoformat(),
        start=local.isoformat(),
        timezone=zone,
        utc=utc.isoformat(),
        timer=scale(session.get(8), 1000),
        elapsed=elapsed,
        m=distance,
        gain=None if indoor else session.get(22),
        loss=None if indoor else session.get(23),
        hr=session.get(16),
        W=session.get(20),
        gct=scale(session.get(91), 10),
        subsport=session.get(6),
        samples=len(records),
        laps=len(laps),
        flags=flags,
    )
    return meta, dict(
        r=records,
        stops=[t - start for t in stops],
        events=[(t - start, on) for t, on in events],
        indoor=indoor,
        device=dict(product=product, serial=serial, firmware=firmware),
        laps=[
            dict(
                n=i + 1,
                t=lap[2] - start,
                s=scale(lap.get(7), 1000),
                timer=scale(lap.get(8), 1000),
                m=scale(lap.get(9), 100),
                intensity=lap.get(23),
                trigger=lap.get(24),
            )
            for i, lap in enumerate(laps)
        ],
    )
