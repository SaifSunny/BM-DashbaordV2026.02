# app/services/count_late_drinks_orders.py

from __future__ import annotations

import ast
import os
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config import Config
from app.models import Order, Selection, RestaurantSchedule


# --------------------------------------------------------
# CONSTANTS
# --------------------------------------------------------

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

MAX_ITEMS_PER_ORDER = 50

LATE_THRESHOLD_MINUTES = 8.0
OUTLIER_WAIT_CUTOFF_MINUTES = 35.0
MAX_REASONABLE_WAIT_MINUTES = 100.0

DEFAULT_CATEGORY_VALUE = "drinks"


class CountLateDrinksOrders:
    """
    Weekly late-order counts split by service (Breakfast/Lunch/etc) for Selection.category == category_value.

    UPDATED LOGIC (same as food service, but drinks category):
      - Drinks items are selections where selection.category == category_value (case-insensitive exact match)
      - Exclude selections where menuGroup/itemGroup are in EXCLUDED_GROUPS
      - For each order, pick the FIRST matching item by earliest modifiedDate
      - Wait = modifiedDate - createdDate of that first item
      - Late if wait > late_threshold_minutes
      - Remove outliers where wait > OUTLIER_WAIT_CUTOFF_MINUTES
      - No "Whole Day" in output
      - Weekly Monday–Sunday clipped
      - Include top 5 late orders per restaurant (all services combined)
    """

    def __init__(
        self,
        branch_guid: str,
        start_str: str,
        end_str: str,
        late_threshold_minutes: float = LATE_THRESHOLD_MINUTES,
        category_value: str = DEFAULT_CATEGORY_VALUE,
    ):
        self.branch_guid_raw = branch_guid or "all"
        self.branch_guid = self.branch_guid_raw.strip().lower()

        self.start_date: date = datetime.strptime(start_str, "%Y-%m-%d").date()
        self.end_date: date = datetime.strptime(end_str, "%Y-%m-%d").date()
        if self.end_date < self.start_date:
            raise ValueError("end_date must be >= start_date")

        self.late_threshold_minutes = float(late_threshold_minutes)
        self.category_value = (category_value or DEFAULT_CATEGORY_VALUE).strip().lower()

        self.engine = create_engine(Config.SQLALCHEMY_DATABASE_URI)
        self.SessionLocal = sessionmaker(bind=self.engine)

    # --------------------------------------------------------
    # Restaurants map
    # --------------------------------------------------------

    @staticmethod
    def _load_restaurants_map() -> Dict[str, str]:
        cfg_val = getattr(Config, "RESTAURANTS", None)
        if isinstance(cfg_val, dict) and cfg_val:
            return {str(k): str(v) for k, v in cfg_val.items()}

        raw = os.getenv("RESTAURANTS")
        if not raw:
            return {}

        try:
            parsed = ast.literal_eval(raw)
        except Exception as e:
            raise ValueError(f"Failed to parse RESTAURANTS env var: {e}") from e

        if not isinstance(parsed, dict):
            raise ValueError("RESTAURANTS env var must be a dict-like string")

        return {str(k): str(v) for k, v in parsed.items()}

    def _resolve_restaurants(self) -> List[Dict[str, str]]:
        restaurants_map = self._load_restaurants_map()

        if self.branch_guid in ("all", "combined"):
            if not restaurants_map:
                raise ValueError('branch_guid="all" requested but RESTAURANTS mapping is missing/empty')
            return [{"name": name, "guid": guid} for name, guid in restaurants_map.items()]

        name = None
        for n, g in restaurants_map.items():
            if g.strip().lower() == self.branch_guid.strip().lower():
                name = n
                break

        return [{"name": name or self.branch_guid_raw, "guid": self.branch_guid_raw}]

    # --------------------------------------------------------
    # Time / bucketing
    # --------------------------------------------------------

    @staticmethod
    def _parse_service_dt(date_str: str, time_str: Any) -> datetime:
        # time_str can be "07:00:00" or datetime.time -> str() is "07:00:00"
        return datetime.strptime(f"{date_str} {str(time_str)}", "%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _iter_week_ranges(start_date: date, end_date: date) -> List[Tuple[date, date]]:
        out: List[Tuple[date, date]] = []
        cur = start_date
        while cur <= end_date:
            days_until_sun = 6 - cur.weekday()
            wk_end = min(end_date, cur + timedelta(days=days_until_sun))
            out.append((cur, wk_end))
            cur = wk_end + timedelta(days=1)
        return out

    # --------------------------------------------------------
    # Selection / wait computation
    # --------------------------------------------------------

    @staticmethod
    def _diff_minutes(a: Optional[datetime], b: Optional[datetime]) -> Optional[float]:
        if not a or not b:
            return None
        return (b - a).total_seconds() / 60.0

    @staticmethod
    def _is_excluded(menu_group: Optional[str], item_group: Optional[str]) -> bool:
        mg = (menu_group or "").strip().lower()
        ig = (item_group or "").strip().lower()
        return mg in EXCLUDED_GROUPS or ig in EXCLUDED_GROUPS

    def _matches_category(self, category: Optional[str]) -> bool:
        return (category or "").strip().lower() == self.category_value

    def _compute_order_wait_and_first_item(
        self, selects: List[Selection]
    ) -> Tuple[Optional[float], Optional[Selection]]:
        """
        - Filter to selections where selection.category == self.category_value
        - Exclude itemGroup/menuGroup in EXCLUDED_GROUPS
        - Pick earliest modifiedDate among remaining
        - Wait = modifiedDate - createdDate
        """
        first_item: Optional[Selection] = None
        first_modified: Optional[datetime] = None

        for s in selects:
            if not getattr(s, "createdDate", None) or not getattr(s, "modifiedDate", None):
                continue

            if self._is_excluded(getattr(s, "menuGroup", None), getattr(s, "itemGroup", None)):
                continue

            if not self._matches_category(getattr(s, "category", None)):
                continue

            if first_modified is None or s.modifiedDate < first_modified:
                first_modified = s.modifiedDate
                first_item = s

        if not first_item:
            return None, None

        w = self._diff_minutes(first_item.createdDate, first_item.modifiedDate)
        if w is None:
            return None, first_item

        if w <= 0 or w > MAX_REASONABLE_WAIT_MINUTES:
            return None, first_item

        return float(w), first_item

    # --------------------------------------------------------
    # Schedules / services
    # --------------------------------------------------------

    def _get_services_for_day(self, session, restaurant_guid: str, day: date) -> List[Any]:
        weekday = day.strftime("%A")
        schedules = (
            session.query(RestaurantSchedule)
            .filter_by(restaurantGuid=restaurant_guid, scheduleDay=weekday)
            .all()
        )
        return list(schedules) if schedules else []

    # --------------------------------------------------------
    # Order detail formatting
    # --------------------------------------------------------

    @staticmethod
    def _fmt_dt(dt: Optional[datetime]) -> Optional[str]:
        return dt.isoformat() if dt else None

    def _build_order_detail(
        self,
        o: Order,
        first_item: Optional[Selection],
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
                "selection_guid": getattr(first_item, "selection_guid", None) if first_item else None,
                "displayName": getattr(first_item, "displayName", None) if first_item else None,
                "category": getattr(first_item, "category", None) if first_item else None,
                "menuGroup": getattr(first_item, "menuGroup", None) if first_item else None,
                "itemGroup": getattr(first_item, "itemGroup", None) if first_item else None,
                "createdDate": self._fmt_dt(getattr(first_item, "createdDate", None)) if first_item else None,
                "modifiedDate": self._fmt_dt(getattr(first_item, "modifiedDate", None)) if first_item else None,
            },
            "wait_minutes": round(float(wait_minutes), 2),
        }

    # --------------------------------------------------------
    # Day processing
    # --------------------------------------------------------

    def process_day(self, restaurant_guid: str, day: date) -> Dict[str, Any]:
        session = self.SessionLocal()
        date_str = day.strftime("%Y-%m-%d")

        try:
            services = self._get_services_for_day(session, restaurant_guid, day)
            if not services:
                return {}

            opens = [svc.serviceOpenTime for svc in services]
            closes = [svc.serviceCloseTime for svc in services]
            full_start = self._parse_service_dt(date_str, min(opens))
            full_end = self._parse_service_dt(date_str, max(closes))

            orders = (
                session.query(Order)
                .filter(
                    Order.openedDate >= full_start,
                    Order.openedDate <= full_end,
                    Order.restaurant_guid == restaurant_guid,
                )
                .all()
            )

            service_windows: List[Dict[str, Any]] = []
            by_service: Dict[str, Any] = {}

            for svc in services:
                svc_start = self._parse_service_dt(date_str, svc.serviceOpenTime)
                svc_end = self._parse_service_dt(date_str, svc.serviceCloseTime)
                service_windows.append({"name": svc.serviceName, "start": svc_start, "end": svc_end})

                by_service[svc.serviceName] = {
                    "serviceOpenTime": str(svc.serviceOpenTime),
                    "serviceCloseTime": str(svc.serviceCloseTime),
                    "late_threshold_minutes": self.late_threshold_minutes,
                    "outlier_cutoff_minutes": OUTLIER_WAIT_CUTOFF_MINUTES,
                    "counts": {
                        "total_orders": 0,
                        "total_orders_after_outlier_removal": 0,
                        "late_orders": 0,
                        "late_pct": 0.0,
                    },
                    "drinks_wait": {"late_avg_minutes": None},
                    "_late_wait_total": 0.0,
                    "_late_wait_count": 0,
                }

            late_details_all_day: List[Dict[str, Any]] = []

            if not orders:
                for svc_name in list(by_service.keys()):
                    by_service[svc_name].pop("_late_wait_total", None)
                    by_service[svc_name].pop("_late_wait_count", None)
                return {"by_service": by_service, "late_details_all_day": late_details_all_day}

            order_ids = [o.order_guid for o in orders]
            selections = (
                session.query(Selection)
                .filter(Selection.order_guid.in_(order_ids))
                .all()
            )

            selects_by_order: Dict[str, List[Selection]] = {}
            for s in selections:
                selects_by_order.setdefault(s.order_guid, []).append(s)

            def pick_service_name(earliest_item_dt: datetime) -> Optional[str]:
                for w in service_windows:
                    if w["start"] <= earliest_item_dt <= w["end"]:
                        return w["name"]
                return None

            for o in orders:
                selects = selects_by_order.get(o.order_guid, [])
                if not selects:
                    continue

                total_qty = sum((getattr(s, "quantity", 0) or 0) for s in selects)
                if total_qty > MAX_ITEMS_PER_ORDER:
                    continue

                created_times = [s.createdDate for s in selects if getattr(s, "createdDate", None)]
                if not created_times:
                    continue

                earliest_item_dt = min(created_times)
                svc_name = pick_service_name(earliest_item_dt)
                if not svc_name or svc_name not in by_service:
                    continue

                by_service[svc_name]["counts"]["total_orders"] += 1

                wait_mins, first_item = self._compute_order_wait_and_first_item(selects)
                if wait_mins is None:
                    continue

                if wait_mins > OUTLIER_WAIT_CUTOFF_MINUTES:
                    continue

                by_service[svc_name]["counts"]["total_orders_after_outlier_removal"] += 1

                if wait_mins > self.late_threshold_minutes:
                    by_service[svc_name]["counts"]["late_orders"] += 1
                    by_service[svc_name]["_late_wait_total"] += float(wait_mins)
                    by_service[svc_name]["_late_wait_count"] += 1
                    late_details_all_day.append(self._build_order_detail(o, first_item, wait_mins))

            for svc_name, block in by_service.items():
                total_after = int(block["counts"]["total_orders_after_outlier_removal"])
                late_orders = int(block["counts"]["late_orders"])

                block["counts"]["late_pct"] = (
                    round((late_orders / total_after) * 100.0, 2) if total_after else 0.0
                )

                if block["_late_wait_count"] > 0:
                    block["drinks_wait"]["late_avg_minutes"] = round(
                        block["_late_wait_total"] / block["_late_wait_count"], 2
                    )
                else:
                    block["drinks_wait"]["late_avg_minutes"] = None

                block.pop("_late_wait_total", None)
                block.pop("_late_wait_count", None)

            return {"by_service": by_service, "late_details_all_day": late_details_all_day}

        finally:
            session.close()

    # --------------------------------------------------------
    # Weekly aggregation utilities (same as food)
    # --------------------------------------------------------

    @staticmethod
    def _min_time_str(a: Optional[str], b: Optional[str]) -> Optional[str]:
        if a is None:
            return b
        if b is None:
            return a
        return min(a, b)

    @staticmethod
    def _max_time_str(a: Optional[str], b: Optional[str]) -> Optional[str]:
        if a is None:
            return b
        if b is None:
            return a
        return max(a, b)

    def _build_service_acc(self, open_time: Optional[str], close_time: Optional[str]) -> Dict[str, Any]:
        return {
            "serviceOpenTime": open_time,
            "serviceCloseTime": close_time,
            "late_threshold_minutes": self.late_threshold_minutes,
            "outlier_cutoff_minutes": OUTLIER_WAIT_CUTOFF_MINUTES,
            "counts": {
                "total_orders": 0,
                "total_orders_after_outlier_removal": 0,
                "late_orders": 0,
                "late_pct": 0.0,
            },
            "drinks_wait": {"late_avg_minutes": None},
            "_late_wait_total": 0.0,
            "_late_wait_count": 0,
        }

    def _merge_day_service_into_week(self, week_svc: Dict[str, Any], day_svc: Dict[str, Any]) -> None:
        week_svc["serviceOpenTime"] = self._min_time_str(
            week_svc.get("serviceOpenTime"), day_svc.get("serviceOpenTime")
        )
        week_svc["serviceCloseTime"] = self._max_time_str(
            week_svc.get("serviceCloseTime"), day_svc.get("serviceCloseTime")
        )

        week_svc["counts"]["total_orders"] += int(day_svc["counts"]["total_orders"])
        week_svc["counts"]["total_orders_after_outlier_removal"] += int(
            day_svc["counts"]["total_orders_after_outlier_removal"]
        )
        week_svc["counts"]["late_orders"] += int(day_svc["counts"]["late_orders"])

        late_cnt = int(day_svc["counts"]["late_orders"])
        late_avg = day_svc.get("drinks_wait", {}).get("late_avg_minutes")
        if late_cnt > 0 and late_avg is not None:
            week_svc["_late_wait_total"] += float(late_avg) * late_cnt
            week_svc["_late_wait_count"] += late_cnt

    def _finalize_services_block(self, by_service: Dict[str, Any]) -> None:
        for _, svc in by_service.items():
            total_after = int(svc["counts"]["total_orders_after_outlier_removal"])
            late_orders = int(svc["counts"]["late_orders"])
            svc["counts"]["late_pct"] = (
                round((late_orders / total_after) * 100.0, 2) if total_after else 0.0
            )

            if svc["_late_wait_count"] > 0:
                svc["drinks_wait"]["late_avg_minutes"] = round(
                    svc["_late_wait_total"] / svc["_late_wait_count"], 2
                )
            else:
                svc["drinks_wait"]["late_avg_minutes"] = None

            svc.pop("_late_wait_total", None)
            svc.pop("_late_wait_count", None)

    @staticmethod
    def _build_week_block(wk_start: date, wk_end: date) -> Dict[str, Any]:
        return {
            "week_start": wk_start.isoformat(),
            "week_end": wk_end.isoformat(),
            "summary": {
                "total_orders": 0,
                "total_orders_after_outlier_removal": 0,
                "late_orders": 0,
                "late_pct": 0.0,
            },
            "by_service": {},
        }

    @staticmethod
    def _finalize_week_summary(week_block: Dict[str, Any]) -> None:
        wk_total = sum(int(s["counts"]["total_orders"]) for s in week_block["by_service"].values())
        wk_after = sum(
            int(s["counts"]["total_orders_after_outlier_removal"]) for s in week_block["by_service"].values()
        )
        wk_late = sum(int(s["counts"]["late_orders"]) for s in week_block["by_service"].values())
        wk_pct = round((wk_late / wk_after) * 100.0, 2) if wk_after else 0.0

        week_block["summary"] = {
            "total_orders": wk_total,
            "total_orders_after_outlier_removal": wk_after,
            "late_orders": wk_late,
            "late_pct": wk_pct,
        }

    # --------------------------------------------------------
    # Build weekly output for a single restaurant guid
    # --------------------------------------------------------

    def build_weekly_for_restaurant(self, restaurant_guid: str) -> Dict[str, Any]:
        weeks = self._iter_week_ranges(self.start_date, self.end_date)
        weeks_out: List[Dict[str, Any]] = []

        restaurant_late_details_all: List[Dict[str, Any]] = []

        for wk_start, wk_end in weeks:
            week_block = self._build_week_block(wk_start, wk_end)
            by_service_acc: Dict[str, Any] = {}

            d = wk_start
            while d <= wk_end:
                day_pack = self.process_day(restaurant_guid, d)
                day_by_service = (day_pack or {}).get("by_service") or {}
                restaurant_late_details_all.extend((day_pack or {}).get("late_details_all_day") or [])

                for svc_name, day_svc in day_by_service.items():
                    if (svc_name or "").strip().lower() == "whole day":
                        continue

                    if svc_name not in by_service_acc:
                        by_service_acc[svc_name] = self._build_service_acc(
                            day_svc.get("serviceOpenTime"),
                            day_svc.get("serviceCloseTime"),
                        )

                    self._merge_day_service_into_week(by_service_acc[svc_name], day_svc)

                d += timedelta(days=1)

            self._finalize_services_block(by_service_acc)
            week_block["by_service"] = by_service_acc
            self._finalize_week_summary(week_block)
            weeks_out.append(week_block)

        r_total = sum(w["summary"]["total_orders"] for w in weeks_out)
        r_after = sum(w["summary"]["total_orders_after_outlier_removal"] for w in weeks_out)
        r_late = sum(w["summary"]["late_orders"] for w in weeks_out)
        r_pct = round((r_late / r_after) * 100.0, 2) if r_after else 0.0

        top_late_all = sorted(restaurant_late_details_all, key=lambda x: x["wait_minutes"], reverse=True)[:5]

        return {
            "restaurant_guid": restaurant_guid,
            "summary": {
                "total_orders": r_total,
                "total_orders_after_outlier_removal": r_after,
                "late_orders": r_late,
                "late_pct": r_pct,
                "late_top_5": top_late_all,
            },
            "weeks": weeks_out,
        }

    # --------------------------------------------------------
    # Combine many restaurant weekly outputs into an "ALL" aggregate
    # --------------------------------------------------------

    def build_weekly_combined(self, restaurant_weeklies: List[Dict[str, Any]]) -> Dict[str, Any]:
        if not restaurant_weeklies:
            return {
                "restaurant_guid": "ALL",
                "summary": {
                    "total_orders": 0,
                    "total_orders_after_outlier_removal": 0,
                    "late_orders": 0,
                    "late_pct": 0.0,
                },
                "weeks": [],
            }

        weeks = self._iter_week_ranges(self.start_date, self.end_date)
        combined_weeks: List[Dict[str, Any]] = []

        for wk_idx, (wk_start, wk_end) in enumerate(weeks):
            combined_week = self._build_week_block(wk_start, wk_end)
            by_service_acc: Dict[str, Any] = {}

            for r in restaurant_weeklies:
                r_weeks = r.get("weeks", [])
                if wk_idx >= len(r_weeks):
                    continue

                r_week = r_weeks[wk_idx]
                for svc_name, svc_block in (r_week.get("by_service") or {}).items():
                    if (svc_name or "").strip().lower() == "whole day":
                        continue

                    if svc_name not in by_service_acc:
                        by_service_acc[svc_name] = {
                            "serviceOpenTime": svc_block.get("serviceOpenTime"),
                            "serviceCloseTime": svc_block.get("serviceCloseTime"),
                            "late_threshold_minutes": self.late_threshold_minutes,
                            "outlier_cutoff_minutes": OUTLIER_WAIT_CUTOFF_MINUTES,
                            "counts": {
                                "total_orders": 0,
                                "total_orders_after_outlier_removal": 0,
                                "late_orders": 0,
                                "late_pct": 0.0,
                            },
                            "drinks_wait": {"late_avg_minutes": None},
                            "_late_wait_total": 0.0,
                            "_late_wait_count": 0,
                        }

                    by_service_acc[svc_name]["serviceOpenTime"] = self._min_time_str(
                        by_service_acc[svc_name].get("serviceOpenTime"),
                        svc_block.get("serviceOpenTime"),
                    )
                    by_service_acc[svc_name]["serviceCloseTime"] = self._max_time_str(
                        by_service_acc[svc_name].get("serviceCloseTime"),
                        svc_block.get("serviceCloseTime"),
                    )

                    tot = int((svc_block.get("counts") or {}).get("total_orders", 0))
                    tot_after = int((svc_block.get("counts") or {}).get("total_orders_after_outlier_removal", 0))
                    late = int((svc_block.get("counts") or {}).get("late_orders", 0))
                    by_service_acc[svc_name]["counts"]["total_orders"] += tot
                    by_service_acc[svc_name]["counts"]["total_orders_after_outlier_removal"] += tot_after
                    by_service_acc[svc_name]["counts"]["late_orders"] += late

                    late_avg = (svc_block.get("drinks_wait") or {}).get("late_avg_minutes")
                    if late > 0 and late_avg is not None:
                        by_service_acc[svc_name]["_late_wait_total"] += float(late_avg) * late
                        by_service_acc[svc_name]["_late_wait_count"] += late

            self._finalize_services_block(by_service_acc)
            combined_week["by_service"] = by_service_acc
            self._finalize_week_summary(combined_week)
            combined_weeks.append(combined_week)

        all_total = sum(w["summary"]["total_orders"] for w in combined_weeks)
        all_after = sum(w["summary"]["total_orders_after_outlier_removal"] for w in combined_weeks)
        all_late = sum(w["summary"]["late_orders"] for w in combined_weeks)
        all_pct = round((all_late / all_after) * 100.0, 2) if all_after else 0.0

        return {
            "restaurant_guid": "ALL",
            "summary": {
                "total_orders": all_total,
                "total_orders_after_outlier_removal": all_after,
                "late_orders": all_late,
                "late_pct": all_pct,
            },
            "weeks": combined_weeks,
        }

    # --------------------------------------------------------
    # Main
    # --------------------------------------------------------

    def run(self) -> Dict[str, Any]:
        restaurants = self._resolve_restaurants()

        result: Dict[str, Any] = {
            "params": {
                "branch_guid": self.branch_guid_raw,
                "start_date": self.start_date.isoformat(),
                "end_date": self.end_date.isoformat(),
                "late_threshold_minutes": self.late_threshold_minutes,
                "outlier_cutoff_minutes": OUTLIER_WAIT_CUTOFF_MINUTES,
                "category_value": self.category_value,
                "excluded_groups": sorted(list(EXCLUDED_GROUPS)),
                "week_definition": "Monday-Sunday (clipped to requested range)",
                "whole_day_included": False,
            },
            "summary": {
                "total_orders": 0,
                "total_orders_after_outlier_removal": 0,
                "late_orders": 0,
                "late_pct": 0.0,
            },
            "restaurants": {},
        }

        restaurant_weeklies: List[Dict[str, Any]] = []

        for r in restaurants:
            r_name = r["name"]
            r_guid = r["guid"]

            r_weekly = self.build_weekly_for_restaurant(r_guid)
            restaurant_weeklies.append(r_weekly)
            result["restaurants"][r_name] = r_weekly

        if self.branch_guid in ("all", "combined"):
            result["combined"] = self.build_weekly_combined(restaurant_weeklies)

        if "combined" in result:
            t_total = int(result["combined"]["summary"]["total_orders"])
            t_after = int(result["combined"]["summary"]["total_orders_after_outlier_removal"])
            t_late = int(result["combined"]["summary"]["late_orders"])
        else:
            only_rest = next(iter(result["restaurants"].values()), None)
            t_total = int((only_rest or {}).get("summary", {}).get("total_orders", 0))
            t_after = int((only_rest or {}).get("summary", {}).get("total_orders_after_outlier_removal", 0))
            t_late = int((only_rest or {}).get("summary", {}).get("late_orders", 0))

        result["summary"]["total_orders"] = t_total
        result["summary"]["total_orders_after_outlier_removal"] = t_after
        result["summary"]["late_orders"] = t_late
        result["summary"]["late_pct"] = round((t_late / t_after) * 100.0, 2) if t_after else 0.0

        return result