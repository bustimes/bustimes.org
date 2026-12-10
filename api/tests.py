from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import fakeredis
import requests
from django.contrib.gis.geos import Point
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from vcr import use_cassette

from busstops.models import DataSource, StopPoint
from bustimes.models import Route, StopTime, Trip
from vehicles.models import Vehicle, VehicleJourney

from .views import VehicleJourneyViewSet


class ApiTest(TestCase):
    def test_api(self):
        with self.assertNumQueries(1):
            response = self.client.get(
                "/api/vehicles/",
            )

        # extra queries from livery, operator and type filter widgets
        with self.assertNumQueries(1):
            response = self.client.get(
                "/api/vehicles/", headers={"accept": "text/html"}
            )

        self.assertContains(
            response, "<title>Vehicle List – API – bustimes.org</title>"
        )
        self.assertContains(
            response, "<a class='navbar-brand' href='/'>bustimes.org</a>"
        )

        response = self.client.get("/api/vehiclejourneys/?vehicle=69")
        self.assertEqual(response.status_code, 400)
        self.assertIn("vehicle", response.json())

    @override_settings(
        TFL={},
        CACHES={
            "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
        },
    )
    def test_tfl_arrivals(self):
        source = DataSource.objects.create(name="L")
        StopPoint.objects.create(
            atco_code="490010552N", common_name="Old Ford Road", active=True
        )
        StopPoint.objects.create(
            atco_code="490004215M",
            common_name="Bow Church",
            latlong="POINT(-0.0204 51.5287)",
            active=True,
        )
        route = Route.objects.create(source=source, line_name="8")
        trip = Trip.objects.create(route=route, start="18:00:00", end="19:00:00")
        StopTime.objects.create(
            trip=trip, stop_id="490010552N", arrival="18:55:00", departure="18:55:00"
        )
        vehicle = Vehicle.objects.create(
            code="LTZ1243",
            reg="LTZ1243",
            latest_journey_data={
                "MonitoredVehicleJourney": {
                    "OperatorRef": "TFLO",
                    "VehicleRef": "LTZ1243",
                }
            },
        )
        old_journey = VehicleJourney.objects.create(
            vehicle=vehicle,
            trip=trip,
            datetime="2021-03-17T17:00:00Z",
            date="2021-03-17",
            source=source,
        )
        journey = VehicleJourney.objects.create(
            vehicle=vehicle,
            trip=trip,
            datetime="2021-03-17T18:00:00Z",
            date="2021-03-17",
            source=source,
        )
        vehicle.latest_journey = journey
        vehicle.save(update_fields=["latest_journey"])

        fake_redis = fakeredis.FakeStrictRedis()
        with (
            patch("vehicles.views.redis_client", fake_redis),
            patch("api.views.redis_client", fake_redis),
            use_cassette(
                str(
                    Path(__file__).parent.parent
                    / "bustimes"
                    / "vcr"
                    / "tfl_vehicle.yaml"
                ),
                decode_compressed_response=True,
            ) as cassette,
        ):
            # not the vehicle's current journey - no live predictions
            response = self.client.get(
                f"/api/vehiclejourneys/{old_journey.id}/details/"
            )
            times = response.json()["trip"]["times"]
            self.assertNotIn("expected_arrival_time", times[0])
            self.assertEqual(cassette.play_count, 0)

            response = self.client.get(f"/api/vehiclejourneys/{journey.id}/details/")
            times = response.json()["trip"]["times"]
            # predictions for stops not in the trip are inserted, in order
            self.assertEqual(len(times), 12)
            self.assertEqual(times[0]["stop"]["atco_code"], "490004215M")
            self.assertEqual(times[0]["stop"]["name"], "Bow Church")
            self.assertEqual(times[0]["stop"]["location"], [-0.0204, 51.5287])
            self.assertEqual(times[1]["stop"]["name"], "Roman Road Market")
            self.assertIsNone(times[1]["stop"]["location"])
            self.assertEqual(times[2]["stop"]["atco_code"], "490010552N")
            self.assertEqual(times[2]["aimed_arrival_time"], "2021-03-17T18:55:00Z")
            self.assertEqual(times[2]["expected_arrival_time"], "2021-03-17T18:55:42Z")
            expected = [time["expected_arrival_time"] for time in times]
            self.assertEqual(expected, sorted(expected))
            self.assertEqual(cassette.play_count, 1)

        cache.clear()
        with (
            patch("vehicles.views.redis_client", fake_redis),
            patch("api.views.redis_client", fake_redis),
            patch(
                "api.views.requests.get", side_effect=requests.ConnectionError
            ) as mocked_get,
            self.assertLogs("api.views", "WARNING"),
        ):
            response = self.client.get(f"/api/vehiclejourneys/{journey.id}/details/")
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(
                "expected_arrival_time", response.json()["trip"]["times"][0]
            )
            # failure is cached
            self.client.get(f"/api/vehiclejourneys/{journey.id}/details/")
            mocked_get.assert_called_once()

    @override_settings(
        CACHES={
            "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
        },
    )
    def test_tfl_arrivals_none_matched(self):
        # trip from SIRI - just origin and destination, neither predicted
        origin = StopPoint(atco_code="490003637N", common_name="Barnet Hospital")
        dest = StopPoint(atco_code="490008296M", common_name="Nags Head")
        trip = Trip()
        trip.stops = [
            StopTime(stop=origin, departure=timedelta(hours=18, minutes=23)),
            StopTime(stop=dest),
        ]
        journey = VehicleJourney(trip=trip, date=date(2026, 10, 8))
        cache.set(
            "TflVehicle:LV74TJU",
            [
                {
                    "naptanId": "490009082S",
                    "stationName": "Leisure Way",
                    "expectedArrival": "2026-10-08T17:55:20Z",
                },
                {
                    "naptanId": "490015327S",
                    "stationName": "Granville Road",
                    "expectedArrival": "2026-10-08T17:54:17Z",
                },
            ],
        )

        VehicleJourneyViewSet.tfl_arrivals(journey, "LV74TJU")

        self.assertEqual(
            [stop_time.stop.common_name for stop_time in trip.stops],
            ["Barnet Hospital", "Granville Road", "Leisure Way", "Nags Head"],
        )

    @override_settings(
        CACHES={
            "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
        },
    )
    def test_tfl_arrivals_out_of_order(self):
        trip = Trip()
        trip.stops = [
            StopTime(
                stop=StopPoint(atco_code=atco_code, common_name=name),
                arrival=timedelta(hours=18, minutes=minute),
            )
            for atco_code, name, minute in (
                ("490003637N", "Barnet Hospital", 0),
                ("490009082S", "Leisure Way", 1),
                ("490008296M", "Nags Head", 5),
            )
        ]
        journey = VehicleJourney(code="51063", trip=trip, date=date(2026, 10, 8))
        cache.set(
            "TflVehicle:LV74TJU",
            [
                {
                    "naptanId": "490003637N",
                    "stationName": "Barnet Hospital",
                    "expectedArrival": "2026-10-08T17:00:10Z",
                    "tripId": "51063",
                },
                {
                    "naptanId": "490009082S",
                    "stationName": "Leisure Way",
                    "expectedArrival": "2026-10-08T17:00:05Z",
                    "tripId": "51063",
                },
                {
                    "naptanId": "490008296M",
                    "stationName": "Nags Head",
                    "expectedArrival": "2026-10-08T17:05:00Z",
                    "tripId": "51063",
                },
                # the vehicle's next trip
                {
                    "naptanId": "490009082S",
                    "stationName": "Leisure Way",
                    "expectedArrival": "2026-10-08T17:30:00Z",
                    "tripId": "51244",
                },
            ],
        )

        VehicleJourneyViewSet.tfl_arrivals(journey, "LV74TJU")

        self.assertEqual(
            [stop_time.stop.common_name for stop_time in trip.stops],
            ["Barnet Hospital", "Leisure Way", "Nags Head"],
        )
        self.assertEqual(
            [str(stop_time.expected_arrival_time) for stop_time in trip.stops],
            [
                "2026-10-08 18:00:10+01:00",
                "2026-10-08 18:00:10+01:00",
                "2026-10-08 18:05:00+01:00",
            ],
        )


def stop_time(lon, lat, heading):
    return SimpleNamespace(
        stop=SimpleNamespace(latlong=Point(lon, lat), get_heading=lambda: heading),
        arrival=None,
        departure=timedelta(hours=13, minutes=29),
    )


class ActualTimesTest(SimpleTestCase):
    def test_first_stop_wrong_heading(self):
        # C3 leaving Hayfield northbound, though the stop faces south
        stop_times = [
            stop_time(-6.5902, 53.370596, 180),
            stop_time(-6.589338, 53.372993, 0),
        ]
        when = datetime(2026, 12, 6, 13, 31, 32, tzinfo=UTC)
        later = datetime(2026, 12, 6, 13, 32, 50, tzinfo=UTC)
        VehicleJourneyViewSet.set_actual_times(
            stop_times,
            [
                {
                    "coordinates": [-6.59044, 53.37068],
                    "datetime": when,
                    "direction": 17,
                },
                {
                    "coordinates": [-6.5893, 53.3731],
                    "datetime": later,
                    "direction": 10,
                },
            ],
        )
        self.assertEqual(stop_times[0].actual_departure_time, when)
        self.assertEqual(stop_times[1].actual_departure_time, later)

    def test_out_and_back_then_depot(self):
        # up one side of a road and back down the other, then back up to the depot
        stop_times = [
            stop_time(0, 52, 0),
            stop_time(0, 52.005, 0),
            stop_time(0.0003, 52.005, 180),
            stop_time(0.0003, 52, 180),
        ]
        when = [datetime(2026, 12, 6, 20, minute, tzinfo=UTC) for minute in range(5)]
        VehicleJourneyViewSet.set_actual_times(
            stop_times,
            [
                {"coordinates": [0, 52], "datetime": when[0], "direction": 0},
                {"coordinates": [0, 52.005], "datetime": when[1], "direction": 0},
                {
                    "coordinates": [0.0003, 52.005],
                    "datetime": when[2],
                    "direction": 180,
                },
                {"coordinates": [0.0003, 52], "datetime": when[3], "direction": 180},
                {"coordinates": [0, 52.0051], "datetime": when[4], "direction": 0},
            ],
        )
        self.assertEqual([stop.actual_departure_time for stop in stop_times], when[:4])

    def test_in_progress_other_side_of_road(self):
        stop_times = [
            stop_time(0, 52, 0),
            stop_time(0, 52.003, 0),
            stop_time(0, 52.006, 0),
            stop_time(0.0002, 52.0045, 180),
            stop_time(0.0002, 52, 180),
        ]
        when = [datetime(2026, 12, 6, 10, minute, tzinfo=UTC) for minute in range(3)]
        VehicleJourneyViewSet.set_actual_times(
            stop_times,
            [
                {"coordinates": [0, 52], "datetime": when[0], "direction": 0},
                {"coordinates": [0, 52.003], "datetime": when[1], "direction": 0},
                {"coordinates": [0, 52.0045], "datetime": when[2], "direction": 0},
            ],
            in_progress=True,
        )
        self.assertEqual(stop_times[1].actual_departure_time, when[1])
        self.assertFalse(hasattr(stop_times[3], "actual_departure_time"))

    def test_finished_wrong_heading_last_stop(self):
        stop_times = [stop_time(0, 52, 0), stop_time(0, 52.003, 180)]
        when = [datetime(2026, 12, 6, 10, minute, tzinfo=UTC) for minute in range(2)]
        VehicleJourneyViewSet.set_actual_times(
            stop_times,
            [
                {"coordinates": [0, 52], "datetime": when[0], "direction": 0},
                {"coordinates": [0, 52.003], "datetime": when[1], "direction": 0},
            ],
        )
        self.assertEqual(stop_times[1].actual_departure_time, when[1])

    def test_long_wait_near_earlier_stop(self):
        stop_times = [stop_time(0, 52 + 0.003 * i, 0) for i in range(5)]
        start = datetime(2026, 12, 6, 10, tzinfo=UTC)
        locations = [
            {
                "coordinates": [0, 52 + 0.003 * i],
                "datetime": start + timedelta(minutes=i),
                "direction": 0,
            }
            for i in range(5)
        ] + [
            {
                "coordinates": [0, 52.003],
                "datetime": start + timedelta(minutes=10, seconds=10 * i),
                "direction": 180,
            }
            for i in range(100)
        ]
        VehicleJourneyViewSet.set_actual_times(stop_times, locations)
        self.assertEqual(
            [stop.actual_departure_time for stop in stop_times],
            [location["datetime"] for location in locations[:5]],
        )

    def test_add_directions(self):
        start = datetime(2026, 12, 6, 10, tzinfo=UTC)
        locations = [
            {"coordinates": coordinates, "datetime": start + timedelta(minutes=i)}
            for i, coordinates in enumerate(
                [
                    [0, 52],
                    [0, 52.0001],
                    [0, 52.001],
                    [0, 52.002],
                    [0, 52.0021],
                    [0.00001, 52.0021],
                    [0, 52.0021],
                    [0, 52.0021],
                    [0, 52.0021],
                    [0, 52.0021],
                ]
            )
        ]
        VehicleJourneyViewSet.add_directions(locations)
        self.assertEqual(
            [location["direction"] for location in locations],
            [None, 0, 0, 0, 0, 0, 0, 0, 0, None],
        )

    def test_dwell(self):
        stop_times = [stop_time(0, 52, 0), stop_time(0, 52.003, 0)]
        stop_times[0].arrival = timedelta(hours=9, minutes=55)
        start = datetime(2026, 12, 6, 10, tzinfo=UTC)
        locations = [
            {
                "coordinates": [0, latitude],
                "datetime": start + timedelta(minutes=i),
                "direction": 0,
            }
            for i, latitude in enumerate((51.9995, 52, 52, 52.0005, 52.003))
        ]
        VehicleJourneyViewSet.set_actual_times(stop_times, locations)
        self.assertEqual(stop_times[0].actual_arrival_time, locations[0]["datetime"])
        self.assertEqual(stop_times[0].actual_departure_time, locations[3]["datetime"])

    def test_circular_waiting_at_start(self):
        stop_times = [
            stop_time(0, 52, 0),
            stop_time(0, 52.003, 0),
            stop_time(0.003, 52.003, 0),
            stop_time(0.003, 52, 0),
            stop_time(0.0015, 51.999, 0),
            stop_time(0, 52, 0),
        ]
        start = datetime(2026, 12, 6, 10, tzinfo=UTC)
        locations = [
            {
                "coordinates": [0, 52],
                "datetime": start + timedelta(minutes=i),
                "direction": None,
            }
            for i in range(5)
        ]
        VehicleJourneyViewSet.set_actual_times(stop_times, locations, in_progress=True)
        self.assertEqual(
            [getattr(stop, "actual_departure_time", None) for stop in stop_times],
            [locations[-1]["datetime"], None, None, None, None, None],
        )

    def test_in_progress_diversion(self):
        stop_times = [stop_time(0, 52 + 0.003 * i, 0) for i in range(9)]
        start = datetime(2026, 12, 6, 10, tzinfo=UTC)
        coordinates = (
            [[0, 52], [0, 52.003]]
            + [[0.01, 52 + 0.003 * i] for i in range(2, 7)]
            + [[0, 52.021], [0, 52.024]]
        )
        locations = [
            {
                "coordinates": coords,
                "datetime": start + timedelta(minutes=i),
                "direction": 0,
            }
            for i, coords in enumerate(coordinates)
        ]
        VehicleJourneyViewSet.set_actual_times(stop_times, locations, in_progress=True)
        self.assertEqual(
            [getattr(stop, "actual_departure_time", None) for stop in stop_times],
            [locations[0]["datetime"], locations[1]["datetime"]]
            + [None] * 5
            + [locations[7]["datetime"], locations[8]["datetime"]],
        )

    def test_latest_journey_terminus_facing_other_way(self):
        stop_times = [
            stop_time(0, 52, 0),
            stop_time(0, 52.003, 0),
            stop_time(0, 52.006, 180),
        ]
        when = [datetime(2026, 12, 6, 10, minute, tzinfo=UTC) for minute in range(3)]
        VehicleJourneyViewSet.set_actual_times(
            stop_times,
            [
                {
                    "coordinates": [0, 52 + 0.003 * i],
                    "datetime": when[i],
                    "direction": 0,
                }
                for i in range(3)
            ],
            in_progress=True,
        )
        self.assertEqual(stop_times[2].actual_departure_time, when[2])
