"""Data sources for the dashboard.

The dashboard is assembled from two independent halves:

* a :class:`WeatherSource` — current conditions, recent measurements and the hourly forecast, and
* a :class:`CalendarSource` — the upcoming events.

A :class:`DataSource` is the top-level seam the service layer consumes; it produces a whole :class:`~dashboard.models.DashboardData`.
:class:`CompositeSource` glues a weather half and a calendar half into one, so each can be a live provider or the :class:`~dashboard.data.placeholder.PlaceholderSource` fixture independently.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from ..config import Settings
from ..health import HealthRegistry
from ..models import (
    CalendarEvent,
    DailyForecastPoint,
    DashboardData,
    ForecastPoint,
    WeatherNow,
    WeatherRecent,
)
from .placeholder import PlaceholderSource


class WeatherSource(Protocol):
    """Produces the weather half of the dashboard for a given moment."""

    def weather(
        self, now: datetime
    ) -> tuple[WeatherNow, WeatherRecent, list[ForecastPoint]]:
        """Return current conditions, recent measurements and the forecast."""
        ...


class CalendarSource(Protocol):
    """Produces the upcoming events for a given moment."""

    def events(self, now: datetime) -> list[CalendarEvent]:
        """Return the events to show, as of ``now``."""
        ...


class DailyForecastSource(Protocol):
    """Produces the multi-day outlook strip for a given moment."""

    def daily(self, now: datetime) -> list[DailyForecastPoint]:
        """Return the daily outlook to show, as of ``now``."""
        ...


class DataSource(Protocol):
    """Produces the current dashboard state for a given moment."""

    def fetch(self, now: datetime) -> DashboardData:
        """Return the dashboard data as of ``now``."""
        ...


class CompositeSource:
    """A :class:`DataSource` assembled from a weather, calendar and daily source."""

    def __init__(
        self,
        weather: WeatherSource,
        calendar: CalendarSource,
        daily: DailyForecastSource,
    ) -> None:
        self._weather = weather
        self._calendar = calendar
        self._daily = daily

    def fetch(self, now: datetime) -> DashboardData:
        weather, recent, forecast = self._weather.weather(now)
        return DashboardData(
            now=now,
            weather=weather,
            recent=recent,
            events=self._calendar.events(now),
            forecast=forecast,
            daily=self._daily.daily(now),
        )


class MergedCalendarSource:
    """A :class:`CalendarSource` that concatenates several calendar sources."""

    def __init__(self, sources: list[CalendarSource]) -> None:
        self._sources = sources

    def events(self, now: datetime) -> list[CalendarEvent]:
        events: list[CalendarEvent] = []
        for source in self._sources:
            events.extend(source.events(now))
        return events


def default_source(
    settings: Settings, health: HealthRegistry | None = None
) -> DataSource:
    """The data source used when the app is created without an explicit one.

    Each live provider reports its fetch outcomes to a tracker in ``health``; the placeholder and the locally computed sun times need none.

    Live providers are wired in only when configured; the weather half (unless VictoriaMetrics is set up) and any unconfigured calendar fall back to the :class:`PlaceholderSource` fixture.
    """
    health = health or HealthRegistry()
    placeholder = PlaceholderSource()

    weather: WeatherSource = placeholder
    if settings.victoriametrics is not None:
        from .victoriametrics import VictoriaMetricsWeatherSource

        weather = VictoriaMetricsWeatherSource(
            settings.victoriametrics,
            fallback=placeholder,
            cache_ttl_s=settings.victoriametrics.cache_ttl_s,
            health=health.tracker("victoriametrics"),
        )

    if settings.forecast is not None:
        from .chmi import ChmiWeatherSource

        weather = ChmiWeatherSource(
            settings.forecast,
            inner=weather,
            health=health.tracker("chmi_meteogram"),
        )

    if settings.location is not None:
        from .suntimes import SunTimesWeatherSource

        weather = SunTimesWeatherSource(settings.location, inner=weather)

    daily: DailyForecastSource = placeholder
    if settings.forecast is not None and settings.forecast.daily_days > 0:
        from .chmi_daily import ChmiDailyForecastSource

        daily = ChmiDailyForecastSource(
            days=settings.forecast.daily_days,
            cache_ttl_s=settings.forecast.cache_ttl_s,
            health=health.tracker("chmi_daily"),
        )

    calendars: list[CalendarSource] = []
    if settings.calendars:
        from .ical import IcalCalendarSource

        calendars.append(
            IcalCalendarSource(
                settings.calendars,
                window_days=settings.calendar_window_days,
                cache_ttl_s=settings.calendar_cache_ttl_s,
                health=[
                    health.tracker(f"ical[{i}]")
                    for i in range(len(settings.calendars))
                ],
            )
        )
    if settings.caldavs:
        from .caldav import CaldavCalendarSource

        for i, caldav in enumerate(settings.caldavs):
            calendars.append(
                CaldavCalendarSource(
                    caldav,
                    window_days=settings.calendar_window_days,
                    cache_ttl_s=settings.calendar_cache_ttl_s,
                    health=health.tracker(f"caldav[{i}]"),
                )
            )

    if not calendars:
        # No live calendars: only build a composite if a live half exists.
        if weather is placeholder and daily is placeholder:
            return placeholder
        return CompositeSource(weather=weather, calendar=placeholder, daily=daily)

    calendar = calendars[0] if len(calendars) == 1 else MergedCalendarSource(calendars)
    return CompositeSource(weather=weather, calendar=calendar, daily=daily)


__all__ = [
    "CalendarSource",
    "CompositeSource",
    "DailyForecastSource",
    "DataSource",
    "MergedCalendarSource",
    "PlaceholderSource",
    "WeatherSource",
    "default_source",
]
