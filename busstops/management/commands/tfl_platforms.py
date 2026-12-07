import csv
import io
import math
import re
import zipfile
from collections import defaultdict
from itertools import groupby

import requests
import yaml
from django.conf import settings
from django.core.management.base import BaseCommand

from bustimes.models import StopTime, Trip

from ...models import Service, StopPoint

DIRECTIONS = ("Northbound", "Eastbound", "Southbound", "Westbound")
DIRECTION_RE = re.compile(r"^(north|east|south|west)bound\b\W*", re.IGNORECASE)


def get_tfl_platforms() -> dict:
    """{naptan_code: indicator} from TfL's station data, where unambiguous"""
    response = requests.get(
        "https://api.tfl.gov.uk/stationdata/tfl-stationdata-detailed.zip",
        timeout=60,
    )
    response.raise_for_status()
    with (
        zipfile.ZipFile(io.BytesIO(response.content)) as archive,
        archive.open("Platforms.csv") as open_file,
    ):
        rows = list(csv.DictReader(io.TextIOWrapper(open_file, "utf-8-sig")))

    platforms = defaultdict(list)
    for row in rows:
        if row["PlatformNaptanCode"] and row["CardinalDirection"] in DIRECTIONS:
            platforms[row["PlatformNaptanCode"]].append(row)

    indicators = {}
    for code, rows in platforms.items():
        directions = {row["CardinalDirection"] for row in rows}
        if len(directions) != 1:
            continue  # several platforms in different directions
        if len(rows) == 1:
            indicators[code] = " ".join(rows[0]["FriendlyName"].split())
        else:
            indicators[code] = directions.pop()
    return indicators


def get_timetable_directions() -> dict:
    """{atco_code: 'Northbound' etc} from the direction trains depart in"""
    services = Service.objects.filter(
        current=True, region="L", stops__atco_code__startswith="940"
    ).exclude(mode__in=("bus", "coach"))
    trips = Trip.objects.filter(route__service__in=services).distinct(
        "route__service", "destination", "journey_pattern", "inbound"
    )
    stop_times = (
        StopTime.objects.filter(trip__in=trips, stop__isnull=False)
        .order_by("trip_id", "id")
        .values_list("trip_id", "stop_id")
    )

    departures = defaultdict(set)  # {stop: {(previous stop or itself, next stop)}}
    for _, group in groupby(stop_times, key=lambda x: x[0]):
        stop_ids = [stop_id for _, stop_id in group]
        for i, stop_id in enumerate(stop_ids[:-1]):
            if stop_id.startswith("940"):
                departures[stop_id].add(
                    (stop_ids[i - 1] if i else stop_id, stop_ids[i + 1])
                )

    latlongs = {
        stop.pk: stop.latlong
        for stop in StopPoint.objects.filter(
            pk__in={s for pairs in departures.values() for pair in pairs for s in pair},
            latlong__isnull=False,
        ).only("latlong")
    }

    directions = {}
    for stop_id, pairs in departures.items():
        x = y = 0
        for a, b in pairs:
            if a in latlongs and b in latlongs:
                dx = (latlongs[b].x - latlongs[a].x) * math.cos(
                    math.radians(latlongs[a].y)
                )
                dy = latlongs[b].y - latlongs[a].y
                length = math.hypot(dx, dy)
                if length:
                    x += dx / length
                    y += dy / length
        # trains depart consistently in roughly the same direction
        if math.hypot(x, y) > 0.8 * len(pairs):
            bearing = math.degrees(math.atan2(x, y)) % 360
            directions[stop_id] = DIRECTIONS[round(bearing / 90) % 4]
    return directions


class Command(BaseCommand):
    """Generate fixtures/platforms.yaml – indicators for TfL platforms,
    which are often missing or inconsistent in NaPTAN"""

    def handle(self, *args, **options):
        tfl_platforms = get_tfl_platforms()
        timetable_directions = get_timetable_directions()

        naptan_indicators = {
            atco_code: DIRECTION_RE.sub("", indicator)
            for atco_code, indicator in StopPoint.objects.filter(
                atco_code__startswith="9400ZZ"
            ).values_list("atco_code", "indicator")
        }

        overrides = {}
        for atco_code in sorted(tfl_platforms.keys() | timetable_directions.keys()):
            if atco_code not in naptan_indicators:
                continue
            indicator = tfl_platforms.get(atco_code)
            direction = timetable_directions.get(atco_code)
            if indicator and direction:
                tfl_direction = DIRECTION_RE.match(indicator)[0].strip()
                opposite = DIRECTIONS[(DIRECTIONS.index(direction) + 2) % 4]
                if tfl_direction == opposite:
                    print(f"⚠️ {atco_code} {indicator!r} but trains go {direction}")
                    continue
            if not indicator and direction:
                naptan_indicator = naptan_indicators[atco_code]
                if naptan_indicator.lower().startswith("platform "):
                    indicator = f"{direction} {naptan_indicator.capitalize()}"
                else:
                    indicator = direction
            if indicator:
                overrides[atco_code] = {"indicator": indicator}

        path = settings.BASE_DIR / "fixtures" / "platforms.yaml"
        with path.open("w") as open_file:
            open_file.write(
                "# Generated by busstops/management/commands/tfl_platforms.py\n"
            )
            yaml.dump(overrides, open_file, sort_keys=False, allow_unicode=True)
        print(len(overrides), path)
