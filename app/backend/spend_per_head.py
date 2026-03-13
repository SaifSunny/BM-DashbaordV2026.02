# app/services/spend_per_head_service.py
from __future__ import annotations

import os
import json
from collections import defaultdict
from datetime import datetime, timedelta, time as dtime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import and_, func
from sqlalchemy.orm import Session

from app.models import Order, Selection, RestaurantSchedule


class SpendPerHeadService:
    """
    Spend per head (SPH) by service using:
      - Covers: Order.numberOfGuests
      - Revenue: sum(Selection.price) split by category (food/drinks), and net = food + drinks
      - Service windows: RestaurantSchedule serviceOpenTime/serviceCloseTime

    Output format matches TotalCoversService (grouped by DATE then time buckets):
      intervals: 15m, 30m, 60m, day

    Notes:
      - An order's covers are counted in a bucket if order interval overlaps the bucket
        (same as your covers logic).
      - Revenue is allocated using selection.createdDate if available, else selection.modifiedDate,
        else order.openedDate/createdDate.
      - Whole Day uses MERGED service windows (union) to avoid double counting across overlapping services.
      - SPH = revenue / covers. If covers==0 -> SPH = 0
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
    def resolve_selection_dt(sel: Selection, order: Order) -> Optional[datetime]:
        return sel.createdDate or sel.modifiedDate or order.openedDate or order.createdDate

    def _valid_guests(self, val: Any) -> float:
        try:
            g = float(val or 0)
        except Exception:
            return 0.0

        if g <= 0 or g > self.MAX_GUESTS_PER_ORDER:
            return 0.0
        return g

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
    def ceil_to_minutes(cls, dt: datetime, m: int) -> datetime:
        f = cls.floor_to_minutes(dt, m)
        return f if f == dt else f + timedelta(minutes=m)

    @classmethod
    def iter_buckets(cls, start_dt: datetime, end_dt: datetime, minutes: int):
        """
        Yield: (bucket_start, bucket_end, date_str, time_str)
        """
        cur = cls.floor_to_minutes(start_dt, minutes)
        end = cls.ceil_to_minutes(end_dt, minutes)
        step = timedelta(minutes=minutes)

        while cur < end:
            nxt = cur + step
            yield cur, nxt, cur.strftime("%Y-%m-%d"), cur.strftime("%H:%M")
            cur = nxt

    # ==========================================================
    # BRANCH RESOLUTION
    # ==========================================================
    def _resolve_branches(self, restaurant_guid: str) -> List[str]:
        rg = (restaurant_guid or "all").strip()

        if rg.lower() == "all":
            return list(self.restaurants.values())

        if rg in self.guid_to_name:
            return [rg]

        if rg in self.restaurants:
            return [self.restaurants[rg]]

        raise ValueError("Unknown restaurant_guid")

    # ==========================================================
    # WHOLE DAY WINDOW MERGE (union)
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
    def _finalize_series_by_date(raw: Dict[str, Dict[str, Dict[str, float]]]) -> Dict[str, Dict[str, Dict[str, float]]]:
        """
        raw: {date: {time: {"covers": x, "food_rev": y, "drinks_rev": z, "net_rev": n, "food_sph":..}}}
        -> sorted dates & times, rounded numbers.
        """
        out: Dict[str, Dict[str, Dict[str, float]]] = {}
        for d in sorted(raw.keys()):
            times = raw[d]
            out[d] = {}
            for t in sorted(times.keys()):
                row = times[t]
                out[d][t] = {
                    "covers": round(row.get("covers", 0.0), 2),
                    "food_revenue": round(row.get("food_revenue", 0.0), 2),
                    "drinks_revenue": round(row.get("drinks_revenue", 0.0), 2),
                    "net_revenue": round(row.get("net_revenue", 0.0), 2),
                    "food_sph": round(row.get("food_sph", 0.0), 4),
                    "drinks_sph": round(row.get("drinks_sph", 0.0), 4),
                    "net_sph": round(row.get("net_sph", 0.0), 4),
                }
        return out

    def _format_services_block(
        self,
        services_map: Dict[str, Dict[str, Dict[str, Dict[str, float]]]],
        bucket_minutes: Optional[int],
    ) -> Dict[str, Any]:
        """
        services_map:
          { service_name: { date_str: { time_str: metrics } } }

        Also computes totals per service and totals for the block.
        """
        block_total_covers = 0.0
        block_food_rev = 0.0
        block_drinks_rev = 0.0
        block_net_rev = 0.0

        services_out: Dict[str, Any] = {}

        for svc in sorted(services_map.keys()):
            series_by_date_raw = services_map[svc]

            # totals from raw
            svc_covers = 0.0
            svc_food = 0.0
            svc_drinks = 0.0

            for d, times in series_by_date_raw.items():
                for t, row in times.items():
                    svc_covers += float(row.get("covers", 0.0) or 0.0)
                    svc_food += float(row.get("food_revenue", 0.0) or 0.0)
                    svc_drinks += float(row.get("drinks_revenue", 0.0) or 0.0)

            svc_net = svc_food + svc_drinks

            # avoid div0
            svc_food_sph = (svc_food / svc_covers) if svc_covers > 0 else 0.0
            svc_drinks_sph = (svc_drinks / svc_covers) if svc_covers > 0 else 0.0
            svc_net_sph = (svc_net / svc_covers) if svc_covers > 0 else 0.0

            block_total_covers += svc_covers
            block_food_rev += svc_food
            block_drinks_rev += svc_drinks
            block_net_rev += svc_net

            # finalize series (rounded) + ensure per-bucket SPH fields exist
            # (series_by_date_raw already has sph fields, but keep this safe)
            series_by_date = self._finalize_series_by_date(series_by_date_raw)

            services_out[svc] = {
                "bucket_minutes": bucket_minutes,
                "totals": {
                    "covers": round(svc_covers, 2),
                    "food_revenue": round(svc_food, 2),
                    "drinks_revenue": round(svc_drinks, 2),
                    "net_revenue": round(svc_net, 2),
                    "food_sph": round(svc_food_sph, 4),
                    "drinks_sph": round(svc_drinks_sph, 4),
                    "net_sph": round(svc_net_sph, 4),
                },
                "series_by_date": series_by_date,
            }

        # block SPH computed from block totals
        block_food_sph = (block_food_rev / block_total_covers) if block_total_covers > 0 else 0.0
        block_drinks_sph = (block_drinks_rev / block_total_covers) if block_total_covers > 0 else 0.0
        block_net_sph = (block_net_rev / block_total_covers) if block_total_covers > 0 else 0.0

        return {
            "bucket_minutes": bucket_minutes,
            "totals": {
                "covers": round(block_total_covers, 2),
                "food_revenue": round(block_food_rev, 2),
                "drinks_revenue": round(block_drinks_rev, 2),
                "net_revenue": round(block_net_rev, 2),
                "food_sph": round(block_food_sph, 4),
                "drinks_sph": round(block_drinks_sph, 4),
                "net_sph": round(block_net_sph, 4),
            },
            "services": services_out,
        }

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
        If bucket_minutes is None => day totals, series_by_date uses {"TOTAL": metrics} per date
        Else => time buckets, series_by_date is {date: {HH:MM: metrics}}
        """

        # schedules[restaurantGuid][day_key] -> list[RestaurantSchedule]
        schedules = defaultdict(lambda: defaultdict(list))
        sched_rows = (
            self.session.query(RestaurantSchedule)
            .filter(RestaurantSchedule.restaurantGuid.in_(branches))
            .all()
        )
        for s in sched_rows:
            key = (s.scheduleDay or "").strip()
            schedules[s.restaurantGuid][key].append(s)

        # Pull orders for range
        orders: List[Order] = (
            self.session.query(Order)
            .filter(
                Order.restaurant_guid.in_(branches),
                Order.businessDate >= start_int,
                Order.businessDate <= end_int,
            )
            .all()
        )
        if not orders:
            return {
                "days_count": 0,
                "combined": self._format_services_block({}, bucket_minutes),
                "restaurants": {},
            }

        # Pull selections for those orders in one query (avoid N+1)
        order_guids = [o.order_guid for o in orders if o.order_guid]
        selections: List[Selection] = []
        if order_guids:
            selections = (
                self.session.query(Selection)
                .filter(Selection.order_guid.in_(order_guids))
                .all()
            )

        # Build lookups
        order_by_guid: Dict[str, Order] = {o.order_guid: o for o in orders if o.order_guid}

        # per_restaurant[rname][svc][date][time] -> metrics dict
        def metrics_dict():
            return {
                "covers": 0.0,
                "food_revenue": 0.0,
                "drinks_revenue": 0.0,
                "net_revenue": 0.0,
                "food_sph": 0.0,
                "drinks_sph": 0.0,
                "net_sph": 0.0,
            }

        per_restaurant: Dict[str, Dict[str, Dict[str, Dict[str, Dict[str, float]]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(lambda: defaultdict(metrics_dict)))
        )
        combined: Dict[str, Dict[str, Dict[str, Dict[str, float]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(metrics_dict))
        )

        days_seen: set[int] = set()

        # ----------------------------------------------------------
        # 1) Covers allocation (order overlap logic)
        # ----------------------------------------------------------
        for o in orders:
            guests = self._valid_guests(o.numberOfGuests)
            if guests <= 0:
                continue

            open_dt = self.resolve_open(o)
            close_dt = self.resolve_close(o)
            if not open_dt or not close_dt:
                continue
            if close_dt < open_dt:
                open_dt, close_dt = close_dt, open_dt

            cur_day = datetime.strptime(str(o.businessDate), "%Y%m%d")
            days_seen.add(o.businessDate)
            date_str = cur_day.strftime("%Y-%m-%d")

            weekday_full = cur_day.strftime("%A")
            weekday_short = cur_day.strftime("%a")

            global_start = datetime.combine(cur_day.date(), start_clock)
            global_end = datetime.combine(cur_day.date(), end_clock)
            if global_end <= global_start:
                global_end += timedelta(days=1)

            rname = self.guid_to_name.get(o.restaurant_guid, o.restaurant_guid)

            svc_rows = (
                schedules[o.restaurant_guid].get(weekday_full, [])
                + schedules[o.restaurant_guid].get(weekday_short, [])
                + schedules[o.restaurant_guid].get(weekday_short[:3], [])
            )
            if not svc_rows:
                continue

            # Per-service covers
            for s in svc_rows:
                ot = self.coerce_time(s.serviceOpenTime)
                ct = self.coerce_time(s.serviceCloseTime)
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

                svc_name = (s.serviceName or "Unknown").strip()
                if not (open_dt < win_end and close_dt >= win_start):
                    continue

                if bucket_minutes is None:
                    key_time = "TOTAL"
                    per_restaurant[rname][svc_name][date_str][key_time]["covers"] += guests
                    combined[svc_name][date_str][key_time]["covers"] += guests
                else:
                    for b_start, b_end, d_str, t_str in self.iter_buckets(win_start, win_end, bucket_minutes):
                        if open_dt < b_end and close_dt >= b_start:
                            per_restaurant[rname][svc_name][d_str][t_str]["covers"] += guests
                            combined[svc_name][d_str][t_str]["covers"] += guests

            # Whole Day covers (union windows)
            merged_windows = self._merge_service_windows(svc_rows, cur_day, global_start, global_end)
            for w_start, w_end in merged_windows:
                if not (open_dt < w_end and close_dt >= w_start):
                    continue

                if bucket_minutes is None:
                    key_time = "TOTAL"
                    per_restaurant[rname][self.WHOLE_DAY_SERVICE_NAME][date_str][key_time]["covers"] += guests
                    combined[self.WHOLE_DAY_SERVICE_NAME][date_str][key_time]["covers"] += guests
                else:
                    for b_start, b_end, d_str, t_str in self.iter_buckets(w_start, w_end, bucket_minutes):
                        if open_dt < b_end and close_dt >= b_start:
                            per_restaurant[rname][self.WHOLE_DAY_SERVICE_NAME][d_str][t_str]["covers"] += guests
                            combined[self.WHOLE_DAY_SERVICE_NAME][d_str][t_str]["covers"] += guests

        # ----------------------------------------------------------
        # 2) Revenue allocation (selection timestamp into bucket)
        # ----------------------------------------------------------
        # Revenue uses selection timestamp; it does NOT "spread" across the whole order duration.
        # It lands into the bucket that contains the selection time.
        for sel in selections:
            og = getattr(sel, "order_guid", None)
            if not og or og not in order_by_guid:
                continue

            o = order_by_guid[og]
            cur_day = datetime.strptime(str(o.businessDate), "%Y%m%d")
            date_str = cur_day.strftime("%Y-%m-%d")

            # selection timestamp (fallbacks)
            sel_dt = self.resolve_selection_dt(sel, o)
            if not sel_dt:
                continue

            weekday_full = cur_day.strftime("%A")
            weekday_short = cur_day.strftime("%a")

            global_start = datetime.combine(cur_day.date(), start_clock)
            global_end = datetime.combine(cur_day.date(), end_clock)
            if global_end <= global_start:
                global_end += timedelta(days=1)

            if not (global_start <= sel_dt < global_end):
                continue

            rname = self.guid_to_name.get(o.restaurant_guid, o.restaurant_guid)

            svc_rows = (
                schedules[o.restaurant_guid].get(weekday_full, [])
                + schedules[o.restaurant_guid].get(weekday_short, [])
                + schedules[o.restaurant_guid].get(weekday_short[:3], [])
            )
            if not svc_rows:
                continue

            # classify
            cat = (getattr(sel, "category", None) or "").strip().lower()
            price = self._num(getattr(sel, "price", None), 0.0) * self._num(getattr(sel, "quantity", None), 1.0)

            if price == 0:
                continue

            # helper to drop revenue into a service bucket if sel_dt is inside that service window
            def add_rev(svc_name: str, d_str: str, t_key: str):
                if cat == "food":
                    per_restaurant[rname][svc_name][d_str][t_key]["food_revenue"] += price
                    combined[svc_name][d_str][t_key]["food_revenue"] += price
                else:
                    # treat everything non-food as drinks (matches your existing category assumption)
                    per_restaurant[rname][svc_name][d_str][t_key]["drinks_revenue"] += price
                    combined[svc_name][d_str][t_key]["drinks_revenue"] += price

                # net is always sum of the two
                pr = per_restaurant[rname][svc_name][d_str][t_key]
                pr["net_revenue"] = pr["food_revenue"] + pr["drinks_revenue"]
                cr = combined[svc_name][d_str][t_key]
                cr["net_revenue"] = cr["food_revenue"] + cr["drinks_revenue"]

            # per-service revenue
            for s in svc_rows:
                ot = self.coerce_time(s.serviceOpenTime)
                ct = self.coerce_time(s.serviceCloseTime)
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

                if not (win_start <= sel_dt < win_end):
                    continue

                svc_name = (s.serviceName or "Unknown").strip()

                if bucket_minutes is None:
                    add_rev(svc_name, date_str, "TOTAL")
                else:
                    # which bucket contains sel_dt?
                    bucket_start = self.floor_to_minutes(sel_dt, bucket_minutes)
                    t_key = bucket_start.strftime("%H:%M")
                    add_rev(svc_name, date_str, t_key)

            # whole day revenue (union windows)
            merged_windows = self._merge_service_windows(svc_rows, cur_day, global_start, global_end)
            for w_start, w_end in merged_windows:
                if not (w_start <= sel_dt < w_end):
                    continue

                if bucket_minutes is None:
                    add_rev(self.WHOLE_DAY_SERVICE_NAME, date_str, "TOTAL")
                else:
                    bucket_start = self.floor_to_minutes(sel_dt, bucket_minutes)
                    t_key = bucket_start.strftime("%H:%M")
                    add_rev(self.WHOLE_DAY_SERVICE_NAME, date_str, t_key)

        # ----------------------------------------------------------
        # 3) Compute SPH fields at each bucket (rev/covers)
        # ----------------------------------------------------------
        def compute_bucket_sph(block: Dict[str, Dict[str, Dict[str, Dict[str, float]]]]):
            for svc, by_date in block.items():
                for d, by_time in by_date.items():
                    for t, row in by_time.items():
                        covers = float(row.get("covers", 0.0) or 0.0)
                        food_rev = float(row.get("food_revenue", 0.0) or 0.0)
                        drinks_rev = float(row.get("drinks_revenue", 0.0) or 0.0)
                        net_rev = food_rev + drinks_rev
                        row["net_revenue"] = net_rev
                        if covers > 0:
                            row["food_sph"] = food_rev / covers
                            row["drinks_sph"] = drinks_rev / covers
                            row["net_sph"] = net_rev / covers
                        else:
                            row["food_sph"] = 0.0
                            row["drinks_sph"] = 0.0
                            row["net_sph"] = 0.0

        for rname, svcs in per_restaurant.items():
            compute_bucket_sph(svcs)
        compute_bucket_sph(combined)

        # ----------------------------------------------------------
        # Format output
        # ----------------------------------------------------------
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
            },
            "intervals": intervals,
        }