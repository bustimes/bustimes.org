import datetime
from pathlib import Path
from shutil import ReadError
from unittest.mock import Mock, patch

import time_machine
import vcr
from django.core.management import call_command
from django.test import TestCase, override_settings

from busstops.models import AdminArea, DataSource, Operator, Region, Service, StopPoint
from vehicles.models import VehicleJourney

from ...download_utils import download_if_modified
from ...gtfs_utils import strip_common_block_prefixes
from ...models import Calendar, CalendarDate, Route, Trip

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


# test data in `GTFS_Mortons.zip`, `GTFS_Seamus_Doherty.zip` dirs (not zipfiles) in fixtures dir
@override_settings(DATA_DIR=FIXTURES_DIR)
class GTFSTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        """Make a GTFS feed (a zip file containing some text files)."""

        cls.leinster = Region.objects.create(id="LE", name="Leinster")
        cls.ulster = Region.objects.create(id="UL", name="Ulster")
        cls.dublin = AdminArea.objects.create(
            id=822, atco_code=822, region_id="LE", name="Dublin"
        )
        cls.south_dublin = AdminArea.objects.create(
            id=823, atco_code=823, region_id="LE"
        )
        cls.donegal = AdminArea.objects.create(id=853, atco_code=853, region_id="UL")

        # Create an existing operator (with a slightly different name) to test that it is re-used
        Operator.objects.create(
            noc="ie-132", name="Seumas Doherty", region=cls.leinster
        )

        # this should get updated later
        StopPoint.objects.create(
            atco_code="8220DB000759", common_name="Estadio Donnybrook", active=True
        )

        DataSource.objects.bulk_create(
            [
                DataSource(
                    name="Seamus Doherty",
                    url="https://www.transportforireland.ie/transitData/Data/GTFS_Seamus_Doherty.zip",
                ),
                DataSource(
                    name="Mortons",
                    url="https://www.transportforireland.ie/transitData/Data/GTFS_Mortons.zip",
                ),
                DataSource(
                    name="Wexford Bus",
                    url="https://www.transportforireland.ie/transitData/Data/GTFS_Wexford_Bus.zip",
                ),
            ]
        )

    def test_import_gtfs(self):
        with (
            vcr.use_cassette(
                str(FIXTURES_DIR / "google_transit_ie.yaml"),
            ) as cassette,
            self.assertLogs(
                "bustimes.management.commands.import_gtfs", "WARNING"
            ) as warnings,
        ):
            call_command("import_gtfs", ["Mortons", "Wexford Bus", "Seamus Doherty"])

            # trips no longer in the feed (e.g. yesterday's)
            route = Route.objects.first()
            tracked, untracked = Trip.objects.bulk_create(
                [
                    Trip(
                        route=route,
                        ticket_machine_code=code,
                        start=datetime.timedelta(hours=9),
                        end=datetime.timedelta(hours=10),
                    )
                    for code in ("tracked", "untracked")
                ]
            )
            VehicleJourney.objects.create(
                datetime="2017-06-06T09:00:00Z",
                date="2017-06-06",
                source=route.source,
                trip=tracked,
            )

            cassette.rewind()

            # import a second time - test that it's OK if stuff already exists
            call_command("import_gtfs", ["Mortons", "Wexford Bus", "Seamus Doherty"])

        # tracked trip detached from its route, like import_transxchange does
        tracked.refresh_from_db()
        self.assertIsNone(tracked.route)
        self.assertFalse(Trip.objects.filter(id=untracked.id).exists())

        self.assertEqual(
            warnings.output,
            [
                (
                    "WARNING:bustimes.management.commands.import_gtfs:"
                    "trip 2868_105 has no stop times"
                ),
                (
                    "WARNING:bustimes.management.commands.import_gtfs:"
                    "trip 2868_105 has no stop times"
                ),
            ],
        )

        # stops
        self.assertEqual(StopPoint.objects.count(), 267)
        stop = StopPoint.objects.get(atco_code="822000153")
        self.assertEqual(stop.common_name, "Terenure Library")
        self.assertEqual(stop.admin_area_id, 822)

        self.assertEqual(Operator.objects.count(), 3)
        self.assertEqual(
            Operator.objects.filter(service__current=True).distinct().count(), 3
        )

        # small timetable
        with time_machine.travel("2017-06-07"):
            response = self.client.get("/services/165")
        timetable = response.context_data["timetable"]
        self.assertEqual(str(timetable.groupings[0]), "To Citywest Road")
        self.assertEqual(str(timetable.groupings[1]), "To Ailesbury Road")
        self.assertEqual(str(timetable.groupings[0].rows[0].times), "[07:45]")
        self.assertEqual(str(timetable.groupings[0].rows[4].times), "[07:52]")
        self.assertEqual(str(timetable.groupings[0].rows[6].times), "[08:01]")
        self.assertEqual(str(timetable.groupings[1].rows[0].times), "[17:20]")
        self.assertEqual(str(timetable.groupings[1].rows[6].times), "[17:45]")
        self.assertEqual(str(timetable.groupings[1].rows[-1].times), "[18:25]")
        self.assertEqual(len(timetable.groupings[0].rows), 18)
        self.assertEqual(len(timetable.groupings[1].rows), 14)
        # trip_headsign "Drop Off" replaced with the first stop_headsign
        self.assertEqual(
            Trip.objects.get(ticket_machine_code="2.Mo-Fr.20-165-y11-1.2.I").headsign,
            "Ailesbury Road",
        )

        self.assertContains(
            response,
            '<a href="https://www.transportforireland.ie/transitData/PT_Data.html#:~:text=Mortons" rel="nofollow">'
            "National Transport Authority</a>",
        )

        for day in (
            datetime.date(2017, 6, 11),
            datetime.date(2017, 12, 25),
            datetime.date(2015, 12, 3),
            datetime.date(2020, 12, 3),
        ):
            with time_machine.travel(day):
                with self.assertNumQueries(18):
                    response = self.client.get(f"/services/165?date={day}")
                timetable = response.context_data["timetable"]
                self.assertEqual(day, timetable.date)
                self.assertEqual(timetable.groupings, [])

        # big timetable
        service = Service.objects.get(route__code="21-963-1-y11-1")
        self.assertEqual(service.mode, "bus")
        timetable = service.get_timetable(datetime.date(2017, 6, 7)).render()
        # a missing trip_headsign should leave the headsign null, not "<NA>"
        self.assertEqual(str(timetable.groupings[0]), "Outbound")
        self.assertEqual(
            str(timetable.groupings[0].rows[0].times), "['', 10:15, '', 14:15, 17:45]"
        )
        self.assertEqual(
            str(timetable.groupings[0].rows[1].times), "['', 10:20, '', 14:20, 17:50]"
        )
        self.assertEqual(
            str(timetable.groupings[0].rows[2].times), "['', 10:22, '', 14:22, 17:52]"
        )

        # self.assertTrue(service.geometry)

        # block_id missing or <NA> should not result in the string "<NA>"
        trip = Trip.objects.get(ticket_machine_code="2.Mo-Fr.21-963-1-y11-1.2.O")
        self.assertIsNone(trip.block)

        self.assertEqual(str(service.source), "Seamus Doherty")

        # admin area
        res = self.client.get(self.dublin.get_absolute_url())
        self.assertContains(res, "Bus services in Dublin", html=True)
        self.assertContains(res, "/services/165")

        # check that the common_name and latlong of the existing stop were updated
        stop = StopPoint.objects.get(atco_code="8220DB000759")
        self.assertEqual(stop.common_name, "Donnybrook, Old Wesley Rugby Football Club")
        self.assertEqual(
            str(stop.latlong), "SRID=4326;POINT (-6.23334551683733 53.3203488508422)"
        )

    @override_settings(USER_AGENT="bustimes.org")
    def test_download_if_modified(self):
        path = Path("poop.txt")
        url = "https://bustimes.org/favicon.ico"
        source = DataSource.objects.create(url=url)

        path.unlink(missing_ok=True)

        cassette = str(FIXTURES_DIR / "download_if_modified.yaml")

        with vcr.use_cassette(cassette, match_on=["uri", "headers"]) as cassette:
            changed, when = download_if_modified(path, source)
            self.assertTrue(changed)
            self.assertEqual(str(when), "2024-09-06 13:11:02+00:00")
            self.assertEqual(source.etag, 'W/"66daf156-37b"')

            changed, when = download_if_modified(path, source)
            self.assertFalse(changed)

        session = Mock()
        session.get.return_value = Mock(ok=False, status_code=503, headers={})
        with self.assertLogs("bustimes.download_utils", "ERROR"):
            changed, when = download_if_modified(path, source, session)
        self.assertIsNone(changed)

        self.assertTrue(path.exists())
        path.unlink()

    def test_handle(self):
        with (
            patch(
                "bustimes.management.commands.import_gtfs.download_if_modified",
                return_value=(True, None),
                raise_exception=True,
            ),
            patch(
                "bustimes.management.commands.import_gtfs.Command.handle_zipfile",
                side_effect=ReadError("bad zipfile"),
            ),
            self.assertLogs("bustimes.management.commands.import_gtfs", "ERROR"),
        ):
            call_command("import_gtfs", "Wexford Bus")

        self.assertFalse(Route.objects.all())


class StripCommonBlockPrefixesTest(TestCase):
    def test_strip_common_block_prefixes(self):
        old = Calendar.objects.create(start_date="2026-12-05", end_date="2026-12-12")
        new = Calendar.objects.create(start_date="2026-12-13", end_date="2027-06-27")
        extended = Calendar.objects.create(
            start_date="2026-12-05", end_date="2026-12-12"
        )
        CalendarDate.objects.create(
            calendar=extended,
            start_date="2026-12-14",
            end_date="2026-12-14",
            operation=True,
        )
        open_ended = Calendar.objects.create(start_date="2026-12-05")

        def trip(operator_id, trip_id, block, calendar=new):
            return Trip(
                operator_id=operator_id,
                ticket_machine_code=trip_id,
                block=block,
                calendar=calendar,
            )

        trips = [
            trip("ie-978", "6088_1", "6088_7778195_2441042"),
            trip("ie-978", "6088_2", "6088_7778195_2441042"),
            trip("ie-978", "6088_3", "6088_7778195_4255_7778195_Txc1"),
            # consecutive timetables
            trip("ie-01", "6067_1", "6067_7778208_10088801", old),
            trip("ie-01", "6091_1", "6091_7778208_10088801"),
            trip("ie-01", "6091_2", None),
            # overlapping timetables, thanks to an extra date
            trip("ie-02", "6067_1", "6067_7778209_1", extended),
            trip("ie-02", "6091_1", "6091_7778209_1"),
            # overlapping timetables, open-ended
            trip("ie-03", "6067_1", "6067_7778210_1", open_ended),
            trip("ie-03", "6091_1", "6091_7778210_1"),
            # different middle bits
            trip("ie-04", "6067_1", "6067_7778211_1", old),
            trip("ie-04", "6091_1", "6091_7778212_2"),
            # doesn't match trip_id
            trip("ie-526", "6002_1", "6003_7778001_1"),
            trip("ie-526", "6003_1", "6003_7778001_2"),
            # not that format at all
            trip("FY-PE", "FY85_1", "FY85"),
        ]
        strip_common_block_prefixes(trips)
        self.assertEqual(
            [trip.block for trip in trips],
            [
                "2441042",
                "2441042",
                "4255_7778195_Txc1",
                "10088801",
                "10088801",
                None,
                "6067_7778209_1",
                "6091_7778209_1",
                "6067_7778210_1",
                "6091_7778210_1",
                "6067_7778211_1",
                "6091_7778212_2",
                "6003_7778001_1",
                "6003_7778001_2",
                "FY85",
            ],
        )
