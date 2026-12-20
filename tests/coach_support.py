"""Deterministic synthetic FIT streams, including optional malformed variants."""

import datetime as dt
import io
import struct
import zipfile

from coach_service.fit import EPOCH, crc

START = int(dt.datetime(2025, 1, 15, 15, tzinfo=dt.timezone.utc).timestamp()) - EPOCH


def archive(payload, name="activity.fit", second=False):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(name, payload)
        if second:
            z.writestr("two.fit", payload)
    return buf.getvalue()


def activity(gid=42, start=START, duration=400, distance=2000, kind="running", product=123):
    stamp = dt.datetime.fromtimestamp(EPOCH + start, dt.timezone.utc)
    return dict(
        activityId=gid,
        activityType={"typeKey": kind},
        productId=product,
        startTimeGMT=stamp.strftime("%Y-%m-%d %H:%M:%S"),
        distance=distance,
        elapsedDuration=duration,
        duration=duration,
    )


def fit(
    *,
    start=START,
    seconds=400,
    product=123,
    sport=1,
    indoor=False,
    steps=1,
    stops=(),
    extra_session=False,
    offset=None,
    distance=None,
    power=300,
    compressed=False,
    developer=False,
    repeats=(10,),
    hr=150,
    speed=5,
    incline=0.04,
    omit=(),
    missing=(),
    gps=False,
    big=False,
    calibrated=None,
):
    body = bytearray()
    endian = ">" if big else "<"
    types = {"B": 2, "H": 132, "I": 134, "i": 133, "b": 1}
    formats = {}

    def define(key, msg, schema, dev=False):
        body.extend(struct.pack("BBB", 64 + key + (32 if dev else 0), 0, int(big)))
        body.extend(struct.pack(endian + "HB", msg, len(schema)))
        for n, kind in schema:
            body.extend(bytes([n, struct.calcsize(kind), types[kind]]))
        if dev:
            body.extend(bytes([1, 0, 2, 0]))
        formats[key] = endian + "".join(k for n, k in schema)

    def emit(key, *values):
        body.append(key)
        body.extend(struct.pack(formats[key], *values))

    define(4, 0, [(0, "B"), (1, "H"), (2, "H"), (3, "I"), (4, "I")])
    emit(4, 4, 1, product, 987654, start)
    define(2, 21, [(253, "I"), (0, "B"), (1, "B")])
    emit(2, start, 0, 0)
    fields = [
        (5, "I"),
        (78, "I"),
        (3, "B"),
        (7, "H"),
        (4, "B"),
        (53, "B"),
        (41, "H"),
        (84, "H"),
        (39, "H"),
        (83, "H"),
        (85, "H"),
        (73, "I"),
        (13, "b"),
    ]
    if gps:
        fields.extend([(0, "i"), (1, "i")])
    define(0, 20, [(253, "I")] + fields, developer)
    if compressed:
        define(1, 20, fields)
    for t in range(0, seconds + 1, steps):
        if t in omit:
            continue
        for a, b in stops:
            if t == a:
                emit(2, start + t, 0, 1)
            if t == b:
                emit(2, start + t, 0, 0)
        m = speed * t
        values = [
            round(m * 100),
            round((500 + incline * m) * 5),
            hr if isinstance(hr, int) else hr(t),
            power if isinstance(power, int) else power(t),
            90,
            64,
            65535 if t in missing else 2200,
            4980,
            81,
            700,
            16500,
            round(speed * 1000),
            16,
        ]
        if gps:
            values.extend([round(m / 111195 * 2**31 / 180), 0])
        if compressed and t:
            body.append(128 + 32 + ((start + t) & 31))
            body.extend(struct.pack(formats[1], *values))
        else:
            emit(0, start + t, *values)
            if developer:
                body.extend(b"\x00\x01")
    define(3, 19, [(2, "I"), (7, "I"), (8, "I"), (9, "I"), (23, "B"), (24, "B")])
    for t in repeats:
        emit(3, start + t, 20000, 20000, round(speed * 2000), 5, 0)
    define(
        5,
        18,
        [
            (253, "I"),
            (2, "I"),
            (5, "B"),
            (6, "B"),
            (7, "I"),
            (8, "I"),
            (9, "I"),
            (22, "H"),
            (23, "H"),
            (16, "B"),
            (20, "H"),
        ],
    )
    dist = seconds * speed if distance is None else distance
    for _ in range(1 + int(extra_session)):
        emit(
            5,
            start + seconds,
            start,
            sport,
            int(indoor),
            seconds * 1000,
            (seconds - sum(b - a for a, b in stops)) * 1000,
            round((calibrated or dist) * 100),
            round(max(0, dist * incline)),
            round(max(0, -dist * incline)),
            150,
            300,
        )
    if offset is not None:
        define(6, 34, [(253, "I"), (5, "I")])
        emit(6, start + seconds, start + seconds + offset)
    header = struct.pack("<BBHI4s", 14, 32, 2100, len(body), b".FIT")
    header += struct.pack("<H", crc(header))
    return header + body + struct.pack("<H", crc(header + body))


class Garmin:
    garmin_connect_activities = "activities"

    class ActivityDownloadFormat:
        ORIGINAL = "original"

    def __init__(self, items=None, blob=None):
        self.items = [activity()] if items is None else items
        self.blob = archive(fit()) if blob is None else blob
        self.calls = []

    def connectapi(self, endpoint, params):
        assert endpoint == self.garmin_connect_activities
        index = int(params["start"])
        return self.items[index : index + int(params["limit"])]

    def download_activity(self, gid, dl_fmt):
        assert dl_fmt == self.ActivityDownloadFormat.ORIGINAL
        self.calls.append(gid)
        if isinstance(self.blob, Exception):
            raise self.blob
        return self.blob
