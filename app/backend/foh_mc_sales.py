# app/services/server_set_menu_sales_service.py
from __future__ import annotations

import os
import json
from collections import defaultdict
from datetime import datetime, timedelta, time as dtime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session
from sqlalchemy import or_

from app.models import Order, RestaurantSchedule, Selection


# --------------------------------------------------------
# CONSTANTS
# --------------------------------------------------------

WHOLE_DAY_SERVICE_NAME = "Whole Day"

MAX_GUESTS_PER_ORDER = int(os.getenv("SERVER_SET_MENU_MAX_GUESTS_PER_ORDER", "50") or 50)
TOP_N_SERVERS = int(os.getenv("SERVER_SET_MENU_TOP_N", "50") or 50)

# Canonical categories you want
CAT_MARCUS_CHOICE = "Marcus' Choice £42"
CAT_SET_MENU_42 = "Set Menu £42"
CAT_PRE_THEATRE_25 = "Pre-Theatre Set Menu £25"
CAT_SPECIAL_35 = "Special Set Menu £35"

# ItemGroup aliases -> canonical category
# ✅ Marcus Choice (BM) == Marcus' Choice £42 == Marcus' Choice (CW) == Marcus' Choice (BM)
# ✅ Set Menu (BM) == Set Menu £42
ITEMGROUP_TO_CATEGORY: Dict[str, str] = {
    # Marcus' Choice / Marcus Choice
    "marcus choice (bm)": CAT_MARCUS_CHOICE,
    "marcus' choice £42": CAT_MARCUS_CHOICE,
    "marcus' choice (cw)": CAT_MARCUS_CHOICE,
    "marcus' choice (bm)": CAT_MARCUS_CHOICE,

    # Set Menu 42
    "set menu (bm)": CAT_SET_MENU_42,
    "set menu £42": CAT_SET_MENU_42,

    # Pre-theatre 25
    "pre-theatre set menu £25": CAT_PRE_THEATRE_25,

    # Special 35
    "special set menu £35": CAT_SPECIAL_35,
    "special set menu £35, marcus' choice (cw), marcus' choice (bm)": CAT_SPECIAL_35,  # if your data is messy like that
}

ALL_CANON_CATEGORIES = [CAT_MARCUS_CHOICE, CAT_SET_MENU_42, CAT_PRE_THEATRE_25, CAT_SPECIAL_35]


class ServerSetMenuSalesService:
    """
    Server-wise Set Menu / Marcus' Choice performance per service + Whole Day, by restaurant and combined.

    Categories (canonical):
      - Marcus' Choice £42  (aliases: Marcus Choice (BM), Marcus' Choice £42, Marcus' Choice (CW), Marcus' Choice (BM))
      - Set Menu £42        (aliases: Set Menu (BM), Set Menu £42)
      - Pre-Theatre Set Menu £25
      - Special Set Menu £35

    Output shape:
      {
        status, range, summary,
        data: {
          days_count,
          combined: { totals, services: { svc: { totals, categories: { cat: { totals, servers:[...] } } } } },
          restaurants: { restName: same_shape }
        }
      }

    Covers:
      - uses Order.numberOfGuests (capped) per order
      - covers counted ONCE per order per category IF that order has >=1 selection in that category
      - so if an order contains both Marcus' Choice and Set Menu, its covers contribute to both categories.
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

    @staticmethod
    def _safe_int(val: Any, default: int = 0) -> int:
        try:
            n = int(val)
            return n
        except Exception:
            return default

    @staticmethod
    def normalize_itemgroup(itemgroup: Optional[str]) -> Optional[str]:
        if not itemgroup:
            return None
        k = str(itemgroup).strip().lower()
        return ITEMGROUP_TO_CATEGORY.get(k)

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
    # OUTPUT HELPERS
    # ==========================================================
    @staticmethod
    def _zero_totals() -> Dict[str, float]:
        return {"covers": 0.0, "revenue": 0.0, "sph": 0.0}

    @staticmethod
    def _add(dst: Dict[str, float], covers: float, revenue: float) -> None:
        dst["covers"] += float(covers or 0.0)
        dst["revenue"] += float(revenue or 0.0)

    @staticmethod
    def _finalize_totals(t: Dict[str, float]) -> Dict[str, float]:
        covers = float(t.get("covers", 0.0) or 0.0)
        revenue = float(t.get("revenue", 0.0) or 0.0)
        sph = (revenue / covers) if covers > 0 else 0.0
        return {"covers": int(round(covers)), "revenue": round(revenue, 2), "sph": round(sph, 4)}

    def _finalize_servers_list(self, servers_map: Dict[str, Dict[str, float]]) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for sname, totals in servers_map.items():
            rows.append({"server": sname, "totals": self._finalize_totals(totals)})
        rows.sort(key=lambda r: float(r["totals"].get("revenue", 0.0) or 0.0), reverse=True)
        return rows[: max(1, int(TOP_N_SERVERS))]

    def _finalize_category_block(self, server_map: Dict[str, Dict[str, float]]) -> Dict[str, Any]:
        totals = self._zero_totals()
        for _s, t in server_map.items():
            totals["covers"] += float(t.get("covers", 0.0) or 0.0)
            totals["revenue"] += float(t.get("revenue", 0.0) or 0.0)
        return {
            "totals": self._finalize_totals(totals),
            "servers": self._finalize_servers_list(server_map),
        }

    def _finalize_service_block(self, service_categories: Dict[str, Dict[str, Dict[str, float]]]) -> Dict[str, Any]:
        # service_categories[category][server] = totals
        categories_out: Dict[str, Any] = {}
        service_totals = self._zero_totals()

        # keep stable canonical order
        for cat in ALL_CANON_CATEGORIES:
            server_map = service_categories.get(cat) or {}
            cat_block = self._finalize_category_block(server_map)
            categories_out[cat] = cat_block

            service_totals["covers"] += float(cat_block["totals"]["covers"] or 0.0)
            service_totals["revenue"] += float(cat_block["totals"]["revenue"] or 0.0)

        return {
            "totals": self._finalize_totals(service_totals),
            "categories": categories_out,
        }

    def _finalize_scope_block(self, scope_services: Dict[str, Dict[str, Dict[str, Dict[str, float]]]]) -> Dict[str, Any]:
        # scope_services[service][category][server] = totals
        out_services: Dict[str, Any] = {}
        scope_totals = self._zero_totals()

        for svc in sorted(scope_services.keys()):
            svc_block = self._finalize_service_block(scope_services[svc])
            out_services[svc] = svc_block
            scope_totals["covers"] += float(svc_block["totals"]["covers"] or 0.0)
            scope_totals["revenue"] += float(svc_block["totals"]["revenue"] or 0.0)

        return {"totals": self._finalize_totals(scope_totals), "services": out_services}

    # ==========================================================
    # LOADERS
    # ==========================================================
    def _load_schedules(self, branches: List[str]) -> Dict[str, Dict[str, List[RestaurantSchedule]]]:
        schedules = defaultdict(lambda: defaultdict(list))
        rows = (
            self.session.query(RestaurantSchedule)
            .filter(RestaurantSchedule.restaurantGuid.in_(branches))
            .all()
        )
        for s in rows:
            key = (s.scheduleDay or "").strip()
            schedules[s.restaurantGuid][key].append(s)
        return schedules

    def _load_order_itemgroup_map(
        self,
        branches: List[str],
        start_int: int,
        end_int: int,
    ) -> Dict[str, Dict[str, Any]]:
        """
        order_guid -> {
          "order": Order,
          "server": str,
          "covers": int,
          "cat_rev": { canonical_cat: revenue_float },
          "cat_present": set(canonical_cat)
        }
        Only includes selections whose itemGroup maps to one of our canonical categories.
        """
        # build list of raw itemGroups we accept (keys of ITEMGROUP_TO_CATEGORY)
        raw_groups = list(ITEMGROUP_TO_CATEGORY.keys())

        # Selection.itemGroup matching should be exact; but your DB may store exact strings with case.
        # We'll use lower() compare in python by fetching candidates with OR (best-effort).
        # If your DB collation is case-insensitive, .in_(...) is enough.
        q = (
            self.session.query(Order, Selection)
            .join(Selection, Selection.order_guid == Order.order_guid)
            .filter(
                Order.restaurant_guid.in_(branches),
                Order.businessDate >= start_int,
                Order.businessDate <= end_int,
                Selection.itemGroup.isnot(None),
            )
        )

        order_map: Dict[str, Dict[str, Any]] = {}

        for o, s in q.all():
            og = o.order_guid
            if not og:
                continue

            cat = self.normalize_itemgroup(getattr(s, "itemGroup", None))
            if not cat:
                continue

            if og not in order_map:
                guests = self._safe_int(getattr(o, "numberOfGuests", None), 0)
                if guests < 0:
                    guests = 0
                if guests > MAX_GUESTS_PER_ORDER:
                    guests = MAX_GUESTS_PER_ORDER

                order_map[og] = {
                    "order": o,
                    "server": self._clean_label(getattr(o, "server", None)),
                    "covers": guests,
                    "cat_rev": defaultdict(float),
                    "cat_present": set(),
                }

            price = self._num(getattr(s, "price", None), 0.0)
            order_map[og]["cat_rev"][cat] += price
            order_map[og]["cat_present"].add(cat)

        return order_map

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
        per_restaurant[rest][service][category][server] -> totals(covers,revenue)
        combined[service][category][server] -> totals
        """
        per_restaurant = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: defaultdict(self._zero_totals))))
        combined = defaultdict(lambda: defaultdict(lambda: defaultdict(self._zero_totals)))
        days_seen: set[int] = set()

        for _og, payload in order_map.items():
            o: Order = payload["order"]
            if not o.businessDate:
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

            svc_rows = (
                schedules[o.restaurant_guid].get(weekday_full, [])
                + schedules[o.restaurant_guid].get(weekday_short, [])
                + schedules[o.restaurant_guid].get(weekday_short[:3], [])
            )
            if not svc_rows:
                continue

            rname = self.guid_to_name.get(o.restaurant_guid, o.restaurant_guid)
            server_name = self._clean_label(payload.get("server"))
            covers = int(payload.get("covers") or 0)

            # order categories present + revenue per category
            cat_present = payload.get("cat_present") or set()
            cat_rev = payload.get("cat_rev") or {}

            if not cat_present:
                continue

            # -------------------------
            # Per-service (count once per category per order per service)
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

                for cat in cat_present:
                    rev = float(cat_rev.get(cat, 0.0) or 0.0)
                    if rev == 0 and covers == 0:
                        continue

                    self._add(per_restaurant[rname][svc_name][cat][server_name], covers, rev)
                    self._add(combined[svc_name][cat][server_name], covers, rev)

            # -------------------------
            # Whole Day (merged windows, count once per category)
            # -------------------------
            merged_windows = self._merge_service_windows(svc_rows, cur_day, global_start, global_end)
            if merged_windows:
                chosen: Optional[Tuple[datetime, datetime]] = None
                for w_start, w_end in merged_windows:
                    if open_dt < w_end and close_dt >= w_start:
                        chosen = (w_start, w_end)
                        break

                if chosen:
                    for cat in cat_present:
                        rev = float(cat_rev.get(cat, 0.0) or 0.0)
                        if rev == 0 and covers == 0:
                            continue

                        self._add(per_restaurant[rname][WHOLE_DAY_SERVICE_NAME][cat][server_name], covers, rev)
                        self._add(combined[WHOLE_DAY_SERVICE_NAME][cat][server_name], covers, rev)

        restaurants_out: Dict[str, Any] = {}
        for rname in sorted(per_restaurant.keys()):
            restaurants_out[rname] = self._finalize_scope_block(per_restaurant[rname])

        combined_out = self._finalize_scope_block(combined)

        return {"days_count": len(days_seen), "combined": combined_out, "restaurants": restaurants_out}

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
        order_map = self._load_order_itemgroup_map(branches, start_int, end_int)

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
                "canonical_categories": ALL_CANON_CATEGORIES,
                "aliases_count": len(ITEMGROUP_TO_CATEGORY),
                "max_guests_per_order": int(MAX_GUESTS_PER_ORDER),
                "top_n_servers": int(TOP_N_SERVERS),
                "total_restaurants": len(branches),
                "total_days": int(agg.get("days_count") or 0),
                "orders_with_set_menu_items_in_scope": len(order_map),
            },
            "data": {
                "days_count": agg["days_count"],
                "combined": agg["combined"],
                "restaurants": agg["restaurants"],
            },
        }