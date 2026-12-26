import datetime
import logging
import tempfile
from collections import Counter, defaultdict
from enum import IntEnum
from itertools import pairwise

import gtfs_kit
import numpy as np
import pandas as pd
import shapely
import shapely.ops as so
from django.contrib.gis.geos import GEOSGeometry
from django.db import connection, transaction
from django.db.models import Exists, Max, Min, OuterRef, Q, Subquery
from django.utils import timezone
from django.utils.dateparse import parse_duration
from shapely.errors import EmptyPartError

from busstops.models import Operator, Service, StopPoint
from vehicles.models import VehicleJourney

from .models import (
    Calendar,
    CalendarDate,
    Note,
    Route,
    RouteLink,
    StopTime,
    Trip,
    TripNote,
)

logger = logging.getLogger(__name__)


class RouteType(IntEnum):
    tram = 0
    metro = 1
    rail = 2
    bus = 3
    ferry = 4
    cable_car = 6
    coach = 200
    air = 1100


MODES = {
    RouteType.tram: "tram",
    RouteType.metro: "metro",
    RouteType.rail: "rail",
    RouteType.bus: "bus",
    RouteType.ferry: "ferry",
    RouteType.cable_car: "cable car",
    RouteType.coach: "coach",
    RouteType.air: "air",
}


def get_calendars(feed, source) -> dict:
    if feed.calendar is not None:
        calendars = {
            row.service_id: Calendar(
                mon=row.monday,
                tue=row.tuesday,
                wed=row.wednesday,
                thu=row.thursday,
                fri=row.friday,
                sat=row.saturday,
                sun=row.sunday,
                start_date=row.start_date,
                end_date=row.end_date,
                source=source,
            )
            for row in feed.calendar.itertuples()
        }
    else:
        calendars = {}

    calendar_dates = []

    if feed.calendar_dates is not None:
        for row in feed.calendar_dates.itertuples():
            operation = row.exception_type == 1
            # 1: operates, 2: does not operate

            if (calendar := calendars.get(row.service_id)) is None:
                calendar = Calendar(
                    start_date=row.date,  # dummy date
                    source=source,
                )
                calendars[row.service_id] = calendar
            calendar_dates.append(
                CalendarDate(
                    calendar=calendar,
                    start_date=row.date,
                    end_date=row.date,
                    operation=operation,
                    special=operation,  # additional date of operation
                )
            )

    Calendar.objects.bulk_create(calendars.values())
    CalendarDate.objects.bulk_create(calendar_dates)

    return calendars


def get_first_and_last_stop_times(
    stop_times: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    sorted_stop_times = stop_times.sort_values(["trip_id", "stop_sequence"])
    first_stop_times = sorted_stop_times.drop_duplicates(
        "trip_id", keep="first"
    ).set_index("trip_id")
    last_stop_times = sorted_stop_times.drop_duplicates(
        "trip_id", keep="last"
    ).set_index("trip_id")
    return sorted_stop_times, first_stop_times, last_stop_times


def get_arrival_and_departure(arrival, departure, is_last: bool):
    """Mirror import_transxchange.py: only store an arrival time if it
    differs from the departure time, and don't store a departure time for a
    trip's last stop, since it doesn't depart from there.
    """
    if arrival == departure:
        arrival = None
    if is_last and arrival is None:
        arrival = departure
        departure = None
    return arrival, departure

    """An optional GTFS column may be missing entirely, or be NaN for a row"""


def get_str(row, attr: str, default=""):
    value = getattr(row, attr, None)
    if type(value) is str and value:
        return value
    return default


def get_seconds(time) -> int | None:
    return int(parse_duration(time).total_seconds()) if time is not None else None


def set_stop_time_defaults(feed: gtfs_kit.feed.Feed) -> None:
    defaults = {"pickup_type": 0, "drop_off_type": 0, "timepoint": 1}
    for column, default in defaults.items():
        if column not in feed.stop_times.columns:
            feed.stop_times[column] = default
    feed.stop_times = feed.stop_times.fillna(defaults)


def get_pick_up_and_set_down(row) -> tuple:
    pick_up = None
    match row.pickup_type:
        case 0:  # Regularly scheduled pickup
            pick_up = True
        case 1:  # "No pickup available"
            pick_up = False

    set_down = None
    match row.drop_off_type:
        case 0:  # Regularly scheduled drop off
            set_down = True
        case 1:  # "No drop off available"
            set_down = False

    return pick_up, set_down


def set_trip_times(
    trips: dict,
    first_stop_times: pd.DataFrame,
    last_stop_times: pd.DataFrame,
    stops: dict,
) -> list:
    """For each trip, work out its start time (the first stop's departure
    time), end time (the last stop's arrival time) and destination, using
    stop_times.txt. Trips with no stop times are set to None, and their ids
    are returned so callers can log a warning with their own logger.
    """
    missing_trip_ids = []
    for trip_id, trip in trips.items():
        start = first_stop_times.departure_time.get(trip_id)
        end = last_stop_times.arrival_time.get(trip_id)
        if pd.isna(start) or pd.isna(end):
            trips[trip_id] = None
            missing_trip_ids.append(trip_id)
        else:
            trip.start = start
            trip.end = end
            trip.destination = stops.get(last_stop_times.stop_id.get(trip_id))
    return missing_trip_ids


def copy_stop_times(
    feed: gtfs_kit.feed.Feed, trips: dict, last_stop_times: pd.DataFrame
) -> None:
    set_stop_time_defaults(feed)

    with (
        connection.cursor() as cursor,
        cursor.copy(
            "COPY bustimes_stoptime (stop_id, arrival, departure, sequence, trip_id, timing_point, pick_up, set_down) FROM STDIN"
        ) as copy,
    ):
        for row in feed.stop_times.itertuples():
            trip = trips[row.trip_id]
            if trip is None:
                continue

            pick_up, set_down = get_pick_up_and_set_down(row)

            is_last = row.stop_sequence == last_stop_times.stop_sequence.get(
                row.trip_id
            )
            arrival, departure = get_arrival_and_departure(
                row.arrival_time, row.departure_time, is_last
            )

            copy.write_row(
                (
                    row.stop_id,
                    get_seconds(arrival),
                    get_seconds(departure),
                    row.stop_sequence,
                    trip.pk,
                    bool(row.timepoint),
                    pick_up,
                    set_down,
                )
            )


def is_straight(coords) -> bool:
    # just two points, or one long (> ~5km) segment that's most of the length
    if len(coords) <= 2:
        return True
    lengths = np.hypot(*np.diff(coords, axis=0).T)
    return lengths.max() > max(0.05, 0.9 * lengths.sum())


def get_end_dist(geometry, start_dist: float, point) -> float | None:
    end_dist = geometry.project(point)
    if end_dist >= start_dist:
        return end_dist
    # nearest bit is behind - the route must use the same road more than once (loop
    # or out-and-back), so look further along
    ahead = so.substring(geometry, start_dist, geometry.length)
    if type(ahead) is so.LineString:
        end_dist = start_dist + ahead.project(point)
        if point.distance(geometry.interpolate(end_dist)) < 0.0005:  # ~50m
            return end_dist


def get_passes(geometry, point, after: float) -> list[float]:
    """distances along geometry (after `after`) of each time it passes near point"""
    coords = shapely.get_coordinates(geometry)
    lengths = np.concatenate(([0], np.cumsum(np.hypot(*np.diff(coords, axis=0).T))))
    i0 = max(np.searchsorted(lengths, after, side="right") - 1, 0)
    segments = shapely.linestrings(np.stack((coords[i0:-1], coords[i0 + 1 :]), axis=1))
    distances = shapely.distance(segments, point)
    if not len(distances):
        return []
    near = distances <= distances.min() + 0.0005  # ~50m
    # a run of nearby segments is one pass
    starts = np.flatnonzero(near & ~np.concatenate(([False], near[:-1])))
    ends = np.flatnonzero(near & ~np.concatenate((near[1:], [False])))
    passes = []
    for start, end in zip(starts, ends):
        i = start + distances[start : end + 1].argmin()
        distance = lengths[i0 + i] + segments[i].project(point)
        if distance >= after:
            passes.append(distance)
    return passes


def is_implausible(point_a, point_b, distance: float, seconds: int | None) -> bool:
    """much further than the crow flies, and too fast for the timetable"""
    if seconds is None or distance < 3 * max(point_a.distance(point_b), 0.001):
        return False
    km_per_degree = 111.2 * np.cos(np.radians(point_a.y))
    return seconds <= 0 or distance * km_per_degree / seconds * 3600 > 60  # km/h


def do_route_links(
    feed: gtfs_kit.feed.Feed,
    source,
    routes: dict,
    stops: dict,
    stop_codes: dict | None = None,
):
    try:
        trips = feed.get_trips(as_gdf=True).drop_duplicates("shape_id")
    except ValueError:
        return

    existing_route_links = {
        (rl.service_id, rl.from_stop_id, rl.to_stop_id): rl
        for rl in RouteLink.objects.filter(service__source=source)
    }
    overridden = {key for key, rl in existing_route_links.items() if rl.override}
    route_links = {}

    stop_times = feed.stop_times[feed.stop_times.trip_id.isin(trips.trip_id)]
    stop_times_by_trip = dict(tuple(stop_times.groupby("trip_id", sort=False)))

    for trip in trips.itertuples():
        if trip.geometry is None:
            continue

        service = routes[trip.route_id].service_id

        trip_stop_times = stop_times_by_trip.get(trip.trip_id)
        if trip_stop_times is None:
            continue

        start_dist = None
        prev_dist = 0

        for a, b in pairwise(trip_stop_times.itertuples()):
            from_stop_id = (
                stop_codes.get(a.stop_id, a.stop_id) if stop_codes else a.stop_id
            )
            to_stop_id = (
                stop_codes.get(b.stop_id, b.stop_id) if stop_codes else b.stop_id
            )
            key = (service, from_stop_id, to_stop_id)

            if key in route_links or key in overridden:
                start_dist = None
                continue

            stop_a = stops[a.stop_id]
            point_a = so.Point(stop_a.stop_lon, stop_a.stop_lat)
            fresh = start_dist is None
            if fresh:
                start_dist = trip.geometry.project(point_a)
            stop_b = stops[b.stop_id]
            point_b = so.Point(stop_b.stop_lon, stop_b.stop_lat)
            end_dist = get_end_dist(trip.geometry, start_dist, point_b)
            if fresh and end_dist is None:
                # a loop - we might have picked the end of it instead of the start
                for start_dist in get_passes(trip.geometry, point_a, prev_dist):
                    end_dist = get_end_dist(trip.geometry, start_dist, point_b)
                    if end_dist is not None:
                        break

            seconds = None
            if type(a.departure_time) is str and type(b.arrival_time) is str:
                departure = parse_duration(a.departure_time.strip())
                arrival = parse_duration(b.arrival_time.strip())
                if departure is not None and arrival is not None:
                    seconds = (arrival - departure).total_seconds()
            if end_dist is not None and is_implausible(
                point_a, point_b, end_dist - start_dist, seconds
            ):
                # the route passes a stop more than once, and we've picked the wrong time
                starts = (
                    get_passes(trip.geometry, point_a, prev_dist)
                    if fresh
                    else [start_dist]
                )
                end_dist = None
                for start in starts:
                    end_dist = next(
                        (
                            end
                            for end in get_passes(trip.geometry, point_b, start)
                            if not is_implausible(
                                point_a, point_b, end - start, seconds
                            )
                        ),
                        None,
                    )
                    if end_dist is not None:
                        start_dist = start
                        break

            # skip if either stop is too far from the route geometry (~1km at UK latitudes)
            projected_a = trip.geometry.interpolate(start_dist)
            if (
                end_dist is None
                or point_a.distance(projected_a) > 0.01
                or point_b.distance(trip.geometry.interpolate(end_dist)) > 0.01
            ):
                start_dist = None
                continue

            geom = so.substring(trip.geometry, start_dist, end_dist)
            if type(geom) is so.LineString and not is_straight(geom.coords):
                if key in existing_route_links:
                    rl = existing_route_links[key]
                else:
                    rl = RouteLink(
                        service_id=key[0],
                        from_stop_id=key[1],
                        to_stop_id=key[2],
                    )
                rl.geometry = geom.wkt
                route_links[key] = rl

            start_dist = prev_dist = end_dist

    RouteLink.objects.filter(
        id__in=[
            rl.id
            for key, rl in existing_route_links.items()
            if key not in route_links
            and not rl.override
            and is_straight(rl.geometry.coords)
        ]
    ).delete()
    RouteLink.objects.bulk_update(
        [rl for rl in route_links.values() if rl.id], fields=["geometry"]
    )
    RouteLink.objects.bulk_create([rl for rl in route_links.values() if not rl.id])


def do_stops(feed: gtfs_kit.feed.Feed, source) -> dict:
    stops = {
        row.stop_id: StopPoint(
            atco_code=row.stop_id,
            naptan_code=get_str(row, "stop_code", default=None),
            common_name=row.stop_name[:48],
            latlong=GEOSGeometry(f"POINT({row.stop_lon} {row.stop_lat})"),
            active=True,
            source=source,
        )
        for row in feed.stops.itertuples()
    }

    existing_stops = StopPoint.objects.in_bulk(stops)
    stops_to_create = [
        stop for stop_id, stop in stops.items() if stop_id not in existing_stops
    ]
    StopPoint.objects.bulk_create(stops_to_create)

    return StopPoint.objects.in_bulk(stops)


def get_operators(feed: gtfs_kit.feed.Feed) -> dict:
    operators = {}
    for row in feed.agency.itertuples():
        operator, _ = Operator.objects.get_or_create(
            noc=get_str(row, "agency_noc", default=row.agency_id),
            defaults={
                "name": row.agency_name,
                "url": get_str(row, "agency_url"),
                "phone": get_str(row, "agency_phone"),
                "email": get_str(row, "agency_email"),
            },
        )
        operators[row.agency_id] = operator
    return operators


def clear_useless_blocks(trips: list) -> None:
    """a block with only one trip is"""
    counts = Counter(trip.block for trip in trips if trip.block)
    for trip in trips:
        if trip.block and counts[trip.block] == 1:
            trip.block = None


def strip_common_block_prefixes(trips: list) -> None:
    """in Irish feeds, trip "6088_1" has block "6088_7778195_9001001" -
    remove the "6088_7778195_" if all of the operator's blocks have the same
    "7778195", and the date ranges of different "6088"s don't overlap
    (timetable changes)"""
    calendar_ids = defaultdict(lambda: defaultdict(set))
    for trip in trips:
        if trip.block:
            parts = trip.block.split("_", 2)
            if (
                len(parts) == 3
                and parts[2]
                and parts[0] == trip.ticket_machine_code.split("_", 1)[0]
            ):
                prefix = (parts[0], parts[1])
            else:
                prefix = None
            calendar_ids[trip.operator_id][prefix].add(trip.calendar_id)

    date_ranges = {}
    for calendar_id, start, end, extra_start, extra_end in (
        Calendar.objects.filter(
            id__in={
                calendar_id
                for prefixes in calendar_ids.values()
                for ids in prefixes.values()
                for calendar_id in ids
            }
        )
        .annotate(
            extra_start=Min(
                "calendardate__start_date", filter=Q(calendardate__operation=True)
            ),
            extra_end=Max(
                "calendardate__end_date", filter=Q(calendardate__operation=True)
            ),
        )
        .values_list("id", "start_date", "end_date", "extra_start", "extra_end")
    ):
        date_ranges[calendar_id] = (
            min(start, extra_start or start),
            max(end, extra_end or end) if end else datetime.date.max,
        )

    operators = set()
    for operator_id, prefixes in calendar_ids.items():
        if None in prefixes or len({middle for _, middle in prefixes}) != 1:
            continue
        spans = sorted(
            (
                min(date_ranges[calendar_id][0] for calendar_id in ids),
                max(date_ranges[calendar_id][1] for calendar_id in ids),
            )
            for ids in prefixes.values()
        )
        if all(a[1] < b[0] for a, b in pairwise(spans)):
            operators.add(operator_id)

    for trip in trips:
        if trip.block and trip.operator_id in operators:
            trip.block = trip.block.split("_", 2)[2]


def save_trips(trip_objs: list, fields: list, batch_size: int = 1000) -> list:
    """Bulk create new Trips (those with no id) and bulk update existing ones
    (reused from a previous import, so foreign keys elsewhere don't get
    orphaned by every reimport). Returns the existing ones, so callers can
    clear out their now-stale StopTimes before recreating them.
    """
    new_trips = [trip for trip in trip_objs if trip.id is None]
    existing_trips = [trip for trip in trip_objs if trip.id is not None]

    Trip.objects.bulk_create(new_trips, batch_size=batch_size)
    Trip.objects.bulk_update(existing_trips, fields=fields, batch_size=batch_size)

    return existing_trips


def remove_old_trips(trips) -> None:
    """Delete trips no longer in the feed, except ones a vehicle journey refers
    to, which are detached from their route instead (like import_transxchange)
    """
    tracked = Exists(VehicleJourney.objects.filter(trip=OuterRef("pk")))
    logger.info(trips.filter(tracked).update(route=None))
    logger.info(trips.filter(~tracked).delete())


def set_route_start_dates(source) -> None:
    source.route_set.update(
        start_date=Subquery(
            Route.objects.filter(pk=OuterRef("pk"))
            .annotate(min_date=Min("trip__calendar__start_date"))
            .values("min_date")[:1]
        )
    )


def finish_gtfs_import(
    source, operator, routes: list, trip_objs: list, update_geometry: bool = False
) -> None:
    """Common cleanup once a GTFS import's routes, trips and stop times have
    been saved: refresh affected services' stop usages and search vectors,
    remove routes/trips that weren't in this import, mark the operator's
    other services as not current, and work out each route's start date.
    """
    for service in source.service_set.filter(current=True):
        service.do_stop_usages()
        service.update_search_vector()
        if update_geometry:
            service.update_geometry()

    remove_old_trips(
        Trip.objects.filter(route__source=source).exclude(
            id__in=[trip.id for trip in trip_objs]
        )
    )
    logger.info(
        source.route_set.exclude(id__in=[route.id for route in routes]).delete()
    )
    logger.info(
        operator.service_set.filter(current=True, route__isnull=True).update(
            current=False
        )
    )

    set_route_start_dates(source)


def handle_gtfs_upload(import_task, note=None):
    source = import_task.source
    file = import_task.file

    with tempfile.NamedTemporaryFile(suffix=".zip") as temp_file:
        for chunk in file.chunks():
            temp_file.write(chunk)
        temp_file.flush()

        feed = gtfs_kit.read_feed(temp_file.name, dist_units="km")

    with transaction.atomic():
        if note:
            note = Note.objects.get_or_create(code="", text=note)[0]

        calendars = get_calendars(feed, source)
        operators = get_operators(feed)
        stops = do_stops(feed, source)

        existing_routes = {route.code: route for route in source.route_set.all()}

        routes = {}
        route_operators = {}

        for row in feed.routes.itertuples():
            line_name = get_str(row, "route_short_name")
            description = get_str(row, "route_long_name")

            if row.route_id in existing_routes:
                route = existing_routes[row.route_id]
            else:
                route = Route(code=row.route_id, source=source)

            if not (service := route.service):
                service = Service()
                route.service = service

            service.line_name = line_name
            service.source = source
            route.line_name = line_name
            service.description = route.description = description
            service.current = True
            if row.route_type in MODES:
                service.mode = MODES[row.route_type]

            service.save()
            route.save()

            operator = operators.get(get_str(row, "agency_id"))
            if operator is None and len(operators) == 1:
                # agency_id is optional if there's only one agency
                operator = next(iter(operators.values()))
            if operator:
                service.operator.add(operator)

            routes[row.route_id] = route
            route_operators[row.route_id] = operator

        # reuse existing trip ids where possible, so foreign keys elsewhere
        # (e.g. vehicle journeys) don't get orphaned by every re-upload
        existing_trip_ids = dict(
            Trip.objects.filter(route__source=source)
            .order_by("id")
            .values_list("ticket_machine_code", "id")
        )

        trips = {}

        for row in feed.trips.itertuples():
            route = routes[row.route_id]
            trip = Trip(
                route=route,
                calendar=calendars[row.service_id],
                inbound=getattr(row, "direction_id", None) == 1,
                headsign=get_str(row, "trip_headsign"),
                ticket_machine_code=row.trip_id,
                block=get_str(row, "block_id", None),
                operator=route_operators[row.route_id],
            )
            if row.trip_id in existing_trip_ids:
                trip.id = existing_trip_ids[row.trip_id]
            trips[row.trip_id] = trip

        # use stop_times.txt to work out trips' start times, end times and destinations
        _, first_stop_times, last_stop_times = get_first_and_last_stop_times(
            feed.stop_times
        )
        for trip_id in set_trip_times(trips, first_stop_times, last_stop_times, stops):
            logger.warning(f"trip {trip_id} has no stop times")

        trip_objs = [trip for trip in trips.values() if trip is not None]
        clear_useless_blocks(trip_objs)
        existing_trips = save_trips(
            trip_objs,
            fields=[
                "route",
                "calendar",
                "inbound",
                "headsign",
                "ticket_machine_code",
                "block",
                "operator",
                "start",
                "end",
                "destination",
            ],
        )
        # clear out old stop times and notes for reused trips, they'll be recreated below
        StopTime.objects.filter(trip__in=existing_trips).delete()
        TripNote.objects.filter(trip__in=existing_trips).delete()

        set_stop_time_defaults(feed)

        stop_times = []

        for row in feed.stop_times.itertuples():
            trip = trips[row.trip_id]
            if trip is None:
                continue

            pick_up, set_down = get_pick_up_and_set_down(row)

            is_last = row.stop_sequence == last_stop_times.stop_sequence.get(
                row.trip_id
            )
            arrival_time, departure_time = get_arrival_and_departure(
                row.arrival_time, row.departure_time, is_last
            )

            stop_times.append(
                StopTime(
                    trip=trip,
                    stop=stops.get(row.stop_id),
                    arrival=arrival_time,
                    departure=departure_time,
                    sequence=row.stop_sequence,
                    timing_point=bool(row.timepoint),
                    pick_up=pick_up,
                    set_down=set_down,
                )
            )

        StopTime.objects.bulk_create(stop_times, batch_size=1000)

        kept_trip_ids = {trip.pk for trip in trips.values() if trip}

        # remove trips that used to belong to these routes but weren't in this upload
        Trip.objects.filter(route__in=routes.values()).exclude(
            id__in=kept_trip_ids
        ).delete()

        if note:
            TripNote.objects.bulk_create(
                [TripNote(trip_id=trip_id, note=note) for trip_id in kept_trip_ids],
                ignore_conflicts=True,
            )

        services = Service.objects.filter(
            id__in={route.service_id for route in routes.values()}
        )
        for service in services:
            service.do_stop_usages()
            service.update_search_vector()
            service.update_geometry()

        do_geometries_and_route_links(feed, source, routes, services)

        set_route_start_dates(source)

    import_task.finished_at = timezone.now()
    import_task.services = len(services)
    import_task.routes = len(routes)
    import_task.trips = len(kept_trip_ids)
    import_task.save(update_fields=["finished_at", "services", "routes", "trips"])


def do_geometries_and_route_links(
    feed: gtfs_kit.feed.Feed, source, routes: dict, services
) -> None:
    """If the feed has shapes.txt, use it for detailed service geometries
    (instead of just the bounding box of the stops) and route links
    """
    try:
        routes_gdf = feed.get_routes(as_gdf=True)
    except (AttributeError, EmptyPartError, ValueError):
        return

    geometries = {}
    for row in routes_gdf.itertuples():
        if row.geometry and row.route_id in routes:
            geometries.setdefault(routes[row.route_id].service_id, []).append(
                row.geometry
            )

    for service in services:
        if service.id in geometries:
            service.geometry = so.unary_union(geometries[service.id]).wkt
            service.save(update_fields=["geometry"])

    feed_stops = {row.stop_id: row for row in feed.stops.itertuples()}
    do_route_links(feed, source, routes, feed_stops)
