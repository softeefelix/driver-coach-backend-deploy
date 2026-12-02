"""Explicit cab cursor chosen by the driver.

Stored inside the append-only chooser state under ``driverProgress``. It does not
rewrite served or skipped history and it does not replace the frozen plan.
A missing document means revision 0, progress version 0, and no explicit target,
which is how every session written before this field behaves.

``advisedStopOrder`` is the planned stop the shipped iPad will post, not the
chooser's pin. The key is omitted until that iPad has actually adopted a pin.
JSON null means the adopted pin is an event. Those two are not the same.

``forwardExhausted`` means Done/Skip walked off the end of the frozen list.
The next poll then has no next stop and no driver target, so the iPad holds
its pin and can mark the route finished instead of jumping backward.
"""
from __future__ import annotations

from typing import Optional


class ProgressConflict(Exception):
    """expected_revision does not match the session. No write was applied."""

    def __init__(self, revision: int, target_order):
        self.revision = revision
        self.target_order = target_order
        super().__init__("progress revision conflict")


class OutcomeConflict(Exception):
    """Done/Skip did not target the pin the shipped iPad will post.

    Not a ValueError: a broad ``except ValueError`` must not turn this into
    HTTP 400. Nothing was written. ``current_stop_order`` is the pin to
    resync to, or None when no single planned pin is published.
    """

    def __init__(self, current_stop_order, progress_version: int):
        self.current_stop_order = current_stop_order
        self.progress_version = progress_version
        super().__init__("outcome must target the advised current planned stop")


def _revision(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _order(value) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def normalize(progress) -> dict:
    """JSON-safe cursor.

    ``advisedStopOrder`` is copied only when the key is present. Missing means
    the shipped build has not adopted a pin. Null means that pin is an event.
    """
    raw = progress if isinstance(progress, dict) else {}
    out = {
        "revision": _revision(raw.get("revision", 0)),
        "targetOrder": _order(raw.get("targetOrder")),
        "progressVersion": _revision(raw.get("progressVersion", 0)),
        "forwardExhausted": raw.get("forwardExhausted") is True,
    }
    if "advisedStopOrder" in raw:
        out["advisedStopOrder"] = _order(raw.get("advisedStopOrder"))
    if "adoptedRevision" in raw:
        out["adoptedRevision"] = _revision(raw.get("adoptedRevision"))
    last = _order(raw.get("lastOutcomeOrder"))
    if last is not None and raw.get("lastOutcome") in {"done", "skip"}:
        out["lastOutcomeOrder"] = last
        out["lastOutcome"] = raw["lastOutcome"]
    return out


def empty_progress() -> dict:
    return normalize(None)


def from_state(state) -> dict:
    """Read driverProgress from a chooser state. Unknown or absent data is revision 0."""
    if not isinstance(state, dict):
        return empty_progress()
    raw = state.get("driverProgress")
    if not isinstance(raw, dict):
        return empty_progress()
    return normalize(raw)


def stamp(progress) -> dict:
    """JSON-safe copy stored on the next chooser state row."""
    return normalize(progress)


def merge_into_advice(advice, progress) -> None:
    """Keep an explicit driver cursor on the chooser row this poll appends.

    School-slack still writes its own choice. This only carries the driver
    cursor forward so a route poll cannot drop it.
    """
    if not isinstance(advice, dict) or not isinstance(advice.get("state"), dict):
        return
    if progress is None:
        return
    advice["state"]["driverProgress"] = stamp(progress)


def first_stop_order(plan):
    """First uploaded stop_order. Snapshot order, not numeric order and not GPS."""
    for stop in plan or []:
        if not isinstance(stop, dict):
            continue
        order = stop.get("stop_order")
        if isinstance(order, int) and not isinstance(order, bool):
            return order
    return None


def plan_stop(plan, stop_order):
    if isinstance(stop_order, bool) or not isinstance(stop_order, int):
        return None
    for stop in plan or []:
        if isinstance(stop, dict) and stop.get("stop_order") == stop_order:
            return stop
    return None


def shown_order(stop) -> Optional[int]:
    """Planned stop_order on a resolved next stop. Events have none."""
    if not isinstance(stop, dict):
        return None
    return _order(stop.get("stop_order"))


def cursor_order(plan, progress) -> Optional[int]:
    """Pin the shipped iPad is on: explicit target, else a known advised stop."""
    current = normalize(progress)
    if plan_stop(plan, current["targetOrder"]) is not None:
        return current["targetOrder"]
    if "advisedStopOrder" in current and plan_stop(plan, current["advisedStopOrder"]) is not None:
        return current["advisedStopOrder"]
    return None


def _known_pin(plan, progress, stop_order) -> bool:
    current = normalize(progress)
    if plan_stop(plan, current["targetOrder"]) is not None and stop_order == current["targetOrder"]:
        return True
    if "advisedStopOrder" in current and plan_stop(plan, current.get("advisedStopOrder")) is not None:
        return stop_order == current["advisedStopOrder"]
    return False


def is_repeat(plan, progress, outcome, stop_order, served, skipped) -> bool:
    """A second tap of the latest outcome, or of the pin the cab is on now."""
    served_set = set(served or ())
    skipped_set = set(skipped or ())
    if outcome == "done" and stop_order not in served_set:
        return False
    if outcome == "skip" and stop_order not in skipped_set:
        return False
    current = normalize(progress)
    if current.get("lastOutcome") == outcome and current.get("lastOutcomeOrder") == stop_order:
        return True
    return _known_pin(plan, progress, stop_order)


def accepts_outcome(plan, progress, stop_order, served=(), skipped=()) -> bool:
    """Whether a new Done/Skip of ``stop_order`` may be written.

    The published pin (explicit target or known advised stop) may change
    outcome. Back lands on a skipped or done pin, and the other button must
    write and then advance. ``is_repeat`` still turns a second tap of the
    same outcome into a no-op.

    A missing ``advisedStopOrder`` and no target means a pre-deploy session:
    any still-open plan stop is accepted, and a replay of a stop that is
    already finished is not, so that replay cannot move the cursor. An
    explicit null advised pin is an event and rejects every planned stop.
    """
    if plan_stop(plan, stop_order) is None:
        return False
    if _known_pin(plan, progress, stop_order):
        return True
    if stop_order in set(served or ()) or stop_order in set(skipped or ()):
        return False
    current = normalize(progress)
    if "advisedStopOrder" in current or plan_stop(plan, current["targetOrder"]) is not None:
        return False
    return True


def next_open_after(plan, served, skipped, completed_order) -> Optional[int]:
    """Next open stop after ``completed_order`` in frozen snapshot order.

    Served and skipped stops are not open. Earlier open stops stay where they
    are so a Done cannot jump backward to a drive-by.
    """
    done = set(served or ()) | set(skipped or ())
    passed = False
    for stop in plan or []:
        if not isinstance(stop, dict):
            continue
        order = stop.get("stop_order")
        if isinstance(order, bool) or not isinstance(order, int):
            continue
        if not passed:
            if order == completed_order:
                passed = True
            continue
        if order not in done:
            return order
    return None


def require_revision(progress, expected_revision) -> None:
    current = progress["revision"] if isinstance(progress, dict) else 0
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
        raise ValueError("expected_revision is required")
    if expected_revision != current:
        raise ProgressConflict(current, progress.get("targetOrder") if isinstance(progress, dict) else None)


def bump(progress, target_order, *, exhausted: bool = False) -> dict:
    """Move the cursor. An integer target is the pin the shipped iPad will post.

    A null target does not invent an advised pin. ``exhausted`` marks the
    forward list finished and clears any previous exhaustion only when a new
    target is published (Jump, Back, Start over, or a later open stop).
    """
    current = normalize(progress)
    target = _order(target_order)
    current["revision"] += 1
    current["progressVersion"] += 1
    current["targetOrder"] = target
    current["forwardExhausted"] = bool(exhausted) and target is None
    # This write is the snapshot the cab will hold. A later poll of the same
    # revision must not adopt a different chooser pin.
    current["adoptedRevision"] = current["revision"]
    if target is not None:
        current["advisedStopOrder"] = target
    elif current["forwardExhausted"] and _order(current.get("lastOutcomeOrder")) is not None:
        # The cab stays on the stop it just posted. A stale earlier pin must
        # not become the one Done will accept.
        current["advisedStopOrder"] = current["lastOutcomeOrder"]
    return current


def _write_advised(current, value) -> None:
    """Store an int pin, or explicit null. Bump the version only on a real change."""
    if "advisedStopOrder" in current and current["advisedStopOrder"] == value:
        return
    current["advisedStopOrder"] = value
    current["progressVersion"] += 1


def sync_client_pin(progress, shown) -> dict:
    """Record a pin only when the shipped build will post that pin.

    A poll that does not raise ``progressRevision`` leaves a missing
    ``advisedStopOrder`` missing, so a pre-deploy session can still Done the
    stop the iPad is holding. An explicit target is that pin.
    ``forwardExhausted`` does not adopt the chooser's earlier stop.

    ``shown`` is the chooser's pin. It is not copied onto ``advisedStopOrder``.
    ``bump`` sets ``adoptedRevision`` equal to ``revision`` on every cursor
    write, so a poll must not treat ``revision > adoptedRevision`` as a
    reason to publish ``shown``. The shipped iPad follows an integer
    ``nextStop`` when the revision increased and the target is null. Filling
    the advised pin from the chooser there would 409 the pin it was holding.
    """
    del shown  # chooser output; deliberately not stored. See docstring.
    current = normalize(progress)
    revision = current["revision"]
    if _order(current.get("targetOrder")) is not None:
        _write_advised(current, current["targetOrder"])
    if current.get("adoptedRevision") != revision:
        current["adoptedRevision"] = revision
    return current
