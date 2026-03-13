# app/services/table_turnover_time.py
from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, time as dtime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.models import Order, Selection, Check, RestaurantSchedule


# --------------------------------------------------------
# CONSTANTS
# --------------------------------------------------------

DATE_FMT = "%Y-%m-%d"

# Outlier rules (same pattern as your other timing services)
# - Remove whole order if:
#     * order.has_discounts == 1 OR order.has_modifiers == 1
#     * order.table_name / order.table contains any of these substrings (case-insensitive)
OUTLIER_TABLE_TERMS_SUBSTR = (
    "staff",
    "manager",
    "training",
    "fryer clean",
)

# Excluded selection groups (ops noise)
# - Remove selection if Selection.menuGroup OR Selection.itemGroup equals any of these (case-insensitive exact)
EXCLUDED_GROUPS = {
    "staff drinks",
    "staff food",
    "staff food (bm)",
    "manager table",
    "managers table",
    "manager's table",
    "training",
    "fryer clean",
}

WHOLE_DAY_SERVICE_NAME = "Whole Day"

# Sanity guard (NOT an outlier rule; protects broken timestamps)
MAX_REASONABLE_TURNOVER_MINUTES = 360.0  # 6h

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


class TableTurnoverTimeService:
    """
    Table Turnover Time metrics by service for a date range.

    ✅ Definition (per your instruction):
      table_turnover_time_minutes = (latest_check_closed - earliest_item_created) in minutes for that order

      Where:
        - earliest_item_created: earliest Selection.createdDate on the order AFTER selection outlier filtering
        - latest_check_closed: latest Check.closedDate for the order (must exist)

    ✅ Outlier removal:
      - Exclude WHOLE order if:
          * order.has_discounts == 1 OR order.has_modifiers == 1
          * order.table_name / order.table contains any OUTLIER_TABLE_TERMS_SUBSTR (substring, case-insensitive)
      - Exclude selection if:
          * selection.menuGroup OR selection.itemGroup in EXCLUDED_GROUPS (exact, case-insensitive)

    ✅ Bucketing / attribution:
      - Buckets (15m/30m/60m) are based on earliest_item_created (order start)
      - Service attribution uses earliest_item_created falling inside each service window
      - Whole Day uses UNION of all service windows (avoids overlaps)

    ✅ Output:
      - For each bucket: min / max / avg / count
      - Also totals per day using time key "TOTAL" (bucket_minutes=None)

    Notes:
      - Orders without a closed check are skipped (no latest_check_closed).
      - MAX_REASONABLE_TURNOVER_MINUTES is a sanity guard only.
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

        # Check join field detection (order_guid vs orderGuid)
        if hasattr(Check, "order_guid"):
            self.check_order_guid_col = Check.order_guid
        elif hasattr(Check, "orderGuid"):
            self.check_order_guid_col = getattr(Check, "orderGuid")
        else:
            raise AttributeError("Check model must have order_guid or orderGuid")

        # Check closed date field detection (closedDate vs closed_date)
        if hasattr(Check, "closedDate"):
            self.check_closed_col = Check.closedDate
        elif hasattr(Check, "closed_date"):
            self.check_closed_col = getattr(Check, "closed_date")
        else:
            raise AttributeError("Check model must have closedDate or closed_date")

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
    def _to_int(x: Any) -> int:
        if x is None:
            return 0
        if isinstance(x, int):
            return x
        if isinstance(x, Decimal):
            return int(x)
        try:
            return int(x)
        except Exception:
            return 0

    @staticmethod
    def diff_minutes(a: Optional[datetime], b: Optional[datetime]) -> Optional[float]:
        if not a or not b:
            return None
        return (b - a).total_seconds() / 60.0

    @staticmethod
    def _norm(s: Any) -> str:
        return (str(s) if s is not None else "").strip().lower()

    @classmethod
    def _selection_is_excluded(cls, menu_group: Any, item_group: Any) -> bool:
        mg = cls._norm(menu_group)
        ig = cls._norm(item_group)
        return mg in EXCLUDED_GROUPS or ig in EXCLUDED_GROUPS

    @classmethod
    def _order_is_outlier(cls, o: Order) -> bool:
        if int(getattr(o, "has_discounts", 0) or 0) == 1:
            return True
        if int(getattr(o, "has_modifiers", 0) or 0) == 1:
            return True

        tn = cls._norm(getattr(o, "table_name", None) or getattr(o, "table", None) or "")
        if tn:
            for term in OUTLIER_TABLE_TERMS_SUBSTR:
                if term in tn:
                    return True
        return False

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
                fin = TableTurnoverTimeService._finalize_stat(times[t])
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
                "table_turnover_time": {
                    "total_count": int(total_count),
                    "series_by_date": series,
                },
            }

        return {"services": services_out}

    # ==========================================================
    # ORDER-LEVEL TURNOVER TIME
    # ==========================================================
    def _earliest_item_created(self, selections: List[Any]) -> Optional[datetime]:
        earliest: Optional[datetime] = None
        for s in selections:
            created = getattr(s, "createdDate", None)
            if not created:
                continue
            if self._selection_is_excluded(getattr(s, "menuGroup", None), getattr(s, "itemGroup", None)):
                continue
            if earliest is None or created < earliest:
                earliest = created
        return earliest

    # ==========================================================
    # CORE AGGREGATION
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

        # Pull selections needed for earliest_item_created
        selections = (
            self.session.query(
                self.selection_order_guid_col.label("order_guid"),
                Selection.createdDate.label("createdDate"),
                Selection.menuGroup.label("menuGroup"),
                Selection.itemGroup.label("itemGroup"),
            )
            .filter(
                self.selection_order_guid_col.in_(order_ids),
                Selection.createdDate.isnot(None),
            )
            .all()
        )

        sels_by_order: Dict[str, List[Any]] = defaultdict(list)
        for s in selections:
            sels_by_order[str(getattr(s, "order_guid"))].append(s)

        # Pull checks needed for latest_check_closed
        checks = (
            self.session.query(
                self.check_order_guid_col.label("order_guid"),
                self.check_closed_col.label("closedDate"),
            )
            .filter(
                self.check_order_guid_col.in_(order_ids),
                self.check_closed_col.isnot(None),
            )
            .all()
        )

        latest_closed_by_order: Dict[str, datetime] = {}
        for c in checks:
            og = str(getattr(c, "order_guid"))
            cd = getattr(c, "closedDate", None)
            if not cd:
                continue
            prev = latest_closed_by_order.get(og)
            if prev is None or cd > prev:
                latest_closed_by_order[og] = cd

        for o in orders:
            if not o.businessDate:
                continue

            # OUTLIER ORDERS
            if self._order_is_outlier(o):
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

            earliest_created = self._earliest_item_created(these_sels)
            if not earliest_created:
                continue

            # requested clock window uses order start
            if earliest_created < global_start or earliest_created > global_end:
                continue

            latest_closed = latest_closed_by_order.get(str(o.order_guid))
            if not latest_closed:
                # must have a closed check to compute turnover
                continue

            turnover_mins = self.diff_minutes(earliest_created, latest_closed)
            if turnover_mins is None:
                continue
            if turnover_mins <= 0:
                continue
            if turnover_mins > float(MAX_REASONABLE_TURNOVER_MINUTES):
                continue

            date_str = cur_day.strftime("%Y-%m-%d")

            if bucket_minutes is None:
                d_str, t_str = date_str, "TOTAL"
            else:
                d_str, t_str = self.bucket_label(earliest_created, bucket_minutes)

            # Per-service (attribute by earliest_created)
            for svc_name, (ws, we) in svc_windows.items():
                if earliest_created < ws or earliest_created > we:
                    continue

                raw_stat = per_restaurant[rname][svc_name][d_str].get(t_str, {})
                self._push_stat(raw_stat, float(turnover_mins))
                per_restaurant[rname][svc_name][d_str][t_str] = raw_stat

                raw_stat2 = combined[svc_name][d_str].get(t_str, {})
                self._push_stat(raw_stat2, float(turnover_mins))
                combined[svc_name][d_str][t_str] = raw_stat2

            # Whole Day (union windows)
            in_whole = True if not whole_union else any(ws <= earliest_created <= we for ws, we in whole_union)
            if in_whole:
                raw_stat = per_restaurant[rname][WHOLE_DAY_SERVICE_NAME][d_str].get(t_str, {})
                self._push_stat(raw_stat, float(turnover_mins))
                per_restaurant[rname][WHOLE_DAY_SERVICE_NAME][d_str][t_str] = raw_stat

                raw_stat2 = combined[WHOLE_DAY_SERVICE_NAME][d_str].get(t_str, {})
                self._push_stat(raw_stat2, float(turnover_mins))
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
    ) -> Dict[str, Any]:
        branches = self._resolve_branches(restaurant_guid)

        start_dt = self.parse_date(startdate)
        end_dt = self.parse_date(enddate)

        start_int = int(start_dt.strftime("%Y%m%d"))
        end_int = int(end_dt.strftime("%Y%m%d"))

        start_clock = self.parse_time(starttime, dtime(0, 0))
        end_clock = self.parse_time(endtime, dtime(23, 59, 59))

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
                "outlier_rules": {
                    "order_has_discounts_eq_1": True,
                    "order_has_modifiers_eq_1": True,
                    "order_table_contains_any_substring": list(OUTLIER_TABLE_TERMS_SUBSTR),
                    "excluded_groups": sorted(list(EXCLUDED_GROUPS)),
                },
                "turnover_definition": "table_turnover_time_minutes = (latest_check_closed - earliest_item_created)",
                "sanity_max_turnover_minutes": float(MAX_REASONABLE_TURNOVER_MINUTES),
                "notes": [
                    "Orders without any closed check are skipped.",
                    "Bucketing + service attribution use earliest_item_created (after selection filtering).",
                ],
            },
            "intervals": intervals,
        }