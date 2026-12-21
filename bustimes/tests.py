from datetime import UTC, date, datetime, timedelta, timezone

import time_machine
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings

from busstops.models import DataSource, Service, StopPoint
from vehicles.models import Livery, Vehicle, VehicleCode, VehicleJourney

from .management.commands import import_transxchange
from .models import (
    Calendar,
    CalendarDate,
    Garage,
    Route,
    StopTime,
    TimetableDataSource,
    Trip,
    Version,
)
from .timetables import Grouping
from .utils import get_active_route_ids, get_descriptions
from .views import stop_time_json


def active_routes(routes, when):
    return Route.objects.filter(id__in=[route.id for route in routes]).active_on(when)


class BusTimesTest(TestCase):
    def test_tfl_vehicle_view(self):
        DataSource.objects.create(id=7, name="London")
        Livery.objects.create(id=262, name="London", colours="#dc241f", published=True)
        v = Vehicle.objects.create(code="LTZ1243", reg="LTZ1243")
        VehicleCode.objects.create(vehicle=v, code="TFLO:LTZ1243", scheme="BODS")

        with self.assertNumQueries(1):
            response = self.client.get("/vehicles/tfl/LTZ1243")
        self.assertRedirects(response, f"/vehicles/{v.slug}")

    def test_calendar(self):
        calendar = Calendar(
            start_date=date(2021, 1, 3),
        )

        self.assertEqual("", str(calendar))

        calendar.wed = True
        calendar.thu = True
        calendar.fri = True
        self.assertEqual("Wednesday to Friday", str(calendar))

        calendar.wed = False
        calendar.thu = False
        calendar.fri = False
        calendar.mon = True
        self.assertEqual("Mondays", str(calendar))

        calendar.tue = True
        self.assertEqual("Mondays and Tuesdays", str(calendar))

        calendar.sat = True
        self.assertEqual("Mondays, Tuesdays and Saturdays", str(calendar))

        calendar.mon = False
        calendar.sat = False
        calendar.wed = True

        calendar.start_date = date(2020, 2, 5)
        calendar.end_date = date(2020, 2, 10)
        self.assertEqual("Tuesdays and Wednesdays", str(calendar))
        calendar.bank_holiday_exclusions = [date(2021, 1, 2)]
        calendar.bank_holiday_inclusions = []
        calendar.save()
        self.assertEqual(
            "Wednesday 5 February 2020 only", calendar.describe_for_timetable()
        )
        calendar.end_date = None
        self.assertEqual(
            "Tuesdays and Wednesdays",
            calendar.describe_for_timetable(),
        )
        calendar.bank_holiday_exclusions = [date(2021, 1, 5)]
        self.assertEqual(
            "Tuesdays and Wednesdays (not 5 January)",
            calendar.describe_for_timetable(),
        )
        self.assertFalse(calendar.allows(date(2021, 1, 5)))
        self.assertTrue(calendar.allows(date(2021, 1, 6)))
        calendar.bank_holiday_exclusions = [
            date(2024, 12, 24),
            date(2024, 12, 25),
            date(2024, 12, 26),
            date(2025, 1, 1),
        ]
        self.assertEqual(
            "Tuesdays and Wednesdays (not 24 or 25 December or 1 January)",
            calendar.describe_for_timetable(),
        )
        calendar.bank_holiday_inclusions = [date(2021, 1, 2)]
        calendar.bank_holiday_exclusions = []
        self.assertEqual(
            "Tuesdays and Wednesdays (and Saturday 2 January) from Wednesday 5 February 2020",
            calendar.describe_for_timetable(date(2020, 1, 1)),
        )
        # before start date
        calendar.bank_holiday_inclusions = [date(2020, 1, 4)]
        calendar.bank_holiday_exclusions = [date(2020, 1, 1)]
        self.assertEqual(
            "Tuesdays and Wednesdays from Wednesday 5 February 2020",
            calendar.describe_for_timetable(date(2019, 12, 20)),
        )
        calendar.bank_holiday_inclusions = [date(2021, 1, 2)]
        calendar.bank_holiday_exclusions = []

        calendar.summary = "Toby Young School of Assholery days"
        self.assertEqual(
            "Tuesdays and Wednesdays, Toby Young School of Assholery days",
            str(calendar),
        )

        calendar.summary = ""
        calendar.tue = False
        calendar.wed = False
        calendar.sat = True
        calendar.start_date = date(
            2022, 6, 12
        )  # a Sunday – won't actually operate til Saturday...
        self.assertEqual(
            "Saturdays from Saturday 18 June 2022",
            calendar.describe_for_timetable(date(2022, 6, 10)),
        )
        self.assertEqual(
            "Saturdays",  # (from this Saturday, no need to specify)
            calendar.describe_for_timetable(date(2022, 6, 16)),
        )

        calendar.bank_holiday_inclusions = []
        calendar.mon = True
        calendar.tue = True
        calendar.wed = True
        calendar.thu = True
        calendar.fri = True
        calendar.end_date = date(2022, 7, 29)
        self.assertEqual(
            "Monday to Saturday until Friday 29 July 2022",
            calendar.describe_for_timetable(date(2022, 7, 20)),
        )

        calendar.save()
        CalendarDate.objects.create(
            start_date=date(2022, 7, 22),
            end_date=date(2022, 7, 22),
            operation=False,
            calendar=calendar,
        )
        CalendarDate.objects.create(
            start_date=date(2022, 7, 24),  # "and Sunday 24 July"
            end_date=date(2022, 7, 24),
            operation=True,
            special=True,
            calendar=calendar,
        )

        # calendar date outside calendar date range – should have no effect
        CalendarDate.objects.create(
            start_date=date(2022, 8, 28),
            end_date=date(2022, 8, 29),
            operation=False,
            calendar=calendar,
        )
        self.assertEqual(
            "Monday to Saturday (not Friday 22 July) (and Sunday 24 July) until Friday 29 July 2022",
            calendar.describe_for_timetable(date(2022, 7, 20)),
        )

    def test_trip(self):
        trip = Trip()

        trip.start = timedelta(hours=10, minutes=47, seconds=30)
        trip.end = timedelta(hours=11, minutes=00, seconds=00)
        self.assertEqual(
            trip.start_datetime(date(2021, 6, 20)),
            datetime(2021, 6, 20, 10, 47, 30, tzinfo=timezone(timedelta(hours=1))),
        )
        self.assertEqual(
            trip.end_datetime(date(2021, 6, 20)),
            datetime(2021, 6, 20, 11, tzinfo=timezone(timedelta(hours=1))),
        )
        self.assertEqual(
            trip.start_datetime(date(2021, 11, 1)),
            datetime(2021, 11, 1, 10, 47, 30, tzinfo=timezone(timedelta())),
        )

        trip.start = timedelta(hours=25, minutes=47, seconds=30)
        self.assertEqual(
            trip.start_datetime(date(2021, 6, 20)),
            datetime(2021, 6, 21, 1, 47, 30, tzinfo=timezone(timedelta(hours=1))),
        )
        self.assertEqual(
            trip.start_datetime(date(2021, 10, 31)),
            datetime(2021, 11, 1, 1, 47, 30, tzinfo=timezone(timedelta())),
        )

        self.assertEqual(str(trip), "01:47⁺¹")

        trip.save()

        response = self.client.get(trip.get_absolute_url())
        self.assertContains(response, '"11:00:00"')

    def test_stop_time(self):
        time = StopTime(departure=timedelta(hours=10, minutes=47, seconds=30))
        self.assertEqual(str(time), "10:47")

        time.arrival = timedelta(hours=10, minutes=30, seconds=2)
        time.departure = None
        self.assertEqual(
            time.departure_or_arrival(), timedelta(hours=10, minutes=30, seconds=2)
        )

    def test_stop_time_json_trip_without_route(self):
        trip = Trip(start=timedelta(hours=13), end=timedelta(hours=14))
        stop_time = StopTime(trip=trip, departure=timedelta(hours=13, minutes=30))

        json = stop_time_json(stop_time, date(2026, 9, 18))

        self.assertEqual(json["service"]["line_name"], "")
        self.assertEqual(
            json["aimed_departure_time"].isoformat(), "2026-09-18T13:30:00+01:00"
        )

    def test_get_parts(self):
        source = DataSource.objects.create(name="FECS")
        service = Service.objects.create(line_name="1")
        route_1 = Route.objects.create(
            source=source, service=service, line_name="1", code="1", service_code="A"
        )
        route_2 = Route.objects.create(
            source=source, service=service, line_name="1", code="2", service_code="B"
        )
        weekdays = Calendar.objects.create(
            mon=True, tue=True, wed=True, thu=True, fri=True, start_date="2026-01-01"
        )
        mondays = Calendar.objects.create(mon=True, start_date="2026-01-01")
        stops = StopPoint.objects.bulk_create(
            [StopPoint(atco_code=code, active=True) for code in "abc"]
        )
        trip_1 = Trip.objects.create(
            route=route_1,
            calendar=weekdays,
            start=timedelta(hours=9),
            end=timedelta(hours=9, minutes=30),
        )
        trip_2 = Trip.objects.create(
            route=route_2,
            calendar=mondays,
            start=timedelta(hours=9, minutes=35),
            end=timedelta(hours=10),
        )
        StopTime.objects.bulk_create(
            [
                StopTime(trip=trip_1, stop=stops[0], departure=trip_1.start),
                StopTime(trip=trip_1, stop=stops[1], arrival=trip_1.end),
                StopTime(trip=trip_2, stop=stops[1], departure=trip_2.start),
                StopTime(trip=trip_2, stop=stops[2], arrival=trip_2.end),
            ]
        )
        monday = date(2026, 10, 12)

        def get_parts():
            trip = Trip.objects.select_related("calendar", "route__service").get(
                id=trip_1.id
            )
            with self.assertNumQueries(3 if trip.route.service.trip_chaining else 0):
                return trip.get_parts(monday)

        self.assertEqual(get_parts(), [trip_1])

        # detected on import (but not merged, because different calendars)
        command = import_transxchange.Command()
        command.source = source
        self.assertEqual(command.merge_split_trips(service.id), "split")
        Service.objects.filter(id=service.id).update(trip_chaining="split")
        self.assertEqual(get_parts(), [trip_1, trip_2])

        # route number and journey number change, same registration
        Route.objects.filter(id=route_2.id).update(line_name="2", service_code="A")
        self.assertEqual(command.merge_split_trips(service.id), "")
        self.assertEqual(get_parts(), [trip_1])
        Service.objects.filter(id=service.id).update(trip_chaining="any")
        self.assertEqual(get_parts(), [trip_1, trip_2])

        # same calendar - merged into one trip
        Route.objects.filter(id=route_2.id).update(line_name="1", service_code="B")
        Trip.objects.filter(id=trip_2.id).update(calendar=weekdays)
        self.assertEqual(command.merge_split_trips(service.id), "merge")
        self.assertEqual(Trip.objects.get().stoptime_set.count(), 3)

    def test_get_descriptions_dominoes(self):
        routes = [
            Route(
                origin="Bristol Bus Station",
                via="Temple Meads Station, Whitchurch, Pensford, Wells, Glastonbury",
                destination="Wells Bus Station",
            ),
            Route(
                origin="Wells Bus Station",
                via="Glastonbury, Street, Ilchester",
                destination="Yeovil Bus Station",
            ),
        ]
        self.assertEqual(
            get_descriptions(routes),
            (
                (),
                [("Bristol Bus Station", "Wells Bus Station", "Yeovil Bus Station")],
            ),
        )

    @override_settings(
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
    )
    def test_get_active_route_ids_cache(self):
        source = DataSource.objects.create(name="Lynx")
        service = Service.objects.create(line_name="55")
        route = Route.objects.create(
            service=service, source=source, code="1", start_date=date(2022, 2, 1)
        )

        def get_ids():
            routes = Route.objects.filter(service=service).with_service_modified_at()
            return get_active_route_ids(routes, date(2022, 1, 1))

        self.assertEqual(get_ids(), [])  # not started yet

        route.start_date = date(2021, 1, 1)
        route.save()
        with self.assertNumQueries(1):  # just the routes - result is cached
            self.assertEqual(get_ids(), [])

        service.save()  # e.g. reimported
        self.assertEqual(get_ids(), [route.id])

    @time_machine.travel("2026-11-05")
    def test_undated_timetable_superseded_route(self):
        source = DataSource.objects.create(name="First")
        service_7x = Service.objects.create(line_name="7X")
        service_7 = Service.objects.create(line_name="7")
        calendar = Calendar.objects.create(
            mon=True,
            tue=True,
            wed=True,
            thu=True,
            fri=True,
            sat=False,
            sun=False,
            start_date=date(2026, 10, 18),
        )
        route_7x = Route.objects.create(
            service=service_7x,
            source=source,
            code="7-2026-10-18",
            line_name="7X",
            service_code="PH0007007:33",
            revision_number=402,
            start_date=date(2026, 10, 18),
        )
        Trip.objects.create(
            route=route_7x,
            calendar=calendar,
            start=timedelta(hours=6),
            end=timedelta(hours=7),
        )

        self.assertEqual(service_7x.get_timetable().routes, [route_7x])

        # the 7X has been dropped from the newer revision
        route_7 = Route.objects.create(
            service=service_7,
            source=source,
            code="7-2026-11-01",
            line_name="7",
            service_code="PH0007007:33",
            revision_number=403,
            start_date=date(2026, 11, 1),
        )
        Trip.objects.create(
            route=route_7,
            calendar=calendar,
            start=timedelta(hours=6),
            end=timedelta(hours=7),
        )
        service_7x.save()
        self.assertEqual(service_7x.get_timetable().routes, [])

        # an ended route is kept if nothing else is active...
        route_7x.end_date = date(2026, 10, 31)
        route_7x.save()
        service_7x.save()
        self.assertEqual(service_7x.get_timetable().routes, [route_7x])

        # ...but not if something is
        ended_7 = Route.objects.create(
            service=service_7,
            source=source,
            code="7-2026-10-18-b",
            line_name="7",
            service_code="PH0007007:33",
            revision_number=402,
            start_date=date(2026, 10, 18),
            end_date=date(2026, 10, 31),
        )
        # and a future revision is kept
        future_7 = Route.objects.create(
            service=service_7,
            source=source,
            code="7-2026-11-15",
            line_name="7",
            service_code="PH0007007:33",
            revision_number=404,
            start_date=date(2026, 11, 15),
        )
        service_7.save()
        routes = service_7.get_timetable().routes
        self.assertEqual(routes, [route_7, future_7])
        self.assertNotIn(ended_7, routes)

    def test_get_routes(self):
        sources = DataSource.objects.bulk_create(
            [
                DataSource(name="Lynx A"),
                DataSource(name="Lynx B"),
                DataSource(name="Leith Lynx"),
                DataSource(name="Ticketer", url=""),
            ]
        )
        service = Service.objects.create(line_name="55")

        routes = [
            Route(
                service=service,
                description="1",
                code="1",
                service_code="55",
                revision_number=3,
                source=sources[0],
                start_date=date(2022, 2, 1),
            ),
            Route(
                service=service,
                description="2",
                code="2",
                service_code="55",
                revision_number=3,
                source=sources[1],
                start_date=date(2022, 2, 1),
            ),
            Route(
                service=service,
                description="3",
                code="3",
                service_code="55",
                revision_number=4,
                source=sources[0],
                start_date=date(2022, 3, 1),
            ),
            Route(
                service=service,
                description="4",
                service_code="55",
                code="4",
                revision_number=4,
                source=sources[0],
                start_date=date(2022, 3, 1),
            ),
            Route(
                service=service,
                description="5",
                code="5",
                revision_number=5,
                source=sources[2],
                start_date=date(2022, 4, 1),
                end_date=date(2022, 4, 4),
            ),
            # Ticketer:
            Route(
                service=service,
                description="5B",
                service_code="PF0002189:81",
                code="KCTB_5B_KCTBPF0002189815B_20220113_-_1d735f37-ef5d-4b8c-b853-c418e6c48882.xml",
                revision_number=3,
                source=sources[3],
            ),
            Route(
                service=service,
                description="5BH",
                service_code="PF0002189:81",
                code="KCTB_5BH_KCTBPF0002189815B_20220113_-_b282207a-ed52-4cdf-a4e0-17f4bd6b7a55.xml",
                revision_number=5,
                source=sources[3],
            ),
        ]
        Route.objects.bulk_create(routes)

        # maximum revision number for each source
        self.assertEqual(
            list(active_routes(routes[:5], when=date(2022, 4, 4))), routes[1:5]
        )

        # Ticketer filename - treat '5B' and '5BH' despite having the same service_code
        self.assertEqual(
            list(active_routes(routes[5:7], when=date(2022, 4, 4))), routes[5:7]
        )

        # # from_date - include future versions
        # self.assertEqual(
        #     active_routes(routes[2:4], from_date=date(2022, 4, 3)), routes[2:4]
        # )
        # self.assertEqual(
        #     active_routes(routes[2:4], from_date=date(2022, 4, 4)), routes[2:4]
        # )
        # # ignore old versions:
        # self.assertEqual(
        #     active_routes(routes[2:4], from_date=date(2022, 4, 5)), routes[3:4]
        # )

        routes = [
            Route(
                service=service,
                code="6",
                source=sources[0],
                revision_number=171,
                start_date=date(2023, 2, 26),
            ),
            Route(
                service=service,
                code="7",
                source=sources[0],
                revision_number=165,
                start_date=date(2023, 2, 19),
            ),
            Route(
                service=service,
                code="8",
                source=sources[0],
                revision_number=172,
                start_date=date(2023, 3, 5),
            ),
        ]
        Route.objects.bulk_create(routes)

        self.assertQuerySetEqual(
            active_routes(routes, when=date(2023, 2, 22)), routes[1:2]
        )
        self.assertQuerySetEqual(
            active_routes(routes, when=date(2023, 3, 22)), routes[2:]
        )

        # a soft-deleted route (no service) with a higher revision number
        # should not suppress the current route
        Route.objects.create(
            service=None,
            code="9",
            source=sources[0],
            revision_number=173,
            start_date=date(2023, 3, 5),
        )
        self.assertQuerySetEqual(
            active_routes(routes, when=date(2023, 3, 22)),
            routes[2:],
        )

    def test_get_routes_tfl(self):
        source = DataSource.objects.create(id=1, name="L")
        service = Service.objects.create(slug="bus-34")

        routes = [
            Route(
                service_code="86-683-_-y05-60196",
                code="tfl_86-683-_-y05-60196",
                revision_number=3,
                start_date=date(2023, 2, 11),
                source=source,
                service=service,
            ),
            Route(
                service_code="86-683-_-y05-60197",
                code="tfl_86-683-_-y05-60197",  # highest Service Change Number in filename
                revision_number=3,
                start_date=date(2023, 2, 11),
                source=source,
                service=service,
            ),
            Route(
                service_code="86-683-_-y05-59862",
                code="tfl_86-683-_-y05-59862",
                revision_number=3,
                start_date=date(2023, 2, 11),
                source=source,
                service=service,
            ),
        ]
        Route.objects.bulk_create(routes)

        gotten_routes = active_routes(routes, when=date(2023, 2, 12))
        self.assertEqual(len(gotten_routes), 1)
        self.assertEqual(gotten_routes[0].code, "tfl_86-683-_-y05-60197")
        self.assertEqual(gotten_routes[0], routes[1])

    def test_get_routes_passenger(self):
        tds = TimetableDataSource.objects.create()
        ds = DataSource.objects.create(id=1, name="McGill", source=tds)
        versions = Version.objects.bulk_create(
            [
                Version(
                    source=tds,
                    name="mcgills_1714387585.zip",
                    start_date=date(2024, 5, 6),
                    end_date=date(2024, 5, 7),
                ),
                Version(
                    source=tds,
                    name="mcgills_1714388037.zip",
                    start_date=date(2024, 5, 13),
                    end_date=date(2025, 5, 14),
                ),
                Version(
                    source=tds,
                    name="mcgills_1714389553.zip",
                    start_date=date(2024, 4, 29),
                    end_date=date(2025, 4, 30),
                ),
            ]
        )
        routes = Route.objects.bulk_create(
            [
                Route(
                    version=versions[0],
                    code="mcgills_1714387585.zip/foo.xml",  # starts 2024-05-06
                    source=ds,
                    line_name="1",
                ),
                Route(
                    version=versions[1],
                    code="mcgills_1714388037.zip/foo.xml",  # starts 2024-05-13
                    source=ds,
                    line_name="2",
                ),
                Route(
                    version=versions[2],
                    code="mcgills_1714389553.zip/foo.xml",  # starts 2024-04-29
                    source=ds,
                    line_name="3",
                ),
            ]
        )

        self.assertQuerySetEqual(active_routes(routes, date(2024, 4, 1)), [])
        self.assertQuerySetEqual(active_routes(routes, date(2024, 4, 29)), [routes[2]])
        self.assertQuerySetEqual(active_routes(routes, date(2024, 5, 6)), [routes[0]])
        self.assertQuerySetEqual(active_routes(routes, date(2024, 5, 14)), [routes[1]])

        # two versions covering the same dates - the one with the higher
        # timestamp in its name wins (most recently published .zip)
        extra_versions = Version.objects.bulk_create(
            [
                Version(
                    source=tds,
                    name="mcgills_1714389999.zip",
                    start_date=date(2024, 4, 29),
                    end_date=date(2025, 4, 30),
                ),
            ]
        )
        extra_routes = Route.objects.bulk_create(
            [
                Route(
                    version=extra_versions[0],
                    code="mcgills_1714389999.zip/foo.xml",
                    source=ds,
                    line_name="3",
                ),
            ]
        )
        self.assertQuerySetEqual(
            active_routes(routes + extra_routes, date(2024, 4, 29)), [extra_routes[0]]
        )

        # a higher revision in a future version doesn't supersede the current one yet
        future = Version.objects.create(
            source=tds,
            name="mcgills_1714399999.zip",
            start_date=date(2024, 6, 1),
            end_date=date(2025, 6, 1),
        )
        future_route = Route.objects.create(
            version=future,
            code="mcgills_1714399999.zip/foo.xml",
            source=ds,
            service=Service.objects.create(line_name="2"),
            line_name="2",
            revision_number=1,
            start_date=date(2024, 1, 1),
        )
        routes.append(future_route)
        self.assertQuerySetEqual(active_routes(routes, date(2024, 5, 14)), [routes[1]])
        self.assertQuerySetEqual(
            active_routes(routes, date(2024, 6, 1)), [future_route]
        )

        # a lower revision in a newer version still applies (SNDR 46)
        future_route.revision_number = 0
        future_route.save(update_fields=["revision_number"])
        Route.objects.filter(id=routes[1].id).update(
            service=future_route.service, revision_number=3, start_date=date(2024, 1, 1)
        )
        self.assertQuerySetEqual(
            active_routes(routes, date(2024, 6, 1)), [future_route]
        )

    def test_garage(self):
        garage = Garage(code="LOW", name="LOWESTOFT TOWN")
        self.assertEqual(str(garage), "Lowestoft Town")
        garage.name = "LOW"
        self.assertEqual(str(garage), "LOW")

    def test_timetable_data_source_search(self):
        source = TimetableDataSource(name="Lynx")

        for search in (
            "",
            "LYNX",
            "noc=LYNX",
            "noc=LYNX&adminArea=092",
            "search=Lynx",
        ):
            source.search = search
            source.full_clean()

        for search, error in (
            ("lynx", "'lynx' is not a NOC or a query string"),
            ("LYNXES", "'LYNXES' is not a NOC or a query string"),
            ("nocc=LYNX&noc=LYNX", "nocc is not one of"),
            ("Search=lynx", "Search is not one of"),
        ):
            source.search = search
            with self.assertRaises(ValidationError) as context:
                source.full_clean()
            self.assertIn(error, context.exception.message_dict["search"][0])

    def test_vehicles_by_date(self):
        source = DataSource.objects.create(name="Test")
        trips = [
            Trip.objects.create(start=timedelta(minutes=30), end=timedelta(hours=1)),
            Trip.objects.create(start=timedelta(hours=9), end=timedelta(hours=10)),
        ]
        vehicle = Vehicle.objects.create(code="1")
        journey = VehicleJourney.objects.create(
            trip=trips[0],
            vehicle=vehicle,
            source=source,
            datetime=datetime(2026, 6, 20, 23, 30, tzinfo=UTC),
            date=date(2026, 6, 21),
        )

        grouping = Grouping(False, None)
        grouping.trips = trips

        self.assertEqual(
            list(grouping.vehicles_by_date()),
            [(date(2026, 6, 21), [journey, None])],
        )
