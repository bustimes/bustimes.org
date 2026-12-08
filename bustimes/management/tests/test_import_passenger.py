from datetime import date
from pathlib import Path
from unittest.mock import patch

import time_machine
from django.core.management import call_command
from django.test import TestCase, override_settings
from vcr import use_cassette

from busstops.models import DataSource, Operator, Region, Service

from ...models import Route, TimetableDataSource, Version
from ..commands.import_passenger import archive_old_versions, is_superseded


class ImportPassengerTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        sw = Region.objects.create(pk="SW", name="South West")
        Operator.objects.create(noc="BLUS", region=sw, name="Bluestar")
        Operator.objects.create(noc="UNIL", region=sw, name="Unilink")

    @time_machine.travel("2022-03-24")
    def test_import(self):
        fixtures_dir = Path(__file__).resolve().parent / "fixtures"
        TimetableDataSource.objects.create(
            active=True,
            url="https://data.discoverpassenger.com/operator/unilink",
            name="Unilink",
        )

        with (
            override_settings(DATA_DIR=fixtures_dir),
            use_cassette(
                str(fixtures_dir / "passenger.yaml"), decode_compressed_response=True
            ),
            patch("bustimes.management.commands.import_passenger.write_file"),
            self.assertRaises(FileNotFoundError),
            self.assertLogs("bustimes.management.commands.import_bod_timetables") as cm,
        ):
            call_command("import_passenger")

        self.assertEqual(
            cm.output,
            [
                "INFO:bustimes.management.commands.import_bod_timetables:Unilink",
                "INFO:bustimes.management.commands.import_bod_timetables:unilink_1648047602.zip",
            ],
        )

        self.assertFalse(Route.objects.all())

        self.assertEqual(
            list(
                Version.objects.order_by("start_date").values_list(
                    "start_date", "end_date"
                )
            ),
            [
                (date(2022, 3, 27), date(2022, 4, 23)),
                (date(2022, 4, 24), date(2022, 6, 18)),
            ],
        )

        source = DataSource.objects.get()
        route = Route(
            code="gocornwallbus_1653042367.zip/TXC Export 20220520-1013.xml#SER23"
        )
        # date from timestamp in code (1653042367)
        self.assertEqual(
            source.credit(route),
            """<a href="https://data.discoverpassenger.com/operator/unilink" rel="nofollow">Unilink</a>"""
            + """, <time datetime="2022-05-20">20 May 2022</time>""",
        )

    def test_is_superseded(self):
        today = date(2026, 12, 8)

        def superseded(*listings):
            listings = [
                (date.fromisoformat(start), date.fromisoformat(end), None)
                for start, end in listings
            ]
            return [is_superseded(i, listings, today) for i in range(len(listings))]

        # Red Group - same start date, newest first
        self.assertEqual(
            superseded(
                ("2021-09-02", "2028-12-02"),
                ("2021-09-02", "2028-12-01"),
                ("2021-09-02", "2028-09-05"),
            ),
            [False, True, True],
        )
        # Borders Buses - later start date
        self.assertEqual(
            superseded(
                ("2026-11-24", "2027-11-27"),
                ("2026-11-14", "2027-11-16"),
                ("2026-10-05", "2027-10-12"),
            ),
            [False, True, True],
        )
        # newer version hasn't started yet, or ends sooner
        self.assertEqual(
            superseded(
                ("2026-12-20", "2027-11-10"),
                ("2026-12-01", "2027-12-01"),
                ("2026-11-29", "2027-10-16"),
                ("2026-12-11", "2026-12-11"),
            ),
            [False, False, True, False],
        )

    def test_archive_old_versions(self):
        source = TimetableDataSource.objects.create(name="Newport Bus")
        data_source = DataSource.objects.create(name="Newport Bus")
        service = Service.objects.create(line_name="1")

        def version(name, start_date, end_date):
            version = Version.objects.create(
                source=source, name=name, start_date=start_date, end_date=end_date
            )
            route = Route.objects.create(
                source=data_source, version=version, service=service, code=name
            )
            return version, route

        _, july = version("newportbus_1.zip", "2026-07-02", "2027-07-02")
        _, superseded = version("newportbus_2.zip", "2026-08-01", "2027-08-01")
        _, august = version("newportbus_3.zip", "2026-08-01", "2027-08-01")
        _, expired = version("newportbus_4.zip", "2026-09-01", "2026-09-30")
        current, current_route = version("newportbus_5.zip", "2026-11-02", None)

        short = Route.objects.create(
            source=data_source,
            version=july.version,
            service=service,
            code="short",
            end_date="2026-07-10",
        )

        archive_old_versions(source, data_source, [current])

        self.assertEqual(list(source.version_set.all()), [current])

        def end_date(route):
            route.refresh_from_db()
            self.assertIsNone(route.service_id)
            self.assertIsNone(route.version_id)
            return route.end_date

        self.assertEqual(end_date(july), date(2026, 7, 31))
        self.assertEqual(end_date(superseded), date(2026, 7, 31))
        self.assertEqual(end_date(august), date(2026, 8, 31))
        self.assertEqual(end_date(expired), date(2026, 9, 30))
        self.assertEqual(end_date(short), date(2026, 7, 10))

        current_route.refresh_from_db()
        self.assertEqual(current_route.service, service)
        self.assertIsNone(current_route.end_date)
