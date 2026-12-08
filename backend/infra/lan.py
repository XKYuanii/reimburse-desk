"""Select the local IPv4 source without sending any probe packets."""
import ctypes
import ipaddress
import os
import socket
import struct


_PROBES = (
    "223.5.5.5", "114.114.114.114", "1.1.1.1",
    "192.168.1.1", "192.168.0.1", "192.168.31.1", "192.168.2.1",
    "192.168.50.1", "192.168.100.1", "10.0.0.1", "172.16.0.1",
)
_EXCLUDED = tuple(map(ipaddress.IPv4Network, (
    "0.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16", "198.18.0.0/15",
    "100.64.0.0/10", "224.0.0.0/3",
)))
_PRIVATE = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def _usable(ip):
    try:
        addr = ipaddress.IPv4Address(ip)
    except ipaddress.AddressValueError:
        return False
    return not any(addr in net for net in _EXCLUDED)


def _route_source(destination):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((destination, 53))
            return sock.getsockname()[0]
    except OSError:
        return None


def _ip_table(reader, layout):
    # GetIpForwardTable and GetIpAddrTable return a DWORD count followed by
    # DWORD-aligned rows. Retry if the table grows between the two calls.
    size = ctypes.c_uint32()
    buffer = None
    for _ in range(3):
        error = reader(buffer, ctypes.byref(size), False)
        if error == 0 and buffer is not None:
            count, = struct.unpack_from("<I", buffer)
            return layout.iter_unpack(buffer.raw[4:4 + count * layout.size])
        if error != 122:  # ERROR_INSUFFICIENT_BUFFER
            break
        buffer = ctypes.create_string_buffer(size.value)
    raise OSError(error, "IP Helper table unavailable")


class _InterfaceRow(ctypes.Structure):
    # Windows SDK MIB_IF_ROW2. Only the index, flags and OperStatus are read.
    _fields_ = [
        ("luid", ctypes.c_uint64), ("index", ctypes.c_uint32), ("guid", ctypes.c_byte * 16),
        ("alias", ctypes.c_wchar * 257), ("description", ctypes.c_wchar * 257),
        ("address_length", ctypes.c_uint32), ("addresses", ctypes.c_byte * 64),
        ("mtu", ctypes.c_uint32), ("type", ctypes.c_uint32), ("media_fields", ctypes.c_uint32 * 5),
        ("flags", ctypes.c_ubyte), ("oper_status", ctypes.c_uint32),
        ("admin_status", ctypes.c_uint32), ("media_state", ctypes.c_uint32),
        ("network_guid", ctypes.c_byte * 16), ("connection_type", ctypes.c_uint32),
        ("speeds_and_counters", ctypes.c_uint64 * 20),
    ]


def _windows_addresses():
    # MIB_IPADDRROW: retain the network-order address and the host-order index.
    return _ip_table(ctypes.windll.iphlpapi.GetIpAddrTable, struct.Struct("<4sI16x"))


def bind_unicast_interface(sock, address):
    if os.name == "nt":
        for packed, index in _windows_addresses():
            if packed == address:
                # Winsock IP_UNICAST_IF takes a network-order interface index.
                sock.setsockopt(socket.IPPROTO_IP, getattr(socket, "IP_UNICAST_IF", 31), struct.pack("!I", index))
                return
        raise OSError("IPv4 interface is no longer available")


def _live_hardware(index):
    row = _InterfaceRow(index=index)
    return (ctypes.windll.iphlpapi.GetIfEntry2(ctypes.byref(row)) == 0
            and row.oper_status == 1 and bool(row.flags & 1))


def _windows_gateway_ips():
    """IPv4 addresses on live hardware interfaces with a default gateway, in metric order."""
    api = ctypes.windll.iphlpapi
    # MIB_IPFORWARDROW: destination, mask, policy, next hop, ifIndex, type,
    # protocol, age, AS, metrics 1..5. Metric1 includes the interface metric.
    routes = _ip_table(api.GetIpForwardTable, struct.Struct("<14I"))
    defaults = sorted((r[9], r[4]) for r in routes if r[0] == r[1] == 0 and r[3] and r[5] == 4)
    addresses = list(_windows_addresses())
    found = []
    for _, index in defaults:
        if not _live_hardware(index):
            continue
        for packed, addr_index in addresses:
            ip = socket.inet_ntoa(packed)
            if addr_index == index and _usable(ip) and ip not in found:
                found.append(ip)
    return found


def _gateway_ips():
    if os.name != "nt":
        return None
    try:
        return _windows_gateway_ips()
    except OSError:
        # No verified adapter on this pass. The responder will retry.
        return []


def _primary(gateways):
    if gateways == []:
        return None
    for destination in _PROBES:
        ip = _route_source(destination)
        if ip and _usable(ip) and (gateways is None or ip in gateways):
            return ip
    return gateways[0] if gateways else None


def primary_lan_ipv4() -> str | None:
    return _primary(_gateway_ips())


def lan_addresses() -> list[str]:
    gateways = _gateway_ips()
    primary = _primary(gateways)
    found = [primary] if primary else []
    software_ips = []
    if not primary and os.name == "nt":
        # A static Wi-Fi/Ethernet subnet can be reachable without a gateway
        # or a hostname registration. Prefer its address to virtual switches.
        try:
            for packed, index in _windows_addresses():
                ip = socket.inet_ntoa(packed)
                if _usable(ip):
                    target = found if _live_hardware(index) else software_ips
                    if ip not in target:
                        target.append(ip)
        except OSError:
            pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not _usable(ip) or ip in found or ip in software_ips:
                continue
            if not primary or any(ipaddress.IPv4Address(ip) in net for net in _PRIVATE):
                found.append(ip)
    except OSError:
        pass
    if gateways:
        found[1:] = sorted(found[1:], key=lambda ip: ip not in gateways)
    return found + [ip for ip in software_ips if ip not in found]
