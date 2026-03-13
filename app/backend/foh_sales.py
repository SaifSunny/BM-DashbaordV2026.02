# app/services/server_sales_service.py
from __future__ import annotations

import os
import json
from collections import defaultdict
from datetime import datetime, timedelta, time as dtime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.models import Order, RestaurantSchedule, Selection


class ServerSalesService:
    """
    Server sales (revenue + covers + SPH) by service window, per-restaurant and combined.

    Revenue source:
      - Order + Selection join (sum Selection.price)
      - Selection.category split (food/drinks)

    Covers source:
      - Order.numberOfGuests (covers)

    Attribution:
      - Each order is counted once per service per day (overlap check with service window).
      - "Whole Day" is counted once per day using merged (union) service windows to avoid overlap double-counting.

    SPH:
      - total_sph  = net_revenue / covers
      - food_sph   = food_revenue / covers
      - drinks_sph = drinks_revenue / covers

    Output:
      {
        status, range, summary,
        data: {
          days_count,
          combined: { totals, services: { serviceName: { totals, servers: [ ... ] } } },
          restaurants: { restaurantName: { totals, services: { ... } } }
        }
      }

    Notes:
      - Server name comes from Order.server (fallback "Unknown")
      - Only orders within businessDate range and with a valid opened/close are used
    """

    WHOLE_DAY_SERVICE_NAME = "Whole Day"
    TOP_N_SERVERS = int(os.getenv("SERVER_SALES_TOP_N", "50") or 50)

    MAX_GUESTS_PER_ORDER = 50  # safety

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

    @staticmethod
    def _clean_label(s: Optional[str]) -> str:
        if not s:
            return "Unknown"
        x = str(s).strip()
        return x if x else "Unknown"

    def _valid_covers(self, val: Any) -> float:
        """
        Covers must be >0 and not insane.
        """
        try:
            g = float(val or 0)
        except Exception:
            return 0.0
        if g <= 0 or g > float(self.MAX_GUESTS_PER_ORDER):
            return 0.0
        return g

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
    # DATA LOADERS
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
          "server": str,
          "covers": float,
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
                    "server": self._clean_label(getattr(o, "server", None)),
                    "covers": self._valid_covers(getattr(o, "numberOfGuests", None)),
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
    # OUTPUT FORMATTERS
    # ==========================================================
    @staticmethod
    def _zero_totals() -> Dict[str, float]:
        return {
            "net_revenue": 0.0,
            "food_revenue": 0.0,
            "drinks_revenue": 0.0,
            "covers": 0.0,
        }

    @staticmethod
    def _add_totals(dst: Dict[str, float], add: Dict[str, float]) -> None:
        dst["net_revenue"] += float(add.get("net_revenue", 0.0) or 0.0)
        dst["food_revenue"] += float(add.get("food_revenue", 0.0) or 0.0)
        dst["drinks_revenue"] += float(add.get("drinks_revenue", 0.0) or 0.0)
        dst["covers"] += float(add.get("covers", 0.0) or 0.0)

    @staticmethod
    def _sph(rev: float, covers: float) -> float:
        if not covers or covers <= 0:
            return 0.0
        return float(rev) / float(covers)

    def _round_totals(self, t: Dict[str, float]) -> Dict[str, float]:
        net = float(t.get("net_revenue", 0.0) or 0.0)
        food = float(t.get("food_revenue", 0.0) or 0.0)
        drinks = float(t.get("drinks_revenue", 0.0) or 0.0)
        covers = float(t.get("covers", 0.0) or 0.0)

        return {
            "net_revenue": round(net, 2),
            "food_revenue": round(food, 2),
            "drinks_revenue": round(drinks, 2),
            "covers": round(covers, 2),
            "total_sph": round(self._sph(net, covers), 4),
            "food_sph": round(self._sph(food, covers), 4),
            "drinks_sph": round(self._sph(drinks, covers), 4),
        }

    def _finalize_servers_list(self, servers_map: Dict[str, Dict[str, float]]) -> List[Dict[str, Any]]:
        """
        servers_map: server -> totals dict (includes covers)
        returns list sorted by net_revenue desc
        """
        rows: List[Dict[str, Any]] = []
        for sname, totals in servers_map.items():
            rows.append({"server": sname, "totals": self._round_totals(totals)})

        rows.sort(key=lambda r: float(r["totals"].get("net_revenue", 0.0) or 0.0), reverse=True)
        return rows[: max(1, int(self.TOP_N_SERVERS))]

    def _finalize_services_block(
        self,
        services_map: Dict[str, Dict[str, Dict[str, float]]],  # svc -> server -> totals
    ) -> Dict[str, Any]:
        block_totals = self._zero_totals()
        services_out: Dict[str, Any] = {}

        for svc in sorted(services_map.keys()):
            server_map = services_map[svc]

            svc_totals = self._zero_totals()
            for _server, totals in server_map.items():
                self._add_totals(svc_totals, totals)

            self._add_totals(block_totals, svc_totals)

            services_out[svc] = {
                "totals": self._round_totals(svc_totals),
                "servers": self._finalize_servers_list(server_map),
            }

        return {"totals": self._round_totals(block_totals), "services": services_out}

    # ==========================================================
    # CORE AGGREGATION
    # ==========================================================
    def _aggregate(
        self,
        order_map: Dict[str, Dict[str, Any]],
        schedules: Dict[str, Dict[str, List[RestaurantSchedule]]],
        start_clock: dtime,
        end_clock: dtime,
    ) -> Dict[str, Any]:
        """
        Produces per-restaurant + combined, service -> server totals (includes covers + sph later).
        """

        # per_restaurant[rname][svc][server] = totals
        per_restaurant: Dict[str, Dict[str, Dict[str, Dict[str, float]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(self._zero_totals))
        )

        # combined[svc][server] = totals
        combined: Dict[str, Dict[str, Dict[str, float]]] = defaultdict(
            lambda: defaultdict(self._zero_totals)
        )

        days_seen: set[int] = set()

        for _og, payload in order_map.items():
            o: Order = payload["order"]
            server_name = self._clean_label(payload.get("server"))

            covers = float(payload.get("covers") or 0.0)

            order_totals = {
                "net_revenue": float(payload.get("net_revenue") or 0.0),
                "food_revenue": float(payload.get("food_revenue") or 0.0),
                "drinks_revenue": float(payload.get("drinks_revenue") or 0.0),
                "covers": covers,
            }

            # If there's no revenue and no covers, skip
            if (
                order_totals["net_revenue"] == 0
                and order_totals["food_revenue"] == 0
                and order_totals["drinks_revenue"] == 0
                and order_totals["covers"] == 0
            ):
                continue

            open_dt = self.resolve_open(o)
            close_dt = self.resolve_close(o)
            if not open_dt or not close_dt:
                continue
            if close_dt < open_dt:
                open_dt, close_dt = close_dt, open_dt

            if not o.businessDate:
                continue

            cur_day = datetime.strptime(str(o.businessDate), "%Y%m%d")
            days_seen.add(o.businessDate)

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

                # overlap with window
                if not (open_dt < win_end and close_dt >= win_start):
                    continue

                self._add_totals(per_restaurant[rname][svc_name][server_name], order_totals)
                self._add_totals(combined[svc_name][server_name], order_totals)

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
                    self._add_totals(
                        per_restaurant[rname][self.WHOLE_DAY_SERVICE_NAME][server_name],
                        order_totals,
                    )
                    self._add_totals(
                        combined[self.WHOLE_DAY_SERVICE_NAME][server_name],
                        order_totals,
                    )

        restaurants_out: Dict[str, Any] = {}
        for rname in sorted(per_restaurant.keys()):
            restaurants_out[rname] = self._finalize_services_block(per_restaurant[rname])

        combined_out = self._finalize_services_block(combined)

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

        schedules = self._load_schedules(branches)
        order_map = self._load_order_map(branches, start_int, end_int)

        agg = self._aggregate(order_map, schedules, start_clock, end_clock)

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
                "total_days": int(agg.get("days_count") or 0),
                "orders_in_scope": len(order_map),
                "top_n_servers": int(self.TOP_N_SERVERS),
                "max_guests_per_order": int(self.MAX_GUESTS_PER_ORDER),
            },
            "data": {
                "days_count": agg["days_count"],
                "combined": agg["combined"],
                "restaurants": agg["restaurants"],
            },
        }