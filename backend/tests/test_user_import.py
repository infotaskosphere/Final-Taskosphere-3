"""Users page → Import: template, preview (nothing saved), import through register / update_user / approve_user,
permissions sheet, round trip with the export, and the importer's own account protected.

Runs without a server: pytest backend/tests/test_user_import.py"""
import asyncio
import base64
import io
import os

import pytest

mongomock_motor = pytest.importorskip("mongomock_motor")
os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("JWT_SECRET", "test")

from fastapi import HTTPException  # noqa: E402
from openpyxl import Workbook, load_workbook  # noqa: E402
from starlette.datastructures import UploadFile  # noqa: E402

import backend.dependencies as deps  # noqa: E402
import backend.server as S  # noqa: E402
from backend.models import User  # noqa: E402
from backend.user_export import _perm_label  # noqa: E402

NOW = "2025-03-20T10:00:00+00:00"
SEED = [
    {"id": "u-admin", "email": "admin@firm.test", "full_name": "Firm Admin", "role": "admin", "status": "active", "is_active": True,
     "permissions": {}, "created_at": NOW},
    {"id": "u-riya", "email": "riya@firm.test", "full_name": "Riya", "role": "staff", "status": "active", "is_active": True,
     "phone": "9000000000", "permissions": {"can_view_tasks": True, "can_view_user_page": False}, "created_at": NOW},
]
HEAD = ["Name", "Email", "Phone", "Role", "Departments", "Joining date", "Birthday", "Punch in", "Monthly salary", "Password", "Status"]
ROWS = [
    ["Asha Rao", "Asha.Rao@firm.test", 9876543210, "Staff", "GST, ROC", "01-04-2025", "14/08/1998", "10:00", 25000, "", ""],
    ["Vik Shah", "vik@firm.test", "", "Admin", "Audit", "2025-05-02", "", "", "", "Secret#2025", ""],
    ["Riya", "riya@firm.test", "9123456780", "", "", "", "", "", "", "", "Inactive"],
    ["Bad Mail", "not-an-email", "", "", "", "", "", "", "", "", ""],
    ["Twice", "vik@firm.test", "", "", "", "", "", "", "", "", ""],
    ["Late", "late@firm.test", "", "Boss", "", "31-02-2025", "", "25:00", "abc", "short", ""],
]


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def xlsx(rows, head=HEAD, perms=None):
    wb = Workbook()
    ws = wb.active
    ws.title = "Users"
    ws.append(head)
    for r in rows:
        ws.append(r)
    if perms:
        p = wb.create_sheet("Permissions")
        p.append(["Permissions by user"])
        p.append([])
        p.append(["Name", "Email", "Role"] + perms[0])
        for r in perms[1:]:
            p.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.fixture
def mem_db(monkeypatch):
    raw = mongomock_motor.AsyncMongoMockClient()["user_import"]
    _run(raw.users.insert_many([dict(u) for u in SEED]))
    monkeypatch.setattr(S, "db", raw)
    monkeypatch.setattr(deps, "db", raw)
    return raw


def _user(uid):
    doc = next(u for u in SEED if u["id"] == uid)
    return User(**{k: v for k, v in doc.items() if k in User.model_fields})


def imp(content, dry_run=True, activate=False, name="users.xlsx", who="u-admin"):
    return _run(S.import_users(file=UploadFile(io.BytesIO(content), filename=name), dry_run=dry_run, activate=activate,
                               current_user=_user(who)))


def test_routes_and_template(mem_db):
    routes = {(getattr(r, "path", ""), m) for r in S.api_router.routes for m in getattr(r, "methods", set()) or ()}
    assert ("/api/users/import", "POST") in routes and ("/api/users/import-template", "GET") in routes
    resp = _run(S.users_import_template(_user("u-admin")))
    wb = load_workbook(io.BytesIO(resp.body))
    assert wb.sheetnames == ["Users", "How to fill", "Permissions"]
    head = [c.value for c in wb["Users"][1]]
    assert head[:4] == ["Name", "Email", "Phone", "Role"] and "Password" in head and "Designation" not in head
    with pytest.raises(HTTPException) as e:
        _run(S.users_import_template(_user("u-riya")))
    assert e.value.status_code == 403
    with pytest.raises(HTTPException):
        imp(xlsx(ROWS), who="u-riya")


def test_preview_saves_nothing(mem_db):
    before = _run(mem_db.users.count_documents({}))
    out = imp(xlsx(ROWS))
    rows = {r["row"]: r for r in out["rows"]}
    assert rows[2]["action"] == "create" and rows[3]["action"] == "create"
    assert rows[4]["action"] == "update" and rows[4]["changes"] == ["Phone", "Status → Inactive"]
    assert rows[5]["action"] == "error" and rows[5]["errors"][0].startswith("Email")
    assert rows[6]["action"] == "error" and "row 3" in rows[6]["errors"][0]
    errs = " | ".join(rows[7]["errors"])
    for part in ("Role", "Joining date", "Punch in", "Monthly salary", "Password"):
        assert part in errs
    assert out["summary"] == {"create": 2, "update": 1, "unchanged": 0, "error": 3}
    assert _run(mem_db.users.count_documents({})) == before


def test_import_creates_updates_and_activates(mem_db):
    out = imp(xlsx(ROWS), dry_run=False, activate=True)
    assert out["summary"] == {"created": 2, "activated": 2, "updated": 1, "unchanged": 0, "failed": 3}
    asha = _run(mem_db.users.find_one({"email": "asha.rao@firm.test"}, {"_id": 0}))
    assert asha["status"] == "active" and asha["is_active"] is True and asha["role"] == "staff"
    assert asha["departments"] == ["GST", "ROC"] and asha["phone"] == "9876543210" and asha["monthly_salary"] == 25000.0
    assert asha["joining_date"] == "2025-04-01" and asha["birthday"] == "1998-08-14" and asha["punch_in_time"] == "10:00"
    row = next(r for r in out["rows"] if r["email"] == "asha.rao@firm.test")
    assert S.pwd_context.verify(row["temporary_password"], asha["password"])
    vik = _run(mem_db.users.find_one({"email": "vik@firm.test"}, {"_id": 0}))
    assert vik["role"] == "admin" and S.pwd_context.verify("Secret#2025", vik["password"])
    riya = _run(mem_db.users.find_one({"id": "u-riya"}, {"_id": 0}))
    assert riya["phone"] == "9123456780" and riya["is_active"] is False and riya["status"] == "inactive"
    wb = load_workbook(io.BytesIO(base64.b64decode(out["result_file"])))
    assert "Temporary password" in [c.value for c in wb["Import results"][1]]
    assert _run(mem_db.audit_logs.count_documents({"action": "IMPORT_USERS"})) == 1
    # without "approve & activate", new users wait for approval like Add Member
    imp(xlsx([["New One", "new1@firm.test"]], head=["Name", "Email"]), dry_run=False)
    assert _run(mem_db.users.find_one({"email": "new1@firm.test"}))["status"] == "pending_approval"


def test_round_trip_own_account_and_permissions(mem_db):
    exported = _run(S.export_users(None, _user("u-admin"))).body
    out = imp(exported, name="Users_2026-12-05.xlsx")
    assert out["summary"] == {"create": 0, "update": 0, "unchanged": 2, "error": 0}
    out = imp(xlsx([["Firm Admin", "admin@firm.test", "", "Staff", "", "", "", "", "", "", "Inactive"]]), dry_run=False)
    me = _run(mem_db.users.find_one({"id": "u-admin"}))
    assert me["role"] == "admin" and me["is_active"] is True
    assert any("own" in w for w in out["rows"][0]["warnings"])
    label = _perm_label("can_view_user_page")
    content = xlsx([["Riya", "riya@firm.test"]], head=["Name", "Email"],
                   perms=[[label, _perm_label("can_view_tasks")], ["Riya", "riya@firm.test", "Staff", "✓", ""]])
    prev = imp(content)
    assert prev["rows"][0]["changes"] == ["Permissions"] and prev["rows"][0]["permission_changes"] == 2
    imp(content, dry_run=False)
    perms = _run(mem_db.users.find_one({"id": "u-riya"}))["permissions"]
    assert perms["can_view_user_page"] is True and perms["can_view_tasks"] is False


def test_bad_files(mem_db):
    with pytest.raises(HTTPException) as e:
        imp(b"name,phone\nx,1\n", name="u.csv")
    assert e.value.status_code == 400 and "Email" in e.value.detail
    with pytest.raises(HTTPException):
        imp(b"not excel", name="u.xlsx")
    out = imp("Name;Email;Role\nCsv User;csv@firm.test;Manager\n".encode(), name="u.csv")
    assert out["summary"]["create"] == 1
