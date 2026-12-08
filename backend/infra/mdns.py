"""IPv4 multicast DNS for the capture service's single host record."""
import random
import re
import socket
import struct
import threading
import time
from contextlib import suppress

from .lan import bind_unicast_interface, primary_lan_ipv4


GROUP = ("224.0.0.251", 5353)
REFRESH_SECONDS = 15
TTL = 120
_MAX_NAMES = 3
_HEADER = struct.Struct("!6H")


def mdns_hostname(hostname: str | None = None) -> str:
    raw = socket.gethostname() if hostname is None else hostname
    name = raw.lower().rstrip(".").removesuffix(".local")
    label = re.sub("[^a-z0-9]+", "-", name).strip("-") or "host"
    return ("reimburse-" + label)[:63].rstrip("-") + ".local"


def _wire_name(host):
    return b"".join(bytes([len(label)]) + label.encode("ascii") for label in host.split(".")) + b"\0"


def _read_name(packet, offset, suffixes):
    # A pointer may refer to a name inside an earlier record's RDATA. Limit
    # each backward walk to the bytes before the pointer that led to it.
    labels = []
    limit = len(packet)
    end = None
    while True:
        if offset >= limit:
            raise ValueError("invalid DNS name")
        pos = offset
        size = packet[offset]
        offset += 1
        if size >= 192:
            if offset >= limit:
                raise ValueError("truncated DNS pointer")
            pointer = (size & 63) << 8 | packet[offset]
            if not _HEADER.size <= pointer < pos:
                raise ValueError("invalid DNS pointer")
            if end is None:
                end = offset + 1
            if pointer in suffixes:
                suffix = suffixes[pointer]
                break
            limit, offset = pos, pointer
            continue
        if size == 0:
            suffix = b"\0"
            break
        if size > 63 or offset + size >= limit or len(labels) >= 127:
            raise ValueError("invalid DNS name")
        labels.append((pos, packet[pos:offset + size].lower()))
        offset += size
    suffixes[pos] = suffix
    for pos, label in reversed(labels):
        suffix = label + suffix
        if len(suffix) > 255:
            raise ValueError("DNS name too long")
        suffixes[pos] = suffix
    return suffix, end if end is not None else offset


def _record(name, kind, record_class, ttl, data):
    return name + struct.pack("!HHIH", kind, record_class, ttl, len(data)) + data


def _conflicts(packet, source, name, ip, *, probing):
    if source[1] != GROUP[1] or source[0] == ip:
        return False
    try:
        _, flags, questions, answers, authorities, additional = _HEADER.unpack_from(packet)
        response = bool(flags & 0x8000)
        if flags & 0x780F or not (response or probing and authorities):
            return False
        suffixes = {}
        offset = _HEADER.size
        asks_name = False
        for _ in range(questions):
            owner, offset = _read_name(packet, offset, suffixes)
            kind, cls = struct.unpack_from("!HH", packet, offset)
            offset += 4
            asks_name |= owner == name and kind == 255 and cls & 0x7FFF in (1, 255)
        if not response and not asks_name:
            return False
        ours = socket.inet_aton(ip)
        proposals = []
        for i in range(answers + authorities + additional):
            owner, offset = _read_name(packet, offset, suffixes)
            kind, cls, ttl, size = struct.unpack_from("!HHIH", packet, offset)
            offset += 10
            end = offset + size
            if end > len(packet):
                return False
            data = packet[offset:end]
            offset = end
            if owner != name or cls & 0x7FFF != 1 or not ttl or (kind, size) not in ((1, 4), (28, 16)):
                continue
            if response and (kind == 28 or data != ours):
                return True
            # Competing probes put their proposed records in Authority. The
            # lexicographically later RR set wins (our set is a single IN A).
            if not response and answers <= i < answers + authorities:
                proposals.append((kind, data))
        return sorted(proposals) > [(1, ours)]
    except (IndexError, KeyError, ValueError, struct.error):
        pass
    return False


def _reply(packet, source, name, ip):
    try:
        txid, flags, count, _, _, _ = _HEADER.unpack_from(packet)
        if flags & 0xF800:  # response or nonstandard opcode
            return None
        offset = _HEADER.size
        matched = has_a = multicast = False
        suffixes = {}
        for _ in range(count):
            question, offset = _read_name(packet, offset, suffixes)
            kind, qclass = struct.unpack_from("!HH", packet, offset)
            offset += 4
            if question == name and kind in (1, 28, 255) and (qclass & 0x7FFF) in (1, 255):
                matched = True
                has_a |= kind != 28
                multicast |= not (qclass & 0x8000)
    except (IndexError, KeyError, ValueError, struct.error):
        return None
    if not matched:
        return None
    legacy = source[1] != GROUP[1]
    questions = packet[_HEADER.size:offset] if legacy else b""
    # An NSEC identifying this name lets mDNS clients cache a negative AAAA
    # result. A header with no name or records cannot be correlated to a query.
    negative = not has_a and not legacy
    header = _HEADER.pack(txid if legacy else 0, 0x8400, count if legacy else 0, int(has_a), 0, int(negative))
    records = b""
    if has_a:
        records = _record(name, 1, 1 if legacy else 0x8001, TTL, socket.inet_aton(ip))
    elif negative:
        records = _record(name, 47, 0x8001, TTL, name + b"\x00\x01\x40")  # only type A exists
    return header + questions + records, source if legacy or not multicast else GROUP


def _multicast_socket(ip):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        interface = socket.inet_aton(ip)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", GROUP[1]))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(GROUP[0]) + interface)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, interface)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
        bind_unicast_interface(sock, interface)
        sock.settimeout(0.5)
        return sock
    except OSError:
        sock.close()
        raise


class MdnsResponder:
    def __init__(self, *, probe_interval=0.25):
        self._base_host = mdns_hostname()
        self.host = self._base_host
        self._candidate = 1
        self._probe_interval = probe_interval
        self._name = _wire_name(self.host)
        self.ip = None
        self._sock = None
        self._stop = threading.Event()
        self._thread = None

    @property
    def active(self):
        return self.ip is not None

    def start(self):
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="capture-mdns", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join()
            self._thread = None

    def _announce(self, ip, ttl):
        answer = _record(self._name, 1, 0x8001, ttl, socket.inet_aton(ip))
        self._sock.sendto(_HEADER.pack(0, 0x8400, 0, 1, 0, 0) + answer, GROUP)

    def _leave(self):
        if self._sock is not None:
            if self.ip is not None:
                with suppress(OSError):
                    self._announce(self.ip, 0)
            self.ip = None
            self._sock.close()  # drops membership on the old interface
            self._sock = None

    def _probe(self, name, ip):
        # Port 5353 is shared with other responders. Ask for multicast replies
        # so a unicast defence cannot be delivered only to another socket.
        question = name + struct.pack("!HH", 255, 1)
        proposed = _record(name, 1, 1, TTL, socket.inet_aton(ip))
        query = _HEADER.pack(0, 0, 1, 0, 1, 0) + question + proposed
        if self._stop.wait(random.uniform(0, self._probe_interval)):
            return False
        for _ in range(3):
            self._sock.sendto(query, GROUP)
            deadline = time.monotonic() + self._probe_interval
            while (remaining := deadline - time.monotonic()) > 0:
                if self._stop.is_set():
                    return False
                self._sock.settimeout(remaining)
                try:
                    packet, source = self._sock.recvfrom(9000)
                except TimeoutError:
                    break
                if _conflicts(packet, source, name, ip, probing=True):
                    return False
        return not self._stop.is_set()

    def _refresh(self, *, conflict=False):
        ip = primary_lan_ipv4()
        if ip == self.ip and not conflict:
            return False
        first = self._candidate + int(conflict and ip == self.ip)
        self._leave()
        if ip:
            self._sock = _multicast_socket(ip)
            for number in range(first, _MAX_NAMES + 1):
                suffix = "" if number == 1 else f"-{number}"
                label = self._base_host.removesuffix(".local")[:63 - len(suffix)].rstrip("-")
                host = label + suffix + ".local"
                name = _wire_name(host)
                if self._probe(name, ip):
                    self._sock.settimeout(0.5)
                    self._name = name
                    self._announce(ip, TTL)
                    self._candidate, self.host, self.ip = number, host, ip
                    return True
                if self._stop.is_set():
                    break
            self._leave()
            self._candidate = 1  # retry the original name on the next route check
        return False

    def _run(self):
        refresh_at = 0
        repeat_at = None
        try:
            while not self._stop.is_set():
                now = time.monotonic()
                try:
                    if now >= refresh_at:
                        refresh_at = now + REFRESH_SECONDS
                        if self._refresh():
                            repeat_at = time.monotonic() + 1
                    if self._sock is None:
                        self._stop.wait(max(0, refresh_at - time.monotonic()))
                        continue
                    if repeat_at is not None and now >= repeat_at:
                        self._announce(self.ip, TTL)
                        repeat_at = None
                    try:
                        packet, source = self._sock.recvfrom(9000)
                    except TimeoutError:
                        continue
                    if _conflicts(packet, source, self._name, self.ip, probing=False):
                        claimed = self._refresh(conflict=True)
                        repeat_at = time.monotonic() + 1 if claimed else None
                        refresh_at = time.monotonic() + REFRESH_SECONDS
                        continue
                    reply = _reply(packet, source, self._name, self.ip)
                    if reply:
                        with suppress(OSError):
                            self._sock.sendto(*reply)
                except OSError:
                    self._leave()
        finally:
            self._leave()
