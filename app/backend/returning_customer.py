# app/services/returning_customers.py
from __future__ import annotations

import os
import json
from dataclasses import dataclass
from datetime import datetime
from math import floor
from typing import Any, Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import Order, Payment


# ==========================================================
# CONSTANTS
# ==========================================================
DATE_FMT = "%Y-%m-%d"
CARDTYPE_SKIP = {"", "UNKNOWN", "CASH"}


# ==========================================================
# DATA MODELS
# ==========================================================
@dataclass(frozen=True)
class ReturningCustomersParams:
    session: Session
    branch_guid: str
    start: str
    end: str


# ==========================================================
# SERVICE
# ==========================================================
class ReturningCustomersService:
    """
    ReturningCustomersService

    Computes returning customer metrics based on card type + last4 digits
    within a paidBusinessDate range (fallback to paidDate formatted as %Y%m%d),
    matching the original PHP logic.

    UPDATED (v2):
      ✅ Includes restaurant visited per order
      ✅ Includes visited_restaurants list per returning card/customer
      ✅ Adds restaurant-wise revisit metrics:
         - Per restaurant: total_cards_seen, returning_cards_same_restaurant, returning_cards_from_other_restaurants
         - Same-restaurant revisits vs cross-restaurant revisits
      ✅ Adds cross-restaurant flows:
         - Example: first visited Borough then Canary Wharf (Borough -> Canary Wharf)
         - Provides counts and top flows

    Notes on definitions (within the selected timeframe):
      - A "card visit" on a date = the first order we see for that card on that paidBusinessDate
        (same as your "EXACTLY ONE ORDER PER DATE" rule).
      - First seen restaurant = restaurant on the first visit date for that card.
      - For each restaurant R:
          * total_cards_seen_in_R: distinct cards that visited R at least once
          * returning_cards_same_restaurant_in_R: cards with >=2 visits in R
          * returning_cards_from_other_restaurants_to_R: cards whose first restaurant != R but visited R later
          * same_restaurant_revisit_rate = returning_cards_same_restaurant_in_R / total_cards_seen_in_R
          * cross_restaurant_revisit_rate = returning_cards_from_other_restaurants_to_R / total_cards_seen_in_R

    Output includes new sections:
      - restaurant_revisit_summary
      - cross_restaurant_flows (top transitions)
    """

    # ------------------------------------------------------
    # INIT
    # ------------------------------------------------------
    def __init__(self, session: Session, branch_guid: str, start: str, end: str):
        self.session = session
        self.branch = (branch_guid or "all").lower()
        self.start_str = start
        self.end_str = end

        self.start_dt = datetime.strptime(start, DATE_FMT)
        self.end_dt = datetime.strptime(end, DATE_FMT)

        self.start_int = int(self.start_dt.strftime("%Y%m%d"))
        self.end_int = int(self.end_dt.strftime("%Y%m%d"))

        # Restaurant name map from env (handle either direction)
        raw = os.getenv("RESTAURANTS", "{}")
        try:
            restaurants: Dict[str, str] = json.loads(raw) if raw else {}
        except Exception:
            restaurants = {}

        guid_to_name: Dict[str, str] = {}
        for k, v in (restaurants or {}).items():
            ks = (k or "").strip()
            vs = (v or "").strip()

            # heuristic: guid strings are long with dashes; names have spaces
            if "-" in ks and len(ks) >= 32 and " " in vs:
                # looks like guid -> name
                guid_to_name[ks] = vs
            else:
                # assume name -> guid
                guid_to_name[vs] = ks

        self.guid_to_name = guid_to_name

    # ------------------------------------------------------
    # HELPERS
    # ------------------------------------------------------
    @staticmethod
    def _safe_int(x: Any) -> int:
        try:
            return int(x or 0)
        except Exception:
            return 0

    @staticmethod
    def _norm_card_type(card_type: Any) -> str:
        return (card_type or "").strip().upper()

    @staticmethod
    def _norm_last4(last4: Any) -> str:
        return (last4 or "").strip()

    @staticmethod
    def _make_card_key(card_type: str, last4: str) -> str:
        return f"{card_type}-{last4}"

    @staticmethod
    def _safe_rate(n: int, d: int) -> float:
        if d <= 0:
            return 0.0
        return round(n / float(d), 4)

    def _empty_response(self) -> Dict[str, Any]:
        return {
            "status": "success",
            "branch_guid": self.branch,
            "range": {"startDate": self.start_str, "endDate": self.end_str},
            "returning_card_keys": [],
            "returning_revisit_count": [],
            "unique_returning_guests": [],
            "top_returning_customers": [],
            # NEW
            "restaurant_revisit_summary": {},
            "cross_restaurant_flows": [],
        }

    def _paid_business_date_expr(self):
        # paidBusinessDate if present, else paidDate formatted as YYYYMMDD
        return func.coalesce(
            Payment.paidBusinessDate,
            func.date_format(Payment.paidDate, "%Y%m%d"),
        )

    # ------------------------------------------------------
    # ORM QUERY — EXACT LOGIC (with restaurant fields added)
    # ------------------------------------------------------
    def _query_rows(self):
        paid_date = self._paid_business_date_expr()

        filters = [paid_date.between(self.start_int, self.end_int)]
        if self.branch != "all":
            # NOTE: your branch param is expected to be the restaurant_guid
            filters.append(Order.restaurant_guid == self.branch)

        q = (
            self.session.query(
                Order.order_guid.label("order_guid"),
                Order.restaurant_guid.label("restaurant_guid"),
                func.max(func.upper(func.trim(Payment.cardType))).label("cardType"),
                func.max(Payment.last4Digits).label("last4Digits"),
                func.max(paid_date).label("paidBusinessDate"),
                func.max(Order.numberOfGuests).label("numberOfGuests"),
            )
            .join(Payment, Payment.order_guid == Order.order_guid)
            .filter(*filters)
            .group_by(Order.order_guid, Order.restaurant_guid)
            .order_by("paidBusinessDate")
        )

        return q.all()

    # ------------------------------------------------------
    # PROCESS — EXACT LOGIC (with restaurant + restaurant-wise revisit analytics)
    # ------------------------------------------------------
    def _process(self) -> Dict[str, Any]:
        rows = self._query_rows()

        card_first_seen: Dict[str, int] = {}
        visits_by_date: Dict[str, Dict[int, bool]] = {}

        # unique_orders[card_key][date_int] = {order_guid, restaurant_guid, restaurant_name}
        unique_orders: Dict[str, Dict[int, Dict[str, Any]]] = {}

        date_cards: Dict[int, Dict[str, bool]] = {}
        date_guest_total: Dict[int, int] = {}

        # visited restaurants per card (set-like dict)
        visited_restaurants_by_card: Dict[str, Dict[str, bool]] = {}

        # NEW: track per-card visit sequence (one restaurant per visit date)
        # card_visit_seq[card_key] = [{"date": int, "restaurant_name": str, "restaurant_guid": str, "order_guid": str}, ...]
        card_visit_seq: Dict[str, List[Dict[str, Any]]] = {}

        for r in rows:
            ct = self._norm_card_type(getattr(r, "cardType", None))
            if ct in CARDTYPE_SKIP:
                continue

            last4 = self._norm_last4(getattr(r, "last4Digits", None))
            if last4 == "" or len(last4) < 2:
                continue

            card_key = self._make_card_key(ct, last4)
            date_int = self._safe_int(getattr(r, "paidBusinessDate", 0))
            order_guid = getattr(r, "order_guid", None)

            restaurant_guid = (getattr(r, "restaurant_guid", None) or "").strip()
            restaurant_name = self.guid_to_name.get(restaurant_guid, restaurant_guid or "Unknown")

            # First seen date
            if card_key not in card_first_seen:
                card_first_seen[card_key] = date_int

            # Visits per card (date presence)
            visits_by_date.setdefault(card_key, {})
            visits_by_date[card_key][date_int] = True

            # Track restaurant(s) visited (set)
            visited_restaurants_by_card.setdefault(card_key, {})
            visited_restaurants_by_card[card_key][restaurant_name] = True

            # EXACTLY ONE ORDER PER DATE (keep first encountered)
            unique_orders.setdefault(card_key, {})
            if date_int not in unique_orders[card_key] and order_guid:
                unique_orders[card_key][date_int] = {
                    "order_guid": order_guid,
                    "restaurant_guid": restaurant_guid,
                    "restaurant_name": restaurant_name,
                }

                # Also append to visit sequence (one per date, consistent with rule)
                card_visit_seq.setdefault(card_key, [])
                card_visit_seq[card_key].append(
                    {
                        "date": date_int,
                        "order_guid": order_guid,
                        "restaurant_guid": restaurant_guid,
                        "restaurant_name": restaurant_name,
                    }
                )

            # Cards present on each date
            date_cards.setdefault(date_int, {})
            date_cards[date_int][card_key] = True

            # Guests per date
            date_guest_total.setdefault(date_int, 0)
            date_guest_total[date_int] += self._safe_int(getattr(r, "numberOfGuests", 0))

        # EMPTY RESULT
        if not date_cards:
            return self._empty_response()

        # Ensure visit sequences sorted by date (important for flow logic)
        for ck in card_visit_seq:
            card_visit_seq[ck].sort(key=lambda x: x.get("date", 0))

        # RETURN VISITS (daily)
        returning_card_keys: Dict[int, List[str]] = {}
        returning_revisit_count: Dict[int, Dict[str, int]] = {}

        for date_int, cards in date_cards.items():
            returning = [ck for ck in cards if date_int > card_first_seen[ck]]
            returning_card_keys[date_int] = returning
            returning_revisit_count[date_int] = {
                "revisits": len(returning),
                "total_guests": date_guest_total.get(date_int, 0),
            }

        # UNIQUE RETURNING GUESTS (daily)
        unique_returning_guests: Dict[int, Dict[str, Any]] = {}
        already_counted: Dict[str, bool] = {}

        for date_int, cards in date_cards.items():
            unique_today: List[str] = []
            for card_key in cards:
                if date_int > card_first_seen[card_key]:
                    if card_key not in already_counted:
                        unique_today.append(card_key)
                        already_counted[card_key] = True

            unique_returning_guests[date_int] = {
                "unique_returning_count": len(unique_today),
                "unique_returners": unique_today,
            }

        # Sort daily outputs
        returning_card_keys = dict(sorted(returning_card_keys.items()))
        returning_revisit_count = dict(sorted(returning_revisit_count.items()))
        unique_returning_guests = dict(sorted(unique_returning_guests.items()))

        # ======================================================
        # NEW: Restaurant-wise revisit summary
        # ======================================================
        # We compute card-level properties based on visit sequence:
        # - first_restaurant = restaurant on first visit date
        # - visited_restaurants list
        # - per-restaurant visit counts for same-restaurant revisits
        #
        # For each restaurant R:
        #   total_cards_seen_in_R = distinct cards visiting R
        #   returning_cards_same_restaurant_in_R = cards with >=2 visits in R
        #   returning_cards_from_other_restaurants_to_R = cards with first_restaurant != R but visited R later
        # ======================================================

        # restaurant -> {card_key: True}
        cards_seen_in_rest: Dict[str, Dict[str, bool]] = {}
        # restaurant -> {card_key: count_visits_in_rest}
        visits_count_in_rest: Dict[str, Dict[str, int]] = {}
        # card_key -> first restaurant name
        first_restaurant_by_card: Dict[str, str] = {}

        for card_key, seq in card_visit_seq.items():
            if not seq:
                continue
            first_rest = (seq[0].get("restaurant_name") or "Unknown")
            first_restaurant_by_card[card_key] = first_rest

            for v in seq:
                rname = (v.get("restaurant_name") or "Unknown")
                cards_seen_in_rest.setdefault(rname, {})
                cards_seen_in_rest[rname][card_key] = True

                visits_count_in_rest.setdefault(rname, {})
                visits_count_in_rest[rname][card_key] = int(visits_count_in_rest[rname].get(card_key, 0)) + 1

        restaurant_revisit_summary: Dict[str, Any] = {}

        for rname, cardset in cards_seen_in_rest.items():
            total_cards_seen = len(cardset)

            same_rest_returners = 0
            cross_rest_returners_to_this = 0

            # Determine same-restaurant returners (>=2 visits in this restaurant)
            for card_key in cardset.keys():
                if visits_count_in_rest.get(rname, {}).get(card_key, 0) >= 2:
                    same_rest_returners += 1

            # Determine cross-restaurant returners to this restaurant:
            # card first restaurant != this restaurant AND card visited this restaurant at least once
            for card_key in cardset.keys():
                first_r = first_restaurant_by_card.get(card_key)
                if first_r and first_r != rname:
                    cross_rest_returners_to_this += 1

            restaurant_revisit_summary[rname] = {
                "total_cards_seen": total_cards_seen,
                "returning_cards_same_restaurant": same_rest_returners,
                "returning_cards_from_other_restaurants": cross_rest_returners_to_this,
                "same_restaurant_revisit_rate": self._safe_rate(same_rest_returners, total_cards_seen),
                "cross_restaurant_revisit_rate": self._safe_rate(cross_rest_returners_to_this, total_cards_seen),
            }

        # ======================================================
        # NEW: Cross-restaurant flows (first -> later)
        # Example: Borough then Canary Wharf
        #
        # We count transitions between consecutive visits for each card.
        # Flow key: "A -> B"
        # ======================================================
        flow_counts: Dict[str, int] = {}
        flow_detail_counts: Dict[str, Dict[str, int]] = {}  # optional: flow -> {card_key: count}

        for card_key, seq in card_visit_seq.items():
            if len(seq) < 2:
                continue

            prev = seq[0].get("restaurant_name") or "Unknown"
            for i in range(1, len(seq)):
                cur = seq[i].get("restaurant_name") or "Unknown"
                if cur == prev:
                    # still a revisit, but not a cross-restaurant move
                    prev = cur
                    continue

                flow_key = f"{prev} -> {cur}"
                flow_counts[flow_key] = int(flow_counts.get(flow_key, 0)) + 1
                flow_detail_counts.setdefault(flow_key, {})
                flow_detail_counts[flow_key][card_key] = int(flow_detail_counts[flow_key].get(card_key, 0)) + 1

                prev = cur

        # Convert flows to sorted list (top flows first)
        cross_restaurant_flows: List[Dict[str, Any]] = []
        for fk, cnt in flow_counts.items():
            cross_restaurant_flows.append(
                {
                    "flow": fk,
                    "moves": int(cnt),
                }
            )
        cross_restaurant_flows.sort(key=lambda x: x.get("moves", 0), reverse=True)

        # ======================================================
        # TOP 20% — EXACT LOGIC (with restaurant info + same/cross counts)
        # ======================================================
        customer_stats: List[Dict[str, Any]] = []

        for card_key, visits in visits_by_date.items():
            visit_dates = sorted(visits.keys())

            orders = []
            visit_restaurants_in_order: List[str] = []

            for dt in visit_dates:
                info = unique_orders.get(card_key, {}).get(dt) or {}
                rname = info.get("restaurant_name") or "Unknown"
                visit_restaurants_in_order.append(rname)

                orders.append(
                    {
                        "date": dt,
                        "order_guid": info.get("order_guid"),
                        "restaurant_guid": info.get("restaurant_guid"),
                        "restaurant_name": rname,
                    }
                )

            visited_restaurants = sorted((visited_restaurants_by_card.get(card_key) or {}).keys())

            # same vs cross revisit counts:
            # - same_restaurant_revisits = consecutive visits where restaurant doesn't change
            # - cross_restaurant_moves = consecutive visits where restaurant changes
            same_restaurant_revisits = 0
            cross_restaurant_moves = 0
            for i in range(1, len(visit_restaurants_in_order)):
                if visit_restaurants_in_order[i] == visit_restaurants_in_order[i - 1]:
                    same_restaurant_revisits += 1
                else:
                    cross_restaurant_moves += 1

            customer_stats.append(
                {
                    "card_key": card_key,
                    "first_seen": visit_dates[0] if visit_dates else None,
                    "last_seen": visit_dates[-1] if visit_dates else None,
                    "total_visits": len(visit_dates),
                    "return_visits": max(0, len(visit_dates) - 1),
                    "visit_dates": visit_dates,
                    "visited_restaurants": visited_restaurants,
                    "visited_restaurants_count": len(visited_restaurants),
                    # NEW
                    "same_restaurant_revisits": same_restaurant_revisits,
                    "cross_restaurant_moves": cross_restaurant_moves,
                    "orders": orders,
                }
            )

        customer_stats.sort(key=lambda x: x.get("return_visits", 0), reverse=True)
        top_count = max(1, floor(len(customer_stats) * 0.20))
        top_customers = customer_stats[:top_count]

        return {
            "status": "success",
            "branch_guid": self.branch,
            "range": {"startDate": self.start_str, "endDate": self.end_str},
            "returning_card_keys": returning_card_keys,
            "returning_revisit_count": returning_revisit_count,
            "unique_returning_guests": unique_returning_guests,
            "top_returning_customers": top_customers,
            # NEW
            "restaurant_revisit_summary": dict(sorted(restaurant_revisit_summary.items())),
            "cross_restaurant_flows": cross_restaurant_flows[:50],  # top 50 flows
        }

    # ------------------------------------------------------
    # PUBLIC
    # ------------------------------------------------------
    def run(self) -> Dict[str, Any]:
        """
        Executes the service and returns the final JSON-serializable dict.
        """
        return self._process()