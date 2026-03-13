# app/services/modifier_mix.py
from __future__ import annotations

import json
import os
from collections import defaultdict
from datetime import datetime, timedelta, time as dtime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session
from sqlalchemy import func, literal

from app.models import Order, OrderModifier


# --------------------------------------------------------
# CONSTANTS
# --------------------------------------------------------

DEFAULT_RESTAURANT = "all"
DEFAULT_SERVICE = "all"

TOP_N_MODIFIERS = 50
TOP_N_DISHES = 50

WHOLE_DAY_SERVICE_NAME = "Whole Day"


# --------------------------------------------------------
# SERVICE
# --------------------------------------------------------


class ModifierMixService:
    """
    Modifier Mix (NON-allergy) — restaurant-wise + service-wise + time buckets
    (same output structure as TotalCoversService + your updated AllergyMix).

    Counts:
      - NON-allergy modifiers only:
          OrderModifier.is_allergy IS NULL OR = 0
          (excludes is_allergy = 1)

    Time bucketing:
      - anchor timestamp = COALESCE(OrderModifier.created_at, Order.openedDate, Order.createdDate)
      - day interval stores in series_by_date[YYYY-MM-DD]["TOTAL"]
      - bucketed intervals store in series_by_date[YYYY-MM-DD]["HH:MM"]

    Filters:
      - restaurant scope: restaurant_guid=all or a specific guid (or name -> guid)
      - date range: Order.businessDate between start/end
      - only CLOSED orders: Order.closedDate IS NOT NULL
      - optional service filter (if provided and not "all"):
          Order.restaurantService (case-insensitive)

    Output:
      {
        "status": "success",
        "range": {...},
        "summary": {
          "total_restaurants": ...,
          "total_days": ...,
          "modifier_count": ...,
          "modifier_wise": [...],
          "dish_wise": [...],
        },
        "intervals": {
          "15m": { "days_count": ..., "combined": {...}, "restaurants": {...} },
          "30m": {...},
          "60m": {...},
          "day": {...}
        }
      }

    ✅ Totals consistency:
      - day totals == sum(buckets) for each service/restaurant/combined
        (each modifier row is assigned to exactly one bucket when bucketed)
    """

    # ==========================================================
    # INIT
    # ==========================================================
    def __init__(self, session: Session):
        self.session = session

        raw = os.getenv("RESTAURANTS", "{}")
        try:
            self.restaurants: Dict[str, str] = json.loads(raw) if raw else {}
        except Exception:
            self.restaurants = {}

        # guid -> name
        self.guid_to_name: Dict[str, str] = {v: k for k, v in self.restaurants.items()}

    # ==========================================================
    # BASIC HELPERS
    # ==========================================================
    @staticmethod
    def parse_date(s: str) -> datetime:
        return datetime.strptime(s, "%Y-%m-%d")

    @staticmethod
    def parse_time(s: Optional[str], default: dtime) -> dtime:
        if not s:
            return default
        for fmt in ("%H:%M:%S", "%H:%M"):
            try:
                return datetime.strptime(s.strip(), fmt).time()
            except Exception:
                pass
        return default

    @staticmethod
    def floor_to_minutes(dt: datetime, m: int) -> datetime:
        discard = (dt.minute % m) * 60 + dt.second
        return dt - timedelta(seconds=discard, microseconds=dt.microsecond)

    @classmethod
    def bucket_label(cls, dt: datetime, minutes: int) -> Tuple[str, str]:
        b = cls.floor_to_minutes(dt, minutes)
        return b.strftime("%Y-%m-%d"), b.strftime("%H:%M")

    @staticmethod
    def _as_int(v: Any) -> int:
        try:
            return int(v or 0)
        except Exception:
            return 0

    @staticmethod
    def _clean_label(s: Optional[str]) -> str:
        if not s:
            return "Unknown"
        return str(s).strip() or "Unknown"

    @staticmethod
    def _is_non_allergy_expr() -> Any:
        # include NULL or 0; exclude 1
        return (OrderModifier.is_allergy.is_(None)) | (OrderModifier.is_allergy == 0)

    # ==========================================================
    # BRANCH RESOLUTION
    # ==========================================================
    def _resolve_branches(self, restaurant_guid: str) -> List[str]:
        rg = (restaurant_guid or DEFAULT_RESTAURANT).strip()

        if rg.lower() == "all":
            return list(self.restaurants.values())

        if rg in self.guid_to_name:  # direct guid
            return [rg]

        if rg in self.restaurants:  # name -> guid
            return [self.restaurants[rg]]

        raise ValueError("Unknown restaurant_guid")

    # ==========================================================
    # OUTPUT FORMATTERS
    # ==========================================================
    @staticmethod
    def _finalize_series_by_date(raw: Dict[str, Dict[str, float]]) -> Dict[str, Dict[str, float]]:
        out: Dict[str, Dict[str, float]] = {}
        for d in sorted(raw.keys()):
            times = raw[d]
            out[d] = {t: float(times[t]) for t in sorted(times.keys())}
        return out

    def _format_services_block(
        self,
        services_map: Dict[str, Dict[str, Dict[str, float]]],
        bucket_minutes: Optional[int],
    ) -> Dict[str, Any]:
        total = 0.0
        services_out: Dict[str, Any] = {}

        for svc in sorted(services_map.keys()):
            series_by_date = self._finalize_series_by_date(services_map[svc])

            svc_total = 0.0
            for _d, times in series_by_date.items():
                svc_total += sum(times.values())

            svc_total = float(round(svc_total, 2))
            total += svc_total

            services_out[svc] = {
                "bucket_minutes": bucket_minutes,
                "total_modifiers": svc_total,
                "series_by_date": series_by_date,
            }

        return {"total_modifiers": float(round(total, 2)), "services": services_out}

    # ==========================================================
    # WHOLE-PERIOD TOP LISTS
    # ==========================================================
    def _base_top_filters(
        self,
        branches: List[str],
        start_int: int,
        end_int: int,
        service: str,
    ):
        filters = [
            Order.restaurant_guid.in_(branches),
            Order.businessDate >= start_int,
            Order.businessDate <= end_int,
            Order.closedDate.isnot(None),
            self._is_non_allergy_expr(),
        ]

        if service and service.strip().lower() not in ("all", "combined"):
            filters.append(func.lower(Order.restaurantService) == service.strip().lower())

        return filters

    def _top_modifier_wise(
        self,
        branches: List[str],
        start_int: int,
        end_int: int,
        service: str,
        top_n: int,
    ) -> List[Dict[str, Any]]:
        name_expr = func.coalesce(OrderModifier.display_name, literal("Unknown"))

        q = (
            self.session.query(
                name_expr.label("name"),
                func.count(OrderModifier.id).label("cnt"),
            )
            .join(Order, Order.order_guid == OrderModifier.order_guid)
            .filter(*self._base_top_filters(branches, start_int, end_int, service))
            .group_by(name_expr)
            .order_by(func.count(OrderModifier.id).desc())
            .limit(int(top_n))
        )

        out: List[Dict[str, Any]] = []
        for name, cnt in q.all():
            out.append({"name": self._clean_label(name), "count": self._as_int(cnt)})
        return out

    def _top_dish_wise(
        self,
        branches: List[str],
        start_int: int,
        end_int: int,
        service: str,
        top_n: int,
    ) -> List[Dict[str, Any]]:
        dish_expr = func.coalesce(OrderModifier.option_name, literal("Unknown"))

        q = (
            self.session.query(
                dish_expr.label("dish"),
                func.count(OrderModifier.id).label("cnt"),
            )
            .join(Order, Order.order_guid == OrderModifier.order_guid)
            .filter(*self._base_top_filters(branches, start_int, end_int, service))
            .group_by(dish_expr)
            .order_by(func.count(OrderModifier.id).desc())
            .limit(int(top_n))
        )

        out: List[Dict[str, Any]] = []
        for dish, cnt in q.all():
            out.append({"dish": self._clean_label(dish), "count": self._as_int(cnt)})
        return out

    # ==========================================================
    # CORE AGGREGATION (intervals)
    # ==========================================================
    def _aggregate(
        self,
        branches: List[str],
        start_int: int,
        end_int: int,
        start_clock: dtime,
        end_clock: dtime,
        bucket_minutes: Optional[int],
        service: str,
    ) -> Dict[str, Any]:
        """
        ✅ If bucket_minutes is None: day totals, stored under time key "TOTAL".
        ✅ If bucket_minutes is 15/30/60: each modifier assigned to exactly ONE bucket.
        """

        # per_restaurant[rname][svc][date][time] = count
        per_restaurant: Dict[str, Dict[str, Dict[str, Dict[str, float]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
        )
        combined: Dict[str, Dict[str, Dict[str, float]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(float))
        )

        days_seen: set[int] = set()

        # Query all NON-allergy modifiers joined to orders within businessDate range
        q = (
            self.session.query(
                Order.restaurant_guid,
                Order.businessDate,
                Order.restaurantService,
                Order.openedDate,
                Order.createdDate,
                Order.closedDate,
                OrderModifier.created_at,
                OrderModifier.id,
            )
            .join(OrderModifier, OrderModifier.order_guid == Order.order_guid)
            .filter(
                Order.restaurant_guid.in_(branches),
                Order.businessDate >= start_int,
                Order.businessDate <= end_int,
                Order.closedDate.isnot(None),
                self._is_non_allergy_expr(),
            )
        )

        if service and service.strip().lower() not in ("all", "combined"):
            q = q.filter(func.lower(Order.restaurantService) == service.strip().lower())

        rows = q.all()

        for (
            rest_guid,
            business_date,
            restaurant_service,
            opened_dt,
            created_dt,
            closed_dt,
            mod_created_at,
            _mod_id,
        ) in rows:
            if not business_date:
                continue

            try:
                cur_day = datetime.strptime(str(int(business_date)), "%Y%m%d")
            except Exception:
                continue

            days_seen.add(int(business_date))
            date_str = cur_day.strftime("%Y-%m-%d")

            # Apply optional clock window on the anchor time (same as many widgets)
            # Determine anchor timestamp for bucketing:
            anchor = mod_created_at or opened_dt or created_dt
            if not anchor:
                continue

            # clamp window per day using start_clock/end_clock
            global_start = datetime.combine(cur_day.date(), start_clock)
            global_end = datetime.combine(cur_day.date(), end_clock)
            if global_end <= global_start:
                global_end += timedelta(days=1)

            # Only keep anchors within the requested clock window
            if not (global_start <= anchor <= global_end):
                continue

            rname = self.guid_to_name.get(rest_guid, rest_guid)
            svc_name = self._clean_label(restaurant_service)

            if bucket_minutes is None:
                # day totals under "TOTAL"
                per_restaurant[rname][svc_name][date_str]["TOTAL"] += 1.0
                combined[svc_name][date_str]["TOTAL"] += 1.0

                # Whole Day
                per_restaurant[rname][WHOLE_DAY_SERVICE_NAME][date_str]["TOTAL"] += 1.0
                combined[WHOLE_DAY_SERVICE_NAME][date_str]["TOTAL"] += 1.0
            else:
                d_str, t_str = self.bucket_label(anchor, bucket_minutes)

                per_restaurant[rname][svc_name][d_str][t_str] += 1.0
                combined[svc_name][d_str][t_str] += 1.0

                # Whole Day
                per_restaurant[rname][WHOLE_DAY_SERVICE_NAME][d_str][t_str] += 1.0
                combined[WHOLE_DAY_SERVICE_NAME][d_str][t_str] += 1.0

        restaurants_out: Dict[str, Any] = {}
        for rname in sorted(per_restaurant.keys()):
            restaurants_out[rname] = self._format_services_block(per_restaurant[rname], bucket_minutes)

        combined_out = self._format_services_block(combined, bucket_minutes)

        return {
            "days_count": len(days_seen),
            "combined": combined_out,
            "restaurants": restaurants_out,
        }

    # ==========================================================
    # PUBLIC RUNNER
    # ==========================================================
    def run(
        self,
        restaurant_guid: str,
        startdate: str,
        enddate: str,
        starttime: Optional[str] = None,
        endtime: Optional[str] = None,
        service: str = DEFAULT_SERVICE,
        top_n_modifiers: int = TOP_N_MODIFIERS,
        top_n_dishes: int = TOP_N_DISHES,
    ) -> Dict[str, Any]:
        branches = self._resolve_branches(restaurant_guid)

        start_dt = self.parse_date(startdate)
        end_dt = self.parse_date(enddate)

        start_int = int(start_dt.strftime("%Y%m%d"))
        end_int = int(end_dt.strftime("%Y%m%d"))

        start_clock = self.parse_time(starttime, dtime(0, 0))
        end_clock = self.parse_time(endtime, dtime(23, 59, 59))

        intervals = {
            "15m": self._aggregate(branches, start_int, end_int, start_clock, end_clock, 15, service),
            "30m": self._aggregate(branches, start_int, end_int, start_clock, end_clock, 30, service),
            "60m": self._aggregate(branches, start_int, end_int, start_clock, end_clock, 60, service),
            "day": self._aggregate(branches, start_int, end_int, start_clock, end_clock, None, service),
        }

        # Whole-period (not bucketed) top lists
        modifier_wise = self._top_modifier_wise(
            branches=branches,
            start_int=start_int,
            end_int=end_int,
            service=service,
            top_n=int(top_n_modifiers or TOP_N_MODIFIERS),
        )
        dish_wise = self._top_dish_wise(
            branches=branches,
            start_int=start_int,
            end_int=end_int,
            service=service,
            top_n=int(top_n_dishes or TOP_N_DISHES),
        )

        # Total modifiers for the whole period (use day->combined->Whole Day if present; else sum)
        total_mods = 0
        try:
            day_combined_services = intervals["day"]["combined"]["services"]
            if WHOLE_DAY_SERVICE_NAME in day_combined_services:
                total_mods = int(round(float(day_combined_services[WHOLE_DAY_SERVICE_NAME]["total_modifiers"])))
            else:
                # fallback: sum all services totals (can overcount if overlapping services,
                # but here "services" are labels on Order.restaurantService, so it's safe)
                total_mods = int(round(float(intervals["day"]["combined"]["total_modifiers"])))
        except Exception:
            total_mods = 0

        return {
            "status": "success",
            "range": {
                "restaurant_guid": restaurant_guid,
                "startdate": startdate,
                "enddate": enddate,
                "starttime": start_clock.strftime("%H:%M:%S"),
                "endtime": end_clock.strftime("%H:%M:%S"),
                "service": service,
            },
            "summary": {
                "total_restaurants": len(branches),
                "total_days": intervals["day"]["days_count"],
                "modifier_count": total_mods,
                "modifier_wise": modifier_wise,
                "dish_wise": dish_wise,
            },
            "intervals": intervals,
        }