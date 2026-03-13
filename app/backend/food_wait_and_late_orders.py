# app/services/food_waittime.py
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

# Food-only category value stored in DB
FOOD_CAT = "food"

# “Late” definition (used for appended late-orders block)
LATE_THRESHOLD_MINUTES = 15.0

# NEW: hard cutoff for valid food wait times
MAX_WAIT_MINUTES = 40.0

# OUTLIER TERMS (ground rules)
# - If order.table_name OR order.table contains ANY of these -> outlier order
# - If selection.menuGroup OR selection.itemGroup equals any of these -> excluded selection
OUTLIER_TERMS = {
    "staff drinks",
    "staff food",
    "staff food (bm)",
    "manager table",
    "managers table",
    "manager's table",
    "training",
    "fryer clean",
}

WHOLE_DAY_SERVICE_NAME = "Whole Day"  # used only for waittime windows
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


class FoodWaitTimeService:
    """
    Food wait time metrics by service using Selection.category == 'food'.

    ✅ Ground rules enforced (for BOTH waittime + appended late-orders):
      - Remove outlier orders if:
          * order.has_discounts == 1
          * order.table_name / order.table contains any term in OUTLIER_TERMS (case-insensitive substring)
      - NOTE: has_modifiers is NO LONGER used as an exclusion rule
      - Remove outlier selections if:
          * selection.menuGroup OR selection.itemGroup is in OUTLIER_TERMS (case-insensitive exact)
      - Waittime per order is based on FIRST food selection on the table:
          * choose the selection with the earliest modifiedDate (after filters)
          * wait_minutes = modifiedDate - createdDate
          * valid only when 0 < wait_minutes <= MAX_WAIT_MINUTES
      - Waittime bucketing uses FIRST item createdDate (15m/30m/60m) and daily TOTAL

    Services:
      - RestaurantSchedule service windows by weekday
      - Service windows are merged by serviceName (min open, max close)
      - Whole Day uses UNION of all service windows (for waittime output only)

    Late orders (appended at the end of response):
      - Computed ONCE for the full requested range (not per 15m/30m/60m/day)
      - Returns ALL late orders above threshold
      - Uses the same FIRST-item waittime logic as waittime
      - Applies the same 40-minute cutoff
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
        return mg in OUTLIER_TERMS or ig in OUTLIER_TERMS

    @classmethod
    def _order_is_outlier(cls, o: Order) -> bool:
        # keep discounts exclusion
        if int(getattr(o, "has_discounts", 0) or 0) == 1:
            return True

        # IMPORTANT: has_modifiers is no longer an exclusion rule

        tn = cls._norm(getattr(o, "table_name", None) or getattr(o, "table", None) or "")
        if tn:
            for term in OUTLIER_TERMS:
                if term in tn:
                    return True
        return False

    # ==========================================================
    # FIRST-ITEM (ORDER-LEVEL) WAITTIME
    # ==========================================================
    def _first_food_item_and_wait(self, selections: List[Any]) -> Tuple[Optional[Any], Optional[float]]:
        """
        From all selections on the order:
          - keep only category == FOOD_CAT (case-insensitive exact)
          - drop excluded groups (menuGroup/itemGroup in OUTLIER_TERMS)
          - pick earliest modifiedDate
          - wait = modifiedDate - createdDate (minutes)
          - valid only if 0 < wait <= MAX_WAIT_MINUTES
        """
        first_item = None
        first_mod: Optional[datetime] = None

        for s in selections:
            created = getattr(s, "createdDate", None)
            modified = getattr(s, "modifiedDate", None)
            if not created or not modified:
                continue

            if self._selection_is_excluded(getattr(s, "menuGroup", None), getattr(s, "itemGroup", None)):
                continue

            cat = self._norm(getattr(s, "category", None))
            if cat != FOOD_CAT:
                continue

            if first_mod is None or modified < first_mod:
                first_mod = modified
                first_item = s

        if not first_item:
            return None, None

        w = self.diff_minutes(getattr(first_item, "createdDate", None), getattr(first_item, "modifiedDate", None))
        if w is None:
            return first_item, None

        # only positive and within cutoff
        if w <= 0 or w > float(MAX_WAIT_MINUTES):
            return first_item, None

        return first_item, float(w)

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

        if rg in self.guid_to_name:
            return [rg]

        if rg in self.restaurants:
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
        weekday_full = cur_day.strftime("%A")
        weekday_short = cur_day.strftime("%a")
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
    def _push_stat(raw: Dict[str, float], wait_val: float) -> None:
        if not raw:
            raw["min"] = wait_val
            raw["max"] = wait_val
            raw["count"] = 1.0
            raw["total"] = wait_val
            return
        raw["min"] = min(raw["min"], wait_val)
        raw["max"] = max(raw["max"], wait_val)
        raw["count"] += 1.0
        raw["total"] += wait_val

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
                fin = FoodWaitTimeService._finalize_stat(times[t])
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
                "food_wait": {
                    "total_count": int(total_count),
                    "series_by_date": series,
                },
            }

        return {"services": services_out}

    # ==========================================================
    # LATE ORDERS (APPENDED BLOCK) HELPERS
    # ==========================================================
    @staticmethod
    def _fmt_dt(dt: Optional[datetime]) -> Optional[str]:
        return dt.isoformat() if dt else None

    def _build_order_detail(
        self,
        o: Order,
        first_item: Any,
        wait_minutes: float,
    ) -> Dict[str, Any]:
        table_name = getattr(o, "table_name", None) or getattr(o, "table", None)
        service_name = getattr(o, "restaurantService", None) or getattr(o, "restaurantServiceName", None)

        return {
            "order_guid": getattr(o, "order_guid", None),
            "openedDate": self._fmt_dt(getattr(o, "openedDate", None)),
            "createdDate": self._fmt_dt(getattr(o, "createdDate", None)),
            "closedDate": self._fmt_dt(getattr(o, "closedDate", None)),
            "paidDate": self._fmt_dt(getattr(o, "paidDate", None)),
            "businessDate": getattr(o, "businessDate", None),
            "businessDay": getattr(o, "businessDay", None),
            "restaurantService": service_name,
            "table": table_name,
            "first_item": {
                "selection_guid": getattr(first_item, "selection_guid", None),
                "displayName": getattr(first_item, "displayName", None),
                "category": getattr(first_item, "category", None),
                "menuGroup": getattr(first_item, "menuGroup", None),
                "itemGroup": getattr(first_item, "itemGroup", None),
                "createdDate": self._fmt_dt(getattr(first_item, "createdDate", None)),
                "modifiedDate": self._fmt_dt(getattr(first_item, "modifiedDate", None)),
            },
            "wait_minutes": round(float(wait_minutes), 4),
        }

    @staticmethod
    def _init_late_service_block(
        open_time: Optional[str],
        close_time: Optional[str],
        late_threshold_minutes: float,
    ) -> Dict[str, Any]:
        return {
            "serviceOpenTime": open_time,
            "serviceCloseTime": close_time,
            "late_threshold_minutes": float(late_threshold_minutes),
            "counts": {
                "total_orders": 0,
                "late_orders": 0,
                "late_pct": 0.0,
            },
            "food_wait": {"late_avg_minutes": None},
            "_late_wait_total": 0.0,
            "_late_wait_count": 0,
        }

    @staticmethod
    def _finalize_late_service_block(block: Dict[str, Any]) -> None:
        total_orders = int((block.get("counts") or {}).get("total_orders", 0))
        late_orders = int((block.get("counts") or {}).get("late_orders", 0))
        block["counts"]["late_pct"] = round((late_orders / total_orders) * 100.0, 2) if total_orders else 0.0

        if int(block.get("_late_wait_count", 0) or 0) > 0:
            block["food_wait"]["late_avg_minutes"] = round(
                float(block["_late_wait_total"]) / float(block["_late_wait_count"]), 4
            )
        else:
            block["food_wait"]["late_avg_minutes"] = None

        block.pop("_late_wait_total", None)
        block.pop("_late_wait_count", None)

    def _pick_single_service_for_order(
        self,
        order_obj: Order,
        first_created: datetime,
        svc_windows: Dict[str, Tuple[datetime, datetime]],
    ) -> Optional[Tuple[str, datetime, datetime]]:
        """
        Choose exactly ONE service for the order to avoid summary/count distortion.

        Priority:
          1. order.restaurantService if it matches a valid window containing first_created
          2. otherwise earliest opening matching window
        """
        matches: List[Tuple[str, datetime, datetime]] = []
        for svc_name, (ws, we) in svc_windows.items():
            if ws <= first_created <= we:
                matches.append((svc_name, ws, we))

        if not matches:
            return None

        order_service = (
            getattr(order_obj, "restaurantService", None)
            or getattr(order_obj, "restaurantServiceName", None)
            or ""
        ).strip()

        if order_service:
            for svc_name, ws, we in matches:
                if svc_name.strip().lower() == order_service.lower():
                    return (svc_name, ws, we)

        matches.sort(key=lambda x: (x[1], x[0].lower()))
        return matches[0]

    # ==========================================================
    # CORE AGGREGATION (WAITTIME) - ORDER LEVEL (FIRST ITEM)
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

        selections = (
            self.session.query(
                self.selection_order_guid_col.label("order_guid"),
                Selection.createdDate.label("createdDate"),
                Selection.modifiedDate.label("modifiedDate"),
                Selection.menuGroup.label("menuGroup"),
                Selection.itemGroup.label("itemGroup"),
                Selection.category.label("category"),
                Selection.displayName.label("displayName"),
                Selection.selection_guid.label("selection_guid"),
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

            first_item, w = self._first_food_item_and_wait(these_sels)
            if not first_item or w is None:
                continue

            created = getattr(first_item, "createdDate", None)
            if not created:
                continue

            if created < global_start or created > global_end:
                continue

            date_str = cur_day.strftime("%Y-%m-%d")

            if bucket_minutes is None:
                d_str, t_str = date_str, "TOTAL"
            else:
                d_str, t_str = self.bucket_label(created, bucket_minutes)

            chosen_service = self._pick_single_service_for_order(o, created, svc_windows)
            if chosen_service is not None:
                svc_name, _ws, _we = chosen_service

                raw_stat = per_restaurant[rname][svc_name][d_str].get(t_str, {})
                self._push_stat(raw_stat, float(w))
                per_restaurant[rname][svc_name][d_str][t_str] = raw_stat

                raw_stat2 = combined[svc_name][d_str].get(t_str, {})
                self._push_stat(raw_stat2, float(w))
                combined[svc_name][d_str][t_str] = raw_stat2

            in_whole = True if not whole_union else any(ws <= created <= we for ws, we in whole_union)
            if in_whole:
                raw_stat = per_restaurant[rname][WHOLE_DAY_SERVICE_NAME][d_str].get(t_str, {})
                self._push_stat(raw_stat, float(w))
                per_restaurant[rname][WHOLE_DAY_SERVICE_NAME][d_str][t_str] = raw_stat

                raw_stat2 = combined[WHOLE_DAY_SERVICE_NAME][d_str].get(t_str, {})
                self._push_stat(raw_stat2, float(w))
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
    # APPENDED LATE ORDERS (FULL RANGE ONLY, CONSISTENT LOGIC)
    # ==========================================================
    def _aggregate_late_orders_full_range(
        self,
        branches: List[str],
        start_int: int,
        end_int: int,
        start_clock: dtime,
        end_clock: dtime,
        late_threshold_minutes: float,
    ) -> Dict[str, Any]:
        """
        Computes late orders ONCE for the full requested range:
          - same outlier rules + same FIRST-item wait logic
          - counts by service
          - returns ALL late orders (wait > threshold)
          - no Whole Day in output
          - applies MAX_WAIT_MINUTES cutoff
        """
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

        order_ids = [o.order_guid for o in orders if getattr(o, "order_guid", None)]
        if not order_ids:
            return {
                "params": {
                    "late_threshold_minutes": float(late_threshold_minutes),
                    "category": FOOD_CAT,
                    "week_definition": None,
                    "whole_day_included": False,
                    "cutoff_minutes": float(MAX_WAIT_MINUTES),
                },
                "summary": {"total_orders": 0, "late_orders": 0, "late_pct": 0.0},
                "restaurants": {},
                "combined": {
                    "restaurant_guid": "ALL",
                    "summary": {"total_orders": 0, "late_orders": 0, "late_pct": 0.0},
                    "by_service": {},
                    "late_details_all": [],
                },
            }

        selections = (
            self.session.query(
                self.selection_order_guid_col.label("order_guid"),
                Selection.createdDate.label("createdDate"),
                Selection.modifiedDate.label("modifiedDate"),
                Selection.menuGroup.label("menuGroup"),
                Selection.itemGroup.label("itemGroup"),
                Selection.category.label("category"),
                Selection.displayName.label("displayName"),
                Selection.selection_guid.label("selection_guid"),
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

        per_rest: Dict[str, Any] = {}
        combined_by_service: Dict[str, Any] = {}
        combined_late_details: List[Dict[str, Any]] = []

        combined_total_orders = 0
        combined_late_orders = 0

        for guid in branches:
            rname = self.guid_to_name.get(guid, guid)
            per_rest[rname] = {
                "restaurant_guid": guid,
                "summary": {"total_orders": 0, "late_orders": 0, "late_pct": 0.0},
                "by_service": {},
                "late_details_all": [],
            }

        for o in orders:
            if not o.businessDate:
                continue

            if self._order_is_outlier(o):
                continue

            cur_day = datetime.strptime(str(o.businessDate), "%Y%m%d")
            global_start = datetime.combine(cur_day.date(), start_clock)
            global_end = datetime.combine(cur_day.date(), end_clock)
            if global_end <= global_start:
                global_end += timedelta(days=1)

            svc_rows: List[RestaurantSchedule] = []
            for k in self._weekday_keys(cur_day):
                svc_rows += schedules[str(o.restaurant_guid)].get(k, [])
            if not svc_rows:
                continue

            svc_windows = self._merge_by_service_name(svc_rows, cur_day, global_start, global_end)

            these_sels = sels_by_order.get(str(o.order_guid), [])
            if not these_sels:
                continue

            first_item, w = self._first_food_item_and_wait(these_sels)
            if not first_item or w is None:
                continue

            first_created = getattr(first_item, "createdDate", None)
            if not first_created:
                continue

            if first_created < global_start or first_created > global_end:
                continue

            chosen_service = self._pick_single_service_for_order(o, first_created, svc_windows)
            if chosen_service is None:
                continue

            svc_name, ws, we = chosen_service

            rname = self.guid_to_name.get(o.restaurant_guid, o.restaurant_guid)
            rest_block = per_rest.setdefault(
                rname,
                {
                    "restaurant_guid": o.restaurant_guid,
                    "summary": {"total_orders": 0, "late_orders": 0, "late_pct": 0.0},
                    "by_service": {},
                    "late_details_all": [],
                },
            )

            is_late = float(w) > float(late_threshold_minutes)

            if svc_name not in rest_block["by_service"]:
                rest_block["by_service"][svc_name] = self._init_late_service_block(
                    open_time=ws.time().strftime("%H:%M:%S"),
                    close_time=we.time().strftime("%H:%M:%S"),
                    late_threshold_minutes=float(late_threshold_minutes),
                )

            if svc_name not in combined_by_service:
                combined_by_service[svc_name] = self._init_late_service_block(
                    open_time=ws.time().strftime("%H:%M:%S"),
                    close_time=we.time().strftime("%H:%M:%S"),
                    late_threshold_minutes=float(late_threshold_minutes),
                )

            rest_block["by_service"][svc_name]["counts"]["total_orders"] += 1
            combined_by_service[svc_name]["counts"]["total_orders"] += 1

            rest_block["summary"]["total_orders"] += 1
            combined_total_orders += 1

            if is_late:
                rest_block["by_service"][svc_name]["counts"]["late_orders"] += 1
                rest_block["by_service"][svc_name]["_late_wait_total"] += float(w)
                rest_block["by_service"][svc_name]["_late_wait_count"] += 1

                combined_by_service[svc_name]["counts"]["late_orders"] += 1
                combined_by_service[svc_name]["_late_wait_total"] += float(w)
                combined_by_service[svc_name]["_late_wait_count"] += 1

                rest_block["summary"]["late_orders"] += 1
                combined_late_orders += 1

                detail = self._build_order_detail(o, first_item, float(w))
                rest_block["late_details_all"].append(detail)
                combined_late_details.append(detail)

        for rname, rb in per_rest.items():
            for svc_name, svc_block in (rb.get("by_service") or {}).items():
                self._finalize_late_service_block(svc_block)

            total_orders = int(rb["summary"].get("total_orders", 0) or 0)
            late_orders = int(rb["summary"].get("late_orders", 0) or 0)
            rb["summary"]["late_pct"] = round((late_orders / total_orders) * 100.0, 2) if total_orders else 0.0

        for svc_name, svc_block in combined_by_service.items():
            self._finalize_late_service_block(svc_block)

        combined_block = {
            "restaurant_guid": "ALL",
            "summary": {
                "total_orders": int(combined_total_orders),
                "late_orders": int(combined_late_orders),
                "late_pct": round((combined_late_orders / combined_total_orders) * 100.0, 2)
                if combined_total_orders else 0.0,
            },
            "by_service": dict(sorted(combined_by_service.items(), key=lambda x: x[0])),
            "late_details_all": combined_late_details,
        }

        return {
            "params": {
                "late_threshold_minutes": float(late_threshold_minutes),
                "category": FOOD_CAT,
                "whole_day_included": False,
                "cutoff_minutes": float(MAX_WAIT_MINUTES),
                "note": "Late orders are computed once for the full requested range using the same FIRST-item logic as waittime.",
            },
            "summary": combined_block["summary"],
            "restaurants": {k: per_rest[k] for k in sorted(per_rest.keys())},
            "combined": combined_block,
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
        late_threshold_minutes: Optional[float] = None,
    ) -> Dict[str, Any]:
        branches = self._resolve_branches(restaurant_guid)

        start_dt = self.parse_date(startdate)
        end_dt = self.parse_date(enddate)

        start_int = int(start_dt.strftime("%Y%m%d"))
        end_int = int(end_dt.strftime("%Y%m%d"))

        start_clock = self.parse_time(starttime, dtime(0, 0))
        end_clock = self.parse_time(endtime, dtime(23, 59, 59))

        late_thr = float(late_threshold_minutes) if late_threshold_minutes is not None else float(LATE_THRESHOLD_MINUTES)

        intervals = {
            "15m": self._aggregate(branches, start_int, end_int, start_clock, end_clock, 15),
            "30m": self._aggregate(branches, start_int, end_int, start_clock, end_clock, 30),
            "60m": self._aggregate(branches, start_int, end_int, start_clock, end_clock, 60),
            "day": self._aggregate(branches, start_int, end_int, start_clock, end_clock, None),
        }

        late_orders_block = self._aggregate_late_orders_full_range(
            branches=branches,
            start_int=start_int,
            end_int=end_int,
            start_clock=start_clock,
            end_clock=end_clock,
            late_threshold_minutes=late_thr,
        )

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
                "category": FOOD_CAT,
                "late_threshold_minutes": late_thr,
                "outlier_rules": {
                    "order_has_discounts_eq_1": True,
                    "order_has_modifiers_eq_1": False,
                    "order_table_contains_any": sorted(list(OUTLIER_TERMS)),
                    "excluded_groups": sorted(list(OUTLIER_TERMS)),
                    "max_wait_minutes": float(MAX_WAIT_MINUTES),
                },
                "wait_definition": f"FIRST food selection per order by earliest modifiedDate; wait = modifiedDate - createdDate; cutoff <= {int(MAX_WAIT_MINUTES)} minutes",
            },
            "intervals": intervals,
            "count_late_food_orders": late_orders_block,
        }