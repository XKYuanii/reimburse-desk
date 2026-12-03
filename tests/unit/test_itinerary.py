from io import BytesIO

import pytest
from fontTools.ttLib import TTFont
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (ArrayObject, DecodedStreamObject, IndirectObject, NameObject,
                           RectangleObject, StreamObject, read_object)

from backend.core.itinerary import A4, annotate_pdf, standalone_pdf


def dictionary(raw):
    return read_object(BytesIO(raw), None)


def boundary_pdf(*, painting=None, rotation=0, annotation=False):
    writer = PdfWriter()
    page = writer.add_blank_page(600, 600)
    page.cropbox = RectangleObject([100, 200, 530, 520])
    page.rotate(rotation)
    page[NameObject("/Resources")] = dictionary(b"<< /Font << /Body << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >>")

    def stream(data, attrs=None):
        obj = DecodedStreamObject()
        obj.set_data(data)
        if attrs:
            obj.update(dictionary(attrs))
        return writer._add_object(obj)

    first = b"BT /Body 12 Tf 120 460 Td (Original body) Tj ET\n"
    second = b"BT /Body 12 Tf 120 224 Td (Footer) Tj 3 Tr ET\n"
    if painting == "rectangle":
        second += b"0 0 600 600 re f\n"
    if painting in ("image", "form"):
        if painting == "image":
            obj = stream(b"\x00", b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /BitsPerComponent 8 /ColorSpace /DeviceGray >>")
            first = b""  # Scan with no text layer.
        else:
            obj = stream(b"0 0 1 1 re f", b"<< /Type /XObject /Subtype /Form /BBox [0 0 1 1] /Resources << >> >>")
        xobjects = dictionary(b"<< >>")
        xobjects[NameObject("/X")] = obj
        page["/Resources"][NameObject("/XObject")] = xobjects
        second = b"q 600 0 0 600 0 0 cm /X Do Q\n"
    if painting == "clip":
        second += b"1 1 2 2 re W n\n"
    if painting == "scale":
        second += b"0.01 0 0 0.01 0 0 cm\n"
    page[NameObject("/Contents")] = ArrayObject([stream(first), stream(second)])
    if annotation:
        note = dictionary(b"<< /Type /Annot /Subtype /Text /Rect [200 220 240 260] /Contents (Note) >>")
        page[NameObject("/Annots")] = ArrayObject([writer._add_object(note)])
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_flat_streams_visible_subset_inside_offset_crop(font_path, rotation):
    data = boundary_pdf(rotation=rotation)
    result = annotate_pdf(data, "现场\u2002验收", font_path=font_path)
    assert result.mode == "overlay" and len(result.data) - len(data) < 500_000
    original = PdfReader(BytesIO(data)).pages[0]
    page, = PdfReader(BytesIO(result.data), strict=True).pages
    assert list(page.cropbox) == [100, 200, 530, 520] and page.rotation == rotation
    refs = page["/Contents"]
    assert all(isinstance(ref, IndirectObject) and isinstance(ref.get_object(), StreamObject) for ref in refs)
    streams = [ref.get_object().get_data() for ref in refs]
    assert streams[1:-2] == [ref.get_object().get_data() for ref in original["/Contents"]]
    assert streams[0].strip() == b"q" and streams[-2].strip() == b"Q"
    assert b"3 Tr" in streams[-3]
    assert "Original body" in page.extract_text() and "Footer" in page.extract_text()
    assert "出行事由：现场\u2002验收" in page.extract_text()
    body = page.get_contents().operations
    matrix, = [args for args, op in body if op == b"cm"]
    dx, dy = next(args for args, op in reversed(body) if op == b"Td")
    a, b, c, d, x, y = matrix
    x0, y0 = a*dx+c*dy+x, b*dx+d*dy+y
    assert 100 < x0 < 530 and 248 < y0 < 436
    assert list(matrix[:4]) == {0: [1,0,0,1], 90: [0,1,-1,0], 180: [-1,0,0,-1], 270: [0,-1,1,0]}[rotation]

    pdf_font = page["/Resources"]["/Font"]["/Reason"]
    cid = pdf_font["/DescendantFonts"][0].get_object()
    desc = cid["/FontDescriptor"]
    embedded = TTFont(BytesIO(desc["/FontFile2"].get_data()))
    assert embedded["maxp"].numGlyphs < 100
    assert str(pdf_font["/BaseFont"]) == cid["/BaseFont"] == desc["/FontName"] == "/" + embedded["name"].getDebugName(6)
    head = embedded["head"]
    scaled = lambda value: round(value * 1000 / head.unitsPerEm)
    assert list(desc["/FontBBox"]) == list(map(scaled, (head.xMin, head.yMin, head.xMax, head.yMax)))
    assert desc["/Ascent"] == scaled(embedded["hhea"].ascent)
    assert desc["/Descent"] == scaled(embedded["hhea"].descent)
    assert desc["/CapHeight"] == scaled(embedded["OS/2"].sCapHeight)


@pytest.mark.parametrize("painting,note", [("rectangle", False), ("image", False), ("form", False),
                                           ("clip", False), ("scale", False), (None, True)])
def test_short_reason_falls_back_without_touching_original_page(font_path, painting, note):
    data = boundary_pdf(painting=painting, rotation=90, annotation=note)
    result = annotate_pdf(data, "验收", font_path=font_path)
    assert result.mode == "appendix"
    original = PdfReader(BytesIO(data)).pages[0]
    first, appendix = PdfReader(BytesIO(result.data), strict=True).pages
    assert first.rotation == 90 and first.cropbox == original.cropbox
    assert [s.get_object().get_data() for s in first["/Contents"]] == [
        s.get_object().get_data() for s in original["/Contents"]]
    assert "/Reason" not in first["/Resources"]["/Font"]
    if note:
        assert first["/Annots"][0].get_object()["/Rect"] == [200, 220, 240, 260]
    assert appendix.extract_text() == "出行事由：验收"


def test_long_appendix_and_font_validation(font_path, tmp_path):
    data = boundary_pdf()
    reason = "车费说明和现场验收" * 300
    result = annotate_pdf(data, reason, mode="appendix", font_path=font_path)
    pages = PdfReader(BytesIO(result.data)).pages
    assert len(pages) > 2
    assert "".join(p.extract_text().replace("\n", "") for p in pages[1:]) == "出行事由：" + reason
    with pytest.raises(ValueError):
        annotate_pdf(data, " ", font_path=font_path)
    with pytest.raises(ValueError, match="OFL"):
        annotate_pdf(data, "验收", font_path=tmp_path / "missing.ttf")


def test_standalone_paginates_searchable_chinese_on_a4(font_path):
    body = "现场验收合成样件。" * 300
    result = standalone_pdf(body, title="测试事项", travel_date="2026-11-25", font_path=font_path)
    pages = PdfReader(BytesIO(result.data), strict=True).pages
    assert result.mode == "standalone" and len(pages) > 1
    assert all((float(p.mediabox.width), float(p.mediabox.height)) == pytest.approx(A4) for p in pages)
    text = "".join(p.extract_text().replace("\n", "") for p in pages)
    assert text == "出行事由说明事项：测试事项出行日期：2026-11-25出行事由：" + body


@pytest.mark.parametrize("restriction", ["license", "embedding"])
def test_reject_font_without_ofl_or_embedding_permission(font_path, restriction, tmp_path):
    # Mutate only metadata of a small synthetic test font in memory.
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.ttGlyphPen import TTGlyphPen
    builder = FontBuilder(1024, isTTF=True)
    builder.setupGlyphOrder([".notdef", "space"])
    builder.setupCharacterMap({32: "space"})
    builder.setupGlyf({g: TTGlyphPen(None).glyph() for g in (".notdef", "space")})
    builder.setupHorizontalMetrics({g: (500, 0) for g in (".notdef", "space")})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": "Test", "psName": "Test",
                            "licenseDescription": "SIL Open Font License" if restriction == "embedding" else "Restricted"})
    builder.setupOS2(fsType=2 if restriction == "embedding" else 0)
    builder.setupPost()
    path = tmp_path / "test.ttf"
    builder.save(path)
    with pytest.raises(ValueError, match="OFL"):
        annotate_pdf(boundary_pdf(), "验收", font_path=path)

def test_missing_en_space_uses_space_outline_and_keeps_unicode(font_path, tmp_path):
    from fontTools import subset
    path = tmp_path / "subset.ttf"
    with TTFont(font_path) as font:
        options = subset.Options()
        options.name_IDs += [13, 14]
        selected = subset.Subsetter(options=options)
        selected.populate(text="出行事由：验收 ")
        selected.subset(font)
        assert 0x2002 not in font.getBestCmap()
        font.save(path)
    result = annotate_pdf(boundary_pdf(), "验\u2002收", font_path=path)
    page = PdfReader(BytesIO(result.data)).pages[0]
    assert "验\u2002收" in page.extract_text()
    cid = page["/Resources"]["/Font"]["/Reason"]["/DescendantFonts"][0].get_object()
    embedded = TTFont(BytesIO(cid["/FontDescriptor"]["/FontFile2"].get_data()))
    cid_of_space = sorted(set(map(ord, "出行事由：验\u2002收"))).index(0x2002) + 1
    actual = int.from_bytes(cid["/CIDToGIDMap"].get_data()[2*cid_of_space:2*cid_of_space+2], "big")
    assert actual == embedded.getGlyphID(embedded.getBestCmap()[32])
