"""The stop the server accepts is the stop the last route poll showed.

Done/Skip must not recompute the chooser. A Pacific clock, a school, and a
booked event can make that recompute a different pin than the poll.
"""
import datetime
import json
from contextlib import contextmanager
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from app import decision_store, routes, service
from app.driver_progress import OutcomeConflict, next_open_after

SID = "11111111-1111-1111-1111-111111111111"


def pin(order, kind="neighborhood", due="9:00 AM", address=None):
    return {
        "stop_order": order,
        "kind": kind,
        "arrive": due,
        "address": address or f"{order} Main Street, Fremont",
        "lat": 37.0 + order / 100,
        "lng": -122.0,
        "plan_source": "master",
    }


SCHOOL_PLAN = [
    pin(1, due="9:00 AM"),
    pin(2, kind="school", due="3:30 PM", address="Lincoln Elementary, Fremont"),
    pin(3, due="5:00 PM"),
]
CONCERT = {
    "id": "concert",
    "title": "Spring Concert",
    "address": "Lincoln Elementary",
    "startTime": "3:00 PM",
    "endTime": "4:00 PM",
    "lat": 37.2,
    "lng": -122.0,
}


class Store:
    def __init__(self, plan):
        self.plan = plan
        self.served = []
        self.skipped = []


class Cursor:
    def __init__(self, store: Store):
        self.store = store
        self._text = ""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        text = sql if isinstance(sql, str) else str(sql)
        self._text = text
        if "served_stop_orders='[]'" in text:
            self.store.served = []
            self.store.skipped = []
        elif text.lstrip().upper().startswith("UPDATE") and "served_stop_orders" in text:
            self.store.served = json.loads(params[0])
            self.store.skipped = json.loads(params[1])

    def fetchone(self):
        text = self._text
        if "SELECT truck_no, coached, route_cluster_id" in text:
            return (7, False, 42, "drv", self.store.plan, list(self.store.served), list(self.store.skipped))
        if text.lstrip().startswith("SELECT plan_snapshot, served_stop_orders"):
            return (self.store.plan, list(self.store.served), list(self.store.skipped))
        if text.lstrip().startswith("SELECT truck_no, driver_id FROM driver_coach_session"):
            return (7, "drv")
        return None

    def fetchall(self):
        return []


class Conn:
    def __init__(self, store: Store):
        self.cursor_obj = Cursor(store)

    def cursor(self):
        return self.cursor_obj

    def commit(self):
        return None

    def rollback(self):
        return None


@pytest.fixture
def cab(monkeypatch):
    store = Store(deepcopy(SCHOOL_PLAN))
    conn = Conn(store)
    state = {}
    events = {"rows": [dict(CONCERT)]}
    minutes = {"now": 8 * 60}

    @contextmanager
    def connect(schema="driver_coach", autocommit=False, readonly=False):
        yield conn

    def load(cur, session_id, schema):
        return deepcopy(state)

    def append(cur, session_id, schema, advice):
        state.clear()
        state.update(deepcopy(advice.get("state") or {}))
        return "audit"

    def bookings(name):
        rows = list(events["rows"])
        return rows, list(rows), {"status": "ok"}

    monkeypatch.setattr(service, "connect", connect)
    monkeypatch.setattr(decision_store, "load", load)
    monkeypatch.setattr(decision_store, "append", append)
    monkeypatch.setattr(service, "_todays_bookings", bookings)
    monkeypatch.setattr(service.jobber, "name_from_driver_id", lambda *a, **k: "")
    monkeypatch.setattr(service.scorecard, "live_ticker", lambda *a, **k: None)
    monkeypatch.setattr(service, "refuel_reminder_for_route_poll", lambda *a, **k: None)
    monkeypatch.setattr(service.breaks, "reconcile_on_poll", lambda *a, **k: (service.breaks.inactive_state(), False))
    monkeypatch.setattr(service.square_offline, "reconcile_on_poll", lambda *a, **k: (service.square_offline.inactive_state(), False))
    monkeypatch.setattr(service.no_idle, "reconcile_on_poll", lambda *a, **k: (None, False))
    monkeypatch.setattr(service.no_idle, "_lookup_sale", lambda *a, **k: {"known": False, "last_sale_at": None, "reason": "no_sale"})
    monkeypatch.setattr(routes, "truck_id_for", lambda *a, **k: None)
    monkeypatch.setattr(routes, "read_truck_position", lambda *a, **k: {"lat": 37.0, "lng": -122.0, "fix_age_s": 0})
    monkeypatch.setattr(routes, "_grade_stop", lambda *a, **k: None)
    monkeypatch.setattr(routes, "_attach_live_eta", lambda *a, **k: None)
    monkeypatch.setattr(routes, "build_map_nav", lambda *a, **k: None)
    monkeypatch.setattr("app.eta.live_eta", lambda *a, **k: {"eta_min": 5, "dist_mi": 1, "arrive_est": "2:05 PM"})
    real_clock = routes.pacific_minutes_now
    monkeypatch.setattr(routes, "pacific_minutes_now", lambda: minutes["now"])
    return {
        "store": store, "state": state, "events": events, "minutes": minutes,
        "clock": real_clock,
    }


def _reset(cab, plan=None):
    cab["store"].served = []
    cab["store"].skipped = []
    if plan is not None:
        cab["store"].plan = plan
    cab["state"].clear()


def _poll(cab, now):
    cab["minutes"]["now"] = now
    return service.do_route(SID)


def _shown(body):
    stop = body["route"].get("nextStop") or {}
    return stop.get("stopOrder")


@pytest.mark.parametrize(
    "label,now",
    [
        ("morning", 8 * 60),
        ("before_dismissal", 14 * 60),
        ("dismissal", 15 * 60 + 20),
        ("after_eight", 20 * 60 + 30),
    ],
)
def test_poll_does_not_lock_the_ipad_to_the_chooser(cab, label, now):
    """Morning, pre-dismissal, dismissal, and after 8 PM PT, with a school and an event.

    The chooser may name a different pin. A poll that does not bump
    progressRevision must not make Done of the iPad's own open stop 409.
    """
    _reset(cab, deepcopy(SCHOOL_PLAN))
    cab["events"]["rows"] = [dict(CONCERT)]
    body = _poll(cab, now)
    shown = _shown(body)
    assert isinstance(body["route"]["progressVersion"], int)
    assert body["route"]["progressRevision"] == 0
    assert body["route"]["driverTarget"] is None
    assert "advisedStopOrder" not in body["route"]
    # The pin the shipped build holds is not required to equal nextStop.
    held = 1 if shown != 1 else 3
    done = service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=held, outcome="done",
    ))
    assert done["stop_order"] == held
    assert cab["store"].served == [held]
    again = service.do_route(SID)
    assert again["route"]["progressRevision"] == done["progressRevision"]
    if held == SCHOOL_PLAN[-1]["stop_order"]:
        assert again["route"]["driverTarget"] is None
        assert again["route"]["nextStop"] is None
        assert again["route"]["advisedStopOrder"] == held
    else:
        assert again["route"]["driverTarget"]["stopOrder"] == done["currentStopOrder"]


@pytest.mark.parametrize(
    "instant",
    [
        datetime.datetime(2026, 6, 15, 3, 30, tzinfo=datetime.timezone.utc),   # 8:30 PM PDT
        datetime.datetime(2026, 12, 15, 4, 30, tzinfo=datetime.timezone.utc),  # 8:30 PM PST
    ],
)
def test_poll_clock_is_pacific_not_the_host(cab, monkeypatch, instant):
    """A UTC host reading its own wall clock would still be on the morning filler."""
    class HostClock(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return instant.replace(tzinfo=None)
            return instant.astimezone(tz)

    monkeypatch.setattr(routes.datetime, "datetime", HostClock)
    monkeypatch.setattr(routes, "pacific_minutes_now", cab["clock"])
    _reset(cab, deepcopy(SCHOOL_PLAN))
    body = service.do_route(SID)
    assert cab["clock"]() == 20 * 60 + 30
    assert body["route"]["nextStop"]["stopOrder"] == 2
    assert body["route"]["progressRevision"] == 0
    assert "advisedStopOrder" not in body["route"]
    # The host clock would still be on the morning filler. The iPad is too,
    # and that Done must not 409 just because the chooser moved on to the school.
    done = service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=1, outcome="done",
    ))
    assert done["stop_order"] == 1


def test_done_advances_forward_past_open_and_skipped_stops(cab):
    plan = [pin(order, due="9:00 AM") for order in range(1, 7)]
    _reset(cab, plan)
    cab["events"]["rows"] = []
    cab["minutes"]["now"] = 8 * 60
    first = service.do_route(SID)
    assert first["route"]["nextStop"]["stopOrder"] == 1
    jumped = service.do_set_target(service.SetTargetRequest(
        session_id=SID, stop_order=3, expected_revision=first["route"]["progressRevision"],
    ))
    assert jumped["route"]["nextStop"]["stopOrder"] == 3
    skipped = service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=3, outcome="skip",
        expected_revision=jumped["route"]["progressRevision"],
    ))
    assert skipped["currentStopOrder"] == 4
    after_skip = service.do_route(SID)
    assert after_skip["route"]["nextStop"]["stopOrder"] == 4
    assert after_skip["route"]["advisedStopOrder"] == 4
    assert 1 in after_skip["route"]["remainingStopOrders"]
    assert 2 in after_skip["route"]["remainingStopOrders"]
    assert 3 not in after_skip["route"]["remainingStopOrders"]
    done = service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=4, outcome="done",
        expected_revision=after_skip["route"]["progressRevision"],
    ))
    assert done["currentStopOrder"] == 5
    after_done = service.do_route(SID)
    assert after_done["route"]["nextStop"]["stopOrder"] == 5
    assert after_done["route"]["driverTarget"]["stopOrder"] == 5
    assert cab["store"].skipped == [3] and cab["store"].served == [4]
    assert 1 in after_done["route"]["remainingStopOrders"]
    back = service.do_set_target(service.SetTargetRequest(
        session_id=SID, stop_order=2, expected_revision=after_done["route"]["progressRevision"],
    ))
    assert back["route"]["nextStop"]["stopOrder"] == 2
    assert cab["store"].served == [4] and cab["store"].skipped == [3]
    started = service.do_start_over(service.StartOverRequest(
        session_id=SID, expected_revision=back["route"]["progressRevision"],
    ))
    assert started["route"]["nextStop"]["stopOrder"] == 1
    assert started["route"]["driverTarget"]["stopOrder"] == 1
    assert cab["store"].served == [] and cab["store"].skipped == []
    assert started["route"]["advisedStopOrder"] == 1


def test_repeat_done_and_skip_are_idempotent(cab):
    plan = [pin(order) for order in range(1, 4)]
    _reset(cab, plan)
    cab["events"]["rows"] = []
    cab["minutes"]["now"] = 8 * 60
    service.do_route(SID)
    first = service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=1, outcome="done", expected_revision=0,
    ))
    again = service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=1, outcome="done", expected_revision=0,
    ))
    assert again["progressRevision"] == first["progressRevision"]
    assert again["progressVersion"] == first["progressVersion"]
    assert again["currentStopOrder"] == 2
    assert cab["store"].served == [1]
    service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=2, outcome="skip",
        expected_revision=first["progressRevision"],
    ))
    repeat_skip = service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=2, outcome="skip", expected_revision=0,
    ))
    assert repeat_skip["stop_order"] == 2
    assert cab["store"].skipped == [2]
    assert cab["store"].served == [1]


def test_rejected_outcome_is_409_with_the_resync_body(cab):
    plan = [pin(order) for order in range(1, 4)]
    _reset(cab, plan)
    cab["events"]["rows"] = []
    cab["minutes"]["now"] = 8 * 60
    service.do_route(SID)
    jumped = service.do_set_target(service.SetTargetRequest(
        session_id=SID, stop_order=1, expected_revision=0,
    ))
    client = TestClient(service.app)
    refused = client.post("/driver-coach/v1/stop-outcome", json={
        "session_id": SID, "stop_order": 3, "outcome": "done",
        "expected_revision": jumped["route"]["progressRevision"],
    })
    assert refused.status_code == 409
    assert refused.json() == {
        "error": "outcome_not_current",
        "currentStopOrder": 1,
        "progressVersion": jumped["route"]["progressVersion"],
    }
    assert not isinstance(OutcomeConflict(1, 1), ValueError)
    assert cab["store"].served == [] and cab["store"].skipped == []
    bad = client.post("/driver-coach/v1/stop-outcome", json={
        "session_id": SID, "stop_order": 1, "outcome": "later",
    })
    assert bad.status_code == 400
    done = client.post("/driver-coach/v1/stop-outcome", json={
        "session_id": SID, "stop_order": 1, "outcome": "done",
        "expected_revision": jumped["route"]["progressRevision"],
    })
    assert done.status_code == 200
    repeat = client.post("/driver-coach/v1/stop-outcome", json={
        "session_id": SID, "stop_order": 1, "outcome": "done", "expected_revision": 0,
    })
    assert repeat.status_code == 200
    assert repeat.json()["progressRevision"] == done.json()["progressRevision"]
    assert cab["store"].served == [1]
    older = client.post("/driver-coach/v1/stop-outcome", json={
        "session_id": SID, "stop_order": 1, "outcome": "skip",
        "expected_revision": done.json()["progressRevision"],
    })
    # Skip of the pin just Done is a different outcome. After Done the cursor
    # has moved on, so this is not a repeat and not the current pin.
    assert older.status_code == 409
    assert older.json()["error"] == "outcome_not_current"


def test_explicit_target_is_accepted_when_it_differs_from_the_last_advice(cab):
    plan = [pin(order) for order in range(1, 6)]
    _reset(cab, plan)
    cab["state"].update({
        "driverProgress": {
            "revision": 4,
            "targetOrder": 5,
            "advisedStopOrder": 1,
            "progressVersion": 7,
        },
    })
    done = service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=5, outcome="done", expected_revision=4,
    ))
    assert done["stop_order"] == 5
    # The cab holds 5. The stale advised pin (1) must not become current.
    assert done["currentStopOrder"] == 5
    assert done["advisedStopOrder"] == 5
    assert cab["store"].served == [5]
    _reset(cab, plan)
    cab["state"].update({
        "driverProgress": {
            "revision": 4,
            "targetOrder": 5,
            "advisedStopOrder": 1,
            "progressVersion": 7,
        },
    })
    also = service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=1, outcome="skip", expected_revision=4,
    ))
    assert also["stop_order"] == 1
    assert also["currentStopOrder"] == 2
    with pytest.raises(OutcomeConflict) as rejected:
        service.do_stop_outcome(service.StopOutcomeRequest(
            session_id=SID, stop_order=4, outcome="done", expected_revision=also["progressRevision"],
        ))
    assert rejected.value.current_stop_order == 2
    assert rejected.value.progress_version == also["progressVersion"]


def test_next_open_after_skips_earlier_open_stops():
    plan = [pin(order) for order in range(1, 6)]
    assert next_open_after(plan, set(), {2}, 4) == 5
    assert next_open_after(plan, {4}, {2}, 4) == 5
    assert next_open_after(plan, set(), set(), 5) is None


def test_predeploy_row_accepts_the_pin_the_old_ipad_holds(cab):
    """A poll that does not bump progressRevision must not steal the cab's pin."""
    plan = [pin(order) for order in range(1, 6)]
    _reset(cab, plan)
    cab["events"]["rows"] = []
    cab["state"].update({"driverProgress": {"revision": 4, "targetOrder": None}})
    body = _poll(cab, 8 * 60)
    assert body["route"]["progressRevision"] == 4
    assert body["route"]["nextStop"]["stopOrder"] == 1
    assert "advisedStopOrder" not in body["route"]
    done = service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=4, outcome="done", expected_revision=4,
    ))
    assert done["stop_order"] == 4
    assert cab["store"].served == [4]


def test_done_of_the_last_stop_arms_end_route_instead_of_jumping_back(cab):
    plan = [pin(order) for order in range(1, 4)]
    _reset(cab, plan)
    cab["events"]["rows"] = []
    service.do_route(SID)
    service.do_set_target(service.SetTargetRequest(
        session_id=SID, stop_order=3, expected_revision=0,
    ))
    done = service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=3, outcome="done", expected_revision=1,
    ))
    body = service.do_route(SID)
    assert body["route"]["nextStop"] is None
    assert body["route"]["driverTarget"] is None
    assert body["route"]["progressRevision"] == done["progressRevision"]
    assert 1 in body["route"]["remainingStopOrders"]
    assert 2 in body["route"]["remainingStopOrders"]
    # finishIfTerminal: a non-integer target and a non-integer nextStop, cursor still on the last pin.
    assert not isinstance(
        (body["route"]["driverTarget"] or {}).get("stopOrder") if body["route"]["driverTarget"] else None,
        int,
    )
    repeat = service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=3, outcome="done", expected_revision=0,
    ))
    assert repeat["progressRevision"] == done["progressRevision"]
    with pytest.raises(OutcomeConflict) as older:
        service.do_stop_outcome(service.StopOutcomeRequest(
            session_id=SID, stop_order=1, outcome="done",
            expected_revision=body["route"]["progressRevision"],
        ))
    assert older.value.progress_version == body["route"]["progressVersion"]
    assert not isinstance(older.value, ValueError)
    started = service.do_start_over(service.StartOverRequest(
        session_id=SID, expected_revision=body["route"]["progressRevision"],
    ))
    assert started["route"]["nextStop"]["stopOrder"] == 1
    assert started["route"]["driverTarget"]["stopOrder"] == 1
    assert service.do_route(SID)["route"]["nextStop"]["stopOrder"] == 1


def test_event_pin_null_rejects_a_planned_stop(cab):
    plan = [pin(order) for order in range(1, 4)]
    _reset(cab, plan)
    cab["events"]["rows"] = [dict(CONCERT)]
    cab["state"].update({
        "driverProgress": {
            "revision": 2,
            "targetOrder": None,
            "progressVersion": 5,
            "advisedStopOrder": None,
            "adoptedRevision": 2,
        },
    })
    body = _poll(cab, 15 * 60 + 20)
    assert "advisedStopOrder" in body["route"]
    assert body["route"]["advisedStopOrder"] is None
    assert body["route"]["progressRevision"] == 2
    with pytest.raises(OutcomeConflict):
        service.do_stop_outcome(service.StopOutcomeRequest(
            session_id=SID, stop_order=1, outcome="done", expected_revision=2,
        ))
    refused = TestClient(service.app).post("/driver-coach/v1/stop-outcome", json={
        "session_id": SID, "stop_order": 1, "outcome": "done", "expected_revision": 2,
    })
    assert refused.status_code == 409
    assert refused.json() == {
        "error": "outcome_not_current",
        "currentStopOrder": None,
        "progressVersion": body["route"]["progressVersion"],
    }
    assert cab["store"].served == []


def _shipped_cursor(local, snapshot_revision, body):
    """driverCursorOrder from build 202611101158."""
    route = body["route"]
    revision = route["progressRevision"]
    target = route.get("driverTarget") if isinstance(route.get("driverTarget"), dict) else None
    target_order = target.get("stopOrder") if target else None
    nxt = route.get("nextStop") if isinstance(route.get("nextStop"), dict) else None
    advised = nxt.get("stopOrder") if nxt else None
    if isinstance(target_order, int):
        local = target_order
    elif (
        isinstance(snapshot_revision, int)
        and isinstance(revision, int)
        and revision > snapshot_revision
        and isinstance(advised, int)
    ):
        local = advised
    return local, revision


def test_shipped_client_walks_a_route_without_a_409_loop_or_a_backward_jump(cab):
    plan = [pin(order) for order in range(1, 6)]
    _reset(cab, plan)
    cab["events"]["rows"] = []
    cab["minutes"]["now"] = 8 * 60
    local, snapshot = 1, None

    def poll():
        nonlocal local, snapshot
        body = service.do_route(SID)
        before = local
        local, snapshot = _shipped_cursor(local, snapshot, body)
        return body, before

    first, _ = poll()
    assert local == 1
    assert first["route"]["progressRevision"] == 0
    assert "advisedStopOrder" not in first["route"]

    service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=local, outcome="done", expected_revision=snapshot,
    ))
    after_done, before = poll()
    assert local == 2 and local >= before
    assert after_done["route"]["driverTarget"]["stopOrder"] == 2

    service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=local, outcome="skip", expected_revision=snapshot,
    ))
    after_skip, before = poll()
    assert local == 3 and local >= before

    jumped = service.do_set_target(service.SetTargetRequest(
        session_id=SID, stop_order=5, expected_revision=snapshot,
    ))
    local, snapshot = _shipped_cursor(local, snapshot, jumped)
    assert local == 5
    held, before = poll()
    assert local == 5 and local >= before
    assert held["route"]["nextStop"]["stopOrder"] == 5
    assert 3 in held["route"]["remainingStopOrders"]

    service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=local, outcome="done", expected_revision=snapshot,
    ))
    finished, before = poll()
    assert local == before == 5
    assert finished["route"]["nextStop"] is None
    assert finished["route"]["driverTarget"] is None
    assert 3 in finished["route"]["remainingStopOrders"]
    repeat = service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=5, outcome="done", expected_revision=0,
    ))
    assert repeat["progressRevision"] == finished["route"]["progressRevision"]
    with pytest.raises(OutcomeConflict):
        service.do_stop_outcome(service.StopOutcomeRequest(
            session_id=SID, stop_order=3, outcome="done",
            expected_revision=finished["route"]["progressRevision"],
        ))
    refetched, before = poll()
    assert local == before == 5
    assert refetched["route"]["nextStop"] is None
    back = service.do_set_target(service.SetTargetRequest(
        session_id=SID, stop_order=3, expected_revision=refetched["route"]["progressRevision"],
    ))
    local, snapshot = _shipped_cursor(local, snapshot, back)
    assert local == 3
    assert service.do_route(SID)["route"]["nextStop"]["stopOrder"] == 3


class _Walk:
    """Shipped-build cursor: local pin, Back via set-target, Done/Skip of that pin."""

    def __init__(self, cab):
        plan = [pin(order) for order in range(1, 5)]
        _reset(cab, plan)
        cab["events"]["rows"] = []
        cab["minutes"]["now"] = 8 * 60
        self.local = 1
        self.snapshot = None

    def poll(self):
        body = service.do_route(SID)
        self.local, self.snapshot = _shipped_cursor(self.local, self.snapshot, body)
        return body

    def outcome(self, kind):
        return service.do_stop_outcome(service.StopOutcomeRequest(
            session_id=SID, stop_order=self.local, outcome=kind,
            expected_revision=self.snapshot,
        ))

    def back(self):
        body = service.do_set_target(service.SetTargetRequest(
            session_id=SID, stop_order=self.local - 1, expected_revision=self.snapshot,
        ))
        self.local, self.snapshot = _shipped_cursor(self.local, self.snapshot, body)
        return body


def test_skip_then_back_then_done_advances(cab):
    walk = _Walk(cab)
    walk.poll()
    walk.outcome("skip")
    walk.poll()
    assert walk.local == 2
    walk.back()
    assert walk.local == 1
    assert cab["store"].skipped == [1]
    # Same button again is a no-op. The other button must write and move forward.
    repeat = walk.outcome("skip")
    assert repeat["progressRevision"] == walk.snapshot
    assert cab["store"].skipped == [1]
    assert walk.local == 1
    done = walk.outcome("done")
    assert done["currentStopOrder"] == 2
    assert cab["store"].served == [1] and cab["store"].skipped == []
    body = walk.poll()
    assert walk.local == 2
    assert body["route"]["driverTarget"]["stopOrder"] == 2
    assert body["route"]["nextStop"]["stopOrder"] == 2


def test_done_then_back_then_skip_advances(cab):
    walk = _Walk(cab)
    walk.poll()
    walk.outcome("done")
    walk.poll()
    assert walk.local == 2
    walk.back()
    assert walk.local == 1
    assert cab["store"].served == [1]
    skipped = walk.outcome("skip")
    assert skipped["currentStopOrder"] == 2
    assert cab["store"].skipped == [1] and cab["store"].served == []
    body = walk.poll()
    assert walk.local == 2
    assert body["route"]["driverTarget"]["stopOrder"] == 2
    assert body["route"]["nextStop"]["stopOrder"] == 2


def test_auto_done_of_a_skipped_pin_after_back(cab):
    walk = _Walk(cab)
    walk.poll()
    walk.outcome("skip")
    walk.poll()
    walk.outcome("skip")
    walk.poll()
    assert walk.local == 3
    assert cab["store"].skipped == [1, 2]
    walk.back()
    assert walk.local == 2
    # Arrival auto-done posts Done for the pin Back just selected.
    done = walk.outcome("done")
    assert done["currentStopOrder"] == 3
    assert cab["store"].served == [2]
    assert cab["store"].skipped == [1]
    body = walk.poll()
    assert walk.local == 3
    assert body["route"]["nextStop"]["stopOrder"] == 3
    assert body["route"]["driverTarget"]["stopOrder"] == 3


def test_revision_gap_does_not_publish_the_chooser_pin(cab):
    """A future writer that bumps revision alone must not lock Done to the chooser."""
    plan = [pin(order) for order in range(1, 5)]
    _reset(cab, plan)
    cab["events"]["rows"] = []
    cab["state"].update({
        "driverProgress": {
            "revision": 5,
            "targetOrder": None,
            "progressVersion": 2,
            "advisedStopOrder": 4,
            "adoptedRevision": 3,
        },
    })
    held = _poll(cab, 8 * 60)
    assert held["route"]["nextStop"]["stopOrder"] == 1
    assert held["route"]["advisedStopOrder"] == 4
    assert held["route"]["progressRevision"] == 5
    cab["state"].clear()
    cab["state"].update({
        "driverProgress": {
            "revision": 5,
            "targetOrder": None,
            "progressVersion": 2,
            "adoptedRevision": 3,
        },
    })
    body = _poll(cab, 8 * 60)
    assert body["route"]["nextStop"]["stopOrder"] == 1
    assert body["route"]["progressRevision"] == 5
    assert "advisedStopOrder" not in body["route"]
    done = service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=4, outcome="done", expected_revision=5,
    ))
    assert done["stop_order"] == 4
    assert cab["store"].served == [4]


def test_nudge_uses_the_advised_pin_when_there_is_no_target(cab, monkeypatch):
    plan = [pin(order) for order in range(1, 6)]
    _reset(cab, plan)
    cab["events"]["rows"] = []
    cab["state"].update({
        "driverProgress": {
            "revision": 1,
            "targetOrder": None,
            "progressVersion": 1,
            "advisedStopOrder": 4,
            "adoptedRevision": 1,
        },
    })
    seen = {}

    def spy(cur, **kwargs):
        seen["current"] = kwargs.get("current_order")
        return []

    monkeypatch.setattr(service.nudge_suggestions, "for_poll", spy)
    service.do_route(SID)
    assert seen["current"] == 4
