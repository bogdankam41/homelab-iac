#!/usr/bin/env python3
"""Prometheus exporter for XiongMai-based video recorders (NETSurveillance / XMeye).

These NVRs/DVRs have no SNMP; their own clients talk DVRIP, a JSON-over-TCP
protocol on port 34567. This exporter logs in the same way, keeps the session
and turns the recorder's status replies into metrics: camera connection,
per-channel recording and bitrate, disks, how fresh and how deep the archive is.
One instance serves every recorder: Prometheus passes it as ?target=<address>,
credentials come from the config file keyed by that address. A second session
per recorder subscribes to its alarm events, so short ones (motion) are not
lost between scrapes. A third one polls the slow, disk-bound requests (disks,
archive file list) in the background, so a recorder that takes tens of seconds
to answer them does not fail the whole scrape.

Managed by Ansible (roles/monitoring) — do not edit on the host.
"""

import argparse
import datetime
import hashlib
import json
import select
import socket
import struct
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 34567
# A whole scrape must answer before Prometheus gives up on it (scrape_timeout, 10 s).
SCRAPE_BUDGET = 8
TIMEOUT = 8
# Disk-bound requests: StorageInfo took 24 s to over 90 s while a camera stream kept reconnecting.
POLL_TIMEOUT = 60

# head 0xff, version, 2 reserved, session, sequence, 2 reserved, message id, payload length.
HEADER = struct.Struct("<BB2xII2xHI")
MSG_LOGIN = 1000
MSG_KEEPALIVE = 1006
MSG_INFO = 1020        # SystemInfo, StorageInfo, WorkState
MSG_CONFIG = 1042      # NetWork.ChnStatus
MSG_CHANNEL_TITLE = 1048
MSG_FILES = 1440       # OPFileQuery: archive files of a channel in a time range
MSG_TIME = 1452        # OPTimeQuery: the recorder's clock
MSG_GUARD = 1500       # subscribe this session to alarm events
MSG_ALARM = 1504       # an alarm event pushed by the recorder: AlarmInfo {Channel, Event, Status, StartTime}
RET_OK = 100
# Alarm events that mean "something moves in the frame": the recorder's own
# detector, or the camera's person detection (IP cameras report it as their own event).
MOTION_EVENTS = ("VideoMotion", "appEventHumanDetectAlarm")
RET_NOT_LOGGED_IN = 105

# Record times are the recorder's local wall clock; an unused slot reads all zeros.
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
MIB = 1024 * 1024
# Record breaks are counted over this window, by the recorder's clock.
BREAK_WINDOW = datetime.timedelta(hours=1)
# Tolerance for "on a whole minute" and for "the next file starts where this one ends".
BREAK_SLACK = 2


class DvripError(Exception):
    pass


class SessionLost(DvripError):
    pass


def sofia_hash(password):
    """The password digest DVRIP expects: MD5 folded into 8 alphanumerics."""
    digest = hashlib.md5(password.encode()).digest()
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    return "".join(alphabet[(digest[i] + digest[i + 1]) % 62] for i in range(0, 16, 2))


def parse_time(value):
    if not value or value.startswith("0000"):
        return None
    return datetime.datetime.strptime(value, TIME_FORMAT)


class Recorder:
    """One recorder: a DVRIP session that is reused until the recorder drops it."""

    def __init__(self, address, username, password, timeout=TIMEOUT):
        self.address = address
        self.username = username
        self.password = password
        self.timeout = timeout
        self.lock = threading.Lock()
        self.sock = None
        self.session = 0
        self.seq = 0
        self.deadline = None
        # Requests the recorder did not answer in time (dvr_request_timeouts_total).
        self.timeouts = 0

    def _close(self):
        if self.sock is not None:
            self.sock.close()
        self.sock = None

    def _arm(self):
        """Socket timeout for the next request: the per-request one, cut to what is left of the budget."""
        timeout = self.timeout
        if self.deadline is not None:
            left = self.deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("out of time for this scrape")
            timeout = min(timeout, left)
        self.sock.settimeout(timeout)

    def _recv(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise SessionLost(f"{self.address} closed the connection")
            buf += chunk
        return buf

    def _send(self, msg, body):
        payload = json.dumps(body).encode() + b"\x0a\x00"
        self.sock.sendall(HEADER.pack(0xFF, 0, self.session, self.seq, msg, len(payload)) + payload)
        self.seq += 1

    def _read(self):
        """The next message from the recorder: (message id, decoded body)."""
        msg, length = HEADER.unpack(self._recv(HEADER.size))[-2:]
        return msg, json.loads(self._recv(length).rstrip(b"\x00\x0a").decode("utf-8", "replace"))

    def _call(self, msg, body, strict=True):
        """Send a request and read its reply; strict = anything but Ret OK is an error."""
        self._arm()
        self._send(msg, body)
        reply = self._read()[1]
        if reply.get("Ret") == RET_NOT_LOGGED_IN:
            raise SessionLost(f"{self.address} dropped the session")
        if strict and reply.get("Ret") != RET_OK:
            raise DvripError(f"{self.address}: message {msg} {body.get('Name', '')!r} returned Ret={reply.get('Ret')}")
        return reply

    def _login(self):
        self._close()
        timeout = self.timeout
        if self.deadline is not None:
            timeout = max(0.1, min(timeout, self.deadline - time.monotonic()))
        self.sock = socket.create_connection((self.address, PORT), timeout=timeout)
        self.session, self.seq = 0, 0
        reply = self._call(MSG_LOGIN, {"EncryptType": "MD5", "LoginType": "DVRIP-Web",
                                       "UserName": self.username, "PassWord": sofia_hash(self.password)})
        self.session = int(reply["SessionID"], 16)

    def _get(self, msg, name):
        return self._call(msg, {"Name": name, "SessionID": f"0x{self.session:08X}"})[name]

    def _files(self, channel, begin, end):
        """Archive files of a channel (0-based) overlapping [begin, end], oldest first."""
        reply = self._call(MSG_FILES, {"Name": "OPFileQuery", "SessionID": f"0x{self.session:08X}", "OPFileQuery": {
            "BeginTime": begin.strftime(TIME_FORMAT), "EndTime": end.strftime(TIME_FORMAT),
            "Channel": channel, "DriverTypeMask": "0x0000FFFF", "Event": "*",
            "Type": "h264", "StreamType": "0x00000000"}}, strict=False)
        # No files in the range is not Ret OK on every firmware: treat any reply without a list as none.
        return reply.get("OPFileQuery") or []

    def run(self, work, budget=None):
        """Run work(self) in one session, logging in again once if the recorder dropped it.

        budget: seconds for the whole of it, login included (a scrape must answer
        before Prometheus gives up). A timeout is not retried: the recorder is
        stalled, not gone, and logging in again right away only piles up sessions
        that it closes in a batch once it recovers.
        """
        deadline = time.monotonic() + budget if budget else None
        # Waiting for a request still hanging in this session counts against the budget too.
        if not self.lock.acquire(timeout=budget or -1):
            raise DvripError(f"{self.address}: the previous request has not returned yet")
        self.deadline = deadline
        try:
            for attempt in range(2):
                try:
                    if self.sock is None:
                        self._login()
                    return work(self)
                except TimeoutError:
                    self.timeouts += 1
                    self._close()
                    raise
                except (SessionLost, OSError):
                    self._close()
                    if attempt:
                        raise
                except Exception:
                    self._close()
                    raise
        finally:
            self.deadline = None
            self.lock.release()
        raise AssertionError("unreachable")

    def fetch(self, requests, budget=None):
        """Run (message, name) requests in one session; their replies in the same order."""
        return self.run(lambda rec: [rec._get(msg, name) for msg, name in requests], budget)

    def keepalive(self):
        """Keep an idle session from expiring between scrapes; a lost one is reopened on the next scrape."""
        with self.lock:
            if self.sock is None:
                return
            try:
                self._call(MSG_KEEPALIVE, {"Name": "KeepAlive", "SessionID": f"0x{self.session:08X}"})
            except TimeoutError:
                self.timeouts += 1
                self._close()
            except (DvripError, OSError, ValueError):
                self._close()


class AlarmFeed:
    """A second session per recorder, subscribed to its alarm events.

    WorkState shows an alarm only while it is on, and a motion alarm lasts a few
    seconds: a scrape every 30 s almost never lands on one. The recorder pushes
    every alarm start and stop to subscribed clients (that is how XMeye gets its
    notifications), so this session listens for them and keeps what happened
    between scrapes. Its own socket, because pushes would interleave with the
    scrape session's request/reply pairs.
    """

    # A start this long after the previous stop opens a new episode; restarts
    # inside the gap (the recorder re-arms after EventLatch) extend the current one.
    EPISODE_GAP = 60
    # Events during the pause are lost; the recorder now and then drops this session.
    RETRY = 5
    # A recorder that keeps stalling gets slower and slower retries, up to this:
    # a login every 5 s while it does not answer only piles up sessions.
    RETRY_MAX = 60

    def __init__(self, address, username, password, keepalive):
        self.conn = Recorder(address, username, password)
        self.keepalive = keepalive
        self.lock = threading.Lock()
        self.up = False
        # Keyed by (channel index, event name).
        self.starts = {}    # alarm starts since the exporter started
        self.active = set()  # on right now
        self.latched = set()  # started since the last scrape
        self.episodes = {}  # (start time by the recorder's clock, last seen, epoch)

    def run(self):
        delay = self.RETRY
        while True:
            began = time.monotonic()
            try:
                self._listen()
            except Exception as exc:  # noqa: BLE001 - any failure: reconnect
                if isinstance(exc, TimeoutError):
                    self.conn.timeouts += 1
                sys.stderr.write(f"alarm feed {self.conn.address}: {exc}\n")
            with self.lock:
                self.up = False
                # Stops sent while disconnected are lost; do not keep an alarm on forever.
                self.active.clear()
            self.conn._close()
            # A session that held for a while was an ordinary drop: come back soon.
            held = time.monotonic() - began > self.RETRY_MAX
            delay = self.RETRY if held else min(delay * 2, self.RETRY_MAX)
            time.sleep(delay)

    def _listen(self):
        conn = self.conn
        conn._login()
        conn._call(MSG_GUARD, {"Name": "", "SessionID": f"0x{conn.session:08X}"})
        with self.lock:
            self.up = True
        heard = time.monotonic()
        while True:
            ready, _, _ = select.select([conn.sock], [], [], self.keepalive)
            if not ready:
                # Keepalive replies come back through the same loop; silence means a dead session.
                if time.monotonic() - heard > 3 * self.keepalive:
                    raise TimeoutError("no reply to keepalives")
                conn._send(MSG_KEEPALIVE, {"Name": "KeepAlive", "SessionID": f"0x{conn.session:08X}"})
                continue
            msg, body = conn._read()
            heard = time.monotonic()
            if msg == MSG_ALARM:
                self._alarm(body.get("AlarmInfo") or {})
            elif body.get("Ret") == RET_NOT_LOGGED_IN:
                raise SessionLost("session dropped")

    def _alarm(self, info):
        key = (int(info.get("Channel", -1)), str(info.get("Event", "")))
        now = time.time()
        with self.lock:
            if info.get("Status") == "Start":
                episode = self.episodes.get(key)
                if episode is None or (key not in self.active and now - episode[1] > self.EPISODE_GAP):
                    started = info.get("StartTime") or datetime.datetime.now().strftime(TIME_FORMAT)
                    self.episodes[key] = (started, now)
                else:
                    self.episodes[key] = (episode[0], now)
                self.starts[key] = self.starts.get(key, 0) + 1
                self.active.add(key)
                self.latched.add(key)
            elif info.get("Status") == "Stop":
                self.active.discard(key)
                if key in self.episodes:
                    self.episodes[key] = (self.episodes[key][0], now)

    def snapshot(self):
        """State for one scrape; clears the 'started since the last scrape' marks."""
        now = time.time()
        with self.lock:
            episodes = {k: (s, now if k in self.active else seen) for k, (s, seen) in self.episodes.items()}
            snap = {"up": self.up, "starts": dict(self.starts), "on": self.active | self.latched,
                    "episodes": episodes}
            self.latched.clear()
        return snap


def record_breaks(files, since):
    """Unplanned breaks in one channel's recording after `since`: (count, seconds with no file).

    The recorder cuts continuous recording into files of a fixed length
    (Record.PacketLength) on whole minutes, each starting where the previous one
    ends. A file that ends off the whole minute, or a gap before the next file,
    means recording was interrupted: the camera stream dropped and reconnected,
    the recorder rebooted (its daily auto-maintenance: one or two breaks) or its
    clock was set. The newest file is still open, its end does not count.
    """
    spans = sorted((b, e) for b, e in ((parse_time(f.get("BeginTime")), parse_time(f.get("EndTime"))) for f in files)
                   if b and e)
    count, missing = 0, 0
    for (_, end), (begin, _) in zip(spans, spans[1:]):
        if end < since:
            continue
        gap = (begin - end).total_seconds()
        off_minute = min(end.second, 60 - end.second) > BREAK_SLACK
        if off_minute or gap > BREAK_SLACK:
            count += 1
            missing += max(int(gap), 0)
    return count, missing


class StoragePoller:
    """A third session per recorder for the disk-bound requests, polled in the background.

    StorageInfo and the archive file list make the recorder go to its disk. While a
    camera stream keeps reconnecting, it answers them in tens of seconds or not at
    all (StorageInfo: 24 s to over 90 s), while status requests still take
    milliseconds. In the scrape, one such reply failed the whole scrape (up = 0);
    here it only delays this poll, and the scrape shows the last result.
    """

    def __init__(self, address, username, password, interval, keepalive):
        self.conn = Recorder(address, username, password, timeout=POLL_TIMEOUT)
        self.interval = interval
        self.keepalive = keepalive
        self.lock = threading.Lock()
        self.result = None  # the last successful poll, see _poll

    def run(self):
        last = None
        while True:
            if last is None or time.monotonic() - last >= self.interval:
                last = time.monotonic()
                try:
                    result = self.conn.run(self._poll)
                    with self.lock:
                        self.result = result
                except Exception as exc:  # noqa: BLE001 - any failure: next poll
                    sys.stderr.write(f"storage poll {self.conn.address}: {exc}\n")
            else:
                # The session outlives the pause between polls only with keepalives.
                self.conn.keepalive()
            time.sleep(self.keepalive)

    @staticmethod
    def _poll(rec):
        chn_status, storage = rec._get(MSG_CONFIG, "NetWork.ChnStatus"), rec._get(MSG_INFO, "StorageInfo")
        # The clock after StorageInfo: the age of the newest video is as of now, not as of the request.
        clock = parse_time(rec._get(MSG_TIME, "OPTimeQuery"))
        since = clock - BREAK_WINDOW
        breaks = {}
        for i, chn in enumerate(chn_status):
            if chn["Status"] in ("", "NoConfig"):
                continue
            # At most 64 files per reply: with more, the newest are missing and the
            # count is a lower bound - still far above any alert threshold.
            breaks[i] = record_breaks(rec._files(i, since, clock), since)
        return {"storage": storage, "clock": clock, "breaks": breaks, "at": time.time()}

    def snapshot(self):
        with self.lock:
            return self.result


def esc(value):
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class Metrics:
    def __init__(self):
        self.families = {}

    def add(self, name, kind, help_text, value, **labels):
        family = self.families.setdefault(name, (kind, help_text, []))
        family[2].append((labels, value))

    def render(self):
        out = []
        for name, (kind, help_text, samples) in self.families.items():
            out.append(f"# HELP {name} {help_text}")
            out.append(f"# TYPE {name} {kind}")
            for labels, value in samples:
                lbl = ",".join(f'{k}="{esc(v)}"' for k, v in labels.items())
                out.append(f"{name}{{{lbl}}} {value}" if lbl else f"{name} {value}")
        return "\n".join(out) + "\n"


def collect(recorder, feed, poller):
    m = Metrics()

    # Status only: these answer in milliseconds even while the disk-bound ones stall (StoragePoller).
    info, work, chn_status, titles = recorder.fetch([
        (MSG_INFO, "SystemInfo"),
        (MSG_INFO, "WorkState"),
        (MSG_CONFIG, "NetWork.ChnStatus"),
        (MSG_CHANNEL_TITLE, "ChannelTitle"),
    ], budget=SCRAPE_BUDGET)
    # Taken only after the recorder answered: a failed scrape must not swallow the marks.
    alarms = feed.snapshot()
    polled = poller.snapshot()
    m.add("dvr_alarm_feed_up", "gauge", "The alarm event subscription is connected.", int(alarms["up"]))
    for session, conn in (("scrape", recorder), ("storage", poller.conn), ("alarms", feed.conn)):
        m.add("dvr_request_timeouts_total", "counter",
              "Requests the recorder did not answer in time, by exporter session.", conn.timeouts, session=session)

    m.add("dvr_info", "gauge", "Recorder model and firmware.", 1,
          model=info.get("HardWare", ""), firmware=info.get("SoftWareVersion", ""),
          build=info.get("BuildTime", ""))

    # Channels: only the IP channels that have a camera configured (NoConfig = empty slot).
    # ChnStatus, WorkState.ChannelState and ChannelTitle are all indexed by channel.
    states = work["ChannelState"]
    loss, blind, motion = (int(work["AlarmState"][k]) for k in ("VideoLoss", "VideoBlind", "VideoMotion"))
    for i, chn in enumerate(chn_status):
        if chn["Status"] in ("", "NoConfig"):
            continue
        labels = {"channel": str(i + 1), "title": titles[i] if i < len(titles) else chn["ChnName"]}
        m.add("dvr_channel_connected", "gauge", "The recorder is receiving the camera's stream.",
              int(chn["Status"] == "Connected"), **labels)
        m.add("dvr_channel_recording", "gauge", "The channel is being recorded right now.",
              int(bool(states[i]["Record"])), **labels)
        # WorkState reports kbit/s.
        m.add("dvr_channel_bitrate_bits", "gauge", "Current stream bitrate, bits per second.",
              int(states[i]["Bitrate"]) * 1000, **labels)
        m.add("dvr_channel_video_loss", "gauge", "Video loss alarm on the channel.", (loss >> i) & 1, **labels)
        m.add("dvr_channel_video_blind", "gauge", "Camera tampering (blind) alarm on the channel.",
              (blind >> i) & 1, **labels)
        # WorkState sees only an alarm that is on at the instant of the scrape; the feed
        # adds the ones that started and ended since the previous scrape.
        m.add("dvr_channel_motion", "gauge", "Motion on the channel now or since the previous scrape.",
              int((motion >> i) & 1 or any((i, e) in alarms["on"] for e in MOTION_EVENTS)), **labels)
        for (ch, event), count in sorted(alarms["starts"].items()):
            if ch == i:
                m.add("dvr_channel_alarm_starts_total", "counter", "Alarm starts pushed by the recorder.",
                      count, event=event, **labels)
        # One series per episode: `started` is its start by the recorder's clock, the value
        # is when the alarm was last on (now while it lasts). Alerts key on `started`.
        for (ch, event), (started, seen) in sorted(alarms["episodes"].items()):
            if ch == i:
                m.add("dvr_channel_alarm_last_seen_timestamp_seconds", "gauge",
                      "Last time the latest alarm episode was on, Unix time.",
                      round(seen, 3), event=event, started=started, **labels)
        if polled and i in polled["breaks"]:
            count, missing = polled["breaks"][i]
            m.add("dvr_channel_record_breaks", "gauge",
                  "Unplanned breaks in the channel's recording over the last hour (stream reconnects, reboots).",
                  count, **labels)
            m.add("dvr_channel_record_gap_seconds", "gauge",
                  "Seconds of the last hour with no recording between the channel's archive files.", missing, **labels)

    if polled is None:
        # No disk poll has succeeded since the exporter started: no disk metrics yet.
        return m.render()
    m.add("dvr_storage_poll_timestamp_seconds", "gauge",
          "When the disk-bound requests (StorageInfo, archive files) last succeeded, Unix time.",
          round(polled["at"], 3))

    # Disks: every physical disk has a fixed set of partition slots, unused ones are all zeros.
    # The archive spans from the oldest start to the newest end over all partitions.
    disks, starts, ends = 0, [], []
    for disk in polled["storage"] or []:
        for n, part in enumerate(disk["Partition"]):
            size = int(part["TotalSpace"], 16)
            if not size:
                continue
            disks += 1
            labels = {"disk": str(disk["PlysicalNo"]), "partition": str(n)}
            m.add("dvr_disk_size_bytes", "gauge", "Partition size.", size * MIB, **labels)
            # With overwrite on (the default) a full disk is normal: the oldest video gets replaced.
            m.add("dvr_disk_free_bytes", "gauge", "Free space on the partition.", int(part["RemainSpace"], 16) * MIB, **labels)
            m.add("dvr_disk_status", "gauge", "Partition status as the recorder reports it, 0 = normal.",
                  int(part["Status"]), **labels)
            m.add("dvr_disk_current", "gauge", "The partition being recorded to now.", int(bool(part["IsCurrent"])), **labels)
            starts += [t for t in (parse_time(part["OldStartTime"]), parse_time(part["NewStartTime"])) if t]
            ends += [t for t in (parse_time(part["OldEndTime"]), parse_time(part["NewEndTime"])) if t]
    m.add("dvr_disks", "gauge", "Partitions with non-zero capacity (0 = no usable disk).", disks)

    # Both sides come from the recorder's own clock, so its time zone does not matter.
    # As of the last successful poll: a stalled poll shows as storage timeouts, not as a stopped recording.
    if ends:
        m.add("dvr_last_record_age_seconds", "gauge", "Time since the newest recorded video, by the recorder's clock.",
              # The open file's end can run a second ahead of OPTimeQuery's clock.
              max(0, int((polled["clock"] - max(ends)).total_seconds())))
        m.add("dvr_archive_depth_seconds", "gauge", "Span of the archive, from the oldest to the newest video.",
              int((max(ends) - min(starts)).total_seconds()) if starts else 0)

    return m.render()


class Handler(BaseHTTPRequestHandler):
    recorders = {}
    feeds = {}
    pollers = {}

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if url.path != "/metrics":
            self._reply(200, "DVRIP recorder exporter: /metrics?target=<address>\n")
            return
        target = urllib.parse.parse_qs(url.query).get("target", [""])[0]
        recorder = self.recorders.get(target)
        if recorder is None:
            self._reply(400, f"unknown target {target!r}\n")
            return
        try:
            body = collect(recorder, self.feeds[target], self.pollers[target])
        except Exception as exc:  # noqa: BLE001 - any failure means the scrape failed
            # A non-2xx answer makes Prometheus set up=0, which InstanceDown watches.
            self._reply(500, f"scrape of {target} failed: {exc}\n")
            return
        self._reply(200, body, "text/plain; version=0.0.4")

    def _reply(self, code, body, ctype="text/plain"):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except BrokenPipeError:
            pass  # Prometheus gave up on this scrape already


    def log_message(self, fmt, *args):
        # Successful scrapes would flood the journal; keep only errors.
        if args and str(args[1]).startswith(("4", "5")):
            sys.stderr.write(fmt % args + "\n")


def keepalive_loop(recorders, interval, stop):
    while not stop.wait(interval):
        for recorder in recorders:
            recorder.keepalive()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config.file", dest="config", required=True,
                    help='JSON: {"<address>": {"username": ..., "password": ...}}')
    ap.add_argument("--web.listen-address", dest="listen", default="127.0.0.1:9118")
    # Recorders announce AliveInterval ~20 s at login and drop sessions that stay silent.
    ap.add_argument("--keepalive-interval", dest="keepalive", type=float, default=15)
    # Disks and archive files change slowly, and asking makes the recorder go to its disk.
    ap.add_argument("--storage-interval", dest="storage", type=float, default=120)
    args = ap.parse_args()

    with open(args.config) as f:
        config = json.load(f)
    Handler.recorders = {addr: Recorder(addr, c["username"], c["password"]) for addr, c in config.items()}
    Handler.feeds = {addr: AlarmFeed(addr, c["username"], c["password"], args.keepalive) for addr, c in config.items()}
    Handler.pollers = {addr: StoragePoller(addr, c["username"], c["password"], args.storage, args.keepalive)
                       for addr, c in config.items()}

    threading.Thread(target=keepalive_loop, args=(Handler.recorders.values(), args.keepalive, threading.Event()),
                     daemon=True).start()
    for worker in (*Handler.feeds.values(), *Handler.pollers.values()):
        threading.Thread(target=worker.run, daemon=True).start()

    host, port = args.listen.rsplit(":", 1)
    ThreadingHTTPServer((host, int(port)), Handler).serve_forever()


if __name__ == "__main__":
    main()
