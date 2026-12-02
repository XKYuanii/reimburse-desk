"""Verify the install instructions and bytes in Tauri's Unicode NSIS 3 solid-ZLIB output."""
from pathlib import PureWindowsPath
import struct
import zlib

from scripts.release_inputs import sha


def verify_installer(path, expected):
    image = path.read_bytes()
    header = image.find(b"\xef\xbe\xad\xdeNullsoftInst") - 4
    if not image.startswith(b"MZ") or header < 0 or header % 512:
        raise ValueError("缺少 NSIS 安装头")
    header_length, length = struct.unpack_from("<II", image, header + 20)
    if header + length != len(image):
        raise ValueError("NSIS 安装包长度不匹配")
    stream = zlib.decompress(image[header + 28:], -15)
    if struct.unpack_from("<I", stream)[0] != header_length:
        raise ValueError("NSIS 指令头长度不匹配")
    instructions = memoryview(stream)[4:4 + header_length]
    data = memoryview(stream)[4 + header_length:]
    # Source/exehead/fileform.h: flags, then pairs (offset, count) for
    # NB_PAGES, NB_SECTIONS, NB_ENTRIES, NB_STRINGS, NB_LANGTABLES.
    entries, count, strings, _, end = struct.unpack_from("<5I", instructions, 20)
    names = bytes(instructions[strings:end]).decode("utf-16-le", errors="surrogatepass")
    installed = {}
    in_install_dir = False
    for i in range(count):
        opcode, a, b, c, *_ = struct.unpack_from("<7I", instructions, entries + 28 * i)
        if opcode == 11 and b:  # EW_CREATEDIR with the SetOutPath flag
            in_install_dir = names[a:names.index("\0", a)] == "\x03\u8095"  # NS_VAR_CODE, $INSTDIR
        if opcode != 20:  # EW_EXTRACTFILE
            continue
        name = names[b:names.index("\0", b)]
        if name.startswith("\x03\u809a\\"):  # NSIS extracts its plugins into $PLUGINSDIR
            continue
        rel = PureWindowsPath(name).as_posix()
        if not in_install_dir or rel not in expected or rel in installed:
            raise ValueError(f"NSIS 安装目标不符: {rel}")
        size = struct.unpack_from("<I", data, c)[0]
        content = data[c+4:c+4+size]
        if len(content) != size or sha(content) != expected[rel]:
            raise ValueError(f"NSIS 文件摘要不匹配: {rel}")
        installed[rel] = expected[rel]
    if installed.keys() != expected.keys():
        raise ValueError(f"NSIS 缺少文件: {sorted(expected.keys() - installed.keys())}")
    return dict(verified_files=len(installed), sha256=sha(image), files=installed)
