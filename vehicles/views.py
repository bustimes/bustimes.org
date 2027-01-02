import asyncio
import contextlib
import datetime
import logging
import random
import subprocess
from collections import Counter, defaultdict
from http import HTTPStatus
from itertools import groupby, pairwise
from urllib.parse import parse_qsl, unquote

import xmltodict
from django.conf import settings
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.models import Permission
from django.contrib.gis.geos import GEOSException, MultiPoint, Point
from django.core.cache import cache
from django.core.exceptions import BadRequest, PermissionDenied
from django.core.paginator import Paginator
from django.db import (
    IntegrityError,
    OperationalError,
    connection,
    connections,
    router,
    transaction,
)
from django.db.models import Case, Count, F, OuterRef, Prefetch, Q, Value, When
from django.db.models.aggregates import StringAgg
from django.db.models.functions import Coalesce, Now
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    StreamingHttpResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import (
    get_conditional_response,
    patch_cache_control,
    set_response_etag,
)
from django.utils.decorators import method_decorator
from django.views.decorators.cache import cache_control
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST, require_safe
from django.views.generic.detail import DetailView
from django_msgspec.http import JsonResponse
from haversine import haversine
from msgspec.json import decode
from redis.exceptions import ConnectionError
from requests import RequestException
from sql_util.utils import Exists, SubqueryMax, SubqueryMin

from accounts.models import User
from buses.utils import format_json
from busstops.models import (
    SERVICE_ORDER_REGEX,
    Operator,
    OperatorGroup,
    Service,
)
from busstops.utils import Crumb, get_bounding_box
from bustimes.models import (
    BANK_HOLIDAY_GROUPS,
    BankHolidayDate,
    Calendar,
    Garage,
    PositioningLink,
    Route,
    Trip,
)
from bustimes.utils import (
    get_active_calendar_ids,
    get_active_route_ids,
    set_positioning_links,
)
from departures.gtfsr import get_trip_updates
from photos.forms import PhotoForm
from photos.utils import WrongLicense, add_flickr_photo, add_uploaded_photo
from tfl.models import Journey as TflJourney

from . import filters, forms
from .management.commands import import_bod_avl
from .models import (
    Livery,
    PrivacyZone,
    SiriSubscription,
    Vehicle,
    VehicleJourney,
    VehicleLocationHistory,
    VehicleRevision,
    VehicleRevisionFeature,
    get_text_colour,
)
from .stream import broadcaster
from .tasks import queue_siri_post
from .utils import (
    CHANNEL_GROUP_PREFIX,
    apply_revision,
    get_revision,
    redis_client,
)

logger = logging.getLogger(__name__)


def get_redirect_view(*args, **kwargs):
    def redirect_view(request):
        return redirect(*args, **kwargs)

    return redirect_view


@require_safe
def map(request):
    if request.headers.get("cf_ipcountry") == "IE":
        coords = (53.45, -7.5)
    else:
        coords = (54, -2.9)
    initial_view_state = {"latitude": coords[0], "longitude": coords[1], "zoom": 5}
    return render(request, "map.html", {"initial_view_state": initial_view_state})


@require_safe
def vehicles(request):
    """index of recently AVL-enabled operators, etc"""

    operators = Operator.objects.filter(
        Exists("vehicle", filter=Q(withdrawn=False))
    ).only("name", "slug")

    new_operators = operators.annotate(
        min=SubqueryMin("vehicle__id"),
    ).order_by("-min")[:36]

    operator_journeys = VehicleJourney.objects.filter(
        latest_vehicle__operator=OuterRef("noc")
    )

    day_ago = timezone.now() - datetime.timedelta(days=1)
    status = (
        operators.filter(
            Exists(operator_journeys),
            ~Exists(operator_journeys.filter(datetime__gte=day_ago)),
        )
        .annotate(
            last_seen=SubqueryMax("vehicle__latest_journey__datetime"),
        )
        .order_by("-last_seen")
    )

    return render(
        request,
        "vehicles.html",
        {
            "status": list(status),
            "new_operators": list(new_operators),
            "operators": list(operators),
        },
    )


@cache_control(max_age=3600)
def liveries_css(request, version=0):
    styles = []
    liveries = Livery.objects.filter(published=True).order_by("left_css")
    for _, livery_group in groupby(liveries, lambda livery: livery.right_css):
        livery_group = list(livery_group)
        styles += livery_group[0].get_styles([livery.id for livery in livery_group])
    styles = "".join(styles)
    try:
        completed_process = subprocess.run(
            ["lightningcss", "--minify"],
            input=styles.encode(),
            capture_output=True,
            check=True,
        )
    except subprocess.CalledProcessError:
        pass
    else:
        styles = completed_process.stdout
    return HttpResponse(styles, content_type="text/css")


features_string_agg = StringAgg(
    "features__name", Value(", "), order_by=["features__name"], default=""
)


def get_vehicle_order(vehicle) -> tuple[str, int, str]:
    if vehicle.notes == "Spare ticket machine":
        return ("", vehicle.fleet_number or 99999, vehicle.code)

    if vehicle.fleet_number:
        return ("", vehicle.fleet_number)

    # age-based ordering
    if not vehicle.fleet_code and len(reg := vehicle.reg) == 7 and reg[-3:].isalpha():
        if reg[:2].isalpha() and reg[2:4].isdigit():
            year = int(reg[2:4])
            if year > 50:
                return ("Z", (year - 50) * 2 + 1, "")  # year 64 (september 2014) - 29
            return ("Z", year * 2, "")  # year 14 (march 2014) - 28

        if reg[1:4].isdigit():
            return reg[0], int(reg[1:4]), reg[-3:]

    prefix, number, suffix = SERVICE_ORDER_REGEX.match(
        vehicle.fleet_code or vehicle.code
    ).groups()
    number = int(number) if number else 0
    if " " in prefix:  # McGill's
        return (suffix, number, prefix)
    return (prefix, number, suffix)


@require_safe
def operator_vehicles(request, slug=None, group_slug=None):
    """fleet list"""

    operators = Operator.objects.select_related("region", "group")
    if group_slug:
        try:
            group = OperatorGroup.objects.get(slug=group_slug)
        except OperatorGroup.DoesNotExist:
            # cool URIs don't change
            group = get_object_or_404(OperatorGroup, name=group_slug)
        operators = group.operator_set.in_bulk()
        vehicles = Vehicle.objects.filter(operator__group=group)
    elif slug:
        group = None
        try:
            operator = operators.get(slug=slug.lower())
        except Operator.DoesNotExist:
            operator = get_object_or_404(
                operators, operatorcode__code=slug, operatorcode__source__name="slug"
            )
        vehicles = operator.vehicle_set

    if "withdrawn" not in request.GET:
        vehicles = vehicles.filter(withdrawn=False)

    vehicles = vehicles.order_by("fleet_number", "fleet_code", "reg", "code")

    if group_slug:
        context = {"object": group}
    else:
        vehicles = vehicles.annotate(feature_names=features_string_agg)
        vehicles = vehicles.annotate(
            pending_edits=Exists("vehiclerevision", filter=Q(pending=True))
        )
        vehicles = vehicles.select_related("latest_journey")

        context = {
            "object": operator,
            "breadcrumb": [operator.group or operator.region, operator],
        }

    vehicles = vehicles.annotate(
        livery_name=F("livery__name"),
        show_livery_name=F("livery__show_name"),
        vehicle_type_name=F("vehicle_type__name"),
        garage_name=Case(
            When(garage__name="", then="garage__code"),
            default="garage__name",
        ),
    )

    if not vehicles:
        if not group:
            alternative = (
                Operator.objects.filter(
                    operatorcode__code=operator.slug,
                    operatorcode__source__name="slug",
                )
                .only("slug")
                .first()
            )
            if alternative:
                return redirect("operator_vehicles", alternative.slug)
        raise Http404

    vehicles = sorted(vehicles, key=get_vehicle_order)
    if not group and operator.noc in settings.ALLOW_VEHICLE_NOTES_OPERATORS:
        vehicles = sorted(vehicles, key=lambda v: v.notes)

    if group:
        paginator = Paginator(vehicles, 1000)
        page = request.GET.get("page")
        vehicles = paginator.get_page(page)

        for v in vehicles:
            v.operator = operators[v.operator_id]
            v.operator_name = v.operator.name.removeprefix(f"{group} ")

        context["paginator"] = paginator
    else:
        paginator = None

        context["features_column"] = any(vehicle.feature_names for vehicle in vehicles)

    columns = {key for vehicle in vehicles if vehicle.data for key in vehicle.data}
    for vehicle in vehicles:
        vehicle.column_values = [
            vehicle.data and vehicle.data_get(key) or "" for key in columns
        ]
    context["columns"] = columns

    if not group:
        now = timezone.localtime()

        # midnight or 12 hours ago, whichever happened first
        if now.hour >= 12:
            today = now - datetime.timedelta(hours=now.hour, minutes=now.minute)
            today = today.replace(second=0, microsecond=0)
        else:
            today = now - datetime.timedelta(hours=12)

        context["today"] = today

        for vehicle in vehicles:
            if vehicle.latest_journey:
                when = vehicle.latest_journey.datetime
                vehicle.last_seen = {
                    "service": vehicle.latest_journey.route_name,
                    "when": when,
                    "today": when >= today,
                }

        context["map"] = any(
            hasattr(vehicle, "last_seen") and vehicle.last_seen["today"]
            for vehicle in vehicles
        )

    garage_names = {vehicle.garage_name for vehicle in vehicles if vehicle.garage_name}

    context = {
        **context,
        "parent": group,
        "vehicles": vehicles,
        "branding_column": any(vehicle.branding for vehicle in vehicles),
        "name_column": any(vehicle.name for vehicle in vehicles),
        "notes_column": any(
            vehicle.notes and not vehicle.is_spare_ticket_machine()
            for vehicle in vehicles
        ),
        "garage_column": len(garage_names) > 1,
    }

    return render(request, "operator_vehicles.html", context)


@require_safe
def operator_map(request, slug):
    operator = get_object_or_404(Operator, slug=slug)

    return render(
        request,
        "operator_map.html",
        {
            "object": operator,
            "operator": operator,
            "operator_data": {
                "noc": operator.noc,
                "slug": operator.slug,
                "name": operator.name,
            },
        },
    )


def operator_debug(request, slug):
    operator = get_object_or_404(Operator, slug=slug)

    services = list(
        operator.service_set.with_line_names()
        .order_by("line_names")
        .filter(current=True)
    )

    # number of scheduled journeys per service per day
    form = forms.DateForm(request.GET)
    if form.is_valid():
        start = form.cleaned_data["date"]
    else:
        start = timezone.localdate()
    dates = [start + datetime.timedelta(days=i) for i in range(16)]
    routes = list(
        Route.objects.filter(
            Q(end_date=None) | Q(end_date__gte=start),
            Q(start_date=None) | Q(start_date__lte=dates[-1]),
            service__in=[service.id for service in services],
        )
        .with_service_modified_at()
        .annotate(region_id=F("service__region_id"))
    )
    scotland = any(route.region_id == "S" for route in routes)
    trip_counts = list(
        Trip.objects.filter(route__in=routes, calendar__isnull=False)
        .values_list("route__service", "route", "calendar")
        .annotate(Count("id"))
    )
    calendar_ids = list({calendar_id for _, _, calendar_id, _ in trip_counts})
    journeys = {service.id: Counter() for service in services}
    with transaction.atomic(), connection.cursor() as cursor:
        # with lots of calendars, the query planner's estimates trigger JIT compilation,
        # which takes ~80% of the time
        cursor.execute("SET LOCAL jit = off")
        for date in dates:
            route_ids = set(get_active_route_ids(routes, date))
            active_calendar_ids = set(
                get_active_calendar_ids(routes, date, scotland, calendar_ids)
            )
            for service_id, route_id, calendar_id, count in trip_counts:
                if route_id in route_ids and calendar_id in active_calendar_ids:
                    journeys[service_id][date] += count
    bank_holiday_dates = BankHolidayDate.objects.filter(date__in=dates)
    other_region = bank_holiday_dates.exclude(scotland=None).exclude(scotland=scotland)
    bank_holidays = dict(
        bank_holiday_dates.exclude(bank_holiday__name__in=BANK_HOLIDAY_GROUPS)
        .exclude(date__in=other_region.values("date"))
        .values_list("date", "bank_holiday__name")
    )
    for service in services:
        service.journeys = [
            (date, journeys[service.id][date], date in bank_holidays) for date in dates
        ]

    return render(
        request,
        "operator_debug.html",
        {
            "object": operator,
            "breadcrumb": [operator],
            "services": services,
            "dates": [(date, bank_holidays.get(date)) for date in dates],
            "totals": [
                (sum(journeys[s.id][date] for s in services), date in bank_holidays)
                for date in dates
            ],
        },
    )


def respond_conditionally(request, response):
    if not response.has_header("ETag"):
        set_response_etag(response)

    etag = response.get("ETag")
    return get_conditional_response(
        request,
        etag=etag,
        response=response,
    )


def get_vehicle_locations(
    *,
    vehicle_ids=None,
    service_ids=None,
    operator_ids=None,
):
    """Fetch live vehicle locations from Redis (and enrich with cached/db journey info).

    Provide exactly one of vehicle_ids, service_ids, or operator_ids.
    """
    set_names = None
    if service_ids:
        set_names = [f"service{service_id}vehicles" for service_id in service_ids]
    elif operator_ids:
        set_names = [f"operator{operator_id}vehicles" for operator_id in operator_ids]

    if set_names:
        vehicle_ids = list(redis_client.sunion(set_names))

    try:
        vehicle_ids = [int(vehicle_id) for vehicle_id in vehicle_ids]
    except ValueError:
        raise BadRequest from None

    if not vehicle_ids:
        return []

    vehicle_ids.sort()  # for etag stableness

    vehicle_locations = redis_client.mget(
        [f"vehicle{vehicle_id}" for vehicle_id in vehicle_ids]
    )
    vehicle_locations = [decode(item) if item else item for item in vehicle_locations]

    # remove expired items from 'vehicle_location_locations'
    to_remove = [
        vehicle_id
        for vehicle_id, item in zip(vehicle_ids, vehicle_locations)
        if not item
    ]

    if to_remove:
        redis_client.zrem("vehicle_location_locations", *to_remove)

    journeys = cache.get_many(
        [f"journey{item['journey_id']}" for item in vehicle_locations if item]
    )

    # get vehicles from the database IF they have unexpired locations AND weren't in the cache
    uncached_vehicle_ids = [
        vehicle_id
        for vehicle_id, item in zip(vehicle_ids, vehicle_locations)
        if item
        and "vehicle" not in item
        and f"journey{item['journey_id']}" not in journeys
    ]
    vehicles = {}
    if uncached_vehicle_ids:
        try:
            vehicles = (
                Vehicle.objects.select_related("vehicle_type")
                .annotate(
                    feature_names=features_string_agg,
                    service_slug=F("latest_journey__service__slug"),
                    colour=F("livery__colour"),
                    service_colour=F("latest_journey__service__colour__background"),
                )
                .defer("data", "latest_journey_data")
            ).in_bulk(uncached_vehicle_ids)
        except OperationalError:
            pass

    locations = []
    journeys_to_cache_later = {}

    for vehicle_id, item in zip(vehicle_ids, vehicle_locations):
        if item:
            journey_cache_key = f"journey{item['journey_id']}"
            service = item.get("service")

            if "vehicle" in item:
                # journey-based tracking with no Vehicle record (e.g. FlixBus) -
                # the 'vehicle' is already in the item
                pass
            elif journey_cache_key in journeys:
                item.update(journeys[journey_cache_key])
            elif vehicles:
                try:
                    vehicle = vehicles[vehicle_id]
                except KeyError:
                    continue  # vehicle was deleted?
                else:
                    journey = {"vehicle": vehicle.get_json()}
                    # no livery - use the service colour
                    if vehicle.service_colour and not (
                        vehicle.livery_id or vehicle.colours
                    ):
                        journey["vehicle"]["css"] = vehicle.service_colour
                        journey["vehicle"]["text_colour"] = get_text_colour(
                            vehicle.service_colour
                        )
                    if vehicle.service_slug:
                        journey["service"] = {
                            "url": f"/services/{vehicle.service_slug}",
                        }
                    if vehicle.latest_journey_id == item["journey_id"]:
                        journeys_to_cache_later[journey_cache_key] = journey
                    else:
                        logger.warning(
                            f"{vehicle=} {vehicle.latest_journey_id=} {item['journey_id']=}"
                        )
                    item.update(journey)

            # line_name from Redis, as in the event stream
            if service and "service" in item:
                item["service"] = item["service"] | service

        if (
            service_ids
            and (not item or item.get("service_id") not in service_ids)
            or operator_ids
            and not item
        ):
            for set_name in set_names:
                redis_client.srem(set_name, vehicle_id)
        elif item:
            locations.append(item)

    if journeys_to_cache_later:
        cache.set_many(journeys_to_cache_later, 3600)  # an hour

    return locations


def cachable_400():
    response = HttpResponseBadRequest()
    patch_cache_control(response, max_age=3600)
    return response


@require_safe
async def vehicles_stream(request, kind, ids):
    """Server-sent events of vehicles' new positions, published by import_live_vehicles"""
    channels = {f"{CHANNEL_GROUP_PREFIX}{kind}{id}" for id in ids.split(",")[:20]}

    async def stream():
        queue = asyncio.Queue()
        try:
            await broadcaster.add(channels, queue)
            # spread out reconnections (when the stream servers restart)
            yield f"retry: {random.randint(3000, 10000)}\n\n"
            while True:
                try:
                    yield await asyncio.wait_for(queue.get(), 30)
                except TimeoutError:
                    yield ": \n\n"  # keepalive
        finally:
            await broadcaster.discard(channels, queue)

    return StreamingHttpResponse(
        stream(),
        content_type="text/event-stream",
        headers={"Cache-Control": "no-cache"},
    )


@require_safe
def vehicles_json(request) -> JsonResponse:
    try:
        bounds = get_bounding_box(request)
    except KeyError:
        bounds = None
    except (GEOSException, ValueError):
        return cachable_400()

    vehicle_ids = None
    service_ids = None
    operator_ids = None

    if bounds is not None:
        # ids of vehicles within box
        xmin, ymin, xmax, ymax = bounds.extent

        try:
            # convert to kilometres (only for Redis to convert back to degrees)
            width = haversine((ymin, xmax), (ymin, xmin))
            height = haversine((ymin, xmax), (ymax, xmax))
        except ValueError:
            return cachable_400()

        vehicle_ids = redis_client.geosearch(
            "vehicle_location_locations",
            longitude=str((xmax + xmin) / 2),
            latitude=str((ymax + ymin) / 2),
            unit="km",
            width=str(width),
            height=str(height),
        )

    elif "service" in request.GET:
        try:
            service_ids = [
                int(service_id) for service_id in request.GET["service"].split(",")
            ]
        except ValueError:
            return cachable_400()
    elif "operator" in request.GET:
        operator_ids = request.GET["operator"].split(",")
    elif "id" in request.GET:
        # specified vehicle ids
        vehicle_ids = request.GET["id"].split(",")
    else:
        # ids of all vehicles
        vehicle_ids = redis_client.zrange("vehicle_location_locations", 0, -1)

    try:
        locations = get_vehicle_locations(
            vehicle_ids=vehicle_ids,
            service_ids=service_ids,
            operator_ids=operator_ids,
        )
    except BadRequest:
        return cachable_400()

    response = JsonResponse(locations)
    if not request.GET:
        patch_cache_control(response, s_maxage=10)  # Cloudflare

    return respond_conditionally(request, response)


def get_dates(vehicle=None, service=None, after=None):
    if not vehicle:
        # the database query for a service is too slow
        return

    # SELECT DISTINCT would have to scan every journey for the vehicle.
    # this "skip scan" uses the vehiclejourney_vehicle_date index
    # to jump from each distinct date to the next
    if after:
        after_condition = "AND date > %(after)s"
    else:
        after_condition = ""

    # raw SQL, but still read from a replica like the ORM would
    with connections[router.db_for_read(VehicleJourney)].cursor() as cursor:
        cursor.execute(
            f"""WITH RECURSIVE dates AS (
                (SELECT date FROM vehicles_vehiclejourney
                 WHERE vehicle_id = %(vehicle)s {after_condition}
                 ORDER BY date LIMIT 1)
                UNION ALL
                SELECT (SELECT date FROM vehicles_vehiclejourney
                        WHERE vehicle_id = %(vehicle)s AND date > dates.date
                        ORDER BY date LIMIT 1)
                FROM dates WHERE dates.date IS NOT NULL
            )
            SELECT date FROM dates WHERE date IS NOT NULL""",
            {"vehicle": vehicle.id, "after": after},
        )
        return [date for (date,) in cursor.fetchall()]


def get_cached_dates(vehicle, last_date):
    """the list of dates a vehicle has journeys on, cached for a day.

    keyed on the vehicle alone, so that a vehicle running again doesn't
    invalidate the whole list - only the new dates need looking up
    """
    key = f"vehicle{vehicle.id}dates"
    dates = cache.get(key)

    if dates is None:
        dates = get_dates(vehicle=vehicle)
    elif dates and last_date and last_date > dates[-1]:
        dates = dates + get_dates(vehicle=vehicle, after=dates[-1])
    else:
        return dates

    cache.set(key, dates, 86400)

    return dates


positioning_links = PositioningLink.objects.select_related("garage", "stop")


def get_block_predictions(service, date, journeys) -> list:
    """for a service's trips with no VehicleJourney on a date, guess which vehicle
    is working them from the tracked journeys on other trips in the same block"""
    # journeys not matched to a trip, but maybe they should have been
    tracked_times = {journey.datetime for journey in journeys if not journey.trip_id}
    # (lists of ids, not subqueries, which made a slow query plan)
    route_ids = list(
        Route.objects.filter(service=service)
        .active_on(date)
        .values_list("id", flat=True)
    )
    if not route_ids:
        return []
    trips = Trip.objects.filter(route__in=route_ids, block__isnull=False)
    calendar_ids = list(
        Calendar.objects.active_on(
            date, set(trips.values_list("calendar", flat=True))
        ).values_list("id", flat=True)
    )
    if not calendar_ids:
        return []

    trips = []
    for trip in (
        Trip.objects.filter(
            route__in=route_ids, calendar__in=calendar_ids, block__isnull=False
        )
        .exclude(id__in=[journey.trip_id for journey in journeys if journey.trip_id])
        .annotate(
            destination_name=Coalesce(
                "headsign",
                "destination__locality__name",
                "destination__common_name",
            )
        )
        .select_related("route", "garage", "operator")
        .order_by("start")
    ):
        trip.datetime = trip.start_datetime(date)
        if trip.datetime not in tracked_times:
            trips.append(trip)
    if not trips:
        return []

    def block_key(trip):
        return (
            trip.block,
            trip.operator_id,
            trip.garage_id,
            trip.route and trip.route.source_id,
            trip.route and trip.route.version_id,
        )

    block_journeys = defaultdict(list)
    for journey in (
        VehicleJourney.objects.filter(
            date=date,
            vehicle__isnull=False,
            trip__block__in={trip.block for trip in trips},
            trip__operator__in={trip.operator_id for trip in trips},
        )
        .select_related("vehicle", "trip__route")
        .order_by("trip__start")
    ):
        block_journeys[block_key(journey.trip)].append(journey)

    predictions = []
    for trip in trips:
        candidates = block_journeys[block_key(trip)]
        before = [j for j in candidates if j.trip.start <= trip.start]
        after = [j for j in candidates if j.trip.start > trip.start]
        if before or after:
            trip.vehicle = (before[-1] if before else after[0]).vehicle
            trip.predicted = True
            predictions.append(trip)
    return predictions


def journeys_list(request, journeys, service=None, vehicle=None) -> dict:
    """list of VehicleJourneys (and dates) for a service or vehicle"""

    if vehicle and vehicle.latest_journey:
        last_date = vehicle.latest_journey.date
        dates = get_cached_dates(vehicle, last_date)
    else:
        dates = get_dates(vehicle=vehicle, service=service)

    context = {}

    form = forms.DateForm(request.GET)
    if form.is_valid():
        date = form.cleaned_data["date"]
    else:
        date = None

    if not date and dates is None:
        if vehicle and vehicle.latest_journey:
            date = last_date
        else:
            date = journeys.order_by("-date").values_list("date", flat=True).first()

    if dates:
        context["dates"] = dates
        if not date:
            date = context["dates"][-1]

    if date:
        context["date"] = date

        journeys = (
            journeys.filter(date=date)
            .select_related("trip")
            .annotate(trip_service_id=F("trip__route__service"))
            .order_by("datetime", "id")
        )
        if vehicle:
            journeys = journeys.prefetch_related(
                Prefetch("trip__positioninglink_set", positioning_links)
            )

        if dates and date not in dates:
            dates.append(date)
            dates.sort()

        context["journeys"] = journeys

    elif service:
        raise Http404

    if not date:
        return context

    context["journeys"] = journeys = list(journeys)

    predictions = get_block_predictions(service, date, journeys) if service else []

    if not journeys and not predictions:
        return context

    # annotate journeys with whether each one has some location history in redis
    # (in order to show the "Map" link or not)
    if redis_client:
        try:
            pipe = redis_client.pipeline(transaction=False)
            for journey in journeys:
                pipe.exists(journey.get_redis_key())

            locations = pipe.execute()
        except (ConnectionError, AttributeError):
            pass
        else:
            for journey, location in zip(journeys, locations):
                journey.locations = bool(location)
            archived_vehicle_ids = date <= timezone.localdate() - datetime.timedelta(
                days=2
            ) and {
                journey.vehicle_id
                for journey in journeys
                if not journey.locations and journey.vehicle_id
            }
            if archived_vehicle_ids:
                archived = VehicleLocationHistory.get_journey_ids(
                    date, archived_vehicle_ids
                )
                for journey in journeys:
                    journey.locations = journey.locations or journey.id in archived

    # journey.locations isn't set if Redis wasn't available
    context["map_column"] = any(
        getattr(journey, "locations", True) for journey in journeys
    )
    context["block_column"] = bool(predictions) or any(
        journey.trip and journey.trip.block for journey in journeys
    )

    if predictions:
        context["journeys"] = sorted(journeys + predictions, key=lambda j: j.datetime)

    # "Track this bus" button
    if vehicle and vehicle.latest_journey_id:
        if (
            redis_client
            and (location := redis_client.get(f"vehicle{vehicle.id}"))
            and (journey_id := decode(location).get("journey_id"))
        ):
            context["tracking"] = f"/map#journey={journey_id}"

        predictions = None
        last_trip = None

        # predict next workings
        if vehicle.latest_journey_id == journeys[-1].pk:
            trips = [journey.trip for journey in journeys if journey.trip]
            if trips:
                last_trip = trips[-1]
                if last_trip.block and all(
                    trip.block == last_trip.block for trip in trips[-3:-1]
                ):
                    predictions = last_trip.get_trips_in_block(date).filter(
                        start__gte=last_trip.end
                    )

        if (
            not predictions
            and vehicle.operator_id == "EMBR"
            and (trip_updates := get_trip_updates("ember"))
        ):
            trip_ids = [
                trip_id
                for trip_id, trip_update in trip_updates.items()
                if trip_update["vehicle"]["id"] == vehicle.code
                and (last_trip is None or last_trip.vehicle_journey_code != trip_id)
            ]
            if trip_ids:
                trips = Trip.objects.filter(
                    operator=vehicle.operator_id,
                    vehicle_journey_code__in=trip_ids,
                    route__service__current=True,
                ).order_by("start")
                predictions = trips

        if (
            not predictions
            and vehicle.is_tfl()
            and vehicle.latest_journey_id == journeys[-1].pk
            and (journey := TflJourney.from_vehicle_journey(journeys[-1]))
        ):
            context["predictions"] = journey.get_next_journeys()

        elif predictions is not None:
            context["predictions"] = predictions.annotate(
                destination_name=Coalesce(
                    "headsign",
                    "destination__locality__name",
                    "destination__common_name",
                ),
                line_name=F("route__line_name"),
            ).prefetch_related(Prefetch("positioninglink_set", positioning_links))
            for a, b in pairwise(context["predictions"]):
                if a.end > b.start:
                    del context["predictions"]
                    break

    if vehicle:
        set_positioning_links(
            [journey.trip for journey in journeys]
            + [trip for trip in context.get("predictions", ()) if type(trip) is Trip]
        )

    return context


@require_safe
def service_vehicles_history(request, slug=None, noc=None, line_name=None):
    if slug:
        # real service
        service: Service = get_object_or_404(
            Service.objects.with_line_names(), slug=slug
        )
        operator = service.operator.first()
        journeys = service.vehiclejourney_set
    else:
        # ad-hoc service
        service = None
        if noc == "None":
            operator = None
        else:
            operator = get_object_or_404(Operator, noc=noc)
        journeys = VehicleJourney.objects.filter(
            service=None, route_name=line_name, vehicle__operator=operator
        )

    context = journeys_list(
        request, journeys.select_related("vehicle"), service=service
    )

    if not context:
        raise Http404

    if service:
        context["garages"] = Garage.objects.filter(
            trip__route__service=service
        ).distinct()
        context["title"] = f"Vehicles \u2013 {service.get_line_name_and_brand()}"
    else:
        context["title"] = f"Vehicles \u2013 {line_name}"

    return render(
        request,
        "vehicles/vehicle_detail.html",
        {
            **context,
            "breadcrumb": [operator, service],
            "object": service or line_name,
        },
    )


class VehicleDetailView(DetailView):
    model = Vehicle
    queryset = model.objects.select_related(
        "operator", "operator__region", "vehicle_type", "livery", "latest_journey"
    ).prefetch_related("features")
    form = None

    def get_object(self, **kwargs):
        try:
            return super().get_object(**kwargs)
        except Http404:
            if slug := self.kwargs.get("slug"):
                return get_object_or_404(
                    self.queryset, vehiclecode__code=slug, vehiclecode__scheme="slug"
                )
            raise

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        journeys = self.object.vehiclejourney_set.select_related("service")
        journeys = journeys.annotate(
            line_name=Coalesce("trip__route__line_name", "route_name")
        )

        context = {
            **context,
            **journeys_list(self.request, journeys, vehicle=self.object),
        }
        del journeys

        if self.object.reg:
            # for search engine purposes, use reg without space:
            context["title"] = self.object.reg
            if self.object.fleet_code:
                context["title"] = self.object.fleet_code + " - " + context["title"]
        else:
            context["title"] = str(self.object)

        if "journeys" in context:
            garages = {
                journey.trip.garage_id
                for journey in context["journeys"]
                if journey.trip and journey.trip.garage_id
            }
            if len(garages) == 1:
                context["garage"] = Garage.objects.get(id=garages.pop())

        if self.object.withdrawn and self.object.reg:
            context["potential_duplicates"] = Vehicle.objects.filter(
                ~Q(id=self.object.id), reg__iexact=self.object.reg
            )

        if self.object.operator:
            context["breadcrumb"] = [
                self.object.operator,
                Crumb(
                    "Vehicles",
                    reverse("operator_vehicles", args=(self.object.operator.slug,))
                    + f"#{self.object.slug}",
                ),
            ]

            context["previous"] = self.object.get_previous()
            context["next"] = self.object.get_next()

        if self.request.user.has_perm("photos.add_photo"):
            context["form"] = self.form or PhotoForm()

        if self.request.user.is_staff:
            context["latest_journey_debug"] = format_json(
                self.object.latest_journey_data
            )

        context["photo"] = self.object.photo_set.filter(
            livery=self.object.livery_id
        ).last()

        return context

    def render_to_response(self, context):
        response = super().render_to_response(context)

        if (
            self.object.withdrawn
            and "potential_duplicates" in context
            and not all(
                vehicle.withdrawn for vehicle in context["potential_duplicates"]
            )
        ):
            response.status_code = HTTPStatus.NOT_FOUND

        return response

    @method_decorator(permission_required("photos.add_photo", raise_exception=True))
    def post(self, *args, **kwargs):
        form = PhotoForm(self.request.POST, self.request.FILES)
        if form.is_valid():
            self.object = self.get_object()
            if image := form.cleaned_data["image"]:
                add_uploaded_photo(image, self.object, self.request)
            else:
                try:
                    add_flickr_photo(
                        form.cleaned_data["url"], self.object, self.request
                    )
                except IndexError:
                    form.add_error("url", "That doesn't look like a Flickr photo URL")
                except WrongLicense:
                    form.add_error("url", "That photo isn't permissively licensed")
                except RequestException:
                    form.add_error("url", "Couldn't get photo from Flickr")
                    logger.exception("Flickr error")

        if form.errors:
            self.form = form
            return self.get(*args, **kwargs)

        return redirect(self.object)


def check_user(request):
    if request.user.trusted is False:
        raise PermissionDenied


revision_display_related_fields = (
    "from_type",
    "to_type",
    "from_operator",
    "to_operator",
    "from_livery",
    "to_livery",
)


@login_required
def edit_vehicle(request, **kwargs):
    check_user(request)

    vehicle = get_object_or_404(
        Vehicle.objects.select_related(
            "vehicle_type", "livery", "operator", "latest_journey"
        ),
        **kwargs,
    )

    if not request.user.is_superuser and not vehicle.is_editable():
        raise PermissionDenied

    form_data = request.POST or None

    if not request.user.has_perm("vehicles.add_vehiclerevision"):
        form = forms.RulesForm(form_data)
        if form.is_valid():
            request.user.user_permissions.add(
                Permission.objects.get(codename="add_vehiclerevision")
            )
            form_data = None
        else:
            return render(
                request, "rules.html", {"breadcrumb": [vehicle], "form": form}
            )

    if (
        vehicle.operator_id
        and (
            User.operators.through.objects.filter(operator=vehicle.operator_id)
            .exclude(user=request.user)
            .exists()
        )
        and not request.user.operators.filter(noc=vehicle.operator_id).exists()
    ):
        raise PermissionDenied(
            f'Editing {vehicle.operator} vehicles is restricted to "local experts"'
        )

    context = {
        "previous": vehicle.get_previous(),
        "next": vehicle.get_next(),
    }

    revision = None

    with contextlib.suppress(KeyError, TypeError):
        context["vehicle_unique_id"] = vehicle.latest_journey_data["Extensions"][
            "VehicleJourney"
        ]["VehicleUniqueId"]

    form = forms.EditVehicleForm(
        form_data,
        vehicle=vehicle,
        user=request.user,
        sibling_vehicles=(context["previous"], context["next"]),
    )

    context["livery"] = vehicle.livery

    if form_data:
        if form.has_changed() is False or form.changed_data == ["summary"]:
            form.add_error(None, "You haven't changed anything")

        if form.is_valid():
            data = {key: form.cleaned_data[key] for key in form.changed_data}

            revision, features = get_revision(vehicle, data)

            revision.user = request.user
            revision.created_at = timezone.now()
            revision.pending = True
            try:
                with transaction.atomic():
                    revision.save()
                    VehicleRevisionFeature.objects.bulk_create(features)

                    if request.user.trusted:
                        apply_revision(revision, features)
                        revision.pending = False
                        revision.save(update_fields=["pending"])

                    context["revision"] = revision
                    form = None

            except IntegrityError as e:
                error = "There's already a pending edit for that"
                if "unique_pending_livery" in e.args[0]:
                    form.add_error("colours", error)
                elif "unique_pending_type" in e.args[0]:
                    form.add_error("vehicle_type", error)
                elif "unique_pending_operator" in e.args[0]:
                    form.add_error("operator", error)
                elif "vehicle_operator_and_code" in e.args[0]:
                    error = f"{form.cleaned_data['operator']} already has a vehicle with the code {vehicle.code}"
                    form.add_error("operator", error)
                else:
                    raise

        if form:
            context["livery"] = form.cleaned_data.get("colours")

    if form:
        context["pending_edits"] = (
            vehicle.vehiclerevision_set.filter(
                Q(pending=True) | Q(created_at__gte=Now() - datetime.timedelta(days=7))
            )
            .select_related(*revision_display_related_fields)
            .prefetch_related("vehiclerevisionfeature_set__feature")
        )

    if vehicle.operator:
        context["breadcrumb"] = [
            vehicle.operator,
            Crumb(
                "Vehicles",
                reverse("operator_vehicles", args=(vehicle.operator.slug,))
                + f"#{vehicle.slug}",
            ),
            vehicle,
        ]
    else:
        context["breadcrumb"] = [vehicle]

    return render(
        request,
        "edit_vehicle.html",
        {
            **context,
            "form": form,
            "object": vehicle,
            "vehicle": vehicle,
        },
    )


@require_POST
@login_required
@transaction.atomic
def vehicle_revision_action(request, revision_id, action):
    revision = get_object_or_404(
        VehicleRevision.objects.select_related(
            *revision_display_related_fields, "vehicle"
        )
        .filter(Q(pending=True) | Q(approved_by=request.user))
        .select_for_update(of=["self"]),
        id=revision_id,
    )

    if action == "disapprove" and request.user.id == revision.user_id:
        revision.delete()  # cancel one's own edit
        return HttpResponse("")
    if not request.user.trusted:
        raise PermissionDenied

    revision.disapproved_reason = unquote(request.headers.get("HX-Prompt", ""))
    revision.approved_by = request.user
    revision.approved_at = Now()

    if action == "apply":
        apply_revision(revision)
        revision.pending = False
        revision.disapproved = False
    elif action == "disapprove":
        revision.pending = False
        revision.disapproved = True

    revision.save()

    return render(request, "vehicle_revision.html", {"revision": revision})


@require_safe
def vehicle_edits(request):
    revisions = (
        VehicleRevision.objects.select_related(
            *revision_display_related_fields, "user", "vehicle"
        )
        .prefetch_related("vehiclerevisionfeature_set__feature")
        .order_by("-id")
    )

    data = request.GET.copy()
    data.setdefault("status", "approved")

    f = filters.VehicleRevisionFilter(data, queryset=revisions)
    if request.user.is_anonymous or not (
        request.user.trusted
        or request.user.is_superuser
        or request.GET.get("user") == str(request.user.id)
    ):
        f.filters["status"].field.choices = [("approved", "approved")]

    if f.is_valid():
        paginator = Paginator(f.qs, 100)
        page = paginator.get_page(request.GET.get("page"))
    else:
        page = None

    return render(
        request,
        "vehicle_edits.html",
        {
            "filter": f,
            "revisions": page,
        },
    )


class VehicleJourneyDetailView(DetailView):
    model = VehicleJourney


@require_safe
def latest_journey_debug(request, **kwargs):
    vehicle = get_object_or_404(Vehicle, **kwargs, latest_journey_data__isnull=False)

    # redact possible personal information
    with contextlib.suppress(KeyError, TypeError):
        del vehicle.latest_journey_data["Extensions"]["VehicleJourney"]["DriverRef"]

    return JsonResponse(vehicle.latest_journey_data)


class _Rollback(Exception):
    """raised to roll back the atomic block in the debug view below"""


def debug(request):
    form = forms.DebuggerForm(request.POST or None)
    result = None
    if form.is_valid():
        data = form.cleaned_data["data"]
        try:
            item = decode(data)
        except ValueError:
            form.add_error("data", "that isn't valid JSON")
        else:
            vehicle = None
            journey = None
            connection.force_debug_cursor = True
            try:
                with transaction.atomic():
                    command = import_bod_avl.Command()
                    command.do_source()
                    vehicle, _created = command.get_vehicle(item)
                    journey = command.get_journey(item, vehicle)
                    if not journey.datetime:
                        journey.datetime = command.get_datetime(item)
                    raise _Rollback
            except _Rollback:
                pass
            connection.force_debug_cursor = False

            result = {
                "vehicle": vehicle,
                "journey": journey,
                "queries": connection.queries,
            }

    return render(request, "vehicles/debug.html", {"form": form, "result": result})


@require_GET
def siri_get(request, **kwargs):
    subscription = get_object_or_404(SiriSubscription, **kwargs)
    last_post_key = subscription.get_status_key().replace("_status", "_last_post")

    last_post = cache.get(last_post_key)

    content_type = last_post["headers"].get("content-type")
    if content_type not in (
        "application/json",
        "text/xml",
        "application/xml; charset=UTF-8",
    ):
        content_type = "text/plain; charset=utf-8"

    body = last_post["body"]
    if not body.startswith(("<", "{")):
        # Traccar - make the query string readable
        body = "\n".join(f"{key}: {value}" for key, value in parse_qsl(body)) or body

    return HttpResponse(body, content_type=content_type)


def get_ip(request):
    return request.headers.get("CF-Connecting-IP")


@csrf_exempt
def siri_post(request, uuid):
    if request.method == "GET":
        return siri_get(request, uuid=uuid)

    subscription = get_object_or_404(SiriSubscription, uuid=uuid)
    last_post_key = subscription.get_status_key().replace("_status", "_last_post")

    body = request.body.decode()
    data = xmltodict.parse(body, force_list=["VehicleActivity"])

    queue_siri_post(uuid, data, get_ip(request))

    cache.set(last_post_key, {"headers": request.headers, "body": body}, None)

    return HttpResponse(
        xmltodict.unparse(
            {
                "Siri": {
                    "@xmlns": "http://www.siri.org.uk/siri",
                    "@version": "2.0",
                    "@xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
                    "@xsi:schemaLocation": "http://www.siri.org.uk/siri http://www.siri.org.uk/schema/2.0/xsd/siri.xsd",
                    "DataReceivedAcknowledgement": {
                        "ResponseTimestamp": timezone.now().isoformat(),
                        "ConsumerRef": subscription.requestor_ref,
                        "Status": True,
                    },
                }
            }
        ),
        content_type="application/xml",
    )


def queue_device_location(
    subscription, when, device_id, lon, lat, bearing=None, ip=None
):
    # device_id is "operator:vehicle:line_name:journey_ref:destination",
    # trailing parts optional, or just "vehicle"
    parts = device_id.split(":", 4)
    if len(parts) == 1:
        parts.insert(0, "")
    operator, vehicle, line_name, journey_ref, destination = parts + [""] * (
        5 - len(parts)
    )
    activity = {
        "RecordedAtTime": when,
        "MonitoredVehicleJourney": {
            "DataSource": subscription.id,
            "OperatorRef": operator,
            "VehicleRef": vehicle,
            "PublishedLineName": line_name,
            "VehicleJourneyRef": journey_ref,
            "VehicleLocation": {
                "Longitude": lon,
                "Latitude": lat,
            },
        },
    }
    if bearing is not None and bearing >= 0:
        activity["MonitoredVehicleJourney"]["Bearing"] = bearing
    if destination:
        activity["MonitoredVehicleJourney"]["DestinationName"] = destination

    queue_siri_post(
        subscription.uuid,
        {
            "Siri": {
                "ServiceDelivery": {
                    "ResponseTimestamp": when,
                    "VehicleMonitoringDelivery": {
                        "VehicleActivity": [activity],
                    },
                }
            }
        },
        ip,
    )


def in_privacy_zone(*coordinates):
    """whether any of some (lon, lat) pairs are in a privacy zone"""
    points = MultiPoint([Point(lon, lat) for lon, lat in coordinates], srid=4326)
    return PrivacyZone.objects.filter(geometry__intersects=points).exists()


def cache_last_post(request, subscription):
    cache.set(
        subscription.get_status_key().replace("_status", "_last_post"),
        {
            "headers": request.headers,
            "body": request.body.decode() or request.META["QUERY_STRING"],
        },
        None,
    )


@csrf_exempt
@require_POST
def overland(request, uuid=None):
    # https://github.com/aaronpk/Overland-iOS#api

    if uuid is None:
        uuid = request.headers["Authorization"].removeprefix("Bearer ")

    subscription = get_object_or_404(SiriSubscription, uuid=uuid)

    data = decode(request.body)

    for item in data["locations"][-1:]:
        lon, lat = item["geometry"]["coordinates"]
        if in_privacy_zone((lon, lat)):
            logger.info("%s: in privacy zone", subscription)
            continue
        queue_device_location(
            subscription,
            item["properties"]["timestamp"],
            item["properties"]["device_id"],
            lon,
            lat,
            ip=get_ip(request),
        )

    # the body has every location in the batch, not just the last
    if not in_privacy_zone(
        *(item["geometry"]["coordinates"][:2] for item in data["locations"])
    ):
        cache_last_post(request, subscription)

    # https://github.com/aaronpk/Overland-iOS#api
    return JsonResponse({"result": "ok"})


@csrf_exempt
@require_POST
def traccar(request, uuid):
    # OsmAnd protocol, as sent by Traccar Client
    # https://github.com/traccar/traccar/blob/master/src/main/java/org/traccar/protocol/OsmAndProtocolDecoder.java

    subscription = get_object_or_404(SiriSubscription, uuid=uuid)

    request.body  # noqa: B018 - can't be read (by cache_last_post) after request.POST

    if request.content_type == "application/json":
        data = decode(request.body)
        location = data["location"]
        device_id = data["device_id"]
        when = location["timestamp"]
        lon = location["coords"]["longitude"]
        lat = location["coords"]["latitude"]
        bearing = location["coords"].get("heading")
    else:
        params = request.GET or request.POST
        if "timestamp" not in params:
            # sent when the app starts - identifies an installation of the app
            logger.info(
                "%s (%s): %s notificationToken %s",
                subscription,
                get_ip(request),
                params.get("id"),
                params.get("notificationToken"),
            )
            cache_last_post(request, subscription)
            return HttpResponse()
        device_id = params.get("id") or params["deviceid"]
        when = params["timestamp"]
        if when.isdigit():
            when = int(when)
            if when > 2**31:  # milliseconds
                when /= 1000
            when = datetime.datetime.fromtimestamp(when, datetime.UTC).isoformat()
        lon = float(params["lon"])
        lat = float(params["lat"])
        bearing = params.get("bearing") or params.get("heading")
        if bearing is not None:
            bearing = float(bearing)

    if in_privacy_zone((lon, lat)):
        logger.info("%s: in privacy zone", subscription)
        return HttpResponse()

    cache_last_post(request, subscription)

    queue_device_location(
        subscription, when, device_id, lon, lat, bearing, ip=get_ip(request)
    )

    return HttpResponse()
