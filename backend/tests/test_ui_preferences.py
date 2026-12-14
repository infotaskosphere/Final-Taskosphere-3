"""Per-user left-menu order: saved on the user, cleaned, and private to that user."""
import pytest

pytest.importorskip("mongomock_motor")
import mongomock_motor  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from backend import ui_preferences as up  # noqa: E402
from backend.dependencies import get_current_user  # noqa: E402


class _U:
    def __init__(self, uid):
        self.id = uid


def _client(monkeypatch, who):
    db = mongomock_motor.AsyncMongoMockClient()["uiprefs"]
    monkeypatch.setattr(up, "db", db)
    app = FastAPI()
    app.include_router(up.router)
    current = {"id": who}
    app.dependency_overrides[get_current_user] = lambda: _U(current["id"])
    return TestClient(app), db, current


def test_sidebar_order_round_trip_cleaning_and_isolation(monkeypatch):
    client, db, who = _client(monkeypatch, "u1")
    import asyncio
    asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
        db.users.insert_many([{"id": "u1"}, {"id": "u2"}]))
    assert client.get("/api/ui-preferences").json()["sidebar_order"] == {}
    saved = client.put("/api/ui-preferences", json={"sidebar_order": {
        "records": ["/clients", "/dsc", "/clients", "javascript:alert(1)", "/passwords"], "Bad Key!": ["/x"]}})
    assert saved.status_code == 200, saved.text
    assert saved.json()["sidebar_order"] == {"records": ["/clients", "/dsc", "/passwords"]}
    assert client.put("/api/ui-preferences", json={"sidebar_order": {"core": "nope"}}).status_code == 422
    # Tab-order updates keep the menu order; other users are unaffected; empty map = reset.
    client.put("/api/ui-preferences", json={"module_tab_order": ["core"]})
    assert client.get("/api/ui-preferences").json()["sidebar_order"]["records"][0] == "/clients"
    who["id"] = "u2"
    assert client.get("/api/ui-preferences").json()["sidebar_order"] == {}
    who["id"] = "u1"
    assert client.put("/api/ui-preferences", json={"sidebar_order": {}}).json()["sidebar_order"] == {}
