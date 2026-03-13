# app/services/returning_customer_spend_insights.py
from __future__ import annotations

import os
import json
import re
from collections import defaultdict
from datetime import datetime, timedelta, time as dtime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import Order, Payment, Selection


# --------------------------------------------------------
# CONSTANTS
# --------------------------------------------------------

DATE_FMT = "%Y-%m-%d"

CARDTYPE_SKIP = {"", "UNKNOWN", "CASH"}

MAX_GUESTS_PER_ORDER = 50
MAX_QTY_PER_SELECTION_ROW = 50  # safety clamp per selection line

TOP_N = 20

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


class ReturningCustomerSpendInsightsService:
    """
    Returning customer spend insights (Food vs Drinks).

    Returning customer definition (within timeframe):
      - customer_key = (Payment.cardType, Payment.last4Digits)
      - returning if >= 2 DISTINCT orders in timeframe

    Data:
      - join Order <-> Payment by order_guid
      - join Order <-> Selection by order_guid (or orderGuid)
      - split Food vs Drinks using Selection.category

    Spend:
      ✅ Uses ONLY Selection.price (no qty multiplication)

    Also returns:
      - Item quantity totals (Food/Drinks/Total) based on Selection.quantity (or best available qty field)
      - Spend-per-head (SPH) alongside spend (already provided via "sph", plus alias "spend_per_head")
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

        self.restaurants: Dict[str, str] = restaurants
        self.guid_to_name: Dict[str, str] = {v: k for k, v in self.restaurants.items()}

        # Selection join field detection (order_guid vs orderGuid)
        if hasattr(Selection, "order_guid"):
            self.selection_order_guid_col = Selection.order_guid
        elif hasattr(Selection, "orderGuid"):
            self.selection_order_guid_col = getattr(Selection, "orderGuid")
        else:
            raise AttributeError("Selection model must have order_guid or orderGuid")

        # Spend expression (ONLY price)
        self.selection_price_expr = self._build_selection_price_expr()

        # Quantity expression (sum of qty field; NOT used to compute spend)
        self.selection_qty_expr = self._build_selection_qty_expr()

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

    def _resolve_branches(self, restaurant_guid: str) -> List[str]:
        rg = (restaurant_guid or "all").strip()
        if rg.lower() == "all":
            return [str(g) for g in self.restaurants.values()]

        if rg in self.guid_to_name or self._looks_like_guid(rg):
            return [rg]

        if rg in self.restaurants:
            return [str(self.restaurants[rg])]

        raise ValueError("Unknown restaurant_guid")

    @staticmethod
    def _norm_str(x: Any) -> str:
        return (x or "").strip()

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
    def _is_drink_category(cat: str) -> bool:
        c = (cat or "").strip().lower()
        drink_tokens = ("drink", "drinks", "beverage", "beverages", "bar", "alcohol", "cocktail", "wine", "beer")
        return any(tok in c for tok in drink_tokens)

    def _build_selection_price_expr(self):
        """
        Build SQL expression for spend amount using ONLY Selection.price.
        If Selection has a different price field, add it here.
        """
        if hasattr(Selection, "price"):
            return func.coalesce(getattr(Selection, "price"), 0.0)

        for name in ("unitPrice", "unit_price", "itemPrice", "item_price"):
            if hasattr(Selection, name):
                return func.coalesce(getattr(Selection, name), 0.0)

        # Fallback: constant 0 (keeps query valid)
        return func.coalesce(func.cast(0.0, type_=func.sum(0.0).type), 0.0)

    def _build_selection_qty_expr(self):
        """
        Build SQL expression for item quantity (Selection.quantity or common alternates).
        Clamped per selection row for safety.
        """
        qty_col = None

        for name in ("quantity", "qty", "itemQuantity", "item_quantity"):
            if hasattr(Selection, name):
                qty_col = getattr(Selection, name)
                break

        if qty_col is None:
            # If quantity doesn't exist, treat every selection row as qty=1
            base = func.cast(1, type_=func.sum(1).type)
        else:
            base = func.coalesce(qty_col, 0)

        # clamp 0..MAX_QTY_PER_SELECTION_ROW
        return func.least(func.greatest(base, 0), MAX_QTY_PER_SELECTION_ROW)

    # ==========================================================
    # RETURNING CUSTOMER ORDER SET
    # ==========================================================
    def _paid_dt_expr(self):
        if hasattr(Payment, "paidDate"):
            return func.coalesce(Payment.paidDate, Order.paidDate)
        return Order.paidDate

    def _returning_cards_subquery(
        self,
        branches: List[str],
        start_dt: datetime,
        end_dt: datetime,
    ):
        paid_dt = self._paid_dt_expr()

        q = (
            self.session.query(
                func.upper(func.trim(Payment.cardType)).label("cardType"),
                func.trim(Payment.last4Digits).label("last4Digits"),
                func.count(func.distinct(Order.order_guid)).label("orders_count"),
            )
            .join(Payment, Payment.order_guid == Order.order_guid)
            .filter(
                Order.restaurant_guid.in_(branches),
                paid_dt.isnot(None),
                paid_dt >= start_dt,
                paid_dt <= end_dt,
                Payment.last4Digits.isnot(None),
                func.trim(Payment.last4Digits) != "",
                Payment.cardType.isnot(None),
                func.upper(func.trim(Payment.cardType)).notin_(list(CARDTYPE_SKIP)),
            )
            .group_by(func.upper(func.trim(Payment.cardType)), func.trim(Payment.last4Digits))
            .having(func.count(func.distinct(Order.order_guid)) >= 2)
            .subquery()
        )

        return q

    def _returning_orders_subquery(
        self,
        branches: List[str],
        start_dt: datetime,
        end_dt: datetime,
    ):
        paid_dt = self._paid_dt_expr()
        returning_cards = self._returning_cards_subquery(branches, start_dt, end_dt)

        q = (
            self.session.query(
                Order.order_guid.label("order_guid"),
                Order.restaurant_guid.label("restaurant_guid"),
                func.coalesce(Order.numberOfGuests, 0).label("guests"),
                paid_dt.label("paid_dt"),
                func.upper(func.trim(Payment.cardType)).label("cardType"),
                func.trim(Payment.last4Digits).label("last4Digits"),
            )
            .join(Payment, Payment.order_guid == Order.order_guid)
            .join(
                returning_cards,
                (func.upper(func.trim(Payment.cardType)) == returning_cards.c.cardType)
                & (func.trim(Payment.last4Digits) == returning_cards.c.last4Digits),
            )
            .filter(
                Order.restaurant_guid.in_(branches),
                paid_dt.isnot(None),
                paid_dt >= start_dt,
                paid_dt <= end_dt,
            )
            .distinct(Order.order_guid)
            .subquery()
        )

        return q

    # ==========================================================
    # AGGREGATION
    # ==========================================================
    def _aggregate_scope(
        self,
        returning_orders_sq,
        restaurant_guid: Optional[str],
    ) -> Dict[str, Any]:
        scope_filter = []
        if restaurant_guid:
            scope_filter.append(returning_orders_sq.c.restaurant_guid == restaurant_guid)

        # Returning cards count
        distinct_cards_sq = (
            self.session.query(
                returning_orders_sq.c.cardType,
                returning_orders_sq.c.last4Digits,
            )
            .filter(*scope_filter)
            .distinct(returning_orders_sq.c.cardType, returning_orders_sq.c.last4Digits)
            .subquery()
        )
        returning_cards_count = (
            self.session.query(func.count())
            .select_from(distinct_cards_sq)
            .scalar()
        ) or 0

        returning_orders_count = (
            self.session.query(func.count(func.distinct(returning_orders_sq.c.order_guid)))
            .filter(*scope_filter)
            .scalar()
        ) or 0

        # Covers: clamp 0..MAX to avoid nonsense
        guests_expr = func.least(
            func.greatest(func.coalesce(returning_orders_sq.c.guests, 0), 0),
            MAX_GUESTS_PER_ORDER,
        )
        returning_covers_raw = (
            self.session.query(func.sum(guests_expr))
            .filter(*scope_filter)
            .scalar()
        ) or 0

        returning_covers = float(self._to_float(returning_covers_raw))

        # Selections aggregation:
        #   - spend = sum(price only)
        #   - qty = sum(quantity field) (NOT used to compute spend)
        sel_q = (
            self.session.query(
                func.trim(Selection.displayName).label("displayName"),
                func.trim(Selection.itemGroup).label("itemGroup"),
                func.trim(Selection.category).label("category"),
                func.sum(self.selection_price_expr).label("spend"),
                func.sum(self.selection_qty_expr).label("qty"),
            )
            .join(returning_orders_sq, self.selection_order_guid_col == returning_orders_sq.c.order_guid)
            .filter(*scope_filter)
            .group_by(
                func.trim(Selection.displayName),
                func.trim(Selection.itemGroup),
                func.trim(Selection.category),
            )
        )

        rows = sel_q.all()

        totals_spend = {"food": 0.0, "drinks": 0.0}
        totals_qty = {"food": 0.0, "drinks": 0.0}

        by_disp = {"food": defaultdict(float), "drinks": defaultdict(float)}
        by_grp = {"food": defaultdict(float), "drinks": defaultdict(float)}

        for r in rows:
            disp = self._norm_str(getattr(r, "displayName", None)) or "Unknown"
            grp = self._norm_str(getattr(r, "itemGroup", None)) or "Unknown"
            cat = self._norm_str(getattr(r, "category", None))

            spend = self._to_float(getattr(r, "spend", 0.0))
            qty = self._to_float(getattr(r, "qty", 0.0))

            bucket = "drinks" if self._is_drink_category(cat) else "food"

            totals_spend[bucket] += spend
            totals_qty[bucket] += qty

            by_disp[bucket][disp] += spend
            by_grp[bucket][grp] += spend

        spend_food = round(float(totals_spend["food"]), 2)
        spend_drinks = round(float(totals_spend["drinks"]), 2)
        spend_total = round(spend_food + spend_drinks, 2)

        qty_food = int(round(float(totals_qty["food"]), 0))
        qty_drinks = int(round(float(totals_qty["drinks"]), 0))
        qty_total = int(qty_food + qty_drinks)

        def top_list(d: Dict[str, float], n: int) -> List[Dict[str, Any]]:
            items = sorted(d.items(), key=lambda x: x[1], reverse=True)[:n]
            return [{"name": k, "spend": round(float(v), 2)} for k, v in items]

        sph_food = round((spend_food / returning_covers), 4) if returning_covers else 0.0
        sph_drinks = round((spend_drinks / returning_covers), 4) if returning_covers else 0.0
        sph_total = round((spend_total / returning_covers), 4) if returning_covers else 0.0

        # Optional: spend per order (useful alongside order quantity)
        spo_food = round((spend_food / returning_orders_count), 4) if returning_orders_count else 0.0
        spo_drinks = round((spend_drinks / returning_orders_count), 4) if returning_orders_count else 0.0
        spo_total = round((spend_total / returning_orders_count), 4) if returning_orders_count else 0.0

        return {
            "returning_cards_count": int(self._to_int(returning_cards_count)),
            "returning_orders_count": int(self._to_int(returning_orders_count)),
            "returning_covers": int(self._to_int(returning_covers_raw)),
            # ✅ spend + qty side-by-side
            "spend": {"food": spend_food, "drinks": spend_drinks, "total": spend_total},
            "order_quantity": {"food": qty_food, "drinks": qty_drinks, "total": qty_total},
            # ✅ spend per head alongside spend (alias kept for clarity)
            "sph": {"food": sph_food, "drinks": sph_drinks, "total": sph_total},
            "spend_per_head": {"food": sph_food, "drinks": sph_drinks, "total": sph_total},
            # extra (often requested later)
            "spend_per_order": {"food": spo_food, "drinks": spo_drinks, "total": spo_total},
            "top": {
                "food": {
                    "top_displayName_by_spend": top_list(by_disp["food"], TOP_N),
                    "top_itemGroup_by_spend": top_list(by_grp["food"], TOP_N),
                },
                "drinks": {
                    "top_displayName_by_spend": top_list(by_disp["drinks"], TOP_N),
                    "top_itemGroup_by_spend": top_list(by_grp["drinks"], TOP_N),
                },
            },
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

        if not branches:
            return {"status": "error", "message": "No branches resolved."}

        sd = self.parse_date(startdate)
        ed = self.parse_date(enddate)
        sc = self.parse_time(starttime, dtime(0, 0))
        ec = self.parse_time(endtime, dtime(23, 59, 59))

        start_dt = datetime.combine(sd.date(), sc)
        end_dt = datetime.combine(ed.date(), ec)
        if end_dt < start_dt:
            end_dt = end_dt + timedelta(days=1)

        returning_orders_sq = self._returning_orders_subquery(branches, start_dt, end_dt)

        combined = self._aggregate_scope(returning_orders_sq, restaurant_guid=None)

        restaurants_out: Dict[str, Any] = {}
        for rg in branches:
            rname = self.guid_to_name.get(rg, rg)
            restaurants_out[rname] = self._aggregate_scope(returning_orders_sq, restaurant_guid=rg)

        return {
            "status": "success",
            "range": {
                "restaurant_guid": restaurant_guid,
                "startdate": startdate,
                "enddate": enddate,
                "starttime": start_dt.strftime("%H:%M:%S"),
                "endtime": end_dt.strftime("%H:%M:%S"),
            },
            "summary": {"total_restaurants": len(branches)},
            "combined": combined,
            "restaurants": restaurants_out,
        }