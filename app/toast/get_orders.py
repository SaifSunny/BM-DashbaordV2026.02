# app/toast/get_orders.py
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, time as dtime
from typing import Any, Dict, List, Optional, Set, Tuple

import requests
from sqlalchemy import create_engine, func, tuple_
from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.orm import scoped_session, sessionmaker

from app.models import (
    Base,
    Check,
    MenuItem,
    Order,
    OrderModifier,
    Payment,
    RestaurantSchedule,
    Selection,
    ToastEmployee,
    ToastOrderDiscount,
)
from app.toast.orders import ToastOrders
from config import Config


# --------------------------------------------------------------
# CONSTANTS
# --------------------------------------------------------------
FETCH_START_HOUR = 7
FETCH_START_MINUTE = 0
FETCH_END_HOUR = 23
FETCH_END_MINUTE = 59

DEFAULT_MAX_WORKERS = 5

# For scheduled runs every 15 minutes:
# fetch slightly more than 15m so late-arriving / just-closed orders are not missed.
DEFAULT_LOOKBACK_MINUTES = 20
DEFAULT_OVERLAP_MINUTES = 5

DB_IN_CHUNK_SIZE = 1500
NETWORK_RETRIES = 4
NETWORK_RETRY_DELAY = 3
NETWORK_BACKOFF = 2


class ToastOrdersSaver:
    """
    Fetch orders from Toast and save:
      - orders
      - checks
      - selections
      - payments
      - modifiers
      - discounts

    FIXES IN THIS VERSION
    ---------------------
    1) Adds rolling window support for 15-minute schedulers:
       - fetch_recent_closed_orders_parallel()
       - includes configurable overlap to avoid missing orders

    2) Keeps today-until-now mode:
       - fetch_today_until_now_parallel()

    3) More robust datetime parsing.

    4) Chunked DB existing-record lookups to avoid very large IN queries.

    5) Existing Order / Check / Selection rows do NOT block child saving.

    6) Discount inserts are isolated with SAVEPOINT so one bad row
       does not roll back the full restaurant transaction.

    7) Better retries and safer session handling.
    """

    def __init__(self, restaurant_guid: Optional[str] = None):
        self.engine = create_engine(
            Config.SQLALCHEMY_DATABASE_URI,
            pool_size=10,
            max_overflow=20,
            pool_pre_ping=True,
            pool_recycle=3600,
        )
        Base.metadata.create_all(self.engine)

        session_factory = sessionmaker(
            bind=self.engine,
            autoflush=False,
            expire_on_commit=False,
        )
        self.Session = scoped_session(session_factory)

        self.restaurant_guid = restaurant_guid
        self.menu_cache: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
        self.employee_name_cache: Dict[Tuple[str, str], Optional[str]] = {}

    # --------------------------------------------------------------
    # Time window helpers
    # --------------------------------------------------------------
    @staticmethod
    def _to_toast_ts(dt: datetime) -> str:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.000-0000")

    @staticmethod
    def _utc_now() -> datetime:
        return datetime.utcnow()

    def _today_start_dt(self, now_utc: Optional[datetime] = None) -> datetime:
        now = now_utc or self._utc_now()
        return datetime.combine(now.date(), dtime(FETCH_START_HOUR, FETCH_START_MINUTE, 0))

    def _today_end_cap_dt(self, now_utc: Optional[datetime] = None) -> datetime:
        now = now_utc or self._utc_now()
        return datetime.combine(now.date(), dtime(FETCH_END_HOUR, FETCH_END_MINUTE, 59))

    def build_today_window_until_now(
        self,
        now_utc: Optional[datetime] = None,
    ) -> Optional[Tuple[str, str]]:
        """
        Returns (start_str, end_str) for:
          today 07:00 -> now (UTC), capped at 23:59:59

        If now is before 07:00, returns None.
        """
        now = now_utc or self._utc_now()

        day_start = self._today_start_dt(now)
        day_end_cap = self._today_end_cap_dt(now)

        if now < day_start:
            return None

        end_dt = min(now, day_end_cap)
        if end_dt <= day_start:
            return None

        return self._to_toast_ts(day_start), self._to_toast_ts(end_dt)

    def build_recent_window(
        self,
        now_utc: Optional[datetime] = None,
        lookback_minutes: int = DEFAULT_LOOKBACK_MINUTES,
        overlap_minutes: int = DEFAULT_OVERLAP_MINUTES,
        clamp_to_today_start: bool = True,
    ) -> Optional[Tuple[str, str]]:
        """
        Rolling window intended for scheduled runs every 15 minutes.

        Example:
          scheduler runs every 15 min
          lookback=20
          overlap=5
          => fetch last 25 minutes

        This helps avoid missing recently closed orders due to:
          - API delays
          - order close / payment timing drift
          - scheduler jitter

        If clamp_to_today_start=True, start will not go before today's 07:00 UTC.
        """
        now = now_utc or self._utc_now()
        day_start = self._today_start_dt(now)
        day_end_cap = self._today_end_cap_dt(now)

        if now < day_start:
            return None

        end_dt = min(now, day_end_cap)
        start_dt = end_dt - timedelta(minutes=(lookback_minutes + overlap_minutes))

        if clamp_to_today_start and start_dt < day_start:
            start_dt = day_start

        if end_dt <= start_dt:
            return None

        return self._to_toast_ts(start_dt), self._to_toast_ts(end_dt)

    # --------------------------------------------------------------
    # Basic helpers
    # --------------------------------------------------------------
    @staticmethod
    def _num(val, default=0.0) -> float:
        if val is None or val == "":
            return float(default)
        try:
            return float(val)
        except Exception:
            return float(default)

    @staticmethod
    def _time_to_str(val) -> Optional[str]:
        if val is None:
            return None
        if isinstance(val, str):
            s = val.strip()
            return s + ":00" if len(s) == 5 else s
        if isinstance(val, dtime):
            return val.strftime("%H:%M:%S")
        if isinstance(val, timedelta):
            secs = int(val.total_seconds()) % (24 * 3600)
            h = secs // 3600
            m = (secs % 3600) // 60
            s = secs % 60
            return f"{h:02d}:{m:02d}:{s:02d}"
        return str(val)

    def parse_datetime(self, dt_str: Any) -> Optional[datetime]:
        """
        Handles Toast timestamps like:
          2025-10-11T10:11:42.610+0000
          2025-10-11T10:11:42.610+00:00
          2025-10-11T10:11:42+0000
          2025-10-11T10:11:42Z

        Returns naive datetime in UTC-like form (timezone removed).
        """
        if not dt_str:
            return None

        s = str(dt_str).strip()
        if not s:
            return None

        s = s.replace("Z", "+00:00")

        # Normalize +0000 -> +00:00
        if len(s) >= 5 and (s[-5] in ["+", "-"]) and s[-3] != ":":
            s = s[:-5] + s[-5:-2] + ":" + s[-2:]

        # Try fromisoformat first
        try:
            parsed = datetime.fromisoformat(s)
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone().replace(tzinfo=None)
            return parsed
        except Exception:
            pass

        # Fall back to stripping timezone manually
        base = s
        if "+" in s[10:]:
            base = s.split("+", 1)[0]
        else:
            tz_minus_pos = s.rfind("-")
            if tz_minus_pos > 10:
                base = s[:tz_minus_pos]

        for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(base, fmt)
            except ValueError:
                continue

        return None

    @staticmethod
    def safe_field(field: Any, max_len: Optional[int] = None) -> Optional[str]:
        if field is None:
            return None

        if isinstance(field, dict):
            val = field.get("name") or field.get("displayName")
        else:
            val = str(field)

        if val is None:
            return None

        val = val.strip()
        if max_len and len(val) > max_len:
            val = val[:max_len]
        return val or None

    def fetch_with_retry(self, func, retries=NETWORK_RETRIES, delay=NETWORK_RETRY_DELAY, backoff=NETWORK_BACKOFF):
        last_error = None
        for attempt in range(1, retries + 1):
            try:
                return func()
            except requests.RequestException as e:
                last_error = e
                print(f"⚠️ Network error (attempt {attempt}/{retries}): {e}")
            except Exception as e:
                # Toast wrapper may throw non-requests exceptions too
                last_error = e
                print(f"⚠️ Fetch error (attempt {attempt}/{retries}): {e}")

            if attempt < retries:
                sleep_for = delay * (backoff ** (attempt - 1))
                time.sleep(sleep_for)

        raise last_error

    @staticmethod
    def db_retry(func):
        def wrapper(self, *args, **kwargs):
            last_error = None
            for attempt in range(1, 4):
                try:
                    return func(self, *args, **kwargs)
                except (InterfaceError, OperationalError) as e:
                    last_error = e
                    print(f"⚠️ DB error (attempt {attempt}/3): {e}")
                    time.sleep(2)
            raise last_error
        return wrapper

    # --------------------------------------------------------------
    # Closed-order helpers
    # --------------------------------------------------------------
    def _resolve_effective_closed_dt(self, order_obj: Dict[str, Any]) -> Optional[datetime]:
        """
        Treat an order as closed if ANY of the following exists:
          - order.closedDate
          - order.paidDate
          - any check.closedDate
          - any check.paidDate
        """
        candidates: List[datetime] = []

        for field_name in ("closedDate", "paidDate"):
            dt = self.parse_datetime(order_obj.get(field_name))
            if dt:
                candidates.append(dt)

        for c in order_obj.get("checks", []) or []:
            if not isinstance(c, dict):
                continue
            for field_name in ("closedDate", "paidDate"):
                dt = self.parse_datetime(c.get(field_name))
                if dt:
                    candidates.append(dt)

        return max(candidates) if candidates else None

    # --------------------------------------------------------------
    # Business day + service helpers
    # --------------------------------------------------------------
    @staticmethod
    def _normalize_business_day(day: Optional[str]) -> Optional[str]:
        if not day:
            return None
        s = str(day).strip()
        if not s:
            return None
        return s[:1].upper() + s[1:].lower()

    def _resolve_business_day(self, o: Dict[str, Any]) -> str:
        bd = self._normalize_business_day(o.get("businessDay"))
        if bd:
            return bd

        created_dt = self.parse_datetime(o.get("createdDate"))
        if created_dt:
            return created_dt.strftime("%A")

        opened_dt = self.parse_datetime(o.get("openedDate"))
        if opened_dt:
            return opened_dt.strftime("%A")

        closed_dt = self._resolve_effective_closed_dt(o)
        if closed_dt:
            return closed_dt.strftime("%A")

        return "Unknown"

    def _resolve_reference_time(self, o: Dict[str, Any]) -> Optional[datetime]:
        created_dt = self.parse_datetime(o.get("createdDate"))
        if created_dt:
            return created_dt
        opened_dt = self.parse_datetime(o.get("openedDate"))
        if opened_dt:
            return opened_dt
        return self._resolve_effective_closed_dt(o)

    def find_service_for_order(
        self,
        session,
        restaurant_guid: str,
        business_day: str,
        ref_dt: Optional[datetime],
    ) -> str:
        try:
            business_day_norm = self._normalize_business_day(business_day) or "Unknown"

            schedules = (
                session.query(RestaurantSchedule)
                .filter_by(restaurantGuid=restaurant_guid, scheduleDay=business_day_norm)
                .all()
            )

            if not schedules or not ref_dt:
                return "Unknown"

            opened_time = ref_dt.time()

            for sch in schedules:
                try:
                    o_str = self._time_to_str(getattr(sch, "serviceOpenTime", None))
                    c_str = self._time_to_str(getattr(sch, "serviceCloseTime", None))
                    if not o_str or not c_str:
                        continue

                    o_t = datetime.strptime(o_str, "%H:%M:%S").time()
                    c_t = datetime.strptime(c_str, "%H:%M:%S").time()

                    # Normal same-day service
                    if o_t <= c_t and o_t <= opened_time < c_t:
                        return sch.serviceName

                    # Overnight service crossing midnight
                    if c_t < o_t and (opened_time >= o_t or opened_time < c_t):
                        return sch.serviceName
                except Exception:
                    continue

        except Exception as e:
            print(f"⚠️ Service lookup failed: {e}")

        return "Unknown"

    # --------------------------------------------------------------
    # Menu helpers
    # --------------------------------------------------------------
    def get_menu_info(self, session, display_name: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
        if not display_name:
            return None, None

        key = display_name.lower().strip()
        if key in self.menu_cache:
            return self.menu_cache[key]

        try:
            row = (
                session.query(MenuItem.menuGroupName, MenuItem.menuName)
                .filter(func.lower(MenuItem.name) == key)
                .first()
            )
            if row:
                self.menu_cache[key] = (row.menuGroupName, row.menuName)
                return row.menuGroupName, row.menuName
        except Exception as e:
            print(f"⚠️ Menu lookup failed for {display_name}: {e}")

        self.menu_cache[key] = (None, None)
        return None, None

    # --------------------------------------------------------------
    # Category helper
    # --------------------------------------------------------------
    @staticmethod
    def infer_category(
        menu_group: Optional[str],
        item_group: Optional[str],
        display_name: Optional[str],
    ) -> Optional[str]:
        mg = (menu_group or "").lower()
        ig = (item_group or "").lower()
        dn = (display_name or "").lower()

        drinks_tokens = [
            "drink", "drinks", "cocktail", "wine", "beer", "spirits",
            "soft", "juice", "coffee", "tea", "bar"
        ]
        food_tokens = [
            "food", "breakfast", "brunch", "lunch", "dinner",
            "menu", "kitchen", "dessert", "sides", "main"
        ]

        if any(t in mg for t in drinks_tokens) or any(t in ig for t in drinks_tokens):
            return "drinks"
        if any(t in mg for t in food_tokens) or any(t in ig for t in food_tokens):
            return "food"
        if "menu" in ig or "menu" in mg:
            return "food"
        if any(t in dn for t in drinks_tokens):
            return "drinks"
        if any(t in dn for t in food_tokens):
            return "food"

        return "drinks"

    # --------------------------------------------------------------
    # Employee helpers
    # --------------------------------------------------------------
    def _get_employee_chosen_name(
        self,
        session,
        restaurant_guid: str,
        employee_guid: Optional[str],
    ) -> Optional[str]:
        if not employee_guid:
            return None

        key = (restaurant_guid, employee_guid)
        if key in self.employee_name_cache:
            return self.employee_name_cache[key]

        try:
            row = (
                session.query(ToastEmployee.chosenName)
                .filter(
                    ToastEmployee.restaurant_guid == restaurant_guid,
                    ToastEmployee.employee_guid == employee_guid,
                )
                .first()
            )
            chosen = row[0] if row else None
            chosen = self.safe_field(chosen)
            self.employee_name_cache[key] = chosen
            return chosen
        except Exception:
            self.employee_name_cache[key] = None
            return None

    # --------------------------------------------------------------
    # Chunk helpers
    # --------------------------------------------------------------
    @staticmethod
    def _chunk_list(values: List[Any], chunk_size: int = DB_IN_CHUNK_SIZE) -> List[List[Any]]:
        return [values[i:i + chunk_size] for i in range(0, len(values), chunk_size)]

    def _existing_scalar_values(
        self,
        session,
        model_col,
        values: List[str],
        chunk_size: int = DB_IN_CHUNK_SIZE,
    ) -> Set[str]:
        existing: Set[str] = set()
        if not values:
            return existing

        deduped = list({v for v in values if v})
        for chunk in self._chunk_list(deduped, chunk_size):
            rows = session.query(model_col).filter(model_col.in_(chunk)).all()
            existing.update(r[0] for r in rows if r and r[0])

        return existing

    def _existing_modifier_pairs(
        self,
        session,
        pairs: List[Tuple[str, str]],
        chunk_size: int = DB_IN_CHUNK_SIZE,
    ) -> Set[Tuple[str, str]]:
        existing: Set[Tuple[str, str]] = set()
        if not pairs:
            return existing

        deduped = list(set(pairs))
        for chunk in self._chunk_list(deduped, chunk_size):
            rows = (
                session.query(OrderModifier.order_guid, OrderModifier.modifier_guid)
                .filter(tuple_(OrderModifier.order_guid, OrderModifier.modifier_guid).in_(chunk))
                .all()
            )
            existing.update((r, m) for (r, m) in rows)

        return existing

    def _existing_discount_guids(
        self,
        session,
        applied_guids: List[str],
        chunk_size: int = DB_IN_CHUNK_SIZE,
    ) -> Set[str]:
        existing: Set[str] = set()
        if not applied_guids:
            return existing

        deduped = list({g for g in applied_guids if g})
        for chunk in self._chunk_list(deduped, chunk_size):
            rows = (
                session.query(ToastOrderDiscount.applied_discount_guid)
                .filter(ToastOrderDiscount.applied_discount_guid.in_(chunk))
                .all()
            )
            existing.update(r[0] for r in rows if r and r[0])

        return existing

    # --------------------------------------------------------------
    # Discounts helpers
    # --------------------------------------------------------------
    @staticmethod
    def _extract_approver_guid(d: Dict[str, Any]) -> Optional[str]:
        a = d.get("approver") or {}
        if not isinstance(a, dict):
            return None
        return a.get("guid")

    def _build_discount_row(
        self,
        session,
        restaurant_guid: str,
        order_guid: str,
        check_guid: Optional[str],
        selection_guid: Optional[str],
        discount_level: str,
        d: Dict[str, Any],
    ) -> ToastOrderDiscount:
        discount_obj = d.get("discount") or {}
        discount_guid = discount_obj.get("guid") if isinstance(discount_obj, dict) else None

        approver_guid = self.safe_field(self._extract_approver_guid(d))
        approver_name = self._get_employee_chosen_name(session, restaurant_guid, approver_guid)

        trigger_quantity = None
        triggers = d.get("triggers") or []
        if isinstance(triggers, list) and triggers:
            t0 = triggers[0] or {}
            trigger_quantity = t0.get("quantity")

        return ToastOrderDiscount(
            restaurant_guid=restaurant_guid,
            order_guid=order_guid,
            check_guid=check_guid,
            selection_guid=selection_guid,
            applied_discount_guid=d.get("guid"),
            discount_guid=discount_guid,
            name=self.safe_field(d.get("name")),
            entity_type=self.safe_field(d.get("entityType")),
            discount_type=self.safe_field(d.get("discountType")),
            discount_percent=self._num(d.get("discountPercent"), 0.0)
            if d.get("discountPercent") is not None
            else None,
            discount_amount=self._num(d.get("discountAmount"), 0.0)
            if d.get("discountAmount") is not None
            else None,
            non_tax_discount_amount=self._num(d.get("nonTaxDiscountAmount"), 0.0)
            if d.get("nonTaxDiscountAmount") is not None
            else None,
            processing_state=self.safe_field(d.get("processingState")),
            applied_discount_reason=self.safe_field(d.get("appliedDiscountReason")),
            applied_promo_code=self.safe_field(d.get("appliedPromoCode")),
            approver_guid=approver_guid,
            approver_name=approver_name,
            trigger_quantity=self._num(trigger_quantity, 0.0)
            if trigger_quantity is not None
            else None,
            discount_level=discount_level,
        )

    # --------------------------------------------------------------
    # Main fetch/save
    # --------------------------------------------------------------
    @db_retry
    def fetch_and_save_for_restaurant(
        self,
        restaurant_name: str,
        restaurant_guid: str,
        start_date: str,
        end_date: str,
    ) -> Dict[str, Any]:
        """
        start_date/end_date are Toast ISO strings.

        Saves effectively CLOSED orders.
        """
        session = self.Session()
        start_time = time.time()

        stats = {
            "api_orders_total": 0,
            "api_closed_orders": 0,
            "skipped_missing_order_guid": 0,
            "skipped_not_effectively_closed": 0,
            "orders_existing": 0,
            "checks_existing": 0,
            "selections_existing": 0,
            "payments_existing": 0,
            "modifiers_existing": 0,
            "discounts_attempted": 0,
            "discounts_saved": 0,
            "discounts_ignored": 0,
        }

        toast_orders = ToastOrders(restaurant_guid=restaurant_guid)

        try:
            data = self.fetch_with_retry(
                lambda: toast_orders.get_orders(start_date=start_date, end_date=end_date)
            )
        except Exception as e:
            session.close()
            return {
                "restaurant": restaurant_name,
                "status": "error",
                "message": f"Toast fetch failed: {e}",
                "stats": stats,
                "start": start_date,
                "end": end_date,
            }

        if not isinstance(data, dict):
            session.close()
            return {
                "restaurant": restaurant_name,
                "status": "error",
                "message": "Toast response was not a dict.",
                "stats": stats,
                "start": start_date,
                "end": end_date,
            }

        if data.get("status") != "success":
            session.close()
            return {
                "restaurant": restaurant_name,
                "status": "error",
                "message": data.get("message") or "Toast returned non-success status.",
                "stats": stats,
                "start": start_date,
                "end": end_date,
            }

        api_orders_all = data.get("orders", []) or []
        stats["api_orders_total"] = len(api_orders_all)

        if not api_orders_all:
            session.close()
            return {
                "restaurant": restaurant_name,
                "status": "empty",
                "stats": stats,
                "start": start_date,
                "end": end_date,
            }

        # Keep effectively closed orders only
        api_orders: List[Dict[str, Any]] = []
        for o in api_orders_all:
            if not isinstance(o, dict):
                continue

            if self._resolve_effective_closed_dt(o):
                api_orders.append(o)
            else:
                stats["skipped_not_effectively_closed"] += 1

        stats["api_closed_orders"] = len(api_orders)

        if not api_orders:
            session.close()
            return {
                "restaurant": restaurant_name,
                "status": "success",
                "saved_orders": 0,
                "saved_checks": 0,
                "saved_selections": 0,
                "saved_payments": 0,
                "saved_modifiers": 0,
                "saved_discounts": 0,
                "message": "No effectively CLOSED orders in this window.",
                "stats": stats,
                "start": start_date,
                "end": end_date,
            }

        orders_bulk: List[Order] = []
        checks_bulk: List[Check] = []
        selections_bulk: List[Selection] = []
        payments_bulk: List[Payment] = []
        modifiers_bulk: List[OrderModifier] = []
        discounts_bulk: List[ToastOrderDiscount] = []

        order_guids_in_api: List[str] = []
        check_guids_in_api: List[str] = []
        selection_guids_in_api: List[str] = []
        payment_guids_in_api: List[str] = []
        modifier_pairs: List[Tuple[str, str]] = []
        discount_guids: List[str] = []

        # Collect identifiers first
        for o in api_orders:
            order_guid = o.get("order_guid") or o.get("guid")
            if not order_guid:
                continue

            order_guids_in_api.append(order_guid)

            for c in o.get("checks", []) or []:
                if not isinstance(c, dict):
                    continue

                cg = c.get("guid")
                if cg:
                    check_guids_in_api.append(cg)

                for p in c.get("payments", []) or []:
                    if not isinstance(p, dict):
                        continue
                    pg = p.get("guid")
                    if pg:
                        payment_guids_in_api.append(pg)

                for d in c.get("appliedDiscounts", []) or []:
                    if isinstance(d, dict) and d.get("guid"):
                        discount_guids.append(d["guid"])

                for s in c.get("selections", []) or []:
                    if not isinstance(s, dict):
                        continue

                    sg = s.get("guid")
                    if sg:
                        selection_guids_in_api.append(sg)

                    for d in s.get("appliedDiscounts", []) or []:
                        if isinstance(d, dict) and d.get("guid"):
                            discount_guids.append(d["guid"])

                    for m in s.get("modifiers", []) or []:
                        if not isinstance(m, dict):
                            continue
                        mg = self.safe_field(m.get("guid"))
                        if mg:
                            modifier_pairs.append((order_guid, mg))

        existing_order_guids = self._existing_scalar_values(session, Order.order_guid, order_guids_in_api)
        existing_check_guids = self._existing_scalar_values(session, Check.check_guid, check_guids_in_api)
        existing_selection_guids = self._existing_scalar_values(session, Selection.selection_guid, selection_guids_in_api)
        existing_payment_guids = self._existing_scalar_values(session, Payment.guid, payment_guids_in_api)
        existing_modifier_pairs = self._existing_modifier_pairs(session, modifier_pairs)
        existing_discount_guids = self._existing_discount_guids(session, discount_guids)

        seen_orders_bulk: Set[str] = set()
        seen_checks_bulk: Set[str] = set()
        seen_selections_bulk: Set[str] = set()
        seen_payments_bulk: Set[str] = set()
        seen_modifier_pairs_bulk: Set[Tuple[str, str]] = set()
        seen_discount_guids_bulk: Set[str] = set()

        for o in api_orders:
            try:
                order_guid = o.get("order_guid") or o.get("guid")
                if not order_guid:
                    stats["skipped_missing_order_guid"] += 1
                    continue

                effective_closed_dt = self._resolve_effective_closed_dt(o)
                if not effective_closed_dt:
                    stats["skipped_not_effectively_closed"] += 1
                    continue

                business_day = self._resolve_business_day(o)
                ref_dt = self._resolve_reference_time(o)
                service_name = self.find_service_for_order(session, restaurant_guid, business_day, ref_dt)

                order_has_discounts = 0
                order_has_modifiers = 0

                order_exists = order_guid in existing_order_guids
                if order_exists:
                    stats["orders_existing"] += 1

                for c in o.get("checks", []) or []:
                    if not isinstance(c, dict):
                        continue

                    check_guid = c.get("guid")
                    if not check_guid:
                        continue

                    check_applied_discounts = c.get("appliedDiscounts") or []
                    check_has_discounts = 1 if isinstance(check_applied_discounts, list) and check_applied_discounts else 0
                    check_has_modifiers = 0

                    if check_has_discounts:
                        order_has_discounts = 1
                        for d in check_applied_discounts:
                            if not isinstance(d, dict):
                                continue

                            d_guid = d.get("guid")
                            if not d_guid:
                                continue

                            if d_guid in existing_discount_guids or d_guid in seen_discount_guids_bulk:
                                stats["discounts_ignored"] += 1
                                continue

                            discounts_bulk.append(
                                self._build_discount_row(
                                    session=session,
                                    restaurant_guid=restaurant_guid,
                                    order_guid=order_guid,
                                    check_guid=check_guid,
                                    selection_guid=None,
                                    discount_level="CHECK",
                                    d=d,
                                )
                            )
                            seen_discount_guids_bulk.add(d_guid)

                    check_exists = check_guid in existing_check_guids or check_guid in seen_checks_bulk
                    if check_exists:
                        stats["checks_existing"] += 1
                        try:
                            session.query(Check).filter(Check.check_guid == check_guid).update(
                                {
                                    Check.serviceName: self.safe_field(c.get("serviceName") or service_name),
                                    Check.has_discounts: check_has_discounts,
                                    Check.has_modifiers: check_has_modifiers,
                                    Check.closedDate: self.parse_datetime(c.get("closedDate")) or effective_closed_dt,
                                    Check.paidDate: self.parse_datetime(c.get("paidDate")),
                                },
                                synchronize_session=False,
                            )
                        except Exception:
                            pass
                    else:
                        checks_bulk.append(
                            Check(
                                order_guid=order_guid,
                                check_guid=check_guid,
                                amount=self._num(c.get("amount"), 0),
                                closedDate=self.parse_datetime(c.get("closedDate")) or effective_closed_dt,
                                createdDate=self.parse_datetime(c.get("createdDate")),
                                modifiedDate=self.parse_datetime(c.get("modifiedDate")),
                                openedDate=self.parse_datetime(c.get("openedDate")),
                                paidDate=self.parse_datetime(c.get("paidDate")),
                                tabName=self.safe_field(c.get("tabName")),
                                taxAmount=self._num(c.get("taxAmount"), 0),
                                totalAmount=self._num(c.get("totalAmount"), 0),
                                totalServiceCharges=self._num(c.get("totalServiceCharges"), 0),
                                serviceName=self.safe_field(c.get("serviceName") or service_name),
                                serviceOpenTime=self.safe_field(c.get("serviceOpenTime")),
                                serviceCloseTime=self.safe_field(c.get("serviceCloseTime")),
                                has_discounts=check_has_discounts,
                                has_modifiers=check_has_modifiers,
                            )
                        )
                        seen_checks_bulk.add(check_guid)

                    for s in c.get("selections", []) or []:
                        if not isinstance(s, dict):
                            continue

                        sel_guid = s.get("guid")
                        if not sel_guid:
                            continue

                        sel_applied_discounts = s.get("appliedDiscounts") or []
                        sel_has_discounts = 1 if isinstance(sel_applied_discounts, list) and sel_applied_discounts else 0

                        mods = s.get("modifiers") or []
                        sel_has_modifiers = 1 if isinstance(mods, list) and mods else 0

                        if sel_has_discounts:
                            order_has_discounts = 1
                            check_has_discounts = 1

                            for d in sel_applied_discounts:
                                if not isinstance(d, dict):
                                    continue

                                d_guid = d.get("guid")
                                if not d_guid:
                                    continue

                                if d_guid in existing_discount_guids or d_guid in seen_discount_guids_bulk:
                                    stats["discounts_ignored"] += 1
                                    continue

                                discounts_bulk.append(
                                    self._build_discount_row(
                                        session=session,
                                        restaurant_guid=restaurant_guid,
                                        order_guid=order_guid,
                                        check_guid=check_guid,
                                        selection_guid=sel_guid,
                                        discount_level="ITEM",
                                        d=d,
                                    )
                                )
                                seen_discount_guids_bulk.add(d_guid)

                        if sel_has_modifiers:
                            order_has_modifiers = 1
                            check_has_modifiers = 1

                        display = self.safe_field(s.get("displayName"))
                        item_group = self.safe_field(s.get("itemGroup"))
                        menu_group = self.safe_field(s.get("menuGroup"))

                        if (not item_group) or (not menu_group):
                            cached_group, cached_name = self.get_menu_info(session, display)
                            item_group = item_group or cached_name
                            menu_group = menu_group or cached_group

                        api_category = self.safe_field(s.get("category"))
                        category = api_category or self.infer_category(menu_group, item_group, display)

                        selection_exists = sel_guid in existing_selection_guids or sel_guid in seen_selections_bulk
                        if selection_exists:
                            stats["selections_existing"] += 1
                            try:
                                session.query(Selection).filter(Selection.selection_guid == sel_guid).update(
                                    {
                                        Selection.itemGroup: item_group,
                                        Selection.menuGroup: menu_group,
                                        Selection.category: category,
                                        Selection.has_discounts: sel_has_discounts,
                                        Selection.has_modifiers: sel_has_modifiers,
                                        Selection.modifiedDate: self.parse_datetime(s.get("modifiedDate")),
                                    },
                                    synchronize_session=False,
                                )
                            except Exception:
                                pass
                        else:
                            selections_bulk.append(
                                Selection(
                                    order_guid=order_guid,
                                    check_guid=check_guid,
                                    selection_guid=sel_guid,
                                    createdDate=self.parse_datetime(s.get("createdDate")),
                                    modifiedDate=self.parse_datetime(s.get("modifiedDate")),
                                    diningOption=self.safe_field(s.get("diningOption")),
                                    displayName=display,
                                    itemGroup=item_group,
                                    menuGroup=menu_group,
                                    category=category,
                                    preDiscountPrice=self._num(s.get("preDiscountPrice"), 0),
                                    price=self._num(s.get("price"), 0),
                                    quantity=self._num(s.get("quantity"), 0),
                                    receiptLinePrice=self._num(s.get("receiptLinePrice"), 0),
                                    tax=self._num(s.get("tax"), 0),
                                    has_discounts=sel_has_discounts,
                                    has_modifiers=sel_has_modifiers,
                                )
                            )
                            seen_selections_bulk.add(sel_guid)

                        if isinstance(mods, list) and mods:
                            option_name = display
                            selection_menu_group_name = menu_group

                            for m in mods:
                                if not isinstance(m, dict):
                                    continue

                                modifier_guid = self.safe_field(m.get("guid"))
                                display_name = self.safe_field(m.get("displayName"))
                                if not modifier_guid:
                                    continue

                                pair = (order_guid, modifier_guid)
                                if pair in existing_modifier_pairs or pair in seen_modifier_pairs_bulk:
                                    stats["modifiers_existing"] += 1
                                    continue

                                item_obj = m.get("item") or {}
                                option_group_obj = m.get("optionGroup") or {}

                                menu_item_guid = self.safe_field(item_obj.get("guid"))
                                menu_item_multi_location_id = self.safe_field(item_obj.get("multiLocationId"))
                                option_group_guid = self.safe_field(option_group_obj.get("guid"))
                                option_group_multi_location_id = self.safe_field(option_group_obj.get("multiLocationId"))

                                is_allergy = 1 if "allergy" in (display_name or "").lower() else 0

                                modifiers_bulk.append(
                                    OrderModifier(
                                        order_guid=order_guid,
                                        modifier_guid=modifier_guid,
                                        display_name=display_name,
                                        option_name=option_name,
                                        menu_group_name=selection_menu_group_name,
                                        menu_item_guid=menu_item_guid,
                                        menu_item_multi_location_id=menu_item_multi_location_id,
                                        option_group_guid=option_group_guid,
                                        option_group_multi_location_id=option_group_multi_location_id,
                                        pre_discount_price=self._num(m.get("preDiscountPrice"), 0.0),
                                        price=self._num(m.get("price"), 0.0),
                                        receipt_line_price=self._num(m.get("receiptLinePrice"), 0.0),
                                        quantity=int(self._num(m.get("quantity"), 1)),
                                        selection_type=self.safe_field(m.get("selectionType")),
                                        created_at=self.parse_datetime(m.get("createdDate")),
                                        modified_at=self.parse_datetime(m.get("modifiedDate")),
                                        inserted_at=datetime.utcnow(),
                                        is_allergy=is_allergy,
                                    )
                                )
                                seen_modifier_pairs_bulk.add(pair)

                    # After selections loop, update existing check modifiers/discount flags too
                    if check_exists:
                        try:
                            session.query(Check).filter(Check.check_guid == check_guid).update(
                                {
                                    Check.has_discounts: check_has_discounts,
                                    Check.has_modifiers: check_has_modifiers,
                                },
                                synchronize_session=False,
                            )
                        except Exception:
                            pass

                    for p in c.get("payments", []) or []:
                        if not isinstance(p, dict):
                            continue

                        pay_guid = p.get("guid")
                        if not pay_guid:
                            continue

                        payment_exists = pay_guid in existing_payment_guids or pay_guid in seen_payments_bulk
                        if payment_exists:
                            stats["payments_existing"] += 1
                            continue

                        payments_bulk.append(
                            Payment(
                                guid=pay_guid,
                                order_guid=order_guid,
                                check_guid=check_guid,
                                amount=self._num(p.get("amount"), 0),
                                cardEntryMode=self.safe_field(p.get("cardEntryMode")),
                                cardType=self.safe_field(p.get("cardType")),
                                last4Digits=self.safe_field(p.get("last4Digits")),
                                originalProcessingFee=self._num(p.get("originalProcessingFee"), 0.0)
                                if p.get("originalProcessingFee") is not None
                                else None,
                                paidBusinessDate=p.get("paidBusinessDate"),
                                paidDate=self.parse_datetime(p.get("paidDate")),
                                refund=self.safe_field(p.get("refund")) if not isinstance(p.get("refund"), dict) else None,
                                refundStatus=self.safe_field(p.get("refundStatus")),
                                server=self.safe_field(p.get("server")),
                                tipAmount=self._num(p.get("tipAmount"), 0),
                                type=self.safe_field(p.get("type")),
                            )
                        )
                        seen_payments_bulk.add(pay_guid)

                if not order_exists and order_guid not in seen_orders_bulk:
                    orders_bulk.append(
                        Order(
                            restaurant_guid=restaurant_guid,
                            order_guid=order_guid,
                            businessDate=o.get("businessDate"),
                            businessDay=business_day,
                            closedDate=effective_closed_dt,
                            createdDate=self.parse_datetime(o.get("createdDate")),
                            diningOption=self.safe_field(o.get("diningOption")),
                            modifiedDate=self.parse_datetime(o.get("modifiedDate")),
                            numberOfGuests=o.get("numberOfGuests"),
                            openedDate=self.parse_datetime(o.get("openedDate")),
                            paidDate=self.parse_datetime(o.get("paidDate")),
                            restaurantService=service_name,
                            revenueCenter=self.safe_field(o.get("revenueCenter")),
                            server=self.safe_field(o.get("server")),
                            serviceArea=self.safe_field(o.get("serviceArea")),
                            table_name=self.safe_field(o.get("table")),
                            has_discounts=order_has_discounts,
                            has_modifiers=order_has_modifiers,
                        )
                    )
                    seen_orders_bulk.add(order_guid)
                else:
                    try:
                        session.query(Order).filter(Order.order_guid == order_guid).update(
                            {
                                Order.closedDate: effective_closed_dt,
                                Order.paidDate: self.parse_datetime(o.get("paidDate")),
                                Order.restaurantService: service_name,
                                Order.has_discounts: order_has_discounts,
                                Order.has_modifiers: order_has_modifiers,
                                Order.businessDay: business_day,
                                Order.modifiedDate: self.parse_datetime(o.get("modifiedDate")),
                            },
                            synchronize_session=False,
                        )
                    except Exception:
                        pass

            except Exception as e:
                print(f"⚠️ Error parsing order {o.get('order_guid') or o.get('guid')}: {e}")
                continue

        try:
            if orders_bulk:
                session.bulk_save_objects(orders_bulk)

            if checks_bulk:
                session.bulk_save_objects(checks_bulk)

            if selections_bulk:
                session.bulk_save_objects(selections_bulk)

            if payments_bulk:
                session.bulk_save_objects(payments_bulk)

            if modifiers_bulk:
                session.bulk_save_objects(modifiers_bulk)

            if discounts_bulk:
                for drow in discounts_bulk:
                    stats["discounts_attempted"] += 1
                    try:
                        with session.begin_nested():
                            session.add(drow)
                            session.flush()
                            stats["discounts_saved"] += 1
                    except IntegrityError:
                        stats["discounts_ignored"] += 1
                        continue
                    except SQLAlchemyError as e:
                        stats["discounts_ignored"] += 1
                        print(f"⚠️ Discount insert skipped ({restaurant_name}): {e}")
                        continue

            session.commit()

            elapsed = time.time() - start_time
            print(
                f"✅ {restaurant_name}: saved "
                f"{len(orders_bulk)} orders, {len(checks_bulk)} checks, "
                f"{len(selections_bulk)} selections, {len(payments_bulk)} payments, "
                f"{len(modifiers_bulk)} modifiers, {stats['discounts_saved']} discounts "
                f"in {elapsed:.1f}s | window {start_date} -> {end_date}"
            )

        except SQLAlchemyError as e:
            session.rollback()
            print(f"❌ Commit failed for {restaurant_name}: {e}")
            return {
                "restaurant": restaurant_name,
                "status": "error",
                "message": str(e),
                "stats": stats,
                "start": start_date,
                "end": end_date,
            }
        finally:
            session.close()

        return {
            "restaurant": restaurant_name,
            "status": "success",
            "saved_orders": len(orders_bulk),
            "saved_checks": len(checks_bulk),
            "saved_selections": len(selections_bulk),
            "saved_payments": len(payments_bulk),
            "saved_modifiers": len(modifiers_bulk),
            "saved_discounts": stats["discounts_saved"],
            "stats": stats,
            "start": start_date,
            "end": end_date,
        }

    # --------------------------------------------------------------
    # Parallel fetch
    # --------------------------------------------------------------
    def fetch_orders_parallel(
        self,
        start_date: str,
        end_date: str,
        restaurants: Optional[Dict[str, str]] = None,
        max_workers: int = DEFAULT_MAX_WORKERS,
    ) -> Dict[str, Any]:
        """
        If restaurants is None, uses Config.RESTAURANTS.
        """
        if restaurants is None:
            restaurants = Config.RESTAURANTS or {}

        results: Dict[str, Any] = {}
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(
                    self.fetch_and_save_for_restaurant,
                    name,
                    guid,
                    start_date,
                    end_date,
                ): name
                for name, guid in restaurants.items()
            }

            for future in as_completed(futures):
                name = futures[future]
                try:
                    results[name] = future.result()
                except Exception as e:
                    results[name] = {
                        "restaurant": name,
                        "status": "error",
                        "message": str(e),
                        "start": start_date,
                        "end": end_date,
                    }

        return results

    # --------------------------------------------------------------
    # Convenience: whole day 07:00 -> now
    # --------------------------------------------------------------
    def fetch_today_until_now_parallel(
        self,
        restaurants: Optional[Dict[str, str]] = None,
        max_workers: int = DEFAULT_MAX_WORKERS,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Fetches today 07:00 -> now.
        Useful for manual backfill / catch-up runs.
        """
        win = self.build_today_window_until_now(now_utc=now_utc)
        if not win:
            return {
                "status": "skipped",
                "message": "Now is before 07:00 UTC; nothing to fetch.",
            }

        start_date, end_date = win
        results = self.fetch_orders_parallel(
            start_date=start_date,
            end_date=end_date,
            restaurants=restaurants,
            max_workers=max_workers,
        )
        return {
            "status": "success",
            "mode": "today_until_now",
            "start": start_date,
            "end": end_date,
            "results": results,
        }

    # --------------------------------------------------------------
    # Convenience: rolling window for scheduler every 15 min
    # --------------------------------------------------------------
    def fetch_recent_closed_orders_parallel(
        self,
        restaurants: Optional[Dict[str, str]] = None,
        max_workers: int = DEFAULT_MAX_WORKERS,
        now_utc: Optional[datetime] = None,
        lookback_minutes: int = DEFAULT_LOOKBACK_MINUTES,
        overlap_minutes: int = DEFAULT_OVERLAP_MINUTES,
    ) -> Dict[str, Any]:
        """
        Recommended for a scheduler that runs every 15 minutes.

        Default behavior:
          - fetches last 25 minutes (20 + 5 overlap)
          - dedupe is handled by existing GUID checks in DB
          - avoids missing recently closed orders

        Example scheduler use:
            saver = ToastOrdersSaver()
            saver.fetch_recent_closed_orders_parallel()
        """
        win = self.build_recent_window(
            now_utc=now_utc,
            lookback_minutes=lookback_minutes,
            overlap_minutes=overlap_minutes,
            clamp_to_today_start=True,
        )
        if not win:
            return {
                "status": "skipped",
                "message": "Now is before 07:00 UTC; nothing to fetch.",
            }

        start_date, end_date = win
        results = self.fetch_orders_parallel(
            start_date=start_date,
            end_date=end_date,
            restaurants=restaurants,
            max_workers=max_workers,
        )
        return {
            "status": "success",
            "mode": "recent_window",
            "start": start_date,
            "end": end_date,
            "lookback_minutes": lookback_minutes,
            "overlap_minutes": overlap_minutes,
            "results": results,
        }