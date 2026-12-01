"""Charge-cost config (localhost writes) and the Charges tab (read anywhere)."""

from __future__ import annotations

import statistics
from calendar import monthrange
from datetime import date, datetime, time, timedelta

from django.contrib import messages
from django.contrib.auth import get_user
from django.http import HttpResponseNotFound
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.formats import date_format
from django.utils.translation import gettext as gettext
from django.views.decorators.http import require_http_methods

from matesla.charge_cost import CHARGE_COST_TZ, _haversine_m, price_sessions_starting_in
from matesla.models.TeslaCarDataSnapshot import TeslaCarDataSnapshot
from matesla.sqlite_guard import heavy_snapshot_read
from matesla.units import get_distance_unit, miles_to_display
from matesla.elia_dayahead import ensure_spots_for_dynamic_period
from matesla.models.ChargeCost import (
    COST_PARTIAL,
    COST_PRICED,
    COST_UNPRICED,
    ChargeCostSettings,
    ChargePlace,
    PlaceTariffPeriod,
    ROLE_HOME,
    ROLE_WORK,
    RULE_ATLANTE,
    TARIFF_DAY_NIGHT,
    TARIFF_DYNAMIC,
    TARIFF_FLAT,
    TARIFF_PER_DAY,
    TeslaChargingHistorySync,
    TeslaChargingInvoice,
    VehiclePlaceRole,
)
from matesla.models.TeslaCarInfo import TeslaCarInfo
from matesla.models.TeslaToken import TeslaVehicle
from matesla.models.VinHash import HashTheVin
from mysite.writable_access import is_writable_request

from personalstats.views import _chrome_or_error, _unknown_hashed_vin_response

# Open-ended tariff with no user-facing period (empty From/To in the form).
OPEN_TARIFF_FROM = date(2010, 1, 1)

def _rule_labels() -> dict[str, str]:
    # gettext at call time so ChargeCosts follows the active language.
    return {
        "home_flat": gettext("Home (flat)"),
        "home_day_night": gettext("Home (day / night)"),
        "home_dynamic": gettext("Home (dynamic)"),
        "work": gettext("Work"),
        "supercharger_invoice": gettext("Tesla Supercharger invoice"),
        "supercharger_rate": gettext("Supercharger average rate"),
        "atlante": gettext("Atlante"),
        "place": gettext("Named place"),
        "per_day": gettext("Per day"),
        "other": gettext("Other chargers"),
        "unpriced": gettext("Unpriced"),
    }


def _rule_label(rule: str, place_name: str | None = None) -> str:
    if rule == RULE_ATLANTE:
        return _source_label(rule)
    if place_name:
        return place_name
    return _source_label(rule)


def _source_label(rule: str) -> str:
    """Price origin (invoice vs estimate vs home…), never the place name."""
    return _rule_labels().get(rule, rule)


def _duration_label(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes} min"
    hours, mins = divmod(minutes, 60)
    if mins == 0:
        return f"{hours} h"
    return f"{hours} h {mins:02d}"


def _charges_today() -> date:
    return datetime.now(CHARGE_COST_TZ).date()


def _month_is_complete(year: int, month: int, today: date) -> bool:
    last = date(year, month, monthrange(year, month)[1])
    return today > last


def _previous_month_window(year: int, month: int) -> tuple[datetime, datetime]:
    if month == 1:
        start = datetime(year - 1, 12, 1, tzinfo=CHARGE_COST_TZ)
        end = datetime(year, 1, 1, tzinfo=CHARGE_COST_TZ)
    else:
        start = datetime(year, month - 1, 1, tzinfo=CHARGE_COST_TZ)
        end = datetime(year, month, 1, tzinfo=CHARGE_COST_TZ)
    return start, end


def _session_eur_per_kwh(cost_eur, kwh) -> float | None:
    """€/kWh for one session, or None when cost or energy is missing."""
    if cost_eur is None or kwh is None:
        return None
    try:
        energy = float(kwh)
        euros = float(cost_eur)
    except (TypeError, ValueError):
        return None
    if energy <= 0:
        return None
    return euros / energy


def _rate_mean_stdev(rates) -> tuple[float, float] | None:
    """Sample mean and stdev, or None when an outlier band cannot be drawn."""
    values = []
    for raw in rates or ():
        try:
            values.append(float(raw))
        except (TypeError, ValueError):
            continue
    if len(values) < 2:
        return None
    mean = statistics.mean(values)
    stdev = statistics.stdev(values)
    if stdev <= 1e-12:
        return None
    return mean, stdev


def _rate_tone(rate, mean, stdev) -> str | None:
    if rate is None or mean is None or stdev is None:
        return None
    if rate > mean + stdev:
        return "high"
    if rate < mean - stdev:
        return "low"
    return None


def _rates_from_priced_pairs(priced_rows) -> list[float]:
    rates = []
    for session, result in priced_rows:
        rate = _session_eur_per_kwh(result.cost_eur, session.kwh)
        if rate is not None:
            rates.append(rate)
    return rates


def _baseline_rate_stats(
    hashed_vin,
    view,
    year,
    month,
    today,
    display_rows,
    *,
    supercharger_match=None,
):
    """
    Mean / stdev of session €/kWh for colouring.

    Year and a finished month use the rows on screen. The current (incomplete)
    month uses the previous calendar month, so a handful of October stops do
    not set the bar.
    """
    if view == "year" or _month_is_complete(year, month, today):
        rates = [
            row["eur_per_kwh"]
            for row in display_rows
            if row.get("eur_per_kwh") is not None
        ]
        return _rate_mean_stdev(rates)
    prev_start, prev_end = _previous_month_window(year, month)
    prev_priced = price_sessions_starting_in(
        hashed_vin, prev_start, prev_end, supercharger_match=supercharger_match
    )
    return _rate_mean_stdev(_rates_from_priced_pairs(prev_priced))


# Last reading before the window may start the delta only if it is still a
# reading *of this period*. A months-long hole (TeslaFi gap, car offline)
# would otherwise dump all intervening km into the displayed year/month.
_ODO_PRIOR_MAX_GAP = timedelta(days=7)


def _period_odometer_delta_miles(hashed_vin: str, window_start, window_end) -> float | None:
    """Miles driven in [window_start, window_end), or None if we cannot tell.

    Baseline is first→last odometer *inside* the window. A sample just before
    the window is used only when it is at most ``_ODO_PRIOR_MAX_GAP`` old, so
    New Year's Eve sleep counts and an 11-month blackout does not. One lonely
    sample is unknown, not zero. Negative deltas (glitches) are discarded.
    """
    base = TeslaCarDataSnapshot.objects.filter(
        hashedVin=hashed_vin, odometer__isnull=False
    )
    with heavy_snapshot_read():
        last_in = (
            base.filter(Date__gte=window_start, Date__lt=window_end)
            .order_by("-Date")
            .values_list("odometer", "Date")
            .first()
        )
        if not last_in:
            return None
        end_odo, end_at = last_in
        first_in = (
            base.filter(Date__gte=window_start, Date__lt=window_end)
            .order_by("Date")
            .values_list("odometer", "Date")
            .first()
        )
        if not first_in:
            return None
        start_odo, start_at = first_in
        prior = (
            base.filter(Date__lt=window_start)
            .order_by("-Date")
            .values_list("odometer", "Date")
            .first()
        )
        if prior:
            prior_odo, prior_at = prior
            try:
                gap = window_start - prior_at
            except TypeError:
                gap = None
            if gap is not None and gap <= _ODO_PRIOR_MAX_GAP:
                start_odo, start_at = prior_odo, prior_at
        if start_at == end_at:
            return None
    try:
        delta = float(end_odo) - float(start_odo)
    except (TypeError, ValueError):
        return None
    if delta < 0:
        return None
    return delta


def _supercharger_label(name: str) -> str:
    raw = (name or "").strip()
    label = gettext("Supercharger")
    if not raw:
        return label
    lower = raw.lower()
    if "supercharger" in lower or "superchargeur" in lower:
        return raw
    return f"{label} · {raw}"


def _rounded_coord(lat, lon) -> tuple[float, float] | None:
    try:
        return round(float(lat), 4), round(float(lon), 4)
    except (TypeError, ValueError):
        return None


def _cluster_identity(
    session,
    result,
    place_names: dict,
    sc_site=None,
    address_by_coord=None,
) -> tuple[str, str]:
    if result.place_id and result.place_id in place_names:
        return f"p{result.place_id}", place_names[result.place_id]
    if result.rule == RULE_ATLANTE:
        return "atlante", gettext("Atlante")
    site = (getattr(session, "tesla_site_name", None) or "").strip()
    if not site and isinstance(sc_site, dict):
        site = (sc_site.get("name") or "").strip()
    if site:
        return f"s{site}", _supercharger_label(site)
    if getattr(session, "is_supercharger", False):
        return "sc", gettext("Supercharger")
    lat, lon = session.lat, session.lon
    if lat is not None and lon is not None:
        key = f"g{round(float(lat), 3):.3f}_{round(float(lon), 3):.3f}"
        rounded = _rounded_coord(lat, lon)
        if address_by_coord is not None:
            addr = address_by_coord.get(rounded) if rounded else None
        else:
            from matesla.models.AddressFromLatLong import LookupCachedAddress

            addr = (
                LookupCachedAddress(rounded[0], rounded[1]) if rounded else None
            )
        return key, addr or gettext("Other chargers")
    return "x", _rule_label(result.rule)


def _summarize_clusters(rows: list[dict], top_n: int = 5):
    buckets: dict[str, dict] = {}
    for row in rows:
        key = row["cluster_key"]
        bucket = buckets.get(key)
        if bucket is None:
            bucket = {
                "key": key,
                "name": row["cluster_name"],
                "kwh": 0.0,
                "cost_eur": None,
                "priced_kwh": 0.0,
                "n": 0,
                "rules": set(),
            }
            buckets[key] = bucket
        bucket["n"] += 1
        kwh = row["kwh"] or 0.0
        bucket["kwh"] += kwh
        bucket["rules"].add(row.get("rule") or "")
        if row["cost_eur"] is not None:
            if bucket["cost_eur"] is None:
                bucket["cost_eur"] = 0.0
            bucket["cost_eur"] += row["cost_eur"]
            bucket["priced_kwh"] += kwh
    ranked = sorted(buckets.values(), key=lambda item: item["kwh"], reverse=True)
    top = ranked[:top_n]
    top_keys = {item["key"] for item in top}
    for row in rows:
        row["in_top"] = row["cluster_key"] in top_keys
    rest = None
    leftover = ranked[top_n:]
    if leftover:
        rest_cost = None
        rest_priced = sum(item["priced_kwh"] for item in leftover)
        if any(item["cost_eur"] is not None for item in leftover):
            rest_cost = sum(item["cost_eur"] or 0.0 for item in leftover)
        rest = {
            "key": "rest",
            "name": gettext("The rest"),
            "kwh": sum(item["kwh"] for item in leftover),
            "cost_eur": rest_cost,
            "priced_kwh": rest_priced,
            "n": sum(item["n"] for item in leftover),
            "source_label": None,
        }
    for item in top:
        rules = {rule for rule in item.pop("rules", set()) if rule}
        if len(rules) == 1:
            item["source_label"] = _source_label(next(iter(rules)))
        else:
            item["source_label"] = None
        if item["priced_kwh"] > 0 and item["cost_eur"] is not None:
            item["avg_eur"] = item["cost_eur"] / item["priced_kwh"]
        else:
            item["avg_eur"] = None
    if rest:
        if rest["priced_kwh"] > 0 and rest["cost_eur"] is not None:
            rest["avg_eur"] = rest["cost_eur"] / rest["priced_kwh"]
        else:
            rest["avg_eur"] = None
    return top, rest


def _parse_date(raw: str) -> date | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _parse_time(raw: str, fallback: time) -> time:
    raw = (raw or "").strip()
    if not raw:
        return fallback
    try:
        parts = raw.split(":")
        return time(int(parts[0]), int(parts[1]) if len(parts) > 1 else 0)
    except (TypeError, ValueError):
        return fallback


def _parse_float(raw: str):
    text = (raw or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _parse_int(raw: str):
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return int(float(text.replace(",", ".")))
    except ValueError:
        return None


def _vehicles_for_config(user) -> list[dict]:
    rows = []
    seen = set()
    if user is not None:
        for vehicle in TeslaVehicle.objects.filter(user=user).order_by(
            "-is_primary", "display_name", "vin"
        ):
            hashed = HashTheVin(vehicle.vin) if vehicle.vin else ""
            if not hashed:
                continue
            seen.add(hashed)
            rows.append({"hashed_vin": hashed, "label": vehicle.label})
    for info in TeslaCarInfo.objects.order_by("vin"):
        hashed = info.hashedVin or ""
        if not hashed or hashed in seen:
            continue
        seen.add(hashed)
        tail = (info.vin or "")[-6:] or hashed[:8]
        rows.append({"hashed_vin": hashed, "label": tail})
    return rows


def _settings_for_user(user) -> ChargeCostSettings:
    obj, _created = ChargeCostSettings.objects.get_or_create(user=user)
    return obj


CLUSTER_MERGE_M = 150.0
CLUSTER_SHOW_DEFAULT = 10
CLUSTER_SHOW_MAX = 200


def _as_aware_dt(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            from zoneinfo import ZoneInfo

            return value.replace(tzinfo=ZoneInfo("UTC"))
        return value
    if isinstance(value, str):
        text = value.replace("T", " ", 1)
        try:
            parsed = datetime.fromisoformat(text[:19])
        except ValueError:
            return None
        from zoneinfo import ZoneInfo

        return parsed.replace(tzinfo=ZoneInfo("UTC"))
    return None


def list_charge_clusters(hashed_vin: str) -> list[dict]:
    """
    Charge GPS clusters for one vehicle, largest first.

    Cells are 0.001° (~100 m), then merged if within CLUSTER_MERGE_M so a
    driveway split across two rounding tiles stays one place.
    """
    table = TeslaCarDataSnapshot._meta.db_table
    with heavy_snapshot_read():
        from django.db import connection

        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT round(latitude, 3), round(longitude, 3),
                       COUNT(*), MIN("Date"), MAX("Date")
                FROM {table}
                WHERE hashedVin = %s
                  AND latitude IS NOT NULL AND longitude IS NOT NULL
                  AND (charging_state IN ('Charging', 'Starting')
                       OR charger_power > 0.5)
                GROUP BY 1, 2
                ORDER BY 3 DESC
                """,
                [hashed_vin],
            )
            cells = cursor.fetchall()
    clusters: list[dict] = []
    for lat, lon, n, tmin, tmax in cells:
        if lat is None or lon is None or not n:
            continue
        lat_f, lon_f = float(lat), float(lon)
        merged = None
        for cluster in clusters:
            if _haversine_m(lat_f, lon_f, cluster["lat"], cluster["lon"]) <= CLUSTER_MERGE_M:
                merged = cluster
                break
        t0 = _as_aware_dt(tmin)
        t1 = _as_aware_dt(tmax)
        if merged is None:
            clusters.append(
                {
                    "lat": lat_f,
                    "lon": lon_f,
                    "n": int(n),
                    "tmin": t0,
                    "tmax": t1,
                }
            )
            continue
        total = merged["n"] + int(n)
        merged["lat"] = (merged["lat"] * merged["n"] + lat_f * n) / total
        merged["lon"] = (merged["lon"] * merged["n"] + lon_f * n) / total
        merged["n"] = total
        if t0 and (merged["tmin"] is None or t0 < merged["tmin"]):
            merged["tmin"] = t0
        if t1 and (merged["tmax"] is None or t1 > merged["tmax"]):
            merged["tmax"] = t1
    clusters.sort(key=lambda row: row["n"], reverse=True)
    return clusters


def _annotate_cluster_places(clusters: list[dict], user, hashed_vin: str) -> None:
    from matesla.models.AddressFromLatLong import LookupCachedAddress

    places = list(ChargePlace.objects.filter(user=user).prefetch_related("tariff_periods"))
    roles = list(
        VehiclePlaceRole.objects.filter(
            place__user=user, hashed_vin=hashed_vin
        ).select_related("place")
    )
    for cluster in clusters:
        cluster["lat"] = round(cluster["lat"], 5)
        cluster["lon"] = round(cluster["lon"], 5)
        cluster["address"] = LookupCachedAddress(
            round(cluster["lat"], 4), round(cluster["lon"], 4)
        )
        cluster["place"] = None
        cluster["role"] = None
        cluster["kind"] = ""
        best_d = CLUSTER_MERGE_M + 1
        for place in places:
            dist = _haversine_m(
                cluster["lat"], cluster["lon"], place.latitude, place.longitude
            )
            if dist <= place.radius_m and dist < best_d:
                best_d = dist
                cluster["place"] = place
        if cluster["place"]:
            for assignment in roles:
                if assignment.place_id == cluster["place"].id:
                    cluster["role"] = assignment
                    cluster["kind"] = assignment.role
                    break
            if not cluster["kind"]:
                cluster["kind"] = "other"
        if cluster["tmin"]:
            cluster["data_from_iso"] = (
                cluster["tmin"].astimezone(CHARGE_COST_TZ).date().isoformat()
            )
        else:
            cluster["data_from_iso"] = ""
        if cluster["tmax"]:
            cluster["data_to_iso"] = (
                cluster["tmax"].astimezone(CHARGE_COST_TZ).date().isoformat()
            )
        else:
            cluster["data_to_iso"] = ""
        assignment = cluster["role"]
        if assignment:
            cluster["from_iso"] = assignment.valid_from.isoformat()
            cluster["to_iso"] = (
                assignment.valid_to.isoformat() if assignment.valid_to else ""
            )
        else:
            cluster["from_iso"] = cluster["data_from_iso"]
            cluster["to_iso"] = ""
        cluster["label_guess"] = cluster["address"] or ""
        cluster["price_eur"] = None
        cluster["price_hint"] = ""
        cluster["price_summary"] = ""
        place = cluster["place"]
        if place:
            tariff = _active_tariff(place)
            cluster["price_summary"] = _tariff_summary(tariff)
            if tariff:
                if tariff.mode == TARIFF_FLAT and tariff.flat_eur_per_kwh is not None:
                    cluster["price_eur"] = tariff.flat_eur_per_kwh
                elif tariff.mode == TARIFF_DAY_NIGHT:
                    cluster["price_eur"] = tariff.day_eur_per_kwh
                    cluster["price_hint"] = gettext("Day / night — details")
                elif tariff.mode == TARIFF_DYNAMIC:
                    cents = tariff.dynamic_surcharge_cents
                    if cents is not None:
                        cluster["price_hint"] = gettext("spot + %(n)s ¢") % {"n": cents}
                elif tariff.mode == TARIFF_PER_DAY and tariff.eur_per_day is not None:
                    cluster["price_hint"] = gettext("%(n)s €/day") % {
                        "n": f"{tariff.eur_per_day:g}"
                    }


def _active_tariff(place):
    periods = list(place.tariff_periods.all())
    if not periods:
        return None
    today = date.today()
    matching = [
        period
        for period in periods
        if period.valid_from <= today
        and (period.valid_to is None or period.valid_to >= today)
    ]
    return matching[-1] if matching else periods[-1]


def _tariff_summary(tariff) -> str:
    if tariff is None:
        return gettext("No price yet")
    if tariff.mode == TARIFF_FLAT and tariff.flat_eur_per_kwh is not None:
        return f"{tariff.flat_eur_per_kwh:g} €/kWh"
    if tariff.mode == TARIFF_DAY_NIGHT:
        day_p = tariff.day_eur_per_kwh
        night_p = tariff.night_eur_per_kwh
        if day_p is not None and night_p is not None:
            return f"{day_p:g} / {night_p:g} €/kWh"
        if day_p is not None:
            return f"{day_p:g} €/kWh"
    if tariff.mode == TARIFF_DYNAMIC and tariff.dynamic_surcharge_cents is not None:
        return gettext("spot + %(n)s ¢") % {"n": tariff.dynamic_surcharge_cents}
    if tariff.mode == TARIFF_PER_DAY and tariff.eur_per_day is not None:
        return gettext("%(n)s €/day") % {"n": f"{tariff.eur_per_day:g}"}
    return gettext("No price yet")


def _period_from_label(period) -> str:
    if period.valid_from == OPEN_TARIFF_FROM:
        return gettext("From the start")
    return date_format(period.valid_from, "j N Y")


def _timeline_for_place(place):
    """Sequential rate cards + holes, so the last open-ended rate stays in force."""
    periods = list(place.tariff_periods.all().order_by("valid_from", "id"))
    items = []
    for index, period in enumerate(periods):
        if index:
            prev = periods[index - 1]
            if prev.valid_to:
                hole_from = prev.valid_to + timedelta(days=1)
                if hole_from < period.valid_from:
                    hole_to = period.valid_from - timedelta(days=1)
                    items.append(
                        {
                            "gap": True,
                            "from_iso": hole_from.isoformat(),
                            "to_iso": hole_to.isoformat(),
                            "from_label": date_format(hole_from, "j N Y"),
                            "to_label": date_format(hole_to, "j N Y"),
                        }
                    )
        items.append(
            {
                "gap": False,
                "period": period,
                "is_last": index == len(periods) - 1,
                "open_ended": period.valid_to is None,
                "from_label": _period_from_label(period),
                "to_label": (
                    gettext("still in force")
                    if period.valid_to is None
                    else date_format(period.valid_to, "j N Y")
                ),
                "summary": _tariff_summary(period),
            }
        )
    next_from = None
    needs_future = not periods
    if periods:
        last = periods[-1]
        if last.valid_to:
            next_from = last.valid_to + timedelta(days=1)
            needs_future = True
    return items, next_from, needs_future


def _tesla_sync_status(hashed_vin: str) -> dict:
    empty = {
        "invoice_count": 0,
        "last_ok": "",
        "covered": "",
        "error": "",
    }
    if not hashed_vin:
        return empty
    n = TeslaChargingInvoice.objects.filter(hashed_vin=hashed_vin).count()
    sync = TeslaChargingHistorySync.objects.filter(hashed_vin=hashed_vin).first()
    last_ok = ""
    covered = ""
    error = ""
    if sync:
        if sync.last_ok_at is not None:
            last_ok = date_format(
                sync.last_ok_at.astimezone(CHARGE_COST_TZ), "j N Y H:i"
            )
        if sync.last_from is not None and sync.last_to is not None:
            start_d = sync.last_from.astimezone(CHARGE_COST_TZ).date().isoformat()
            end_d = sync.last_to.astimezone(CHARGE_COST_TZ).date().isoformat()
            covered = f"{start_d} → {end_d}"
        error = (sync.last_error or "").strip()
    return {
        "invoice_count": n,
        "last_ok": last_ok,
        "covered": covered,
        "error": error,
    }


def _unpriced_clusters(rows: list[dict], top_n: int = 5) -> list[dict]:
    buckets: dict[str, dict] = {}
    for row in rows:
        if row.get("status") not in (COST_UNPRICED, COST_PARTIAL) and row.get(
            "cost_eur"
        ) is not None:
            continue
        energy = row["kwh"] or 0.0
        if energy <= 0:
            # Plug-in with no recorded kWh is not "this place has no rate".
            continue
        key = row["cluster_key"]
        bucket = buckets.get(key)
        if bucket is None:
            bucket = {
                "key": key,
                "name": row["cluster_name"],
                "kwh": 0.0,
                "n": 0,
                "place_id": row.get("place_id"),
            }
            buckets[key] = bucket
        elif bucket["place_id"] != row.get("place_id"):
            bucket["place_id"] = None
        bucket["n"] += 1
        bucket["kwh"] += energy
    ranked = sorted(buckets.values(), key=lambda item: item["kwh"], reverse=True)
    return [item for item in ranked if item["kwh"] > 0][:top_n]


def _close_open_ended_before(place, new_from: date, exclude_id=None) -> None:
    qs = place.tariff_periods.filter(valid_to__isnull=True)
    if exclude_id:
        qs = qs.exclude(pk=exclude_id)
    for prev in qs:
        if prev.valid_from < new_from:
            end = new_from - timedelta(days=1)
            if end >= prev.valid_from:
                prev.valid_to = end
                prev.save(update_fields=["valid_to"])


@require_http_methods(["GET", "POST"])
def ChargeCostsSetup(request):
    """Create/edit places, roles and tariffs. Local writable host + login only."""
    if not is_writable_request(request):
        return HttpResponseNotFound()
    user = get_user(request)
    if not user.is_authenticated:
        return redirect("login")

    hashed_vin = (request.GET.get("vin") or request.POST.get("vin") or "").strip()
    show = _parse_int(request.GET.get("show") or request.POST.get("show")) or CLUSTER_SHOW_DEFAULT
    show = max(10, min(show, CLUSTER_SHOW_MAX))
    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        reopen_place = None
        try:
            reopen_place = _handle_setup_post(request, user, action)
        except ValueError as exc:
            messages.error(request, str(exc))
            reopen_place = _parse_int(request.POST.get("place_id"))
        url = reverse("PersoChargeCostsSetup")
        params = []
        if hashed_vin:
            params.append(f"vin={hashed_vin}")
        if show != CLUSTER_SHOW_DEFAULT:
            params.append(f"show={show}")
        if reopen_place:
            params.append(f"place={reopen_place}")
        if params:
            url = f"{url}?{'&'.join(params)}"
        return redirect(url)

    context = {
        "hashedVin": hashed_vin or None,
        "settings": _settings_for_user(user),
        "places": list(
            ChargePlace.objects.filter(user=user)
            .prefetch_related("tariff_periods", "vehicle_roles")
            .order_by("name")
        ),
        "vehicles": _vehicles_for_config(user),
        "role_home": ROLE_HOME,
        "role_work": ROLE_WORK,
        "mode_flat": TARIFF_FLAT,
        "mode_day_night": TARIFF_DAY_NIGHT,
        "mode_dynamic": TARIFF_DYNAMIC,
        "mode_per_day": TARIFF_PER_DAY,
    }
    for place in context["places"]:
        place.summary = _tariff_summary(_active_tariff(place))
        timeline, next_from, needs_future = _timeline_for_place(place)
        place.timeline = timeline
        place.next_from_iso = next_from.isoformat() if next_from else ""
        place.needs_future = needs_future
    context["vehicles"] = _vehicles_for_config(user)
    context["open_place_id"] = _parse_int(request.GET.get("place"))
    context["cluster_query"] = (request.GET.get("q") or "").strip()
    context["show"] = show
    context["clusters"] = []
    context["cluster_total"] = 0
    context["cluster_has_more"] = False
    context["cluster_next_show"] = None
    context["tesla_sync"] = _tesla_sync_status(hashed_vin)
    chrome_vin = hashed_vin
    if not chrome_vin:
        from matesla.TeslaConnect import resolve_active_vehicle

        active = resolve_active_vehicle(user, request)
        if active and active.vin:
            chrome_vin = HashTheVin(active.vin)
            context["hashedVin"] = chrome_vin
    if chrome_vin:
        chrome, err = _chrome_or_error(request, chrome_vin)
        if not err:
            context.update(chrome)
            context.setdefault("hashedVin", chrome_vin)
        all_clusters = list_charge_clusters(chrome_vin)
        _annotate_cluster_places(all_clusters, user, chrome_vin)
        context["cluster_total"] = len(all_clusters)
        context["clusters"] = all_clusters[:show]
        if len(all_clusters) > show:
            context["cluster_has_more"] = True
            context["cluster_next_show"] = min(show + 10, CLUSTER_SHOW_MAX, len(all_clusters))
        context["tesla_sync"] = _tesla_sync_status(chrome_vin)
    else:
        context["tesla_sync"] = _tesla_sync_status("")
    return render(request, "personalstats/charge_costs_setup.html", context)


def _handle_setup_post(request, user, action: str):
    if action == "tag_cluster":
        hashed = (request.POST.get("hashed_vin") or request.POST.get("vin") or "").strip()
        if len(hashed) < 16:
            raise ValueError(gettext("Choose a vehicle."))
        lat = _parse_float(request.POST.get("latitude"))
        lon = _parse_float(request.POST.get("longitude"))
        if lat is None or lon is None:
            raise ValueError(gettext("Unknown place."))
        role = (request.POST.get("role") or "other").strip()
        if role not in (ROLE_HOME, ROLE_WORK, "other"):
            role = "other"
        name = (request.POST.get("name") or "").strip()
        if not name:
            from matesla.models.AddressFromLatLong import LookupCachedAddress

            name = LookupCachedAddress(round(lat, 4), round(lon, 4)) or gettext("Place")
        place = None
        best_d = CLUSTER_MERGE_M + 1
        for candidate in ChargePlace.objects.filter(user=user):
            dist = _haversine_m(lat, lon, candidate.latitude, candidate.longitude)
            if dist <= candidate.radius_m and dist < best_d:
                best_d = dist
                place = candidate
        if place is None:
            place = ChargePlace.objects.create(
                user=user,
                name=name[:128],
                latitude=lat,
                longitude=lon,
                radius_m=150,
            )
        elif name and place.name != name:
            place.name = name[:128]
            place.save(update_fields=["name"])
        price = _parse_float(request.POST.get("price_eur_per_kwh"))
        valid_from = _parse_date(request.POST.get("valid_from")) or OPEN_TARIFF_FROM
        valid_to = _parse_date(request.POST.get("valid_to"))
        if price is not None:
            period = (
                place.tariff_periods.filter(mode=TARIFF_FLAT)
                .order_by("-valid_from")
                .first()
            )
            if period is None:
                PlaceTariffPeriod.objects.create(
                    place=place,
                    valid_from=valid_from,
                    valid_to=valid_to,
                    mode=TARIFF_FLAT,
                    flat_eur_per_kwh=price,
                )
            else:
                period.flat_eur_per_kwh = price
                period.valid_from = valid_from
                period.valid_to = valid_to
                period.save()
        if role in (ROLE_HOME, ROLE_WORK):
            valid_from = _parse_date(request.POST.get("valid_from"))
            if valid_from is None:
                valid_from = OPEN_TARIFF_FROM
            VehiclePlaceRole.objects.filter(hashed_vin=hashed, place=place).exclude(
                role=role
            ).delete()
            assignment, created = VehiclePlaceRole.objects.get_or_create(
                hashed_vin=hashed,
                place=place,
                role=role,
                defaults={
                    "valid_from": valid_from,
                    "valid_to": _parse_date(request.POST.get("valid_to")),
                },
            )
            if not created:
                assignment.valid_from = valid_from
                assignment.valid_to = _parse_date(request.POST.get("valid_to"))
                assignment.save()
            messages.success(request, gettext("Home / work assignment saved."))
        else:
            VehiclePlaceRole.objects.filter(hashed_vin=hashed, place=place).delete()
            messages.success(request, gettext("Place saved."))
        return

    if action == "save_rates":
        settings = _settings_for_user(user)
        settings.other_eur_per_kwh = _parse_float(request.POST.get("other_eur_per_kwh"))
        settings.supercharger_eur_per_kwh = _parse_float(
            request.POST.get("supercharger_eur_per_kwh")
        )
        settings.save()
        messages.success(request, gettext("Rates saved."))
        return

    if action == "sync_tesla_history":
        hashed = (request.POST.get("hashed_vin") or request.POST.get("vin") or "").strip()
        if len(hashed) < 16:
            raise ValueError(gettext("Choose a vehicle."))
        from matesla.tesla_charging_history import sync_tesla_invoices

        stored = sync_tesla_invoices(hashed, force=True)
        messages.success(
            request,
            gettext("Tesla invoices updated (%(n)s stored).") % {"n": stored},
        )
        return

    if action == "save_place":
        place_id = _parse_int(request.POST.get("place_id"))
        name = (request.POST.get("name") or "").strip()
        lat = _parse_float(request.POST.get("latitude"))
        lon = _parse_float(request.POST.get("longitude"))
        radius = _parse_int(request.POST.get("radius_m")) or 150
        if not name or lat is None or lon is None:
            raise ValueError(gettext("Name, latitude and longitude are required."))
        if place_id:
            place = ChargePlace.objects.filter(pk=place_id, user=user).first()
            if not place:
                raise ValueError(gettext("Unknown place."))
        else:
            place = ChargePlace(user=user)
        place.name = name[:128]
        place.latitude = lat
        place.longitude = lon
        place.radius_m = max(10, min(radius, 5000))
        place.save()
        messages.success(request, gettext("Place saved."))
        return

    if action == "delete_place":
        place_id = _parse_int(request.POST.get("place_id"))
        deleted, _ = ChargePlace.objects.filter(pk=place_id, user=user).delete()
        if deleted:
            messages.success(request, gettext("Place deleted."))
        return

    if action == "save_tariff":
        place_id = _parse_int(request.POST.get("place_id"))
        place = ChargePlace.objects.filter(pk=place_id, user=user).first()
        if not place:
            raise ValueError(gettext("Unknown place."))
        tariff_id = _parse_int(request.POST.get("tariff_id"))
        posted_from = (request.POST.get("valid_from") or "").strip()
        posted_to = (request.POST.get("valid_to") or "").strip()
        valid_from = _parse_date(posted_from)
        valid_to = _parse_date(posted_to)
        mode = (request.POST.get("mode") or TARIFF_FLAT).strip()
        if mode not in (TARIFF_FLAT, TARIFF_DAY_NIGHT, TARIFF_DYNAMIC, TARIFF_PER_DAY):
            mode = TARIFF_FLAT
        flat_eur = _parse_float(request.POST.get("flat_eur_per_kwh"))
        day_eur = _parse_float(request.POST.get("day_eur_per_kwh"))
        night_eur = _parse_float(request.POST.get("night_eur_per_kwh"))
        cents = _parse_int(request.POST.get("dynamic_surcharge_cents"))
        eur_day = _parse_float(request.POST.get("eur_per_day"))
        if mode == TARIFF_FLAT and flat_eur is None:
            raise ValueError(gettext("Enter a price. 0 is allowed."))
        if mode == TARIFF_DAY_NIGHT and (day_eur is None or night_eur is None):
            raise ValueError(gettext("Enter a price. 0 is allowed."))
        if mode == TARIFF_DYNAMIC and cents is None:
            raise ValueError(gettext("Enter a price. 0 is allowed."))
        if mode == TARIFF_PER_DAY and eur_day is None:
            raise ValueError(gettext("Enter a price. 0 is allowed."))
        if tariff_id:
            period = PlaceTariffPeriod.objects.filter(
                pk=tariff_id, place=place
            ).first()
            if not period:
                raise ValueError(gettext("Unknown tariff period."))
            if valid_from is None:
                valid_from = period.valid_from
        else:
            last = place.tariff_periods.order_by("-valid_from", "-id").first()
            if valid_from is None and last and last.valid_to is None:
                period = last
                valid_from = last.valid_from
            else:
                if valid_from is None:
                    if last and last.valid_to:
                        valid_from = last.valid_to + timedelta(days=1)
                    else:
                        valid_from = OPEN_TARIFF_FROM
                period = PlaceTariffPeriod(place=place)
                _close_open_ended_before(place, valid_from)
        period.valid_from = valid_from
        period.valid_to = valid_to
        period.mode = mode
        period.flat_eur_per_kwh = flat_eur
        period.day_eur_per_kwh = day_eur
        period.night_eur_per_kwh = night_eur
        period.night_start = _parse_time(request.POST.get("night_start"), time(22, 0))
        period.night_end = _parse_time(request.POST.get("night_end"), time(7, 0))
        period.dynamic_surcharge_cents = cents
        period.eur_per_day = eur_day
        period.save()
        if mode == TARIFF_DYNAMIC:
            summary = ensure_spots_for_dynamic_period(valid_from, valid_to)
            messages.success(
                request,
                gettext(
                    "Tariff saved. Day-ahead prices: %(ok)s day(s) fetched, "
                    "%(skipped)s already cached, %(failed)s failed."
                )
                % {
                    "ok": summary.get("days_ok", 0),
                    "skipped": summary.get("days_skipped", 0),
                    "failed": summary.get("days_failed", 0),
                },
            )
            if summary.get("days_truncated"):
                messages.warning(
                    request,
                    gettext(
                        "Price history is long; %(n)s older day(s) were not fetched. "
                        "Save again to continue."
                    )
                    % {"n": summary["days_truncated"]},
                )
        else:
            messages.success(request, gettext("Tariff saved."))
        return place.id

    if action == "delete_tariff":
        tariff_id = _parse_int(request.POST.get("tariff_id"))
        period = (
            PlaceTariffPeriod.objects.filter(pk=tariff_id, place__user=user)
            .select_related("place")
            .first()
        )
        place_id = period.place_id if period else None
        if period:
            period.delete()
            messages.success(request, gettext("Tariff period deleted."))
        return place_id

    if action == "save_role":
        place_id = _parse_int(request.POST.get("place_id"))
        place = ChargePlace.objects.filter(pk=place_id, user=user).first()
        if not place:
            raise ValueError(gettext("Unknown place."))
        hashed = (request.POST.get("hashed_vin") or "").strip()
        if len(hashed) < 16:
            raise ValueError(gettext("Choose a vehicle."))
        role = (request.POST.get("role") or ROLE_HOME).strip()
        if role not in (ROLE_HOME, ROLE_WORK):
            role = ROLE_HOME
        valid_from = _parse_date(request.POST.get("valid_from"))
        if valid_from is None:
            raise ValueError(gettext("Start date is required."))
        role_id = _parse_int(request.POST.get("role_id"))
        if role_id:
            assignment = VehiclePlaceRole.objects.filter(
                pk=role_id, place__user=user
            ).first()
            if not assignment:
                raise ValueError(gettext("Unknown assignment."))
        else:
            assignment = VehiclePlaceRole(place=place)
        assignment.place = place
        assignment.hashed_vin = hashed
        assignment.role = role
        assignment.valid_from = valid_from
        assignment.valid_to = _parse_date(request.POST.get("valid_to"))
        assignment.save()
        messages.success(request, gettext("Home / work assignment saved."))
        return

    if action == "delete_role":
        role_id = _parse_int(request.POST.get("role_id"))
        VehiclePlaceRole.objects.filter(pk=role_id, place__user=user).delete()
        messages.success(request, gettext("Assignment deleted."))
        return

    raise ValueError(gettext("Unknown action."))


@require_http_methods(["GET"])
def ChargeCosts(request, hashedVin):
    """Month / year charge list with persisted € (read-only on remote hosts)."""
    denied = _unknown_hashed_vin_response(request, hashedVin)
    if denied:
        return denied
    context, chrome_error = _chrome_or_error(request, hashedVin)
    if chrome_error:
        return chrome_error

    today = _charges_today()
    year_raw = (request.GET.get("year") or "").strip()
    month_raw = (request.GET.get("month") or "").strip()
    view = "month"
    year = today.year
    month = today.month
    if year_raw.isdigit() and not month_raw:
        view = "year"
        year = int(year_raw)
        if year < 2010 or year > today.year + 1:
            from personalstats.views import _invalid_query_response

            return _invalid_query_response("Invalid year")
        window_start = datetime(year, 1, 1, tzinfo=CHARGE_COST_TZ)
        window_end = datetime(year + 1, 1, 1, tzinfo=CHARGE_COST_TZ)
        prev_year, next_year = year - 1, year + 1
        prev_month = next_month = None
    else:
        if month_raw:
            try:
                year_s, month_s = month_raw.split("-", 1)
                year, month = int(year_s), int(month_s)
            except ValueError:
                from personalstats.views import _invalid_query_response

                return _invalid_query_response("Invalid month")
        if month < 1 or month > 12 or year < 2010 or year > today.year + 1:
            from personalstats.views import _invalid_query_response

            return _invalid_query_response("Invalid month")
        window_start = datetime(year, month, 1, tzinfo=CHARGE_COST_TZ)
        if month == 12:
            window_end = datetime(year + 1, 1, 1, tzinfo=CHARGE_COST_TZ)
        else:
            window_end = datetime(year, month + 1, 1, tzinfo=CHARGE_COST_TZ)
        prev_d = window_start.date() - timedelta(days=1)
        prev_month = f"{prev_d.year:04d}-{prev_d.month:02d}"
        last = date(year, month, monthrange(year, month)[1]) + timedelta(days=1)
        next_month = f"{last.year:04d}-{last.month:02d}"
        prev_year = next_year = None

    sc_match = None
    try:
        from matesla.superchargers import SuperchargerIndex

        sc_index = SuperchargerIndex.from_cache()
        if sc_index is not None:
            sc_match = sc_index.nearest
    except Exception:
        sc_match = None

    priced_rows = price_sessions_starting_in(
        hashedVin, window_start, window_end, supercharger_match=sc_match
    )
    place_ids = {result.place_id for _, result in priced_rows if result.place_id}
    place_names = {
        row.id: row.name
        for row in ChargePlace.objects.filter(pk__in=place_ids).only("id", "name")
    } if place_ids else {}
    address_coords = []
    for session, result in priced_rows:
        if result.place_id and result.place_id in place_names:
            continue
        if (getattr(session, "tesla_site_name", None) or "").strip():
            continue
        if result.rule == RULE_ATLANTE:
            continue
        if getattr(session, "is_supercharger", False):
            continue
        rounded = _rounded_coord(session.lat, session.lon)
        if rounded:
            address_coords.append(rounded)
    if address_coords:
        from matesla.models.AddressFromLatLong import lookup_cached_addresses

        address_by_coord = lookup_cached_addresses(address_coords)
    else:
        address_by_coord = {}
    rows = []
    total_eur = 0.0
    priced_kwh = 0.0
    unpriced_kwh = 0.0
    for session, result in priced_rows:
        kwh = session.kwh or 0.0
        if result.status in (COST_PRICED, COST_PARTIAL) and result.cost_eur is not None:
            total_eur += result.cost_eur
            priced_kwh += result.priced_kwh or kwh
            unpriced_kwh += result.missing_kwh or 0.0
        else:
            unpriced_kwh += kwh
        local_start = session.start.astimezone(CHARGE_COST_TZ)
        local_end = session.end.astimezone(CHARGE_COST_TZ)
        minutes = max(
            0, int(round((session.end - session.start).total_seconds() / 60.0))
        )
        # price_sessions already ran sc_match and copied the site name onto
        # the session. A second 10k-site scan per row doubled a year GET.
        sc_site = None
        if (
            not (getattr(session, "tesla_site_name", None) or "").strip()
            and sc_match
            and session.lat is not None
            and session.lon is not None
        ):
            try:
                sc_site = sc_match(session.lat, session.lon)
            except Exception:
                sc_site = None
        place_name = (
            (place_names.get(result.place_id) if result.place_id else None)
            or session.tesla_site_name
            or (sc_site.get("name") if isinstance(sc_site, dict) else None)
        )
        cluster_key, cluster_name = _cluster_identity(
            session,
            result,
            place_names,
            sc_site=sc_site,
            address_by_coord=address_by_coord,
        )
        rows.append(
            {
                "start": session.start,
                "day": local_start.date(),
                "day_label": date_format(local_start, "j N"),
                "month_key": f"{local_start.year:04d}-{local_start.month:02d}",
                "month_label": date_format(local_start, "F Y"),
                "start_local": local_start.strftime("%H:%M"),
                "end_local": local_end.strftime("%H:%M"),
                "day_iso": local_start.date().isoformat(),
                "minutes": minutes,
                "duration_label": _duration_label(minutes),
                "kwh": session.kwh,
                "cost_eur": result.cost_eur,
                "eur_per_kwh": _session_eur_per_kwh(result.cost_eur, session.kwh),
                "rate_tone": None,
                "status": result.status,
                "rule": result.rule,
                "rule_label": _rule_label(result.rule, place_name),
                "source_label": _source_label(result.rule),
                "cluster_key": cluster_key,
                "cluster_name": cluster_name,
                "place_id": result.place_id,
                "spans_midnight": local_start.date() != local_end.date(),
            }
        )

    rate_stats = _baseline_rate_stats(
        hashedVin,
        view,
        year,
        month,
        today,
        rows,
        supercharger_match=sc_match,
    )
    rate_mean = rate_stdev = None
    if rate_stats:
        rate_mean, rate_stdev = rate_stats
        for row in rows:
            row["rate_tone"] = _rate_tone(
                row["eur_per_kwh"], rate_mean, rate_stdev
            )
    top_clusters, rest_cluster = _summarize_clusters(rows)
    kwh_all = priced_kwh + unpriced_kwh
    pct_priced = (100.0 * priced_kwh / kwh_all) if kwh_all else None
    needs_onboarding = bool(rows) and (
        unpriced_kwh > 0 or (pct_priced is not None and pct_priced < 80)
    )
    distance_unit = get_distance_unit(request)
    distance = miles_to_display(
        _period_odometer_delta_miles(hashedVin, window_start, window_end),
        distance_unit,
    )
    eur_per_100 = None
    if (
        distance is not None
        and distance > 0
        and rows
        and not unpriced_kwh
    ):
        eur_per_100 = total_eur / distance * 100.0
    # All kWh added in the window, priced or not. A missing tariff must not
    # hide energy the car took. €/100 stays blank until every kWh is priced.
    kwh_per_100 = None
    if distance is not None and distance > 0:
        kwh_per_100 = kwh_all / distance * 100.0
    context.update(
        {
            "hashedVin": hashedVin,
            "view": view,
            "year": year,
            "month": month,
            "month_iso": f"{year:04d}-{month:02d}",
            "prev_month": prev_month,
            "next_month": next_month,
            "prev_year": prev_year,
            "next_year": next_year,
            "rows": rows,
            "top_clusters": top_clusters,
            "rest_cluster": rest_cluster,
            "total_eur": total_eur,
            "priced_kwh": priced_kwh,
            "unpriced_kwh": unpriced_kwh,
            "kwh_all": kwh_all,
            "avg_eur": (total_eur / priced_kwh) if priced_kwh else None,
            "rate_mean": rate_mean,
            "rate_stdev": rate_stdev,
            "pct_priced": pct_priced,
            "distance": distance,
            "distance_unit": distance_unit,
            "eur_per_100": eur_per_100,
            "kwh_per_100": kwh_per_100,
            "needs_onboarding": needs_onboarding,
            "unpriced_clusters": _unpriced_clusters(rows) if needs_onboarding else [],
            "allow_setup": is_writable_request(request),
            "max_year": today.year + 1,
        }
    )
    return render(request, "personalstats/charge_costs.html", context)
