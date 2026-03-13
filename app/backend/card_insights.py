# app/services/card_insights.py
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, time as dtime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.models import Order, Payment

# --------------------------------------------------------
# CONSTANTS
# --------------------------------------------------------

DATE_FMT = "%Y-%m-%d"

# Card types to exclude (normalized to UPPER)
CARDTYPE_SKIP = {"", "UNKNOWN", "CASH"}

# Safety / sanity
MAX_GUESTS_PER_ORDER = 50  # used only if you later extend this service

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


class CardInsightsService:
    """
    Card insights (CardType distribution + returning-card counts).

    What it returns:
      - For the selected timeframe:
        - Which card types were seen (unique cards per card type)
        - How many of those cards are "returning" (>=2 DISTINCT orders in timeframe)

    Definitions:
      - customer_key = (Payment.cardType, Payment.last4Digits)
      - "seen" card = appears in >=1 paid order in timeframe
      - "returning" card = appears in >=2 DISTINCT paid orders in timeframe

    Filters:
      - Uses paid datetime:
          - Payment.paidDate if present, else Order.paidDate
      - Excludes invalid cards:
          - last4Digits missing/blank
          - cardType missing
          - cardType in CARDTYPE_SKIP (case-insensitive)

    Scope:
      - restaurant_guid can be:
          - "ALL" (all branches from RESTAURANTS env)
          - a guid
          - a restaurant name (if RESTAURANTS maps name->guid)

    Output:
      - combined + per-restaurant breakdown
      - each breakdown contains:
          - total_unique_cards_seen
          - total_returning_cards
          - card_types[] with unique_cards, returning_cards, returning_pct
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

        # Normalize to name -> guid (same approach you used before)
        if restaurants:
            keys = list(restaurants.keys())
            vals = list(restaurants.values())
            keys_are_guids = sum(1 for x in keys if self._looks_like_guid(x)) >= max(1, len(keys) // 2)
            vals_are_guids = sum(1 for x in vals if self._looks_like_guid(x)) >= max(1, len(vals) // 2)
            if keys_are_guids and not vals_are_guids:
                restaurants = {str(v): str(k) for k, v in restaurants.items()}

        self.restaurants: Dict[str, str] = restaurants  # name -> guid
        self.guid_to_name: Dict[str, str] = {v: k for k, v in self.restaurants.items()}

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
    def _norm_str(x: Any) -> str:
        return (x or "").strip()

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

    def _resolve_branches(self, restaurant_guid: str) -> List[str]:
        rg = (restaurant_guid or "all").strip()
        if rg.lower() == "all":
            return [str(g) for g in self.restaurants.values()]

        if rg in self.guid_to_name or self._looks_like_guid(rg):
            return [rg]

        if rg in self.restaurants:
            return [str(self.restaurants[rg])]

        raise ValueError("Unknown restaurant_guid")

    # ==========================================================
    # CORE QUERY BUILDERS
    # ==========================================================
    def _paid_dt_expr(self):
        """
        Prefer Payment.paidDate when present; fall back to Order.paidDate.
        """
        if hasattr(Payment, "paidDate"):
            return func.coalesce(Payment.paidDate, Order.paidDate)
        return Order.paidDate

    def _cards_by_order_counts_subquery(
        self,
        branches: List[str],
        start_dt: datetime,
        end_dt: datetime,
    ):
        """
        Returns rows at (restaurant_guid, cardType, last4Digits) with DISTINCT order counts,
        so we can derive "returning" flags (orders_count >= 2).
        """
        paid_dt = self._paid_dt_expr()

        card_type_norm = func.upper(func.trim(Payment.cardType))
        last4_norm = func.trim(Payment.last4Digits)

        q = (
            self.session.query(
                Order.restaurant_guid.label("restaurant_guid"),
                card_type_norm.label("cardType"),
                last4_norm.label("last4Digits"),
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
                card_type_norm.notin_(list(CARDTYPE_SKIP)),
            )
            .group_by(Order.restaurant_guid, card_type_norm, last4_norm)
            .subquery()
        )

        return q

    # ==========================================================
    # AGGREGATION
    # ==========================================================
    def _aggregate_scope(self, cards_sq, restaurant_guid: Optional[str]) -> Dict[str, Any]:
        scope_filter = []
        if restaurant_guid:
            scope_filter.append(cards_sq.c.restaurant_guid == restaurant_guid)

        # Total unique cards seen (all card types)
        total_unique_cards_seen = (
            self.session.query(func.count())
            .select_from(cards_sq)
            .filter(*scope_filter)
            .scalar()
        ) or 0

        # Total returning cards (orders_count >= 2)
        total_returning_cards = (
            self.session.query(func.count())
            .select_from(cards_sq)
            .filter(*scope_filter, cards_sq.c.orders_count >= 2)
            .scalar()
        ) or 0

        # Per card type:
        # - unique_cards: count of unique (cardType,last4Digits) rows
        # - returning_cards: count where orders_count >= 2
        unique_cards_expr = func.count()
        returning_cards_expr = func.sum(case((cards_sq.c.orders_count >= 2, 1), else_=0))

        by_type_rows = (
            self.session.query(
                cards_sq.c.cardType.label("card_type"),
                unique_cards_expr.label("unique_cards"),
                returning_cards_expr.label("returning_cards"),
            )
            .filter(*scope_filter)
            .group_by(cards_sq.c.cardType)
            .order_by(unique_cards_expr.desc())
            .all()
        )

        card_types_out: List[Dict[str, Any]] = []
        for r in by_type_rows:
            card_type = self._norm_str(getattr(r, "card_type", None)) or "UNKNOWN"
            unique_cards = self._to_int(getattr(r, "unique_cards", 0))
            returning_cards = self._to_int(getattr(r, "returning_cards", 0))
            returning_pct = round((returning_cards / unique_cards) * 100.0, 2) if unique_cards else 0.0

            card_types_out.append(
                {
                    "card_type": card_type,
                    "unique_cards": unique_cards,
                    "returning_cards": returning_cards,
                    "returning_pct": returning_pct,
                }
            )

        overall_returning_pct = (
            round((int(total_returning_cards) / int(total_unique_cards_seen)) * 100.0, 2)
            if int(total_unique_cards_seen)
            else 0.0
        )

        return {
            "total_unique_cards_seen": int(self._to_int(total_unique_cards_seen)),
            "total_returning_cards": int(self._to_int(total_returning_cards)),
            "overall_returning_pct": overall_returning_pct,
            "card_types": card_types_out,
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
        """
        Args:
            restaurant_guid: "ALL" or specific guid or restaurant name (based on RESTAURANTS env)
            startdate/enddate: YYYY-MM-DD
            starttime/endtime: optional HH:MM[:SS] (defaults to full-day window)

        Returns:
            {
              "status": "success",
              "range": {...},
              "summary": {...},
              "combined": {...},
              "restaurants": {...}
            }
        """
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

        cards_sq = self._cards_by_order_counts_subquery(branches, start_dt, end_dt)

        combined = self._aggregate_scope(cards_sq, restaurant_guid=None)

        restaurants_out: Dict[str, Any] = {}
        for rg in branches:
            rname = self.guid_to_name.get(rg, rg)
            restaurants_out[rname] = self._aggregate_scope(cards_sq, restaurant_guid=rg)

        return {
            "status": "success",
            "range": {
                "restaurant_guid": restaurant_guid,
                "startdate": startdate,
                "enddate": enddate,
                "starttime": start_dt.strftime("%H:%M:%S"),
                "endtime": end_dt.strftime("%H:%M:%S"),
            },
            "summary": {
                "total_restaurants": len(branches),
                "excluded_card_types": sorted(list(CARDTYPE_SKIP)),
            },
            "combined": combined,
            "restaurants": restaurants_out,
        }