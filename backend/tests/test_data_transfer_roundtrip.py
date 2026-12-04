"""Data moves between Final-Taskosphere-3 and tasko-commecial without change.

* every module's full Excel export re-imports here with every field intact
  (backend/module_data_excel.py, identical in both apps);
* the commercial app's module exports (fixtures/commercial_module_exports)
  import here;
* backups carry vault / mailbox secrets in portable form and restore them
  readable (backend/portable_secrets.py).

Runs without a server: pytest backend/tests/test_data_transfer_roundtrip.py
"""
import asyncio
import importlib.util
import io
import json
import os

import pytest

mongomock_motor = pytest.importorskip("mongomock_motor")
os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("JWT_SECRET", "test")

from starlette.datastructures import UploadFile  # noqa: E402

import backend.module_data_excel as mx  # noqa: E402
from backend.models import User  # noqa: E402

HERE = os.path.dirname(__file__)
_spec = importlib.util.spec_from_file_location("transfer_seed", os.path.join(HERE, "fixtures", "transfer_seed.py"))
seed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed)
COMMERCIAL = os.path.join(HERE, "fixtures", "commercial_module_exports")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _admin():
    return User(**{k: v for k, v in seed.docs()["users"][0].items() if k in User.model_fields})


async def _fresh(name, with_data=True):
    raw = mongomock_motor.AsyncMongoMockClient()[name]
    await raw.companies.insert_many([dict(c) for c in seed.docs()["companies"]])
    await raw.users.insert_many([dict(u) for u in seed.docs()["users"]])
    if with_data:
        for col, rows in seed.docs().items():
            if col not in ("companies", "users"):
                await raw[col].insert_many([dict(r) for r in rows])
    return raw


async def _export(raw, key):
    mx.db = raw
    resp = await mx.export_module(key, None, _admin())
    return b"".join([chunk async for chunk in resp.body_iterator])


async def _import(raw, body):
    mx.db = raw
    return await mx.import_module(UploadFile(io.BytesIO(body), filename="x.xlsx"), "{}", "", _admin())


@pytest.mark.parametrize("key", list(mx.MODULES))
def test_module_export_reimports_unchanged(key):
    async def go():
        src = await _fresh("src_" + key)
        body = await _export(src, key)
        dst = await _fresh("dst_" + key, with_data=False)
        res = await _import(dst, body)
        assert res["errors"] == []
        coll = mx.MODULES[key]["collection"]
        for doc in seed.docs()[coll]:
            a = await src[coll].find_one({"id": doc["id"]}, {"_id": 0})
            b = await dst[coll].find_one({"id": doc["id"]}, {"_id": 0})
            assert b is not None, f"{key}/{doc['id']} missing"
            b.pop("imported_at", None)
            for k in ("created_at", "created_by"):  # only filled when the source had none
                if k not in a:
                    b.pop(k, None)
            assert b == a
        again = await _import(dst, body)
        assert again["imported"] == 0
    _run(go())


@pytest.mark.parametrize("key", list(mx.MODULES))
def test_commercial_module_export_imports(key):
    expected = json.load(open(os.path.join(COMMERCIAL, "expected_ids.json")))
    async def go():
        dst = await _fresh("from_com_" + key, with_data=False)
        res = await _import(dst, open(os.path.join(COMMERCIAL, f"com_{key}.xlsx"), "rb").read())
        assert res["errors"] == []
        coll = mx.MODULES[key]["collection"]
        for doc in expected[coll]:
            assert await dst[coll].find_one({"id": doc["id"]}) is not None
    _run(go())


def test_backup_secrets_are_portable():
    from backend import backup_restore as br
    from backend import email_integration as em
    from backend import passwords as pw
    from backend import portable_secrets

    async def go():
        src = await _fresh("bk_src")
        await src.passwords.update_one({"id": "pw-1"}, {"$set": {"password_encrypted": pw._encrypt("GstPortal@2026!")}})
        await src.email_connections.update_one({"id": "ec-1"}, {"$set": {"app_password_enc": em._encrypt("abcd efgh")}})
        br.db = src
        out, manifest = await br._build_archive(_admin(), "Backup#Pass1", None, None)
        assert manifest[portable_secrets.MANIFEST_FLAG] is True
        dst = mongomock_motor.AsyncMongoMockClient()["bk_dst"]
        await dst.users.insert_one(await src.users.find_one({"id": seed.ADMIN}))
        br.db = dst
        m, cols = await br._read_archive(br._decrypt(out, "Backup#Pass1"))
        res = await br._restore(m, cols, _admin())
        assert res["secrets_reencrypted"] == 2 and res["secrets_unreadable"] == 0
        assert pw._decrypt((await dst.passwords.find_one({"id": "pw-1"}))["password_encrypted"]) == "GstPortal@2026!"
        assert em._decrypt((await dst.email_connections.find_one({"id": "ec-1"}))["app_password_enc"]) == "abcd efgh"
        assert (await dst.invoices.find_one({"id": "inv-2"}))["company_id"] == seed.CO_B
    _run(go())


def test_administrator_role_enum_may_restore():
    from backend.backup_restore import _is_admin
    assert _is_admin(_admin()) is True  # role is UserRole.admin (an enum)
    assert _is_admin(User(**{**{k: v for k, v in seed.docs()["users"][1].items() if k in User.model_fields}})) is False


def test_new_backup_job_is_claimed_immediately():
    """A freshly created job must be claimable at once (it used to wait 120 s)."""
    from backend import backup_restore as br

    async def go():
        raw = mongomock_motor.AsyncMongoMockClient()["jobs"]
        br.db = raw
        # exactly what POST /app-backup/create does
        br._set_backup_progress("job-1", owner_user_id=seed.ADMIN, phase="queued", percent=2.0)
        await br._persist_backup_job("job-1", _admin(), "Backup#Pass1", None)
        await asyncio.sleep(0.05)  # let the async progress write land
        job = await br._claim_backup_job(raw)
        assert job is not None and job["_id"] == "job-1"
    _run(go())


def test_purchase_register_export_formats():
    """Same Export / Tally as the commercial app: xlsx register, csv, Tally XML (balanced), masters."""
    from openpyxl import load_workbook
    import backend.invoicing as inv
    from backend import purchase_exports as px

    async def go():
        raw = mongomock_motor.AsyncMongoMockClient()["purch"]
        inv.db = raw
        await raw.companies.insert_many([dict(c) for c in seed.docs()["companies"]])
        await raw.purchase_invoices.insert_many([
            {"id": "pi-1", "company_id": seed.CO_A, "supplier_name": "Office Supplies Co", "supplier_gstin": "24AAFCO3333M1Z2",
             "invoice_no": "OS/889", "invoice_date": "2026-10-03", "taxable_amount": 1000.0, "total_gst": 180.0,
             "cgst_amount": 90.0, "sgst_amount": 90.0, "igst_amount": 0.0, "grand_total": 1180.0, "status": "unpaid"},
            {"id": "pi-2", "company_id": seed.CO_A, "supplier_name": "Cloud Host Ltd", "supplier_gstin": "27AACCC1111A1Z5",
             "invoice_no": "CH-77", "invoice_date": "2026-10-09", "taxable_amount": 5000.0, "total_gst": 900.0,
             "cgst_amount": 0.0, "sgst_amount": 0.0, "igst_amount": 900.0, "grand_total": 5900.0, "status": "paid"},
        ])

        async def body_of(resp):
            return b"".join([c async for c in resp.body_iterator])

        admin = _admin()
        xlsx = await body_of(await inv.export_purchase_invoices(inv.PurchaseExportRequest(format="xlsx"), admin))
        wb = load_workbook(io.BytesIO(xlsx))
        assert len(wb.sheetnames) >= 2
        csv = (await body_of(await inv.export_purchase_invoices(inv.PurchaseExportRequest(format="csv", filters={"search": "cloud"}), admin))).decode()
        assert "CH-77" in csv and "OS/889" not in csv
        check = await inv.export_purchase_invoices(inv.PurchaseExportRequest(format="tally_xml", dry_run=True), admin)
        assert check["count"] == 2 and check["voucher_count"] == 2
        xml = (await body_of(await inv.export_purchase_invoices(
            inv.PurchaseExportRequest(format="tally_xml", mark_exported=True), admin))).decode()
        assert px.check_tally_xml_balanced(xml) == [] and "OS/889" in xml
        assert (await raw.purchase_invoices.find_one({"id": "pi-1"})).get("tally_exported_at")
        masters = (await body_of(await inv.export_purchase_invoices(inv.PurchaseExportRequest(format="tally_masters"), admin))).decode()
        assert "Office Supplies Co" in masters
    _run(go())
