import datetime
import json
from pathlib import Path
from unittest.mock import patch

import fakeredis
import shapely
import time_machine
import vcr
from django.core.management import call_command
from django.test import TestCase, override_settings
from google.transit import gtfs_realtime_pb2

from busstops.models import DataSource, Operator, Region, Service, StopCode, StopPoint
from vehicles.management.commands import import_gtfsr_ember, import_gtfsr_flixbus
from vehicles.management.tests.test_bod_avl import (
    CapturingChannelLayer,
    distribute,
    patch_redis_client,
)
from vehicles.models import Livery, VehicleJourney
from vehicles.tasks import log_vehicle_journey

from ...gtfs_utils import get_end_dist, get_passes, is_implausible, is_straight
from ...models import Calendar, Route, RouteLink, Trip

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


# test data in `ember_gtfs.zip` and `flixus_eu.zip` dirs (not real zipfiles) in fixtures dir
@override_settings(DATA_DIR=FIXTURES_DIR)
class FlixbusTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        Region.objects.create(id="GB", name="Great Britain")

        Operator.objects.create(noc="FLIX", name="FlixBus")
        Operator.objects.create(noc="EMBR", name="Ember")

        sources = DataSource.objects.bulk_create(
            [
                DataSource(
                    name="Ember",
                ),
                DataSource(
                    name="FlixBus",
                ),
            ]
        )

        cls.service = Service.objects.create(line_name="004")
        cls.service.operator.add("FLIX")
        route = Route.objects.create(
            line_name="004", code="UK004", service=cls.service, source=sources[1]
        )
        Trip.objects.create(
            route=route,
            operator_id="FLIX",
            start="00:00",
            end="00:00",
            vehicle_journey_code="UK004-10-1500032024-LVC#NOT-00",
        )
        Trip.objects.create(
            route=route,
            operator_id="FLIX",
            start="00:00",
            end="00:00",
            vehicle_journey_code="N401-1-1955102024-STB#VE-00",
        )
        Livery.objects.create(name="FlixBus")

        StopPoint.objects.create(
            atco_code="6200247603", common_name="Aeropuerto d'Edinburgh", active=1
        )
        StopPoint.objects.create(
            atco_code="3390C11", common_name="Nottingham", active=1
        )
        StopCode.objects.create(
            source=sources[1],
            code="9b69e4fe-3ecb-11ea-8017-02437075395e",
            stop_id="3390C11",
        )

    def test_not_modified(self):
        with (
            patch(
                "bustimes.management.commands.import_gtfs_flixbus.download_if_modified",
                return_value=(False, None),
            ),
            self.assertNumQueries(2),
        ):
            call_command("import_gtfs_flixbus")

    def test_is_straight(self):
        self.assertTrue(is_straight([(0, 0), (1, 1)]))
        # straight line between distant stops, with a vertex near one end
        self.assertTrue(is_straight([(-1.15, 52.95), (-1.149, 52.951), (-0.18, 51.55)]))
        self.assertFalse(is_straight([(0, 0), (0.001, 0.002), (0.01, 0.01)]))
        # a ferry crossing in the middle of a route link
        self.assertFalse(
            is_straight(
                [(1.0, 50.0), (1.2, 50.0), (1.5, 50.0), (1.5, 50.2), (1.7, 50.2)]
            )
        )

    def test_get_end_dist(self):
        # out and back along the same road
        line = shapely.LineString([(0, 0), (0.01, 0), (0.01, 0.0002), (0, 0.0002)])
        point = shapely.Point(0.002, 0.00005)
        self.assertAlmostEqual(get_end_dist(line, 0, point), 0.002)
        self.assertAlmostEqual(get_end_dist(line, 0.005, point), 0.0182)
        # not further along
        self.assertIsNone(get_end_dist(line, 0.005, shapely.Point(0.002, -0.001)))

        # passes the point on the way out and on the way back
        passes = get_passes(line, point, 0)
        self.assertEqual(len(passes), 2)
        self.assertAlmostEqual(passes[0], 0.002)
        self.assertAlmostEqual(passes[1], 0.0182)
        self.assertEqual(len(get_passes(line, point, 0.005)), 1)

        # 0.0182 degrees (~1.2km here) in 30 seconds
        point_b = shapely.Point(0.003, 0)
        self.assertTrue(is_implausible(point, point_b, 0.0182, 30))
        self.assertFalse(is_implausible(point, point_b, 0.0182, 300))
        self.assertFalse(is_implausible(point, point_b, 0.001, 30))
        self.assertFalse(is_implausible(point, point_b, 0.0182, None))

    @time_machine.travel("2023-01-01")
    def test_import_gtfs_flixbus(self):
        # left over from an old import
        RouteLink.objects.create(
            service=self.service,
            from_stop_id="3390C11",
            to_stop_id="6200247603",
            geometry="LINESTRING(-1.15 52.95, -3.36 55.95)",
        )

        with patch(
            "bustimes.management.commands.import_gtfs_flixbus.download_if_modified",
            return_value=(
                True,
                datetime.datetime(2024, 6, 18, 10, 0, 0, tzinfo=datetime.UTC),
            ),
        ):
            call_command("import_gtfs_flixbus")

        response = self.client.get("/operators/flixbus")

        self.assertEqual(2, Service.objects.count())
        self.assertEqual(8, RouteLink.objects.count())

        self.service.refresh_from_db()
        self.assertEqual(self.service.service_code, "UZ000FLIX:UK004")
        route = Route.objects.get(code="UK004")
        self.assertEqual(route.line_id, "FLIX:UZ000FLIX:UK004:UK004")
        self.assertEqual(route.line_name, "UK004")

        self.assertContains(response, "London - Northampton - Nottingham")
        self.assertContains(response, "London - Cambridge")

        response = self.client.get(self.service.get_absolute_url())
        self.assertContains(
            response, "<td>10:30</td><td>15:00</td><td>19:15</td><td>23:40</td>"
        )
        self.assertContains(response, "/stops/3390C11")

        # Uni of Nottm
        response = self.client.get(
            "/stops/89251c5e-72da-49e5-9077-e8549874c710", [("date", "2024-04-01")]
        )
        self.assertContains(
            response, ">University of Nottingham - North Entrance (Stop UN15)<"
        )
        self.assertEqual(7, len(response.context["departures"]))

        # Vicky Coach Stn
        response = self.client.get(
            "/stops/dcc0f769-9603-11e6-9066-549f350fcb0c", [("date", "2024-04-01")]
        )
        self.assertContains(response, ">London Victoria Coach Station<")
        # no departures, only arrivals
        self.assertEqual(7, len(response.context["departures"]))

        # British Summer Time:
        response = self.client.get(
            self.service.get_absolute_url(), [("date", "2024-04-01")]
        )
        self.assertContains(
            response, "<td>10:30</td><td>15:00</td><td>19:15</td><td>23:40</td>"
        )

        self.assertEqual(Service.objects.count(), 2)

        command = import_gtfsr_flixbus.Command()
        command.do_source()

        log_vehicle_journey(
            data={
                "Delay": "PT0M0S",
                "LineRef": "004",
                "Monitored": "true",
                "OriginRef": "6200600790",
                "OriginName": "Bus Station",
                "VehicleRef": "FLIX-0638",
                "OperatorRef": "FLIX",
                "DirectionRef": "I",
                "DestinationRef": "6290DP01",
                "DestinationName": "Livingston Deer Park",
                "PublishedLineName": "090",
                "FramedVehicleJourneyRef": {
                    "DataFrameRef": "2026_08_04_3210_285_40",
                    "DatedVehicleJourneyRef": "3210_285_40",
                },
                "OriginAimedDepartureTime": "2024-04-01T15:00:00Z",
                "DestinationAimedArrivalTime": "2026-04-01T18:00:00Z",
            },
            source_name="",
            url="",
        )

        trip = Trip.objects.get(vehicle_journey_code="UK004-10-1500042024-LVC#NOT-00")

        log_vehicle_journey(
            service=self.service.id,
            data={
                "Delay": "PT0M0S",
                "LineRef": "004",
                "Monitored": "true",
                "OriginRef": "6200600790",
                "OriginName": "Bus Station",
                "VehicleRef": "FLIX-0638",
                "OperatorRef": "FLIX",
                "DirectionRef": "I",
                "DestinationRef": "6290DP01",
                "DestinationName": "Livingston Deer Park",
                "PublishedLineName": "090",
                "FramedVehicleJourneyRef": {
                    "DataFrameRef": "2026_08_04_3210_285_40",
                    "DatedVehicleJourneyRef": "3210_285_40",
                },
                "OriginAimedDepartureTime": "2024-04-01T15:00:00Z",
                "DestinationAimedArrivalTime": "2026-04-01T18:00:00Z",
            },
            source_name="",
            url="",
            trip_id=trip.id,
        )

        server = fakeredis.FakeServer()
        async_redis_client = fakeredis.FakeAsyncRedis(server=server, version=7)
        redis_client = fakeredis.FakeStrictRedis(server=server, version=7)
        channel_layer = CapturingChannelLayer()

        with (
            time_machine.travel("2024-04-01 14:04:48+00:00"),
            patch_redis_client(redis_client),
            patch(
                "vehicles.management.commands.import_gtfsr_flixbus.get_channel_layer",
                return_value=channel_layer,
            ),
            vcr.use_cassette(FIXTURES_DIR / "flixbus_gtfsr.yml"),
        ):
            with self.assertNumQueries(33):
                command.update()
            with self.assertNumQueries(1):
                command.update()

            distribute(channel_layer, async_redis_client)

            journeys = VehicleJourney.objects.all()
            self.assertEqual(
                [str(journey) for journey in journeys],
                [
                    "1 Apr 24 15:00 004 3210_285_40 inbound",
                    "1 Apr 24 10:45 004 UK004-3-1045042024-NOT#LVC-00  to London Victoria Coach Station",
                    "1 Apr 24 15:00 004 UK004-7-1500042024-NOT#LVC-00  to London Victoria Coach Station",
                    "1 Apr 24 11:00 004 UK004-6-1100042024-LVC#NOT-00  to Nottingham",
                ],
            )

            # one location in each journey's history:
            for journey, polyline in zip(
                journeys,
                (
                    b"r{[iihyH_o~i`eB",
                    b"t|[abhyH_b~i`eB",
                    b"l|~EigdbI{m~i`eB",
                    b"|shDsdx}H}l~i`eB",
                ),
            ):
                self.assertEqual(redis_client.get(journey.get_redis_key()), polyline)

            with patch("vehicles.views.redis_client", redis_client):
                response = self.client.get("/vehicles.json")
            items = response.json()

            self.assertEqual(
                [item["id"] for item in items],
                sorted(journey.vehicle_id or -journey.id for journey in journeys),
            )
            self.assertIn("url", items[0]["service"])
            self.assertEqual({item["service"]["line_name"] for item in items}, {"004"})
            self.assertIsNone(items[0]["heading"])  # not moved yet

            # a newer location - the heading is calculated from the previous one:
            entity = gtfs_realtime_pb2.FeedEntity()
            entity.vehicle.trip.trip_id = "UK004-3-1045042024-NOT#LVC-00"
            entity.vehicle.trip.start_date = "20240401"
            entity.vehicle.position.latitude = 51.5
            entity.vehicle.position.longitude = -0.14
            entity.vehicle.timestamp = 1711980350
            with self.assertNumQueries(0):
                command.handle_item(entity)

            distribute(channel_layer, async_redis_client)

            item = json.loads(redis_client.get(f"vehicle{-journeys[1].id}"))
            self.assertEqual(item["heading"], 33)
            self.assertEqual(
                redis_client.get(journeys[1].get_redis_key()),
                b"t|[abhyH_b~i`eBuq@}n@{O",
            )

    def test_flixbus_start_date(self):
        command = import_gtfsr_flixbus.Command()
        command.do_source()

        calendar = Calendar.objects.create(
            mon=True,
            tue=True,
            wed=True,
            thu=True,
            fri=True,
            start_date="2026-12-28",
            end_date="2027-01-08",
            source=command.source,
        )
        trip = Trip(
            calendar=calendar,
            start=datetime.timedelta(hours=18, minutes=20),
            end=datetime.timedelta(hours=24, minutes=40),
        )

        for when, start_date in (
            ("2027-01-01T18:00:00+00:00", "2027-01-01"),  # waiting to start
            ("2027-01-01T23:30:00+00:00", "2027-01-01"),
            ("2027-01-02T00:20:00+00:00", "2027-01-01"),  # after midnight
            ("2027-01-02T07:40:00+00:00", "2027-01-01"),  # seven hours late
            ("2027-01-05T00:20:00+00:00", "2027-01-04"),
            ("2027-01-03T12:00:00+00:00", None),  # doesn't run at weekends
            ("2027-01-20T20:00:00+00:00", None),  # calendar has ended
        ):
            with self.subTest(when=when):
                date = command.get_start_date(
                    trip, datetime.datetime.fromisoformat(when)
                )
                self.assertEqual(date and str(date), start_date)

        # waiting to start just after midnight
        trip.start = datetime.timedelta(minutes=10)
        trip.end = datetime.timedelta(hours=5)
        when = datetime.datetime.fromisoformat("2027-01-04T23:55:00+00:00")
        self.assertEqual(str(command.get_start_date(trip, when)), "2027-01-05")

    @time_machine.travel("2024-09-16")
    def test_import_gtfs_ember(self):
        with (
            patch(
                "bustimes.management.commands.import_gtfs_ember.download_if_modified",
                return_value=(
                    True,
                    datetime.datetime(2024, 6, 18, 10, 0, 0, tzinfo=datetime.UTC),
                ),
            ),
            vcr.use_cassette(FIXTURES_DIR / "ember_gtfsr.yml"),
        ):
            call_command("import_gtfs_ember")
            call_command("import_gtfs_ember")

        response = self.client.get("/operators/ember")
        service = response.context["services"][0]

        self.assertEqual(service.line_name, "E1")
        self.assertEqual(service.service_code, "UZ000EMBR:E1")

        route = service.route_set.get()
        self.assertEqual(route.line_id, "EMBR:UZ000EMBR:E1:E1")
        self.assertEqual(route.line_name, "E1")

        response = self.client.get(service.get_absolute_url())
        self.assertContains(response, "6200206520")
        self.assertContains(response, "/stops/6200247603")

        self.assertEqual(Service.objects.count(), 2)

        # GTFSR
        command = import_gtfsr_ember.Command()
        command.do_source()

        redis_client = fakeredis.FakeStrictRedis()
        with (
            patch(
                "vehicles.management.import_live_vehicles.redis_client", redis_client
            ),
            override_settings(
                CACHES={
                    "default": {
                        "BACKEND": "django.core.cache.backends.locmem.LocMemCache"
                    }
                }
            ),
            vcr.use_cassette(FIXTURES_DIR / "ember_gtfsr.yml"),
        ):
            with self.assertNumQueries(76):
                command.update()
            with self.assertNumQueries(27):
                command.update()

            journey = service.vehiclejourney_set.first()
            self.assertEqual(str(journey.trip), "15:35")
            self.assertEqual(str(journey.datetime), "2024-01-18 15:35:00+00:00")
            self.assertEqual(str(journey.date), "2024-01-18")
            self.assertEqual(journey.code, "5WGNCip")

            response = self.client.get(f"/vehicles/{journey.vehicle.slug}")
            predictions = response.text.split('<tbody class="predictions">')[1]
            self.assertEqual(predictions.split("</tbody>")[0].count("<tr>"), 1)

        response = self.client.get(service.get_absolute_url())
        self.assertContains(
            response,
            "Pre-book journey at least 10 minutes before the scheduled departure time",
        )

        # stops from the trip update
        journey = service.vehiclejourney_set.get(code="74inYiv")
        item = json.loads(redis_client.get(f"vehicle{journey.vehicle_id}"))
        self.assertEqual(item["stops"], ["6400L00019", "640017235"])
