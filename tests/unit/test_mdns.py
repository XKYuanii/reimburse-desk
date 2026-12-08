import ctypes
import socket
import struct
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest

from backend import sidecar
from backend.infra import lan, mdns


IP = "192.168.1.42"
HOST = b"\x0creimburse-pc\x05local\0"
PHONE = ("192.168.1.7", 5353)
HEADER = struct.Struct("!6H")


@pytest.mark.parametrize(("raw", "label"), [
    ("DESKTOP-6I676FS.LOCAL.", "desktop-6i676fs"),
    ("--My_电脑 !-- PC--", "my-pc"),
    ("a" * 52 + "-12345", "a" * 52), ("x" * 64, "x" * 53),
    ("---中文", "host"), ("", "host"),
])
def test_hostname(raw, label):
    assert mdns.mdns_hostname(raw) == "reimburse-" + label + ".local"


@pytest.mark.parametrize("ip", ["0.12.1.1", "127.5.4.3", "169.254.1.2", "198.18.0.1",
                                "198.19.255.255", "100.64.0.1", "100.127.255.255",
                                "224.0.0.251", "255.255.255.255", "invalid"])
def test_unusable_route_sources(ip):
    assert not lan._usable(ip)


@pytest.mark.parametrize("tunnel", [False, True])
def test_kernel_route_precedes_hostname_addresses(monkeypatch, tunnel):
    ethernet, switch, wsl = "10.11.0.8", "192.168.240.1", "172.31.20.1"
    monkeypatch.setattr(lan, "_gateway_ips", lambda: [IP, ethernet])
    destinations = []
    probe = MagicMock()
    probe.__enter__.return_value = probe
    def connect(destination):
        destinations.append(destination)
        if tunnel and destination[0] != "192.168.1.1":
            return_ip = switch if destination[0] == "1.1.1.1" else "198.18.0.1"
        else:
            return_ip = IP
        probe.getsockname.return_value = (return_ip, 12345)
    probe.connect.side_effect = connect
    monkeypatch.setattr(socket, "socket", lambda *args: probe)
    candidates = [switch, wsl, ethernet, "198.18.0.5", IP, "169.254.0.8", "127.0.0.7", "1.1.1.1", wsl]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args: [(None, None, None, None, (ip, 0)) for ip in candidates])
    assert lan.lan_addresses() == [IP, ethernet, switch, wsl]
    expected = ["223.5.5.5", "114.114.114.114", "1.1.1.1", "192.168.1.1"] if tunnel else ["223.5.5.5"]
    assert destinations == [(host, 53) for host in expected]
    probe.send.assert_not_called()
    probe.sendto.assert_not_called()


def test_default_route_fallback_and_no_physical_gateway(monkeypatch):
    monkeypatch.setattr(lan, "_route_source", lambda _: "172.31.20.1")
    monkeypatch.setattr(lan, "_gateway_ips", lambda: [IP])
    assert lan.primary_lan_ipv4() == IP
    monkeypatch.setattr(lan, "_gateway_ips", lambda: [])
    assert lan.primary_lan_ipv4() is None


def test_static_subnet_without_gateway_still_offers_direct_addresses(monkeypatch):
    switch = "192.168.240.1"
    rows = [(switch, 2), ("198.18.0.1", 3), ("169.254.1.7", 1), (IP, 1)]
    monkeypatch.setattr(lan, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(lan, "_gateway_ips", lambda: [])
    monkeypatch.setattr(lan, "_windows_addresses", lambda: [(socket.inet_aton(ip), i) for ip, i in rows])
    monkeypatch.setattr(lan, "_live_hardware", lambda index: index == 1)
    # The static address has no hostname registration.
    hosts = [switch, "127.0.0.1", "100.64.0.3", "10.12.1.5", "198.19.1.1"]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_: [(None, None, None, None, (ip, 0)) for ip in hosts])
    assert lan.primary_lan_ipv4() is None
    assert lan.lan_addresses() == [IP, "10.12.1.5", switch]


def test_windows_ip_helper_joins_default_routes_to_live_hardware(monkeypatch):
    # Supply native table bytes, including a lower-metric tunnel default route
    # and an on-link switch. The address table is deliberately in another order.
    def route(index, metric, destination=0):
        return struct.pack("<14I", destination, 0, 0, 1, index, 4, 0, 0, 0, metric, 0, 0, 0, 0)
    def reader(rows):
        data = struct.pack("<I", len(rows)) + b"".join(rows)
        def read(buffer, size, ordered):
            if buffer is None:
                ctypes.cast(size, ctypes.POINTER(ctypes.c_uint32))[0] = len(data)
                return 122
            buffer.raw = data
            return 0
        return read
    def interface(pointer):
        row = ctypes.cast(pointer, ctypes.POINTER(lan._InterfaceRow)).contents
        row.flags = int(row.index != 2)
        row.oper_status = 2 if row.index == 3 else 1
        return 0
    addresses = [(2, "10.8.0.2"), (1, IP), (3, "10.1.0.9"), (4, "192.168.240.1"), (5, "10.0.0.8")]
    api = SimpleNamespace(
        GetIpForwardTable=reader([route(4, 10, 123), route(2, 1), route(3, 5), route(5, 90), route(1, 20)]),
        GetIpAddrTable=reader([struct.pack("<4sI16x", socket.inet_aton(ip), index) for index, ip in addresses]),
        GetIfEntry2=interface,
    )
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(iphlpapi=api), raising=False)
    assert lan._windows_gateway_ips() == [IP, "10.0.0.8"]


def question(kind=1, qclass=1, host=HOST):
    return host + struct.pack("!HH", kind, qclass)


def query(*questions, flags=0):
    return HEADER.pack(0x1234, flags, len(questions), 0, 0, 0) + b"".join(questions)


@pytest.mark.parametrize(("kind", "qclass", "src_port", "destination"), [
    (1, 1, 5353, mdns.GROUP), (255, 0x8001, 5353, PHONE), (1, 1, 50001, (PHONE[0], 50001)),
])
def test_a_reply(kind, qclass, src_port, destination):
    # The matching question uses a compressed mixed-case suffix from another name.
    first = question(host=b"\x03www" + HOST.upper())
    questions = first + question(kind, qclass, b"\xc0\x10")
    packet = query(first, question(kind, qclass, b"\xc0\x10"))
    reply, dest = mdns._reply(packet, (PHONE[0], src_port), HOST, IP)
    legacy = src_port != 5353
    assert dest == destination
    assert HEADER.unpack_from(reply) == (0x1234 if legacy else 0, 0x8400, 2 if legacy else 0, 1, 0, 0)
    echoed = questions if legacy else b""
    record = HOST + struct.pack("!HHIH", 1, 1 if legacy else 0x8001, 120, 4) + socket.inet_aton(IP)
    assert reply[12:] == echoed + record


def test_ipv6_negative_response_names_the_host_without_an_address():
    req = query(question(28))
    reply, dest = mdns._reply(req, PHONE, HOST, IP)
    assert dest == mdns.GROUP and HEADER.unpack_from(reply) == (0, 0x8400, 0, 0, 0, 1)
    data = HOST + b"\0\x01\x40"
    assert reply[12:] == HOST + struct.pack("!HHIH", 47, 0x8001, 120, len(data)) + data
    legacy = (PHONE[0], 51000)
    reply, dest = mdns._reply(req, legacy, HOST, IP)
    assert dest == legacy
    assert reply == HEADER.pack(0x1234, 0x8400, 1, 0, 0, 0) + question(28)


@pytest.mark.parametrize("packet", [
    b"", query(question(), flags=0x8000), query(question(), flags=0x0800),
    query(question(host=b"\xc0\x0c")), query(question(host=b"\xc0\xff")),
    query(question(), b"\x09a"), query(question(), b"\xc0"), query(question(qclass=3)),
    query(question(host=b"\x12reimburse-pc.local\0")), query(question(15)),
])
def test_ignores_unrelated_and_invalid_queries(packet):
    assert mdns._reply(packet, PHONE, HOST, IP) is None


def test_route_refresh_announcements_recovery_and_goodbyes(monkeypatch):
    responder = mdns.MdnsResponder()
    monkeypatch.setattr(responder, "_probe", lambda name, ip: True)
    old, new = IP, "10.0.0.8"
    clock = 0
    probes, packets, sockets = [], [], []

    def advance(seconds):
        nonlocal clock
        clock += seconds

    def route():
        probes.append(clock)
        return None if clock < 15 else old if clock < 45 else new

    def open_socket(ip):
        if clock == 15:
            raise OSError("port in use")
        sock = Mock()
        sockets.append(sock)
        def receive(_):
            assert responder.active
            advance(0.5)
            if clock == 47:
                responder._stop.set()
            raise TimeoutError
        def send(data, dest):
            assert dest == mdns.GROUP
            kind, cls, ttl, size = struct.unpack_from("!HHIH", data, len(data) - 14)
            assert (kind, cls, size) == (1, 0x8001, 4)
            assert socket.inet_ntoa(data[-4:]) == ip
            packets.append((clock, ip, ttl))
        sock.recvfrom.side_effect = receive
        sock.sendto.side_effect = send
        return sock

    def idle(seconds):
        assert not responder.active and seconds > 0
        advance(seconds)

    monkeypatch.setattr(mdns, "time", Mock(monotonic=lambda: clock))
    monkeypatch.setattr(mdns, "primary_lan_ipv4", route)
    monkeypatch.setattr(mdns, "_multicast_socket", open_socket)
    monkeypatch.setattr(responder._stop, "wait", idle)
    responder._run()
    assert probes == [0, 15, 30, 45]
    assert packets == [(30, old, 120), (31, old, 120), (45, old, 0), (45, new, 120),
                       (46, new, 120), (47, new, 0)]
    assert not responder.active
    for sock in sockets:
        sock.close.assert_called_once()


def peer_answer(name, address, ttl=120):
    kind = 28 if ":" in address else 1
    data = socket.inet_pton(socket.AF_INET6 if kind == 28 else socket.AF_INET, address)
    # Compress the answer owner against the question as real peers may do.
    rr = b"\xc0\x0c" + struct.pack("!HHIH", kind, 0x8001, ttl, len(data)) + data
    return HEADER.pack(0, 0x8400, 1, 1, 0, 0) + question(255, host=name.upper()) + rr


@pytest.mark.parametrize(("occupied", "suffix"), [(0, ""), (1, "-2"), (2, "-3"), (3, None)])
def test_probes_before_publishing_or_falling_back(monkeypatch, occupied, suffix):
    # A 63-byte label whose first 61 bytes end in a hyphen stresses truncation.
    label = "reimburse-" + "x" * 50 + "-xy"
    monkeypatch.setattr(mdns, "mdns_hostname", lambda: label + ".local")
    monkeypatch.setattr(mdns, "primary_lan_ipv4", lambda: IP)
    monkeypatch.setattr(mdns, "time", SimpleNamespace(monotonic=lambda: 0.0))
    responder = mdns.MdnsResponder(probe_interval=0.01)
    sock = Mock()
    monkeypatch.setattr(mdns, "_multicast_socket", lambda ip: sock)
    names = [mdns._wire_name(value + ".local") for value in [label, label[:-3] + "-2", label[:-3] + "-3"]]
    queries, announced, pending = [], [], []
    def send(packet, dest):
        assert dest == mdns.GROUP and not responder.active
        if HEADER.unpack_from(packet)[1] & 0x8000:
            announced.append(packet[12:])
            return
        assert HEADER.unpack_from(packet) == (0, 0, 1, 0, 1, 0)
        name = next(name for name in names if packet[12:].startswith(name))
        assert packet[12:] == question(255, host=name) + mdns._record(name, 1, 1, 120, socket.inet_aton(IP))
        queries.append(name)
        # Looped-back packets, Goodbyes and equal A records are not conflicts.
        pending.extend([(packet, (IP, 5353)), (peer_answer(name, PHONE[0], ttl=0), PHONE),
                        (peer_answer(name, IP), PHONE)])
        if name in names[:occupied]:
            pending.append((peer_answer(name, PHONE[0] if name == names[0] else "fd00::1"), PHONE))
    def receive(_):
        if pending:
            return pending.pop(0)
        raise TimeoutError
    sock.sendto.side_effect = send
    sock.recvfrom.side_effect = receive
    assert responder._refresh() is (suffix is not None)
    assert queries == names[:occupied] + (3 * [names[occupied]] if suffix is not None else [])
    if suffix is None:
        assert not announced and not responder.active and responder.ip is None
        sock.close.assert_called_once()
    else:
        assert responder.ip == IP and mdns._wire_name(responder.host) == names[occupied]
        assert announced == [mdns._record(names[occupied], 1, 0x8001, 120, socket.inet_aton(IP))]


def test_runtime_conflict_retires_old_name_and_probes_next(monkeypatch):
    monkeypatch.setattr(mdns, "mdns_hostname", lambda: "reimburse-pc.local")
    monkeypatch.setattr(mdns, "primary_lan_ipv4", lambda: IP)
    responder = mdns.MdnsResponder(probe_interval=0.01)
    first, second = Mock(), Mock()
    monkeypatch.setattr(mdns, "_multicast_socket", Mock(side_effect=[first, second]))
    def receive(_):
        if not responder.active:
            raise TimeoutError
        if responder.host == "reimburse-pc.local":
            return peer_answer(HOST, PHONE[0]), PHONE
        responder._stop.set()
        return query(question(host=mdns._wire_name("reimburse-pc-2.local"))), PHONE
    first.recvfrom.side_effect = second.recvfrom.side_effect = receive
    responder._run()
    for sock, host, replies in [(first, "reimburse-pc.local", [120, 0]), (second, "reimburse-pc-2.local", [120, 120, 0])]:
        sent = [c.args[0] for c in sock.sendto.call_args_list]
        assert [HEADER.unpack_from(p)[1] for p in sent] == [0] * 3 + [0x8400] * len(replies)
        assert [p[12:] for p in sent[3:]] == [
            mdns._record(mdns._wire_name(host), 1, 0x8001, ttl, socket.inet_aton(IP)) for ttl in replies]
        sock.close.assert_called_once()


def test_simultaneous_probes_defer_only_to_the_winning_proposal():
    def proposal(ip):
        return HEADER.pack(0, 0, 1, 0, 1, 0) + question(255) + mdns._record(HOST, 1, 1, 120, socket.inet_aton(ip))
    assert mdns._conflicts(proposal("192.168.1.43"), PHONE, HOST, IP, probing=True)
    assert not mdns._conflicts(proposal("192.168.1.41"), PHONE, HOST, IP, probing=True)
    assert not mdns._conflicts(proposal("192.168.1.43"), PHONE, HOST, IP, probing=False)


def test_additional_address_compressed_against_srv_target():
    srv = b"\x03svc\x05local\0"
    target_offset = HEADER.size + len(srv) + 10 + 6
    service = mdns._record(srv, 33, 1, 120, struct.pack("!HHH", 0, 0, 8000) + HOST)
    owner = struct.pack("!H", 0xC000 | target_offset)
    packet = HEADER.pack(0, 0x8400, 0, 1, 0, 1) + service + mdns._record(owner, 1, 1, 120, socket.inet_aton(PHONE[0]))
    assert mdns._conflicts(packet, PHONE, HOST, IP, probing=False)
    assert not mdns._conflicts(packet[:-1], PHONE, HOST, IP, probing=False)
    assert not mdns._conflicts(packet, (IP, 5353), HOST, IP, probing=False)


def test_multicast_membership_and_egress_use_selected_address(monkeypatch):
    sock = Mock()
    monkeypatch.setattr(socket, "socket", lambda *args: sock)
    unicast = Mock()
    monkeypatch.setattr(mdns, "bind_unicast_interface", unicast)
    assert mdns._multicast_socket(IP) is sock
    packed = socket.inet_aton(IP)
    sock.bind.assert_called_once_with(("", 5353))
    opts = sock.setsockopt.call_args_list
    assert call(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1) in opts
    assert call(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(mdns.GROUP[0]) + packed) in opts
    assert call(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, packed) in opts
    assert call(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255) in opts
    assert call(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1) in opts
    unicast.assert_called_once_with(sock, packed)
    sock.bind.side_effect = OSError()
    with pytest.raises(OSError):
        mdns._multicast_socket(IP)
    sock.close.assert_called_once()


@pytest.mark.parametrize(("listen_lan", "ipv6_fails"), [(True, False), (True, True), (False, False)])
def test_listeners_close_on_exit_or_ipv6_bind_failure(monkeypatch, listen_lan, ipv6_fails):
    sockets = {}
    def create(family, kind):
        sock = MagicMock()
        sockets[family] = sock
        sock.__enter__.return_value = sock
        sock.__exit__.side_effect = lambda *_: sock.close()
        sock.getsockname.return_value = ("0.0.0.0", 8000)
        if family == socket.AF_INET6 and ipv6_fails:
            sock.bind.side_effect = OSError()
        return sock
    monkeypatch.setattr(socket, "socket", create)
    with ExitStack() as stack:
        listeners = sidecar.listening_sockets(stack, listen_lan, 8000)
        ipv4 = sockets[socket.AF_INET]
        ipv4.bind.assert_called_once_with(("0.0.0.0" if listen_lan else "127.0.0.1", 8000))
        ipv4.listen.assert_called_once_with(128)
        if listen_lan:
            ipv6 = sockets[socket.AF_INET6]
            ipv6.bind.assert_called_once_with(("::", 8000))
            ipv6.setsockopt.assert_any_call(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            if ipv6_fails:
                ipv6.close.assert_called_once()
        assert listeners == ([ipv4, ipv6] if listen_lan and not ipv6_fails else [ipv4])
    for sock in sockets.values():
        sock.close.assert_called_once()
