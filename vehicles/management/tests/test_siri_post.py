import json
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import fakeredis
import time_machine
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from vcr import use_cassette

from busstops.models import DataSource

from ...models import SiriSubscription, Vehicle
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
            handle_siri_post.call_local(message["uuid"], message["data"])

    @classmethod
    def setUpTestData(cls):
        source = DataSource.objects.create(name="Transport for Whales")
        SiriSubscription.objects.create(
            name="Transport for Wales",
            source=source,
            uuid="475d1d1f-5708-4ee1-8f51-c63d948bc0b9",
            producer_url="https://bustimes.org/",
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
                "id=NADT:MB183:34:1983&timestamp=1702628655&lat=52.3&lon=-48.3&bearing=123",
            )

            vehicle = Vehicle.objects.get()
            location = json.loads(redis_client.get(f"vehicle{vehicle.id}"))
            self.assertEqual(location["heading"], 123)

        self.assertEqual(str(vehicle), "MB183")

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
                queue_device_location("uuid", "2023-12-15T08:24:05Z", device_id, 0, 0)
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
