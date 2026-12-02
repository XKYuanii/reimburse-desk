"""Generate the tray and web icons from one receipt drawing, using the stdlib."""
import argparse
import os
import subprocess
from tempfile import TemporaryDirectory
from math import ceil, sqrt
from pathlib import Path
from struct import pack
import zlib


# Coordinates in the 64-unit design grid. The receipt has a torn lower edge.
PAPER = ((17, 12), (47, 12), (49, 14), (49, 52), (45, 49), (41, 52),
         (37, 49), (33, 52), (29, 49), (25, 52), (21, 49), (15, 53), (15, 14))
INK = (
    ((22, 20), (42, 20), (42, 23), (22, 23)),
    ((22, 27), (34, 27), (34, 30), (22, 30)),
    ((24, 38), (26.5, 35.5), (31, 40), (39, 32), (41.5, 34.5), (31, 45)),
)
DARK = (22, 76, 67)
LIGHT = (31, 107, 94)
ICO_SIZES = (256, 128, 64, 48, 32, 24, 20, 16)
SAMPLES = 4  # 16 coverage samples per pixel, including at the smallest native sizes.


def _scanline(size, y, full_bleed):
    """Label supersamples along a scanline as transparent, green or white."""
    width = size * SAMPLES
    row = bytearray(width)

    def fill(left, right, color):
        start = ceil(left * width / 64 - 0.5)
        stop = ceil(right * width / 64 - 0.5)
        row[start:stop] = bytes([color]) * (stop - start)

    dy = max(14 - y, y - 50, 0)
    inset = 0 if full_bleed else 14 - sqrt(14**2 - dy**2)
    fill(inset, 64 - inset, 1)
    for polygon, color in ((PAPER, 2), *((shape, 1) for shape in INK)):
        crossings = []
        for (x1, y1), (x2, y2) in zip(polygon, polygon[1:] + polygon[:1]):
            if min(y1, y2) <= y < max(y1, y2):
                crossings.append(x1 + (y - y1) * (x2 - x1) / (y2 - y1))
        crossings.sort()
        for left, right in zip(crossings[::2], crossings[1::2]):
            fill(left, right, color)
    return row


def _rows(size, full_bleed=False):
    for y in range(size):
        shade = (y + 0.5) / size
        ground = tuple(round(a + (b - a) * shade) for a, b in zip(DARK, LIGHT))
        samples = [_scanline(size, (y + (j + 0.5) / SAMPLES) * 64 / size, full_bleed)
                   for j in range(SAMPLES)]
        row = bytearray()
        for x in range(0, size * SAMPLES, SAMPLES):
            tile = b"".join(line[x:x + SAMPLES] for line in samples)
            green, white = tile.count(1), tile.count(2)
            covered = green + white
            if covered:
                row.extend((c * green + 255 * white) // covered for c in ground)
                row.append(round(255 * covered / len(tile)))
            else:
                row.extend(bytes(4))
        yield row


def png_bytes(size, *, full_bleed=False):
    def chunk(name, payload):
        return pack(">I", len(payload)) + name + payload + pack(">I", zlib.crc32(name + payload))

    header = pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    image = b"".join(b"\0" + row for row in _rows(size, full_bleed))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(image, 9)) + chunk(b"IEND", b"")


def dib_bytes(size, bgra_rows):
    pixels, mask = bytearray(), bytearray()
    for bgra in reversed(bgra_rows):
        pixels.extend(bgra)
        row = bytearray(4 * ((size + 31) // 32))
        for x, alpha in enumerate(bgra[3::4]):
            if not alpha:
                row[x // 8] |= 128 >> (x % 8)
        mask.extend(row)
    header = pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, len(pixels), 0, 0, 0, 0)
    return header + pixels + mask


def pack_icon(frames):
    entries = []
    offset = 6 + 16 * len(frames)
    for size, frame in frames:
        entries.append(pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(frame), offset))
        offset += len(frame)
    return pack("<HHH", 0, 1, len(frames)) + b"".join(entries) + b"".join(data for _, data in frames)


def icon_bytes(sizes=ICO_SIZES):
    frames = []
    for size in sizes:
        if size == 256:
            frames.append((size, png_bytes(size)))
        else:
            rows = list(_rows(size))
            for row in rows:
                row[0::4], row[2::4] = row[2::4], row[0::4]
            frames.append((size, dib_bytes(size, rows)))
    return pack_icon(frames)


def render_frames(source, output, sizes=ICO_SIZES, *, dib=False, portrait=False):
    """Decode with Windows Imaging Component and sample each size from the original."""
    render = r"""
    $ErrorActionPreference = 'Stop'
    Add-Type -AssemblyName PresentationCore,System.Drawing
    $stream = [IO.File]::OpenRead($env:ICON_INPUT)
    $png = [IO.MemoryStream]::new()
    try {
        $decoder = [Windows.Media.Imaging.BitmapDecoder]::Create($stream, 'PreservePixelFormat', 'OnDemand')
        $frame = $decoder.Frames[0]
        if ($decoder -is [Windows.Media.Imaging.IconBitmapDecoder]) {
            $frame = $decoder.Frames | Sort-Object PixelWidth -Descending | Select-Object -First 1
        }
        if ([long]$frame.PixelWidth * $frame.PixelHeight -gt 40000000) { throw 'Image is too large' }
        $encoder = [Windows.Media.Imaging.PngBitmapEncoder]::new()
        $encoder.Frames.Add($frame)
        $encoder.Save($png)
        $png.Position = 0
        $image = [Drawing.Bitmap]::new($png)
        $attrs = [Drawing.Imaging.ImageAttributes]::new()
        try {
            $attrs.SetWrapMode([Drawing.Drawing2D.WrapMode]::TileFlipXY)
            $w = $image.Width
            $h = $image.Height
            if ($env:ICON_PORTRAIT -eq '1') { $w = $h = [Math]::Min($w, $h) }
            foreach ($value in $env:ICON_SIZES.Split(',')) {
                $size = [int]$value
                $fmt = [Drawing.Imaging.PixelFormat]::Format32bppArgb
                $bitmap = [Drawing.Bitmap]::new($size, $size, $fmt)
                $g = [Drawing.Graphics]::FromImage($bitmap)
                try {
                    if ($env:ICON_PORTRAIT -eq '1') { $g.Clear([Drawing.ColorTranslator]::FromHtml('#fff1f5')) }
                    $g.InterpolationMode = 'HighQualityBicubic'
                    $g.SmoothingMode = 'HighQuality'
                    $g.PixelOffsetMode = 'Half'
                    $scale = $size / [Math]::Max($w, $h)
                    $dw = [Math]::Max(1, [Math]::Round($w * $scale))
                    $dh = [Math]::Max(1, [Math]::Round($h * $scale))
                    $dest = [Drawing.Rectangle]::new([int](($size-$dw)/2), [int](($size-$dh)/2), $dw, $dh)
                    $g.DrawImage($image, $dest, 0, 0, $w, $h, [Drawing.GraphicsUnit]::Pixel, $attrs)
                    $bitmap.Save((Join-Path $env:ICON_STAGE "$size.png"), [Drawing.Imaging.ImageFormat]::Png)
                    if ($env:ICON_DIB -eq '1' -and $size -lt 256) {
                        $rect = [Drawing.Rectangle]::new(0, 0, $size, $size)
                        $bits = $bitmap.LockBits($rect, 'ReadOnly', $fmt)
                        try {
                            $bytes = [byte[]]::new($size * $size * 4)
                            [Runtime.InteropServices.Marshal]::Copy($bits.Scan0, $bytes, 0, $bytes.Length)
                            [IO.File]::WriteAllBytes((Join-Path $env:ICON_STAGE "$size.bgra"), $bytes)
                        } finally { $bitmap.UnlockBits($bits) }
                    }
                } finally { $g.Dispose(); $bitmap.Dispose() }
            }
        } finally { $attrs.Dispose(); $image.Dispose() }
    } finally { $png.Dispose(); $stream.Dispose() }
    """
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-Command", render], check=True,
                       capture_output=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW,
                       env={**os.environ, "ICON_INPUT": str(source.resolve()), "ICON_STAGE": str(output.resolve()),
                            "ICON_SIZES": ",".join(map(str, sizes)), "ICON_DIB": str(int(dib)),
                            "ICON_PORTRAIT": str(int(portrait))})
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("无法解码或缩放应用图标，请检查图片格式和尺寸") from exc


def personal_icons(source, output, *, portrait=False):
    """Produce native and web icons together, from the largest available input frame."""
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output) as staging:
        stage = Path(staging)
        render_frames(source, stage, (*ICO_SIZES, 180, 192, 512), dib=True, portrait=portrait)
        frames = [(256, (stage / "256.png").read_bytes())]
        for size in ICO_SIZES[1:]:
            bgra = (stage / f"{size}.bgra").read_bytes()
            rows = [bgra[n:n + size * 4] for n in range(0, len(bgra), size * 4)]
            frames.append((size, dib_bytes(size, rows)))
        (output / "icon.ico").write_bytes(pack_icon(frames))
        for size, name in [(180, "apple-touch-icon.png"), (192, "icon-192.png"), (512, "icon-512.png"),
                           *((n, f"{n}x{n}.png") for n in (32, 128, 256))]:
            (stage / f"{size}.png").replace(output / name)


def portrait_icons(source, output):
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output) as staging:
        stage = Path(staging)
        personal_icons(source, stage, portrait=True)
        for name in ("favicon.ico", "reimburse.ico"):
            (output / name).write_bytes((stage / "icon.ico").read_bytes())
        for name in ("apple-touch-icon.png", "icon-192.png", "icon-512.png"):
            (stage / name).replace(output / name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--portrait", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.portrait or args.output:
        if not (args.portrait and args.output):
            parser.error("--portrait and --output must be supplied together")
        portrait_icons(args.portrait, args.output)
    else:
        desktop = Path(__file__).resolve().parent
        public = desktop.parent / "frontend/public"
        ico = icon_bytes()
        native = desktop.parent / "src-tauri/icons"
        (native / "icon.ico").write_bytes(ico)
        for size in (256, 128, 32):
            (native / f"{size}x{size}.png").write_bytes(png_bytes(size))
        (desktop / "reimburse.ico").write_bytes(ico)
        (public / "favicon.ico").write_bytes(ico)
        (public / "apple-touch-icon.png").write_bytes(png_bytes(180, full_bleed=True))
        for size in (192, 512):
            (public / f"icon-{size}.png").write_bytes(png_bytes(size))
