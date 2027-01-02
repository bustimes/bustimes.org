import datetime
import re
import subprocess
import uuid
from collections import Counter
from math import ceil
from urllib.parse import quote

from django.conf import settings
from django.contrib.gis.db import models
from django.db.models import CharField, Func, Q, TextField, UniqueConstraint, Value
from django.db.models.functions import Upper
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape, format_html
from simple_history.models import HistoricalRecords

from busstops.fields import AutoSlugField
from busstops.models import DataSource, Operator, Service
from bustimes.models import Trip
from bustimes.utils import get_trip

from .fields import ColourField, ColoursField, CSSField


def format_reg(reg):
    if "-" not in reg:
        if reg[:1].isalpha() and reg[1:2].isdigit() and reg[2:].isalpha():
            return reg[:2] + " " + reg[2:]  # A1 ABC, Polish Z0 SPAD
        if reg[-3:].isalpha():
            return reg[:-3] + " " + reg[-3:]
        if reg[:3].isalpha():
            return reg[:3] + " " + reg[3:]
        if reg[-2:].isalpha():
            if reg[:2].isalpha():
                if len(reg) == 7:  # Poland
                    return reg[:2] + " " + reg[2:]
                # North Macedonia
                return reg[:2] + " " + reg[2:-2] + " " + reg[-2:]

            return reg[:-2] + " " + reg[-2:]

        if reg[:2].isalpha():
            return reg[:2] + " " + reg[2:]

    return reg


def get_css(colours, direction=None, horizontal=False, angle=None):
    if angle is None:
        angle = 90
    if len(colours) == 1:
        return colours[0]
    if direction is None:
        direction = 180
    else:
        direction = int(direction)
    background = "linear-gradient("
    if horizontal:
        background += "to top"
    elif direction < 180:
        background += f"{360 - angle}deg"
    else:
        background += f"{angle}deg"
    percentage = 100 / len(colours)
    for i, colour in enumerate(colours):
        if i != 0 and colour != colours[i - 1]:
            background += f",{colour} {ceil(percentage * i)}%"
        if i != len(colours) - 1 and colour != colours[i + 1]:
            background += f",{colour} {ceil(percentage * (i + 1))}%"
    background += ")"

    return background


def normalise_colour(colour: str | None) -> str:
    """Expands #rgb to #rrggbb and lowercases hex colours, leaves anything else alone"""
    colour = (colour or "").strip()
    if re.fullmatch(r"#[0-9a-fA-F]{3}", colour):
        colour = "#" + "".join(c * 2 for c in colour[1:])
    if re.fullmatch(r"#[0-9a-fA-F]{6}", colour):
        return colour.lower()
    return colour


def hex_colour(colour: str | None) -> str:
    """Like normalise_colour, but returns "" for anything that isn't a hex colour"""
    colour = normalise_colour(colour)
    if re.fullmatch(r"#[0-9a-f]{6}", colour):
        return colour
    return ""


def get_lightness(colour: str) -> float | None:
    """Returns OKLab L, between 0 and 1"""
    colour = normalise_colour(colour)
    if not re.fullmatch(r"#[0-9a-f]{6}", colour):
        return
    rgb = bytes.fromhex(colour[1:])

    def linear(c):
        c /= 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (linear(c) for c in rgb)
    l_ = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    m_ = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    s_ = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b
    return (
        0.2104542553 * l_ ** (1 / 3)
        + 0.7936177850 * m_ ** (1 / 3)
        - 0.0040720468 * s_ ** (1 / 3)
    )


def get_text_colour(colours: str) -> str | None:
    """Returns "#fff" if the colour is dark, otherwise None"""
    if not colours:
        return
    lightnesses = [get_lightness(colour) for colour in colours.split()]
    lightnesses = [lightness for lightness in lightnesses if lightness is not None]
    if lightnesses and (sum(lightnesses) / len(lightnesses)) < 0.67:
        return "#fff"


class VehicleTypeType(models.TextChoices):
    SINGLE_DECKER = "", "single decker"
    DOUBLE_DECKER = "double decker", "double decker"
    MINIBUS = "minibus", "minibus"
    COACH = "coach", "coach"
    DOUBLE_DECK_COACH = "decker coach", "double decker coach"
    ARTICULATED = "articulated", "bendy bus"
    TRAIN = "train", "train"
    TRAM = "tram", "tram"
    AMPHIBIOUS = "amphibious", "amphibious"


class FuelType(models.TextChoices):
    DIESEL = "diesel", "diesel"
    ELECTRIC = "electric", "electric"
    HYBRID = "hybrid", "hybrid"
    HYDROGEN = "hydrogen", "hydrogen"
    GAS = "gas", "gas"  # (compressed natural)


class VehicleType(models.Model):
    name = models.CharField(max_length=255, unique=True)
    style = models.CharField(choices=VehicleTypeType.choices, max_length=13, blank=True)
    fuel = models.CharField(choices=FuelType.choices, max_length=8, blank=True)

    class Meta:
        ordering = ("name",)

    def __str__(self):
        return self.name


class Livery(models.Model):
    name = models.CharField(max_length=255, db_index=True)
    show_name = models.BooleanField(default=True, help_text="If branding is present, show livery name?")
    colour = ColourField(
        max_length=7, help_text="For the most simplified version of the livery"
    )
    colours = ColoursField(
        max_length=512,
        blank=True,
        help_text="""Left and right CSS will be generated from this""",
    )
    angle = models.PositiveSmallIntegerField(null=True, blank=True)
    left_css = CSSField(
        max_length=1024,
        blank=True,
        verbose_name="Left CSS",
        help_text="Automatically generated from colours and angle",
    )
    right_css = CSSField(
        max_length=1024,
        blank=True,
        verbose_name="Right CSS",
        help_text="Should be a mirror image of the left CSS",
    )
    white_text = models.BooleanField(default=False)
    text_colour = ColourField(max_length=7, blank=True)
    stroke_colour = ColourField(
        max_length=7, blank=True, help_text="Use sparingly, often looks shit"
    )
    horizontal = models.BooleanField(
        default=False, help_text="Equivalent to setting the angle to 90"
    )
    updated_at = models.DateTimeField(null=True, blank=True, auto_now=True)
    published = models.BooleanField(
        default=False,
        help_text="Tick to include in the CSS and be able to apply this livery to vehicles",
    )

    history = HistoricalRecords()

    class Meta:
        ordering = ("name",)
        verbose_name_plural = "liveries"

    def __str__(self):
        return self.name

    @staticmethod
    def minify(css):
        prefix = ".livery{background:"
        suffix = "}"
        css = prefix + css + suffix
        completed_process = subprocess.run(
            ["lightningcss", "--minify"],
            input=css.encode(),
            capture_output=True,
            check=False,
        )
        css = completed_process.stdout.decode().strip()
        assert css.startswith(prefix)
        assert css.endswith(suffix)
        return css[19:-1]

    def set_css(self):
        if self.colours:
            self.left_css = get_css(
                self.colours.split(), None, self.horizontal, self.angle
            )
            self.right_css = get_css(
                self.colours.split(), 90, self.horizontal, self.angle
            )

    def preview(self, name=False):
        if self.left_css:
            background = escape(self.left_css)
        elif self.colours:
            background = get_css(self.colours.split())
        elif name:
            background = ""
        else:
            return

        div = f'<div style="height:1.5em;width:2.25em;background:{background}"'
        if name:
            return format_html(div + "></div> {}", self.name)
        return format_html(div + ' title="{}"></div>', self.name)

    def save(self, *args, update_fields=None, **kwargs):
        if update_fields is None:
            if self.colours:
                self.set_css()
                if self.colours and not self.id:
                    self.white_text = (
                        get_text_colour(self.stroke_colour or self.colours) == "#fff"
                    )
            if self.right_css:
                self.right_css = self.minify(self.right_css)
                self.left_css = self.minify(self.left_css)
        super().save(*args, update_fields=update_fields, **kwargs)

    def get_styles(self, livery_ids=None):
        if not self.left_css:
            return []
        if not livery_ids:
            livery_ids = (self.id,)
        selector = ",".join(f".livery-{livery_id}" for livery_id in livery_ids)
        css = f"  background: {self.left_css}"
        if self.text_colour:
            css = f"{css};\n  color: {self.text_colour}"
        elif self.white_text:
            css = f"{css};\n  color: #fff"
        if self.stroke_colour:
            css = f"{css};\n  stroke: {self.stroke_colour}"
        if self.right_css != self.left_css:
            css += f";\n  &.right{{\n    background:{self.right_css}\n  }}"
        return [f"{selector}{{\n{css}\n}}\n"]


class VehicleFeature(models.Model):
    name = models.CharField(max_length=255, unique=True)

    def __str__(self):
        return self.name

    class Meta:
        ordering = ("name",)


def vehicle_slug(vehicle):
    return f"{vehicle.operator_id} {vehicle.code.replace('_', ' ')}"


class Vehicle(models.Model):
    slug = AutoSlugField(populate_from=vehicle_slug, editable=True, unique=True)
    code = models.CharField(max_length=255)
    fleet_number = models.PositiveIntegerField(null=True, blank=True)
    fleet_code = models.CharField(max_length=24, blank=True, db_collation="en_numeric")
    reg = models.CharField(max_length=24, blank=True)
    source = models.ForeignKey(DataSource, models.DB_SET_NULL, null=True, blank=True)
    operator = models.ForeignKey(Operator, models.DB_SET_NULL, null=True, blank=True)
    vehicle_type = models.ForeignKey(
        VehicleType, models.DB_SET_NULL, null=True, blank=True
    )
    colours = ColoursField(max_length=255, blank=True)
    livery = models.ForeignKey(Livery, models.DB_SET_NULL, null=True, blank=True)
    name = models.CharField(max_length=255, blank=True)
    branding = models.CharField(max_length=255, blank=True)
    notes = models.CharField(max_length=255, blank=True)
    latest_journey = models.OneToOneField(
        "VehicleJourney",
        models.DB_SET_NULL,
        null=True,
        blank=True,
        related_name="latest_vehicle",
    )
    latest_journey_data = models.JSONField(null=True, blank=True)
    features = models.ManyToManyField(
        VehicleFeature, blank=True, through="VehicleHasFeature"
    )
    withdrawn = models.BooleanField(default=False)
    data = models.JSONField(null=True, blank=True)
    garage = models.ForeignKey(
        "bustimes.Garage", models.DB_SET_NULL, null=True, blank=True
    )
    locked = models.BooleanField(default=False)

    def is_spare_ticket_machine(self) -> bool:
        return self.notes == "Spare ticket machine"

    def is_editable(self) -> bool:
        if self.locked:
            return False
        # withrawn and hasn't tracked recently - "let sleeping dogs lie"
        return not (
            self.withdrawn
            and (
                not self.latest_journey
                or timezone.now() - self.latest_journey.datetime
                > datetime.timedelta(days=30)
            )
        )

    def save(self, *args, update_fields=None, **kwargs):
        if (
            (update_fields is None or "fleet_number" in update_fields)
            and self.fleet_number
            and (
                not self.fleet_code
                or (
                    self.fleet_code.isdigit()
                    and self.fleet_number != int(self.fleet_code)
                )
            )
        ):
            self.fleet_code = str(self.fleet_number)
            if update_fields is not None and "fleet_code" not in update_fields:
                update_fields.append("fleet_code")

        if (
            (update_fields is None or "fleet_code" in update_fields)
            and self.fleet_code
            and not self.fleet_number
            and self.fleet_code.isdigit()
        ):
            self.fleet_number = int(self.fleet_code)
            if update_fields is not None and "fleet_number" not in update_fields:
                update_fields.append("fleet_number")

        if update_fields is None and not self.reg:
            reg = re.match(r"^[A-Z]\w_?\d\d?[ _-]?[A-Z]{3}$", self.code)
            if reg:
                self.reg = re.sub("[-_ ]", "", self.code)
        elif update_fields is None or "reg" in update_fields:
            self.reg = self.reg.upper().replace(" ", "")

        super().save(*args, update_fields=update_fields, **kwargs)

    class Meta:
        indexes = (
            models.Index(Upper("fleet_code"), name="fleet_code"),
            models.Index(Upper("reg"), name="reg"),
            models.Index(fields=["operator", "withdrawn"], name="operator_withdrawn"),
        )
        constraints = (
            models.UniqueConstraint(
                Upper("code"), "operator", name="vehicle_operator_and_code"
            ),
        )

    def __str__(self):
        fleet_code = self.fleet_code or self.fleet_number
        if self.reg:
            if fleet_code:
                return f"{fleet_code} - {self.get_reg()}"
            return self.get_reg()
        if fleet_code:
            return str(fleet_code)
        return self.code.replace("_", " ")

    def get_next(self, order=""):
        if self.operator:
            if self.fleet_number:
                field = "fleet_number"
            elif self.fleet_code:
                field = "fleet_code"
            else:
                field = "code"
            value = getattr(self, field)

            lookup = "lt" if order == "-" else "gt"

            condition = Q(**{f"{field}__{lookup}": value})

            if field != "code":
                # cope with possible duplicate fleet numbers
                condition |= Q(**{field: value, f"id__{lookup}": self.id})

            return (
                self.operator.vehicle_set.filter(
                    condition,
                    withdrawn=False,
                )
                .order_by(f"{order}{field}", f"{order}id")
                .first()
            )

    def get_previous(self):
        return self.get_next(order="-")

    def get_reg(self):
        return format_reg(self.reg)

    def data_get(self, key=None):
        if not key:
            if self.data:
                return [(key, self.data_get(key)) for key in self.data]
            return ()
        if self.data:
            value = self.data.get(key)
            if value:
                if key == "Previous reg":
                    return ", ".join(format_reg(reg) for reg in value.split(","))
                return value
        return ""

    def get_text_colour(self):
        if self.livery:
            if self.livery.white_text:
                return "#fff"
        elif self.colours:
            return get_text_colour(self.colours)

    def get_livery(self, direction=None):
        if self.livery:
            if direction is not None and direction < 180:
                return escape(self.livery.right_css)
            return escape(self.livery.left_css)

        colours = self.colours
        if colours and colours != "Other":
            colours = colours.split()
            if len(colours) > 1:
                self.colour = Counter(colours).most_common()[0][0]
            return get_css(colours, direction, self.livery and self.livery.horizontal)

    def get_absolute_url(self):
        return reverse("vehicle_detail", args=(self.slug or self.id,))

    def get_edit_url(self):
        return reverse("vehicle_edit", args=(self.slug or self.id,))

    def get_flickr_url(self):
        if self.reg:
            reg = self.get_reg()
            search = f'{self.reg} or "{reg}"'
            return f"https://www.flickr.com/search/?text={quote(search)}&sort=date-taken-desc"

    def get_flickr_link(self):
        if url := self.get_flickr_url():
            return format_html(
                '<a href="{}" target="_blank" rel="noopener">Flickr</a>', url
            )
        return ""

    get_flickr_link.short_description = "Flickr"

    def get_json(self):
        json = {
            "url": self.get_absolute_url(),
            "name": str(self),
        }

        features = self.feature_names
        if self.vehicle_type:
            vehicle_type = self.vehicle_type.style.capitalize()
            if vehicle_type:
                if features:
                    features = f"{vehicle_type}<br>{features}"
                else:
                    features = vehicle_type
        if features:
            json["features"] = features

        if self.livery_id:
            json["livery"] = self.livery_id
        elif self.colours:
            json["css"] = self.get_livery()
            json["right_css"] = self.get_livery(90)
            json["text_colour"] = self.get_text_colour()
        if colour := getattr(self, "colour", None):
            json["colour"] = colour
        return json

    def is_tfl(self) -> bool:
        try:
            mvj = self.latest_journey_data["MonitoredVehicleJourney"]
            return mvj["OperatorRef"] == "TFLO"
        except (AttributeError, TypeError, KeyError, ValueError):
            return False


class VehicleHasFeature(models.Model):
    vehicle = models.ForeignKey(
        Vehicle, models.DB_CASCADE, related_name="vehiclehasfeature+"
    )
    vehiclefeature = models.ForeignKey(
        VehicleFeature, models.DB_CASCADE, related_name="vehiclehasfeature+"
    )

    class Meta:
        db_table = "vehicles_vehicle_features"
        unique_together = ("vehicle", "vehiclefeature")


class VehicleCode(models.Model):
    code = models.CharField(max_length=100)
    scheme = models.CharField(max_length=24)
    vehicle = models.ForeignKey(Vehicle, models.DB_CASCADE)

    def __str__(self):
        return f"{self.scheme} {self.code}"

    class Meta:
        constraints = (
            UniqueConstraint(
                fields=["code", "scheme"],
                name="unique_vehicle_code",
            ),
        )
        indexes = (models.Index(fields=("code", "scheme")),)


class VehicleRevisionFeature(models.Model):
    feature = models.ForeignKey(VehicleFeature, models.DB_CASCADE)
    revision = models.ForeignKey("VehicleRevision", models.DB_CASCADE)
    add = models.BooleanField(default=True)

    def __str__(self):
        if self.add:
            fmt = "<ins>{}</ins>"
        else:
            fmt = "<del>{}</del>"
        return format_html(fmt, self.feature)


class VehicleRevision(models.Model):
    vehicle = models.ForeignKey(Vehicle, models.DB_CASCADE)

    from_operator = models.ForeignKey(
        Operator,
        models.DB_SET_NULL,
        null=True,
        blank=True,
        related_name="revision_from",
    )
    to_operator = models.ForeignKey(
        Operator, models.DB_SET_NULL, null=True, blank=True, related_name="revision_to"
    )
    from_type = models.ForeignKey(
        VehicleType,
        models.DB_SET_NULL,
        null=True,
        blank=True,
        related_name="revision_from",
    )
    to_type = models.ForeignKey(
        VehicleType,
        models.DB_SET_NULL,
        null=True,
        blank=True,
        related_name="revision_to",
    )
    from_livery = models.ForeignKey(
        Livery, models.DB_SET_NULL, null=True, blank=True, related_name="revision_from"
    )
    to_livery = models.ForeignKey(
        Livery, models.DB_SET_NULL, null=True, blank=True, related_name="revision_to"
    )

    features = models.ManyToManyField(
        VehicleFeature, blank=True, through=VehicleRevisionFeature
    )

    changes = models.JSONField(null=True, blank=True)
    message = models.TextField(null=True, blank=True)

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.DB_SET_NULL, null=True, blank=True
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        models.DB_SET_NULL,
        null=True,
        blank=True,
        related_name="approved",
    )
    created_at = models.DateTimeField()
    approved_at = models.DateTimeField(null=True, blank=True)

    pending = models.BooleanField(default=False)
    disapproved = models.BooleanField(default=False)
    disapproved_reason = models.TextField(null=True, blank=True)

    class Meta:
        constraints = (
            UniqueConstraint(
                fields=["vehicle", "to_operator"],
                condition=Q(pending=True),
                name="unique_pending_operator",
            ),
            UniqueConstraint(
                fields=["vehicle", "to_type"],
                condition=Q(pending=True),
                name="unique_pending_type",
            ),
            UniqueConstraint(
                fields=["vehicle", "to_livery"],
                condition=Q(pending=True),
                name="unique_pending_livery",
            ),
        )

    def __str__(self):
        return ", ".join(
            f"{key}: {before} → {after}"
            for key, before, after in self.list_changes(html=False)
        )

    def list_changes(self, html=True):
        for field in ("operator", "type", "livery"):
            if getattr(self, f"from_{field}_id") or getattr(self, f"to_{field}_id"):
                if getattr(__class__, f"from_{field}").is_cached(self):
                    before = getattr(self, f"from_{field}")
                    after = getattr(self, f"to_{field}")

                    if field == "livery":
                        if before:
                            before = format_html(
                                '<span class="livery" style="background:{}"></span>{}',
                                before.left_css,
                                before.name,
                            )
                        if after:
                            after = format_html(
                                '<span class="livery" style="background:{}"></span>{}',
                                after.left_css,
                                after.name,
                            )
                else:
                    before = getattr(self, f"from_{field}_id")
                    after = getattr(self, f"to_{field}_id")
                yield (field, before, after)
        if self.changes:
            for key in self.changes:
                before, after = self.changes[key].split("\n+")
                before = before[1:]
                if key == "colours" and html:
                    if before and before != "Other":
                        before = format_html(
                            '<span class="livery" style="background:{}"></span>',
                            get_css(before.split()),
                        )
                    if after and after != "Other":
                        after = format_html(
                            '<span class="livery" style="background:{}"></span>',
                            get_css(after.split()),
                        )
                if key == "withdrawn":
                    if after == "Yes":
                        yield ("removed from list", "", "")
                    else:
                        yield ("added to list", "", "")
                else:
                    yield (key, before, after)

    def revert(self):
        """Revert various values to how they were before the revision"""
        vehicle = self.vehicle
        fields = []

        for key, vehicle_key in (
            ("operator", "operator"),
            ("type", "vehicle_type"),
            ("livery", "livery"),
        ):
            before = getattr(self, f"from_{key}_id")
            after = getattr(self, f"to_{key}_id")
            if (before or after) and getattr(vehicle, f"{vehicle_key}_id") == after:
                setattr(vehicle, f"{vehicle_key}_id", before)
                fields.append(vehicle_key)

        if self.changes:
            for key in self.changes:
                before, after = self.changes[key].split("\n+")
                before = before[1:]
                if key in {"reg", "name"}:
                    if getattr(vehicle, key) == after:
                        setattr(vehicle, key, before)
                        fields.append("reg")
                elif key == "withdrawn":
                    if vehicle.withdrawn and after == "Yes":
                        vehicle.withdrawn = False
                        fields.append("withdrawn")
                elif key == "fleet number":
                    vehicle.fleet_code = before
                    if before.isdigit():
                        vehicle.fleet_number = int(vehicle.fleet_number)
                    else:
                        vehicle.fleet_number = None
                    fields += ["fleet_number", "fleet_code"]
                else:
                    yield f"vehicle {vehicle.id} {key} not reverted"

        if fields:
            self.vehicle.save(update_fields=fields)
            yield f"vehicle {vehicle.id} reverted {fields}"


class VehicleJourney(models.Model):
    datetime = models.DateTimeField()
    date = models.DateField()
    service = models.ForeignKey(
        Service, models.DO_NOTHING, null=True, blank=True, db_index=False
    )
    route_name = models.CharField(max_length=64, blank=True)
    source = models.ForeignKey(DataSource, models.DB_CASCADE)
    vehicle = models.ForeignKey(
        Vehicle, models.DB_CASCADE, null=True, blank=True, db_index=False
    )
    code = models.CharField(max_length=255, blank=True)
    destination = models.CharField(max_length=255, blank=True)
    direction = models.CharField(max_length=13, blank=True)
    trip = models.ForeignKey(
        "bustimes.Trip", models.DB_SET_NULL, null=True, blank=True, db_index=False
    )
    # trip_matched = models.BooleanField(default=True)
    # block = models.ForeignKey("bustimes.Block", models.DB_SET_NULL, null=True, blank=True)
    uuid = models.UUIDField(default=uuid.uuid4, editable=False)

    def get_absolute_url(self):
        return reverse("journey_detail", args=(self.id,))

    def __str__(self):
        date = f"{self.datetime:%-d %b %y %H:%M}" if self.datetime else ""
        when = f"{date} {self.route_name} {self.code} {self.direction}"
        if self.destination:
            when = f"{when} to {self.destination}"
        return when

    class Meta:
        ordering = ("id",)
        indexes = (
            models.Index("service", "date", name="vehiclejourney_service_date"),
            models.Index(
                "vehicle",
                "date",
                name="vehiclejourney_vehicle_date",
                condition=Q(vehicle__isnull=False),
            ),
            models.Index(
                "trip",
                "date",
                name="vehiclejourney_trip_date",
                condition=Q(trip__isnull=False),
            ),
            models.Index(
                "route_name",
                "date",
                name="route_name__date",
                condition=Q(service__isnull=True),
            ),
            models.Index(fields=["service", "-id"], name="vehiclejourney_service_id"),
            models.Index(
                fields=["vehicle", "-id"], name="vehiclejourney_vehicle_id_desc"
            ),
        )

    def get_redis_key(self):
        return self.uuid.bytes

    get_trip = get_trip

    def get_trip_block_url(self):
        url = reverse("trip_block", args=(self.trip_id,))
        return f"{url}?date={self.date}"

    def get_service_link(self):
        if self.service:
            slug = self.service.slug
        else:
            slug = f"{self.vehicle.operator_id}:{self.route_name}"
        return (
            reverse("service_vehicles", args=(slug,)) + "?date=" + self.date.isoformat()
        )


class VehicleLocationHistory(models.Model):
    """journeys' time-aware polylines, moved here from Redis after a couple of days"""

    pk = models.CompositePrimaryKey("vehicle", "date")
    vehicle = models.ForeignKey(Vehicle, models.DB_CASCADE, db_index=False)
    date = models.DateField()
    polylines = models.JSONField()  # {journey id: polyline}

    @classmethod
    def merge(cls, rows):
        """rows: {(vehicle id, date): {journey id: polyline}}"""
        for history in cls.objects.filter(pk__in=list(rows)):
            rows[history.pk] = history.polylines | rows[history.pk]
        cls.objects.bulk_create(
            [
                cls(vehicle_id=vehicle_id, date=date, polylines=polylines)
                for (vehicle_id, date), polylines in rows.items()
            ],
            update_conflicts=True,
            unique_fields=["vehicle", "date"],
            update_fields=["polylines"],
        )

    @classmethod
    def get_polyline(cls, journey):
        return (
            cls.objects.filter(vehicle=journey.vehicle_id, date=journey.date)
            .values_list(
                Func(
                    "polylines",
                    Value(str(journey.id)),
                    function="jsonb_extract_path_text",
                    output_field=TextField(),
                ),
                flat=True,
            )
            .first()
        )

    @classmethod
    def get_journey_ids(cls, date, vehicle_ids):
        keys = (
            cls.objects.filter(date=date, vehicle__in=vehicle_ids)
            .annotate(
                key=Func(
                    "polylines", function="jsonb_object_keys", output_field=CharField()
                )
            )
            .values_list("key", flat=True)
        )
        return {int(key) for key in keys}


class VehicleLocation:
    """This used to be a model,
    is no longer stored in the database
    but this code is still here for historical reasons
    """

    def __init__(
        self,
        latlong,
        heading=None,
        delay=None,
        occupancy=None,
        block=None,
        prev_stop=None,
        next_stop=None,
        in_service=True,
    ):
        self.latlong = latlong
        self.heading = heading
        self.delay = delay
        self.occupancy = occupancy
        self.seated_occupancy = None
        self.seated_capacity = None
        self.wheelchair_occupancy = None
        self.wheelchair_capacity = None
        self.wheelchair = None  # "accessible" or "not accessible"
        self.occupancy_thresholds = None
        self.block = block
        # the stops the data source says the vehicle is between (either can be None)
        self.prev_stop = prev_stop
        self.next_stop = next_stop
        # False if the vehicle has finished its journey (eg heading back to the depot)
        # - so don't work out its progress or delay
        self.in_service = in_service
        self.datetime = None
        # stop times (not a real Trip) for working out progress and delay
        self.progress_journey = None

    def __str__(self):
        if self.datetime:
            return f"{self.datetime:%-d %b %Y %H:%M:%S}"
        return ""

    def get_heading(self):
        """Some sources give a float or a string - always return an int (or None)"""
        if self.heading is None or type(self.heading) is int:
            return self.heading
        if type(self.heading) is str:
            if self.heading.isdigit():
                return int(self.heading)
            if self.heading:
                return round(float(self.heading))
            return None
        return round(self.heading)

    def get_redis_json(self, tz=None):
        journey = self.journey

        json = {
            "id": self.id,  # (same as vehicle id)
            "journey_id": journey.id,
            "coordinates": list(self.latlong.coords),
            "heading": self.get_heading(),
            "datetime": timezone.localtime(self.datetime, timezone=tz).isoformat(),
            "destination": journey.destination,
            "date": journey.date.isoformat(),
        }

        if self.block:
            json["block"] = self.block

        if self.delay is not None:
            json["delay"] = self.delay.total_seconds()

        if self.prev_stop or self.next_stop:
            json["stops"] = [self.prev_stop, self.next_stop]

        if journey.trip_id and self.in_service:
            json["trip_id"] = journey.trip_id
        if journey.service_id:
            json["service_id"] = journey.service_id
        line_name = journey.route_name
        if (
            journey.trip_id
            and VehicleJourney.trip.is_cached(journey)
            and Trip.route.is_cached(journey.trip)
        ):
            line_name = journey.trip.route.line_name or line_name
        if line_name:
            json["service"] = {"line_name": line_name}

        if self.seated_occupancy is not None and self.seated_capacity is not None:
            if self.occupancy == "Full":
                json["seats"] = self.occupancy
            else:
                json["seats"] = f"{self.seated_capacity - self.seated_occupancy} free"
        elif self.occupancy:
            json["seats"] = self.occupancy
        if self.wheelchair_occupancy is not None and self.wheelchair_capacity:
            if self.wheelchair_occupancy < self.wheelchair_capacity:
                json["wheelchair"] = "free"
            else:
                json["wheelchair"] = "occupied"
        elif self.wheelchair:
            json["wheelchair"] = self.wheelchair

        return json


class SiriSubscription(models.Model):
    name = models.CharField(
        max_length=64,
        blank=True,
        unique=True,
    )
    source = models.ForeignKey(DataSource, models.DB_CASCADE)
    uuid = models.UUIDField(default=uuid.uuid4, editable=False)
    sample = models.TextField(null=True, blank=True)
    producer_url = models.URLField(null=True, blank=True, max_length=64)
    username = models.CharField(null=True, blank=True, max_length=64)
    password = models.CharField(null=True, blank=True, max_length=64)
    requestor_ref = models.CharField(null=True, blank=True, max_length=64)
    operators = models.CharField(
        max_length=255,
        blank=True,
        default="NABO",
        help_text="Operator codes this token can post vehicles for, separated by spaces. "
        "Leave blank for no limit (e.g. a real SIRI feed)",
    )

    def __str__(self):
        return self.name

    def get_status_key(self):
        return f"{self.name.replace(' ', '_')}_status"

    def get_absolute_url(self):
        return reverse("siri_get", args=(self.id,))


class PrivacyZone(models.Model):
    """Overland/Traccar locations in here are ignored"""

    name = models.CharField(max_length=64)
    geometry = models.PolygonField(
        help_text="Make it bigger than necessary, and not centred on the place to hide"
    )

    def __str__(self):
        return self.name
