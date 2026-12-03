from hashlib import sha256
from io import BytesIO
import stat
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pytest

from backend.infra import backup, material_archive as archive
from test_capture_api import multipart


def packed(entries):
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as z:
        for name, data in entries:
            z.writestr(name, data)
    return buffer.getvalue()


def upload(api, data, name="batch.zip", mode="auto"):
    return multipart(api, "/api/files/import-archive?group_mode=" + mode, [("file", name, data)], {}, {})


@pytest.mark.parametrize("mode", ["auto", "none"])
def test_archive_receipts_and_complete_ofd(server, xml, ofd, mode):
    original = ofd({"OFD.xml": b"<OFD/>", "Doc_0/Attachs/invoice.xml": xml()})
    linked = ZipInfo("linked.xml")
    linked.external_attr = (stat.S_IFLNK | 0o777) << 16
    batch = packed([("receipts/a.xml", xml()), ("receipts/b/duplicate.xml", xml()), ("receipts/b/bill.ofd", original),
                    ("notes.txt", b"synthetic"), ("nested.zip", packed([])), ("../escaped.xml", xml()),
                    ("/absolute.xml", xml()), (linked, b"synthetic"), ("invalid.png", b"plain text"),
                    ("a/b/c/d/e/f/g/h/i/deep.xml", xml())])
    with server(start_worker=False) as api:
        reply = upload(api, batch, mode=mode)
        assert reply.status == 200, reply.data
        result = reply.json()
        assert [result[k] for k in ("imported", "reused", "skipped", "failed")] == [2, 1, 6, 1]
        assert not result["stopped"] and result["reasons"]["已跳过内嵌 ZIP"] == 1
        first, again, bill = result["receipts"]
        assert again["reused"] and again["receipt"]["sha256"] == first["receipt"]["sha256"]
        assert bill["name"] == "bill.ofd" and bill["receipt"]["sha256"] == sha256(original).hexdigest()
        if mode == "auto":
            assert bill["receipt"]["job_status"] == "queued" and bill["receipt"]["group_mode"] == "auto"
        else:
            assert bill["receipt"]["format"] == "ofd" and bill["receipt"]["invoice"]
        assert len(api.request("GET", "/api/files").json()) == 2


def test_backup_and_rar_routing_precede_import(api, xml):
    for manifest, db in [(backup.MANIFEST, backup.DATABASE), ("manifest.json", "reimburse.db")]:
        reply = upload(api, packed([("first.xml", xml()), (manifest, b"{}"), (db, b"sample")]))
        assert reply.status == 422 and "数据与备份" in reply.json()["detail"]
    for reply in [upload(api, b"Rar!\x1a\x07", "sample.rar"), api.upload("sample.rar", b"sample"),
                  upload(api, b"Rar!\x1a\x07\0", "renamed.zip")]:
        assert reply.status in (415, 422) and "解压 RAR" in reply.json()["detail"]
    assert api.request("GET", "/api/files").json() == []


def test_encrypted_entry_is_skipped_before_open(api, xml, monkeypatch):
    directory = archive._directory
    def flagged(stream):
        z = directory(stream)
        z.getinfo("encrypted.xml").flag_bits |= 1
        return z
    monkeypatch.setattr(archive, "_directory", flagged)
    result = upload(api, packed([("encrypted.xml", xml()), ("ok.xml", xml())])).json()
    assert (result["imported"], result["skipped"], result["failed"]) == (1, 1, 0)
    assert result["reasons"] == {"加密条目": 1}


def test_declared_limits_and_partial_import(api, xml, monkeypatch):
    data = packed([("a.xml", xml()), ("next.xml", xml() + b" " * 32)])
    for constant, limit in [("MAX_MEMBERS", 1), ("MAX_DIRECTORY", 64), ("MAX_EXPANDED", len(xml()))]:
        with monkeypatch.context() as patch:
            patch.setattr(archive, constant, limit)
            report = upload(api, data).json()
            assert report["stopped"] and not report["receipts"] and report["imported"] == 0
    monkeypatch.setattr(archive, "MAX_MEMBER", len(xml()))
    result = upload(api, data).json()
    assert len(result["receipts"]) == result["imported"] == 1 and "32 MiB" in result["stopped"]
    assert len(api.request("GET", "/api/files").json()) == 1


def test_stream_counts_actual_output_and_bounds_upload(api, monkeypatch):
    batch = packed([("a.xml", b"<a/>"), ("b.xml", b"<b/>")])
    original_open = ZipFile.open
    def open_member(self, info, *args, **kwargs):
        if isinstance(info, ZipInfo) and info.filename == "b.xml":
            return BytesIO(b"<b>synthetic</b>")
        return original_open(self, info, *args, **kwargs)
    monkeypatch.setattr(ZipFile, "open", open_member)
    monkeypatch.setattr(archive, "CHUNK", 3)
    monkeypatch.setattr(archive, "MAX_EXPANDED", 10)
    report = upload(api, batch).json()
    assert report["imported"] == 1 and "实际展开" in report["stopped"]
    monkeypatch.setattr(archive, "MAX_ARCHIVE", len(batch) - 1)
    assert upload(api, batch).status == 413
    assert api.upload("single.xml", b"<a/>").status == 200
