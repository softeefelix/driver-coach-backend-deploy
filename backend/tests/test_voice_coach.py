"""Voice coach phase 1: checklist storage, office read, and route-poll copy.

Disposable Postgres only. The office key is a fixture string, never a secret.
"""
import json
import logging
import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import psycopg2
import pgserver
import pytest
from fastapi.testclient import TestClient

from app import service, voice_coach
from app.payload import build_route_payload, build_session_payload
from app.refcore import ResolvedFlags
from app.refuel import Reminder

T0 = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).parents[1]
MIGRATION = (ROOT / "migrations" / "011_checklist_run.sql").read_text()
SECRET = "dc-office-fixture-key"
PRESENTED = "presented-office-key-nope"
SESSION = """
CREATE TABLE IF NOT EXISTS driver_coach_session (
    session_id uuid PRIMARY KEY,
    truck_no int,
    coached bool DEFAULT false,
    route_cluster_id int,
    driver_id text,
    plan_snapshot jsonb DEFAULT '[]',
    served_stop_orders jsonb DEFAULT '[]',
    skipped_stop_orders jsonb DEFAULT '[]',
    started_at timestamptz
)
"""


@pytest.fixture(scope="module")
def database():
    root = Path(__import__("tempfile").mkdtemp(prefix="voice-coach-", dir=os.environ.get("TMPDIR", "/tmp")))
    server = None
    try:
        server = pgserver.get_server(root / "data", cleanup_mode="delete")
        yield server.get_uri()
    finally:
        if server is not None:
            server.cleanup()
        __import__("shutil").rmtree(root, ignore_errors=True)


def _prepare(database, schema="driver_coach_test"):
    conn = psycopg2.connect(database)
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            cur.execute(f'CREATE SCHEMA "{schema}"')
            cur.execute(f'SET search_path TO "{schema}"')
            cur.execute(SESSION)
            for path in sorted((ROOT / "migrations").glob("*.sql")):
                cur.execute(path.read_text())
            cur.execute(MIGRATION)
    finally:
        conn.close()


def _patch(monkeypatch, database, schema):
    """Bind every connection to the disposable schema.

    Route handlers pass the import-time default schema name. The fixture schema
    is the one that was migrated, so the double ignores that argument.
    """
    bound = schema

    @contextmanager
    def connect(schema="driver_coach", autocommit=False, readonly=False):
        del schema
        conn = psycopg2.connect(database)
        try:
            if readonly:
                conn.set_session(readonly=True, autocommit=False)
            else:
                conn.autocommit = autocommit
            with conn.cursor() as cur:
                cur.execute(f'SET search_path TO "{bound}", public')
            yield conn
        finally:
            conn.close()

    monkeypatch.setattr(service, "connect", connect)


def _session(database, schema, sid, *, truck=7, driver="amina_cole", coached=False):
    conn = psycopg2.connect(database)
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(f'SET search_path TO "{schema}"')
            cur.execute(
                """
                INSERT INTO driver_coach_session
                    (session_id, truck_no, driver_id, coached, route_cluster_id, started_at, plan_snapshot)
                VALUES (%s, %s, %s, %s, 42, %s, '[]')
                """,
                (sid, truck, driver, coached, T0),
            )
    finally:
        conn.close()


def _count(database, schema):
    conn = psycopg2.connect(database)
    try:
        with conn.cursor() as cur:
            cur.execute(f'SET search_path TO "{schema}"')
            cur.execute("SELECT count(*) FROM checklist_run")
            return cur.fetchone()[0]
    finally:
        conn.close()


def _run(client_run_id, **overrides):
    body = {
        "client_run_id": client_run_id,
        "kind": "start_of_shift",
        "started_at": "2026-10-16T06:30:00Z",
        "completed_at": "2026-10-16T06:34:00Z",
        "status": "completed",
        "items": [
            {"id": "tires", "state": "done", "at": "2026-10-16T06:31:00Z", "via": "voice"},
            {"id": "lights", "state": "skipped", "at": "2026-10-16T06:32:00Z", "via": "tap"},
        ],
        "truck": 99,
        "driver": "someone_else",
    }
    body.update(overrides)
    return body


def _old_client_grade(poll):
    """The shipped route-poll.js fold: grade only when coach.nextStopGrade is 1 or 2."""
    grade = None
    coach = poll.get("coach") if isinstance(poll, dict) else None
    if isinstance(coach, dict):
        found = coach.get("nextStopGrade")
        if found == 1 or found == 2:
            grade = found
    return grade


def _spoken():
    lines = []
    for checklist in voice_coach.checklist_definitions():
        for item in checklist["items"]:
            lines.append(item["say"])
            lines.append(item["label"])
    return lines


def test_spoken_copy_passes_the_banner_law_and_stays_friendly():
    for line in _spoken():
        voice_coach.assert_banner_lawful(line)
        assert len(line) <= 90
        low = line.lower()
        for banned in ("you didn't", "you did not", "you failed", "wrong", "lazy"):
            assert banned not in low
    with pytest.raises(ValueError):
        voice_coach.assert_banner_lawful("Bring it up 10%")
    with pytest.raises(ValueError):
        voice_coach.assert_banner_lawful("That is $4")
    with pytest.raises(ValueError):
        voice_coach.assert_banner_lawful("The cab is at 80 dB")
    with pytest.raises(ValueError):
        voice_coach.assert_banner_lawful("12 min left")
    with pytest.raises(ValueError):
        voice_coach.assert_banner_lawful("Count 3, 2, 1 and go")


def test_default_definitions_are_two_config_placeholders():
    from app.config import load_thresholds

    defs = voice_coach.checklist_definitions()
    assert [row["kind"] for row in defs] == ["start_of_shift", "end_of_shift"]
    assert defs == voice_coach.placeholder_checklists()
    assert defs == load_thresholds()["voice_coach"]["checklists"]
    for row in defs:
        assert len(row["items"]) >= 1
        for item in row["items"]:
            assert "placeholder" in item["id"]
            assert "placeholder" in item["say"].lower()
            voice_coach.assert_banner_lawful(item["say"])
            voice_coach.assert_banner_lawful(item["label"])
    assert set(voice_coach.KINDS) == {"start_of_shift", "end_of_shift"}
    for removed in ("fuel_stop", "break", "no_sale_reconnect"):
        assert removed not in voice_coach.KINDS
    assert voice_coach.QUIET == {
        "startupSilenceSec": 120,
        "p2PerFiveMin": 1,
        "perHour": 6,
        "perShift": 25,
        "afterNavCueSec": 60,
        "maneuverGuardM": 400,
        "ttlSec": 90,
        "dedupeMin": 30,
        "quietMuteMin": 60,
    }


def test_config_replaces_placeholder_items_and_drops_removed_kinds(monkeypatch):
    monkeypatch.delenv(voice_coach.ENV_TRUCKS, raising=False)
    custom = {
        "voice_coach": {
            "trucks": [7],
            "checklists": [
                {
                    "kind": "end_of_shift",
                    "items": [{"id": "close", "say": "Close up the truck.", "label": "Close"}],
                },
                {
                    "kind": "start_of_shift",
                    "items": [
                        {"id": "walk", "say": "Walk the truck.", "label": "Walk"},
                        {"id": "lights", "say": "Check the lights.", "label": "Lights", "auto": True},
                    ],
                },
            ],
        }
    }
    monkeypatch.setattr(voice_coach, "load_thresholds", lambda: custom)
    shipped = voice_coach.poll_coach(7)
    assert [row["kind"] for row in shipped["checklists"]] == ["end_of_shift", "start_of_shift"]
    assert shipped["checklists"][1]["items"][1] == {
        "id": "lights", "say": "Check the lights.", "label": "Lights", "auto": True,
    }
    assert shipped["enabled"] is True
    stop = {"address": "100, Panama Street, Oakland", "grade": 2}
    nominal = build_route_payload(
        next_stop=stop, route_cluster_id=42, phase="driving", coached=False, truck_no=7,
    )
    coached = build_route_payload(
        next_stop=stop, route_cluster_id=42, phase="driving", coached=True, truck_no=7,
    )
    assert nominal["coach"]["checklists"] == coached["coach"]["checklists"] == shipped["checklists"]
    assert "nextStopGrade" not in nominal["coach"]
    assert coached["coach"]["nextStopGrade"] == 2

    bad = {
        "voice_coach": {
            "checklists": [
                {"kind": "fuel_stop", "items": [{"id": "x", "say": "Fuel 10%", "label": "Fuel"}]},
                {"kind": "start_of_shift", "items": [{"id": "a", "say": "Morning.", "label": "Morning"}]},
                {"kind": "end_of_shift", "items": [{"id": "b", "say": "Shutdown.", "label": "Shutdown"}]},
            ]
        }
    }
    monkeypatch.setattr(voice_coach, "load_thresholds", lambda: bad)
    assert voice_coach.checklist_definitions() == voice_coach.placeholder_checklists()


def test_coached_and_nominal_polls_share_coach_copy_and_old_clients_keep_grade(monkeypatch):
    monkeypatch.delenv(voice_coach.ENV_TRUCKS, raising=False)
    stop = {"address": "100, Panama Street, Oakland", "grade": 1}
    common = dict(next_stop=stop, route_cluster_id=42, phase="driving", truck_no=7)
    coached = build_route_payload(coached=True, **common)
    nominal = build_route_payload(coached=False, **common)
    assert coached["coach"]["checklists"] == nominal["coach"]["checklists"]
    assert coached["coach"]["quiet"] == nominal["coach"]["quiet"]
    assert coached["coach"]["enabled"] is nominal["coach"]["enabled"] is False
    assert coached["coach"]["nextStopGrade"] == 1
    assert "nextStopGrade" not in nominal["coach"]
    assert _old_client_grade(coached) == 1
    assert _old_client_grade(nominal) is None
    assert "coached" not in coached and "grade" not in coached
    assert coached["phase"] == "driving"
    assert coached["route"]["nextStop"]["name"] == "Panama Street"
    reminder = Reminder(truck_number=7, service_date=T0.date())
    with_banner = build_route_payload(
        coached=True, refuel_reminder=reminder, nudge=None, break_state={"active": False}, **common,
    )
    assert with_banner["banner"] == {"kind": "refuel"}
    assert with_banner["nudge"] is None
    assert with_banner["coach"]["nextStopGrade"] == 1
    assert "checklists" in with_banner["coach"] and "quiet" in with_banner["coach"]

    monkeypatch.setenv(voice_coach.ENV_TRUCKS, "7, 12")
    on = build_route_payload(coached=False, truck_no=7, next_stop=None, route_cluster_id=42, phase="parked")
    off = build_route_payload(coached=True, truck_no=8, next_stop=stop, route_cluster_id=42, phase="parked")
    assert on["coach"]["enabled"] is True
    assert off["coach"]["enabled"] is False
    assert on["coach"]["checklists"] == off["coach"]["checklists"]
    assert off["coach"]["nextStopGrade"] == 1
    assert "nextStopGrade" not in on["coach"]


def test_signin_payload_shape_is_unchanged():
    nominal = build_session_payload("driver", "Amina", 7, ResolvedFlags(False, False), None, 42, phase="driving")
    assert "coach" not in nominal
    coached = build_session_payload(
        "driver", "Amina", 7, ResolvedFlags(True, False),
        {"address": "100, Panama Street, Oakland", "grade": 1}, 42,
    )
    assert "checklists" not in coached["coach"]
    assert "quiet" not in coached["coach"]
    assert "enabled" not in coached["coach"]
    assert coached["coach"]["nextStopGrade"] == 1
    assert "grade" in coached["coach"] and "stopDone" in coached["coach"]


def test_migration_refuses_public_and_applies_twice_on_driver_coach_test(database):
    conn = psycopg2.connect(database)
    try:
        with conn.cursor() as cur:
            cur.execute("SET search_path TO public")
            with pytest.raises(psycopg2.Error):
                cur.execute(MIGRATION)
        conn.rollback()
    finally:
        conn.close()

    schema = "driver_coach_test"
    _prepare(database, schema)
    conn = psycopg2.connect(database)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_schema = %s AND table_name = 'checklist_run'
                ORDER BY ordinal_position
                """,
                (schema,),
            )
            columns = [row[0] for row in cur.fetchall()]
            cur.execute(
                """
                SELECT indexdef FROM pg_indexes
                WHERE schemaname = %s AND tablename = 'checklist_run'
                """,
                (schema,),
            )
            indexes = " ".join(row[0] for row in cur.fetchall())
        conn.rollback()
    finally:
        conn.close()
    assert columns == [
        "id", "client_run_id", "session_id", "truck_no", "driver_id", "pacific_day",
        "kind", "started_at", "completed_at", "status", "items", "created_at",
    ]
    assert "UNIQUE" in indexes.upper() and "client_run_id" in indexes
    conn = psycopg2.connect(database)
    try:
        for kind in ("fuel_stop", "break", "no_sale_reconnect"):
            with conn.cursor() as cur:
                cur.execute(f'SET search_path TO "{schema}"')
                with pytest.raises(psycopg2.Error):
                    cur.execute(
                        """
                        INSERT INTO checklist_run (
                            id, client_run_id, session_id, truck_no, pacific_day,
                            kind, started_at, status, items
                        ) VALUES (%s, %s, %s, 7, '2026-10-15', %s, now(), 'completed', '[]')
                        """,
                        (str(uuid.uuid4()), "bad-" + kind, str(uuid.uuid4()), kind),
                    )
            conn.rollback()
    finally:
        conn.close()
    from app.migrate import migration_files
    names = [os.path.basename(path) for path in migration_files()]
    assert names[-1] == "011_checklist_run.sql"
    assert "010_square_oauth.sql" in names


def test_batch_is_idempotent_and_stamps_the_session(database, monkeypatch):
    schema = "driver_coach_test"
    _prepare(database, schema)
    _patch(monkeypatch, database, schema)
    sid = str(uuid.uuid4())
    _session(database, schema, sid, truck=7, driver="amina_cole")
    client = TestClient(service.app)
    first_id = "run-" + uuid.uuid4().hex
    second_id = "run-" + uuid.uuid4().hex
    batch = {
        "session_id": sid,
        "runs": [
            _run(first_id),
            _run(second_id, kind="end_of_shift", status="partial", items=[
                {"id": "tires", "state": "skipped", "at": "2026-10-16T06:33:00Z", "via": "voice"},
            ]),
            _run(first_id, status="abandoned"),
        ],
    }
    saved = client.post("/driver-coach/v1/checklist/run", json=batch)
    assert saved.status_code == 200
    body = saved.json()
    assert body["ok"] is True
    assert [row["created"] for row in body["results"]] == [True, True, False]
    assert body["results"][0]["id"] == body["results"][2]["id"]
    assert _count(database, schema) == 2

    again = client.post("/driver-coach/v1/checklist/run", json={
        "session_id": sid,
        "runs": [_run(first_id, status="abandoned", kind="end_of_shift")],
    })
    assert again.status_code == 200
    assert again.json()["results"] == [{
        "client_run_id": first_id,
        "id": body["results"][0]["id"],
        "created": False,
    }]
    assert _count(database, schema) == 2

    conn = psycopg2.connect(database)
    try:
        with conn.cursor() as cur:
            cur.execute(f'SET search_path TO "{schema}"')
            cur.execute(
                """
                SELECT truck_no, driver_id, status, kind, pacific_day::text
                FROM checklist_run WHERE client_run_id = %s
                """,
                (first_id,),
            )
            stored = cur.fetchone()
        conn.rollback()
    finally:
        conn.close()
    assert stored == (7, "amina_cole", "completed", "start_of_shift", "2026-10-15")

    missing = client.post("/driver-coach/v1/checklist/run", json={"session_id": str(uuid.uuid4()), "runs": []})
    assert missing.status_code == 404
    bad = client.post("/driver-coach/v1/checklist/run", json={"session_id": "not-a-session", "runs": [_run(first_id)]})
    assert bad.status_code == 404
    for kind in ("lunch", "fuel_stop", "break", "no_sale_reconnect"):
        rejected = client.post("/driver-coach/v1/checklist/run", json={
            "session_id": sid,
            "runs": [_run("run-" + uuid.uuid4().hex, kind=kind)],
        })
        assert rejected.status_code == 400
    assert _count(database, schema) == 2
    bare = client.post("/driver-coach/v1/checklist/run", json={})
    assert bare.status_code == 422


def test_office_read_groups_trucks_and_never_echoes_the_key(database, monkeypatch, caplog):
    schema = "driver_coach_test"
    _prepare(database, schema)
    _patch(monkeypatch, database, schema)
    monkeypatch.delenv("DC_OFFICE_KEY", raising=False)
    sid = str(uuid.uuid4())
    other = str(uuid.uuid4())
    _session(database, schema, sid, truck=7, driver="amina_cole")
    _session(database, schema, other, truck=8, driver="bee")
    client = TestClient(service.app)
    open_read = client.get("/driver-coach/v1/checklists", params={"day": "2026-10-15"})
    assert open_read.status_code == 200
    assert open_read.json()["trucks"] == []

    first = "run-" + uuid.uuid4().hex
    second = "run-" + uuid.uuid4().hex
    third = "run-" + uuid.uuid4().hex
    assert client.post("/driver-coach/v1/checklist/run", json={
        "session_id": sid,
        "runs": [
            _run(first, status="completed", items=[
                {"id": "tires", "state": "skipped", "at": "2026-10-16T06:31:00Z", "via": "voice"},
                {"id": "lights", "state": "skipped", "at": "2026-10-16T06:32:00Z", "via": "tap"},
            ]),
            _run(second, status="partial", kind="end_of_shift", items=[
                {"id": "tires", "state": "skipped", "at": "2026-10-16T06:40:00Z", "via": "auto"},
            ]),
        ],
    }).status_code == 200
    assert client.post("/driver-coach/v1/checklist/run", json={
        "session_id": other,
        "runs": [_run(third, status="abandoned", started_at="2026-10-16T06:50:00Z", completed_at=None, items=[])],
    }).status_code == 200

    monkeypatch.setenv("DC_OFFICE_KEY", SECRET)
    with caplog.at_level(logging.DEBUG):
        denied = client.get("/driver-coach/v1/checklists", params={"day": "2026-10-15"})
        wrong = client.get(
            "/driver-coach/v1/checklists",
            params={"day": "2026-10-15"},
            headers={"X-DC-Office-Key": PRESENTED},
        )
        opened = client.get(
            "/driver-coach/v1/checklists",
            params={"day": "2026-10-15"},
            headers={"X-DC-Office-Key": SECRET},
        )
    assert denied.status_code == 401
    assert wrong.status_code == 401
    assert opened.status_code == 200
    blob = caplog.text + denied.text + wrong.text + opened.text
    assert SECRET not in blob
    assert PRESENTED not in wrong.text
    report = opened.json()
    assert report["day"] == "2026-10-15"
    assert report["timezone"] == "America/Los_Angeles"
    trucks = {row["truckNo"]: row for row in report["trucks"]}
    assert set(trucks) == {7, 8}
    assert trucks[7]["driverIds"] == ["amina_cole"]
    assert trucks[7]["runCount"] == 2
    assert trucks[7]["completedCount"] == 1
    assert trucks[7]["completionRate"] == 0.5
    assert trucks[7]["commonlySkipped"] == [
        {"id": "tires", "count": 2},
        {"id": "lights", "count": 1},
    ]
    assert trucks[8]["completionRate"] == 0.0
    assert trucks[8]["commonlySkipped"] == []
    assert trucks[8]["runs"][0]["driverId"] == "bee"
    encoded = json.dumps(report)
    assert "session_id" not in encoded and "sessionId" not in encoded

    other_day = client.get(
        "/driver-coach/v1/checklists",
        params={"day": "2026-10-16"},
        headers={"X-DC-Office-Key": SECRET},
    )
    assert other_day.status_code == 200 and other_day.json()["trucks"] == []
    bad_day = client.get(
        "/driver-coach/v1/checklists",
        params={"day": "10/15/2026"},
        headers={"X-DC-Office-Key": SECRET},
    )
    assert bad_day.status_code == 400


def test_live_poll_ships_the_same_copy_for_both_modes(database, monkeypatch):
    schema = "driver_coach_test"
    _prepare(database, schema)
    _patch(monkeypatch, database, schema)
    monkeypatch.setenv(voice_coach.ENV_TRUCKS, "7")
    monkeypatch.setattr(service.no_idle, "utcnow", lambda: T0)
    monkeypatch.setattr(service.routes, "resolve_live_route", lambda *a, **k: {
        "next_stop": {"address": "100, Panama Street, Oakland", "grade": 2, "stop_order": 1},
        "route_cluster_id": 42, "phase": "driving", "shift_phase": "plan",
        "route_count": "1 / 1", "up_next": [], "map": None, "turns": [], "parked_stop": None,
        "driven_stops": [], "match_plan": [], "position": None, "plan_source": "master",
    })
    monkeypatch.setattr(service.jobber, "name_from_driver_id", lambda *a, **k: "")
    monkeypatch.setattr(service.events_mod, "get_today_events_with_status", lambda *a, **k: ([], {"status": "ok"}))
    monkeypatch.setattr(service.events_mod, "scheduled_visits_for_driver", lambda *a, **k: [])
    monkeypatch.setattr(service.scorecard, "live_ticker", lambda *a, **k: None)
    monkeypatch.setattr(
        service.scorecard, "last_truck_sale",
        lambda **k: {"known": False, "last_sale_at": None, "reason": "no_token"},
    )
    monkeypatch.setattr(service, "refuel_reminder_for_route_poll", lambda *a, **k: None)
    coached_id = str(uuid.uuid4())
    nominal_id = str(uuid.uuid4())
    _session(database, schema, coached_id, coached=True)
    _session(database, schema, nominal_id, coached=False)
    coached = service.do_route(coached_id, schema)
    nominal = service.do_route(nominal_id, schema)
    assert coached["coach"]["checklists"] == nominal["coach"]["checklists"]
    assert coached["coach"]["quiet"] == nominal["coach"]["quiet"]
    assert coached["coach"]["enabled"] is nominal["coach"]["enabled"] is True
    assert coached["coach"]["nextStopGrade"] == 2
    assert _old_client_grade(coached) == 2
    assert _old_client_grade(nominal) is None
    assert coached["phase"] == "driving"
    assert coached["route"]["routeClusterId"] == 42
    assert "session_id" in coached and "session_id" in nominal
