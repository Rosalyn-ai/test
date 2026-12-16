"""Sprint 5 通知与消息权限回归。"""

from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select

from app.models.platform import DefectCandidate, Notification
from app.models.project import Project
from app.models.testing import TestRun as Run
from app.models.user import User
from app.modules.platform import service
from app.modules.testing.service import _write_report
from tests.test_management import _project, _user

INBOX = "/api/v1/notifications"


def _run(db, project, status="succeeded"):
    now = datetime.now(timezone.utc)
    run = Run(project_id=project.id, created_by=project.owner_id, snapshot={}, status=status,
              started_at=now - timedelta(seconds=5), finished_at=now, passed_count=2,
              assertion_failed_count=1, total_count=3, executed_count=3)
    db.add(run)
    db.flush()
    _write_report(db, run)
    db.commit()
    return run


def test_completion_group_and_error(client, db_session, monkeypatch):
    project = db_session.get(Project, UUID(_project(client)))
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(service, "utcnow", lambda: now)
    _run(db_session, project)
    now += timedelta(seconds=29)
    latest = _run(db_session, project)
    _run(db_session, project, "aborted")
    notes = client.get(INBOX).json()["data"]
    assert notes["unreadCount"] == 2
    groups = {note["kind"]: note for note in notes["items"]}
    assert groups["error"]["title"] == "执行异常"
    done = groups["completed"]
    assert done["eventCount"] == 2 and done["targetId"] == str(latest.id)
    assert "通过 2，失败 1" in done["body"] and "5.0 秒" in done["body"]
    now += timedelta(seconds=1)
    _run(db_session, project)
    assert client.get(INBOX).json()["data"]["unreadCount"] == 3
    assert client.post(f"{INBOX}/{done['id']}/read").json()["data"]["projectId"] == str(project.id)


def test_quiet_hours_and_immediate_high_risk(client, db_session, monkeypatch):
    project = db_session.get(Project, UUID(_project(client)))
    now = datetime(2026, 12, 15, 15, tzinfo=timezone.utc)  # 北京时间 23:00
    monkeypatch.setattr(service, "utcnow", lambda: now)
    url = INBOX + "/quiet-hours"
    assert client.put(url, json={"start": "24:00", "end": "08:00"}).status_code == 422
    assert client.put(url, json={"start": "22:00", "end": "08:00"}).status_code == 200
    _run(db_session, project)
    now += timedelta(hours=2)
    _run(db_session, project)
    assert client.get(INBOX).json()["data"]["items"] == []
    hidden = db_session.scalar(select(Notification.id))
    assert client.post(f"{INBOX}/{hidden}/read").status_code == 404
    defect = DefectCandidate(project_id=project.id, title="候选示例", detail={})
    db_session.add(defect)
    db_session.commit()
    for _ in range(2):
        assert client.post(f"/api/v1/defects/{defect.id}/high-risk").status_code == 200
    notes = client.get(INBOX).json()["data"]
    assert notes["unreadCount"] == 1 and notes["items"][0]["kind"] == "high"
    assert notes["items"][0]["targetId"] == str(defect.id)
    assert client.post(INBOX + "/read-all").json()["data"]["count"] == 1
    now += timedelta(hours=7)
    notes = client.get(INBOX).json()["data"]
    assert notes["unreadCount"] == 1 and notes["items"][0]["eventCount"] == 2
    assert client.put(url).json()["data"]["quietHours"] is None


def test_open_rechecks_project_ownership(client, db_session):
    project = db_session.get(Project, UUID(_project(client)))
    _run(db_session, project)
    note = client.get(INBOX).json()["data"]["items"][0]
    url = f"{INBOX}/{note['id']}/read"
    assert client.post(url).status_code == 200
    _user(db_session, "another_owner")
    project.owner_id = db_session.scalar(select(User.id).where(User.username == "another_owner"))
    db_session.commit()
    assert client.post(url).status_code == 404
    assert client.get(INBOX).json()["data"]["items"] == []
