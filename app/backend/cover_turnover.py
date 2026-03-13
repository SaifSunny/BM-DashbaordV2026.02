# app/services/cover_turnover_service.py
from __future__ import annotations

import os
import json
from collections import defaultdict
from datetime import datetime, timedelta, time as dtime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.models import Order, RestaurantSchedule


# --------------------------------------------------------
# CONSTANTS
# --------------------------------------------------------

MAX_GUESTS_PER_ORDER = 50
WHOLE_DAY_SERVICE_NAME = "Whole Day"

# Max capacity (dining + patio) per restaurant
MAX_COVERS_BY_RESTAURANT: Dict[str, Dict[str, int]] = {
    "Brother Marcus - Angel": {"dining": 61, "patio": 20},
    "Brother Marcus - Borough": {"dining": 90, "patio": 46},
    "Brother Marcus - Canary Wharf": {"dining": 130, "patio": 18},
    "Brother Marcus - Covent Garden": {"dining": 100, "patio": 38},
    "Brother Marcus - Soho": {"dining": 75, "patio": 0},
    "Brother Marcus - South Ken": {"dining": 38, "patio": 0},
    "Brother Marcus - Spitalfields": {"dining": 78, "patio": 50},
    "Brother Marcus - Victoria": {"dining": 101, "patio": 40},
    "combined": {"dining": 673, "patio": 212},
}


class CoverTurnoverService:
    """
    Cover Turnover by service using the SAME counting logic as TotalCoversService:

    - Order.numberOfGuests (covers)
    - RestaurantSchedule service windows
    - Each order counted ONCE per service per day
    - Hourly buckets assign the order to ONE bucket (openedDate clamped into window)
    - "Whole Day" uses UNION of service windows to avoid double-counting overlaps

    Turnover:
      turnover_x = covers / (dining + patio capacity)

    Only outputs:
      - "60m" (hourly)
      - "day" (daily)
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

        self.guid_to_name: Dict[str, str] = {v: k for k, v in self.restaurants.items()}

    # ==========================================================
    # BASIC HELPERS (same as TotalCoversService)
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

    def _valid_guests(self, val: Any) -> float:
        try:
            g = float(val or 0)
        except Exception:
            return 0.0

        if g <= 0 or g > MAX_GUESTS_PER_ORDER:
            return 0.0

        return g

    # ==========================================================
    # TIME BUCKET HELPERS (same)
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
    # BRANCH RESOLUTION (same)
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
    # CAPACITY / TURNOVER
    # ==========================================================
    @staticmethod
    def _capacity_for_name(name: str) -> int:
        row = MAX_COVERS_BY_RESTAURANT.get(name)
        if not row:
            return 0
        return int(row.get("dining", 0) or 0) + int(row.get("patio", 0) or 0)

    @staticmethod
    def _turnover(covers: float, capacity: int) -> float:
        if capacity <= 0:
            return 0.0
        return covers / float(capacity)

    # ==========================================================
    # WHOLE DAY WINDOW MERGE (same)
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
    # FORMATTERS (covers + turnover)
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
        services_map: Dict[str, Dict[str, Dict[str, float]]],
        bucket_minutes: Optional[int],
        capacity: int,
    ) -> Dict[str, Any]:
        total_covers = 0.0
        services_out: Dict[str, Any] = {}

        for svc in sorted(services_map.keys()):
            series_by_date_covers = self._finalize_series_by_date(services_map[svc])

            svc_total = 0.0
            for _d, times in series_by_date_covers.items():
                svc_total += sum(times.values())

            svc_total = round(svc_total, 2)
            total_covers += svc_total

            # turnover series mirrors covers series
            series_by_date_turnover: Dict[str, Dict[str, float]] = {}
            for d, times in series_by_date_covers.items():
                series_by_date_turnover[d] = {
                    t: round(self._turnover(v, capacity), 4) for t, v in times.items()
                }

            services_out[svc] = {
                "bucket_minutes": bucket_minutes,
                "capacity": capacity,
                "total_covers": svc_total,
                "total_turnover_x": round(self._turnover(svc_total, capacity), 4),
                "series_by_date_covers": series_by_date_covers,
                "series_by_date_turnover_x": series_by_date_turnover,
            }

        total_covers = round(total_covers, 2)

        return {
            "capacity": capacity,
            "total_covers": total_covers,
            "total_turnover_x": round(self._turnover(total_covers, capacity), 4),
            "services": services_out,
        }

    # ==========================================================
    # CORE AGGREGATION (same logic as your TotalCoversService)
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
        If bucket_minutes is None: daily totals (time key "TOTAL")
        If bucket_minutes is 60: hourly totals (time key "HH:MM")
        """

        schedules = defaultdict(lambda: defaultdict(list))

        sched_rows = (
            self.session.query(RestaurantSchedule)
            .filter(RestaurantSchedule.restaurantGuid.in_(branches))
            .all()
        )
        for s in sched_rows:
            key = (s.scheduleDay or "").strip()
            schedules[s.restaurantGuid][key].append(s)

        orders = (
            self.session.query(Order)
            .filter(
                Order.restaurant_guid.in_(branches),
                Order.businessDate >= start_int,
                Order.businessDate <= end_int,
            )
            .all()
        )

        # per_restaurant[rname][svc][date][time] = covers
        per_restaurant: Dict[str, Dict[str, Dict[str, Dict[str, float]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
        )
        combined: Dict[str, Dict[str, Dict[str, float]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(float))
        )

        days_seen: set[int] = set()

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
                    per_restaurant[rname][svc_name][date_str]["TOTAL"] += guests
                    combined[svc_name][date_str]["TOTAL"] += guests
                else:
                    anchor = open_dt
                    if anchor < win_start:
                        anchor = win_start
                    if anchor >= win_end:
                        anchor = win_end - timedelta(seconds=1)

                    d_str, t_str = self.bucket_label(anchor, bucket_minutes)
                    per_restaurant[rname][svc_name][d_str][t_str] += guests
                    combined[svc_name][d_str][t_str] += guests

            # -------------------------
            # Whole Day (union windows)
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
                        per_restaurant[rname][WHOLE_DAY_SERVICE_NAME][date_str]["TOTAL"] += guests
                        combined[WHOLE_DAY_SERVICE_NAME][date_str]["TOTAL"] += guests
                    else:
                        anchor = open_dt
                        if anchor < w_start:
                            anchor = w_start
                        if anchor >= w_end:
                            anchor = w_end - timedelta(seconds=1)

                        d_str, t_str = self.bucket_label(anchor, bucket_minutes)
                        per_restaurant[rname][WHOLE_DAY_SERVICE_NAME][d_str][t_str] += guests
                        combined[WHOLE_DAY_SERVICE_NAME][d_str][t_str] += guests

        # format with capacities
        restaurants_out: Dict[str, Any] = {}
        for rname in sorted(per_restaurant.keys()):
            cap = self._capacity_for_name(rname)
            restaurants_out[rname] = self._format_services_block(per_restaurant[rname], bucket_minutes, cap)

        combined_cap = self._capacity_for_name("combined")
        combined_out = self._format_services_block(combined, bucket_minutes, combined_cap)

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
            # Hourly
            "60m": self._aggregate(branches, start_int, end_int, start_clock, end_clock, 60),
            # Daily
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
                "capacity_combined": self._capacity_for_name("combined"),
            },
            "intervals": intervals,
        }