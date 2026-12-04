import asyncio
import copy
import json
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from time import monotonic
from unittest import mock

import fakeredis
import time_machine
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from requests.exceptions import HTTPError, ReadTimeout
from vcr import use_cassette

from busstops.models import (
    AdminArea,
    DataSource,
    Locality,
    Operator,
    OperatorCode,
    OperatorGroup,
    Region,
    Service,
    StopPoint,
)
from bustimes.models import Calendar, Garage, Route, Trip

from ... import signals
from ...models import Livery, Vehicle, VehicleCode, VehicleJourney
from ...utils import get_statuses
from ..commands import distribute_vehicle_locations, import_bod_avl
from ..import_live_vehicles import same_journey


@contextmanager
def patch_redis_client(redis_client=None):
    if redis_client is None:
        redis_client = fakeredis.FakeStrictRedis(version=7)
    with (
        mock.patch(
            "vehicles.management.import_live_vehicles.redis_client", redis_client
        ),
        mock.patch("vehicles.utils.redis_client", redis_client),
    ):
        yield redis_client


class CapturingChannelLayer:
    """Stands in for the real (Redis-backed) channel layer, so a test can
    inspect what ImportLiveVehiclesCommand.save() sent it, without a real
    distribute_vehicle_locations worker process around to consume it."""

    def __init__(self):
        self.sent = []

    async def send(self, channel, message):
        self.sent.append(message)

    @staticmethod
    def serialize(message):
        return json.dumps(message).encode()


def distribute(channel_layer, async_redis_client):
    command = distribute_vehicle_locations.Command()
    with mock.patch(
        "vehicles.management.commands.distribute_vehicle_locations.async_redis_client",
        async_redis_client,
    ):
        for message in channel_layer.sent:
            asyncio.run(command.handle_items(message["items"]))
    channel_layer.sent = []


class BusOpenDataVehicleLocationsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        region = Region.objects.create(id="EA")
        first_group = OperatorGroup.objects.create(name="First", slug="first")
        Operator.objects.bulk_create(
            [
                Operator(noc="WHIP", region=region),
                Operator(noc="TGTC", region=region),
                Operator(noc="HAMS", region=region),
                Operator(noc="UNOE", region=region),
                Operator(noc="UNIB", region=region),
                Operator(noc="FBRI", region=region, group=first_group),
                Operator(noc="FECS", region=region, group=first_group),
                Operator(noc="NIBS", region=region),
                Operator(noc="TCVW", region=region, name="National Express Coventry"),
                Operator(
                    noc="TNXB", region=region, name="National Express West Midlands"
                ),
            ]
        )
        Vehicle.objects.bulk_create(
            [
                Vehicle(operator_id="FBRI", code="2929", name="Jeff"),
                Vehicle(operator_id="FECS", code="11111"),
            ]
        )
        cls.source = DataSource.objects.create(
            name="Bus Open Data",
            url="https://data.bus-data.dft.gov.uk/api/v1/datafeed/",
        )
        OperatorCode.objects.bulk_create(
            [
                OperatorCode(operator_id="HAMS", source=cls.source, code="HAMSTRA"),
                OperatorCode(operator_id="TGTC", source=cls.source, code="FOO"),
                OperatorCode(operator_id="WHIP", source=cls.source, code="FOO"),
                OperatorCode(operator_id="UNOE", source=cls.source, code="UNOE"),
                OperatorCode(operator_id="UNOE", source=cls.source, code="UNIB"),
                OperatorCode(operator_id="TCVW", source=cls.source, code="CV"),
                OperatorCode(operator_id="TNXB", source=cls.source, code="CV"),
            ]
        )

        suffolk = AdminArea.objects.create(
            region=region, id=1, atco_code=390, name="Suffolk"
        )
        southwold = Locality.objects.create(admin_area=suffolk, name="Southwold")
        StopPoint.objects.create(
            atco_code="390071066",
            locality=southwold,
            active=True,
            common_name="Kings Head",
        )
        StopPoint.objects.create(atco_code="0500CCITY544", active=False)

        service_u = Service.objects.create(line_name="U")
        service_u.operator.add("WHIP")
        cls.service_c = Service.objects.create(line_name="c")
        cls.service_c.operator.add("HAMS")
        route_u = Route.objects.create(
            service=service_u, source=cls.source, code="u", line_name="UU"
        )
        garage = Garage.objects.create(code="GY", name="Great Yarmouth")
        # route_c = Route.objects.create(service=service_c, source=cls.source, code='c')
        cls.trip = Trip.objects.create(
            route=route_u,
            start="09:23:00",
            end="10:50:00",
            destination_id="0500CCITY544",
            garage=garage,
            operator_id="TCVW",
        )
        # calendar = Calendar.objects.create(mon=True, tue=True, wed=True, thu=True,
        #                                    fri=True, sat=True, sun=True, start_date='2020-10-20')
        # Trip.objects.create(route=route_c, start='15:32:00', end='23:00:00', calendar=calendar)

        cls.vcr_path = Path(__file__).resolve().parent / "vcr"

    def test_get_operator(self):
        command = import_bod_avl.Command()
        command.source = self.source
        # command.get_operator.cache_clear()

        self.assertEqual(command.get_operator("HAMS").get().noc, "HAMS")
        self.assertEqual(command.get_operator("HAMSTRA").get().noc, "HAMS")
        self.assertEqual(command.get_operator("UNOE").get().noc, "UNOE")

        # should ignore operator with id 'UNIB' in favour of one with OperatorCode:
        self.assertEqual(command.get_operator("UNIB").get().noc, "UNOE")

        self.assertCountEqual(
            command.get_operator("FOO").values("noc"),
            [{"noc": "WHIP"}, {"noc": "TGTC"}],
        )

    @time_machine.travel("2020-05-01T00:00:11+00:00", tick=False)
    def test_not_modified(self):
        # each cycle is a new object, so a 304 means the redirect still points
        # at the archive we already have - don't download it again
        command = import_bod_avl.Command()
        command.offset = 0.5
        command.source = self.source
        command.source.datetime = datetime(2020, 5, 1, tzinfo=UTC)
        command.last_modified = datetime(2020, 5, 1, tzinfo=UTC)

        response = mock.Mock(status_code=304, content=b"", history=[])
        with mock.patch.object(command.session, "get", return_value=response) as get:
            self.assertIsNone(command.get_items())

        self.assertTrue(command.not_modified)
        self.assertEqual(
            get.call_args.kwargs["headers"]["if-modified-since"],
            "Fri, 01 May 2020 00:00:00 GMT",
        )
        # unchanged, so the next wait is still calculated from it
        self.assertEqual(command.last_modified, datetime(2020, 5, 1, tzinfo=UTC))

        # 11s since it was published - check again shortly, don't wait it out
        with mock.patch.object(command.session, "get", return_value=response):
            self.assertEqual(command.update(), 1)

        # but if BODS has stalled, fall back to the 10 second grid
        command.last_modified = datetime(2020, 4, 30, 23, 59, 36, tzinfo=UTC)
        with mock.patch.object(command.session, "get", return_value=response):
            self.assertEqual(command.update(), 6)

        # error page or old data
        command.not_modified = False
        with mock.patch.object(command, "get_items", return_value=None):
            self.assertEqual(command.update(), 10)

    @time_machine.travel("2020-05-01T00:00:11+00:00", tick=False)
    def test_fallback_url(self):
        command = import_bod_avl.Command()
        command.source = self.source
        command.source.datetime = None
        command.source.settings = {"fallback_url": "https://example.com/api"}

        redirect = mock.Mock(
            status_code=302,
            url="https://data.bus-data.dft.gov.uk/avl/download/bulk_archive",
            elapsed=timedelta(seconds=30),
            headers={"x-amz-cf-id": "abc=="},
        )
        response = mock.Mock(
            status_code=200,
            history=[redirect],
            headers={"content-type": "text/xml"},
            content=b"""<Siri xmlns="http://www.siri.org.uk/siri"><ServiceDelivery>
                <ResponseTimestamp>2020-05-01T00:00:05+00:00</ResponseTimestamp>
                <VehicleMonitoringDelivery/></ServiceDelivery></Siri>""",
        )
        with (
            mock.patch.object(
                command.session, "get", side_effect=[ReadTimeout(), response]
            ) as get,
            self.assertLogs(
                "vehicles.management.commands.import_bod_avl", "WARNING"
            ) as logs,
        ):
            self.assertEqual(command.get_items(), [])

        self.assertEqual(get.call_args.args, ("https://example.com/api",))
        self.assertEqual(
            logs.output[1],
            "WARNING:vehicles.management.commands.import_bod_avl:slow 302 from "
            "https://data.bus-data.dft.gov.uk/avl/download/bulk_archive: "
            "0:00:30 x-amz-cf-id=abc==",
        )

        command.source.settings = None
        with (
            mock.patch.object(command.session, "get", side_effect=ReadTimeout()),
            self.assertRaises(ReadTimeout),
        ):
            command.get_items()

    @time_machine.travel("2020-05-01T00:00:03+00:00", tick=False)
    def test_wait(self):
        command = import_bod_avl.Command()
        command.offset = 0.5
        command.source = self.source
        command.source.datetime = datetime(2020, 5, 1, tzinfo=UTC)

        with (
            patch_redis_client(),
            mock.patch.object(
                command, "get_changed_items", return_value=([], [], [], [], 1)
            ),
        ):
            # finished early - wait for the next archive
            command.last_modified = datetime(2020, 5, 1, tzinfo=UTC)
            self.assertEqual(command.update(), 7.5)

            # finished late - a newer archive is already out
            command.last_modified = datetime(2020, 4, 30, 23, 59, 51, tzinfo=UTC)
            self.assertEqual(command.update(), 0)

    @time_machine.travel("2020-05-01", tick=False)
    def test_new_bod_avl_a(self):
        command = import_bod_avl.Command()
        command.source = self.source
        # command.get_operator.cache_clear()

        with (
            override_settings(
                CACHES={
                    "default": {
                        "BACKEND": "django.core.cache.backends.redis.RedisCache",
                        "LOCATION": "redis://",
                        "OPTIONS": {"connection_class": fakeredis.FakeRedisConnection},
                    }
                }
            ),
            patch_redis_client(),
        ):
            with use_cassette(self.vcr_path / "bod_avl.yaml") as cassette:
                command.update()

                cassette.rewind()

                with self.assertNumQueries(0):
                    command.update()

            self.assertEqual(50, len(command.identifiers))

            with (
                mock.patch.object(
                    command.session, "get", side_effect=ReadTimeout("timed out")
                ),
                self.assertLogs("vehicles.management.commands.import_bod_avl", "ERROR"),
            ):
                self.assertEqual(command.update(), 2)

            # status page

            response = self.client.get("/status")
            self.assertContains(
                response,
                """<tr>
                <td>00:00:00</td>
                <td colspan="6">ReadTimeout(&#x27;timed out&#x27;)</td>
            </tr>""",
                html=True,
            )

        self.assertContains(
            response,
            """
            <tr>
                <td>00:00:00</td>
                <td></td>
                <td>11:50:58</td>
                <td>-7300258.0</td>
                <td>50</td>
                <td>2</td>
                <td>0.00</td>
            </tr>
            <tr>
                <td>00:00:00</td>
                <td></td>
                <td>11:50:58</td>
                <td>-7300258.0</td>
                <td>50</td>
                <td>0</td>
                <td>0.00</td>
            </tr>
            """,
            html=True,
        )

    @override_settings(
        CACHES={
            "default": {
                "BACKEND": "django.core.cache.backends.redis.RedisCache",
                "LOCATION": "redis://",
                "OPTIONS": {"connection_class": fakeredis.FakeRedisConnection},
            }
        }
    )
    @time_machine.travel("2020-10-17T08:34:09", tick=False)
    def test_new_bod_avl_b(self):
        # vehicles with implausibly future timestamps
        self.enterContext(
            self.assertLogs("vehicles.management.import_live_vehicles", "WARNING")
        )

        items = [
            {
                "RecordedAtTime": "2020-10-17T08:34:00+00:00",
                "ItemIdentifier": "13505681-c482-451d-a089-ee805e196e7e",
                "ValidUntilTime": "2020-10-24T14:19:46.982911",
                "MonitoredVehicleJourney": {
                    "LineRef": "U",
                    "DirectionRef": "INBOUND",
                    "PublishedLineName": "U",
                    "OperatorRef": "WHIP",
                    "OriginRef": "0500CCITY536",
                    "OriginName": "Dame Mary Archer Wa",
                    "DestinationRef": "0500CCITY544",
                    "DestinationName": "Eddington Sainsbury",
                    "OriginAimedDepartureTime": "2020-10-15T08:23:00+00:00",
                    "VehicleLocation": {
                        "Longitude": "0.141533",
                        "Latitude": "52.1727219",
                        "VehicleJourneyRef": "UNKNOWN",
                    },
                    "VehicleRef": "WHIP-106",
                },
            },
            {
                "ItemIdentifier": "3d723567-dbd6-424c-a3e5-8bbc4932c8b8",
                "RecordedAtTime": "2020-10-30T05:06:29+00:00",
                "ValidUntilTime": "2020-10-30T05:11:31.887243",
                "MonitoredVehicleJourney": {
                    "LineRef": "TGTC:PD1050400:19:242",
                    "PublishedLineName": "843X",
                    "OriginRef": "43000575801",
                    "OriginName": "843X Roughley",
                    "VehicleRef": "SN56 AFE",
                    "OperatorRef": "TGTC",
                    "DestinationRef": "43000280301",
                    "DestinationName": "843X Soho Road",
                    "VehicleLocation": {
                        "Latitude": "52.4972115",
                        "Longitude": "-1.9283381",
                    },
                },
            },
            {
                "ItemIdentifier": "87043019-595c-4269-b4de-a359ae17a474",
                "RecordedAtTime": "2020-10-15T07:46:08+00:00",
                "ValidUntilTime": "2020-10-15T18:02:11.033673",
                "MonitoredVehicleJourney": {
                    "LineRef": "C",
                    "BlockRef": "503",
                    "VehicleRef": "DW18-HAM",
                    "OperatorRef": "HAMSTRA",
                    "DirectionRef": "outbound",
                    "DestinationRef": "2400103099",
                    "VehicleLocation": {"Latitude": "51.2135", "Longitude": "0.285348"},
                    "Bearing": "92.0",
                    "PublishedLineName": "C",
                    "VehicleJourneyRef": "C_20201015_05_53",
                },
                "Extensions": {
                    "VehicleJourney": {
                        "DriverRef": "1038",
                        "Operational": {
                            "TicketMachine": {
                                "JourneyCode": "1532",
                                "TicketMachineServiceCode": "258",
                            }
                        },
                        "VehicleUniqueId": "T2-1",
                    }
                },
            },
        ]

        command = import_bod_avl.Command()
        command.source = self.source
        command.source.datetime = command.get_datetime(
            {"RecordedAtTime": "2020-10-15T07:46:08+00:00"}
        )
        command.get_operator.cache_clear()
        import_bod_avl.get_destination_name.cache_clear()

        server = fakeredis.FakeServer()
        async_redis_client = fakeredis.FakeAsyncRedis(server=server, version=7)
        channel_layer = CapturingChannelLayer()

        with (
            patch_redis_client(
                fakeredis.FakeStrictRedis(server=server, version=7)
            ) as redis_client,
            mock.patch(
                "vehicles.management.commands.import_bod_avl.Command.get_items",
                return_value=items,
            ),
            mock.patch(
                "vehicles.management.import_live_vehicles.get_channel_layer",
                return_value=channel_layer,
            ),
        ):
            with self.assertNumQueries(44):
                wait = command.update()
            self.assertEqual(11, wait)

            with self.assertNumQueries(0):  # no new data
                wait = command.update()
            self.assertEqual(11, wait)

            items[0]["RecordedAtTime"] = "2020-10-30T05:09:00+00:00"
            with self.assertNumQueries(0):  # vehicle cached
                command.update()

            items[0]["RecordedAtTime"] = "2020-10-30T05:10:00+00:00"
            items[0]["OriginAimedDepartureTime"] = "2020-10-30T09:00:00+00:00"
            with self.assertNumQueries(0):  # vehicle cached
                wait = command.update()

        distribute(channel_layer, async_redis_client)

        journeys = VehicleJourney.objects.all()

        self.assertEqual(3, journeys.count())

        journey = journeys[1]
        self.assertEqual(journey.route_name, "843X")
        self.assertEqual(journey.destination, "843X Soho Road")
        self.assertEqual(journey.vehicle.reg, "SN56AFE")

        journey = journeys[2]
        self.assertEqual(journey.vehicle.operator_id, "HAMS")
        self.assertEqual(journey.vehicle.reg, "DW18HAM")

        # test operator map
        with (
            mock.patch("vehicles.views.redis_client", redis_client),
            self.assertNumQueries(1),
        ):
            response = self.client.get("/vehicles.json?operator=HAMS")
        json = response.json()
        self.assertEqual(
            json,
            [
                {
                    "id": journey.vehicle_id,
                    "journey_id": journey.id,
                    "block": "503",
                    "operator_id": "HAMS",
                    "coordinates": [0.285348, 51.2135],
                    "vehicle": {
                        "url": "/vehicles/hams-dw18-ham",
                        "name": "T2-1 - DW18 HAM",
                    },
                    "heading": 92,
                    "datetime": "2020-10-15T08:46:08+01:00",
                    "date": "2020-10-15",
                    "destination": "",
                    "service_id": self.service_c.id,
                    "service": {"line_name": "C", "url": "/services/c"},
                }
            ],
        )

        response = self.client.get("/operators/hams/map")
        self.assertContains(response, '{"noc": "HAMS",')
        self.assertContains(response, "/operators/hams/map")

        # test other maps
        with mock.patch("vehicles.views.redis_client", redis_client):
            with self.assertNumQueries(0):
                response = self.client.get(
                    f"/vehicles.json?service={self.service_c.id},-2"
                )
            self.assertEqual(response.json(), json)

            with self.assertNumQueries(1):
                response = self.client.get("/vehicles.json")
            json = response.json()
            self.assertEqual(len(json), 3)

            with self.assertNumQueries(0):
                response = self.client.get("/vehicles.json?service=ff")
            self.assertEqual(response.status_code, 400)

            # test history view
            whippet_journey = VehicleJourney.objects.get(vehicle__operator="WHIP")

            with time_machine.travel("2020-10-15"), self.assertNumQueries(8):
                response = self.client.get(
                    f"/vehicles/{whippet_journey.vehicle_id}?date={whippet_journey.date}"
                )

            self.assertContains(
                response,
                '<a href="/services/u/vehicles?date=2020-10-16" rel="nofollow">UU</a>',
            )
            self.assertContains(
                response, f"""<a href="/map#journey={whippet_journey.id}">09:23</a>"""
            )
            self.assertContains(response, "<p>Great Yarmouth</p>")  # garage

            with self.assertNumQueries(4):
                response = self.client.get("/services/u/vehicles?date=2020-10-16")
            self.assertContains(response, "<p>Great Yarmouth</p>")  # garage

            response = self.client.get("/operators/whip/debug")
            self.assertContains(response, '<a href="/services/u">U</a>')
            self.assertContains(response, '<a href="/services/u/vehicles">')

    def test_handle_item(self):
        command = import_bod_avl.Command()
        command.source = self.source

        server = fakeredis.FakeServer()
        async_redis_client = fakeredis.FakeAsyncRedis(server=server, version=7)
        channel_layer = CapturingChannelLayer()

        with (
            patch_redis_client(
                fakeredis.FakeStrictRedis(server=server, version=7)
            ) as redis_client,
            mock.patch(
                "vehicles.management.import_live_vehicles.get_channel_layer",
                return_value=channel_layer,
            ),
        ):
            command.handle_item(
                {
                    "Extensions": {
                        "VehicleJourney": {"DriverRef": "105", "VehicleUniqueId": "104"}
                    },
                    "ItemIdentifier": "2cb5543a-add1-4e14-ae7a-a1ee730d9814",
                    "RecordedAtTime": "2020-11-28T12:58:25+00:00",
                    "ValidUntilTime": "2020-11-28T13:04:06.989808",
                    "MonitoredVehicleJourney": {
                        "LineRef": "146",
                        "BlockRef": "2",
                        "VehicleRef": "BB62_BUS",
                        "OperatorRef": "BDRB",
                        "DirectionRef": "inbound",
                        "VehicleLocation": {
                            "Latitude": "52.62269",
                            "Longitude": "1.296443",
                        },
                        "PublishedLineName": "146",
                        "VehicleJourneyRef": "146_20201128_12_58",
                    },
                }
            )
            command.save()
            command.handle_item(
                {
                    "RecordedAtTime": "2020-11-28T15:07:06+00:00",
                    "ItemIdentifier": "26ff29be-0d0a-4f5e-8160-bec0d831b681",
                    "ValidUntilTime": "2020-11-28T15:12:56.049069",
                    "MonitoredVehicleJourney": {
                        "LineRef": "146",
                        "DirectionRef": "inbound",
                        "PublishedLineName": "146",
                        "OperatorRef": "BDRB",
                        "DestinationRef": "390071066",
                        "VehicleLocation": {
                            "Longitude": "1.675893",
                            "Latitude": "52.328398",
                        },
                        "BlockRef": "2",
                        "VehicleJourneyRef": "146_20201128_12_58",
                        "VehicleRef": "BB62_BUS",
                    },
                }
            )
            command.save()

        distribute(channel_layer, async_redis_client)

        journey = VehicleJourney.objects.get()
        self.assertEqual(journey.direction, "inbound")
        self.assertEqual(journey.destination, "Southwold")

        with mock.patch("vehicles.views.redis_client", redis_client):
            response = self.client.get(f"/api/vehiclejourneys/{journey.id}/details/")
        self.maxDiff = None
        self.assertEqual(
            response.json(),
            {
                "id": journey.id,
                "datetime": "2020-11-28T12:58:25Z",
                "date": "2020-11-28",
                "vehicle": {
                    "id": journey.vehicle_id,
                    "slug": "none-bb62-bus",
                    "fleet_code": "104",
                    "reg": "BB62BUS",
                },
                "route_name": "146",
                "time_aware_polyline": "iifIokk~Hsxrhw~A",
                "destination": "Southwold",
                "trip_id": None,
                "live": [
                    {
                        "id": journey.vehicle_id,
                        "journey_id": journey.id,
                        "coordinates": [1.675893, 52.328398],
                        "datetime": "2020-11-28T15:07:06+00:00",
                        "date": "2020-11-28",
                        "destination": "Southwold",
                        "heading": 142,
                        "block": "2",
                        "service": {"line_name": "146"},
                        "vehicle": {
                            "name": "104 - BB62 BUS",
                            "url": "/vehicles/none-bb62-bus",
                        },
                    }
                ],
            },
        )

        vehicle = journey.vehicle

        with mock.patch("vehicles.views.redis_client", redis_client):
            with self.assertNumQueries(5):
                response = self.client.get(
                    f"/vehicles/{journey.vehicle_id}?date={journey.date}"
                )
            self.assertContains(response, "146")
            self.assertContains(response, ">Southwold<")
            self.assertContains(
                response, f'<a href="/map#journey={journey.id}">Map</a>'
            )

            with (
                mock.patch("vehicles.views.redis_client.geosearch", return_value=[]),
                self.assertNumQueries(0),
            ):
                response = self.client.get(
                    "/vehicles.json?ymax=52.3&xmax=1.7&ymin=52.3&xmin=1.6"
                )
            self.assertEqual(response.json(), [])

            with (
                mock.patch(
                    "vehicles.views.redis_client.geosearch", return_value=[vehicle.id]
                ),
                self.assertNumQueries(1),
            ):
                response = self.client.get(
                    "/vehicles.json?ymax=52.4&xmax=1.7&ymin=52.3&xmin=1.6"
                )
            self.assertEqual(
                response.json(),
                [
                    {
                        "id": vehicle.id,
                        "journey_id": vehicle.latest_journey_id,
                        "block": "2",
                        "coordinates": [1.675893, 52.328398],
                        "vehicle": {
                            "url": "/vehicles/none-bb62-bus",
                            "name": "104 - BB62 BUS",
                        },
                        "heading": 142,
                        "datetime": "2020-11-28T15:07:06+00:00",
                        "date": "2020-11-28",
                        "destination": "Southwold",
                        "service": {"line_name": "146"},
                    }
                ],
            )

            with self.assertNumQueries(1):
                response = self.client.get("/vehicles.json")
            self.assertEqual(
                response.json(),
                [
                    {
                        "id": vehicle.id,
                        "journey_id": vehicle.latest_journey_id,
                        "block": "2",
                        "coordinates": [1.675893, 52.328398],
                        "vehicle": {
                            "url": "/vehicles/none-bb62-bus",
                            "name": "104 - BB62 BUS",
                        },
                        "heading": 142,
                        "datetime": "2020-11-28T15:07:06+00:00",
                        "date": "2020-11-28",
                        "destination": "Southwold",
                        "service": {"line_name": "146"},
                    }
                ],
            )

    def test_websocket_groups(self):
        command = import_bod_avl.Command()
        command.source = self.source
        server = fakeredis.FakeServer()

        def item(time, latitude):
            return {
                "RecordedAtTime": time,
                "ItemIdentifier": time,
                "MonitoredVehicleJourney": {
                    "LineRef": "146",
                    "DirectionRef": "inbound",
                    "PublishedLineName": "146",
                    "OperatorRef": "BDRB",
                    "VehicleLocation": {"Longitude": "1.6", "Latitude": latitude},
                    "VehicleJourneyRef": "146_20201128_12_58",
                    "VehicleRef": "BB62_BUS",
                },
            }

        with (
            patch_redis_client(fakeredis.FakeStrictRedis(server=server, version=7)),
            mock.patch(
                "vehicles.management.import_live_vehicles.get_channel_layer",
                return_value=CapturingChannelLayer(),
            ),
        ):
            command.handle_item(item("2020-11-28T12:58:25+00:00", "52.3"))
            command.save()

            journey = VehicleJourney.objects.get()
            pubsub = fakeredis.FakeStrictRedis(server=server, version=7).pubsub()
            pubsub.subscribe(
                f"asgi__group__vehicle{journey.vehicle_id}", "asgi__group__service0"
            )
            command.watched_groups_checked_at = None

            command.handle_item(item("2020-11-28T12:59:25+00:00", "52.4"))
            command.save()

        messages = [
            message
            for message in iter(pubsub.get_message, None)
            if message["type"] == "message"
        ]
        self.assertEqual(len(messages), 1)
        self.assertEqual(
            messages[0]["channel"], f"asgi__group__vehicle{journey.vehicle_id}".encode()
        )
        data = json.loads(messages[0]["data"])
        self.assertEqual(data[0]["coordinates"], [1.6, 52.4])

    def test_handle_item_2(self):
        command = import_bod_avl.Command()
        command.source = self.source
        # command.get_operator.cache_clear()
        item = {
            "Extensions": {
                "VehicleJourney": {
                    "DriverRef": "65559",
                    "Operational": {
                        "TicketMachine": {
                            "JourneyCode": "1215",
                            "TicketMachineServiceCode": "m1",
                        }
                    },
                    "VehicleUniqueId": "2929",
                }
            },
            "ItemIdentifier": "c5da91a4-e7c8-45f2-aedb-1699997282dc",
            "RecordedAtTime": "2021-10-10T10:58:51+00:00",
            "ValidUntilTime": "2021-10-10T11:04:02.957172",
            "MonitoredVehicleJourney": {
                "LineRef": "m1",
                "BlockRef": "65559",
                "VehicleRef": "2929",
                "OperatorRef": "FBRI",
                "DirectionRef": "outbound",
                "DestinationRef": "010000008",
                "VehicleLocation": {"Latitude": "51.527146", "Longitude": "-2.596353"},
                "PublishedLineName": "m1",
                "VehicleJourneyRef": "m1_20211010_10_58",
            },
        }
        vehicle, created = command.get_vehicle(item)
        self.assertFalse(created)
        self.assertEqual(vehicle.name, "Jeff")

        journey = command.get_journey(item, vehicle)
        self.assertEqual("m1_20211010_10_58", journey.code)
        self.assertEqual("outbound", journey.direction)

        item["MonitoredVehicleJourney"]["VehicleRef"] = "11111"
        vehicle, created = command.get_vehicle(item)
        self.assertFalse(created)
        self.assertEqual(vehicle.code, "11111")
        # self.assertEqual(vehicle.fleet_code, "2929")

        item["MonitoredVehicleJourney"]["VehicleRef"] = "FBRI-502_-_DK09_DZH"
        vehicle, created = command.get_vehicle(item)
        self.assertTrue(created)

        self.assertEqual("DK09DZH", vehicle.reg)
        self.assertEqual("502_-_DK09_DZH", vehicle.code)
        self.assertEqual("502", vehicle.fleet_code)
        self.assertEqual("502", vehicle.fleet_number)

    @override_settings(
        CHANNEL_LAYERS={"bod_avl": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
    )
    def test_shards(self):
        item = {
            "RecordedAtTime": "2020-11-28T12:58:25+00:00",
            "MonitoredVehicleJourney": {
                "LineRef": "146",
                "VehicleRef": "BB62_BUS",
                "OperatorRef": "BDRB",
                "DirectionRef": "inbound",
                "VehicleLocation": {"Latitude": "52.62269", "Longitude": "1.296443"},
                "VehicleJourneyRef": "146_20201128_12_58",
            },
        }

        fetcher = import_bod_avl.Command()
        fetcher.source = self.source
        fetcher.source.datetime = datetime(2020, 11, 28, 12, 58, 30, tzinfo=UTC)
        fetcher.shards = 2
        fetcher.duplicate_vehicles = set()
        identity = fetcher.get_vehicle_identity(item)

        fetcher.handle_items([item], [identity])
        self.assertFalse(VehicleJourney.objects.exists())

        self.assertEqual(fetcher.get_shard_key(item, identity), "BDRB:146")
        shard = fetcher.get_shard("BDRB:146", 2)
        message = async_to_sync(get_channel_layer("bod_avl").receive)(
            f"bod_avl.{shard}"
        )
        self.assertEqual(message["identities"], [identity])

        worker = import_bod_avl.Command()
        worker.source = self.source
        with (
            patch_redis_client(),
            mock.patch(
                "vehicles.management.import_live_vehicles.get_channel_layer",
                return_value=None,
            ),
        ):
            worker.handle_message(message)

            (status,) = get_statuses("bod_avl_workers_status")

            self.assertEqual(fetcher.pending, 1)
            for cycle in range(2):
                worker.reply(message | {"cycle": cycle})
                fetcher.pending = 1
                fetcher.wait_for_workers(timeout=1)
                self.assertEqual(fetcher.pending, 0)
                self.assertEqual(fetcher.cycle, cycle + 1)
        self.assertEqual(status.items, 1)
        self.assertGreater(status.queries, 0)

        journey = VehicleJourney.objects.get()
        self.assertEqual(journey.route_name, "146")

        # on 'two journeys at once' - keep both in one worker
        fetcher.duplicate_vehicles = {identity}
        self.assertEqual(fetcher.get_shard_key(item, identity), identity)
        fetcher.duplicate_vehicles = set()
        pery_item = {
            "MonitoredVehicleJourney": item["MonitoredVehicleJourney"]
            | {"OperatorRef": "PERY"}
        }
        self.assertEqual(fetcher.get_shard_key(pery_item, "PERY:x"), "BORD:146")
        # no line
        del item["MonitoredVehicleJourney"]["LineRef"]
        self.assertEqual(fetcher.get_shard_key(item, identity), identity)

    def test_trip_after_midnight_matched_later(self):
        """journey created with no trip, matched to an after-midnight trip
        by a later item - the date should be corrected to the service date"""
        service = Service.objects.get(line_name="U")
        route = Route.objects.create(service=service, source=self.source, code="u2")
        trip = Trip.objects.create(
            route=route, start="27:10:00", end="27:40:00", ticket_machine_code="1148"
        )

        command = import_bod_avl.Command()
        command.source = self.source

        def item(recorded_at, origin_aimed_departure_time=None):
            mvj = {
                "LineRef": "U",
                "VehicleRef": "MF74NUO",
                "OperatorRef": "WHIP",
                "DirectionRef": "inbound",
                "VehicleLocation": {"Latitude": "53.409849", "Longitude": "-2.219291"},
                "PublishedLineName": "U",
                "FramedVehicleJourneyRef": {
                    "DataFrameRef": "2020-10-17",
                    "DatedVehicleJourneyRef": "31",
                },
            }
            if origin_aimed_departure_time:
                mvj["OriginAimedDepartureTime"] = origin_aimed_departure_time
            return {"RecordedAtTime": recorded_at, "MonitoredVehicleJourney": mvj}

        with (
            patch_redis_client(),
            mock.patch(
                "vehicles.management.import_live_vehicles.get_channel_layer",
                return_value=None,
            ),
        ):
            # no OriginAimedDepartureTime - no trip matched
            with time_machine.travel("2020-10-17T02:00:49+00:00", tick=False):
                command.handle_item(item("2020-10-17T02:00:49+00:00"))
                command.save()
            journey = VehicleJourney.objects.get()
            self.assertIsNone(journey.trip_id)
            self.assertEqual(str(journey.date), "2020-10-17")

            with time_machine.travel("2020-10-17T02:08:26+00:00", tick=False):
                command.handle_item(
                    item("2020-10-17T02:08:26+00:00", "2020-10-17T02:10:00+00:00")
                )
                command.save()

        journey = VehicleJourney.objects.get()
        self.assertEqual(journey.trip_id, trip.id)
        self.assertEqual(str(journey.date), "2020-10-16")

    @time_machine.travel("2026-10-11T23:08:00+00:00")
    def test_journey_code_after_midnight(self):
        """given two trips with the same DatedVehicleJourneyRef,
        journey with TicketMachine JourneyCode 0005 should use the 24:05 one"""
        service = Service.objects.create(line_name="14")
        service.operator.add("FECS")
        route = Route.objects.create(service=service, source=self.source, code="14")
        sunday = Calendar.objects.create(sun=True, start_date="2026-01-01")
        monday = Calendar.objects.create(mon=True, start_date="2026-01-01")
        Trip.objects.create(
            route=route,
            start="13:40:00",
            end="14:40:00",
            ticket_machine_code="63",
            calendar=monday,
        )
        trip = Trip.objects.create(
            route=route,
            start="24:05:00",
            end="25:05:00",
            ticket_machine_code="63",
            calendar=sunday,
        )

        command = import_bod_avl.Command()
        command.source = self.source
        item = {
            "Extensions": {
                "VehicleJourney": {
                    "Operational": {
                        "TicketMachine": {
                            "JourneyCode": "0005",
                            "TicketMachineServiceCode": "14",
                        }
                    },
                    "VehicleUniqueId": "63645",
                }
            },
            "RecordedAtTime": "2026-10-11T23:08:00+00:00",
            "MonitoredVehicleJourney": {
                "LineRef": "14",
                "BlockRef": "1504",
                "OriginRef": "2900T1316",
                "VehicleRef": "FECS-63645",
                "OperatorRef": "FECS",
                "DirectionRef": "outbound",
                "DestinationRef": "2900A181",
                "DestinationName": "Attleborough_Queens_Square",
                "VehicleLocation": {"Latitude": "52.513313", "Longitude": "1.012213"},
                "PublishedLineName": "14",
                "FramedVehicleJourneyRef": {
                    "DataFrameRef": "2026-10-11",
                    "DatedVehicleJourneyRef": "63",
                },
            },
        }

        with (
            patch_redis_client(),
            mock.patch(
                "vehicles.management.import_live_vehicles.get_channel_layer",
                return_value=None,
            ),
        ):
            command.handle_item(item)
            command.save()

        journey = VehicleJourney.objects.get()
        self.assertEqual(journey.trip_id, trip.id)
        self.assertEqual(str(journey.date), "2026-10-11")

    @time_machine.travel("2026-10-18T00:42:00+00:00")
    def test_after_midnight_new_timetable(self):
        """a new version of the timetable starts on the calendar date,
        but the after-midnight trip belongs to the previous day's version"""
        service = Service.objects.create(line_name="25")
        service.operator.add("FECS")
        saturday = Calendar.objects.create(sat=True, start_date="2026-09-13")
        old_route = Route.objects.create(
            service=service,
            source=self.source,
            code="25-old",
            service_code="PF0000323:85",
            revision_number=1,
            start_date="2026-09-13",
        )
        old_trip = Trip.objects.create(
            route=old_route,
            start="25:40:00",
            end="26:05:00",
            ticket_machine_code="110",
            block="2505",
            calendar=saturday,
        )
        new_route = Route.objects.create(
            service=service,
            source=self.source,
            code="25-new",
            service_code="PF0000323:85",
            revision_number=2,
            start_date="2026-10-18",
        )
        Trip.objects.create(
            route=new_route,
            start="25:40:00",
            end="26:05:00",
            ticket_machine_code="110",
            block="2505",
            calendar=Calendar.objects.create(sat=True, start_date="2026-10-18"),
        )

        command = import_bod_avl.Command()
        command.source = self.source
        item = {
            "RecordedAtTime": "2026-10-18T00:42:00+00:00",
            "MonitoredVehicleJourney": {
                "LineRef": "25",
                "BlockRef": "2505",
                "VehicleRef": "FECS-36575",
                "OperatorRef": "FECS",
                "OriginAimedDepartureTime": "2026-10-18T00:40:00+00:00",
                "VehicleLocation": {"Latitude": "52.627", "Longitude": "1.306"},
                "PublishedLineName": "25",
                "FramedVehicleJourneyRef": {
                    "DataFrameRef": "2026-10-17",
                    "DatedVehicleJourneyRef": "110",
                },
            },
        }

        with (
            patch_redis_client(),
            mock.patch(
                "vehicles.management.import_live_vehicles.get_channel_layer",
                return_value=None,
            ),
        ):
            command.handle_item(item)
            command.save()

        journey = VehicleJourney.objects.get()
        self.assertEqual(journey.trip_id, old_trip.id)
        self.assertEqual(str(journey.date), "2026-10-17")

    @time_machine.travel("2026-10-13T13:30:00+00:00")
    def test_origin_aimed_departure_time_corrected(self):
        """OriginAimedDepartureTime changes but the same trip is matched -
        should update the existing journey, not create a second one"""
        service = Service.objects.create(line_name="36A")
        service.operator.add("FECS")
        route = Route.objects.create(service=service, source=self.source, code="36A")
        trip = Trip.objects.create(
            route=route, start="14:25:00", end="16:18:00", ticket_machine_code="143"
        )

        command = import_bod_avl.Command()
        command.source = self.source

        def item(recorded_at, origin_aimed_departure_time, longitude):
            return {
                "Extensions": {
                    "VehicleJourney": {
                        "Operational": {
                            "TicketMachine": {
                                "JourneyCode": "1425",
                                "TicketMachineServiceCode": "36A",
                            }
                        },
                        "VehicleUniqueId": "69544",
                    }
                },
                "RecordedAtTime": recorded_at,
                "MonitoredVehicleJourney": {
                    "LineRef": "36A",
                    "BlockRef": "3602",
                    "OriginRef": "2900R241",
                    "VehicleRef": "FECS-69544",
                    "OperatorRef": "FECS",
                    "DirectionRef": "inbound",
                    "DestinationRef": "2900H468",
                    "VehicleLocation": {
                        "Latitude": "52.488948",
                        "Longitude": longitude,
                    },
                    "PublishedLineName": "36A",
                    "FramedVehicleJourneyRef": {
                        "DataFrameRef": "2026-10-13",
                        "DatedVehicleJourneyRef": "143",
                    },
                    "OriginAimedDepartureTime": origin_aimed_departure_time,
                },
            }

        with (
            patch_redis_client(),
            mock.patch(
                "vehicles.management.import_live_vehicles.get_channel_layer",
                return_value=None,
            ),
        ):
            command.handle_item(
                item("2026-10-13T13:20:00+00:00", "2026-10-13T13:17:00+00:00", "1.23")
            )
            command.save()
            command.handle_item(
                item("2026-10-13T13:30:00+00:00", "2026-10-13T13:25:00+00:00", "1.24")
            )
            command.save()

        journey = VehicleJourney.objects.get()
        self.assertEqual(journey.trip_id, trip.id)
        self.assertEqual(str(journey.datetime), "2026-10-13 13:25:00+00:00")

    @time_machine.travel("2021-03-05T14:20:40+00:00")
    def test_handle_extensions(self):
        command = import_bod_avl.Command()
        command.source = self.source
        # command.get_operator.cache_clear()

        item = {
            "Extensions": {
                "VehicleJourney": {
                    "DriverRef": "98119",
                    "Operational": {
                        "TicketMachine": {
                            "JourneyCode": "1426",
                            "TicketMachineServiceCode": "42",
                        }
                    },
                    "SeatedCapacity": "27",
                    "SeatedOccupancy": "0",
                    "VehicleUniqueId": "626",
                    "WheelchairCapacity": "1",
                    "OccupancyThresholds": "14,16",
                    "WheelchairOccupancy": "0",
                }
            },
            "ItemIdentifier": "4f61f0ab-0976-41e1-a899-044bb78618e4",
            "RecordedAtTime": "2021-03-05T14:26:43+00:00",
            "ValidUntilTime": "2021-03-05T14:32:12.638839",
            "MonitoredVehicleJourney": {
                "Bearing": "189.0",
                "LineRef": "42",
                "BlockRef": "52",
                "Occupancy": "seatsAvailable",
                "VehicleRef": "626",
                "OperatorRef": "GNEL",
                "DirectionRef": "inbound",
                "DestinationRef": "41000010WALB",
                "VehicleLocation": {
                    "Latitude": "55.084628",
                    "Longitude": "-1.586568",
                },
                "PublishedLineName": "42",
                "VehicleJourneyRef": "4237",
            },
        }

        with patch_redis_client() as redis_client:
            command.handle_item(item)
            command.save()

        vehicle = Vehicle.objects.get(code="626")

        with mock.patch("vehicles.views.redis_client", redis_client):
            response = self.client.get("/vehicles.json")

        self.assertEqual(
            response.json(),
            [
                {
                    "id": vehicle.id,
                    "journey_id": vehicle.latest_journey_id,
                    "block": "52",
                    "coordinates": [-1.586568, 55.084628],
                    "vehicle": {
                        "url": "/vehicles/none-626",
                        "name": "626",
                    },
                    "heading": 189,
                    "datetime": "2021-03-05T14:26:43+00:00",
                    "date": "2021-03-05",
                    "destination": "",
                    "service": {"line_name": "42"},
                    "seats": "27 free",
                    "wheelchair": "free",
                }
            ],
        )

    def test_stops(self):
        def get_stops(**journey):
            location = import_bod_avl.Command.create_vehicle_location(
                {
                    "MonitoredVehicleJourney": {
                        "VehicleLocation": {"Longitude": "-3.88", "Latitude": "51.62"},
                    }
                    | journey
                }
            )
            return location.prev_stop, location.next_stop

        onward_calls = {"OnwardCall": [{"StopPointRef": "5810AWC50679"}]}
        self.assertEqual(
            get_stops(
                MonitoredCall={"StopPointRef": "5820WDB48439", "VehicleAtStop": "true"},
                OnwardCalls=onward_calls,
            ),
            ("5820WDB48439", "5810AWC50679"),
        )
        # between stops
        self.assertEqual(
            get_stops(
                MonitoredCall={
                    "StopPointRef": "5820WDB48439",
                    "VehicleAtStop": "false",
                    "ActualDepartureTime": "2026-10-10T05:28:32+01:00",
                },
                OnwardCalls=onward_calls,
            ),
            ("5820WDB48439", "5810AWC50679"),
        )
        # not got to the stop yet
        self.assertEqual(
            get_stops(
                MonitoredCall={
                    "StopPointRef": "5820WDB48439",
                    "VehicleAtStop": "false",
                },
                OnwardCalls=onward_calls,
            ),
            (None, None),
        )
        self.assertEqual(
            get_stops(
                MonitoredCall={"StopPointRef": "5820WDB48439", "VehicleAtStop": "true"},
                OnwardCalls={"OnwardCall": []},
            ),
            ("5820WDB48439", None),
        )
        self.assertEqual(
            get_stops(MonitoredCall={"VisitNumber": "2"}),  # Scotland
            (None, None),
        )
        self.assertEqual(get_stops(), (None, None))

    @time_machine.travel("2021-05-08T13:00+00:00")
    @patch_redis_client()
    def test_invalid_location(self):
        command = import_bod_avl.Command()
        command.source = self.source
        # command.get_operator.cache_clear()

        item = {
            "RecordedAtTime": "2021-05-08T12:54:36+00:00",
            "ItemIdentifier": "db82c74d-e2ac-48f4-8963-4cea2d706b6d",
            "ValidUntilTime": "2021-05-08T12:59:47.376621",
            "MonitoredVehicleJourney": {
                "LineRef": "8",
                "DirectionRef": "OUTBOUND",
                "PublishedLineName": "8",
                "OperatorRef": "SCHI",
                "OriginRef": "670030036",
                "OriginName": "Stratton Road",
                "DestinationRef": "670030036",
                "DestinationName": "Stratton Road",
                "OriginAimedDepartureTime": "2021-05-08T12:30:00+00:00",
                "VehicleLocation": {
                    "Longitude": "149.2244263",
                    "Latitude": "87.8245926",  # greater than 85.05112878
                },
                "Bearing": "0.0",
                "VehicleJourneyRef": "2029",
                "VehicleRef": "SCHI-21210",
            },
            "Extensions": None,
        }
        command.handle_item(item)
        command.save()

        journey = VehicleJourney.objects.get()
        self.assertEqual(item, journey.vehicle.latest_journey_data)

        item = {
            "Extensions": None,
            "ItemIdentifier": "1708f9be-0585-4b68-bc2d-c6fb84ebb983",
            "MonitoredVehicleJourney": {
                "DestinationName": "Theatre Royal",
                "DestinationRef": "036006218220",
                "DirectionRef": "OUTBOUND",
                "LineRef": "WindsorEtonCircular",
                "OperatorRef": "Awan",
                "OriginAimedDepartureTime": "2022-07-09T17:00:00+00:00",
                "OriginName": "Theatre Royal",
                "OriginRef": "036006218220",
                "PublishedLineName": "WindsorEtonCircular",
                "VehicleLocation": {"Latitude": "0.0", "Longitude": "0.0"},
                "VehicleRef": None,
            },
            "RecordedAtTime": "2022-07-09T17:03:26+00:00",
            "ValidUntilTime": "2022-07-11T00:20:56.514340",
        }
        command.handle_item(item)

    @time_machine.travel("2025-10-23T13:25:45.093+00:00")
    @patch_redis_client()
    def test_natx(self):
        command = import_bod_avl.Command()
        command.source = self.source

        command.handle_item(
            {
                "ItemIdentifier": "15707406X",
                "RecordedAtTime": "2025-10-23T04:32:29+00:00",
                "ValidUntilTime": "2025-10-23T04:37:55.104+00:00",
                "MonitoredVehicleJourney": {
                    "Bearing": "56",
                    "LineRef": "727",
                    "BlockRef": "727804",
                    "Monitored": "true",
                    "OriginRef": "900038174",
                    "OriginName": "Great Yarmouth Regent Road outside Market Gates",
                    "VehicleRef": "BV72XGA",
                    "OperatorRef": "NATX",
                    "DirectionRef": "outbound",
                    "DestinationRef": "900057230",
                    "DestinationName": "Heathrow Airport (T5) Arrivals forecourt Stops 11-15",
                    "VehicleLocation": {"Latitude": "52.59", "Longitude": "1.706"},
                    "PublishedLineName": "727",
                    "FramedVehicleJourneyRef": {
                        "DataFrameRef": "2025-10-23",
                        "DatedVehicleJourneyRef": "727804",
                    },
                    "OriginAimedDepartureTime": "2025-10-23T05:30:00+00:00",
                    "DestinationAimedArrivalTime": "2025-10-23T11:00:00+00:00",
                },
            }
        )
        command.save()

        vj = VehicleJourney.objects.get()
        self.assertEqual(str(vj.datetime), "2025-10-23 05:30:00+00:00")

        # OriginAimedDepsrtureTime has changed,
        # but DatedVehicleJourneyRef has not - it's more like a BlockRef here
        command.handle_item(
            {
                "ItemIdentifier": "157073930",
                "RecordedAtTime": "2025-10-23T13:19:49+00:00",
                "ValidUntilTime": "2025-10-23T13:25:45.093+00:00",
                "MonitoredVehicleJourney": {
                    "Bearing": "99",
                    "LineRef": "727",
                    "BlockRef": "727804",
                    "Monitored": "true",
                    "OriginRef": "900057230",
                    "OriginName": "Heathrow Airport (T5) Arrivals forecourt Stops 11-15",
                    "VehicleRef": "BV72XGA",
                    "OperatorRef": "NATX",
                    "DirectionRef": "inbound",
                    "DestinationRef": "900038174",
                    "DestinationName": "Great Yarmouth Regent Road outside Market Gates",
                    "VehicleLocation": {"Latitude": "51.48", "Longitude": "-0.452"},
                    "PublishedLineName": "727",
                    "FramedVehicleJourneyRef": {
                        "DataFrameRef": "2025-10-23",
                        "DatedVehicleJourneyRef": "727804",
                    },
                    "OriginAimedDepartureTime": "2025-10-23T13:10:00+00:00",
                    "DestinationAimedArrivalTime": "2025-10-23T19:00:00+00:00",
                },
            }
        )
        command.save()

        self.assertEqual(2, VehicleJourney.objects.all().count())
        vj = VehicleJourney.objects.last()
        self.assertEqual(str(vj.datetime), "2025-10-23 13:10:00+00:00")

    def test_tfl(self):
        command = import_bod_avl.Command()
        command.source = self.source
        # command.get_operator.cache_clear()

        Operator.objects.create(noc="TFLO", name="Transport for London")
        also = Operator.objects.create(noc="ALSO", name="Arriva London North")
        alno = Operator.objects.create(noc="ALNO", name="Arriva London South")
        OperatorCode.objects.bulk_create(
            [
                OperatorCode(operator=also, source=self.source, code="TFLO"),
                OperatorCode(operator=alno, source=self.source, code="TFLO"),
            ]
        )

        london_source = DataSource.objects.create(name="L")
        service = Service.objects.create(
            line_name="498", current=True, source=london_source
        )
        Route.objects.create(line_name="498", service=service, source=london_source)
        service.operator.set([also, alno])

        livery = Livery.objects.create(id=262, name="TfL", published=True)

        item = {
            "RecordedAtTime": "2022-05-23T12:15:47+00:00",
            "ItemIdentifier": "701f4d34-e231-40c8-b303-ee2500e05baa",
            "ValidUntilTime": "2022-05-23T12:21:28.747249",
            "MonitoredVehicleJourney": {
                "LineRef": "124",
                "DirectionRef": "2",
                "PublishedLineName": "498",
                "OperatorRef": "TFLO",
                # "OriginRef": "1500BD1",
                "OriginName": "Brentwood Sainsbury s",
                # "DestinationRef": "1500IM1041",
                "DestinationName": "Holiday Inn",
                "OriginAimedDepartureTime": "2022-05-23T12:08:00+00:00",
                "VehicleLocation": {"Longitude": "0.285472", "Latitude": "51.61536"},
                "Bearing": "225.0",
                "VehicleJourneyRef": "393473",
                "VehicleRef": "SN16OLO",
            },
            "Extensions": None,
        }

        with patch_redis_client():
            command.handle_item(item)
            command.save()

        journey = VehicleJourney.objects.get()
        self.assertEqual(str(journey.datetime), "2022-05-23 12:08:00+00:00")

        self.assertEqual(journey.service, service)

        vehicle = journey.vehicle
        self.assertEqual(vehicle.livery, livery)
        self.assertEqual(vehicle.reg, "SN16OLO")

        # BODS adds TfL's seconds to local midnight, not noon minus 12 hours,
        # so is an hour out on the days the clocks change
        for vehicle_ref, recorded_at, departure, expected in (
            (
                "LJ16NAC",  # random day
                "2026-10-24T09:05:00+00:00",
                "2026-10-24T09:00:00.000Z",
                "2026-10-24 09:00:00+00:00",
            ),
            (
                "LJ16NAA",  # clocks went back at midnight
                "2026-10-25T10:05:00+00:00",
                "2026-10-25T09:00:00.000Z",
                "2026-10-25 10:00:00+00:00",
            ),
            (
                "LJ16NAB",  # clocks went forward at midnight
                "2026-03-29T09:05:00+00:00",
                "2026-03-29T10:00:00.000Z",
                "2026-03-29 09:00:00+00:00",
            ),
        ):
            item["RecordedAtTime"] = recorded_at
            item["MonitoredVehicleJourney"]["VehicleRef"] = vehicle_ref
            item["MonitoredVehicleJourney"]["OriginAimedDepartureTime"] = departure
            with patch_redis_client():
                command.handle_item(item)
                command.save()
            journey = VehicleJourney.objects.get(vehicle__reg=vehicle_ref)
            self.assertEqual(str(journey.datetime), expected)

    def test_tfl_stops_corrected(self):
        """first item for a new journey has the previous journey's stops,
        so no trip is matched until a later item corrects them"""
        command = import_bod_avl.Command()
        command.source = self.source

        service = Service.objects.create(line_name="205", current=True)
        route = Route.objects.create(
            service=service, source=DataSource.objects.create(name="L")
        )
        trip = Trip.objects.create(
            route=route, start="17:13:00", end="18:30:00", headsign="Paddington"
        )
        for atco_code in ("490004206J", "490000144P"):
            trip.stoptime_set.create(
                stop=StopPoint.objects.create(atco_code=atco_code, active=True)
            )
        trip.destination_id = "490000144P"
        trip.save(update_fields=["destination"])
        vehicle = Vehicle.objects.create(code="MF25HKP")

        item = {
            "RecordedAtTime": "2026-10-20T16:13:33+00:00",
            "MonitoredVehicleJourney": {
                "PublishedLineName": "205",
                "OperatorRef": "TFLO",
                "OriginRef": "490004215M",
                "DestinationRef": "490004206J",
                "OriginAimedDepartureTime": "2026-10-20T16:13:00+00:00",
            },
        }
        journey = command.get_journey(item, vehicle)
        self.assertEqual(journey.service, service)
        self.assertIsNone(journey.trip)

        journey.date = date(2026, 10, 20)
        vehicle.latest_journey = journey
        vehicle.latest_journey_data = copy.deepcopy(item)
        item["MonitoredVehicleJourney"]["OriginRef"] = "490004206J"
        item["MonitoredVehicleJourney"]["DestinationRef"] = "490000144P"
        journey = command.get_journey(item, vehicle)
        self.assertEqual(journey.trip, trip)
        self.assertIsNone(journey.date)  # for handle_item to work out from the trip
        self.assertEqual(journey.destination, "Paddington")

        # latest_journey_data from another source
        journey.trip = None
        vehicle.latest_journey_data = {"foo": "bar"}
        self.assertIsNone(command.get_journey(item, vehicle).trip)

    @patch_redis_client()
    def test_nottingham(self):
        command = import_bod_avl.Command()
        command.source = self.source

        o = Operator.objects.create(noc="NCTR")
        OperatorCode.objects.create(operator=o, code="NT", source=self.source)
        service = Service.objects.create(line_name="35")
        service.operator.add(o)
        r = Route.objects.create(line_name="35", service=service, source=self.source)
        c = Calendar.objects.create(
            mon=True,
            tue=True,
            wed=True,
            thu=True,
            fri=True,
            start_date="2024-07-04",
        )
        stop = StopPoint.objects.create(atco_code="3390BU05", active=True)
        t = Trip.objects.create(
            start="08:01:00",
            end="09:05:00",
            block="4035",
            calendar=c,
            route=r,
            destination=stop,
        )
        # duplicate
        Trip.objects.create(
            start="08:01:00",
            end="09:05:00",
            block="4035",
            route=r,
            destination=stop,
        )
        item = {
            "RecordedAtTime": "2024-07-05T06:56:03+00:00",
            "MonitoredVehicleJourney": {
                "Bearing": "75.0",
                "LineRef": "NT35",
                "BlockRef": "4035",
                "VehicleRef": "531",
                "OperatorRef": "NCTR",
                "DirectionRef": "outbound",
                "DestinationRef": "NT3390BU05",
                "DestinationName": "Bulwell Bus Station stand E",
                "VehicleLocation": {"Latitude": "52.95633", "Longitude": "-1.148409"},
                "PublishedLineName": "35",
                "VehicleJourneyRef": "NT35-Out-4035-NT3390J3-2024-07-05T08:01:00-2024-07-05",
                "DestinationAimedArrivalTime": "2024-07-05T08:05:00+00:00",
            },
        }
        command.handle_item(item)
        command.save()
        vj = VehicleJourney.objects.get()
        self.assertEqual(vj.service, service)
        self.assertEqual(vj.trip, t)

        # trip after midnight
        t_2 = Trip.objects.create(
            start="24:02:00",
            end="24:05:00",
            block="4035",
            calendar=c,
            route=r,
            destination=stop,
        )
        item["RecordedAtTime"] = "2024-07-05T23:02:56+00:00"
        item["MonitoredVehicleJourney"]["VehicleJourneyRef"] = (
            "NT11-Out-51011-NT3390W3-2024-07-06T00:02:00-2024-07-05"
        )
        item["MonitoredVehicleJourney"]["VehicleLocation"] = {
            "Latitude": "53.0",
            "Longitude": "-1.12",
        }
        command.handle_item(item)
        command.save()
        vj = VehicleJourney.objects.last()
        self.assertEqual(vj.service, service)
        self.assertEqual(vj.trip, t_2)

    @patch_redis_client()
    def test_ambiguous_operator(self):
        command = import_bod_avl.Command()
        command.source = self.source
        # command.get_operator.cache_clear()

        vehicle = Vehicle.objects.create(
            operator_id="TNXB", code="4407", fleet_code="4407", fleet_number=4407
        )

        command.handle_item(
            {
                "RecordedAtTime": "2022-05-23T09:19:56+00:00",
                "ItemIdentifier": "8fa84dbe-e4f7-45ed-abbc-8709de59b7e9",
                "ValidUntilTime": "2022-05-23T12:36:03.702621",
                "MonitoredVehicleJourney": {
                    "LineRef": "DEAD",
                    "FramedVehicleJourneyRef": {
                        "DataFrameRef": "2022-05-23",
                        "DatedVehicleJourneyRef": "0",
                    },
                    "PublishedLineName": "DEAD",
                    "OperatorRef": "CV",
                    "VehicleLocation": {
                        "Longitude": "-1.505448",
                        "Latitude": "52.421363",
                    },
                    "Bearing": "205.0",
                    "VehicleRef": "CV-4407",
                },
                "Extensions": None,
            }
        )
        command.handle_item(
            {
                "RecordedAtTime": "2022-05-23T12:30:32+00:00",
                "ItemIdentifier": "7da087e7-0143-4738-9951-36eb6b190932",
                "ValidUntilTime": "2022-05-23T12:36:03.780564",
                "MonitoredVehicleJourney": {
                    "LineRef": "C19",
                    "FramedVehicleJourneyRef": {
                        "DataFrameRef": "2022-05-23",
                        "DatedVehicleJourneyRef": "15",
                    },
                    "PublishedLineName": "C19",
                    "OperatorRef": "CV",
                    "VehicleLocation": {
                        "Longitude": "-1.52882",
                        "Latitude": "52.392785",
                    },
                    "Bearing": "210.0",
                    "VehicleRef": "CV-840",
                },
                "Extensions": None,
            }
        )
        command.save()

        journey_1, journey_2 = VehicleJourney.objects.all()

        self.assertEqual(journey_1.vehicle, vehicle)
        self.assertEqual(
            journey_1.vehicle.operator.name, "National Express West Midlands"
        )

        self.assertEqual(journey_2.vehicle.reg, "")
        self.assertEqual(journey_2.vehicle.operator.name, "National Express Coventry")

    def test_placeholder_stop_refs(self):
        # Ticketer briefly sends the line name as OriginRef and DestinationRef,
        # and no OriginAimedDepartureTime, at the start of a journey
        Operator.objects.create(noc="TMSB")
        harlow = Service.objects.create(
            line_name="23",
            current=True,
            geometry="MULTILINESTRING((0.0937 51.762, 0.1449 51.781))",
        )
        peterborough = Service.objects.create(
            line_name="23",
            current=True,
            geometry="MULTILINESTRING((-0.3231 52.535, -0.2465 52.575))",
        )
        harlow.operator.add("TMSB")
        peterborough.operator.add("TMSB")

        command = import_bod_avl.Command()
        command.source = self.source

        def item(recorded_at_time, **kwargs):
            return {
                "RecordedAtTime": recorded_at_time,
                "MonitoredVehicleJourney": {
                    "LineRef": "23",
                    "DirectionRef": "clockwise",
                    "FramedVehicleJourneyRef": {
                        "DataFrameRef": "2026-10-28",
                        "DatedVehicleJourneyRef": "23012",
                    },
                    "PublishedLineName": "23",
                    "OperatorRef": "TMSB",
                    "VehicleLocation": {
                        "Longitude": "0.09328",
                        "Latitude": "51.772031",
                    },
                    "BlockRef": "4121",
                    "VehicleRef": "CE71_GAL_330",
                    **kwargs,
                },
                "Extensions": None,
            }

        with patch_redis_client(), time_machine.travel("2026-10-28T09:48:30Z"):
            command.handle_item(
                item(
                    "2026-10-28T09:48:08+00:00",
                    OriginRef="23",
                    DestinationRef="23",
                    DestinationName="Church_Langley",
                )
            )
            command.save()
        with patch_redis_client(), time_machine.travel("2026-10-28T09:50:00Z"):
            command.handle_item(
                item(
                    "2026-10-28T09:49:37+00:00",
                    OriginAimedDepartureTime="2026-10-28T09:45:00+00:00",
                    DestinationName="Temp_Bus_Station",
                )
            )
            command.save()

        journey = VehicleJourney.objects.get()
        self.assertEqual(journey.service, harlow)
        self.assertEqual(journey.datetime, datetime(2026, 10, 28, 9, 45, tzinfo=UTC))

    def test_destination_not_in_timetable(self):
        group = OperatorGroup.objects.create(name="Transdev", slug="transdev")
        operator = Operator.objects.create(noc="VISB", group=group)
        clitheroe = Service.objects.create(line_name="5", current=True)
        ormskirk = Service.objects.create(line_name="5", current=True)
        clitheroe.operator.add(operator)
        ormskirk.operator.add(operator)
        clitheroe.stops.add(
            StopPoint.objects.create(atco_code="25001657", active=True),
            through_defaults={"order": 1},
        )
        ormskirk.stops.add(
            StopPoint.objects.create(atco_code="2500IMG3", active=True),
            through_defaults={"order": 1},
        )

        command = import_bod_avl.Command()
        command.source = self.source
        item = {
            "MonitoredVehicleJourney": {
                "LineRef": "5",
                "OperatorRef": "VISB",
                "OriginRef": "25001657",
                "DestinationRef": "2500IMG2340",
            }
        }
        self.assertEqual(
            command.get_service(command.get_operator("VISB"), item, "5", "VISB"),
            clitheroe,
        )

    def test_destination_missing_leading_zero(self):
        group = OperatorGroup.objects.create(name="Arriva", slug="arriva")
        operator = Operator.objects.create(noc="GPLM", group=group)
        luton = Service.objects.create(line_name="A", current=True)
        manchester = Service.objects.create(line_name="A", current=True)
        luton.operator.add(operator)
        manchester.operator.add(operator)
        luton.stops.add(
            StopPoint.objects.create(atco_code="02900040", active=True),
            through_defaults={"order": 1},
        )
        manchester.stops.add(
            StopPoint.objects.create(atco_code="1800AMIC0D1", active=True),
            through_defaults={"order": 1},
        )

        command = import_bod_avl.Command()
        command.source = self.source
        item = {
            "MonitoredVehicleJourney": {
                "LineRef": "A",
                "OperatorRef": "GPLM",
                "DestinationRef": "2900040",
            }
        }
        self.assertEqual(
            command.get_service(command.get_operator("GPLM"), item, "A", "GPLM"),
            luton,
        )

    def test_get_stop_ref(self):
        mvj = {
            "LineRef": "1066",
            "PublishedLineName": "1066",
            "OriginRef": "1066",
            "DestinationRef": "1400HS0001",
        }
        self.assertIsNone(import_bod_avl.get_stop_ref(mvj, "OriginRef"))
        self.assertEqual(
            import_bod_avl.get_stop_ref(mvj, "DestinationRef"), "1400HS0001"
        )
        self.assertIsNone(import_bod_avl.get_stop_ref({}, "OriginRef"))

    def test_same_journey_no_service(self):
        service = Service.objects.create(line_name="23")
        other_service = Service.objects.create(line_name="23")
        now = datetime(2026, 10, 28, 9, 50, tzinfo=UTC)
        last_journey = VehicleJourney(
            route_name="23",
            code="23012",
            datetime=datetime(2026, 10, 28, 9, 48, 8, tzinfo=UTC),
        )
        journey = VehicleJourney(
            route_name="23",
            code="23012",
            service=service,
            datetime=datetime(2026, 10, 28, 9, 45, tzinfo=UTC),
        )
        self.assertTrue(same_journey(journey, last_journey, now))
        last_journey.service = service
        journey.service = None
        self.assertTrue(same_journey(journey, last_journey, now))
        journey.service = other_service
        self.assertFalse(same_journey(journey, last_journey, now))

    def test_debugger(self):
        service = Service.objects.create(line_name="21C")
        service.operator.add("NIBS")
        route = Route.objects.create(service=service, source=self.source)
        calendar = Calendar.objects.create(
            mon=True,
            tue=True,
            wed=True,
            thu=True,
            fri=True,
            sat=True,
            sun=True,
            start_date="2021-01-01",
        )
        trip = Trip.objects.create(
            start="18:08:000",
            end="19:00:00",
            route=route,
            calendar=calendar,
            inbound=True,
        )

        response = self.client.post(
            "/vehicles/debug",
            {
                "data": """{
"Extensions": null,
"ItemIdentifier": "86cc7f7f-d80d-4e49-beae-0ca20f90ed68",
"RecordedAtTime": "2021-12-30T18:02:49+00:00",
"ValidUntilTime": "2021-12-30T18:08:26.472197",
"MonitoredVehicleJourney": {
"Bearing": "328.0",
"LineRef": "21C",
"BlockRef": "7550",
"VehicleRef": "nibs_443_-_YX10_FEU",
"OperatorRef": "NIBS",
"DirectionRef": "inbound",
"VehicleLocation": {
"Latitude": "51.712366",
"Longitude": "0.245008"
},
"PublishedLineName": "21C",
"VehicleJourneyRef": "1808"
}
}"""
            },
        )

        self.assertEqual(response.context["result"]["journey"].code, "1808")
        self.assertEqual(response.context["result"]["journey"].service, service)
        self.assertEqual(response.context["result"]["journey"].trip, trip)

    def test_debugger_error(self):
        response = self.client.post("/vehicles/debug", {"data": "trdgserawse/"})
        self.assertIn(
            "that isn&#x27;t valid JSON", str(response.context["form"].errors)
        )

    def test_zipfile(self):
        self.source.url = "https://data.bus-data.dft.gov.uk/avl/download/sirivm_tfl"
        command = import_bod_avl.Command()
        command.source = self.source

        with use_cassette(self.vcr_path / "bod_avl_zipfile.yaml"):
            items = command.get_items()
        self.assertEqual(items, [])

        self.source.url = "https://bustimes.org/404"
        with (
            use_cassette(self.vcr_path / "bod_avl_error.yaml"),
            self.assertRaises(HTTPError),
        ):
            command.get_items()

    def test_tfw_bods_coexistence(self):
        tfw = DataSource.objects.create(name="Transport for Wales")
        bods = self.source

        bods_command = import_bod_avl.Command()
        bods_command.source = bods

        tfw_command = import_bod_avl.Command()
        tfw_command.source = tfw

        bods_data = {
            "Extensions": {
                "VehicleJourney": {
                    "Operational": {
                        "TicketMachine": {
                            "JourneyCode": "0732",
                            "TicketMachineServiceCode": "60T3",
                        }
                    },
                    "VehicleUniqueId": "YW25 DDN",
                }
            },
            "RecordedAtTime": "2026-02-07T07:25:36+00:00",
            "MonitoredVehicleJourney": {
                "Bearing": "320",
                "LineRef": "T3",
                "BlockRef": "C303",
                "OriginRef": "5400AWD70018",
                "OriginName": "Jubilee_Road",
                "VehicleRef": "YW25_DDN",
                "OperatorRef": "LLCO",
                "DirectionRef": "outbound",
                "DestinationRef": "5140WDB25304",
                "DestinationName": "Bus_Station",
                "VehicleLocation": {"Latitude": "52.720813", "Longitude": "-4.054096"},
                "PublishedLineName": "T3",
                "FramedVehicleJourneyRef": {
                    "DataFrameRef": "2026-02-07",
                    "DatedVehicleJourneyRef": "0732",
                },
                "OriginAimedDepartureTime": "2026-02-07T07:32:00+00:00",
                "DestinationAimedArrivalTime": "2026-02-07T10:10:00+00:00",
            },
        }
        tfw_data = {
            "RecordedAtTime": "2026-02-07T07:25:36+00:00",
            "VehicleMonitoringRef": "LLCO-YW25_DDN",
            "MonitoredVehicleJourney": {
                "Bearing": "0",
                "InPanic": "false",
                "BlockRef": "Unknown",
                "Monitored": "false",
                "VehicleRef": "LLCO-YW25_DDN",
                "OperatorRef": "LLCO",
                "VehicleLocation": {"Latitude": "52.720813", "Longitude": "-4.054096"},
                "VehicleFeatureRef": "lowFloor",
                "VehicleJourneyRef": None,
            },
        }

        with patch_redis_client():
            tfw_command.handle_item(tfw_data)
            tfw_command.save()

            bods_command.handle_item(bods_data)
            bods_command.save()

        vehicle = Vehicle.objects.get(reg="YW25DDN")
        journey = vehicle.latest_journey
        self.assertEqual(journey.route_name, "T3")
        self.assertEqual(journey.source, bods)
        self.assertEqual(journey.code, "0732")

    def test_stale_position_from_second_feed(self):
        # (like Stagecoach) the vehicle is in the feed twice, under two VehicleRefs,
        # and one of them keeps reporting the same old position with new timestamps
        command = import_bod_avl.Command()
        command.source = self.source

        vehicle = Vehicle.objects.create(code="10070", reg="SK63AUT")
        VehicleCode.objects.bulk_create(
            [
                VehicleCode(code="SCOX:10070", scheme="BODS", vehicle=vehicle),
                VehicleCode(code="SCOX:SK63AUT", scheme="BODS", vehicle=vehicle),
            ]
        )

        def item(vehicle_ref, recorded_at, longitude, latitude):
            return {
                "RecordedAtTime": recorded_at,
                "MonitoredVehicleJourney": {
                    "LineRef": "S4",
                    "PublishedLineName": "S4",
                    "DirectionRef": "outbound",
                    "OperatorRef": "SCOX",
                    "FramedVehicleJourneyRef": {
                        "DataFrameRef": "2026-10-16",
                        "DatedVehicleJourneyRef": "1001",
                    },
                    "OriginAimedDepartureTime": "2026-10-16T05:45:00+01:00",
                    "VehicleLocation": {"Longitude": longitude, "Latitude": latitude},
                    "VehicleRef": vehicle_ref,
                },
            }

        def cycle(items, when):
            command.source.datetime = datetime.fromisoformat(when)
            (changed, changed_journey, ci, cj, _) = command.get_changed_items(items)
            command.handle_items(changed_journey, cj)
            command.handle_items(changed, ci)

        with patch_redis_client() as redis_client:

            def coordinates():
                return json.loads(redis_client.get(f"vehicle{vehicle.id}"))[
                    "coordinates"
                ]

            cycle(
                [
                    item(
                        "SK63AUT", "2026-10-16T05:54:04+01:00", "-1.33022", "52.04579"
                    ),
                    item("10070", "2026-10-16T05:54:13+01:00", "-1.33057", "52.04478"),
                ],
                "2026-10-16T05:54:30+01:00",
            )
            self.assertEqual(coordinates(), [-1.33057, 52.04478])

            cycle(
                [
                    item("10070", "2026-10-16T05:54:28+01:00", "-1.32886", "52.04319"),
                    item(
                        "SK63AUT", "2026-10-16T05:54:24+01:00", "-1.33022", "52.04579"
                    ),
                ],
                "2026-10-16T05:54:40+01:00",
            )
            self.assertEqual(coordinates(), [-1.32886, 52.04319])

            cycle(
                [item("SK63AUT", "2026-10-16T05:54:44+01:00", "-1.33022", "52.04579")],
                "2026-10-16T05:54:50+01:00",
            )
            self.assertEqual(coordinates(), [-1.32886, 52.04319])

    def test_stale_position_after_many_live_ones(self):
        # (Stagecoach Merseyside 80555) the stale feed repeats its old position
        # only every few minutes - after the live feed has reported many more
        command = import_bod_avl.Command()
        command.source = self.source

        vehicle = Vehicle.objects.create(code="80555", reg="SN26XZO")
        VehicleCode.objects.bulk_create(
            [
                VehicleCode(code="SCMY:80555", scheme="BODS", vehicle=vehicle),
                VehicleCode(code="SCMY:SCMY-80555", scheme="BODS", vehicle=vehicle),
            ]
        )

        def item(vehicle_ref, recorded_at, longitude, latitude):
            return {
                "RecordedAtTime": f"2026-10-28T{recorded_at}+00:00",
                "MonitoredVehicleJourney": {
                    "LineRef": "17A",
                    "PublishedLineName": "17A",
                    "DirectionRef": "outbound",
                    "OperatorRef": "SCMY",
                    "FramedVehicleJourneyRef": {
                        "DataFrameRef": "2026-10-28",
                        "DatedVehicleJourneyRef": "1562",
                    },
                    "OriginAimedDepartureTime": "2026-10-28T22:04:00+00:00",
                    "VehicleLocation": {"Longitude": longitude, "Latitude": latitude},
                    "VehicleRef": vehicle_ref,
                },
            }

        stale = item("SCMY-80555", "22:43:50", "-2.93471", "53.44181")
        live = [
            item("80555", "22:43:46", "-2.93484", "53.44160"),
            item("80555", "22:44:01", "-2.93761", "53.44097"),
            item("80555", "22:44:31", "-2.93863", "53.44068"),
            item("80555", "22:44:46", "-2.94013", "53.44008"),
            item("80555", "22:45:01", "-2.94201", "53.43952"),
            item("80555", "22:45:16", "-2.94398", "53.43901"),
            item("80555", "22:45:31", "-2.94602", "53.43853"),
        ]

        def cycle(items, when):
            command.source.datetime = datetime.fromisoformat(f"2026-10-28T{when}+00:00")
            (changed, changed_journey, ci, cj, _) = command.get_changed_items(items)
            command.handle_items(changed_journey, cj)
            command.handle_items(changed, ci)

        with patch_redis_client() as redis_client:

            def coordinates():
                return json.loads(redis_client.get(f"vehicle{vehicle.id}"))[
                    "coordinates"
                ]

            cycle([live[0], stale], "22:43:55")
            self.assertEqual(coordinates(), [-2.93471, 53.44181])

            for live_item in live[1:]:
                cycle([live_item, stale], live_item["RecordedAtTime"][11:19])
            self.assertEqual(coordinates(), [-2.94602, 53.43853])

            # the same old position again, with a new timestamp
            stale = item("SCMY-80555", "22:47:34", "-2.93471", "53.44181")
            cycle([live[-1], stale], "22:47:40")
            self.assertEqual(coordinates(), [-2.94602, 53.43853])

    def test_stuck_position_after_expiry(self):
        # a stuck GPS keeps reporting the same position with new timestamps -
        # after the Redis key expires (15 minutes after the position's timestamp)
        # it shouldn't reappear with a new timestamp
        command = import_bod_avl.Command()
        command.source = self.source

        vehicle = Vehicle.objects.create(code="80556", reg="SN26XZP")
        VehicleCode.objects.create(code="SCMY:80556", scheme="BODS", vehicle=vehicle)

        def item(recorded_at, longitude):
            return {
                "RecordedAtTime": f"2026-10-28T{recorded_at}+00:00",
                "MonitoredVehicleJourney": {
                    "LineRef": "17A",
                    "PublishedLineName": "17A",
                    "DirectionRef": "outbound",
                    "OperatorRef": "SCMY",
                    "FramedVehicleJourneyRef": {
                        "DataFrameRef": "2026-10-28",
                        "DatedVehicleJourneyRef": "1562",
                    },
                    "OriginAimedDepartureTime": "2026-10-28T22:04:00+00:00",
                    "VehicleLocation": {"Longitude": longitude, "Latitude": "53.44"},
                    "VehicleRef": "80556",
                },
            }

        def cycle(items, when):
            command.source.datetime = datetime.fromisoformat(f"2026-10-28T{when}+00:00")
            (changed, changed_journey, ci, cj, _) = command.get_changed_items(items)
            command.handle_items(changed_journey, cj)
            command.handle_items(changed, ci)

        with patch_redis_client() as redis_client:
            key = f"vehicle{vehicle.id}"

            cycle([item("22:10:00", "-2.93")], "22:10:05")
            self.assertEqual(
                json.loads(redis_client.get(key))["datetime"],
                "2026-10-28T22:10:00+00:00",
            )

            cycle([item("22:20:00", "-2.93")], "22:20:05")  # stuck
            self.assertEqual(
                json.loads(redis_client.get(key))["datetime"],
                "2026-10-28T22:10:00+00:00",
            )

            redis_client.delete(key)  # expired
            cycle([item("22:26:00", "-2.93")], "22:26:05")  # still stuck
            self.assertIsNone(redis_client.get(key))

            cycle([item("22:27:00", "-2.94")], "22:27:05")  # moved
            self.assertEqual(
                json.loads(redis_client.get(key))["coordinates"], [-2.94, 53.44]
            )

    def test_alternating_journeys(self):
        # (trentbarton 116) successive updates alternate between two journeys
        command = import_bod_avl.Command()
        command.source = self.source

        vehicle = Vehicle.objects.create(code="0116_-_YX67_UXV", reg="YX67UXV")

        def item(line_ref, journey_ref, departure, recorded_at, latitude):
            return {
                "RecordedAtTime": recorded_at,
                "MonitoredVehicleJourney": {
                    "LineRef": line_ref,
                    "PublishedLineName": line_ref,
                    "DirectionRef": "inbound",
                    "OperatorRef": "BRTB",
                    "FramedVehicleJourneyRef": {
                        "DataFrameRef": "2026-10-26",
                        "DatedVehicleJourneyRef": journey_ref,
                    },
                    "OriginAimedDepartureTime": departure,
                    "VehicleLocation": {"Longitude": "-1.2535", "Latitude": latitude},
                    "VehicleRef": "0116_-_YX67_UXV",
                },
            }

        def cycle(items, when):
            command.source.datetime = datetime.fromisoformat(when)
            (changed, changed_journey, ci, cj, _) = command.get_changed_items(items)
            command.handle_items(changed_journey, cj)
            command.handle_items(changed, ci)

        with patch_redis_client():
            for i in range(7):  # ending on the older journey
                when = f"2026-10-27T00:3{i}:00+00:00"
                if i % 2:
                    items = [
                        item(
                            "mln",
                            "112407",
                            "2026-10-27T00:07:00+00:00",
                            when,
                            f"52.9{i}",
                        )
                    ]
                else:
                    items = [
                        item(
                            "sky",
                            "112358",
                            "2026-10-26T23:58:00+00:00",
                            when,
                            f"52.9{i}",
                        )
                    ]
                cycle(items, when)

        self.assertEqual(
            sorted(vehicle.vehiclejourney_set.values_list("route_name", flat=True)),
            ["mln", "sky"],
        )
        # doesn't flip back to the older journey
        vehicle.refresh_from_db()
        self.assertEqual(vehicle.latest_journey.route_name, "mln")

    def test_new_earlier_journey_becomes_latest(self):
        # driver signed onto the next trip by mistake, then back onto the current one
        command = import_bod_avl.Command()
        command.source = self.source
        vehicle = Vehicle.objects.create(code="4351", reg="YX67UXV")

        def cycle(when, latitude, journey_ref, departure):
            item = {
                "RecordedAtTime": when,
                "MonitoredVehicleJourney": {
                    "LineRef": "85",
                    "OperatorRef": "AKSS",
                    "FramedVehicleJourneyRef": {
                        "DataFrameRef": "2026-11-06",
                        "DatedVehicleJourneyRef": journey_ref,
                    },
                    "OriginAimedDepartureTime": departure,
                    "VehicleLocation": {"Longitude": "0.52", "Latitude": latitude},
                    "VehicleRef": "4351",
                },
            }
            command.source.datetime = datetime.fromisoformat(when)
            (changed, changed_journey, ci, cj, _) = command.get_changed_items([item])
            command.handle_items(changed_journey, cj)
            command.handle_items(changed, ci)

        with patch_redis_client():
            cycle("2026-11-06T09:09:00+00:00", "51.27", "1044", "2026-11-06T09:30:00Z")
            cycle("2026-11-06T09:10:00+00:00", "51.28", "1021", "2026-11-06T09:07:00Z")

        vehicle.refresh_from_db()
        self.assertEqual(vehicle.vehiclejourney_set.count(), 2)
        self.assertEqual(vehicle.latest_journey.code, "1021")

    def test_restart_position_not_newer(self):
        # after a restart, the first item isn't newer than the location in Redis,
        # so isn't handled - the next item mustn't be treated as the same journey
        vehicle = Vehicle.objects.create(code="4351", reg="YX67UXV")

        def item(when, latitude):
            return {
                "RecordedAtTime": when,
                "MonitoredVehicleJourney": {
                    "LineRef": "85",
                    "OperatorRef": "AKSS",
                    "FramedVehicleJourneyRef": {
                        "DataFrameRef": "2026-11-06",
                        "DatedVehicleJourneyRef": "1021",
                    },
                    "OriginAimedDepartureTime": "2026-11-06T09:07:00Z",
                    "VehicleLocation": {"Longitude": "0.52", "Latitude": latitude},
                    "VehicleRef": "4351",
                },
            }

        def cycle(command, when, latitude):
            command.source.datetime = datetime.fromisoformat(when)
            items = [item(when, latitude)]
            (changed, changed_journey, ci, cj, _) = command.get_changed_items(items)
            command.handle_items(changed_journey, cj)
            command.handle_items(changed, ci)
            return changed_journey

        with patch_redis_client():
            command = import_bod_avl.Command()
            command.source = self.source
            cycle(command, "2026-11-06T09:09:00+00:00", "51.27")

            command = import_bod_avl.Command()  # restarted
            command.source = self.source
            cycle(command, "2026-11-06T09:09:00+00:00", "51.27")
            self.assertTrue(cycle(command, "2026-11-06T09:10:00+00:00", "51.28"))

        self.assertEqual(vehicle.vehiclejourney_set.count(), 1)

    def test_two_buses_ticketer_first_item(self):
        # (akss-4351) two buses reporting as the same vehicle - so latest_journey is
        # often the other bus's journey - and the first item of a journey has no
        # OriginAimedDepartureTime
        command = import_bod_avl.Command()
        command.source = self.source
        vehicle = Vehicle.objects.create(code="4351", reg="YX67UXV")

        def item(when, latitude, journey_ref, departure=None):
            item = {
                "RecordedAtTime": when,
                "MonitoredVehicleJourney": {
                    "LineRef": "85",
                    "OperatorRef": "AKSS",
                    "FramedVehicleJourneyRef": {
                        "DataFrameRef": "2026-11-06",
                        "DatedVehicleJourneyRef": journey_ref,
                    },
                    "VehicleLocation": {"Longitude": "0.54", "Latitude": latitude},
                    "VehicleRef": "4351",
                },
            }
            if departure:
                item["MonitoredVehicleJourney"]["OriginAimedDepartureTime"] = departure
            return item

        def cycle(when, items):
            command.source.datetime = datetime.fromisoformat(when)
            (changed, changed_journey, ci, cj, _) = command.get_changed_items(items)
            command.handle_items(changed_journey, cj)
            command.handle_items(changed, ci)

        with patch_redis_client():
            cycle(
                "2026-11-06T09:09:06+00:00",
                [
                    item("2026-11-06T09:09:00Z", "51.26", "1016", "2026-11-06T09:10Z"),
                    item("2026-11-06T09:09:06Z", "51.25", "1021"),
                ],
            )
            cycle(
                "2026-11-06T09:09:35+00:00",
                [
                    item("2026-11-06T09:09:30Z", "51.262", "1016", "2026-11-06T09:10Z"),
                    item("2026-11-06T09:09:35Z", "51.252", "1021", "2026-11-06T09:07Z"),
                ],
            )

        self.assertEqual(
            sorted(vehicle.vehiclejourney_set.values_list("code", "datetime")),
            [
                ("1016", datetime(2026, 11, 6, 9, 10, tzinfo=UTC)),
                ("1021", datetime(2026, 11, 6, 9, 7, tzinfo=UTC)),
            ],
        )

    def test_vehicle_cache(self):
        command = import_bod_avl.Command()
        command.source = self.source
        vehicle = Vehicle.objects.create(code="0116_-_YX67_UXV", reg="YX67UXV")

        def cycle(when, latitude, journey_ref="112407"):
            item = {
                "RecordedAtTime": when,
                "MonitoredVehicleJourney": {
                    "LineRef": "mln",
                    "OperatorRef": "BRTB",
                    "FramedVehicleJourneyRef": {
                        "DataFrameRef": "2026-10-26",
                        "DatedVehicleJourneyRef": journey_ref,
                    },
                    "OriginAimedDepartureTime": "2026-10-27T00:07:00+00:00",
                    "VehicleLocation": {"Longitude": "-1.2535", "Latitude": latitude},
                    "VehicleRef": "0116_-_YX67_UXV",
                },
            }
            command.source.datetime = datetime.fromisoformat(when)
            (changed, changed_journey, ci, cj, _) = command.get_changed_items([item])
            with CaptureQueriesContext(connection) as queries:
                command.handle_items(changed_journey, cj)
                command.handle_items(changed, ci)
            return any("vehicles_vehiclecode" in q["sql"] for q in queries)

        with patch_redis_client() as redis_client:
            self.assertTrue(cycle("2026-10-27T00:30:00+00:00", "52.91"))
            # same journey - cached
            self.assertFalse(cycle("2026-10-27T00:31:00+00:00", "52.92"))
            # different journey
            self.assertTrue(cycle("2026-10-27T00:32:00+00:00", "52.93", "112408"))
            self.assertFalse(cycle("2026-10-27T00:33:00+00:00", "52.94", "112408"))
            # no location (e.g. vehicle merged - see signals.py)
            redis_client.delete(f"vehicle{vehicle.id}")
            self.assertTrue(cycle("2026-10-27T00:33:30+00:00", "52.945", "112408"))
            # another worker wrote a different journey
            key = f"vehicle{vehicle.id}"
            redis_client.set(
                key, json.dumps(json.loads(redis_client.get(key)) | {"journey_id": 1})
            )
            self.assertTrue(cycle("2026-10-27T00:33:40+00:00", "52.946", "112408"))
            self.assertFalse(cycle("2026-10-27T00:33:50+00:00", "52.947", "112408"))
            # expired
            with mock.patch(
                "vehicles.management.import_live_vehicles.monotonic",
                return_value=monotonic() + 301,
            ):
                self.assertTrue(cycle("2026-10-27T00:34:00+00:00", "52.95", "112408"))

        self.assertEqual(vehicle.vehiclejourney_set.count(), 1)

    def test_delete_clears_latest_location(self):
        vehicle = Vehicle.objects.create(code="YX67UXV")
        other = Vehicle.objects.create(code="YX67UXW")
        with patch_redis_client() as redis_client:
            redis_client.set(f"vehicle{vehicle.id}", "{}")
            redis_client.set(f"vehicle{other.id}", "{}")

            vehicle_id = vehicle.id
            with (
                mock.patch(
                    "vehicles.signals.delete_latest_location",
                    wraps=signals.delete_latest_location,
                ) as delete_latest_location,
                self.captureOnCommitCallbacks(execute=True),
            ):
                vehicle.delete()
            delete_latest_location.assert_called_once_with(vehicle_id)
            self.assertIsNone(redis_client.get(f"vehicle{vehicle_id}"))
            self.assertIsNotNone(redis_client.get(f"vehicle{other.id}"))

    def test_vehicle_in_two_places_at_once(self):
        # The same vehicle (a globally-unique registration) is reported by two
        # ticket machines at once: a spare/handheld one left switched on and
        # stationary at the bus station, and the one on the bus that's actually
        # out on the road. They resolve to the same Vehicle, so the stationary
        # one mustn't be allowed to drag the vehicle back to the bus station.
        command = import_bod_avl.Command()
        command.source = self.source

        vehicle = Vehicle.objects.create(
            code="2427_-_BF62UXX", reg="BF62UXX", fleet_code="2427"
        )
        VehicleCode.objects.bulk_create(
            [
                VehicleCode(
                    code="HRGT:2427_-_BF62UXX:2427", scheme="BODS", vehicle=vehicle
                ),
                VehicleCode(
                    code="YCST:2427_-_BF62UXX:2427", scheme="BODS", vehicle=vehicle
                ),
            ]
        )

        def handheld(recorded_at, item_identifier, longitude="-1.538119"):
            # stationary "Handheld" ticket machine at Harrogate Bus Station
            return {
                "RecordedAtTime": recorded_at,
                "ItemIdentifier": item_identifier,
                "MonitoredVehicleJourney": {
                    "LineRef": "Harrogate_Bus_Station",
                    "DirectionRef": "outbound",
                    "FramedVehicleJourneyRef": {
                        "DataFrameRef": "2026-06-05",
                        "DatedVehicleJourneyRef": "0415",
                    },
                    "PublishedLineName": "Harrogate_Bus_Station",
                    "OperatorRef": "HRGT",
                    "OriginRef": "Harrogate_Bus_Station",
                    "OriginName": "Handheld",
                    "DestinationRef": "Harrogate_Bus_Station",
                    "DestinationName": "Machine",
                    "VehicleLocation": {
                        "Longitude": longitude,
                        "Latitude": "53.993554",
                    },
                    "BlockRef": "0",
                    "VehicleRef": "2427_-_BF62UXX",
                },
                "Extensions": {
                    "VehicleJourney": {
                        "Operational": {
                            "TicketMachine": {
                                "TicketMachineServiceCode": "S_HGT",
                                "JourneyCode": "0415",
                            }
                        },
                        "VehicleUniqueId": "2427",
                    }
                },
            }

        # the bus actually out on the road, working the 840
        actual = {
            "RecordedAtTime": "2026-06-05T11:10:51+00:00",
            "ItemIdentifier": "fb399e13-9752-42f0-80c4-961a947fa7ff",
            "MonitoredVehicleJourney": {
                "LineRef": "840",
                "DirectionRef": "outbound",
                "FramedVehicleJourneyRef": {
                    "DataFrameRef": "2026-06-05",
                    "DatedVehicleJourneyRef": "0069",
                },
                "PublishedLineName": "840",
                "OperatorRef": "YCST",
                "OriginRef": "450030240",
                "OriginName": "Leeds_City_Bus_Station",
                "DestinationRef": "3200YNA90763",
                "DestinationName": "Thornton_Cross",
                "OriginAimedDepartureTime": "2026-06-05T09:00:00+00:00",
                "DestinationAimedArrivalTime": "2026-06-05T11:49:00+00:00",
                "VehicleLocation": {"Longitude": "-0.861806", "Latitude": "54.104675"},
                "Bearing": "65",
                "BlockRef": "5019",
                "VehicleRef": "2427_-_BF62UXX",
            },
            "Extensions": {
                "VehicleJourney": {
                    "Operational": {
                        "TicketMachine": {
                            "TicketMachineServiceCode": "1840",
                            "JourneyCode": "1000",
                        }
                    },
                    "VehicleUniqueId": "2427",
                }
            },
        }

        def cycle(items, when):
            command.source.datetime = datetime.fromisoformat(when)
            (changed, changed_journey, ci, cj, _) = command.get_changed_items(items)
            command.handle_items(changed_journey, cj)
            command.handle_items(changed, ci)

        with patch_redis_client() as redis_client:
            # first the bus reports from both machines at once
            cycle(
                [handheld("2026-06-05T11:10:20+00:00", "bf87afe5"), actual],
                "2026-06-05T11:11:14+00:00",
            )

            vehicle = Vehicle.objects.get(code="2427_-_BF62UXX")
            self.assertEqual(vehicle.latest_journey.route_name, "840")

            # then only the stationary handheld refreshes (the bus is mid-update)
            cycle(
                [handheld("2026-06-05T11:11:50+00:00", "aa000000")],
                "2026-06-05T11:12:00+00:00",
            )

            # the vehicle should still be shown on the 840, not dragged back to
            # the bus station by the stationary handheld
            vehicle = Vehicle.objects.get(code="2427_-_BF62UXX")
            self.assertEqual(vehicle.latest_journey.route_name, "840")
            journey_840 = vehicle.latest_journey

            # the handheld moves - its position mustn't go on the 840 journey
            cycle(
                [handheld("2026-06-05T11:12:30+00:00", "bb000000", "-1.537")],
                "2026-06-05T11:12:40+00:00",
            )

            journey_id = json.loads(redis_client.get(f"vehicle{vehicle.id}"))[
                "journey_id"
            ]
            self.assertNotEqual(journey_id, journey_840.id)
            self.assertEqual(
                VehicleJourney.objects.get(id=journey_id).route_name,
                "Harrogate_Bus_Station",
            )
