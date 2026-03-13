# app/services/allergy_mix.py
from __future__ import annotations

import os
import json
from collections import defaultdict
from datetime import datetime, timedelta, time as dtime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session
from sqlalchemy import func

from app.models import Order, OrderModifier, RestaurantSchedule


class AllergyMixService:
    """
    Allergy Mix (OrderModifier.is_allergy=1) with the SAME output structure style as TotalCoversService:

    - interval blocks: 15m / 30m / 60m / day
      each interval contains:
        {
          "days_count": int,
          "combined": { "total_allergy_count": int, "services": { ... } },
          "restaurants": { "<Restaurant Name>": { "total_allergy_count": int, "services": { ... } } }
        }

    - service windows are taken from RestaurantSchedule (like TotalCoversService)
    - "Whole Day" is computed by UNION-merging service windows for the day to avoid double counting across overlaps.

    Counting rules:
      - Count rows in OrderModifier where is_allergy == 1.
      - Timestamp used for bucketing:
          modifier.created_at if present else order.openedDate else order.createdDate.
      - Only CLOSED orders (Order.closedDate IS NOT NULL), and order.businessDate within range.
      - Each modifier is counted at most once in Whole Day (using merged windows).
      - For per-service buckets: modifier counts once per service if its timestamp falls in that service window.

    ✅ NEW (your request): Restaurant-wise + Service-wise data is included by design in the intervals block.
       - restaurant-wise: interval["restaurants"][restaurant_name]
       - service-wise: interval["combined"]["services"][service_name] (and per-restaurant services too)
    """

    WHOLE_DAY_SERVICE_NAME = "Whole Day"
    ALLERGY_FLAG_VALUE = 1

    # safety: if you want to cap insane data
    MAX_MODIFIERS_PER_ORDER = 200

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

        # name -> guid is env already; we also want guid -> name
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
        """
        RestaurantSchedule Time columns can be:
          - datetime.time
          - datetime.timedelta (some MySQL drivers)
          - str 'HH:MM:SS' / 'HH:MM'
        """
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
    def resolve_modifier_ts(m: OrderModifier, o: Order) -> Optional[datetime]:
        return m.created_at or o.openedDate or o.createdDate

    # ==========================================================
    # TIME BUCKET HELPERS
    # ==========================================================
    @staticmethod
    def floor_to_minutes(dt: datetime, m: int) -> datetime:
        discard = (dt.minute % m) * 60 + dt.second
        return dt - timedelta(seconds=discard, microseconds=dt.microsecond)

    @classmethod
    def bucket_label(cls, dt: datetime, minutes: int) -> Tuple[str, str]:
        """
        Returns (date_str, time_str) for the bucket that dt belongs to.
        """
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
    def _finalize_series_by_date(raw: Dict[str, Dict[str, int]]) -> Dict[str, Dict[str, int]]:
        out: Dict[str, Dict[str, int]] = {}
        for d in sorted(raw.keys()):
            times = raw[d]
            out[d] = {t: int(times[t]) for t in sorted(times.keys())}
        return out

    def _format_services_block(
        self,
        services_map: Dict[str, Dict[str, Dict[str, int]]],
        bucket_minutes: Optional[int],
    ) -> Dict[str, Any]:
        total = 0
        services_out: Dict[str, Any] = {}

        for svc in sorted(services_map.keys()):
            series_by_date = self._finalize_series_by_date(services_map[svc])

            svc_total = 0
            for _d, times in series_by_date.items():
                svc_total += int(sum(times.values()))

            total += svc_total

            services_out[svc] = {
                "bucket_minutes": bucket_minutes,
                "total_allergy_count": int(svc_total),
                "series_by_date": series_by_date,
            }

        return {"total_allergy_count": int(total), "services": services_out}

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
        ✅ If bucket_minutes is None: day totals ("TOTAL" time key).
        ✅ If bucket_minutes is 15/30/60: each modifier assigned to ONE bucket based on timestamp clamped into window.
        """

        # schedules[restaurant_guid][weekday_key] = [RestaurantSchedule,...]
        schedules = defaultdict(lambda: defaultdict(list))

        sched_rows = (
            self.session.query(RestaurantSchedule)
            .filter(RestaurantSchedule.restaurantGuid.in_(branches))
            .all()
        )
        for s in sched_rows:
            key = (s.scheduleDay or "").strip()
            schedules[s.restaurantGuid][key].append(s)

        # load orders in businessDate range (closed only)
        orders = (
            self.session.query(Order)
            .filter(
                Order.restaurant_guid.in_(branches),
                Order.businessDate >= start_int,
                Order.businessDate <= end_int,
                Order.closedDate.isnot(None),
            )
            .all()
        )
        if not orders:
            return {"days_count": 0, "combined": self._format_services_block({}, bucket_minutes), "restaurants": {}}

        order_map: Dict[str, Order] = {o.order_guid: o for o in orders if o.order_guid}
        order_guids = [k for k in order_map.keys()]
        if not order_guids:
            return {"days_count": 0, "combined": self._format_services_block({}, bucket_minutes), "restaurants": {}}

        # load allergy modifiers for those orders
        mods = (
            self.session.query(OrderModifier)
            .filter(
                OrderModifier.order_guid.in_(order_guids),
                OrderModifier.is_allergy == self.ALLERGY_FLAG_VALUE,
            )
            .all()
        )

        # optional sanity: skip insane orders (too many modifiers)
        mods_by_order: Dict[str, List[OrderModifier]] = defaultdict(list)
        for m in mods:
            if m.order_guid:
                mods_by_order[m.order_guid].append(m)

        # per_restaurant[rname][svc][date][time] = count
        per_restaurant: Dict[str, Dict[str, Dict[str, Dict[str, int]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
        )
        combined: Dict[str, Dict[str, Dict[str, int]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(int))
        )

        days_seen: set[int] = set()

        for o in orders:
            if not o.order_guid:
                continue

            # skip insane orders
            if len(mods_by_order.get(o.order_guid, [])) > self.MAX_MODIFIERS_PER_ORDER:
                continue

            open_dt = self.resolve_open(o)
            close_dt = self.resolve_close(o)
            if not open_dt or not close_dt:
                continue
            if close_dt < open_dt:
                open_dt, close_dt = close_dt, open_dt

            # businessDate (YYYYMMDD int) -> date
            try:
                cur_day = datetime.strptime(str(o.businessDate), "%Y%m%d")
            except Exception:
                # fallback: use openedDate day if businessDate missing/bad
                cur_day = datetime(open_dt.year, open_dt.month, open_dt.day)

            days_seen.add(int(o.businessDate or 0))

            weekday_full = cur_day.strftime("%A")   # Monday
            weekday_short = cur_day.strftime("%a")  # Mon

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

            # build merged windows once per order/day (for Whole Day)
            merged_windows = self._merge_service_windows(svc_rows, cur_day, global_start, global_end)

            for m in mods_by_order.get(o.order_guid, []):
                ts = self.resolve_modifier_ts(m, o)
                if not ts:
                    continue

                # apply overall day clock clamp (like covers service)
                # if modifier timestamp is outside [global_start, global_end], skip
                if not (global_start <= ts < global_end):
                    # also allow slight mismatch by clamping into the global window if order overlaps
                    # but safest: skip out-of-range modifier timestamps
                    continue

                # -------------------------
                # Per-service (count once per service if timestamp in service window)
                # -------------------------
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

                    # modifier timestamp must be inside this service window
                    if not (win_start <= ts < win_end):
                        continue

                    if bucket_minutes is None:
                        per_restaurant[rname][svc_name][date_str]["TOTAL"] += 1
                        combined[svc_name][date_str]["TOTAL"] += 1
                    else:
                        anchor = ts
                        if anchor < win_start:
                            anchor = win_start
                        if anchor >= win_end:
                            anchor = win_end - timedelta(seconds=1)

                        d_str, t_str = self.bucket_label(anchor, bucket_minutes)
                        per_restaurant[rname][svc_name][d_str][t_str] += 1
                        combined[svc_name][d_str][t_str] += 1

                # -------------------------
                # Whole Day (merged windows, count once)
                # -------------------------
                if merged_windows:
                    chosen_window: Optional[Tuple[datetime, datetime]] = None
                    for w_start, w_end in merged_windows:
                        if w_start <= ts < w_end:
                            chosen_window = (w_start, w_end)
                            break

                    if chosen_window:
                        w_start, w_end = chosen_window

                        if bucket_minutes is None:
                            per_restaurant[rname][self.WHOLE_DAY_SERVICE_NAME][date_str]["TOTAL"] += 1
                            combined[self.WHOLE_DAY_SERVICE_NAME][date_str]["TOTAL"] += 1
                        else:
                            anchor = ts
                            if anchor < w_start:
                                anchor = w_start
                            if anchor >= w_end:
                                anchor = w_end - timedelta(seconds=1)

                            d_str, t_str = self.bucket_label(anchor, bucket_minutes)
                            per_restaurant[rname][self.WHOLE_DAY_SERVICE_NAME][d_str][t_str] += 1
                            combined[self.WHOLE_DAY_SERVICE_NAME][d_str][t_str] += 1

        restaurants_out: Dict[str, Any] = {}
        for rname in sorted(per_restaurant.keys()):
            restaurants_out[rname] = self._format_services_block(per_restaurant[rname], bucket_minutes)

        combined_out = self._format_services_block(combined, bucket_minutes)

        # days_count: count distinct businessDate values that appeared
        days_count = len([d for d in days_seen if d])

        return {"days_count": days_count, "combined": combined_out, "restaurants": restaurants_out}

    # ==========================================================
    # WHOLE-PERIOD TOP LISTS (NOT BUCKETED)
    # ==========================================================
    def _top_allergy_modifier_wise(self, branches: List[str], start_int: int, end_int: int, limit: int = 25) -> List[Dict[str, Any]]:
        q = (
            self.session.query(
                func.coalesce(OrderModifier.display_name, "Unknown").label("name"),
                func.count(OrderModifier.id).label("cnt"),
            )
            .join(Order, Order.order_guid == OrderModifier.order_guid)
            .filter(
                Order.restaurant_guid.in_(branches),
                Order.businessDate >= start_int,
                Order.businessDate <= end_int,
                Order.closedDate.isnot(None),
                OrderModifier.is_allergy == self.ALLERGY_FLAG_VALUE,
            )
            .group_by(func.coalesce(OrderModifier.display_name, "Unknown"))
            .order_by(func.count(OrderModifier.id).desc())
            .limit(limit)
        )
        return [{"name": str(n or "Unknown").strip() or "Unknown", "count": int(c or 0)} for (n, c) in q.all()]

    def _top_allergy_dish_wise(self, branches: List[str], start_int: int, end_int: int, limit: int = 25) -> List[Dict[str, Any]]:
        q = (
            self.session.query(
                func.coalesce(OrderModifier.option_name, "Unknown").label("dish"),
                func.count(OrderModifier.id).label("cnt"),
            )
            .join(Order, Order.order_guid == OrderModifier.order_guid)
            .filter(
                Order.restaurant_guid.in_(branches),
                Order.businessDate >= start_int,
                Order.businessDate <= end_int,
                Order.closedDate.isnot(None),
                OrderModifier.is_allergy == self.ALLERGY_FLAG_VALUE,
            )
            .group_by(func.coalesce(OrderModifier.option_name, "Unknown"))
            .order_by(func.count(OrderModifier.id).desc())
            .limit(limit)
        )
        return [{"dish": str(d or "Unknown").strip() or "Unknown", "count": int(c or 0)} for (d, c) in q.all()]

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

        # Whole period totals can be read from intervals["day"]["combined"]["total_allergy_count"]
        whole_total = int(intervals["day"]["combined"].get("total_allergy_count", 0))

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
                "allergy_count": whole_total,
            },
            "intervals": intervals,
            # whole-period (NOT bucketed)
            "allergy_modifier_wise": self._top_allergy_modifier_wise(branches, start_int, end_int, limit=25),
            "allergy_dish_wise": self._top_allergy_dish_wise(branches, start_int, end_int, limit=25),
        }