# app/services/net_revenue_service.py
from __future__ import annotations

import os
import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, time as dtime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.models import Order, RestaurantSchedule, Selection


# --------------------------------------------------------
# CONSTANTS
# --------------------------------------------------------

DEFAULT_MAX_WORKERS = int(os.getenv("NET_REVENUE_MAX_WORKERS", "4") or 4)
ENABLE_PARALLEL = (os.getenv("NET_REVENUE_PARALLEL", "1") or "1").strip() not in ("0", "false", "False")


class NetRevenueService:
    """
    Net revenue by service using:
      - Order + Selection join (sum Selection.price)
      - Selection.category split (food/drinks)

    ✅ IMPORTANT (same fix as covers):
    - Bucketed intervals (15/30/60) assign each order's FULL revenue to exactly ONE bucket
      (bucket of openedDate clamped into service window), so totals match across:
        day == sum(15m buckets) == sum(30m buckets) == sum(60m buckets)

    🚀 PERFORMANCE FIX:
    - We load schedules ONCE.
    - We build order_map ONCE (single query + python aggregation).
    - Then we compute intervals from the same in-memory dataset.
    - Optional parallel interval computation (ThreadPoolExecutor).
    """

    MAX_GUESTS_PER_ORDER = 50
    WHOLE_DAY_SERVICE_NAME = "Whole Day"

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
    def coerce_time(val: Any) -> Optional[dtime]:
        if val is None:
            return None

        if isinstance(val, dtime):
            return val

        if isinstance(val, timedelta):
            secs = int(val.total_seconds()) % (24 * 3600)
            return (datetime.min + timedelta(seconds=secs)).time()

        if isinstance(val, str):
            for fmt in ("%H:%M:%S", "%H:%M"):
                try:
                    return datetime.strptime(val.strip(), fmt).time()
                except Exception:
                    pass

        return None

    @staticmethod
    def resolve_open(o: Order) -> Optional[datetime]:
        return o.openedDate or o.createdDate

    @staticmethod
    def resolve_close(o: Order) -> Optional[datetime]:
        return o.closedDate or o.paidDate or o.modifiedDate or o.openedDate or o.createdDate

    @staticmethod
    def _num(val: Any, default: float = 0.0) -> float:
        if val is None or val == "":
            return float(default)
        try:
            return float(val)
        except Exception:
            return float(default)

    # ==========================================================
    # TIME BUCKET HELPERS
    # ==========================================================
    @staticmethod
    def floor_to_minutes(dt: datetime, m: int) -> datetime:
        discard = (dt.minute % m) * 60 + dt.second
        return dt - timedelta(seconds=discard, microseconds=dt.microsecond)

    @classmethod
    def bucket_label(cls, dt: datetime, minutes: int) -> Tuple[str, str]:
        b = cls.floor_to_minutes(dt, minutes)
        return b.strftime("%Y-%m-%d"), b.strftime("%H:%M")

    # ==========================================================
    # BRANCH RESOLUTION
    # ==========================================================
    def _resolve_branches(self, restaurant_guid: str) -> List[str]:
        rg = (restaurant_guid or "all").strip()

        if rg.lower() == "all":
            return list(self.restaurants.values())

        if rg in self.guid_to_name:  # direct guid
            return [rg]

        if rg in self.restaurants:  # name -> guid
            return [self.restaurants[rg]]

        raise ValueError("Unknown restaurant_guid")

    # ==========================================================
    # WHOLE DAY WINDOW MERGE (UNION)
    # ==========================================================
    def _merge_service_windows(
        self,
        svc_rows: List[RestaurantSchedule],
        cur_day: datetime,
        global_start: datetime,
        global_end: datetime,
    ) -> List[Tuple[datetime, datetime]]:
        windows: List[Tuple[datetime, datetime]] = []

        for s in svc_rows:
            ot = self.coerce_time(s.serviceOpenTime)
            ct = self.coerce_time(s.serviceCloseTime)
            if not ot or not ct:
                continue

            start = datetime.combine(cur_day.date(), ot)
            end = datetime.combine(cur_day.date(), ct)
            if end <= start:
                end += timedelta(days=1)

            start = max(start, global_start)
            end = min(end, global_end)
            if end > start:
                windows.append((start, end))

        if not windows:
            return []

        windows.sort(key=lambda x: x[0])

        merged: List[Tuple[datetime, datetime]] = []
        cs, ce = windows[0]
        for s, e in windows[1:]:
            if s <= ce:
                ce = max(ce, e)
            else:
                merged.append((cs, ce))
                cs, ce = s, e
        merged.append((cs, ce))
        return merged

    # ==========================================================
    # OUTPUT FORMATTERS
    # ==========================================================
    @staticmethod
    def _finalize_series_by_date(
        raw: Dict[str, Dict[str, Dict[str, float]]]
    ) -> Dict[str, Dict[str, Dict[str, float]]]:
        out: Dict[str, Dict[str, Dict[str, float]]] = {}
        for d in sorted(raw.keys()):
            times = raw[d]
            out[d] = {}
            for t in sorted(times.keys()):
                out[d][t] = {
                    "net_revenue": round(times[t].get("net_revenue", 0.0), 2),
                    "food_revenue": round(times[t].get("food_revenue", 0.0), 2),
                    "drinks_revenue": round(times[t].get("drinks_revenue", 0.0), 2),
                }
        return out

    def _format_services_block(
        self,
        services_map: Dict[str, Dict[str, Dict[str, Dict[str, float]]]],
        bucket_minutes: Optional[int],
    ) -> Dict[str, Any]:
        totals = {"net_revenue": 0.0, "food_revenue": 0.0, "drinks_revenue": 0.0}
        services_out: Dict[str, Any] = {}

        for svc in sorted(services_map.keys()):
            series_by_date = self._finalize_series_by_date(services_map[svc])

            svc_totals = {"net_revenue": 0.0, "food_revenue": 0.0, "drinks_revenue": 0.0}
            for _d, times in series_by_date.items():
                for _t, vals in times.items():
                    svc_totals["net_revenue"] += vals.get("net_revenue", 0.0)
                    svc_totals["food_revenue"] += vals.get("food_revenue", 0.0)
                    svc_totals["drinks_revenue"] += vals.get("drinks_revenue", 0.0)

            svc_totals = {k: round(v, 2) for k, v in svc_totals.items()}
            totals["net_revenue"] += svc_totals["net_revenue"]
            totals["food_revenue"] += svc_totals["food_revenue"]
            totals["drinks_revenue"] += svc_totals["drinks_revenue"]

            services_out[svc] = {
                "bucket_minutes": bucket_minutes,
                "totals": svc_totals,
                "series_by_date": series_by_date,
            }

        totals = {k: round(v, 2) for k, v in totals.items()}
        return {"totals": totals, "services": services_out}

    # ==========================================================
    # DATA LOADERS (NEW: load once)
    # ==========================================================
    def _load_schedules(
        self,
        branches: List[str],
    ) -> Dict[str, Dict[str, List[RestaurantSchedule]]]:
        schedules = defaultdict(lambda: defaultdict(list))

        sched_rows = (
            self.session.query(RestaurantSchedule)
            .filter(RestaurantSchedule.restaurantGuid.in_(branches))
            .all()
        )
        for s in sched_rows:
            key = (s.scheduleDay or "").strip()
            schedules[s.restaurantGuid][key].append(s)

        return schedules

    def _load_order_map(
        self,
        branches: List[str],
        start_int: int,
        end_int: int,
    ) -> Dict[str, Dict[str, Any]]:
        """
        Build: order_guid -> {
            "order": Order,
            "net_revenue": float,
            "food_revenue": float,
            "drinks_revenue": float
        }
        """
        q = (
            self.session.query(Order, Selection)
            .join(Selection, Selection.order_guid == Order.order_guid)
            .filter(
                Order.restaurant_guid.in_(branches),
                Order.businessDate >= start_int,
                Order.businessDate <= end_int,
            )
        )

        order_map: Dict[str, Dict[str, Any]] = {}

        for o, s in q.all():
            og = o.order_guid
            if not og:
                continue

            if og not in order_map:
                order_map[og] = {
                    "order": o,
                    "net_revenue": 0.0,
                    "food_revenue": 0.0,
                    "drinks_revenue": 0.0,
                }

            price = self._num(getattr(s, "price", None), 0.0)
            cat = (getattr(s, "category", None) or "").strip().lower()

            order_map[og]["net_revenue"] += price
            if cat == "food":
                order_map[og]["food_revenue"] += price
            elif cat in ("drink", "drinks"):
                order_map[og]["drinks_revenue"] += price

        return order_map

    # ==========================================================
    # CORE AGGREGATION (UPDATED: uses preloaded data)
    # ==========================================================
    def _aggregate_from_preloaded(
        self,
        order_map: Dict[str, Dict[str, Any]],
        schedules: Dict[str, Dict[str, List[RestaurantSchedule]]],
        start_clock: dtime,
        end_clock: dtime,
        bucket_minutes: Optional[int],
    ) -> Dict[str, Any]:
        """
        bucket_minutes None => day totals (time label "TOTAL")
        bucket_minutes 15/30/60 => time buckets, each order assigned ONCE per service per day

        Uses preloaded order_map and schedules (no DB calls).
        """

        per_restaurant: Dict[str, Dict[str, Dict[str, Dict[str, Dict[str, float]]]]] = defaultdict(
            lambda: defaultdict(
                lambda: defaultdict(
                    lambda: defaultdict(
                        lambda: {"net_revenue": 0.0, "food_revenue": 0.0, "drinks_revenue": 0.0}
                    )
                )
            )
        )
        combined: Dict[str, Dict[str, Dict[str, Dict[str, float]]]] = defaultdict(
            lambda: defaultdict(
                lambda: defaultdict(
                    lambda: {"net_revenue": 0.0, "food_revenue": 0.0, "drinks_revenue": 0.0}
                )
            )
        )

        days_seen: set[int] = set()

        for _og, payload in order_map.items():
            o: Order = payload["order"]
            net_rev = float(payload.get("net_revenue") or 0.0)
            food_rev = float(payload.get("food_revenue") or 0.0)
            drinks_rev = float(payload.get("drinks_revenue") or 0.0)

            if net_rev == 0 and food_rev == 0 and drinks_rev == 0:
                continue

            open_dt = self.resolve_open(o)
            close_dt = self.resolve_close(o)
            if not open_dt or not close_dt:
                continue
            if close_dt < open_dt:
                open_dt, close_dt = close_dt, open_dt

            cur_day = datetime.strptime(str(o.businessDate), "%Y%m%d")
            days_seen.add(o.businessDate)

            weekday_full = cur_day.strftime("%A")
            weekday_short = cur_day.strftime("%a")

            global_start = datetime.combine(cur_day.date(), start_clock)
            global_end = datetime.combine(cur_day.date(), end_clock)
            if global_end <= global_start:
                global_end += timedelta(days=1)

            rname = self.guid_to_name.get(o.restaurant_guid, o.restaurant_guid)
            date_str = cur_day.strftime("%Y-%m-%d")

            svc_rows = (
                schedules[o.restaurant_guid].get(weekday_full, [])
                + schedules[o.restaurant_guid].get(weekday_short, [])
                + schedules[o.restaurant_guid].get(weekday_short[:3], [])
            )
            if not svc_rows:
                continue

            # -------------------------
            # Per-service (count once)
            # -------------------------
            for srow in svc_rows:
                ot = self.coerce_time(srow.serviceOpenTime)
                ct = self.coerce_time(srow.serviceCloseTime)
                if not ot or not ct:
                    continue

                svc_start = datetime.combine(cur_day.date(), ot)
                svc_end = datetime.combine(cur_day.date(), ct)
                if svc_end <= svc_start:
                    svc_end += timedelta(days=1)

                win_start = max(svc_start, global_start)
                win_end = min(svc_end, global_end)
                if win_end <= win_start:
                    continue

                svc_name = (srow.serviceName or "Unknown").strip()

                if not (open_dt < win_end and close_dt >= win_start):
                    continue

                if bucket_minutes is None:
                    tlabel = "TOTAL"
                    per_restaurant[rname][svc_name][date_str][tlabel]["net_revenue"] += net_rev
                    per_restaurant[rname][svc_name][date_str][tlabel]["food_revenue"] += food_rev
                    per_restaurant[rname][svc_name][date_str][tlabel]["drinks_revenue"] += drinks_rev

                    combined[svc_name][date_str][tlabel]["net_revenue"] += net_rev
                    combined[svc_name][date_str][tlabel]["food_revenue"] += food_rev
                    combined[svc_name][date_str][tlabel]["drinks_revenue"] += drinks_rev
                else:
                    anchor = open_dt
                    if anchor < win_start:
                        anchor = win_start
                    if anchor >= win_end:
                        anchor = win_end - timedelta(seconds=1)

                    d_str, t_str = self.bucket_label(anchor, bucket_minutes)

                    per_restaurant[rname][svc_name][d_str][t_str]["net_revenue"] += net_rev
                    per_restaurant[rname][svc_name][d_str][t_str]["food_revenue"] += food_rev
                    per_restaurant[rname][svc_name][d_str][t_str]["drinks_revenue"] += drinks_rev

                    combined[svc_name][d_str][t_str]["net_revenue"] += net_rev
                    combined[svc_name][d_str][t_str]["food_revenue"] += food_rev
                    combined[svc_name][d_str][t_str]["drinks_revenue"] += drinks_rev

            # -------------------------
            # Whole Day (merged windows, count once)
            # -------------------------
            merged_windows = self._merge_service_windows(svc_rows, cur_day, global_start, global_end)
            if merged_windows:
                chosen_window: Optional[Tuple[datetime, datetime]] = None
                for w_start, w_end in merged_windows:
                    if open_dt < w_end and close_dt >= w_start:
                        chosen_window = (w_start, w_end)
                        break

                if chosen_window:
                    w_start, w_end = chosen_window

                    if bucket_minutes is None:
                        tlabel = "TOTAL"
                        per_restaurant[rname][self.WHOLE_DAY_SERVICE_NAME][date_str][tlabel]["net_revenue"] += net_rev
                        per_restaurant[rname][self.WHOLE_DAY_SERVICE_NAME][date_str][tlabel]["food_revenue"] += food_rev
                        per_restaurant[rname][self.WHOLE_DAY_SERVICE_NAME][date_str][tlabel]["drinks_revenue"] += drinks_rev

                        combined[self.WHOLE_DAY_SERVICE_NAME][date_str][tlabel]["net_revenue"] += net_rev
                        combined[self.WHOLE_DAY_SERVICE_NAME][date_str][tlabel]["food_revenue"] += food_rev
                        combined[self.WHOLE_DAY_SERVICE_NAME][date_str][tlabel]["drinks_revenue"] += drinks_rev
                    else:
                        anchor = open_dt
                        if anchor < w_start:
                            anchor = w_start
                        if anchor >= w_end:
                            anchor = w_end - timedelta(seconds=1)

                        d_str, t_str = self.bucket_label(anchor, bucket_minutes)

                        per_restaurant[rname][self.WHOLE_DAY_SERVICE_NAME][d_str][t_str]["net_revenue"] += net_rev
                        per_restaurant[rname][self.WHOLE_DAY_SERVICE_NAME][d_str][t_str]["food_revenue"] += food_rev
                        per_restaurant[rname][self.WHOLE_DAY_SERVICE_NAME][d_str][t_str]["drinks_revenue"] += drinks_rev

                        combined[self.WHOLE_DAY_SERVICE_NAME][d_str][t_str]["net_revenue"] += net_rev
                        combined[self.WHOLE_DAY_SERVICE_NAME][d_str][t_str]["food_revenue"] += food_rev
                        combined[self.WHOLE_DAY_SERVICE_NAME][d_str][t_str]["drinks_revenue"] += drinks_rev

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
    # PUBLIC RUNNER (UPDATED: preload once + parallel intervals)
    # ==========================================================
    def run(
        self,
        restaurant_guid: str,
        startdate: str,
        enddate: str,
        starttime: Optional[str] = None,
        endtime: Optional[str] = None,
    ) -> Dict[str, Any]:
        branches = self._resolve_branches(restaurant_guid)

        start_dt = self.parse_date(startdate)
        end_dt = self.parse_date(enddate)

        start_int = int(start_dt.strftime("%Y%m%d"))
        end_int = int(end_dt.strftime("%Y%m%d"))

        start_clock = self.parse_time(starttime, dtime(0, 0))
        end_clock = self.parse_time(endtime, dtime(23, 59, 59))

        # ✅ Load once
        schedules = self._load_schedules(branches)
        order_map = self._load_order_map(branches, start_int, end_int)

        # Intervals we want
        interval_specs: Dict[str, Optional[int]] = {
            "15m": 15,
            "30m": 30,
            "60m": 60,
            "day": None,
        }

        intervals: Dict[str, Any] = {}

        # ✅ Parallel compute intervals (CPU-only, safe)
        if ENABLE_PARALLEL:
            max_workers = max(1, min(DEFAULT_MAX_WORKERS, len(interval_specs)))
            with ThreadPoolExecutor(max_workers=max_workers) as ex:
                fut_map = {
                    ex.submit(
                        self._aggregate_from_preloaded,
                        order_map,
                        schedules,
                        start_clock,
                        end_clock,
                        bucket_minutes,
                    ): key
                    for key, bucket_minutes in interval_specs.items()
                }

                for fut in as_completed(fut_map):
                    key = fut_map[fut]
                    intervals[key] = fut.result()
        else:
            for key, bucket_minutes in interval_specs.items():
                intervals[key] = self._aggregate_from_preloaded(
                    order_map, schedules, start_clock, end_clock, bucket_minutes
                )

        # keep stable order like before
        intervals = {k: intervals[k] for k in ("15m", "30m", "60m", "day")}

        return {
            "status": "success",
            "range": {
                "restaurant_guid": restaurant_guid,
                "startdate": startdate,
                "enddate": enddate,
                "starttime": start_clock.strftime("%H:%M:%S"),
                "endtime": end_clock.strftime("%H:%M:%S"),
            },
            "summary": {
                "total_restaurants": len(branches),
                "total_days": intervals["day"]["days_count"],
                "orders_in_scope": len(order_map),
                "parallel_enabled": ENABLE_PARALLEL,
                "max_workers": int(max(1, min(DEFAULT_MAX_WORKERS, len(interval_specs)))),
            },
            "intervals": intervals,
        }