# app/services/order_completion_time.py
from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, time as dtime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.models import Order, Selection, RestaurantSchedule


# --------------------------------------------------------
# CONSTANTS
# --------------------------------------------------------

DATE_FMT = "%Y-%m-%d"

# Skip broken / extreme orders (per your rule)
MAX_ORDER_COMPLETION_MINUTES = 150.0

WHOLE_DAY_SERVICE_NAME = "Whole Day"

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


class OrderCompletionTimeService:
    """
    Order Completion Time metrics by service.

    Definition (per order):
      order_completion_time_minutes =
        (latest_item_modifiedDate - earliest_item_createdDate) in minutes

    Rules:
      - Uses ALL selections on the order (no category filter)
      - Requires at least one selection with createdDate AND modifiedDate
      - Skips orders where:
          * completion <= 0
          * completion > MAX_ORDER_COMPLETION_MINUTES (150 minutes)

    Services:
      - RestaurantSchedule service windows by weekday
      - Service windows are merged by serviceName (min open, max close)
      - Whole Day uses UNION of all service windows (avoids overlaps)

    Intervals:
      - 15m / 30m / 60m buckets (bucketed by earliest_item_createdDate)
      - day totals: bucket_minutes=None -> time key "TOTAL"

    Output stats (per bucket):
      - min / max / avg / count / total
    """

    # ==========================================================
    # INIT
    # ==========================================================
    def __init__(self, session: Session):
        self.session = session

        raw = os.getenv("RESTAURANTS", "{}")
        try:
            restaurants: Dict[str, str] = json.loads(raw) if raw else {}
        except Exception:
            restaurants = {}

        # Normalize to name -> guid
        if restaurants:
            keys = list(restaurants.keys())
            vals = list(restaurants.values())
            keys_are_guids = sum(1 for x in keys if self._looks_like_guid(x)) >= max(1, len(keys) // 2)
            vals_are_guids = sum(1 for x in vals if self._looks_like_guid(x)) >= max(1, len(vals) // 2)
            if keys_are_guids and not vals_are_guids:
                restaurants = {str(v): str(k) for k, v in restaurants.items()}

        self.restaurants: Dict[str, str] = restaurants  # name -> guid
        self.guid_to_name: Dict[str, str] = {v: k for k, v in self.restaurants.items()}

        # Selection join field detection (order_guid vs orderGuid)
        if hasattr(Selection, "order_guid"):
            self.selection_order_guid_col = Selection.order_guid
        elif hasattr(Selection, "orderGuid"):
            self.selection_order_guid_col = getattr(Selection, "orderGuid")
        else:
            raise AttributeError("Selection model must have order_guid or orderGuid")

    # ==========================================================
    # BASIC HELPERS
    # ==========================================================
    @staticmethod
    def _looks_like_guid(s: Any) -> bool:
        if s is None:
            return False
        return bool(_UUID_RE.match(str(s).strip()))

    @staticmethod
    def parse_date(s: str) -> datetime:
        return datetime.strptime(s, DATE_FMT)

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
    def _to_float(x: Any) -> float:
        if x is None:
            return 0.0
        if isinstance(x, float):
            return x
        if isinstance(x, int):
            return float(x)
        if isinstance(x, Decimal):
            return float(x)
        try:
            return float(x)
        except Exception:
            return 0.0

    @staticmethod
    def diff_minutes(a: Optional[datetime], b: Optional[datetime]) -> Optional[float]:
        if not a or not b:
            return None
        return (b - a).total_seconds() / 60.0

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
            return [str(g) for g in self.restaurants.values()]

        if rg in self.guid_to_name:  # direct guid
            return [rg]

        if rg in self.restaurants:  # name -> guid
            return [str(self.restaurants[rg])]

        raise ValueError("Unknown restaurant_guid")

    # ==========================================================
    # SCHEDULE HELPERS
    # ==========================================================
    @staticmethod
    def _coerce_time(val: Any) -> Optional[dtime]:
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

    def _load_schedules_for_branches(self, branches: List[str]) -> List[RestaurantSchedule]:
        return (
            self.session.query(RestaurantSchedule)
            .filter(RestaurantSchedule.restaurantGuid.in_(branches))
            .all()
        )

    @staticmethod
    def _weekday_keys(cur_day: datetime) -> List[str]:
        weekday_full = cur_day.strftime("%A")   # Monday
        weekday_short = cur_day.strftime("%a")  # Mon
        return [weekday_full, weekday_short, weekday_short[:3]]

    @classmethod
    def _merge_by_service_name(
        cls,
        svc_rows: List[RestaurantSchedule],
        cur_day: datetime,
        global_start: datetime,
        global_end: datetime,
    ) -> Dict[str, Tuple[datetime, datetime]]:
        by_name: Dict[str, Dict[str, Any]] = {}
        for s in svc_rows:
            ot = cls._coerce_time(s.serviceOpenTime)
            ct = cls._coerce_time(s.serviceCloseTime)
            if not ot or not ct:
                continue

            name = (s.serviceName or "Unknown").strip() or "Unknown"
            if name not in by_name:
                by_name[name] = {"open": ot, "close": ct}
            else:
                by_name[name]["open"] = min(by_name[name]["open"], ot)
                by_name[name]["close"] = max(by_name[name]["close"], ct)

        out: Dict[str, Tuple[datetime, datetime]] = {}
        for name, t in by_name.items():
            start = datetime.combine(cur_day.date(), t["open"])
            end = datetime.combine(cur_day.date(), t["close"])
            if end <= start:
                end += timedelta(days=1)

            start = max(start, global_start)
            end = min(end, global_end)
            if end > start:
                out[name] = (start, end)

        return out

    @classmethod
    def _merge_service_windows_union(
        cls,
        svc_rows: List[RestaurantSchedule],
        cur_day: datetime,
        global_start: datetime,
        global_end: datetime,
    ) -> List[Tuple[datetime, datetime]]:
        windows: List[Tuple[datetime, datetime]] = []
        for s in svc_rows:
            ot = cls._coerce_time(s.serviceOpenTime)
            ct = cls._coerce_time(s.serviceCloseTime)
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
    # RUNNING STATS
    # ==========================================================
    @staticmethod
    def _push_stat(raw: Dict[str, float], val: float) -> None:
        if not raw:
            raw["min"] = val
            raw["max"] = val
            raw["count"] = 1.0
            raw["total"] = val
            return
        raw["min"] = min(raw["min"], val)
        raw["max"] = max(raw["max"], val)
        raw["count"] += 1.0
        raw["total"] += val

    @staticmethod
    def _finalize_stat(raw: Dict[str, float]) -> Optional[Dict[str, Any]]:
        if not raw:
            return None
        cnt = float(raw.get("count", 0.0) or 0.0)
        tot = float(raw.get("total", 0.0) or 0.0)
        mn = float(raw.get("min", 0.0) or 0.0)
        mx = float(raw.get("max", 0.0) or 0.0)
        avg = (tot / cnt) if cnt else 0.0
        return {
            "min": round(mn, 2),
            "max": round(mx, 2),
            "avg": round(avg, 2),
            "count": int(round(cnt, 0)),
            "total": round(tot, 2),
        }

    # ==========================================================
    # OUTPUT FORMATTERS
    # ==========================================================
    @staticmethod
    def _finalize_series_by_date_stats(
        raw: Dict[str, Dict[str, Dict[str, float]]]
    ) -> Dict[str, Dict[str, Dict[str, Any]]]:
        out: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for d in sorted(raw.keys()):
            out[d] = {}
            times = raw[d]
            for t in sorted(times.keys()):
                fin = OrderCompletionTimeService._finalize_stat(times[t])
                if fin:
                    out[d][t] = fin
        return out

    def _format_services_block(
        self,
        services_map: Dict[str, Dict[str, Dict[str, Dict[str, float]]]],
        bucket_minutes: Optional[int],
    ) -> Dict[str, Any]:
        services_out: Dict[str, Any] = {}

        for svc in sorted(services_map.keys()):
            series = self._finalize_series_by_date_stats(services_map[svc])

            total_count = 0
            for _d, times in series.items():
                for _t, s in times.items():
                    total_count += int(s.get("count", 0) or 0)

            services_out[svc] = {
                "bucket_minutes": bucket_minutes,
                "order_completion": {
                    "total_count": int(total_count),
                    "series_by_date": series,
                },
            }

        return {"services": services_out}

    # ==========================================================
    # CORE AGGREGATION (ORDER-LEVEL COMPLETION)
    # ==========================================================
    def _aggregate(
        self,
        branches: List[str],
        start_int: int,
        end_int: int,
        start_clock: dtime,
        end_clock: dtime,
        bucket_minutes: Optional[int],
    ) -> Dict[str, Any]:
        schedules: Dict[str, Dict[str, List[RestaurantSchedule]]] = defaultdict(lambda: defaultdict(list))
        for s in self._load_schedules_for_branches(branches):
            key = (s.scheduleDay or "").strip()
            schedules[str(s.restaurantGuid)][key].append(s)

        orders = (
            self.session.query(Order)
            .filter(
                Order.restaurant_guid.in_(branches),
                Order.businessDate >= start_int,
                Order.businessDate <= end_int,
            )
            .all()
        )

        per_restaurant: Dict[str, Dict[str, Dict[str, Dict[str, float]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(lambda: defaultdict(dict)))
        )
        combined: Dict[str, Dict[str, Dict[str, float]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(dict))
        )

        days_seen: set[int] = set()

        order_ids = [o.order_guid for o in orders if getattr(o, "order_guid", None)]
        if not order_ids:
            return {
                "days_count": 0,
                "combined": self._format_services_block({}, bucket_minutes),
                "restaurants": {},
            }

        # Pull minimal columns needed to compute earliest created + latest modified per order
        selections = (
            self.session.query(
                self.selection_order_guid_col.label("order_guid"),
                Selection.createdDate.label("createdDate"),
                Selection.modifiedDate.label("modifiedDate"),
            )
            .filter(
                self.selection_order_guid_col.in_(order_ids),
                Selection.createdDate.isnot(None),
                Selection.modifiedDate.isnot(None),
            )
            .all()
        )

        sels_by_order: Dict[str, List[Any]] = defaultdict(list)
        for s in selections:
            sels_by_order[str(getattr(s, "order_guid"))].append(s)

        for o in orders:
            if not o.businessDate:
                continue

            cur_day = datetime.strptime(str(o.businessDate), "%Y%m%d")
            days_seen.add(o.businessDate)

            global_start = datetime.combine(cur_day.date(), start_clock)
            global_end = datetime.combine(cur_day.date(), end_clock)
            if global_end <= global_start:
                global_end += timedelta(days=1)

            rname = self.guid_to_name.get(o.restaurant_guid, o.restaurant_guid)

            svc_rows: List[RestaurantSchedule] = []
            for k in self._weekday_keys(cur_day):
                svc_rows += schedules[str(o.restaurant_guid)].get(k, [])
            if not svc_rows:
                continue

            svc_windows = self._merge_by_service_name(svc_rows, cur_day, global_start, global_end)
            whole_union = self._merge_service_windows_union(svc_rows, cur_day, global_start, global_end)

            these_sels = sels_by_order.get(str(o.order_guid), [])
            if not these_sels:
                continue

            # Compute earliest created + latest modified (order-level)
            earliest_created: Optional[datetime] = None
            latest_modified: Optional[datetime] = None

            for s in these_sels:
                c = getattr(s, "createdDate", None)
                m = getattr(s, "modifiedDate", None)
                if not c or not m:
                    continue
                if earliest_created is None or c < earliest_created:
                    earliest_created = c
                if latest_modified is None or m > latest_modified:
                    latest_modified = m

            if not earliest_created or not latest_modified:
                continue

            # respect requested clock window using earliest created time (anchor)
            if earliest_created < global_start or earliest_created > global_end:
                continue

            completion = self.diff_minutes(earliest_created, latest_modified)
            if completion is None:
                continue
            if completion <= 0:
                continue
            if float(completion) > float(MAX_ORDER_COMPLETION_MINUTES):
                continue

            date_str = cur_day.strftime("%Y-%m-%d")

            if bucket_minutes is None:
                d_str, t_str = date_str, "TOTAL"
            else:
                d_str, t_str = self.bucket_label(earliest_created, bucket_minutes)

            # Per-service: assign using anchor (earliest created)
            for svc_name, (ws, we) in svc_windows.items():
                if earliest_created < ws or earliest_created > we:
                    continue

                raw_stat = per_restaurant[rname][svc_name][d_str].get(t_str, {})
                self._push_stat(raw_stat, float(completion))
                per_restaurant[rname][svc_name][d_str][t_str] = raw_stat

                raw_stat2 = combined[svc_name][d_str].get(t_str, {})
                self._push_stat(raw_stat2, float(completion))
                combined[svc_name][d_str][t_str] = raw_stat2

            # Whole Day (union windows)
            in_whole = True if not whole_union else any(ws <= earliest_created <= we for ws, we in whole_union)
            if in_whole:
                raw_stat = per_restaurant[rname][WHOLE_DAY_SERVICE_NAME][d_str].get(t_str, {})
                self._push_stat(raw_stat, float(completion))
                per_restaurant[rname][WHOLE_DAY_SERVICE_NAME][d_str][t_str] = raw_stat

                raw_stat2 = combined[WHOLE_DAY_SERVICE_NAME][d_str].get(t_str, {})
                self._push_stat(raw_stat2, float(completion))
                combined[WHOLE_DAY_SERVICE_NAME][d_str][t_str] = raw_stat2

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
        max_completion_minutes: Optional[float] = None,
    ) -> Dict[str, Any]:
        branches = self._resolve_branches(restaurant_guid)

        start_dt = self.parse_date(startdate)
        end_dt = self.parse_date(enddate)

        start_int = int(start_dt.strftime("%Y%m%d"))
        end_int = int(end_dt.strftime("%Y%m%d"))

        start_clock = self.parse_time(starttime, dtime(0, 0))
        end_clock = self.parse_time(endtime, dtime(23, 59, 59))

        max_cap = float(max_completion_minutes) if max_completion_minutes is not None else float(MAX_ORDER_COMPLETION_MINUTES)

        intervals = {
            "15m": self._aggregate(branches, start_int, end_int, start_clock, end_clock, 15),
            "30m": self._aggregate(branches, start_int, end_int, start_clock, end_clock, 30),
            "60m": self._aggregate(branches, start_int, end_int, start_clock, end_clock, 60),
            "day": self._aggregate(branches, start_int, end_int, start_clock, end_clock, None),
        }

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
                "definition": "order_completion_time_minutes = (latest_item_modifiedDate - earliest_item_createdDate) per order",
                "skip_rules": {
                    "completion_minutes_le_0": True,
                    "completion_minutes_gt_cap": max_cap,
                },
                "bucketing_anchor": "earliest_item_createdDate",
            },
            "intervals": intervals,
        }