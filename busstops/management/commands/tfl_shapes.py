from itertools import groupby, pairwise, product
from time import sleep

import requests
from django.conf import settings
from django.contrib.gis.geos import GEOSGeometry
from django.core.management.base import BaseCommand
from shapely import reverse, wkt
from shapely.geometry import Point
from shapely.ops import substring

from bustimes.models import RouteLink, StopTime, Trip

from ...models import Service, ServiceCode, StopPoint

MODES = "bus,tube,dlr,tram,cable-car,river-bus"


def get_line_strings(data):
    for line_string in data["lineStrings"]:
        line_string = GEOSGeometry(
            f'{{ "type": "MultiLineString", "coordinates": {line_string} }}'
        ).simplify()
        yield wkt.loads(line_string.wkt)


def get_passes(line_string, point):
    """first and last time a (looping) line passes a point"""
    return {
        line_string.project(point),
        line_string.length - reverse(line_string).project(point),
    }


class Command(BaseCommand):
    """Update RouteLinks (for maps) and ServiceCodes for TfL services."""

    def get_stops(self, sequence: dict):
        for stop in sequence["stopPoint"]:
            latlon = Point(stop["lon"], stop["lat"])

            yield stop["id"], latlon

    def do_bus_line(self, service, data):
        if not (
            len(data["orderedLineRoutes"])
            == len(data["lineStrings"])
            == len(data["stopPointSequences"])
        ):
            return

        to_create = {}

        for sequence, line_string in zip(
            data["stopPointSequences"], get_line_strings(data)
        ):
            if line_string.geom_type != "LineString":
                continue

            for j, (origin, destination) in enumerate(
                pairwise(self.get_stops(sequence))
            ):
                from_stop, from_point = origin
                to_stop, to_point = destination

                from_distance = 0 if j == 0 else line_string.project(from_point)
                to_distance = line_string.project(to_point)

                line_substring = substring(line_string, from_distance, to_distance)

                key = (from_stop, to_stop)

                if line_substring.geom_type != "LineString":
                    print(key, line_substring)
                    continue

                if key not in to_create:
                    to_create[key] = RouteLink(
                        from_stop_id=from_stop,
                        to_stop_id=to_stop,
                        geometry=line_substring.wkt,
                        service=service,
                    )

        return to_create.values()

    def do_other_line(self, service, data):
        """TfL's stop IDs are stations, not the platforms in the timetable,
        so fit each pair of consecutive timetable stops to a line string"""
        line_strings = [
            line_string
            for line_string in get_line_strings(data)
            if line_string.geom_type == "LineString"
        ]

        trips = Trip.objects.filter(route__service=service).distinct(
            "destination", "journey_pattern", "inbound"
        )
        stop_times = (
            StopTime.objects.filter(trip__in=trips, stop__isnull=False)
            .order_by("trip_id", "id")
            .values_list("trip_id", "stop_id")
        )
        pairs = set()
        for _, group in groupby(stop_times, key=lambda x: x[0]):
            pairs.update(pairwise(stop_id for _, stop_id in group))

        stops = StopPoint.objects.filter(latlong__isnull=False).in_bulk(
            {stop_id for pair in pairs for stop_id in pair}
        )

        route_links = []

        for from_stop, to_stop in pairs:
            if from_stop == to_stop or from_stop not in stops or to_stop not in stops:
                continue
            from_point = Point(stops[from_stop].latlong.coords)
            to_point = Point(stops[to_stop].latlong.coords)

            best = None
            for line_string in line_strings:
                if (
                    line_string.distance(from_point) > 0.003
                    or line_string.distance(to_point) > 0.003
                ):
                    continue
                for from_distance, to_distance in product(
                    get_passes(line_string, from_point),
                    get_passes(line_string, to_point),
                ):
                    geometry = substring(line_string, from_distance, to_distance)
                    if geometry.geom_type == "LineString" and (
                        best is None or geometry.length < best.length
                    ):
                        best = geometry

            if best is None or best.length > 5 * max(
                from_point.distance(to_point), 0.002
            ):
                print("⚠️", from_stop, to_stop, best and best.length)
                continue

            route_links.append(
                RouteLink(
                    from_stop_id=from_stop,
                    to_stop_id=to_stop,
                    geometry=best.wkt,
                    service=service,
                )
            )

        return route_links

    def do_line(self, line):
        try:
            service = Service.objects.get(
                line_name__iexact=line["name"], region="L", current=True
            )
        except (Service.DoesNotExist, Service.MultipleObjectsReturned) as e:
            print("⚠️", line["id"], e)
            return
        print(service.slug)

        response = self.session.get(
            f"https://api.tfl.gov.uk/Line/{line['id']}/Route/Sequence/all",
            params=settings.TFL,
        )
        if not response.ok:
            print(line["id"], response)
            return

        data = response.json()

        if line["modeName"] == "bus":
            if not service.servicecode_set.filter(scheme="TfL").exists():
                ServiceCode.objects.create(
                    scheme="TfL", service=service, code=line["id"]
                )
            route_links = self.do_bus_line(service, data)
        else:
            route_links = self.do_other_line(service, data)

        if route_links:
            RouteLink.objects.bulk_create(
                route_links,
                update_conflicts=True,
                update_fields=["geometry"],
                unique_fields=["service", "from_stop", "to_stop"],
            )

        sleep(1)

    @staticmethod
    def add_arguments(parser):
        parser.add_argument("resume_from", nargs="?", type=str)

    def handle(self, *args, resume_from, **kwargs):
        self.session = requests.Session()

        lines = self.session.get(
            f"https://api.tfl.gov.uk/Line/Mode/{MODES}/Route",
            params=settings.TFL,
        ).json()

        existing_service_codes = ServiceCode.objects.filter(
            scheme="TfL", service__current=True
        )

        service_codes_to_delete = existing_service_codes.exclude(
            code__in=[line["id"] for line in lines if line["modeName"] == "bus"]
        )
        print(service_codes_to_delete)

        if resume_from:
            line_ids = [line["id"] for line in lines]
            lines = lines[line_ids.index(resume_from) :]

        for line in lines:
            self.do_line(line)
