# app/services/kitchen_bar_workload.py
from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, time as dtime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import Order, Selection, RestaurantSchedule


# --------------------------------------------------------
# CONSTANTS
# --------------------------------------------------------

DATE_FMT = "%Y-%m-%d"

# ✅ DB column: Selection.category contains "food" or "drinks"
FOOD_CAT = "food"
DRINKS_CAT = "drinks"

WHOLE_DAY_SERVICE_NAME = "Whole Day"

# Safety clamps
MAX_QTY_PER_SELECTION_ROW = 50
MAX_ITEMS_PER_ORDER = 200  # if order has insane total qty, skip it

# Exclude staff/manager tables
EXCLUDED_TABLE_TOKENS = (
    "staff food",
    "staff drinks",
    "manager",
)

# Optional excluded groups (if your DB has these fields)
EXCLUDED_GROUPS = {
    "training",
    "fryer clean (bm)",
    "staff drinks (kamara)",
    "staff food (bm)",
}

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


class KitchenBarWorkloadService:
    """
    Kitchen + Bar workload using Selection.category (food/drinks).

    Workload definition:
      - Kitchen workload = sum(Selection.quantity) where category == "food"
      - Bar workload     = sum(Selection.quantity) where category == "drinks"
      - Quantity is clamped per selection line: 0..MAX_QTY_PER_SELECTION_ROW

    Services:
      - RestaurantSchedule service windows by weekday
      - Service windows merged by serviceName (min open, max close)
      - Whole Day uses UNION of all service windows (avoids overlap double counting)

    Buckets / Intervals (like TotalCoversService):
      - 15m / 30m / 60m buckets (bucketed by Selection.createdDate)
      - day totals: bucket_minutes=None -> time key "TOTAL"

    Output shape:
      {
        "status": "success",
        "range": {...},
        "summary": {...},
        "intervals": {
          "15m": { "days_count": X, "combined": {...}, "restaurants": {...} },
          "30m": ...
          "60m": ...
          "day": ...
        }
      }

    Each interval block:
      combined/restaurants -> services -> per service:
        {
          "bucket_minutes": 15|30|60|null,
          "kitchen_workload": { "total_qty": n, "series_by_date": { "YYYY-MM-DD": { "HH:MM": qty } } },
          "bar_workload":     { "total_qty": n, "series_by_date": { "YYYY-MM-DD": { "HH:MM": qty } } }
        }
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

        # Normalize to name -> guid (same pattern as your other services)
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

        # Quantity expression detection (with clamp)
        self.selection_qty_expr = self._build_selection_qty_expr()

        # Optional fields existence
        self.has_menu_group = hasattr(Selection, "menuGroup")
        self.has_item_group = hasattr(Selection, "itemGroup")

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

    # ==========================================================
    # TIME BUCKET HELPERS (same as covers)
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
    # SELECTION QTY EXPRESSION
    # ==========================================================
    def _build_selection_qty_expr(self):
        """
        Build SQL expression for item quantity (Selection.quantity or alternates).
        Clamped per selection row for safety.
        """
        qty_col = None
        for name in ("quantity", "qty", "itemQuantity", "item_quantity"):
            if hasattr(Selection, name):
                qty_col = getattr(Selection, name)
                break

        if qty_col is None:
            base = func.cast(1, type_=func.sum(1).type)
        else:
            base = func.coalesce(qty_col, 0)

        return func.least(func.greatest(base, 0), MAX_QTY_PER_SELECTION_ROW)

    # ==========================================================
    # FILTER HELPERS
    # ==========================================================
    @staticmethod
    def _is_excluded_table(table_name: Optional[str]) -> bool:
        tn = (table_name or "").strip().lower()
        if not tn:
            return False
        return any(tok in tn for tok in EXCLUDED_TABLE_TOKENS)

    def _is_excluded_selection(self, sel_row: Any) -> bool:
        """
        Optional extra protection if menuGroup/itemGroup exist.
        """
        mg = ""
        ig = ""
        if self.has_menu_group:
            mg = (getattr(sel_row, "menuGroup", None) or "").strip().lower()
        if self.has_item_group:
            ig = (getattr(sel_row, "itemGroup", None) or "").strip().lower()
        return (mg in EXCLUDED_GROUPS) or (ig in EXCLUDED_GROUPS)

    # ==========================================================
    # OUTPUT FORMATTERS
    # ==========================================================
    @staticmethod
    def _finalize_series_by_date(raw: Dict[str, Dict[str, float]]) -> Dict[str, Dict[str, float]]:
        out: Dict[str, Dict[str, float]] = {}
        for d in sorted(raw.keys()):
            times = raw[d]
            out[d] = {t: round(times[t], 2) for t in sorted(times.keys())}
        return out

    def _format_services_block(
        self,
        services_map: Dict[str, Dict[str, Dict[str, Dict[str, float]]]],
        bucket_minutes: Optional[int],
    ) -> Dict[str, Any]:
        """
        services_map[svc]["kitchen"][date][time] = qty
        services_map[svc]["bar"][date][time] = qty
        """
        services_out: Dict[str, Any] = {}

        for svc in sorted(services_map.keys()):
            kitchen_series = self._finalize_series_by_date(services_map[svc]["kitchen"])
            bar_series = self._finalize_series_by_date(services_map[svc]["bar"])

            kitchen_total = 0.0
            bar_total = 0.0

            for _d, times in kitchen_series.items():
                kitchen_total += sum(times.values())
            for _d, times in bar_series.items():
                bar_total += sum(times.values())

            services_out[svc] = {
                "bucket_minutes": bucket_minutes,
                "kitchen_workload": {
                    "total_qty": round(kitchen_total, 2),
                    "series_by_date": kitchen_series,
                },
                "bar_workload": {
                    "total_qty": round(bar_total, 2),
                    "series_by_date": bar_series,
                },
            }

        return {"services": services_out}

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
        """
        ✅ If bucket_minutes is None: day totals (time key "TOTAL")
        ✅ If bucket_minutes is 15/30/60: buckets by Selection.createdDate
        """

        # schedules[restaurantGuid][weekdayKey] = [rows]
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

        # per_restaurant[rname][svc]["kitchen"/"bar"][date][time] = qty
        per_restaurant: Dict[str, Dict[str, Dict[str, Dict[str, Dict[str, float]]]]] = defaultdict(
            lambda: defaultdict(lambda: {
                "kitchen": defaultdict(lambda: defaultdict(float)),
                "bar": defaultdict(lambda: defaultdict(float)),
            })
        )

        combined: Dict[str, Dict[str, Dict[str, Dict[str, float]]]] = defaultdict(
            lambda: {
                "kitchen": defaultdict(lambda: defaultdict(float)),
                "bar": defaultdict(lambda: defaultdict(float)),
            }
        )

        days_seen: set[int] = set()

        order_ids = [o.order_guid for o in orders if o.order_guid]
        if not order_ids:
            return {
                "days_count": 0,
                "combined": self._format_services_block({}, bucket_minutes),
                "restaurants": {},
            }

        cat_norm = func.lower(func.trim(Selection.category))

        # Pull selections with category + qty + createdDate, for these orders
        sel_q = (
            self.session.query(
                self.selection_order_guid_col.label("order_guid"),
                Selection.createdDate.label("createdDate"),
                cat_norm.label("category"),
                self.selection_qty_expr.label("qty"),
                # optional fields (safe if missing)
                getattr(Selection, "menuGroup").label("menuGroup") if hasattr(Selection, "menuGroup") else func.cast("", func.text("").type).label("menuGroup"),
                getattr(Selection, "itemGroup").label("itemGroup") if hasattr(Selection, "itemGroup") else func.cast("", func.text("").type).label("itemGroup"),
            )
            .filter(
                self.selection_order_guid_col.in_(order_ids),
                Selection.createdDate.isnot(None),
                cat_norm.in_([FOOD_CAT, DRINKS_CAT]),
            )
        )

        sel_rows = sel_q.all()

        sels_by_order: Dict[str, List[Any]] = defaultdict(list)
        for s in sel_rows:
            sels_by_order[str(getattr(s, "order_guid"))].append(s)

        for o in orders:
            if not o.businessDate:
                continue

            if self._is_excluded_table(o.table_name):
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

            # skip insane orders
            total_qty_order = sum(float(getattr(s, "qty", 0) or 0) for s in these_sels)
            if total_qty_order > MAX_ITEMS_PER_ORDER:
                continue

            date_str = cur_day.strftime("%Y-%m-%d")

            for s in these_sels:
                created = getattr(s, "createdDate", None)
                if not created:
                    continue

                # global clamp
                if created < global_start or created > global_end:
                    continue

                if self._is_excluded_selection(s):
                    continue

                cat = (getattr(s, "category", "") or "").strip().lower()
                qty = float(getattr(s, "qty", 0) or 0)
                if qty <= 0:
                    continue

                bucket = "kitchen" if cat == FOOD_CAT else "bar"

                if bucket_minutes is None:
                    d_str, t_str = date_str, "TOTAL"
                else:
                    d_str, t_str = self.bucket_label(created, bucket_minutes)

                # Per-service (can appear in multiple if overlapping windows)
                for svc_name, (ws, we) in svc_windows.items():
                    if created < ws or created > we:
                        continue

                    per_restaurant[rname][svc_name][bucket][d_str][t_str] += qty
                    combined[svc_name][bucket][d_str][t_str] += qty

                # Whole Day (UNION windows, count once)
                in_whole = True if not whole_union else any(ws <= created <= we for ws, we in whole_union)
                if in_whole:
                    per_restaurant[rname][WHOLE_DAY_SERVICE_NAME][bucket][d_str][t_str] += qty
                    combined[WHOLE_DAY_SERVICE_NAME][bucket][d_str][t_str] += qty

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
                "category_source": "Selection.category",
                "kitchen_category": FOOD_CAT,
                "bar_category": DRINKS_CAT,
                "max_qty_per_selection_row": MAX_QTY_PER_SELECTION_ROW,
                "max_items_per_order": MAX_ITEMS_PER_ORDER,
            },
            "intervals": intervals,
        }