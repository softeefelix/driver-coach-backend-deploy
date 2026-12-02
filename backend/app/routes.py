"""Truck -> today's route -> next planned stop (with coordinates).

Real data chain (all public schema, READ-ONLY):
  trucks(truck_number, truck_id)                          truck identity
  active_sale_stops(truck_number, dow, route_cluster_id)  which route a truck ran (recent)
  route_timed_stops(route_cluster_id, dow, stop_order,    the ordered planned stops for a
      stop_cluster_id, arrive, leave_by, address)         route-day (the plan the app shows)
  stop_clusters(stop_cluster_id, centroid_lat,            stop coordinates for motion distance
      centroid_long, address)

"Next stop" for a fresh sign-in is the FIRST planned stop of the truck's route for
today's day-of-week (the route the truck most recently ran on that dow). The
motion classifier's distance-to-next-stop is computed against that stop's
centroid. As the shift advances, the heartbeat's stop_ctx.stop_id lets the wiring
pick the next unvisited stop_order; v1 seeds with stop_order = 1.

This is READ-ONLY against public — no writes, no DDL. The Felix gate only forbids
WRITES to public; reading the shared route tables is exactly the intended wiring.

Maker: Forge. Reviewer of record: Warden. Nothing here deploys without Felix.
"""
from __future__ import annotations

import datetime
from typing import Optional

from . import grade as _grade
from .payload import friendly_stop_name

_DOW = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

# Under-visited gem definition, mirrored from master-route/research/undervisited_gems.py
# so the cab and MR agree on "great but we don't go often" (INTEGRATION_MASTER_ROUTE §2.2).
#   - UNDER-visited: route_timed_stops.visits <= GEM_MAX_VISITS
#   - strong rate:   exp_per_visit (the shrunk $/visit expectation) >= GEM_RATE_MULT x global mean
# Every stop meeting BOTH is a gem, and every gem grades 2 (cultivate, don't camp).
GEM_MAX_VISITS = 8
GEM_RATE_MULT = 1.5

# How many upcoming stops the live route feed ships for the "Up next" list. The
# client paints these REAL forward stops (or hides the list) — never a fake queue.
UP_NEXT_MAX = 4

# Map pins deliberately have NO display cap: the driver needs every remaining stop
# on the confirmed route, in its real order.  The blue road geometry is separately
# limited to the advised next leg inside build_map_nav(), never by slicing pins.


def _is_school_address(address: object) -> bool:
    """Identify a school campus. See school_names.is_school_address."""
    from .school_names import is_school_address
    return is_school_address(address)

# Position-first route selection floor (Felix road-test, Emery/13 South SF): among a
# truck's DOW candidate clusters we pick the one NEAREST the live truck position, but
# only a cluster carrying at least this many ORDERED TIMED STOPS may win on nearness.
# This guards the earlier "1 / 1" fix — a near-empty (e.g. 1-stop) cluster that happens
# to be close can never beat a real day. If NO candidate clears the floor, or there is
# no live position at all, we fall back to the fullest-day pick (prior behavior).
MIN_TIMED_STOPS_FOR_POSITION = 5


def pacific_date() -> datetime.date:
    from zoneinfo import ZoneInfo
    return datetime.datetime.now(ZoneInfo("America/Los_Angeles")).date()


def pacific_minutes_now() -> int:
    """Minutes after midnight in America/Los_Angeles.

    Render's host clock is UTC. A time-of-day choice that reads that clock
    picks a different stop than the Pacific school and event windows.
    """
    from zoneinfo import ZoneInfo
    pt = datetime.datetime.now(ZoneInfo("America/Los_Angeles"))
    return pt.hour * 60 + pt.minute



# Latest planned-stop build only. The nightly builder rewrites every route-day it
# rebuilds with one shared generated_at, but never deletes route-days it skipped,
# so 1,096 rows from Jul 10-Oct 17 lingered and were served by weekday. A row is
# current when it belongs to the newest build (12h window absorbs a slow build).
LATEST_BUILD_WINDOW = "interval '12 hours'"


def latest_build_sql(alias: str = "") -> str:
    """SQL predicate keeping only rows from the newest route_timed_stops build."""
    col = f"{alias}.generated_at" if alias else "generated_at"
    return (
        f"{col} >= (SELECT max(generated_at) FROM public.route_timed_stops)"
        f" - {LATEST_BUILD_WINDOW}"
    )

def dow_name(d: Optional[datetime.date] = None) -> str:
    """Weekday in Pacific time.

    The Render host clock is UTC. date.today() after 5pm Pacific names tomorrow,
    so confirm freezes the wrong day's plan (often one stop or none). Skip then
    has no next stop to show.
    """
    if d is None:
        d = pacific_date()
    return _DOW[d.weekday()]


def _haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance in meters — the same core the motion wiring uses. Lazy
    import keeps route selection decoupled from geotab's import order (both READ-ONLY)."""
    from . import geotab
    return geotab.haversine_m(lat1, lng1, lat2, lng2)


def read_truck_position(cur, truck_no: int, truck_id: Optional[str] = None) -> Optional[dict]:
    """The truck's CURRENT position: LIVE Geotab (DeviceStatusInfo) first, then the
    stale log_records fallback. Returns {lat,lng,...} or None.

    PRIMARY = live (moving-or-parked, @ now); FALLBACK = geotab.latest_position
    (log_records, ~16h stale AND parked-only) so the mini's local path still works and
    nothing crashes. Never raises. Reused by route selection, nearest-stop, and ETA so
    all three see the SAME position (Felix road-test, truck 13/Emery South SF).
    """
    from . import geotab, geotab_live

    if truck_id is None:
        truck_id = truck_id_for(cur, truck_no)
    position = None
    if truck_id:
        try:
            position = geotab_live.live_position(truck_no=truck_no, device_id=truck_id, cur=cur)
        except Exception:
            position = None  # belt+braces: live_position swallows errors, but never crash the feed
        if position is None:
            position = geotab.latest_position(cur, truck_id)
    return position


def truck_id_for(cur, truck_no: int) -> Optional[str]:
    cur.execute(
        "SELECT truck_id FROM public.trucks WHERE truck_number = %s", (truck_no,)
    )
    row = cur.fetchone()
    return row[0] if row else None


def _candidate_clusters_for_truck_dow(cur, truck_no: int, dow: str) -> list[dict]:
    """The truck's DOW candidate route-clusters, each with its ordered-timed-stop
    count, recency, active-row volume, AND every timed stop's centroid coordinates.

    One row per candidate cluster:
      {route_cluster_id, timed_stops, last_seen, active_rows, coords:[(lat,lng),...]}
    Only clusters with >=1 ordered timed stop for `dow` are returned (a cluster with
    zero timed stops is never a real day). Ordered fullest-first so the first element
    is the current fullest-day pick. READ-ONLY against public.
    """
    cur.execute(
        """
        SELECT ass.route_cluster_id,
               count(DISTINCT rts.stop_order)  AS timed_stops,
               max(ass.created_at)             AS last_seen,
               count(*)                        AS active_rows
        FROM public.active_sale_stops ass
        LEFT JOIN public.route_timed_stops rts
               ON rts.route_cluster_id = ass.route_cluster_id
              AND lower(rts.dow) = lower(%s)
              AND """ + latest_build_sql("rts") + """
        WHERE ass.truck_number = %s AND lower(ass.dow) = lower(%s)
              AND ass.route_cluster_id IS NOT NULL
        GROUP BY ass.route_cluster_id
        HAVING count(DISTINCT rts.stop_order) > 0
        ORDER BY timed_stops DESC,
                 last_seen DESC NULLS LAST,
                 active_rows DESC
        """,
        (dow, truck_no, dow),
    )
    candidates = []
    for route_cluster_id, timed_stops, last_seen, active_rows in cur.fetchall():
        candidates.append(
            {
                "route_cluster_id": int(route_cluster_id),
                "timed_stops": int(timed_stops),
                "last_seen": last_seen,
                "active_rows": int(active_rows),
                "coords": [],
            }
        )
    if not candidates:
        return candidates

    # Pull the stop centroids for every candidate cluster in ONE query, then bucket
    # by cluster. Only clusters resolved above are queried (no unrelated routes).
    ids = tuple(c["route_cluster_id"] for c in candidates)
    cur.execute(
        """
        SELECT rts.route_cluster_id, sc.centroid_lat, sc.centroid_long
        FROM public.route_timed_stops rts
        LEFT JOIN public.stop_clusters sc
               ON sc.stop_cluster_id = rts.stop_cluster_id
        WHERE rts.route_cluster_id IN %s AND lower(rts.dow) = lower(%s)
              AND """ + latest_build_sql("rts") + """
        """,
        (ids, dow),
    )
    by_id = {c["route_cluster_id"]: c for c in candidates}
    for route_cluster_id, lat, lng in cur.fetchall():
        if lat is None or lng is None:
            continue
        by_id[int(route_cluster_id)]["coords"].append((float(lat), float(lng)))
    return candidates


def route_for_truck_dow(
    cur, truck_no: int, dow: str, position: Optional[dict] = None
) -> Optional[int]:
    """The route_cluster_id this truck runs on `dow` that resolves to a REAL day.

    POSITION-FIRST (Felix road-test, Emery/13 South SF): among the truck's candidate
    clusters for this dow, pick the one whose stops are NEAREST the truck's LIVE
    position (min haversine truck -> any stop centroid), so the app follows the route
    the truck is actually on — not just the fullest one 24 mi away. Only a cluster
    with a REAL day (>= MIN_TIMED_STOPS_FOR_POSITION ordered timed stops) may win on
    nearness, so a near-empty cluster that happens to be close can never beat a real
    day (this guards the earlier "1 / 1" fix). Nearness ties break on stop-count then
    recency for determinism.

    FALLBACK (unchanged prior behavior): when there is NO live position, or no
    candidate clears the timed-stop floor, or none has usable centroids, pick the
    FULLEST day — the truck's candidate cluster with the MOST ordered timed stops
    (ties on recency then active-stop volume). A cluster with zero timed stops for the
    dow can never be chosen over one with a real ordered day.

    Returns None only when the truck has NO cluster with any timed stop for `dow`.
    READ-ONLY against public.
    """
    candidates = _candidate_clusters_for_truck_dow(cur, truck_no, dow)
    if not candidates:
        return None

    # candidates are already ordered fullest-first -> element 0 is the fullest-day pick.
    fullest = candidates[0]["route_cluster_id"]

    # No live position -> keep the fullest-day behavior (nothing to be near).
    if not position or position.get("lat") is None or position.get("lng") is None:
        return fullest

    plat, plng = float(position["lat"]), float(position["lng"])
    best_id = None
    best_d = None
    for c in candidates:
        # Only a REAL day may win on nearness (guards the near-empty "1 / 1" cluster).
        if c["timed_stops"] < MIN_TIMED_STOPS_FOR_POSITION or not c["coords"]:
            continue
        d = min(_haversine_m(plat, plng, lat, lng) for lat, lng in c["coords"])
        # candidates iterate fullest-first, so a strict `<` makes the FULLER cluster
        # win an exact distance tie (deterministic tie-break: nearness, then stops).
        if best_d is None or d < best_d:
            best_d, best_id = d, c["route_cluster_id"]

    # No qualifying cluster near the truck -> fall back to the fullest day.
    return best_id if best_id is not None else fullest


def next_stop_for_route(
    cur, route_cluster_id: int, dow: str, after_order: int = 0
) -> Optional[dict]:
    """The next planned stop (stop_order > after_order) for a route-day, joined to
    its coordinates. after_order=0 -> the first stop (fresh sign-in)."""
    from . import master_plan
    master = master_plan.resolve_master(cur, route_cluster_id, dow, pacific_date())
    if master is not None:
        for stop in master_plan.master_stops(cur, master):
            if stop["stop_order"] > after_order:
                return stop
    cur.execute(
        """
        SELECT rts.stop_order, rts.stop_cluster_id, rts.arrive, rts.leave_by,
               rts.address, sc.centroid_lat, sc.centroid_long,
               rts.exp_per_visit, rts.visits
        FROM public.route_timed_stops rts
        LEFT JOIN public.stop_clusters sc
               ON sc.stop_cluster_id = rts.stop_cluster_id
        WHERE rts.route_cluster_id = %s AND lower(rts.dow) = lower(%s)
              AND rts.stop_order > %s
              AND """ + latest_build_sql("rts") + """
        ORDER BY rts.stop_order
        LIMIT 1
        """,
        (route_cluster_id, dow, after_order),
    )
    row = cur.fetchone()
    if not row:
        return None
    order, stop_cluster_id, arrive, leave_by, address, lat, lng, exp_per_visit, visits = row
    return {
        "stop_order": int(order),
        "stop_cluster_id": int(stop_cluster_id) if stop_cluster_id is not None else None,
        "arrive": arrive,
        "leave_by": leave_by,
        "address": address,
        "lat": float(lat) if lat is not None else None,
        "lng": float(lng) if lng is not None else None,
        "exp_per_visit": float(exp_per_visit) if exp_per_visit is not None else None,
        "visits": int(visits) if visits is not None else None,
        "plan_source": "algorithm",
    }


def route_benchmark(cur, route_cluster_id: int, dow: str) -> dict:
    """The route/global mean $/visit the classifier grades a stop against
    (INTEGRATION_MASTER_ROUTE §2.2). READ-ONLY: two SELECT avg() over
    route_timed_stops.exp_per_visit — the route-day mean (primary comparison) and
    the global mean (used for the gem rate test, matching undervisited_gems.py).
    Returns {'route_mean': float|None, 'global_mean': float|None}."""
    cur.execute(
        """
        SELECT avg(exp_per_visit) FROM public.route_timed_stops
        WHERE route_cluster_id = %s AND lower(dow) = lower(%s)
              AND exp_per_visit IS NOT NULL
              AND """ + latest_build_sql() + """
        """,
        (route_cluster_id, dow),
    )
    row = cur.fetchone()
    route_mean = float(row[0]) if row and row[0] is not None else None
    cur.execute(
        "SELECT avg(exp_per_visit) FROM public.route_timed_stops WHERE exp_per_visit IS NOT NULL"
        " AND " + latest_build_sql()
    )
    row = cur.fetchone()
    global_mean = float(row[0]) if row and row[0] is not None else None
    return {"route_mean": route_mean, "global_mean": global_mean}


def grade_signals(
    exp_per_visit: Optional[float],
    visits: Optional[int],
    route_mean: Optional[float],
    global_mean: Optional[float],
    *,
    in_season: bool = True,
    event_contaminated: bool = False,
    is_develop_target: bool = False,
) -> "_grade.GradeResult":
    """Pure adapter: real MR columns -> a graded classification.

    Derives the under-visited gem flag exactly like undervisited_gems.py — a stop
    is a gem iff it is BOTH under-visited (visits <= GEM_MAX_VISITS) AND strong
    (exp_per_visit >= GEM_RATE_MULT x the GLOBAL mean). The rate-vs-mean judgement
    uses the route-day mean when available (a stop competes with its own route),
    falling back to the global mean. Everything else defers to grade.classify_stop.
    Season / event / develop-target signals are pass-through (MR supplies them; the
    live season table is currently empty so in_season defaults True, read-safe)."""
    is_gem = (
        visits is not None
        and visits <= GEM_MAX_VISITS
        and exp_per_visit is not None
        and global_mean is not None
        and exp_per_visit >= GEM_RATE_MULT * global_mean
    )
    benchmark = route_mean if route_mean is not None else global_mean
    return _grade.classify_stop(
        _grade.StopSignals(
            exp_per_visit=exp_per_visit,
            benchmark=benchmark,
            in_season=in_season,
            event_contaminated=event_contaminated,
            is_gem=is_gem,
            is_develop_target=is_develop_target,
        )
    )


def ordered_stops_for_route(cur, route_cluster_id: int, dow: str,
                            day: Optional[datetime.date] = None) -> list[dict]:
    """Every planned stop for a route-day, in order, joined to coordinates.
    READ-ONLY. Used by the live route feed to follow the truck's progression.

    With SERVE_MASTER=approved|all and a qualifying master, the master's stops are
    served verbatim (plan_source='master'); otherwise the latest timed build
    (plan_source='algorithm')."""
    from . import master_plan
    master = master_plan.resolve_master(cur, route_cluster_id, dow, day or pacific_date())
    if master is not None:
        served = master_plan.master_stops(cur, master)
        if served:
            return served
    cur.execute(
        """
        SELECT rts.stop_order, rts.stop_cluster_id, rts.arrive, rts.leave_by,
               rts.address, sc.address, sc.centroid_lat, sc.centroid_long,
               rts.exp_per_visit, rts.visits
        FROM public.route_timed_stops rts
        LEFT JOIN public.stop_clusters sc
               ON sc.stop_cluster_id = rts.stop_cluster_id
        WHERE rts.route_cluster_id = %s AND lower(rts.dow) = lower(%s)
              AND """ + latest_build_sql("rts") + """
        ORDER BY rts.stop_order
        """,
        (route_cluster_id, dow),
    )
    out = []
    for row in cur.fetchall():
        order, stop_cluster_id, arrive, leave_by, address, cluster_address, lat, lng, exp_per_visit, visits = row
        stop = {
            "stop_order": int(order),
            "stop_cluster_id": int(stop_cluster_id) if stop_cluster_id is not None else None,
            "arrive": arrive,
            "leave_by": leave_by,
            "address": address,
            "lat": float(lat) if lat is not None else None,
            "lng": float(lng) if lng is not None else None,
            "exp_per_visit": float(exp_per_visit) if exp_per_visit is not None else None,
            "visits": int(visits) if visits is not None else None,
            "plan_source": "algorithm",
        }
        # route_timed_stops has no kind column. Mark schools from the loaded route
        # address now, before the frozen snapshot reaches advise_plan.
        if _is_school_address(address) or _is_school_address(cluster_address):
            stop["kind"] = "school"
        out.append(stop)
    return out


def following_unserved_stop(
    plan: list[dict], current_order: int, served_orders: set[int], skipped_orders: set[int],
) -> Optional[dict]:
    """The first remaining planned pin after a currently parked pin.

    This is intentionally a frozen-plan cursor, not a proximity or routing choice:
    while a driver is in Park, ``Here`` is the current pin and ``Next`` must be the
    following unserved planned pin rather than the same stop or an earlier one.
    """
    for stop in sorted(plan or [], key=lambda row: row.get("stop_order", 0)):
        order = stop.get("stop_order") if isinstance(stop, dict) else None
        if (isinstance(order, int) and order > current_order
                and order not in served_orders and order not in skipped_orders):
            return dict(stop)
    return None


def _grade_stop(cur, stop: dict, route_cluster_id: int, dow: str) -> dict:
    """Attach the REAL Master Route grade (1|2 + reason) to a resolved stop."""
    bench = route_benchmark(cur, route_cluster_id, dow)
    result = grade_signals(
        exp_per_visit=stop.get("exp_per_visit"),
        visits=stop.get("visits"),
        route_mean=bench["route_mean"],
        global_mean=bench["global_mean"],
    )
    stop["grade"] = result.grade
    stop["grade_reason"] = result.reason
    return stop


def _attach_live_eta(
    cur, stop: dict, truck_no: int, position: Optional[dict] = None
) -> dict:
    """Attach the traffic-aware live ETA (eta_min / dist_mi / arrive_est) to a stop.

    Reads the truck's latest Geotab position (unless `position` is supplied to avoid a
    duplicate query) and the stop's centroid coords, then calls the Mapbox ETA service.
    Any missing input / Mapbox failure leaves the three keys as None — the payload maps
    None straight through and the client renders "—", NEVER a stale or fake number.

    These are OPERATIONAL nav facts (like the old drive/arrive slots): they ride on the
    BASE stop, shown to coached and nominal drivers identically. Coordinates are used
    here server-side only and are NEVER shipped (payload.build_next_stop drops lat/lng).
    """
    from . import eta as _eta
    from . import geotab, geotab_live

    stop["eta_min"] = None
    stop["dist_mi"] = None
    stop["arrive_est"] = None

    stop_lat, stop_lng = stop.get("lat"), stop.get("lng")
    if stop_lat is None or stop_lng is None:
        return stop  # no stop coords -> graceful null (client shows "—")

    if position is None:
        truck_id = truck_id_for(cur, truck_no)

        # PRIMARY position source: the truck's CURRENT position read LIVE from Geotab
        # (DeviceStatusInfo), moving-or-parked. FIX (Felix road-test, truck 13/Emery): the
        # old primary was geotab.latest_position(log_records), which is ~16h stale AND only
        # records STOPPED trucks (its ingester skips speed>0) — so the app resolved HAYWARD
        # while the truck was really in SOUTH SAN FRANCISCO. We try live first; on ANY
        # failure (unconfigured / error / timeout / no fix) live_position returns None and
        # we FALL BACK to log_records so the mini's local path still works and nothing
        # crashes. Nearest-stop / phase / ETA logic below is unchanged — it just gets a
        # fresh position. No coordinates leave the server (payload drops lat/lng).
        position = None
        try:
            position = geotab_live.live_position(truck_no=truck_no, device_id=truck_id, cur=cur)
        except Exception:
            position = None  # belt+braces: live_position swallows errors, but never crash the feed
        if position is None and truck_id:
            position = geotab.latest_position(cur, truck_id)
    if position is None:
        return stop  # no GPS fix -> graceful null

    result = _eta.live_eta(
        truck_no,
        stop.get("stop_cluster_id"),
        position.get("lat"),
        position.get("lng"),
        stop_lat,
        stop_lng,
    )
    if result is not None:
        stop["eta_min"] = result["eta_min"]
        stop["dist_mi"] = result["dist_mi"]
        stop["arrive_est"] = result["arrive_est"]
    return stop


def build_map_nav(
    truck_no: int,
    position: Optional[dict],
    stops: list[dict],
    current_idx: int,
    *,
    route_cluster_id: Optional[int] = None,
    dow: Optional[str] = None,
    driven: Optional[list[dict]] = None,
    driven_stops: Optional[list[dict]] = None,
) -> Optional[dict]:
    """The LIVE MAP nav object: truck, remaining pins, and the active snake leg.

    The map is pure navigation, byte-identical for coached and nominal drivers. It
    deliberately sends EVERY remaining confirmed-route stop (with its real order) as
    a pin. For a confirmed route, the blue geometry is the stored Master Route trace
    section from the driver's current point to the advised pin. That keeps every
    intermediate neighbourhood block even when it has no planned pin. Yellow overlays
    remain observed Geotab breadcrumbs plus gear-126 Park transitions.

    A legacy caller without cluster/day may still use the old road adapter. A confirmed
    caller never takes that shortest-path fallback: no usable master trace means no blue
    line, never an invented shortcut. `_turn_waypoints` is internal-only and is removed
    at the payload boundary after it guides street-named navigation steps.
    """
    # No live position -> no map at all (client falls back to the simple view).
    if not position or position.get("lat") is None or position.get("lng") is None:
        return None

    tlat, tlng = float(position["lat"]), float(position["lng"])
    truck = {"lat": tlat, "lng": tlng}
    heading = position.get("bearing")
    if isinstance(heading, (int, float)):
        truck["heading"] = float(heading)

    # Every remaining route stop gets a numbered pin.  The line is deliberately a
    # separate concern below: limiting its route request must NEVER hide later pins.
    upcoming = stops[current_idx:]
    pins = []
    for s in upcoming:
        lat, lng = s.get("lat"), s.get("lng")
        if lat is None or lng is None:
            continue
        pins.append(
            {
                "lng": float(lng),
                "lat": float(lat),
                # friendly NAME = STREET (not house numbers), same helper as nextStop.
                "name": friendly_stop_name(s.get("address")) or "Stop",
                "order": s.get("stop_order"),
            }
        )

    # The blue line is only the leg TO THE advised stop; later pins remain visible
    # independently. Confirmed sessions use the stored Geotab master trace for this
    # cluster/day, so unpinned blocks between two route stops stay on the line. Never
    # fall back to a shortest path when that source is unavailable.
    next_waypoint = (pins[0]["lat"], pins[0]["lng"]) if pins else None
    traced = None
    if next_waypoint is not None:
        from . import street_route
        if route_cluster_id is not None and dow:
            traced = street_route.confirmed_cluster_leg(route_cluster_id, dow, (tlat, tlng), next_waypoint)
        else:
            # Compatibility seam for pre-confirmation callers only. `resolve_live_route`
            # always supplies a confirmed cluster and day, so production never routes
            # a neighbourhood snake through this shortcut-capable adapter.
            traced = street_route.advised_leg([(tlat, tlng), next_waypoint])

    # Empty trails remain explicit empty arrays: the client clears stale pellets and
    # never invents a path. `drivenStops` comes only from Geotab gear 126 Park.
    nav: dict = {
        "truck": truck,
        "stops": pins,
        "driven": driven if isinstance(driven, list) else [],
        "drivenStops": driven_stops if isinstance(driven_stops, list) else [],
    }
    if isinstance(traced, dict) and isinstance(traced.get("line"), list) and traced["line"]:
        nav["line"] = traced["line"]
        turn_waypoints = traced.get("turn_waypoints")
        if isinstance(turn_waypoints, list) and len(turn_waypoints) >= 2:
            nav["_turn_waypoints"] = turn_waypoints
    return nav


def resolve_next_stop(
    cur, truck_no: int, dow: Optional[str] = None, after_order: int = 0
) -> dict:
    """Full truck -> route -> next-stop resolution, with the REAL Master Route
    grade attached. Returns a dict with the route id and the next stop (carrying
    `grade` 1|2 + `grade_reason` audit tag), or nulls when the truck has no ranked
    route today — the app then simply shows no next-stop card, coaching still runs.

    READ-ONLY against public: the grade is computed from SELECTs over
    route_timed_stops (rate, visits, means) at sign-in — no new column, no write."""
    dow = dow or dow_name()
    # Read the truck's position ONCE (live -> log_records fallback) so route selection,
    # nearest-stop, and ETA all agree. Position-first route selection: pick the DOW
    # cluster NEAREST the live truck, not just the fullest one 24 mi away (Emery/13).
    position = read_truck_position(cur, truck_no)
    route_id = route_for_truck_dow(cur, truck_no, dow, position=position)
    if route_id is None:
        return {"dow": dow, "route_cluster_id": None, "next_stop": None}
    stop = next_stop_for_route(cur, route_id, dow, after_order=after_order)
    if stop is not None:
        bench = route_benchmark(cur, route_id, dow)
        result = grade_signals(
            exp_per_visit=stop.get("exp_per_visit"),
            visits=stop.get("visits"),
            route_mean=bench["route_mean"],
            global_mean=bench["global_mean"],
        )
        stop["grade"] = result.grade
        stop["grade_reason"] = result.reason
        # traffic-aware live ETA on the BASE stop (both modes identical, no coords out).
        # Reuse the position we already read — no duplicate Geotab call.
        _attach_live_eta(cur, stop, truck_no, position=position)
    return {"dow": dow, "route_cluster_id": route_id, "next_stop": stop}


def resolve_live_route(
    cur,
    truck_no: int,
    route_cluster_id: Optional[int] = None,
    dow: Optional[str] = None,
    *,
    frozen_plan: Optional[list[dict]] = None,
    served_orders: Optional[set[int]] = None,
    skipped_orders: Optional[set[int]] = None,
    events: Optional[list[dict]] = None,
    now_minutes: Optional[int] = None,
    session_id: Optional[str] = None,
    schema: str = 'driver_coach',
    chooser_state: Optional[dict] = None,
    reset_chooser: bool = False,
    driver_progress: Optional[dict] = None,
) -> dict:
    """Follow the truck along its ordered route and return its CURRENT state.

    This is the live-poll counterpart to resolve_next_stop: instead of always the
    first stop, it uses the truck's latest Geotab position to pick the nearest
    ordered stop it is heading to (or serving), grades that stop, and computes the
    live motion phase from Geotab speed + distance-to-that-stop. It also derives
    the §11 shift phase and the plan-strip route count from real route progress.

    Nearest-stop is the defensible progression signal here: there is no per-stop
    served flag, so the stop the truck is closest to is the one it is arriving at /
    parked at, and the next stop becomes nearest as it rolls. As the truck moves,
    the returned next-stop + phase advance on their own — no fabricated queue.

    Returns:
      { dow, route_cluster_id, next_stop (graded 1|2), phase, shift_phase,
        route_count ("N / M" | None), total_stops }

    READ-ONLY against public. Never raises for missing data: no route / no position
    degrade to safe defaults (first stop / hold DRIVING) so the caller never crashes.
    """
    # Import here to avoid any import-order coupling at module load; both are
    # READ-ONLY wiring layers over the same reference cores.
    from . import geotab, geotab_live, motion
    from .refcore import DRIVING, PARKED

    dow = dow or dow_name()

    truck_id = truck_id_for(cur, truck_no)
    # PRIMARY position: the truck's CURRENT position from Geotab DeviceStatusInfo
    # (moving-or-parked, @ now). FALL BACK to log_records (geotab.latest_position)
    # when Geotab is unconfigured/unreachable/timed-out so nothing crashes and the
    # mini's local path still works. log_records is ~16h stale AND parked-only, so
    # the live source is what actually places a moving truck in the right city.
    # Read ONCE, up front, so route selection AND nearest-stop see the same position.
    position = read_truck_position(cur, truck_no, truck_id=truck_id)
    if position is not None and truck_id and not position.get("device_id"):
        # The log-record fallback has no device id in its row shape, but this route
        # already resolved the truck's authoritative Geotab device above.
        position = {**position, "device_id": truck_id}
    # Park is transmission gear 126, not a zero-speed dwell.  Read its GPS-joined
    # transitions once per route resolution; a Geotab failure yields an empty list
    # and never fabricates a Park-at-pin state.
    driven = []
    driven_stops = []
    if position and position.get("device_id"):
        try:
            from .driven_path import driven_path
            path = driven_path(position["device_id"])
            driven = path.get("driven") or []
            driven_stops = path.get("stops") or []
        except Exception:
            driven = []
            driven_stops = []

    # Follow the caller's cluster when given (the session's stored route, itself picked
    # position-first at sign-in); otherwise select position-first here too, so a
    # cluster-less live poll picks the DOW route NEAREST the truck, not the fullest.
    route_id = route_cluster_id if route_cluster_id is not None else route_for_truck_dow(
        cur, truck_no, dow, position=position
    )
    if route_id is None:
        return {
            "dow": dow, "route_cluster_id": None, "next_stop": None,
            "phase": DRIVING, "shift_phase": "plan", "route_count": None, "total_stops": 0,
            "position": position,
        }

    # Confirmation persists this exact source snapshot. For legacy/session-less calls we
    # still resolve the ordered Master Route once, but GPS never selects an index.
    stops = frozen_plan if frozen_plan is not None else ordered_stops_for_route(cur, route_id, dow)
    total = len(stops)
    from . import school_slack
    use_chooser = frozen_plan is not None
    if total == 0 and not (use_chooser and events):
        return {"dow": dow, "route_cluster_id": route_id, "next_stop": None,
                "phase": DRIVING, "shift_phase": "plan", "route_count": None, "total_stops": 0,
                "position": position}

    from .advisor import advise_plan
    # One Pacific clock for the fallback plan and the live chooser. Callers
    # that pass now_minutes (tests, replays) are already speaking that clock.
    now = pacific_minutes_now() if now_minutes is None else now_minutes
    advice = advise_plan(stops, served_orders=served_orders or set(), skipped_orders=skipped_orders or set(),
                         events=events or [], now_minutes=now)
    if use_chooser:
        from . import eta, decision_store
        from zoneinfo import ZoneInfo
        state = chooser_state or {}
        if session_id and not reset_chooser:
            state = decision_store.load(cur, session_id, schema)
        import hashlib
        import json
        scope = hashlib.sha256(json.dumps(
            [route_id, stops, datetime.datetime.now(ZoneInfo('America/Los_Angeles')).date().isoformat()],
            sort_keys=True, default=str).encode()).hexdigest()
        if state.get('scope') != scope:
            state = {}
        import time
        deadline = time.monotonic() + 4.0
        def travel(origin, destination):
            # Include BOTH endpoints in the cache key: filler -> school is not
            # truck -> school. No straight-line or average-speed substitution.
            budget = deadline - time.monotonic()
            if budget <= 0:
                return None
            result = eta.live_eta(truck_no,
                ('school-slack', origin['lat'], origin['lng'], destination['lat'], destination['lng']),
                origin['lat'], origin['lng'], destination['lat'], destination['lng'],
                timeout_s=budget)
            return result.get('eta_min') if result else None
        try:
            advice = school_slack.choose(stops, served_orders=served_orders or set(),
                skipped_orders=skipped_orders or set(), events=events or [], now_minutes=now,
                position=position, travel=travel, previous=state)
        except ValueError:
            # Invalid operator configuration fails closed to the unchanged policy.
            advice['reason_code'] = 'eta_unavailable'
        if 'state' in advice:
            advice['state']['scope'] = scope
    stop = dict(advice["next_stop"]) if advice["next_stop"] else None
    # An explicit Jump, Back, or Start Over pins the cab cursor. It does not
    # rewrite the chooser's school latch and it does not mark other stops.
    driver_pinned = False
    if isinstance(driver_progress, dict):
        from .driver_progress import plan_stop
        pinned = plan_stop(frozen_plan if frozen_plan is not None else stops, driver_progress.get("targetOrder"))
        if pinned is not None:
            stop = dict(pinned)
            driver_pinned = True
    parked_stop = None
    if position and driven_stops:
        try:
            from .driven_path import parked_plan_stop
            parked_stop = parked_plan_stop(
                advice["plan"], driven_stops,
                now_lat=position.get("lat"), now_lng=position.get("lng"),
            )
        except Exception:
            parked_stop = None
    legacy_index = None
    # Compatibility only for callers that have not confirmed a session yet: preserve
    # the old position display. Confirmed sessions always pass frozen_plan and therefore
    # can advance solely by Done/Skip (or dwell persistence), never proximity.
    if frozen_plan is None and not served_orders and not skipped_orders and not events and position is not None:
        nearest = min(
            (s for s in stops if s.get("lat") is not None and s.get("lng") is not None),
            key=lambda s: geotab.haversine_m(position["lat"], position["lng"], s["lat"], s["lng"]),
            default=None,
        )
        if nearest is not None:
            stop = dict(nearest)
            legacy_index = next((i for i, candidate in enumerate(stops) if candidate is nearest), None)
    # The forward list is finished and the driver has not jumped back. The
    # shipped iPad follows an integer nextStop whenever the revision increased
    # and the target is null, so the chooser must not hand it an earlier stop.
    if isinstance(driver_progress, dict) and driver_progress.get("forwardExhausted") is True:
        held_target = driver_progress.get("targetOrder")
        if isinstance(held_target, bool) or not isinstance(held_target, int):
            stop = None
            driver_pinned = False
    # Record only the pin that build will post. A routine poll does not copy
    # the chooser's stop into advisedStopOrder.
    advice_persisted = False
    if use_chooser and isinstance(advice, dict) and isinstance(advice.get("state"), dict):
        from .driver_progress import merge_into_advice, shown_order, sync_client_pin
        if isinstance(driver_progress, dict):
            updated = sync_client_pin(driver_progress, shown_order(stop))
            driver_progress.clear()
            driver_progress.update(updated)
            merge_into_advice(advice, driver_progress)
        if session_id and "audit" in advice:
            from . import decision_store
            advice["audit_id"] = decision_store.append(cur, session_id, schema, advice)
            advice_persisted = True
        if chooser_state is not None:
            chooser_state.clear()
            chooser_state.update(advice["state"])
    if stop is not None and stop.get("kind") != "event":
        _grade_stop(cur, stop, route_id, dow)
        _attach_live_eta(cur, stop, truck_no, position=position)
    if stop is not None:
        stop["advice_reason"] = "Selected stop" if driver_pinned else advice["reason"]
        if use_chooser:
            stop['reason_code'] = "driver_target" if driver_pinned else advice.get('reason_code')
            stop['anchor'] = stop.get('kind') in {'school', 'event'}
            stop['due'] = stop.get('arrive') if stop['anchor'] else None
            stop['decision_audit_id'] = advice.get('audit_id')
            stop['anchor_context'] = advice.get('anchor_context')

    phase = DRIVING
    if parked_stop is not None:
        phase = PARKED
    elif truck_id and stop is not None and stop.get("kind") != "event":
        fix = geotab.latest_fix(cur, truck_id, stop.get("lat"), stop.get("lng"))
        phase = motion.phase_for_fix(fix, prior_phase=DRIVING)

    completed = len(served_orders or set()) + len(skipped_orders or set())
    shift_phase = "wrap" if (stop is None or (completed >= total and phase == "parked")) else "plan"
    route_count = f"{legacy_index + 1 if legacy_index is not None else min(completed + 1, total)} / {total}"

    # Advice may pull a time-critical school/event forward, but the frozen source list
    # remains intact. The driver sees the advised leg first, then the other remaining
    # plan entries — not a GPS-generated reroute.
    completed_orders = (served_orders or set()) | (skipped_orders or set())
    from .advisor import clock_minutes as _clock

    def _booking_open(row: dict) -> bool:
        end = _clock(row.get("end_time"))
        return end is None or now < end

    # Bookings (ONE_OFF events, RECURRING visits) stay listed until they END.
    active = [s for s in advice["plan"]
              if (_booking_open(s) if s.get("kind") in ("event", "visit")
                  else s.get("stop_order") not in completed_orders)]
    def is_advised(row: dict) -> bool:
        if not stop:
            return False
        if stop.get("kind") == "event":
            return row.get("kind") == "event" and row.get("event_id") == stop.get("event_id")
        return row.get("stop_order") == stop.get("stop_order")
    nav_stops = ([stop] if stop else []) + [s for s in active if not is_advised(s)]
    up_next = [{"name": friendly_stop_name(s.get("address")) or s.get("title") or "Next stop", "arrive": s.get("arrive")}
               for s in nav_stops[1:1 + UP_NEXT_MAX]]

    # The confirmed-cluster trace supplies both the blue snake and the geometry
    # anchors for the cab's street-named steps. A line-less master trace means no
    # turn text rather than directions from a different shortest-path calculation.
    map_nav = build_map_nav(
        truck_no, position, nav_stops, 0, route_cluster_id=route_id, dow=dow,
    )
    turns = []
    if isinstance(map_nav, dict):
        turn_waypoints = map_nav.pop("_turn_waypoints", None)
        # Maneuvers track the stored blue line. No stored trace means no
        # waypoints, and no waypoints means no steps — never a pin-to-pin guess.
        if isinstance(turn_waypoints, list) and len(turn_waypoints) >= 2:
            from .maneuvers import maneuvers_along_line
            from .config import mapbox_token
            next_order = stop.get("stop_order") if isinstance(stop, dict) else None
            turns = maneuvers_along_line(
                turn_waypoints,
                token=mapbox_token() or None,
                truck=(position["lat"], position["lng"]) if isinstance(position, dict) else None,
                route_cluster_id=route_id if isinstance(route_id, int) else None,
                dow=dow if isinstance(dow, str) else None,
                next_stop_order=next_order if isinstance(next_order, int) else None,
            )
        map_nav["driven"] = driven
        map_nav["drivenStops"] = driven_stops

    return {"dow": dow, "route_cluster_id": route_id, "next_stop": stop,
            "phase": phase, "shift_phase": shift_phase, "route_count": route_count,
            "total_stops": total, "up_next": up_next, "advice_reason": advice["reason"],
            "turns": turns, "map": map_nav,
            # Server-internal Park context.  build_route_payload exposes only the
            # resolved Here pin, never gear data or a coaching signal.
            "parked_stop": parked_stop, "driven_stops": driven_stops,
            "match_plan": advice["plan"],
            "plan_source": (stops[0].get("plan_source") if stops and isinstance(stops[0], dict) else None) or "algorithm",
            # Server-internal live fix (speed, fix_age_s). Not copied onto the wire.
            "position": position,
            # The poll already wrote advisedStopOrder for this next_stop.
            "advice_persisted": advice_persisted}
