from itertools import pairwise
from time import sleep

import requests
from django.conf import settings
from django.contrib.gis.geos import GEOSGeometry
from django.core.management.base import BaseCommand
from shapely import wkt
from shapely.geometry import Point
from shapely.ops import substring

from bustimes.models import RouteLink

from ...models import Service, ServiceCode


def get_line_strings(data):
    for line_string in data["lineStrings"]:
        line_string = GEOSGeometry(
            f'{{ "type": "MultiLineString", "coordinates": {line_string} }}'
        ).simplify()
        yield wkt.loads(line_string.wkt)


class Command(BaseCommand):
    """Update RouteLinks (for maps) and ServiceCodes for TfL bus services."""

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

        if not service.servicecode_set.filter(scheme="TfL").exists():
            ServiceCode.objects.create(scheme="TfL", service=service, code=line["id"])

        if route_links := self.do_bus_line(service, data):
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
            "https://api.tfl.gov.uk/Line/Mode/bus/Route",
            params=settings.TFL,
        ).json()

        existing_service_codes = ServiceCode.objects.filter(
            scheme="TfL", service__current=True
        )

        service_codes_to_delete = existing_service_codes.exclude(
            code__in=[line["id"] for line in lines]
        )
        print(service_codes_to_delete)

        if resume_from:
            line_ids = [line["id"] for line in lines]
            lines = lines[line_ids.index(resume_from) :]

        for line in lines:
            self.do_line(line)
