# app/toast/orders.py
import requests
from flask import Blueprint
from sqlalchemy import create_engine, text, inspect, func
from sqlalchemy.orm import sessionmaker
from datetime import datetime, timedelta, time as dtime

from .auth import ToastAuth
from config import Config
from app.models import (
    Base,
    DiningOption,
    RevenueCenter,
    ToastEmployee,
    ServiceArea,
    ToastTable,
    ServiceCharge,
    MenuItem,
    MenuGroup,
    RestaurantSchedule
)

toast_bp = Blueprint("toast_bp", __name__)


class ToastOrders:
    def __init__(self, restaurant_guid=None):
        """Initialize Toast Orders with restaurant GUID."""
        self.auth = ToastAuth()
        self.hostname = Config.HOSTNAME
        self.restaurant_guid = restaurant_guid

        # DB setup
        self.engine = create_engine(Config.SQLALCHEMY_DATABASE_URI)
        Base.metadata.create_all(self.engine)
        SessionLocal = sessionmaker(bind=self.engine)
        self.session = SessionLocal()

        # Ensure the 'seat' column exists at runtime (MySQL)
        self._ensure_tables_schema()

    # --- schema fixer (safe, no-op if already there) ---
    def _ensure_tables_schema(self):
        try:
            insp = inspect(self.engine)
            cols = {c["name"].lower() for c in insp.get_columns("Tables")}
            if "seat" not in cols:
                with self.engine.begin() as conn:
                    conn.execute(text("ALTER TABLE `Tables` ADD COLUMN `seat` INT NULL AFTER `name`;"))
        except Exception as e:
            print(f"[WARN] Could not ensure `seat` column on Tables: {e}")

    # --------- SAFE HELPERS ---------

    @staticmethod
    def _num(val, default=0.0) -> float:
        """Safe numeric conversion: None/'': default, else float(val) if possible."""
        if val is None or val == "":
            return float(default)
        try:
            return float(val)
        except Exception:
            return float(default)

    @staticmethod
    def _time_to_str(val):
        """
        Normalize DB TIME values to 'HH:MM:SS' for JSON.
        MySQL can return TIME as:
          - '07:00:00' (str)
          - datetime.time
          - datetime.timedelta  (common with some drivers/configs)
        """
        if val is None:
            return None

        if isinstance(val, str):
            s = val.strip()
            return s + ":00" if len(s) == 5 else s  # allow "HH:MM"

        if isinstance(val, dtime):
            return val.strftime("%H:%M:%S")

        if isinstance(val, timedelta):
            secs = int(val.total_seconds())
            secs = secs % (24 * 3600)
            h = secs // 3600
            m = (secs % 3600) // 60
            s = secs % 60
            return f"{h:02d}:{m:02d}:{s:02d}"

        return str(val)

    def get_orders(self, start_date, end_date, page_size=100):
        """
        Fetch raw order data from Toast API between start_date and end_date.

        FIXES:
          - Victoria-safe numeric sums (None -> 0)
          - Victoria-safe schedule times (timedelta/time -> "HH:MM:SS") so JSON works
        """
        headers = self.auth.get_headers()
        headers["Toast-Restaurant-External-ID"] = self.restaurant_guid

        # --------- preload lookups ----------
        dining_by_guid = {d.guid: d.name for d in self.session.query(DiningOption).all()}

        rev_by_key = {(r.restaurant_guid, r.guid): r.name for r in self.session.query(RevenueCenter).all()}

        emp_by_key = {
            (e.restaurant_guid, e.employee_guid): f"{(e.firstName or '').strip()} {(e.lastName or '').strip()}".strip()
            for e in self.session.query(ToastEmployee).all()
        }

        area_by_key = {(a.restaurant_guid, a.guid): a.name for a in self.session.query(ServiceArea).all()}

        all_tables = self.session.query(ToastTable).all()
        tables_by_guid = {}
        tables_by_name = {}
        for t in all_tables:
            key_guid = (t.restaurant_guid, t.guid)
            tables_by_guid[key_guid] = t
            norm_name = (t.name or "").strip().lower()
            key_name = (t.restaurant_guid, norm_name)
            tables_by_name.setdefault(key_name, t)

        sc_by_key = {(sc.restaurant_guid, sc.guid): sc.percent for sc in self.session.query(ServiceCharge).all()}

        mi_by_guid = {m.guid: m.menuName for m in self.session.query(MenuItem).all()}

        mg_by_guid = {g.guid: g.name for g in self.session.query(MenuGroup).all()}

        # Schedules: IMPORTANT -> we keep them as objects but convert times to strings when outputting
        sched_by_key = {(s.restaurantGuid, s.scheduleDay): s for s in self.session.query(RestaurantSchedule).all()}

        all_orders = []
        page = 1

        try:
            while True:
                params = {
                    "startDate": start_date,
                    "endDate": end_date,
                    "pageSize": page_size,
                    "page": page
                }

                response = requests.get(
                    f"{self.hostname}/orders/v2/ordersBulk",
                    headers=headers,
                    params=params,
                    timeout=30
                )

                if response.status_code != 200:
                    return {
                        "status": "error",
                        "restaurant_guid": self.restaurant_guid,
                        "message": f"Failed to fetch orders: {response.status_code}",
                        "details": response.text
                    }

                try:
                    data = response.json()
                except ValueError:
                    return {
                        "status": "error",
                        "restaurant_guid": self.restaurant_guid,
                        "message": "Invalid JSON response from Toast API"
                    }

                if not data:
                    break

                for order in data:
                    order_guid = order.get("guid")

                    # businessDay from businessDate (YYYYMMDD)
                    business_day = None
                    business_date_str = str(order.get("businessDate"))
                    try:
                        bd_obj = datetime.strptime(business_date_str, "%Y%m%d")
                        business_day = bd_obj.strftime("%A")
                    except Exception:
                        business_day = None

                    # Dining option
                    dining_option_name = None
                    if order.get("diningOption") and order["diningOption"].get("guid"):
                        dining_option_name = dining_by_guid.get(order["diningOption"]["guid"])

                    # Revenue center
                    revenue_center_name = None
                    if order.get("revenueCenter") and order["revenueCenter"].get("guid"):
                        revenue_center_name = rev_by_key.get((self.restaurant_guid, order["revenueCenter"]["guid"]))

                    # Server
                    server_name = None
                    if order.get("server") and order["server"].get("guid"):
                        server_name = emp_by_key.get((self.restaurant_guid, order["server"]["guid"]))

                    # Service area
                    service_area_name = None
                    if order.get("serviceArea") and order["serviceArea"].get("guid"):
                        service_area_name = area_by_key.get((self.restaurant_guid, order["serviceArea"]["guid"]))

                    # Table (name + seat)
                    table_name = None
                    table_seat = None
                    table_info = order.get("table") or {}
                    table_guid_from_api = table_info.get("guid")
                    table_name_from_api = table_info.get("name")

                    db_table = None
                    if table_guid_from_api:
                        db_table = tables_by_guid.get((self.restaurant_guid, table_guid_from_api))

                    if not db_table and table_name_from_api:
                        norm = (table_name_from_api or "").strip().lower()
                        db_table = tables_by_name.get((self.restaurant_guid, norm))

                    if db_table:
                        table_name = getattr(db_table, "name", table_name_from_api) or table_name_from_api
                        table_seat = getattr(db_table, "seat", None)
                    else:
                        table_name = table_name_from_api
                        table_seat = None

                    # ---------- Checks ----------
                    filtered_checks = []

                    for check in order.get("checks", []):
                        schedule = sched_by_key.get((self.restaurant_guid, business_day))

                        service_name = schedule.serviceName if schedule else None
                        # ✅ convert to "HH:MM:SS" so it never returns timedelta (JSON-safe)
                        service_open_time = self._time_to_str(schedule.serviceOpenTime) if schedule else None
                        service_close_time = self._time_to_str(schedule.serviceCloseTime) if schedule else None

                        # Discounts
                        filtered_discounts = []
                        for disc in check.get("appliedDiscounts", []):
                            approver_name = None
                            if disc.get("approver") and disc["approver"].get("guid"):
                                approver_name = emp_by_key.get((self.restaurant_guid, disc["approver"]["guid"]))
                            filtered_discounts.append({
                                "order_guid": order_guid,
                                "appliedDiscountReason": None,
                                "appliedPromoCode": None,
                                "approver": approver_name,
                                "discountAmount": self._num(disc.get("discountAmount"), 0),
                                "discountPercent": self._num(disc.get("discountPercent"), 0),
                                "discountType": disc.get("discountType"),
                                "entityType": disc.get("entityType"),
                                "guid": disc.get("guid"),
                                "loyaltyDetails": None,
                                "name": disc.get("name"),
                                "nonTaxDiscountAmount": self._num(disc.get("nonTaxDiscountAmount"), 0),
                                "processingState": disc.get("processingState")
                            })

                        # Service Charges
                        filtered_service_charges = []
                        for sc in check.get("appliedServiceCharges", []):
                            service_guid = sc.get("serviceCharge", {}).get("guid") if sc.get("serviceCharge") else None
                            percent = None
                            if service_guid:
                                percent = sc_by_key.get((self.restaurant_guid, service_guid))

                            # ✅ chargeAmount can be None (Victoria). Force numeric.
                            filtered_service_charges.append({
                                "order_guid": order_guid,
                                "chargeAmount": self._num(sc.get("chargeAmount"), 0),
                                "chargeType": sc.get("chargeType"),
                                "destination": sc.get("destination"),
                                "entityType": sc.get("entityType"),
                                "guid": sc.get("guid"),
                                "name": sc.get("name"),
                                "serviceChargeCalculation": sc.get("serviceChargeCalculation"),
                                "serviceChargeCategory": sc.get("serviceChargeCategory"),
                                "percent": percent
                            })

                        # ✅ FIX: never sum None
                        total_service_charges = sum(self._num(sc.get("chargeAmount"), 0) for sc in filtered_service_charges)

                        # Payments
                        filtered_payments = []
                        for pay in check.get("payments", []):
                            pay_server_name = None
                            if pay.get("server") and pay["server"].get("guid"):
                                pay_server_name = emp_by_key.get((self.restaurant_guid, pay["server"]["guid"]))
                            filtered_payments.append({
                                "order_guid": order_guid,
                                "amount": self._num(pay.get("amount"), 0),
                                "cardEntryMode": pay.get("cardEntryMode"),
                                "cardType": pay.get("cardType"),
                                "checkGuid": pay.get("checkGuid"),
                                "entityType": pay.get("entityType"),
                                "guid": pay.get("guid"),
                                "last4Digits": pay.get("last4Digits"),
                                "orderGuid": pay.get("orderGuid"),
                                "originalProcessingFee": pay.get("originalProcessingFee"),
                                "paidBusinessDate": pay.get("paidBusinessDate"),
                                "paidDate": pay.get("paidDate"),
                                "refund": pay.get("refund"),
                                "refundStatus": pay.get("refundStatus"),
                                "server": pay_server_name,
                                "tipAmount": self._num(pay.get("tipAmount"), 0),
                                "type": pay.get("type")
                            })

                        # Selections
                        filtered_selections = []
                        for sel in check.get("selections", []):
                            applied_taxes = [{
                                "displayName": tax.get("displayName"),
                                "entityType": tax.get("entityType"),
                                "guid": tax.get("guid"),
                                "name": tax.get("name"),
                                "rate": tax.get("rate"),
                                "taxAmount": self._num(tax.get("taxAmount"), 0),
                                "type": tax.get("type")
                            } for tax in sel.get("appliedTaxes", [])]

                            dining_option_name_sel = None
                            if sel.get("diningOption") and sel["diningOption"].get("guid"):
                                dining_option_name_sel = dining_by_guid.get(sel["diningOption"]["guid"])

                            menu_name = None
                            if sel.get("item") and sel["item"].get("guid"):
                                menu_name = mi_by_guid.get(sel["item"]["guid"])
                            item_group_name = None
                            if sel.get("itemGroup") and sel["itemGroup"].get("guid"):
                                item_group_name = mg_by_guid.get(sel["itemGroup"]["guid"])

                            category = "food" if menu_name and "Menu" in menu_name else "drinks"

                            filtered_modifiers = [{
                                "order_guid": order_guid,
                                "createdDate": mod.get("createdDate"),
                                "displayName": mod.get("displayName"),
                                "guid": mod.get("guid"),
                                "item": mod.get("item"),
                                "itemGroup": mod.get("itemGroup"),
                                "modifiedDate": mod.get("modifiedDate"),
                                "optionGroup": mod.get("optionGroup"),
                                "preDiscountPrice": self._num(mod.get("preDiscountPrice"), 0),
                                "price": self._num(mod.get("price"), 0),
                                "quantity": self._num(mod.get("quantity"), 0),
                                "receiptLinePrice": self._num(mod.get("receiptLinePrice"), 0),
                                "selectionType": mod.get("selectionType")
                            } for mod in sel.get("modifiers", [])]

                            filtered_selections.append({
                                "order_guid": order_guid,
                                "appliedDiscounts": sel.get("appliedDiscounts", []),
                                "appliedTaxes": applied_taxes,
                                "createdDate": sel.get("createdDate"),
                                "diningOption": dining_option_name_sel,
                                "displayName": sel.get("displayName"),
                                "guid": sel.get("guid"),
                                "menuGroup": menu_name,
                                "itemGroup": item_group_name,
                                "modifiedDate": sel.get("modifiedDate"),
                                "tax": self._num(sel.get("tax"), 0),
                                "modifiers": filtered_modifiers,
                                "preDiscountPrice": self._num(sel.get("preDiscountPrice"), 0),
                                "price": self._num(sel.get("price"), 0),
                                "quantity": self._num(sel.get("quantity"), 0),
                                "receiptLinePrice": self._num(sel.get("receiptLinePrice"), 0),
                                "category": category
                            })

                        filtered_checks.append({
                            "order_guid": order_guid,
                            "amount": self._num(check.get("amount"), 0),
                            "appliedDiscounts": filtered_discounts,
                            "appliedServiceCharges": filtered_service_charges,
                            "totalServiceCharges": total_service_charges,
                            "closedDate": check.get("closedDate"),
                            "createdDate": check.get("createdDate"),
                            "guid": check.get("guid"),
                            "modifiedDate": check.get("modifiedDate"),
                            "openedDate": check.get("openedDate"),
                            "paidDate": check.get("paidDate"),
                            "payments": filtered_payments,
                            "selections": filtered_selections,
                            "tabName": check.get("tabName"),
                            "taxAmount": self._num(check.get("taxAmount"), 0),
                            "totalAmount": self._num(check.get("totalAmount"), 0),
                            "serviceName": service_name,
                            "serviceOpenTime": service_open_time,
                            "serviceCloseTime": service_close_time
                        })

                    all_orders.append({
                        "order_guid": order_guid,
                        "businessDate": order.get("businessDate"),
                        "businessDay": business_day,
                        "checks": filtered_checks,
                        "closedDate": order.get("closedDate"),
                        "createdDate": order.get("createdDate"),
                        "diningOption": dining_option_name,
                        "modifiedDate": order.get("modifiedDate"),
                        "numberOfGuests": order.get("numberOfGuests"),
                        "openedDate": order.get("openedDate"),
                        "paidDate": order.get("paidDate"),
                        "revenueCenter": revenue_center_name,
                        "server": server_name,
                        "serviceArea": service_area_name,
                        "table": table_name,
                        "tableSeat": table_seat
                    })

                page += 1

            return {
                "status": "success",
                "restaurant_guid": self.restaurant_guid,
                "total_orders": len(all_orders),
                "orders": all_orders
            }

        except requests.exceptions.RequestException as e:
            return {
                "status": "error",
                "restaurant_guid": self.restaurant_guid,
                "message": "Network error while fetching orders",
                "details": str(e)
            }
