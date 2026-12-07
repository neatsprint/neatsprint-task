from uuid import uuid4

from neatsprint_task.api.router import TRANSITIONS, if_match_version, item_etag, order_assigned
from neatsprint_task.db.models import BacklogItem


def test_etag_and_if_match_parsing() -> None:
    item = BacklogItem(version=7)

    assert item_etag(item) == '"7"'
    assert if_match_version('"7"') == 7
    assert if_match_version('W/"7"') == 7
    assert if_match_version("7") == 7
    assert if_match_version('"6"') == 6
    assert if_match_version("garbage") is None
    assert if_match_version(None) is None


def test_transition_graph_is_sane() -> None:
    assert "IN_PROGRESS" in TRANSITIONS["TODO"]
    assert "DONE" in TRANSITIONS["IN_PROGRESS"]
    assert "DONE" in TRANSITIONS["IN_REVIEW"]
    assert "TODO" in TRANSITIONS["BLOCKED"]
    assert "TODO" not in TRANSITIONS["DONE"]


def test_assigned_items_keep_only_the_caller_active_work_first() -> None:
    me, other = uuid4(), uuid4()

    def item(status: str, assignee: object) -> BacklogItem:
        return BacklogItem(
            id=uuid4(),
            tenant_id=uuid4(),
            project_id=uuid4(),
            key="AUTH-1",
            sequence=1,
            title="Item",
            status=status,
            assignee_id=assignee,
        )

    rows = [
        item("DONE", me),
        item("TODO", me),
        item("IN_PROGRESS", me),
        item("IN_PROGRESS", other),
        item("UNKNOWN", me),
    ]

    ordered = order_assigned(rows, me)

    assert [row.status for row in ordered] == ["IN_PROGRESS", "TODO", "DONE", "UNKNOWN"]
    assert all(row.assignee_id == me for row in ordered)


def test_healthz() -> None:
    from fastapi.testclient import TestClient

    from neatsprint_task.main import app

    response = TestClient(app).get("/healthz")
    assert response.status_code == 200
    assert response.json()["service"] == "task"
