"""The simulated cloud: an ASGI app that answers every call in ``api.ALLOWED`` from a scripted cook.

The shapes are the parser's fixtures' shapes. Devices, sessions, and charts follow what a real FireBoard 2 Drive
sent. The Drive's are still guesses: see the assumptions cited below, and their status. A write changes only what
the Drive reports: the scripted temperatures go on as written. How a real Drive takes a write is not known, so it
can be told to be slow, deaf, wrong, or silent.
"""

from __future__ import annotations

import json
import math
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ..config import MAX_CHANNEL, TOP_SETPOINT_F
from .cooks import COOKS, Box, Probe, Run, Script

TOKEN = "simulated-token-not-a-secret"
START = datetime(2026, 1, 2, 12, 0, tzinfo=UTC).timestamp()  # where a virtual clock begins
CHANNELS = 6
FIRST_S = 60.0  # "start": a minute in, so that there is already a reading
SAMPLE_S = 5.0
STALE_S = 60.0  # documented: a temperature or Drive log older than this is left out
CLOSE_S = 1800.0  # documented: a session closes after this long without data
# Documented as 24 hours. ASSUMPTION F-SESSIONS: seen three times, from 3 minutes under that to 4 over it, and the
# next one 4 to 9 minutes later. These are the shortest session and the longest pause.
ROLLOVER_S = 86400.0 - 192.0
ROLLOVER_PAUSE_S = 551.0  # readings in between are in neither session's chart
# ASSUMPTION F-CHART: a point a minute, and further apart once that would be more points than this. Seen on a real
# one: 60 seconds up to 5 hours, 120 at 8, 180 at 12, 245 at 20, and 305 at 23.
CHART_S = 60.0
CHART_POINTS = 285
# ASSUMPTION F-LIMIT-ALL: logins and writes count toward the limit like anything else.
LIMIT = 17
WINDOW_S = 300.0
_LOWEST_F = 180  # the Drive's lowest setpoint
# What no answer of this server's may ever repeat (design, section 13). None of it is real.
DEVICE_LOG = {
    "ssid": "MARKER-SSID",
    "macaddr": "MARKER-MAC",
    "internalIP": "192.0.2.77",
    "publicIP": "MARKER-PUBLIC-IP",
    "serial": "MARKER-SERIAL",
}


_Message = MutableMapping[str, Any]  # ASGI's scope and messages
_Receive = Callable[[], Awaitable[_Message]]
_Send = Callable[[_Message], Awaitable[None]]


class Clock:
    """A clock that moves only when told to. ``Store(path, clock)`` and the budget can share it."""

    def __init__(self, now: float = START) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class DriveFaults:
    """How the Drives take a write. Set the fields at any time."""

    apply_after: float = 10.0  # seconds until an accepted write shows
    ignore: bool = False  # accepted, and never applied
    wrong: bool = False  # applied as something else: 25 degrees more, the next channel, or 180 for off
    silent_when_idle: bool = False  # ASSUMPTION F-DRIVE-EMPTY: an idle Drive reports nothing at all


@dataclass(frozen=True)
class _Write:
    box: int
    at: float  # cook seconds, when it takes effect
    setpoint: int | None = None  # 0 is off
    channel: int | None = None


@dataclass
class _Fault:
    what: int | BaseException
    path: str
    times: int
    applied: bool


@dataclass(frozen=True)
class _Piece:
    """One FireBoard session."""

    id: int
    box: Box
    run: Run
    start: float  # cook seconds
    end: float  # when its data stops
    closes: float  # when FireBoard gives it an end_time


class _Refused(Exception):
    def __init__(self, status: int, detail: str) -> None:
        self.status = status
        self.detail = detail


class Simulator:
    """One account and its cloud, playing one cook. It is the ASGI app.

    ``at`` is where in the cook it begins: a name in ``moments``, or seconds. With no ``clock`` it has its own
    virtual one. ``speed`` plays the cook that many times faster than the clock from there on.
    ``block_lengthens=False`` lets a block end by itself, however often it is called during it.
    """

    def __init__(
        self,
        cook: str = "steady",
        *,
        at: str | float = "start",
        clock: Callable[[], float] | None = None,
        speed: float = 1.0,
        block_lengthens: bool = True,
    ) -> None:
        if cook not in COOKS:
            raise ValueError(f"no cook {cook!r}; there are {', '.join(COOKS)}")
        if not (math.isfinite(speed) and speed > 0):
            raise ValueError("speed is a number above 0")
        self.cook = cook
        self.script: Script = COOKS[cook]()
        self.moments = {"start": FIRST_S, **self.script.moments}
        self.clock = clock or Clock()
        self.speed = speed
        self.block_lengthens = block_lengthens
        self.token = TOKEN  # change it, and the old one gets a 401
        self.retry_after: int | None = None  # sent with a 429 when set
        self.nested_log_age = 0.0  # ASSUMPTION F-DRIVE-NESTED: raise it to make the log in devices.json old
        self.drive = DriveFaults()
        self.requests: list[tuple[str, str]] = []  # every one received
        self.writes: list[tuple[str, dict[str, Any]]] = []  # (device title, body) of every one accepted
        self._faults: list[_Fault] = []
        self._applied: list[_Write] = []
        self._calls: list[float] = []  # clock times of the answered calls in the window
        self._blocked_until = 0.0
        self._base = self._seconds(at)
        self._wall = self.clock()
        self._pieces = _pieces(self.script)

    # --- time ---------------------------------------------------------------------------------------

    def _seconds(self, when: str | float) -> float:
        if not isinstance(when, str):
            return float(when)
        if when not in self.moments:
            raise ValueError(f"the {self.cook} cook has no moment {when!r}; it has {', '.join(self.moments)}")
        return self.moments[when]

    @property
    def elapsed(self) -> float:
        """Seconds into the cook."""
        return self._base + (self.clock() - self._wall) * self.speed

    def advance(self, seconds: float = 0, *, minutes: float = 0, hours: float = 0) -> None:
        if not isinstance(self.clock, Clock):
            raise TypeError("only a virtual Clock can be moved")
        step = seconds + 60 * minutes + 3600 * hours
        if step < 0:
            raise ValueError("time only goes forward")
        self.clock.advance(step / self.speed)

    def goto(self, when: str | float) -> None:
        """Move forward to a moment, or to that many seconds into the cook."""
        self.advance(self._seconds(when) - self.elapsed)

    def _stamp(self, seconds: float) -> float:
        """The Unix time of a cook time. Never in the future of the clock, at any speed."""
        since = seconds - self._base
        return self._wall + (since if since <= 0 else since / self.speed)

    def _iso(self, seconds: float) -> str:
        return datetime.fromtimestamp(self._stamp(seconds), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    # --- using it -----------------------------------------------------------------------------------

    def fail(self, what: int | BaseException, *, path: str = "", times: int = 1, applied: bool = False) -> None:
        """Make the next ``times`` requests whose path holds ``path`` fail, with a status or an exception.

        ``applied``: a write takes effect all the same. An exception reaches the client only in process.
        """
        self._faults.append(_Fault(what, path, times, applied))

    # --- ASGI ---------------------------------------------------------------------------------------

    async def __call__(self, scope: _Message, receive: _Receive, send: _Send) -> None:
        if scope["type"] != "http":
            raise RuntimeError("the simulator speaks HTTP only")
        body = bytearray()
        while True:
            message = await receive()
            body += message.get("body", b"")
            if len(body) > 65536 or not message.get("more_body"):
                break
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        path, query = scope["path"], scope["query_string"].decode("latin-1")
        status, answer, extra = self._answer(scope["method"], path, query, headers, bytes(body))
        content = json.dumps(answer).encode()
        start = [(b"content-type", b"application/json"), (b"content-length", str(len(content)).encode()), *extra]
        await send({"type": "http.response.start", "status": status, "headers": start})
        await send({"type": "http.response.body", "body": content})

    def _answer(
        self, method: str, path: str, query: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, Any, list[tuple[bytes, bytes]]]:
        self.requests.append((method, f"{path}?{query}" if query else path))
        fault = next((f for f in self._faults if f.times > 0 and f.path in path), None)
        if fault is not None:
            fault.times -= 1
            if fault.applied:
                self._route_answer(method, path, query, headers, body)
            if isinstance(fault.what, BaseException):
                raise fault.what
            return fault.what, {"detail": "a fault the test asked for"}, []
        now = self.elapsed
        if _inside(now, self.script.down):
            return 503, {"detail": "unavailable"}, []
        if _inside(now, self.script.busy) or self._over_limit():
            extra = [] if self.retry_after is None else [(b"retry-after", str(self.retry_after).encode())]
            return 429, {"detail": "Request was throttled."}, extra
        status, answer = self._route_answer(method, path, query, headers, body)
        return status, answer, []

    def _over_limit(self) -> bool:
        """True from the 18th call in 5 minutes."""
        now = self.clock()
        # ASSUMPTION F-BLOCK: a call made during a block fails and makes the block longer.
        if now < self._blocked_until:
            if self.block_lengthens:
                self._blocked_until = now + WINDOW_S
            return True
        self._calls = [at for at in self._calls if at > now - WINDOW_S]
        if len(self._calls) >= LIMIT:
            self._blocked_until = (now if self.block_lengthens else self._calls[-LIMIT]) + WINDOW_S
            return True
        self._calls.append(now)
        return False

    def _route_answer(
        self, method: str, path: str, query: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, Any]:
        try:
            return 200, self._route(method, path, query, headers, body)
        except _Refused as e:
            return e.status, {"detail": e.detail}

    def _route(self, method: str, path: str, query: str, headers: dict[str, str], body: bytes) -> Any:
        if not headers.get("user-agent"):
            raise _Refused(400, "a User-Agent is required")
        if path == "/api/rest-auth/login/":
            _require(method, "POST", query)
            return self._login(headers, body)
        if headers.get("authorization") != f"Token {self.token}":
            raise _Refused(401, "Invalid token.")
        parts = path.split("/")
        if parts[:3] != ["", "api", "v1"]:
            raise _Refused(404, "Not found.")
        match parts[3:]:
            case ["devices.json"]:
                _require(method, "GET", query)
                return [self._device(box) for box in self.script.boxes]
            case ["devices", name] if name.endswith(".json"):
                _require(method, "GET", query)
                return self._device(self._box(name.removesuffix(".json")))
            case ["devices", uuid, "temps.json"]:
                _require(method, "GET", query)
                return self._temps(self._box(uuid))
            case ["devices", uuid, "drivelog.json"]:
                _require(method, "GET", query)
                # ASSUMPTION F-DRIVE-MODE: an integer here, and a string in devices.json.
                log = self._drivelog(self._box(uuid))
                return {} if log is None else {**log, "modetype": 0 if log["modetype"] == "off" else 2}
            case ["devices", uuid, "mq.json"]:
                _require(method, "POST", query)
                return self._write(self._box(uuid), headers, body)
            case ["sessions.json"]:
                _require(method, "GET", query)
                return [self._session(p) for p in reversed(self._pieces) if p.start <= self.elapsed]
            case ["sessions", name] if name.endswith(".json"):
                _require(method, "GET", query)
                return self._detail(self._piece(name.removesuffix(".json")))
            case ["sessions", number, "chart.json"]:
                if method != "GET":
                    raise _Refused(405, "Method not allowed.")
                if query not in ("", "drive=1"):
                    raise _Refused(400, "the only option is drive=1")
                return self._chart(self._piece(number), drive=bool(query))
        raise _Refused(404, "Not found.")

    def _login(self, headers: dict[str, str], body: bytes) -> Any:
        sent = _object(headers, body)
        if set(sent) != {"username", "password"} or not all(isinstance(v, str) and v for v in sent.values()):
            raise _Refused(400, "Unable to log in with provided credentials.")
        return {"key": self.token}

    # --- the devices --------------------------------------------------------------------------------

    def _box(self, uuid: str) -> Box:
        for box in self.script.boxes:
            if box.uuid == uuid:
                return box
        raise _Refused(404, "Not found.")

    def _sample(self, box: Box, age: float = 0) -> tuple[Run, float] | None:
        """The run and the time of the newest sample, ``age`` seconds old or older, that is not stale."""
        now = self.elapsed
        newest = math.floor((now - age) / SAMPLE_S) * SAMPLE_S
        for begin, end in box.offline:
            if begin <= newest < end:
                newest = math.ceil(begin / SAMPLE_S - 1) * SAMPLE_S
        for run in box.runs:
            last = min(newest, run.begin + run.length - SAMPLE_S)
            if last >= run.begin and now - last <= STALE_S + age:
                return run, last
        return None

    def _device(self, box: Box) -> dict[str, Any]:
        # ASSUMPTION F-DEVICES: these names. ASSUMPTION F-BATTERY: a fraction.
        sample = self._sample(box)
        probes = {p.channel: p for p in _probes(box)}
        channels = []
        for number in range(1, CHANNELS + 1):
            probe = None
            if sample is not None:
                probe = next((p for p in sample[0].probes if p.channel == number), None)
            log = None
            if sample is not None and probe is not None:
                log = self._templog(box, sample[0], probe, sample[1])
            known = probe or probes.get(number)
            channel: dict[str, Any] = {
                "channel": number,
                "channel_label": known.label if known else f"Probe {number}",
                "enabled": True,  # also when nothing is plugged in
                "alerts": [],
            }
            if log is not None:  # an empty channel has none of the three, not a null
                channel |= {"degreetype": log["degreetype"], "current_temp": log["temp"], "last_templog": log}
            # ASSUMPTION F-ALERT: the alert is in the device's unit.
            if known is not None and known.target is not None:
                channel["alerts"] = [{"temp_min": None, "temp_max": _degrees(box, known.target), "enabled": True}]
            channels.append(channel)
        if box.leftovers:
            # ASSUMPTION F-PHANTOM: leftovers are past channel_count, or repeated.
            channels.append({"channel": 1, "channel_label": "Old", "enabled": True, "last_templog": None})
            channels += [
                {"channel": n, "channel_label": f"Probe {n}", "enabled": True, "last_templog": None}
                for n in range(CHANNELS + 1, CHANNELS + 1 + box.leftovers)
            ]
        return {
            "uuid": box.uuid,
            "id": 100 + box.number,
            "title": box.title,
            "model": "FBX2D",
            "model_name": "FireBoard 2 Drive",
            "channel_count": CHANNELS,
            "channels": channels,
            "latest_temps": self._temps(box),
            "last_battery_reading": round(box.battery(max(self.elapsed, 0)), 3),
            "last_drivelog": self._drivelog(box, self.nested_log_age),
            "device_log": DEVICE_LOG,
        }

    def _templog(self, box: Box, run: Run, probe: Probe, at: float) -> dict[str, Any] | None:
        into = at - run.begin
        if _inside(into, probe.unplugged):
            return None
        return {"temp": _temperature(box, probe, into), "created": self._iso(at), "degreetype": _degreetype(box)}

    def _temps(self, box: Box) -> list[dict[str, Any]]:
        sample = self._sample(box)
        if sample is None:
            return []
        run, at = sample
        return [
            {"channel": probe.channel, **log} for probe in run.probes if (log := self._templog(box, run, probe, at))
        ]

    def _fire(self, box: Box, run: Run, at: float) -> tuple[float, int, float, bool] | None:
        """The Drive at a time: setpoint in the device's unit (0 is off), channel, fan fraction, lid pause."""
        fire = run.fire
        if fire is None:
            return None
        setpoint, channel = _degrees(box, fire.setpoint), fire.channel
        for write in self._applied:
            if write.box == box.number and run.begin <= write.at <= at:
                setpoint = setpoint if write.setpoint is None else write.setpoint
                channel = channel if write.channel is None else write.channel
        into = at - run.begin
        lid = _inside(into, fire.lids)
        control = next((p for p in run.probes if p.channel == channel), None)
        # Documented: with no probe in the control channel, the fan is at 0.
        probed = control is not None and not _inside(into, control.unplugged)
        fan = fire.fan(into) if setpoint and probed and not lid else 0.0
        return setpoint, channel, round(fan, 3), lid

    def _drivelog(self, box: Box, age: float = 0) -> dict[str, Any] | None:
        sample = self._sample(box, age)
        state = None if sample is None else self._fire(box, *sample)
        if sample is None or state is None:
            return None
        setpoint, channel, fan, lid = state
        # ASSUMPTION F-DRIVE-EMPTY: an idle Drive may look the same as no Drive.
        if not setpoint and self.drive.silent_when_idle:
            return None
        # ASSUMPTION F-DRIVE-SCALE: driveper runs from 0 to 1. ASSUMPTION F-DRIVE-MODE: these strings.
        return {
            "setpoint": setpoint,
            "driveper": fan,
            "modetype": "auto" if setpoint else "off",
            "tiedchannel": channel,
            "lidpaused": lid,
            "degreetype": _degreetype(box),
            "created": self._iso(sample[1]),
        }

    def _write(self, box: Box, headers: dict[str, str], body: bytes) -> Any:
        sent = _object(headers, body)
        payload = sent.get("payload")
        if set(sent) != {"topic", "payload"} or sent["topic"] != "device" or not isinstance(payload, dict):
            raise _Refused(400, "not a control message")
        if payload.get("request_type") != "control":
            raise _Refused(400, "not a control message")
        faults = self.drive
        setpoint: int | None = None
        channel: int | None = None
        if set(payload) == {"request_type", "t", "setpoint"} and payload["t"] == "fan":
            setpoint = _digits(payload["setpoint"])
            if setpoint != 0 and not _LOWEST_F <= setpoint <= TOP_SETPOINT_F:
                raise _Refused(400, "the setpoint is out of range")
            if faults.wrong:
                setpoint = setpoint + 25 if setpoint else _LOWEST_F
        elif set(payload) == {"request_type", "cc"}:
            channel = _digits(payload["cc"])
            if not 1 <= channel <= min(CHANNELS, MAX_CHANNEL):
                raise _Refused(400, "no such channel")
            if faults.wrong:
                channel = channel % CHANNELS + 1
        else:
            raise _Refused(400, "not a control message")
        self.writes.append((box.title, sent))
        # A 2xx says accepted and not applied: a device that is offline or quiet never hears of it.
        if not faults.ignore and self._sample(box) is not None and not _inside(self.elapsed, box.offline):
            write = _Write(box.number, self.elapsed + faults.apply_after, setpoint, channel)
            self._applied = sorted([*self._applied, write], key=lambda w: w.at)
        return {}

    # --- sessions and charts --------------------------------------------------------------------------

    def _piece(self, number: str) -> _Piece:
        for piece in self._pieces:
            if str(piece.id) == number and piece.start <= self.elapsed:
                return piece
        raise _Refused(404, "Not found.")

    def _session(self, piece: _Piece) -> dict[str, Any]:
        # ASSUMPTION F-SESSIONS: these names, a UUID for each device, and a null end_time while live.
        return {
            "id": piece.id,
            "title": piece.run.title,
            "start_time": self._iso(piece.start),
            "end_time": self._iso(piece.end) if self.elapsed >= piece.closes else None,
            "device_ids": [piece.box.uuid],
        }

    def _detail(self, piece: _Piece) -> dict[str, Any]:
        """The session, and its notes, which the list of sessions does not have. With none, there is no such field."""
        # ASSUMPTION F-NOTES: these names, and the UUIDs of the note and of the device.
        same = [p for p in self._pieces if p.run is piece.run]
        notes: list[dict[str, Any]] = []
        for number, note in enumerate(piece.run.notes, 1):
            at = piece.run.begin + note.at
            # A note belongs to the session that was running when it was written, or the last one.
            if at > self.elapsed or piece != ([p for p in same if p.start <= at] or same[:1])[-1]:
                continue
            notes.append(
                {
                    "note_text": note.text,
                    "note_time": self._iso(at),
                    "created": self._iso(at),
                    "updated": None,
                    "channel": note.channel,
                    "media": [],
                    "session_id": piece.id,
                    "device": piece.box.uuid,
                    "note_uuid": f"00000000-0000-0000-0000-{number:012d}",
                }
            )
        return {**self._session(piece), **({"notes": notes} if notes else {})}

    def _chart(self, piece: _Piece, *, drive: bool) -> list[dict[str, Any]]:
        # ASSUMPTION F-CHART: one object for each channel, thinned over the session's whole length so far.
        box, run = piece.box, piece.run
        last = min(piece.end - SAMPLE_S, self.elapsed)
        step = max(CHART_S, SAMPLE_S * math.ceil((last - piece.start) / CHART_POINTS / SAMPLE_S))
        times: list[float] = []
        at = piece.start
        while at <= last:
            if not _inside(at, box.offline):
                times.append(at)
            at += step
        chart = []
        for probe in run.probes:
            seen = [t for t in times if not _inside(t - run.begin, probe.unplugged)]
            chart.append(
                {
                    "device": box.uuid,
                    "label": probe.label,
                    "degreetype": _degreetype(box),
                    "channel_id": probe.channel,
                    "x": [int(self._stamp(t)) for t in seen],
                    "y": [_temperature(box, probe, t - run.begin) for t in seen],
                }
            )
        if drive and run.fire is not None:
            # ASSUMPTION F-CHART-DRIVE: no channel_id, the label Drive, and a fraction.
            chart.append(
                {
                    "device": box.uuid,
                    "label": "Drive",
                    "degreetype": None,
                    "x": [int(self._stamp(t)) for t in times],
                    "y": [state[2] for t in times if (state := self._fire(box, run, t)) is not None],
                }
            )
        return chart


def _pieces(script: Script) -> tuple[_Piece, ...]:
    """Every session of the cook, oldest first, so that an id does not change as time passes."""
    spans: list[tuple[float, float, float, Box, Run]] = []  # start, end, closes, box, run
    for box in script.boxes:
        for run in box.runs:
            data = [(run.begin, run.begin + run.length)]
            for off, on in box.offline:
                data = [part for a, b in data for part in ((a, min(b, off)), (max(a, on), b)) if part[0] < part[1]]
            joined = [data[0]]
            for a, b in data[1:]:
                if a - joined[-1][1] < CLOSE_S:
                    joined[-1] = (joined[-1][0], b)
                else:
                    joined.append((a, b))
            for a, b in joined:
                while b - a > ROLLOVER_S + ROLLOVER_PAUSE_S:
                    spans.append((a, a + ROLLOVER_S, a + ROLLOVER_S, box, run))
                    a += ROLLOVER_S + ROLLOVER_PAUSE_S
                spans.append((a, b, b + CLOSE_S, box, run))
    spans.sort(key=lambda s: (s[0], s[3].number))
    return tuple(_Piece(1001 + n, box, run, a, b, closes) for n, (a, b, closes, box, run) in enumerate(spans))


def _probes(box: Box) -> tuple[Probe, ...]:
    return tuple(probe for run in box.runs for probe in run.probes)


def _inside(at: float, intervals: tuple[tuple[float, float], ...]) -> bool:
    return any(begin <= at < end for begin, end in intervals)


def _degreetype(box: Box) -> int:
    return 1 if box.unit == "C" else 2


def _degrees(box: Box, fahrenheit: float) -> int:
    """A setting in the device's unit: a whole number."""
    return round((fahrenheit - 32) * 5 / 9) if box.unit == "C" else round(fahrenheit)


def _temperature(box: Box, probe: Probe, into: float) -> float:
    value = probe.curve(into) + 0.3 * math.sin(into / 97 + probe.channel)  # a little noise, the same every time
    return round((value - 32) * 5 / 9 if box.unit == "C" else value, 1)


def _require(method: str, wanted: str, query: str) -> None:
    if method != wanted:
        raise _Refused(405, "Method not allowed.")
    if query:
        raise _Refused(400, "no option is taken here")


def _object(headers: dict[str, str], body: bytes) -> dict[str, Any]:
    """A JSON object with no name twice."""

    def once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        found = dict(pairs)
        if len(found) != len(pairs):
            raise ValueError("a name is repeated")
        return found

    try:
        if headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise ValueError("not JSON")
        found = json.loads(body, object_pairs_hook=once)
        if not isinstance(found, dict):
            raise ValueError("not an object")
    except (ValueError, RecursionError):
        raise _Refused(400, "the body is not a JSON object") from None
    return found


def _digits(value: Any) -> int:
    """A whole number sent as text, as the three bodies do: no sign, space, or leading zero."""
    if not isinstance(value, str) or not (value.isascii() and value.isdigit() and len(value) <= 4):
        raise _Refused(400, "a number is sent as text of digits")
    if value != str(int(value)):
        raise _Refused(400, "a number is sent as text of digits")
    return int(value)
