"""Extract painted PDF images for the platform OCR adapter without a rasterizer."""

import struct
import zlib


MAX_IMAGES = 12
MAX_PIXELS = 32_000_000
MAX_SIDE = 32768


def _painted_images(contents, resources, reader, visits, depth=0):
    from pypdf.generic import ContentStream, NameObject, StreamObject

    if depth > 8 or visits[0] > 128:
        raise ValueError("PDF 表单层级或数量超限")
    if contents is None:
        return
    visits[0] += 1
    for args, operator in contents.operations:
        if operator == b"INLINE IMAGE":
            aliases = {"/W": "/Width", "/H": "/Height", "/BPC": "/BitsPerComponent", "/CS": "/ColorSpace",
                       "/F": "/Filter", "/DP": "/DecodeParms", "/IM": "/ImageMask"}
            settings = {NameObject(aliases.get(k, k)): v for k, v in args["settings"].items()}
            yield StreamObject.initialize_from_dictionary({**settings, "__streamdata__": args["data"]}), resources
        elif operator == b"Do":
            obj = resources["/XObject"][args[0]]
            if obj.get("/Subtype") == "/Image":
                yield obj, resources
            elif obj.get("/Subtype") == "/Form":
                nested = obj["/Resources"] if "/Resources" in obj else resources
                yield from _painted_images(ContentStream(obj, reader), nested, reader, visits, depth + 1)


def _png_chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def _jpeg_size(data):
    # The native decoder uses the JPEG frame dimensions, independently of the PDF dictionary.
    offset = 2
    while offset + 4 <= len(data) and data[offset] == 0xff:
        offset += 1
        if data[offset] == 0xff:
            continue
        marker = data[offset]
        length = int.from_bytes(data[offset + 1:offset + 3], "big")
        if length < 2 or offset + 1 + length > len(data) or marker in (0xda, 0xd9):
            break
        if marker in (0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf):
            height, width = struct.unpack_from(">HH", data, offset + 4)
            return width, height
        offset += 1 + length
    raise ValueError("无法读取 PDF 内嵌 JPEG 的尺寸")


def _image_bytes(obj, resources, width, height):
    filters = obj["/Filter"] if "/Filter" in obj else []
    if not isinstance(filters, list):
        filters = [filters]
    allowed = {"/FlateDecode", "/Fl", "/DCTDecode", "/DCT", "/CCITTFaxDecode", "/CCF",
               "/ASCII85Decode", "/A85", "/ASCIIHexDecode", "/AHx", "/RunLengthDecode", "/RL"}
    if any(f not in allowed for f in filters):
        raise ValueError("PDF 图片使用了不支持的压缩格式")
    data = obj.get_data()
    if filters and filters[-1] in ("/DCTDecode", "/DCT") and data.startswith(b"\xff\xd8"):
        if _jpeg_size(data) != (width, height):
            raise ValueError("内嵌 JPEG 与 PDF 声明的尺寸不符")
        return ".jpg", data
    if filters and filters[-1] in ("/CCITTFaxDecode", "/CCF") and data.startswith((b"II", b"MM")):
        # pypdf wraps fax data as a TIFF using DecodeParms.Columns (default 1728).
        params = obj["/DecodeParms"] if "/DecodeParms" in obj else {}
        if isinstance(params, list):
            params = params[-1].get_object()
        columns = params.get("/Columns", 1728) if isinstance(params, dict) else 1728
        if columns != width:
            raise ValueError("内嵌传真图片与 PDF 声明的宽度不符")
        return ".tif", data
    space = obj["/ColorSpace"] if "/ColorSpace" in obj else "/DeviceGray"
    if isinstance(space, str) and "/ColorSpace" in resources and space in resources["/ColorSpace"]:
        space = resources["/ColorSpace"][space]
    if isinstance(space, list) and space[0] == "/ICCBased":
        space = {1: "/DeviceGray", 3: "/DeviceRGB"}.get(space[1].get_object().get("/N"))
    channels = 3 if space in ("/DeviceRGB", "/RGB") else 1 if space in ("/DeviceGray", "/G") else 0
    bits = int(obj.get("/BitsPerComponent", 1))
    if not channels or bits not in ((8, 16) if channels == 3 else (1, 2, 4, 8, 16)):
        raise ValueError("PDF 图片色彩空间或位深暂不支持")
    stride = (width * channels * bits + 7) // 8
    if len(data) != stride * height:
        raise ValueError("PDF 图片长度与尺寸不符")
    header = struct.pack(">IIBBBBB", width, height, bits, 2 if channels == 3 else 0, 0, 0, 0)
    compressor = zlib.compressobj(1)
    rows = (compressor.compress(b"\0" + data[i:i + stride]) for i in range(0, len(data), stride))
    packed = b"".join(rows) + compressor.flush()
    return ".png", b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", header) + _png_chunk(b"IDAT", packed) + _png_chunk(b"IEND", b"")


def page_images(reader, page_indices):
    count = pixels = 0
    visits = [0]
    for page_number, page in enumerate(reader.pages):
        if page_number not in page_indices:
            continue
        resources = page["/Resources"] if "/Resources" in page else {}
        for obj, resources_used in _painted_images(page.get_contents(), resources, reader, visits):
            width, height = int(obj["/Width"]), int(obj["/Height"])
            pixels += width * height
            count += 1
            if not (0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE) or count > MAX_IMAGES or pixels > MAX_PIXELS:
                raise ValueError("PDF 内嵌图片数量或尺寸超限")
            yield page_number, *_image_bytes(obj, resources_used, width, height)
