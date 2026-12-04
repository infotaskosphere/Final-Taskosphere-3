"""Users page → Export: an Excel of the users the caller may see, without any secret on the user record.

Runs without a server: pytest backend/tests/test_user_export.py"""
import asyncio
import io
import os

import pytest

mongomock_motor = pytest.importorskip("mongomock_motor")
os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("JWT_SECRET", "test")

from fastapi import HTTPException  # noqa: E402
from openpyxl import load_workbook  # noqa: E402

import backend.dependencies as deps  # noqa: E402
import backend.server as S  # noqa: E402
from backend.models import User  # noqa: E402
from backend.user_export import build_users_workbook  # noqa: E402

SECRETS = ("$2b$12$hashhashhash", "TOTPSECRETBASE32", "reset-token-123", "face-vector-0.123", "api-key-xyz")
NOW = "2025-03-20T10:00:00+00:00"
USERS = [
    {"id": "u-admin", "email": "admin@firm.test", "full_name": "Firm Admin", "role": "admin", "status": "active", "is_active": True,
     "permissions": {}, "created_at": NOW, "password": SECRETS[0]},
    {"id": "u-riya", "email": "riya@firm.test", "full_name": "=HYPERLINK(\"http://x\",\"Riya\")", "role": "staff",
     "departments": ["GST", "ROC"], "phone": "9876543210", "joining_date": "2025-04-01", "birthday": "14-08-1995",
     "status": "active", "is_active": True, "monthly_salary": 42000, "created_at": NOW,
     "permissions": {"can_view_tasks": True, "can_view_user_page": True, "can_manage_users": False},
     "password": SECRETS[0], "totp_secret": SECRETS[1], "reset_token": SECRETS[2], "face_descriptor": SECRETS[3], "api_key": SECRETS[4]},
    {"id": "u-old", "email": "old@firm.test", "full_name": "Former Staff", "role": "staff", "status": "active", "is_active": False,
     "permissions": {"can_view_tasks": True}, "created_at": NOW},
    {"id": "u-noperm", "email": "noperm@firm.test", "full_name": "No Directory", "role": "staff", "status": "active", "is_active": True,
     "permissions": {"can_view_user_page": False}, "created_at": NOW},
]


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture
def mem_db(monkeypatch):
    raw = mongomock_motor.AsyncMongoMockClient()["user_export"]
    _run(raw.users.insert_many([dict(u) for u in USERS]))
    monkeypatch.setattr(S, "db", raw)
    monkeypatch.setattr(deps, "db", raw)
    return raw


def _user(uid):
    doc = next(u for u in USERS if u["id"] == uid)
    return User(**{k: v for k, v in doc.items() if k in User.model_fields and k != "password"})


def _book(resp):
    assert resp.media_type.startswith("application/vnd.openxmlformats")
    assert "attachment" in resp.headers["content-disposition"]
    return load_workbook(io.BytesIO(resp.body))


def _cells(wb):
    return [c.value for ws in wb.worksheets for row in ws.iter_rows() for c in row if c.value is not None]


def test_route_is_registered():
    routes = {(getattr(r, "path", ""), m) for r in S.api_router.routes for m in getattr(r, "methods", set()) or ()}
    assert ("/api/users/export", "POST") in routes and ("/api/users", "GET") in routes


def test_admin_export_has_every_user_and_no_secrets(mem_db):
    wb = _book(_run(S.export_users(None, _user("u-admin"))))
    assert wb.sheetnames == ["Users", "Permissions"]
    ws = wb["Users"]
    head = [c.value for c in ws[4]]
    for col in ("Name", "Email", "Phone", "Role", "Departments", "Status", "Active", "Joining date", "Created on", "Monthly salary"):
        assert col in head
    rows = [dict(zip(head, [c.value for c in r])) for r in ws.iter_rows(min_row=5)]
    assert {r["Email"] for r in rows} == {u["email"] for u in USERS}
    riya = next(r for r in rows if r["Email"] == "riya@firm.test")
    assert riya["Departments"] == "GST, ROC" and riya["Monthly salary"] == 42000 and riya["Active"] == "Yes"
    assert riya["Joining date"].year == 2025 and riya["Birthday"].month == 8
    assert next(r for r in rows if r["Email"] == "old@firm.test")["Active"] == "No"
    cell = next(c for c in ws["A"] if c.value and str(c.value).startswith("=HYPERLINK"))
    assert cell.data_type == "s"                                   # stays text, not a live formula
    text = " ".join(str(v) for v in _cells(wb))
    assert not any(s in text for s in SECRETS)
    perms = wb["Permissions"]
    phead = [c.value for c in perms[3]]
    row = next(r for r in perms.iter_rows(min_row=4, values_only=True) if r[1] == "riya@firm.test")
    assert row[phead.index("View tasks")] == "✓" and row[phead.index("Manage users")] in (None, "")
    assert _run(mem_db.audit_logs.count_documents({"action": "EXPORT_USERS"})) == 1


def test_export_of_the_current_view_only(mem_db):
    wb = _book(_run(S.export_users({"ids": ["u-riya", "not-a-user"]}, _user("u-admin"))))
    assert [r[1] for r in wb["Users"].iter_rows(min_row=5, values_only=True)] == ["riya@firm.test"]


def test_staff_rules(mem_db):
    with pytest.raises(HTTPException) as e:
        _run(S.export_users(None, _user("u-noperm")))
    assert e.value.status_code == 403
    # directory permission: active users only (same as the Users page), no salary column, no permission matrix
    wb = _book(_run(S.export_users(None, _user("u-riya"))))
    assert wb.sheetnames == ["Users"]
    head = [c.value for c in wb["Users"][4]]
    assert "Monthly salary" not in head
    emails = {r[1] for r in wb["Users"].iter_rows(min_row=5, values_only=True)}
    assert "old@firm.test" not in emails and "riya@firm.test" in emails
    assert "42000" not in " ".join(str(v) for v in _cells(wb))


def test_workbook_dates_and_empty_list():
    wb = load_workbook(io.BytesIO(build_users_workbook([], [], is_admin=True)))
    assert wb["Users"].cell(row=4, column=1).value == "Name"
