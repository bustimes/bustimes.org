import json
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import fakeredis
import time_machine
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from vcr import use_cassette

from busstops.models import DataSource, Operator

from ...models import (
    PrivacyZone,
    SiriSubscription,
    Vehicle,
    VehicleCode,
    VehicleJourney,
)
from ...tasks import SIRI_CHANNEL, handle_siri_post
from ...views import queue_device_location


@override_settings(
    CHANNEL_LAYERS={"bod_avl": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
)
class SiriPostTest(TestCase):
    @staticmethod
    def handle_siri_posts(count):
        """do what the import_bod_avl --siri worker would"""
        receive = async_to_sync(get_channel_layer("bod_avl").receive)
        for _ in range(count):
            message = receive(SIRI_CHANNEL)
            handle_siri_post.call_local(message["uuid"], message["data"], message["ip"])

    @classmethod
    def setUpTestData(cls):
        source = DataSource.objects.create(name="Transport for Whales")
        SiriSubscription.objects.create(
            name="Transport for Wales",
            source=source,
            uuid="475d1d1f-5708-4ee1-8f51-c63d948bc0b9",
            producer_url="https://bustimes.org/",
            operators="",
        )

    def test_subscribe(self):
        vcr_dir = Path(__file__).resolve().parent / "vcr"

        with (
            use_cassette(vcr_dir / "siri_vm_subscribe.yaml", match_on=["body"]),
            time_machine.travel("2023-12-15T08:24:05Z", tick=False),
            mock.patch(
                "vehicles.management.commands.siri_vm_subscribe.uuid.uuid4",
                return_value="f4dbb1f2-fa40-4774-816d-909353136c6d",
            ),
        ):
            with mock.patch(
                "vehicles.management.commands.siri_vm_subscribe.get_statuses",
                return_value=[[datetime(2023, 12, 15, 8, 20, tzinfo=UTC)]],
            ):
                call_command(
                    "siri_vm_subscribe",
                    "",
                    "http://example.com",
                    "Transport for Wales",
                )

            call_command(
                "siri_vm_subscribe",
                "",
                "http://example.com",
                "Transport for Wales",
            )
            source = DataSource.objects.get(name="Transport for Whales")
            self.assertEqual(
                source.datetime, datetime(2023, 12, 15, 8, 24, 5, tzinfo=UTC)
            )

            # subscribed less than an hour ago, so doesn't resubscribe
            call_command(
                "siri_vm_subscribe",
                "",
                "http://example.com",
                "Transport for Wales",
            )

            call_command(
                "siri_vm_subscribe",
                "",
                "http://example.com",
                "Transport for Wales",
                "subscription-ref-to-terminate",
            )

    def test_siri_post_404(self):
        response = self.client.post("/siri/7e491d62-e9de-44eb-b197-ab0419bb033d")
        self.assertEqual(404, response.status_code)

    def test_siri_post_heartbeat(self):
        # check that view is CSRF-exempt
        client = Client(enforce_csrf_checks=True)

        response = client.post(
            "/siri/475d1d1f-5708-4ee1-8f51-c63d948bc0b9",
            data="""<?xml version="1.0" encoding="UTF-8" ?>
<Siri xmlns="http://www.siri.org.uk/siri" version="1.3"
    xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
    xsi:schemaLocation="http://www.siri.org.uk/siri http://www.siri.org.uk/schema/1.3/siri.xsd">
    <HeartbeatNotification>
        <RequestTimestamp>2023-11-30T13:14:01+00:00</RequestTimestamp>
        <ProducerRef>Beluga</ProducerRef>
        <Status>true</Status>
        <ServiceStartedTime>2023-11-29T09:43:26+00:00</ServiceStartedTime>
    </HeartbeatNotification>
</Siri>""",
            content_type="text/xml",
        )
        self.assertEqual(200, response.status_code)
        self.handle_siri_posts(1)

    @time_machine.travel("2023-12-15T08:24:05Z")
    def test_siri_post_data(self):
        redis_client = fakeredis.FakeStrictRedis(version=7)

        data = """<?xml version="1.0" encoding="UTF-8" ?>
<Siri xmlns="http://www.siri.org.uk/siri" version="1.3"
    xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
    xsi:schemaLocation="http://www.siri.org.uk/siri http://www.siri.org.uk/schema/1.3/siri.xsd">
    <ServiceDelivery>
        <ResponseTimestamp>2024-03-15T06:09:42+00:00</ResponseTimestamp>
        <VehicleMonitoringDelivery>
            <SubscriptionRef>a80aac8a-29fa-42fe-9487-683a412b5c1f</SubscriptionRef>
            <VehicleActivity>
                <ItemIdentifier>TFW_BUSTIMES_VM:VEHICLESTATUSRT:1372:0</ItemIdentifier>
                <RecordedAtTime>2024-03-15T06:09:42+00:00</RecordedAtTime>
                <ValidUntilTime>2024-03-15T06:09:42+00:00</ValidUntilTime>
                <VehicleMonitoringRef>NADT-MB181</VehicleMonitoringRef>
                <MonitoredVehicleJourney>
                    <Bearing>0</Bearing>
                    <InPanic>false</InPanic>
                    <BlockRef>Unknown</BlockRef>
                    <Monitored>false</Monitored>
                    <VehicleRef>NADT-MB181</VehicleRef>
                    <OperatorRef>NADT</OperatorRef>
                    <VehicleLocation>
                        <Latitude>51.3869667</Latitude>
                        <Longitude>-3.3494811</Longitude>
                    </VehicleLocation>
                    <VehicleFeatureRef>lowFloor</VehicleFeatureRef>
                    <FramedVehicleJourneyRef>
                        <DataFrameRef>2024-03-15</DataFrameRef>
                        <DatedVehicleJourneyRef>UNKNOWN</DatedVehicleJourneyRef>
                    </FramedVehicleJourneyRef>
                </MonitoredVehicleJourney>
            </VehicleActivity>
        </VehicleMonitoringDelivery>
    </ServiceDelivery>
</Siri>"""

        with (
            mock.patch(
                "vehicles.management.import_live_vehicles.redis_client", redis_client
            ),
            override_settings(
                CACHES={
                    "default": {
                        "BACKEND": "django.core.cache.backends.redis.RedisCache",
                        "LOCATION": "redis://",
                        "OPTIONS": {"connection_class": fakeredis.FakeRedisConnection},
                    }
                },
            ),
        ):
            response = self.client.post(
                "/siri/475d1d1f-5708-4ee1-8f51-c63d948bc0b9",
                data=data,
                content_type="text/xml",
            )
            self.assertEqual(200, response.status_code)
            self.handle_siri_posts(1)

            response = self.client.get("/siri/475d1d1f-5708-4ee1-8f51-c63d948bc0b9")
            self.assertEqual(response.headers["Content-Type"], "text/xml")

        vehicle = Vehicle.objects.get()
        self.assertEqual(str(vehicle), "MB181")

    @time_machine.travel("2023-12-15T08:24:05Z")
    def test_overland(self):
        redis_client = fakeredis.FakeStrictRedis(version=7)

        # check that view is CSRF-exempt
        client = Client(enforce_csrf_checks=True)

        with (
            mock.patch(
                "vehicles.management.import_live_vehicles.redis_client", redis_client
            ),
            override_settings(
                CACHES={
                    "default": {
                        "BACKEND": "django.core.cache.backends.redis.RedisCache",
                        "LOCATION": "redis://",
                        "OPTIONS": {"connection_class": fakeredis.FakeRedisConnection},
                    }
                },
            ),
        ):
            uuid = "475d1d1f-5708-4ee1-8f51-c63d948bc0b9"
            data = {
                "locations": [
                    {
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [-48.3, 52.3]},
                        "properties": {
                            "timestamp": "2023-12-15T08:24:05Z",
                            "device_id": "NADT:MB182:34:1982",
                        },
                    }
                ]
            }

            for response in (
                client.post(f"/overland/{uuid}", data, content_type="application/json"),
                client.post(
                    "/overland",
                    data,
                    content_type="application/json",
                    headers={"Authorization": f"Bearer {uuid}"},
                ),
            ):
                self.assertEqual(200, response.status_code)
                self.assertEqual(response.text, """{"result":"ok"}""")

            self.handle_siri_posts(2)

            with self.assertRaises(KeyError):
                self.client.post("/overland", data, content_type="application/json")

            response = client.get("/siri/475d1d1f-5708-4ee1-8f51-c63d948bc0b9")
            self.assertEqual(response.headers["Content-Type"], "application/json")

        vehicle = Vehicle.objects.get()
        self.assertEqual(str(vehicle), "MB182")

    @time_machine.travel("2023-12-15T08:24:05Z")
    def test_traccar(self):
        redis_client = fakeredis.FakeStrictRedis(version=7)

        # check that view is CSRF-exempt
        client = Client(enforce_csrf_checks=True)

        with (
            mock.patch(
                "vehicles.management.import_live_vehicles.redis_client", redis_client
            ),
            override_settings(
                CACHES={
                    "default": {
                        "BACKEND": "django.core.cache.backends.redis.RedisCache",
                        "LOCATION": "redis://",
                        "OPTIONS": {"connection_class": fakeredis.FakeRedisConnection},
                    }
                },
            ),
        ):
            url = "/traccar/475d1d1f-5708-4ee1-8f51-c63d948bc0b9"

            for response in (
                client.post(
                    url,
                    {"id": "NADT:MB183:34:1983", "notificationToken": "abc"},
                ),
                # current Traccar Client
                client.post(
                    url,
                    {
                        "device_id": "NADT:MB183:34:1983",
                        "location": {
                            "timestamp": "2023-12-15T08:24:05.000Z",
                            "coords": {
                                "latitude": 52.3,
                                "longitude": -48.3,
                                "heading": -1,
                            },
                        },
                    },
                    content_type="application/json",
                ),
                # older OsmAnd protocol clients
                client.post(
                    url,
                    {
                        "deviceid": "NADT:MB183:34:1983",
                        "timestamp": "1702628645000",
                        "lat": "52.3",
                        "lon": "-48.3",
                    },
                ),
                client.post(
                    f"{url}?id=NADT:MB183:34:1983&timestamp=1702628655&lat=52.3&lon=-48.3&bearing=123",
                    "",
                    content_type="application/x-www-form-urlencoded",
                ),
            ):
                self.assertEqual(200, response.status_code)

            self.handle_siri_posts(3)

            response = client.get(url.replace("traccar", "siri"))
            self.assertEqual(
                response.text,
                "id: NADT:MB183:34:1983\ntimestamp: 1702628655\nlat: 52.3\nlon: -48.3\nbearing: 123",
            )

            vehicle = Vehicle.objects.get()
            location = json.loads(redis_client.get(f"vehicle{vehicle.id}"))
            self.assertEqual(location["heading"], 123)

        self.assertEqual(str(vehicle), "MB183")

    @time_machine.travel("2023-12-15T08:24:05Z")
    def test_limited_operators(self):
        redis_client = fakeredis.FakeStrictRedis(version=7)

        Operator.objects.create(noc="NABO", name="Preserved")
        Operator.objects.create(noc="SCOX", name="Stagecoach")
        old_vehicles = [
            Vehicle.objects.create(code=code, operator_id="SCOX")
            for code in ("YN51XMU", "YN51XMV", "YN51XMW")
        ]
        # previously matched to the old operator's vehicle
        VehicleCode.objects.create(
            code="NABO:YN51XMV", scheme="BODS", vehicle=old_vehicles[1]
        )
        source = DataSource.objects.create(name="bustimes.org")
        subscription = SiriSubscription.objects.create(name="Beluga", source=source)
        self.assertEqual(subscription.operators, "NABO")

        def post(device_id):
            response = self.client.post(
                f"/traccar/{subscription.uuid}",
                {"id": device_id, "timestamp": "1702628645", "lat": 52, "lon": -1},
                headers={"CF-Connecting-IP": "1.2.3.4"},
            )
            self.assertEqual(200, response.status_code)
            with self.assertLogs("vehicles.tasks", "INFO") as logs:
                self.handle_siri_posts(1)
            return logs.output

        with mock.patch(
            "vehicles.management.import_live_vehicles.redis_client", redis_client
        ):
            self.assertEqual(
                post("SCOX:10945:7"),
                ["WARNING:vehicles.tasks:Beluga (1.2.3.4): SCOX:10945 not allowed"],
            )
            self.assertFalse(VehicleJourney.objects.exists())

            for device_id, identity, operator_id in (
                ("NABO:A123ABC:7", "NABO:A123ABC", "NABO"),
                # other operator's vehicle, by reg
                ("NABO:YN51XMU:7", "NABO:YN51XMU", "NABO"),
                ("NABO:YN51XMV:7", "NABO:YN51XMV", "NABO"),
                ("YN51XMW", ":YN51XMW", None),
            ):
                with self.subTest(device_id):
                    logs = post(device_id)
                    vehicle = VehicleCode.objects.get(code=identity).vehicle
                    self.assertNotIn(vehicle, old_vehicles)
                    self.assertEqual(vehicle.operator_id, operator_id)
                    self.assertEqual(
                        vehicle.latest_journey_data["MonitoredVehicleJourney"][
                            "DataSource"
                        ],
                        subscription.id,
                    )
                    self.assertEqual(
                        logs,
                        [
                            f"INFO:vehicles.tasks:Beluga (1.2.3.4): {identity} journey {vehicle.latest_journey_id}"
                        ],
                    )

        for vehicle in old_vehicles:
            self.assertFalse(vehicle.vehiclejourney_set.exists())

    def test_notification_token(self):
        with self.assertLogs("vehicles.views", "INFO") as logs:
            self.client.post(
                "/traccar/475d1d1f-5708-4ee1-8f51-c63d948bc0b9",
                {"id": "NABO:A123ABC", "notificationToken": "abc"},
                headers={"CF-Connecting-IP": "1.2.3.4"},
            )
        self.assertEqual(
            logs.output,
            [
                "INFO:vehicles.views:Transport for Wales (1.2.3.4): NABO:A123ABC notificationToken abc"
            ],
        )

    def test_privacy_zone(self):
        PrivacyZone.objects.create(
            name="Home", geometry="POLYGON((-2 51, -1 51, -1 52, -2 52, -2 51))"
        )
        uuid = "475d1d1f-5708-4ee1-8f51-c63d948bc0b9"

        def overland(*coordinates):
            return self.client.post(
                f"/overland/{uuid}",
                {
                    "locations": [
                        {
                            "geometry": {"type": "Point", "coordinates": lon_lat},
                            "properties": {
                                "timestamp": "2023-12-15T08:24:05Z",
                                "device_id": "NABO:A123ABC",
                            },
                        }
                        for lon_lat in coordinates
                    ]
                },
                content_type="application/json",
            )

        def traccar_form(lon, lat):
            return self.client.post(
                f"/traccar/{uuid}",
                {"id": "NABO:A123ABC", "timestamp": "1", "lat": lat, "lon": lon},
            )

        def traccar_json(lon, lat):
            return self.client.post(
                f"/traccar/{uuid}",
                {
                    "device_id": "NABO:A123ABC",
                    "location": {
                        "timestamp": "2023-12-15T08:24:05Z",
                        "coords": {"latitude": lat, "longitude": lon},
                    },
                },
                content_type="application/json",
            )

        inside = (-1.5, 51.5)
        outside = (-3.5, 51.5)

        for post, args, queued, cached in (
            (overland, [inside], False, False),
            (overland, [outside, inside], False, False),
            # last location is ok, but the body has one that isn't
            (overland, [inside, outside], True, False),
            (overland, [outside], True, True),
            (overland, [], False, True),
            (traccar_form, inside, False, False),
            (traccar_form, outside, True, True),
            (traccar_json, inside, False, False),
            (traccar_json, outside, True, True),
        ):
            with (
                self.subTest(post=post.__name__, args=args),
                mock.patch("vehicles.views.queue_siri_post") as queue_siri_post,
                mock.patch("vehicles.views.cache_last_post") as cache_last_post,
            ):
                self.assertEqual(200, post(*args).status_code)
                self.assertEqual(queue_siri_post.called, queued)
                self.assertEqual(cache_last_post.called, cached)

    def test_privacy_zone_admin(self):
        user = get_user_model().objects.create_superuser(
            username="josh", email="", password=""
        )
        self.client.force_login(user)
        response = self.client.get("/admin/vehicles/privacyzone/add/")
        self.assertContains(response, "geometry")

    def test_queue_device_location(self):
        for device_id, expected in (
            ("YN51XMU", ("", "YN51XMU", "", "", None)),
            ("NADT:MB183", ("NADT", "MB183", "", "", None)),
            ("NADT:MB183:34", ("NADT", "MB183", "34", "", None)),
            (
                "NADT:MB183:34::Bus Station: Stand A",
                ("NADT", "MB183", "34", "", "Bus Station: Stand A"),
            ),
        ):
            with (
                self.subTest(device_id),
                mock.patch("vehicles.views.queue_siri_post") as queue_siri_post,
            ):
                queue_device_location(
                    SiriSubscription(id=5), "2023-12-15T08:24:05Z", device_id, 0, 0
                )
                mvj = queue_siri_post.call_args[0][1]["Siri"]["ServiceDelivery"][
                    "VehicleMonitoringDelivery"
                ]["VehicleActivity"][0]["MonitoredVehicleJourney"]
                self.assertEqual(
                    (
                        mvj["OperatorRef"],
                        mvj["VehicleRef"],
                        mvj["PublishedLineName"],
                        mvj["VehicleJourneyRef"],
                        mvj.get("DestinationName"),
                    ),
                    expected,
                )
