"""Add searchable, subset-embedded TrueType text to a PDF."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from .models import Mode

SIZE, LEADING, MARGIN = 12, 18, 24
A4 = (595.276, 841.89)


@dataclass(frozen=True)
class AnnotatedPDF:
    data: bytes
    mode: Mode


@dataclass(frozen=True)
class TextMetrics:
    advances: dict[str, float]
    left_pad: float
    right_pad: float
    descent: float
    leading: float


def check_font_license(font):
    license_text = " ".join(record.toUnicode().lower() for record in font["name"].names
                            if record.nameID in (13, 14))
    if ("sil open font license" not in license_text and "scripts.sil.org/ofl" not in license_text
            and "openfontlicense.org" not in license_text):
        raise ValueError("请配置带 SIL OFL 授权声明的中文 TrueType 字体")
    if "glyf" not in font or "OS/2" not in font or font["OS/2"].fsType & (0x0002 | 0x0100 | 0x0200):
        raise ValueError("OFL 字体必须含 glyf 轮廓并允许嵌入及子集化")


def _font_objects(writer, font_path: Path, text: str):
    from fontTools import subset
    from fontTools.ttLib import TTFont
    from fontTools.varLib.instancer import instantiateVariableFont
    from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject, TextStringObject

    with TTFont(font_path, recalcTimestamp=False) as font:
        check_font_license(font)
        cmap = font.getBestCmap()
        codes = sorted(set(map(ord, text)) - {10})
        # Keep the original Unicode in ToUnicode when a space needs a fallback glyph.
        mapped = {c: 32 if c not in cmap and chr(c).isspace() else c for c in codes}
        if any(c not in cmap for c in mapped.values()):
            raise ValueError("字体缺少事由所需字形")
        options = subset.Options()
        options.layout_features = []  # All glyph positioning is explicit in the PDF.
        options.name_IDs += [13, 14]
        subsetter = subset.Subsetter(options=options)
        subsetter.populate(unicodes=mapped.values())
        subsetter.subset(font)
        if "fvar" in font:
            defaults = {a.axisTag: max(a.minValue, min(400, a.maxValue)) if a.axisTag == "wght" else a.defaultValue
                        for a in font["fvar"].axes}
            instantiateVariableFont(font, defaults, inplace=True)
        font.flavor = None
        subset_id = sha256(bytes(str(codes), "ascii") + font.getTableData("glyf")).digest()
        prefix = "".join(chr(65 + b % 26) for b in subset_id[:6])
        ps_name = prefix + "+ReimburseReason"
        for record in font["name"].names:
            if record.nameID == 6:
                record.string = ps_name.encode(record.getEncoding())
        font["name"].setName(ps_name, 6, 3, 1, 0x409)
        raw = BytesIO()
        font.save(raw)
        head = font["head"]
        scale = 1000 / head.unitsPerEm
        cmap = font.getBestCmap()
        cid_by_code = {code: cid for cid, code in enumerate(codes, 1)}
        advances = {}
        left_pad = right_pad = 0.0
        widths = []
        cid_gid = bytearray(2 * (len(codes) + 1))
        for code, cid in cid_by_code.items():
            glyph = cmap[mapped[code]]
            cid_gid[2*cid:2*cid+2] = font.getGlyphID(glyph).to_bytes(2, "big")
            width = round(font["hmtx"][glyph][0] * scale)
            advances[chr(code)] = width * SIZE / 1000
            outline = font["glyf"][glyph]
            if outline.numberOfContours:
                left_pad = max(left_pad, -outline.xMin * SIZE / head.unitsPerEm)
                right_pad = max(right_pad, outline.xMax * SIZE / head.unitsPerEm - advances[chr(code)])
            widths.append(NumberObject(width))
        descent = max(4, -head.yMin * SIZE / head.unitsPerEm)
        metrics = TextMetrics(advances, left_pad, right_pad, descent,
                              max(LEADING, descent + head.yMax * SIZE / head.unitsPerEm))
        pdf_name = NameObject("/" + ps_name)
        stream = _stream(raw.getvalue())
        stream[NameObject("/Length1")] = NumberObject(len(raw.getvalue()))
        descriptor = DictionaryObject({
            NameObject('/Type'): NameObject('/FontDescriptor'), NameObject('/FontName'): pdf_name,
            NameObject('/Flags'): NumberObject(4), NameObject('/ItalicAngle'): NumberObject(0),
            NameObject('/FontBBox'): ArrayObject([NumberObject(round(v * scale)) for v in
                                                  (head.xMin, head.yMin, head.xMax, head.yMax)]),
            NameObject('/Ascent'): NumberObject(round(font['hhea'].ascent * scale)),
            NameObject('/Descent'): NumberObject(round(font['hhea'].descent * scale)),
            NameObject('/CapHeight'): NumberObject(round(getattr(font['OS/2'], 'sCapHeight', font['hhea'].ascent) * scale)),
            NameObject('/StemV'): NumberObject(80), NameObject('/FontFile2'): writer._add_object(stream)})
    cid = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/CIDFontType2'),
        NameObject('/BaseFont'): pdf_name, NameObject('/CIDSystemInfo'): DictionaryObject({
            NameObject('/Registry'): TextStringObject('Adobe'), NameObject('/Ordering'): TextStringObject('Identity'), NameObject('/Supplement'): NumberObject(0)}),
        NameObject('/FontDescriptor'): writer._add_object(descriptor), NameObject('/DW'): NumberObject(1000),
        NameObject('/W'): ArrayObject([NumberObject(1), ArrayObject(widths)]), NameObject('/CIDToGIDMap'): writer._add_object(_stream(cid_gid))})
    cid_ref = writer._add_object(cid)
    cmap_text = ['/CIDInit /ProcSet findresource begin', '12 dict begin', 'begincmap',
        '/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def',
        '/CMapName /Reimburse-UCS def', '/CMapType 2 def', '1 begincodespacerange', '<0000> <FFFF>', 'endcodespacerange']
    mappings = sorted(cid_by_code.items())
    for start in range(0, len(mappings), 100):
        chunk = mappings[start:start+100]
        cmap_text.append(f'{len(chunk)} beginbfchar')
        cmap_text.extend(f'<{cid:04X}> <{chr(code).encode("utf-16-be").hex().upper()}>' for code, cid in chunk)
        cmap_text.append('endbfchar')
    cmap_text += ['endcmap', 'CMapName currentdict /CMap defineresource pop', 'end', 'end']
    cmap_ref = writer._add_object(_stream('\n'.join(cmap_text).encode('ascii')))
    type0 = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type0'),
        NameObject('/BaseFont'): pdf_name, NameObject('/Encoding'): NameObject('/Identity-H'),
        NameObject('/DescendantFonts'): ArrayObject([cid_ref]), NameObject('/ToUnicode'): cmap_ref})
    return writer._add_object(type0), metrics, cid_by_code


def _stream(data):
    from pypdf.generic import DecodedStreamObject

    stream = DecodedStreamObject()
    stream.set_data(bytes(data))
    return stream


def _lines(text, advances, width):
    lines = []
    for paragraph in text.split("\n"):
        line, used = '', 0.0
        for char in paragraph:
            step = advances[char]
            if line and used + step > width:
                lines.append(line)
                line, used = '', 0.0
            line += char
            used += step
        lines.append(line)
    return lines


def _font_limits(page, name):
    font = page["/Resources"]["/Font"][name]
    if font.get("/Subtype") == "/Type0":
        if font.get("/Encoding") not in ("/Identity-H", "/UniGB-UTF16-H"):
            return None
        font = font["/DescendantFonts"][0].get_object()
    if font.get("/Subtype") not in ("/TrueType", "/Type1", "/CIDFontType2", "/CIDFontType0"):
        return None
    if "/FontDescriptor" in font:
        bbox = font["/FontDescriptor"]["/FontBBox"]
        return float(bbox[1]) / 1000, float(bbox[3]) / 1000
    # Standard unembedded horizontal fonts fit well inside +/- two em.
    if str(font.get("/BaseFont", "")).split("-")[0] in ("/Helvetica", "/Times", "/Courier", "/Symbol", "/ZapfDingbats"):
        return -2, 2
    return None


def _occupied_bands(page):
    """Bound each horizontal text-show operation across the full page width.

    A visitor can merge several lines into one callback or omit undecodable
    glyphs. Only accept operations for which the painted vertical extent is known.
    """
    if page.get("/Annots"):
        return None
    bands = []
    contents = page.get_contents()
    depth, in_text = 0, False
    limits = None
    y = 0
    if contents is not None:
        for args, op in contents.operations:
            if op == b"BT" and not in_text:
                in_text, y, limits = True, 0, None
            elif op == b"ET" and in_text:
                in_text = False
            elif op == b"q" and not in_text:
                depth += 1
            elif op == b"Q" and not in_text and depth:
                depth -= 1
            elif op == b"Tf" and in_text:
                bounds = _font_limits(page, args[0])
                if bounds is None or float(args[1]) <= 0:
                    return None
                limits = [v * float(args[1]) for v in bounds]
            elif op == b"Tm" and in_text and args[:4] == [1, 0, 0, 1]:
                y = float(args[5])
            elif op in (b"Td", b"TD") and in_text:
                y += float(args[1])
            elif op in (b"Tj", b"TJ") and in_text and limits is not None:
                bands.append((y + limits[0] - 4, y + limits[1] + 4))
            elif op == b"Tr" and in_text and args[0] in (0, 3):
                continue
            elif op in (b"g", b"G", b"rg", b"RG", b"k", b"K"):
                continue
            else:
                return None
    return None if depth or in_text else bands


def _placement(page, text, metrics):
    from pypdf.errors import PdfReadError

    try:
        occupied = _occupied_bands(page)
        rotation = page.rotation % 360
        if occupied is None or rotation not in (0, 90, 180, 270):
            return None
        media = page["/MediaBox"]
        crop = page.get("/CropBox", media).get_object()
        left, bottom = (max(float(crop[i]), float(media[i])) + MARGIN for i in (0, 1))
        right, top = (min(float(crop[i]), float(media[i])) - MARGIN for i in (2, 3))
        # A gap between consecutive occupied strips is safe at any X.
        lower = bottom
        for start, end in sorted(occupied) + [(float("inf"), float("inf"))]:
            upper = min(top, start)
            if upper > lower and right > left:
                width, height = right-left, upper-lower
                matrix = {0: (1, 0, 0, 1, left, lower),
                          90: (0, 1, -1, 0, right, lower),
                          180: (-1, 0, 0, -1, right, upper),
                          270: (0, -1, 1, 0, left, upper)}[rotation]
                if rotation in (90, 270):
                    width, height = height, width
                width -= metrics.left_pad + metrics.right_pad
                lines = _lines(text, metrics.advances, width)
                if width >= max(metrics.advances.values()) and height >= metrics.leading * len(lines):
                    return lines, matrix
            lower = max(lower, end)
    except (PdfReadError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        pass
    return None


def _add_text(writer, page, lines, matrix, font_ref, cid_by_code, metrics):
    from pypdf.generic import ArrayObject, DictionaryObject, NameObject

    # Resources (including /Font) may be shared by several pages.
    resources = DictionaryObject(page.get("/Resources", DictionaryObject()).get_object())
    fonts = DictionaryObject(resources.get("/Font", DictionaryObject()).get_object())
    name = "/Reason"
    while name in fonts:
        name += "_"
    fonts[NameObject(name)] = font_ref
    resources[NameObject("/Font")] = fonts
    page[NameObject("/Resources")] = resources
    commands = ["q", " ".join(f"{v:.4f}" for v in matrix) + " cm", "BT", f"{name} {SIZE} Tf",
                f"{metrics.left_pad:.4f} {(len(lines)-1)*metrics.leading+metrics.descent:.4f} Td"]
    for index, line in enumerate(lines):
        if index:
            commands.append(f"0 -{metrics.leading:.4f} Td")
        commands.append("<" + "".join(f"{cid_by_code[ord(c)]:04X}" for c in line) + "> Tj")
    commands.extend(["ET", "Q"])
    overlay = writer._add_object(_stream(("\n".join(commands)+"\n").encode("ascii")))
    existing = page.get("/Contents")
    if existing is None:
        page[NameObject("/Contents")] = overlay
    else:
        old = existing.get_object()
        streams = list(old) if isinstance(old, ArrayObject) else [existing]
        page[NameObject("/Contents")] = ArrayObject([writer._add_object(_stream(b"q\n")), *streams,
                                                     writer._add_object(_stream(b"\nQ\n")), overlay])


def _reason_text(reason):
    reason = reason.strip().replace('\r\n', '\n').replace('\r', '\n').replace('\t', ' ')
    if not reason or len(reason) > 4000:
        raise ValueError('请填写有效的出行事由')
    if any(ord(c) < 32 and c != '\n' for c in reason):
        raise ValueError('事由含有无效控制字符')
    return reason


def _a4_pages(writer, text, font_ref, metrics, codes, *, heading=''):
    margin = 54 if heading else MARGIN
    lines = _lines(text, metrics.advances, A4[0]-2*margin-metrics.left_pad-metrics.right_pad)
    start = 0
    while start < len(lines):
        page = writer.add_blank_page(*A4)
        top = A4[1] - margin
        if heading and start == 0:
            scale = 1.5
            width = sum(metrics.advances[c] for c in heading) * scale
            _add_text(writer, page, [heading], (scale, 0, 0, scale, (A4[0]-width)/2, top-30),
                      font_ref, codes, metrics)
            top -= 60
        per_page = max(1, int((top-margin)//metrics.leading))
        chunk = lines[start:start+per_page]
        _add_text(writer, page, chunk, (1, 0, 0, 1, margin, top-len(chunk)*metrics.leading),
                  font_ref, codes, metrics)
        start += len(chunk)


def _result(writer, mode):
    output = BytesIO()
    writer.write(output)
    return AnnotatedPDF(output.getvalue(), mode)


def standalone_pdf(reason: str, *, title: str, travel_date: str, font_path: Path) -> AnnotatedPDF:
    from pypdf import PdfWriter

    heading = '出行事由说明'
    text = f'事项：{title}\n出行日期：{travel_date or "未填写"}\n\n出行事由：{_reason_text(reason)}'
    writer = PdfWriter()
    try:
        font_ref, metrics, codes = _font_objects(writer, font_path, heading + text)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError('无法嵌入字体，请配置 OFL 中文 TrueType 字体') from exc
    _a4_pages(writer, text, font_ref, metrics, codes, heading=heading)
    return _result(writer, 'standalone')


def annotate_pdf(data: bytes, reason: str, *, font_path: Path, mode: Mode = 'overlay') -> AnnotatedPDF:
    from pypdf import PdfReader, PdfWriter

    if mode not in ('overlay', 'appendix'):
        raise ValueError('请选择有效的行程单副本模式')
    text = '出行事由：' + _reason_text(reason)
    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted or not reader.pages:
            raise ValueError('无法加注加密或空白文档')
        writer = PdfWriter(clone_from=reader)
        font_ref, metrics, codes = _font_objects(writer, font_path, text)
        target = writer.pages[0]
        placement = _placement(target, text, metrics) if mode == 'overlay' else None
        if placement:
            lines, matrix = placement
            _add_text(writer, target, lines, matrix, font_ref, codes, metrics)
        else:
            mode = 'appendix'
            _a4_pages(writer, text, font_ref, metrics, codes)
        return _result(writer, mode)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError('无法读取行程单或嵌入字体，请配置 OFL 中文 TrueType 字体') from exc
