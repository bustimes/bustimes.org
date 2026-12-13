import logging
import uuid
from datetime import UTC, datetime, timedelta

import requests
from django.core.management.base import BaseCommand
from requests_toolbelt.adapters.source import SourceAddressAdapter
from xmltodict import unparse

from ...models import SiriSubscription
from ...utils import get_statuses

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument("source_address", type=str)
        parser.add_argument("consumer_address", type=str)
        parser.add_argument("subscription_name", type=str)
        parser.add_argument("terminate", type=str, nargs="?")

    def handle(
        self,
        source_address,
        consumer_address,
        subscription_name,
        terminate=None,
        *args,
        **options,
    ):
        subscription = SiriSubscription.objects.get(name=subscription_name)
        assert subscription.producer_url

        now = datetime.now(UTC)
        if not terminate:
            # heartbeats arrive every 5m10s or so
            if stats := get_statuses(subscription.get_status_key()):
                if (now - stats[-1][0]) < timedelta(minutes=6):
                    return
            else:
                logger.info("no %s history", subscription)

            # source.datetime = when we last subscribed
            source = subscription.source
            if source.datetime and (now - source.datetime) < timedelta(hours=1):
                return

        if subscription.username and subscription.password:
            auth = requests.auth.HTTPBasicAuth(
                subscription.username, subscription.password
            )
        else:
            auth = None

        session = requests.Session()
        if source_address:
            session.mount("https://", SourceAddressAdapter(source_address))

        if terminate:
            data = unparse(
                {
                    "Siri": {
                        "@xmlns": "http://www.siri.org.uk/siri",
                        "@version": "2.0",
                        "@xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
                        "@xsi:schemaLocation": "http://www.siri.org.uk/siri http://www.siri.org.uk/schema/2.0/xsd/siri.xsd",
                        "TerminateSubscriptionRequest": {
                            "RequestTimestamp": now.isoformat(),
                            "RequestorRef": subscription.requestor_ref,
                            "SubscriptionRef": terminate,
                        },
                    }
                }
            )
            logger.info(data)
            res = session.post(
                subscription.producer_url,
                data=data,
                headers={"content-type": "text/xml"},
                auth=auth,
            )
            logger.info("%s %s", res, res.text)
            return

        consumer_address = f"{consumer_address}/siri/{subscription.uuid}"

        initial_termination_time = now + timedelta(days=7) - timedelta(minutes=6)

        data = unparse(
            {
                "Siri": {
                    "@xmlns": "http://www.siri.org.uk/siri",
                    "@version": "2.0",
                    "@xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
                    "@xsi:schemaLocation": "http://www.siri.org.uk/siri http://www.siri.org.uk/schema/2.0/xsd/siri.xsd",
                    "SubscriptionRequest": {
                        "RequestTimestamp": now.isoformat(),
                        "RequestorRef": subscription.requestor_ref,
                        "ConsumerAddress": consumer_address,
                        "VehicleMonitoringSubscriptionRequest": {
                            "SubscriptionIdentifier": uuid.uuid4(),
                            "InitialTerminationTime": initial_termination_time.isoformat(),
                            "VehicleMonitoringRequest": {
                                "RequestTimestamp": now.isoformat(),
                            },
                            "IncrementalUpdates": True,
                            "UpdateInterval": "PT30S",
                        },
                        "SubscriptionContext": {
                            "HeartbeatInterval": "PT5M",
                        },
                    },
                }
            }
        )

        source.datetime = now
        source.save(update_fields=["datetime"])

        logger.info(data)
        res = session.post(
            subscription.producer_url,
            data=data,
            headers={"content-type": "text/xml"},
            auth=auth,
        )
        logger.info("%s %s", res, res.text)
