from datetime import timedelta
from itertools import groupby
from urllib.parse import parse_qs

from django.contrib.gis.db import models
from django.core.exceptions import ValidationError
from django.core.files.storage import storages
from django.db.models import F, OuterRef, Q, Subquery
from django.db.models.functions import Upper
from django.urls import reverse
from django.utils.timezone import localdate
from sql_util.utils import Exists
from timezone_field import TimeZoneField

from .fields import SecondsField
from .formatting import format_timedelta, time_datetime

# https://data.bus-data.dft.gov.uk/guidance/requirements/?section=apireference
BODS_API_PARAMETERS = (
    "adminArea",
    "datasetID",
    "endDateEnd",
    "endDateStart",
    "modifiedDate",
    "noc",
    "search",
    "startDateEnd",
    "startDateStart",
)


def is_noc(search_term: str) -> bool:
    return len(search_term) <= 4 and search_term.isupper()


class TimetableDataSource(models.Model):
    name = models.CharField(max_length=255)
    search = models.CharField(
        max_length=255,
        blank=True,
        help_text="for BODS sources, usually just one of the operator's NOCs. "
        "But remember that 'ANEA' for example will return *all* Arriva datasets, not just the ANEA one. "
        "Valid search parameters are: " + (", ".join(BODS_API_PARAMETERS)),
    )
    url = models.URLField(
        blank=True,
        verbose_name="URL",
        help_text="for non-BODS sources, i.e. Stagecoach, Passenger, or Ticketer",
    )
    modified_at = models.DateTimeField(null=True, blank=True, auto_now=True)
    operators = models.ManyToManyField(
        "busstops.Operator", blank=True, through="TimetableDataSourceOperator"
    )
    settings = models.JSONField(null=True, blank=True)
    complete = models.BooleanField(
        default=True,
        help_text="if not, may fill in missing services using Traveline data",
    )
    active = models.BooleanField(default=True)
    region = models.ForeignKey(
        "busstops.Region", models.DB_SET_NULL, null=True, blank=True
    )
    notes = models.CharField(null=True, blank=True)

    def __str__(self):
        return self.name

    def clean(self):
        if not self.search or is_noc(self.search):
            return
        query = parse_qs(self.search)
        if not query:
            raise ValidationError(
                {"search": f"'{self.search}' is not a NOC or a query string"}
            )
        if wrong := [key for key in query if key not in BODS_API_PARAMETERS]:
            raise ValidationError(
                {
                    "search": f"{', '.join(wrong)} is not one of {', '.join(BODS_API_PARAMETERS)}"
                }
            )


class TimetableDataSourceOperator(models.Model):
    timetabledatasource = models.ForeignKey(
        TimetableDataSource,
        models.DB_CASCADE,
        related_name="timetabledatasourceoperator+",
    )
    operator = models.ForeignKey(
        "busstops.Operator",
        models.DB_CASCADE,
        related_name="timetabledatasourceoperator+",
    )

    class Meta:
        db_table = "bustimes_timetabledatasource_operators"
        unique_together = ("timetabledatasource", "operator")


class Version(models.Model):
    source = models.ForeignKey(TimetableDataSource, models.DB_CASCADE)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    datetime = models.DateTimeField(null=True, blank=True)
    name = models.CharField(null=True, blank=True)
    url = models.URLField(null=True, blank=True)
    current = models.BooleanField(default=True)

    class Meta:
        indexes = (models.Index(fields=("source", "start_date", "end_date")),)

    def __str__(self):
        return self.name or ""


class RouteQuerySet(models.QuerySet):
    def with_service_modified_at(self):
        """for bustimes.utils.get_active_route_ids and get_active_calendar_ids"""
        return self.annotate(service_modified_at=F("service__modified_at"))

    def active_on(self, when, revisions=True):
        routes = self
        if revisions:
            routes = routes.filter(
                Q(start_date=None) | Q(start_date__lte=when),
                ~Exists(
                    Route.objects.filter(
                        Q(version=None) | Q(version=OuterRef("version")),
                        service__isnull=False,
                        source=OuterRef("source"),
                        service_code=OuterRef("service_code"),
                        revision_number_context=OuterRef("revision_number_context"),
                        start_date__lte=when,
                        revision_number__gt=OuterRef("revision_number"),
                    )
                ),
            ).order_by("id")

        # complicated way of working out which Passenger .zip applies.
        # When multiple versions share the same start_date, prefer the one with the
        # greater name - filenames are like 'lynxbus_<unix-timestamp>.zip' so this
        # picks the most recently published.
        routes = routes.filter(
            Q(version=None)
            | Q(
                ~Exists(
                    Version.objects.filter(
                        source=OuterRef("version__source"),
                        start_date__lte=when,
                        end_date__gte=when,
                    ).filter(
                        Q(start_date__gt=OuterRef("version__start_date"))
                        | Q(
                            start_date=OuterRef("version__start_date"),
                            name__gt=OuterRef("version__name"),
                        )
                    )
                ),
                version__start_date__lte=when,
                version__end_date__gte=when,
            )
        )

        routes = routes.filter(
            Q(start_date=None) | Q(start_date__lte=when),
            Q(end_date=None) | Q(end_date__gte=when),
        )

        # TfL: try to pick the file with the highest Service Change Number, if there are multiple
        # https://techforum.tfl.gov.uk/t/duplicate-files-in-journey-planner-datastore-is-there-a-way-to-choose-the-right-one/2571
        # (actually using service_code order, which assumes that the SCNs have the same number of digits)
        return routes.filter(
            ~Q(code__contains="tfl_")
            | ~Exists(
                Route.objects.filter(
                    Q(end_date__gte=when) | Q(end_date__isnull=True),
                    service=OuterRef("service"),
                    source=OuterRef("source"),
                    service_code__gt=OuterRef("service_code"),
                    start_date__lte=when,
                )
            )
        ).filter(
            ~Exists(
                Route.objects.filter(
                    file_hash=OuterRef("file_hash"),
                    file_hash__isnull=False,
                    code=OuterRef("code"),
                    id__gt=OuterRef("id"),
                )
            )
        )


class Route(models.Model):
    source = models.ForeignKey("busstops.DataSource", models.DB_CASCADE)
    version = models.ForeignKey(Version, models.DB_CASCADE, null=True, blank=True)
    code = models.CharField(max_length=255, blank=True)  # qualified filename
    service_code = models.CharField(max_length=255, blank=True)
    revision_number_context = models.CharField(max_length=48, blank=True)
    line_id = models.CharField(max_length=255, blank=True)
    registration = models.ForeignKey(
        "vosa.Registration", models.DB_SET_NULL, null=True, blank=True
    )
    line_brand = models.CharField(max_length=255, blank=True)
    line_name = models.CharField(max_length=255, blank=True, db_collation="en_numeric")
    revision_number = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(null=True, blank=True)
    modified_at = models.DateTimeField(null=True, blank=True)
    description = models.CharField(max_length=255, blank=True)
    outbound_description = models.CharField(max_length=255, blank=True)
    inbound_description = models.CharField(max_length=255, blank=True)
    origin = models.CharField(max_length=255, blank=True)
    destination = models.CharField(max_length=255, blank=True)
    via = models.CharField(max_length=255, blank=True)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    service = models.ForeignKey(
        "busstops.Service", models.DO_NOTHING, null=True, blank=True
    )
    public_use = models.BooleanField(null=True)
    file_hash = models.CharField(max_length=40, null=True, blank=True, db_index=True)
    timezone = TimeZoneField(null=True, blank=True)

    objects = RouteQuerySet.as_manager()

    class Meta:
        unique_together = ("source", "code")
        indexes = (
            models.Index(fields=("start_date", "end_date")),
            models.Index(
                fields=("source", "service_code"),
                condition=Q(service__isnull=False),
                name="route_source_service_code",
            ),
            models.Index(Upper("line_name"), name="route_line_name"),
        )

    def __str__(self):
        return " – ".join(
            part for part in (self.line_name, self.line_brand, self.description) if part
        )

    def get_absolute_url(self):
        return reverse("route_xml", args=(self.source_id, self.code.split("#")[0]))


class RouteLink(models.Model):
    service = models.ForeignKey("busstops.Service", models.CASCADE)
    from_stop = models.ForeignKey(
        "busstops.StopPoint", models.CASCADE, related_name="link_from"
    )
    to_stop = models.ForeignKey(
        "busstops.StopPoint", models.CASCADE, related_name="link_to"
    )
    distance_metres = models.PositiveSmallIntegerField(null=True, blank=True)
    geometry = models.LineStringField()
    override = models.BooleanField(default=False)

    class Meta:
        unique_together = ("service", "from_stop", "to_stop")

    def __repr__(self):
        return f"<RouteLink: {self.pk} {self.service_id} {self.from_stop_id} {self.to_stop_id}>"

    def get_absolute_url(self):
        return reverse("routelink_detail", args=(self.id,))


# see the table in import_transxchange
BANK_HOLIDAY_GROUPS = {
    "AllBankHolidays": (
        "AllHolidaysExceptChristmas",
        "Christmas",
        "DisplacementHolidays",
    ),
    "AllHolidaysExceptChristmas": ("Holidays", "HolidayMondays"),
    "Holidays": ("NewYearsDay", "Jan2ndScotland", "GoodFriday", "StAndrewsDay"),
    "HolidayMondays": (
        "EasterMonday",
        "MayDay",
        "SpringBank",
        "LateSummerBankHolidayNotScotland",
        "AugustBankHolidayScotland",
    ),
    "Christmas": ("ChristmasDay", "BoxingDay"),
    "DisplacementHolidays": (
        "ChristmasDayHoliday",
        "BoxingDayHoliday",
        "NewYearsDayHoliday",
        "Jan2ndScotlandHoliday",
        "StAndrewsDayHoliday",
    ),
    "EarlyRunOffDays": ("ChristmasEve", "NewYearsEve"),
}


class BankHoliday(models.Model):
    id = models.SmallAutoField(primary_key=True)
    name = models.CharField(unique=True, max_length=255)

    def __str__(self):
        return self.name


class BankHolidayDate(models.Model):
    bank_holiday = models.ForeignKey(BankHoliday, models.DB_CASCADE)
    date = models.DateField()
    scotland = models.BooleanField(
        null=True, help_text="Yes = Scotland only, No = not Scotland, Unknown = both"
    )

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=["bank_holiday", "date"], name="unique_bank_holiday_date"
            ),
        )


class CalendarBankHoliday(models.Model):
    operation = models.BooleanField()
    bank_holiday = models.ForeignKey(BankHoliday, models.DB_CASCADE)
    calendar = models.ForeignKey("bustimes.Calendar", models.DB_CASCADE)

    class Meta:
        unique_together = ("bank_holiday", "calendar")

    def __str__(self):
        if self.operation:
            return str(self.bank_holiday)
        return f"not {self.bank_holiday}"


def join_words(words, conjunction):
    if len(words) == 1:
        return words[0]
    return f"{', '.join(words[:-1])} {conjunction} {words[-1]}"


day_keys = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)


class CalendarQuerySet(models.QuerySet):
    def active_on(self, when, calendar_ids=None, scotland=None):
        between_dates = Q(start_date__lte=when) & (
            Q(end_date__gte=when) | Q(end_date=None)
        )

        calendars = self.filter(between_dates)
        calendar_calendar_dates = CalendarDate.objects.filter(calendar=OuterRef("id"))
        calendar_dates = calendar_calendar_dates.filter(between_dates)

        if calendar_ids is not None:
            # cunningly make the query faster
            calendars = calendars.filter(id__in=calendar_ids)
            calendar_dates = calendar_dates.filter(calendar__in=calendar_ids)
        exclusions = calendar_dates.filter(operation=False)
        inclusions = calendar_dates.filter(operation=True)
        special_inclusions = Exists(inclusions.filter(special=True))
        only_certain_dates = Exists(
            calendar_calendar_dates.filter(special=False, operation=True)
        )

        if scotland is None:
            calendar_bank_holidays = CalendarBankHoliday.objects.filter(
                bank_holiday__bankholidaydate__date=when,
                calendar=OuterRef("id"),
            )
        else:
            calendar_bank_holidays = CalendarBankHoliday.objects.filter(
                Q(bank_holiday__bankholidaydate__scotland=None)
                | Q(bank_holiday__bankholidaydate__scotland=scotland),
                bank_holiday__bankholidaydate__date=when,
                calendar=OuterRef("id"),
            )
        if calendar_ids is not None:
            calendar_bank_holidays = calendar_bank_holidays.filter(
                calendar__in=calendar_ids
            )

        bank_holiday_inclusions = Exists(calendar_bank_holidays.filter(operation=True))

        return calendars.annotate(
            bank_holiday_exclusions=Exists(
                calendar_bank_holidays.filter(operation=False)
            )
        ).filter(
            Q(
                Q(**{f"{when:%a}".lower(): True}),  # day of week
                ~only_certain_dates | Exists(inclusions),  # special dates of operation
                bank_holiday_exclusions=False,
            )
            | special_inclusions
            | bank_holiday_inclusions & Q(bank_holiday_exclusions=False),
            ~Exists(exclusions),
        )

    def for_routes(self, routes):
        return self.filter(
            id__in=Trip.objects.filter(route__in=routes).values("calendar_id")
        )


class Calendar(models.Model):
    mon = models.BooleanField(default=False)
    tue = models.BooleanField(default=False)
    wed = models.BooleanField(default=False)
    thu = models.BooleanField(default=False)
    fri = models.BooleanField(default=False)
    sat = models.BooleanField(default=False)
    sun = models.BooleanField(default=False)
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)
    summary = models.CharField(max_length=255, blank=True)
    bank_holidays = models.ManyToManyField(BankHoliday, through=CalendarBankHoliday)
    source = models.ForeignKey(
        "busstops.DataSource", models.DB_CASCADE, null=True, blank=True
    )

    objects = CalendarQuerySet.as_manager()

    def contains(self, date):
        if (not self.start_date or self.start_date <= date) and (
            not self.end_date or self.end_date >= date
        ):
            return True

    class Meta:
        indexes = (models.Index(fields=["start_date", "end_date"]),)

    def is_sufficiently_simple(self, today, future) -> bool:
        return bool(
            all(
                date.start_date > future or date.end_date and date.end_date < today
                for date in self.calendardate_set.all()
            )
            and str(self)
        )

    def allows(self, date) -> bool:
        if not self.contains(date):
            return False

        if (
            getattr(self, f"{date:%a}".lower())
            and date not in self.bank_holiday_exclusions
        ):
            calendar_dates = self.calendardate_set.all()
            if any(not cd.operation and cd.contains(date) for cd in calendar_dates):
                return False
            if any(cd.operation and not cd.special for cd in calendar_dates):
                # serviced organisation (school term etc) dates of operation
                return any(cd.operation and cd.contains(date) for cd in calendar_dates)
            return True

        for calendar_date in self.calendardate_set.all():
            if (
                calendar_date.operation
                and calendar_date.special
                and calendar_date.contains(date)
            ):
                return True

        if date in self.bank_holiday_exclusions:
            return False
        if date in self.bank_holiday_inclusions:
            return True

    def get_days(self) -> list:
        day_values = (
            self.mon,
            self.tue,
            self.wed,
            self.thu,
            self.fri,
            self.sat,
            self.sun,
        )
        return [day_keys[i] for i, value in enumerate(day_values) if value]

    def get_order(self) -> list:
        return [day_keys.index(day) for day in self.get_days()]

    def describe_for_timetable(self, today=None) -> str:
        start_date = self.start_date
        end_date = self.end_date

        for _ in range(6):
            if not self.allows(start_date):
                start_date += timedelta(days=1)

        if end_date:
            for calendar_date in self.calendardate_set.all():
                if (
                    not calendar_date.operation
                    and (
                        not calendar_date.end_date or calendar_date.end_date >= end_date
                    )
                    and calendar_date.start_date <= end_date
                ):
                    # "until 30 may 2020, but not from 20 may to 30 may" - simplify to "until 19 may"
                    end_date = calendar_date.start_date - timedelta(days=1)

            for _ in range(6):
                if not self.allows(end_date):
                    end_date -= timedelta(days=1)

            if start_date == end_date:
                return f"{start_date:%A %-d %B %Y} only"

        description = str(self)

        if inclusions := [
            f"{date:%A %-d %B}"
            for date in self.bank_holiday_inclusions
            if self.contains(date) and not getattr(self, f"{date:%a}".lower())
        ]:
            # would not normally operate on day of the week
            description = f"{description} (and {join_words(inclusions, 'and')})"

        if exclusions := [
            date
            for date in self.bank_holiday_exclusions
            if self.contains(date) and getattr(self, f"{date:%a}".lower())
        ]:
            # would normally operate on day of the week
            exclusions = [
                f"{join_words([f'{date:%-d}' for date in dates], 'or')} {month}"
                for month, dates in groupby(exclusions, key=lambda date: f"{date:%B}")
            ]
            description = f"{description} (not {join_words(exclusions, 'or')})"

        if not today:
            today = localdate()

        for cd in self.calendardate_set.all():
            if (
                cd.start_date == cd.end_date
                and cd.start_date >= today
                and cd.start_date - today < timedelta(days=21)
            ):
                if cd.operation and not getattr(self, f"{cd.start_date:%a}".lower()):
                    description = f"{description} (and {cd.start_date:%A %-d %B})"
                elif not cd.operation and getattr(self, f"{cd.start_date:%a}".lower()):
                    description = f"{description} (not {cd.start_date:%A %-d %B})"

        if self.start_date > today:
            description = f"{description} from {start_date:%A %-d %B %Y}"
        if end_date and (
            end_date - today < timedelta(days=21)
            or end_date - start_date < timedelta(days=200)
        ):
            description = f"{description} until {end_date:%A %-d %B %Y}"

        return description

    def __str__(self):
        days = self.get_days()
        if not days:
            return self.summary
        if len(days) == 1:
            days = f"{days[0]}s"
        elif (
            len(days) > 2
            and day_keys.index(days[-1]) - day_keys.index(days[0]) == len(days) - 1
        ):
            days = f"{days[0]} to {days[-1]}"
        else:
            days = f"{'s, '.join(days[:-1])}s and {days[-1]}s"

        if self.summary:
            return f"{days}, {self.summary}"

        return days


class CalendarDate(models.Model):
    calendar = models.ForeignKey(Calendar, models.DB_CASCADE)
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)
    operation = models.BooleanField()
    special = models.BooleanField(default=False)
    summary = models.CharField(max_length=255, blank=True)

    contains = Calendar.contains

    class Meta:
        ordering = ("start_date",)
        indexes = (
            models.Index(fields=["calendar", "operation", "special"]),
            models.Index(fields=["calendar", "start_date", "end_date", "operation"]),
        )

    def __str__(self):
        string = str(self.start_date)
        if self.end_date != self.start_date:
            string = f"{string}–{self.end_date}"
        if not self.operation:
            string = f"not {string}"
        if self.special:
            string = f"also {string}"
        if self.summary:
            string = f"{string} ({self.summary})"
        return string


class Note(models.Model):
    code = models.CharField(max_length=16)
    text = models.CharField(max_length=255)

    def get_absolute_url(self):
        return self.trip_set.first().get_absolute_url()


SPLIT_TRIP_MAX_GAP = timedelta(minutes=15)


def is_split_trip_continuation(a, b, a_stops, b_stops, loose=False) -> bool:
    """is trip b the next part of a journey that's been split across two trips?
    a_stops and b_stops are (first stop, last stop) pairs.
    loose: also if the route, line name or journey number changes
    """
    a_first, a_last = a_stops
    b_first, b_last = b_stops
    return (
        (
            loose
            or a.route_id != b.route_id
            and a.route.line_name == b.route.line_name
            and (
                a.route.service_code != b.route.service_code
                or bool(a.ticket_machine_code)
                and a.ticket_machine_code == b.ticket_machine_code
            )
        )
        and a.route.source_id == b.route.source_id
        and a.operator_id == b.operator_id
        and a.inbound == b.inbound
        and a_first != a_last
        and b_first == a_last
        and b_last not in (a_first, a_last)
        and timedelta() <= b.start - a.end <= SPLIT_TRIP_MAX_GAP
    )


def chain_split_trips(trips, get_stops, loose=False) -> list[list]:
    """group trips (sorted by start time) into chains of parts of the same journey -
    each trip joins the first (earliest starting) chain it continues
    """
    chains = []
    joined = set()
    for i, trip in enumerate(trips):
        if id(trip) in joined:
            continue
        chain = [trip]
        for j in range(i + 1, len(trips)):
            other = trips[j]
            if other.start - chain[-1].end > SPLIT_TRIP_MAX_GAP:
                break
            if id(other) not in joined and is_split_trip_continuation(
                chain[-1], other, get_stops(chain[-1]), get_stops(other), loose
            ):
                chain.append(other)
                joined.add(id(other))
        chains.append(chain)
    return chains


def get_end_stops(trip):
    return trip.first_stop, trip.last_stop


def get_trip_chaining(trips) -> str:
    """returns "split" if some trips (from TripQuerySet.for_chaining) are parts of
    the same journey but have different calendars, so can't be merged on import,
    or "merge" if they all have the same calendars, so will be merged
    """
    if len({trip.route_id for trip in trips}) > 1:
        chains = [
            chain for chain in chain_split_trips(trips, get_end_stops) if len(chain) > 1
        ]
        if any(len({trip.calendar_id for trip in chain}) > 1 for chain in chains):
            return "split"
        if chains:
            return "merge"
    return ""


class TripQuerySet(models.QuerySet):
    def active_on(self, date):
        return self.filter(calendar__in=Calendar.objects.active_on(date))

    def for_chaining(self):
        # (Timetable only considers stops where passengers can get on or off)
        stops = StopTime.objects.filter(
            Q(pick_up=True) | Q(set_down=True), trip=OuterRef("id")
        ).values("stop")
        return (
            self.select_related("route")
            .annotate(
                first_stop=Subquery(stops.order_by("id")[:1]),
                last_stop=Subquery(stops.order_by("-id")[:1]),
            )
            .order_by("start")
        )


class Trip(models.Model):
    route = models.ForeignKey(Route, models.DB_CASCADE, null=True, blank=True)
    inbound = models.BooleanField(default=False)
    journey_pattern = models.CharField(max_length=100, null=True, blank=True)
    vehicle_journey_code = models.CharField(max_length=100, null=True, blank=True)
    ticket_machine_code = models.CharField(max_length=100, null=True, blank=True)
    block = models.CharField(max_length=100, null=True, blank=True)
    destination = models.ForeignKey(
        "busstops.StopPoint", models.DO_NOTHING, null=True, blank=True
    )
    headsign = models.CharField(null=True, blank=True)
    calendar = models.ForeignKey(Calendar, models.DB_CASCADE, null=True, blank=True)
    sequence = models.PositiveSmallIntegerField(null=True, blank=True)
    notes = models.ManyToManyField(Note, blank=True, through="TripNote")
    start = SecondsField()
    end = SecondsField()
    garage = models.ForeignKey("Garage", models.DB_SET_NULL, null=True, blank=True)
    vehicle_type = models.ForeignKey(
        "VehicleType", models.DB_SET_NULL, null=True, blank=True
    )
    operator = models.ForeignKey(
        "busstops.Operator", models.DB_SET_NULL, null=True, blank=True
    )
    next_trip = models.OneToOneField("Trip", models.DB_SET_NULL, null=True, blank=True)

    objects = TripQuerySet.as_manager()

    def __str__(self):
        return format_timedelta(self.start, plus_one=True) or ""

    def start_datetime(self, date, tzinfo=None):
        return time_datetime(self.start, date, tzinfo)

    def end_datetime(self, date, tzinfo=None):
        return time_datetime(self.end, date, tzinfo)

    class Meta:
        indexes = (
            models.Index(fields=["route", "start", "end"]),
            models.Index(
                fields=["vehicle_journey_code"],
                condition=Q(vehicle_journey_code__isnull=False),
                name="bustimes_trip_vj_code",
            ),
            models.Index(
                fields=["ticket_machine_code"],
                condition=Q(ticket_machine_code__isnull=False),
                name="bustimes_trip_tm_code",
            ),
            models.Index(
                fields=["block"],
                condition=Q(block__isnull=False),
                name="bustimes_trip_block",
            ),
        )

    def copy(self, start):
        difference = start - self.start
        new_trip = Trip.objects.get(id=self.id)
        times = list(new_trip.stoptime_set.all())
        new_trip.id = None
        new_trip.start += difference
        new_trip.end += difference
        new_trip.save(force_insert=True)
        for stop_time in times:
            stop_time.id = None
            if stop_time.arrival is not None:
                stop_time.arrival += difference
            if stop_time.departure is not None:
                stop_time.departure += difference
            stop_time.trip = new_trip
            stop_time.save(force_insert=True)

    def __repr__(self):
        return str(self.start)

    def get_absolute_url(self):
        return reverse("trip_detail", args=(self.id,))

    def get_block_url(self):
        if self.garage_id:
            args = (self.operator.slug, self.garage.code, self.block)
        else:
            args = (self.operator.slug, self.block)
        return reverse("block_detail", args=args)

    def get_trips_in_block(self, date):
        if not self.route_id:
            return Trip.objects.none()

        trips = Trip.objects.filter(
            block=self.block,
            route__source=self.route.source_id,
            route__version=self.route.version_id,
            garage=self.garage_id,
            operator=self.operator_id,
        )
        if self.route.service_id:
            trips = trips.filter(route__service__isnull=False)

        routes = Route.objects.filter(trip__in=trips).select_related("source")

        calendars = Calendar.objects.active_on(
            date, [trip.calendar_id for trip in trips]
        )
        routes = routes.active_on(date)
        return trips.filter(calendar__in=calendars, route__in=routes).order_by("start")

    def get_parts(self, date=None) -> list:
        """Get other parts of this trip (if the service has been split into parts)

        uses the same rules as Timetable (see chain_split_trips),
        if the service's trip_chaining is set
        """

        if not (
            self.route
            and self.route.service_id
            and (trip_chaining := self.route.service.trip_chaining) in ("split", "any")
        ):
            return [self]
        loose = trip_chaining == "any"

        # don't match a superseded version of the timetable
        route_filter = Q(
            route__service=self.route.service_id, route__source=self.route.source_id
        )
        if not loose:
            route_filter &= Q(route__line_name=self.route.line_name)
        if self.route.version_id:
            route_filter &= Q(route__version=self.route.version_id)
        # no date: the versions current today (or when this trip's version starts)
        route_ids = list(
            Route.objects.filter(service=self.route.service_id)
            .active_on(date or max(localdate(), self.route.start_date or localdate()))
            .values_list("id", flat=True)
        )
        if self.route_id not in route_ids:
            return [self]
        route_filter &= Q(route__in=route_ids)

        calendar_filter = Q(calendar=self.calendar_id)
        # annoyingly, sometimes different parts have different calendar ids
        # (cos school day variations etc)
        if date:
            calendar_filter |= Q(
                calendar__in=list(
                    Calendar.objects.active_on(date)
                    .for_routes(route_ids)
                    .values_list("id", flat=True)
                )
            )
        elif self.calendar:
            overlap = Q(calendar__end_date__gte=self.calendar.start_date) | Q(
                calendar__end_date=None
            )
            if self.calendar.end_date:
                overlap &= Q(calendar__start_date__lte=self.calendar.end_date)
            days = Q()
            for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
                if getattr(self.calendar, day):
                    days |= Q(**{f"calendar__{day}": True})
            calendar_filter |= overlap & days

        trips = Trip.objects.filter(
            Q(id=self.id)
            | Q(
                calendar_filter,
                route_filter,
                inbound=self.inbound,
                operator_id=self.operator_id,
            )
        ).for_chaining()
        for chain in chain_split_trips(list(trips), get_end_stops, loose):
            if any(trip.id == self.id for trip in chain):
                return chain
        return [self]


class TripNote(models.Model):
    trip = models.ForeignKey(Trip, models.DB_CASCADE, related_name="tripnote+")
    note = models.ForeignKey(Note, models.DB_CASCADE, related_name="tripnote+")

    class Meta:
        db_table = "bustimes_trip_notes"
        unique_together = ("trip", "note")


class StopTime(models.Model):
    id = models.BigAutoField(primary_key=True)
    trip = models.ForeignKey(Trip, models.DB_CASCADE, db_index=False)
    stop = models.ForeignKey("busstops.StopPoint", models.DO_NOTHING, db_index=False)
    arrival = SecondsField(null=True, blank=True)
    departure = SecondsField(null=True, blank=True)
    sequence = models.PositiveSmallIntegerField(null=True, blank=True)
    timing_point = models.BooleanField(null=True, blank=True)
    pick_up = models.BooleanField(default=True)
    set_down = models.BooleanField(default=True)
    notes = models.ManyToManyField(Note, blank=True, through="StopTimeNote")

    class Meta:
        ordering = ("id",)
        indexes = (
            models.Index(
                fields=["stop", "departure"],
                include=["trip"],
                name="stoptime_stop_dep_covering",
            ),
            models.Index(
                fields=["trip", "id"],
                name="stoptime_trip_id",
            ),
        )

    def __str__(self):
        return format_timedelta(self.arrival_or_departure()) or ""

    def __repr__(self):
        return f"<StopTime: {self.pk} {self.stop_id} {self}>"

    def arrival_or_departure(self) -> timedelta:
        if self.arrival is not None:
            return self.arrival
        return self.departure

    def departure_or_arrival(self) -> timedelta:
        if self.departure is not None:
            return self.departure
        return self.arrival

    def arrival_time(self):
        return format_timedelta(self.arrival)

    def arrival_datetime(self, date, tzinfo=None):
        if self.arrival is not None:
            return time_datetime(self.arrival, date, tzinfo)

    def departure_time(self):
        return format_timedelta(self.departure)

    def departure_datetime(self, date, tzinfo=None):
        if self.departure is not None:
            return time_datetime(self.departure, date, tzinfo)

    def timing_status(self):
        return "PTP" if self.timing_point else "OTH"

    def is_minor(self):
        return self.timing_point is False


class StopTimeNote(models.Model):
    stoptime = models.ForeignKey(
        StopTime, models.DB_CASCADE, related_name="stoptimenote+"
    )
    note = models.ForeignKey(Note, models.DB_CASCADE, related_name="stoptimenote+")

    class Meta:
        db_table = "bustimes_stoptime_notes"
        unique_together = ("stoptime", "note")


class Garage(models.Model):
    operator = models.ForeignKey(
        "busstops.Operator", models.DB_SET_NULL, null=True, blank=True
    )
    code = models.CharField(max_length=50, blank=True)
    name = models.CharField(max_length=100, blank=True)
    location = models.PointField(null=True, blank=True)
    address = models.CharField(max_length=255, blank=True)

    def __str__(self):
        if self.name != self.code:
            if self.name.isupper():
                return self.name.title()
            return self.name
        return self.code


class PositioningLink(models.Model):
    """An empty run before (StartDeadRun) or after (EndDeadRun) a trip,
    from or to a garage or stop"""

    id = models.BigAutoField(primary_key=True)
    trip = models.ForeignKey(Trip, models.DB_CASCADE, db_index=False)
    end = models.BooleanField()
    departure = SecondsField(null=True, blank=True)
    run_time = SecondsField(null=True, blank=True)
    garage = models.ForeignKey(Garage, models.DB_SET_NULL, null=True, blank=True)
    stop = models.ForeignKey(
        "busstops.StopPoint",
        models.DO_NOTHING,
        null=True,
        blank=True,
        db_index=False,
    )

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("trip", "end"), name="positioninglink_trip_end"
            ),
        )

    def __str__(self):
        return str(self.garage or self.stop or "")

    def time(self):
        """when the empty run starts"""
        return format_timedelta(self.departure, plus_one=True)


class VehicleType(models.Model):
    code = models.CharField(max_length=50, blank=True)
    description = models.CharField(max_length=100, blank=True)

    def __str__(self):
        return self.code


def archive_storage():
    return storages["archive"]


class ImportTask(models.Model):
    source = models.ForeignKey("busstops.DataSource", models.DB_CASCADE)
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)
    services = models.PositiveIntegerField(null=True, blank=True)
    routes = models.PositiveIntegerField(null=True, blank=True)
    trips = models.PositiveIntegerField(null=True, blank=True)
    file_size = models.PositiveBigIntegerField(null=True, blank=True)
    file = models.FileField(storage=archive_storage, max_length=255, blank=True)
    comment = models.CharField(blank=True)

    def get_absolute_url(self):
        return reverse(
            "importtask_detail",
            args=(
                self.source_id,
                self.id,
            ),
        )

    def get_file_url(self):
        return reverse("importtask_file", args=(self.source_id, self.id))

    def duration(self):
        if self.started_at and self.finished_at:
            seconds = (self.finished_at - self.started_at).total_seconds()
            return f"{seconds:.1f} seconds"


class DataQualityObservation(models.Model):
    task = models.ForeignKey(ImportTask, models.DB_CASCADE)
    file_name = models.CharField()
    category = models.CharField()
    comment = models.CharField()


class DodgyRunTime(DataQualityObservation):
    dataqualityobservation_ptr = models.OneToOneField(
        DataQualityObservation, models.DB_CASCADE, parent_link=True, primary_key=True
    )
    from_stop = models.ForeignKey(
        "busstops.StopPoint", models.DO_NOTHING, related_name="dodgy_time_from"
    )
    to_stop = models.ForeignKey(
        "busstops.StopPoint", models.DO_NOTHING, related_name="dodgy_time_to"
    )


class DodgyRouteLink(DataQualityObservation):
    dataqualityobservation_ptr = models.OneToOneField(
        DataQualityObservation, models.DB_CASCADE, parent_link=True, primary_key=True
    )
    from_stop = models.ForeignKey(
        "busstops.StopPoint", models.DO_NOTHING, related_name="dodgy_link_from"
    )
    to_stop = models.ForeignKey(
        "busstops.StopPoint", models.DO_NOTHING, related_name="dodgy_link_to"
    )
    geometry = models.LineStringField()
