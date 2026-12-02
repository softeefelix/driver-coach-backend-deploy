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

from app import advisor, decision_store, routes, service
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
def test_accepted_stop_matches_the_last_poll(cab, label, now):
    """Morning, pre-dismissal, dismissal, and after 8 PM PT, with a school and an event."""
    _reset(cab, deepcopy(SCHOOL_PLAN))
    cab["events"]["rows"] = [dict(CONCERT)]
    body = _poll(cab, now)
    shown = _shown(body)
    assert body["route"]["advisedStopOrder"] == shown
    assert isinstance(body["route"]["progressVersion"], int)
    assert "progressRevision" in body["route"]
    assert "driverTarget" in body["route"]
    assert body["route"]["progressRevision"] == 0

    recomputed = advisor.advise_plan(
        SCHOOL_PLAN, served_orders=set(), skipped_orders=set(), now_minutes=now, events=[dict(CONCERT)],
    )["next_stop"]
    recomputed_order = recomputed.get("stop_order") if isinstance(recomputed, dict) else None

    if shown is None:
        assert body["route"]["advisedStopOrder"] is None
        for order in (1, 2, 3):
            with pytest.raises(OutcomeConflict) as rejected:
                service.do_stop_outcome(service.StopOutcomeRequest(
                    session_id=SID, stop_order=order, outcome="done",
                ))
            assert rejected.value.current_stop_order is None
            assert rejected.value.progress_version == body["route"]["progressVersion"]
        assert cab["store"].served == [] and cab["store"].skipped == []
        return

    other = next(order for order in (1, 2, 3) if order != shown)
    with pytest.raises(OutcomeConflict) as rejected:
        service.do_stop_outcome(service.StopOutcomeRequest(
            session_id=SID, stop_order=other, outcome="done",
        ))
    assert rejected.value.current_stop_order == shown
    assert rejected.value.progress_version == body["route"]["progressVersion"]
    if recomputed_order not in (None, shown):
        with pytest.raises(OutcomeConflict):
            service.do_stop_outcome(service.StopOutcomeRequest(
                session_id=SID, stop_order=recomputed_order, outcome="skip",
            ))
    assert cab["store"].served == [] and cab["store"].skipped == []

    done = service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=shown, outcome="done",
    ))
    assert done["stop_order"] == shown
    assert done["currentStopOrder"] == next_open_after(SCHOOL_PLAN, {shown}, set(), shown)
    assert cab["store"].served == [shown]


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
    assert body["route"]["advisedStopOrder"] == 2
    assert body["route"]["nextStop"]["stopOrder"] == 2
    with pytest.raises(OutcomeConflict):
        service.do_stop_outcome(service.StopOutcomeRequest(
            session_id=SID, stop_order=1, outcome="done",
        ))
    done = service.do_stop_outcome(service.StopOutcomeRequest(
        session_id=SID, stop_order=2, outcome="done",
    ))
    assert done["stop_order"] == 2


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
    body = service.do_route(SID)
    client = TestClient(service.app)
    refused = client.post("/driver-coach/v1/stop-outcome", json={
        "session_id": SID, "stop_order": 3, "outcome": "done",
    })
    assert refused.status_code == 409
    assert refused.json() == {
        "error": "outcome_not_current",
        "currentStopOrder": body["route"]["advisedStopOrder"],
        "progressVersion": body["route"]["progressVersion"],
    }
    assert cab["store"].served == [] and cab["store"].skipped == []
    bad = client.post("/driver-coach/v1/stop-outcome", json={
        "session_id": SID, "stop_order": 1, "outcome": "later",
    })
    assert bad.status_code == 400
    done = client.post("/driver-coach/v1/stop-outcome", json={
        "session_id": SID, "stop_order": 1, "outcome": "done",
    })
    assert done.status_code == 200
    repeat = client.post("/driver-coach/v1/stop-outcome", json={
        "session_id": SID, "stop_order": 1, "outcome": "done", "expected_revision": 0,
    })
    assert repeat.status_code == 200
    assert repeat.json()["progressRevision"] == done.json()["progressRevision"]
    assert cab["store"].served == [1]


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
    assert done["currentStopOrder"] is None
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
