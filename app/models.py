# app/models.py
"""
SQLAlchemy ORM models for Toast POS ingestion + analytics.

Notes / guarantees:
- Uses a single declarative Base (exported).
- Table names match your provided schema exactly (case-sensitive where you used caps).
- Adds sensible indexes + uniqueness constraints for performance and data integrity.
- Keeps your existing column names (Toast-style camelCase) to avoid breaking ETL code.
- ✅ Adds:
    - has_discounts flags on Order / Check / Selection
    - has_modifiers flags on Order / Check / Selection
    - ToastOrderDiscount table to collect ALL discounts (check-level + item-level)
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Column,
    Computed,
    DateTime,
    DECIMAL,
    Enum,
    Float,
    Index,
    Integer,
    String,
    Time,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import declarative_base

Base = declarative_base()


# --------------------------------------------------------
# RESTAURANT
# --------------------------------------------------------
class Restaurant(Base):
    __tablename__ = "Restaurants"

    id = Column(Integer, primary_key=True, autoincrement=True)

    restaurantGuid = Column(String(50), unique=True, nullable=False, index=True)
    name = Column(String(150), nullable=True)
    locationName = Column(String(100), nullable=True)
    description = Column(String(255), nullable=True)
    timeZone = Column(String(50), nullable=True)
    currencyCode = Column(String(10), nullable=True)
    firstBusinessDate = Column(String(50), nullable=True)

    website = Column(String(255), nullable=True)
    facebook = Column(String(255), nullable=True)
    twitter = Column(String(255), nullable=True)
    orderOnline = Column(String(255), nullable=True)

    address1 = Column(String(255), nullable=True)
    address2 = Column(String(255), nullable=True)
    city = Column(String(100), nullable=True)
    stateCode = Column(String(10), nullable=True)
    zipCode = Column(String(20), nullable=True)
    country = Column(String(50), nullable=True)
    phone = Column(String(50), nullable=True)

    latitude = Column(DECIMAL(10, 6), nullable=True)
    longitude = Column(DECIMAL(10, 6), nullable=True)


# --------------------------------------------------------
# MENUS
# --------------------------------------------------------
class Menu(Base):
    __tablename__ = "Menus"

    menu_id = Column(Integer, primary_key=True, autoincrement=True)
    guid = Column(String(50), nullable=False, index=True)
    name = Column(String(100), nullable=False)

    __table_args__ = (
        Index("idx_menus_guid", "guid"),
    )


class MenuGroup(Base):
    __tablename__ = "MenuGroups"

    menu_group_id = Column(Integer, primary_key=True, autoincrement=True)
    guid = Column(String(50), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    menuName = Column(String(100), nullable=False)

    __table_args__ = (
        Index("idx_menugroups_guid", "guid"),
        Index("idx_menugroups_menuName", "menuName"),
    )


class MenuItem(Base):
    __tablename__ = "MenuItems"

    menu_item_id = Column(Integer, primary_key=True, autoincrement=True)

    guid = Column(String(50), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    menuName = Column(String(100), nullable=False)
    menuGroupName = Column(String(100), nullable=False)
    price = Column(DECIMAL(10, 2), nullable=False)

    __table_args__ = (
        Index("idx_menuitems_guid", "guid"),
        Index("idx_menuitems_menuName", "menuName"),
        Index("idx_menuitems_menuGroupName", "menuGroupName"),
    )


# --------------------------------------------------------
# EMPLOYEES
# --------------------------------------------------------
class ToastEmployee(Base):
    __tablename__ = "Employees"

    id = Column(Integer, primary_key=True, autoincrement=True)

    restaurant_guid = Column(String(100), nullable=False, index=True)
    employee_guid = Column(String(100), nullable=False, index=True)

    v2EmployeeGuid = Column(String(100), nullable=True)
    firstName = Column(String(100), nullable=True)
    lastName = Column(String(100), nullable=True)
    chosenName = Column(String(100), nullable=True)
    createdDate = Column(String(50), nullable=True)
    phoneNumber = Column(String(50), nullable=True)
    externalEmployeeId = Column(String(100), nullable=True)
    email = Column(String(255), nullable=True)

    __table_args__ = (
        UniqueConstraint("restaurant_guid", "employee_guid", name="uq_employees_restaurant_employee"),
        Index("idx_employees_restaurant_guid", "restaurant_guid"),
    )


# --------------------------------------------------------
# REVENUE CENTER
# --------------------------------------------------------
class RevenueCenter(Base):
    __tablename__ = "RevenueCenters"

    id = Column(Integer, primary_key=True, autoincrement=True)

    restaurant_guid = Column(String(100), nullable=False, index=True)
    guid = Column(String(100), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    description = Column(String(255), nullable=True)

    __table_args__ = (
        UniqueConstraint("restaurant_guid", "guid", name="uq_revenuecenters_restaurant_guid"),
    )


# --------------------------------------------------------
# SERVICE AREAS
# --------------------------------------------------------
class ServiceArea(Base):
    __tablename__ = "ServiceAreas"

    id = Column(Integer, primary_key=True, autoincrement=True)

    restaurant = Column(String(100), nullable=False)
    restaurant_guid = Column(String(100), nullable=False, index=True)
    guid = Column(String(100), nullable=False, index=True)
    entityType = Column(String(50), nullable=True)
    name = Column(String(100), nullable=True)

    __table_args__ = (
        UniqueConstraint("restaurant_guid", "guid", name="uq_serviceareas_restaurant_guid"),
    )


# --------------------------------------------------------
# TABLES
# --------------------------------------------------------
class ToastTable(Base):
    __tablename__ = "Tables"

    id = Column(Integer, primary_key=True, autoincrement=True)

    restaurant_guid = Column(String(100), nullable=False, index=True)
    restaurant = Column(String(100), nullable=False)

    guid = Column(String(100), nullable=False, index=True)
    name = Column(String(50), nullable=False)
    seat = Column(Integer, nullable=True)
    entityType = Column(String(50), nullable=True)

    serviceArea_guid = Column(String(100), nullable=True)

    __table_args__ = (
        UniqueConstraint("restaurant_guid", "guid", name="uq_tables_restaurant_guid"),
        Index("idx_tables_serviceArea_guid", "serviceArea_guid"),
    )


# --------------------------------------------------------
# DINING OPTIONS
# --------------------------------------------------------
class DiningOption(Base):
    __tablename__ = "DiningOptions"

    id = Column(Integer, primary_key=True, autoincrement=True)

    restaurant_guid = Column(String(100), nullable=False, index=True)
    restaurant_name = Column(String(100), nullable=False)

    guid = Column(String(100), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    behavior = Column(String(50), nullable=True)
    curbside = Column(String(10), nullable=True)

    __table_args__ = (
        UniqueConstraint("restaurant_guid", "guid", name="uq_diningoptions_restaurant_guid"),
    )


# --------------------------------------------------------
# SERVICE CHARGES
# --------------------------------------------------------
class ServiceCharge(Base):
    __tablename__ = "ServiceCharges"

    id = Column(Integer, primary_key=True, autoincrement=True)

    restaurant_guid = Column(String(100), nullable=False, index=True)
    restaurant_name = Column(String(100), nullable=False)

    guid = Column(String(100), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    entityType = Column(String(50), nullable=True)
    destination = Column(String(50), nullable=True)
    gratuity = Column(String(10), nullable=True)
    percent = Column(String(20), nullable=True)

    __table_args__ = (
        UniqueConstraint("restaurant_guid", "guid", name="uq_servicecharges_restaurant_guid"),
    )


# --------------------------------------------------------
# ✅ NEW: DISCOUNTS TABLE (COLLECTS ALL DISCOUNTS INFO)
# - Stores both check-level and item-level discounts
# - item-level rows will have selection_guid set
# - check-level rows will have selection_guid NULL
# --------------------------------------------------------
class ToastOrderDiscount(Base):
    __tablename__ = "order_discounts"

    id = Column(BigInteger, primary_key=True, autoincrement=True)

    restaurant_guid = Column(String(50), nullable=True, index=True)

    order_guid = Column(String(36), nullable=False, index=True)
    check_guid = Column(String(36), nullable=True, index=True)
    selection_guid = Column(String(36), nullable=True, index=True)  # NULL => check-level

    applied_discount_guid = Column(String(36), nullable=False, index=True)  # appliedDiscounts[].guid
    discount_guid = Column(String(36), nullable=True, index=True)  # appliedDiscounts[].discount.guid

    name = Column(String(255), nullable=True)
    entity_type = Column(String(80), nullable=True)
    discount_type = Column(String(50), nullable=True)

    discount_percent = Column(DECIMAL(10, 4), nullable=True)
    discount_amount = Column(DECIMAL(10, 2), nullable=True)
    non_tax_discount_amount = Column(DECIMAL(10, 2), nullable=True)

    processing_state = Column(String(50), nullable=True)

    applied_discount_reason = Column(String(255), nullable=True)
    applied_promo_code = Column(String(255), nullable=True)

    approver_guid = Column(String(36), nullable=True)
    approver_name = Column(String(255), nullable=True)

    trigger_quantity = Column(DECIMAL(10, 4), nullable=True)

    discount_level = Column(
        Enum("CHECK", "ITEM", name="discount_level_enum", native_enum=False),
        nullable=False,
        default="CHECK",
        server_default="CHECK",
    )

    inserted_at = Column(DateTime, nullable=False, server_default=func.now())

    # Unique key helper (MySQL): treat NULL selection as '__CHECK__' so UNIQUE works.
    selection_guid_key = Column(
        String(50),
        Computed("IFNULL(selection_guid, '__CHECK__')", persisted=True),
        nullable=False,
    )

    __table_args__ = (
        UniqueConstraint(
            "order_guid",
            "applied_discount_guid",
            "selection_guid_key",
            name="uq_order_applied_selection",
        ),
        Index("idx_discounts_order_guid", "order_guid"),
        Index("idx_discounts_check_guid", "check_guid"),
        Index("idx_discounts_selection_guid", "selection_guid"),
        Index("idx_discounts_applied_discount_guid", "applied_discount_guid"),
        Index("idx_discounts_discount_guid", "discount_guid"),
        Index("idx_discounts_restaurant_guid", "restaurant_guid"),
    )


# --------------------------------------------------------
# ORDERS / CHECKS / SELECTIONS / PAYMENTS
# --------------------------------------------------------
class Order(Base):
    __tablename__ = "orders"

    id = Column(Integer, primary_key=True, autoincrement=True)

    restaurant_guid = Column(String(100), nullable=False, index=True)
    order_guid = Column(String(100), unique=True, nullable=False, index=True)

    businessDate = Column(Integer, nullable=True, index=True)
    businessDay = Column(String(20), nullable=True, index=True)

    closedDate = Column(DateTime, nullable=True)
    createdDate = Column(DateTime, nullable=True)
    diningOption = Column(String(100), nullable=True)
    modifiedDate = Column(DateTime, nullable=True)
    numberOfGuests = Column(Integer, nullable=True)
    openedDate = Column(DateTime, nullable=True)
    paidDate = Column(DateTime, nullable=True)

    restaurantService = Column(String(100), nullable=True)
    revenueCenter = Column(String(100), nullable=True)
    server = Column(String(100), nullable=True)
    serviceArea = Column(String(100), nullable=True)

    table_name = Column(String(50), nullable=True)
    tableSeat = Column(Integer, nullable=True)

    # ✅ NEW: flags
    has_discounts = Column(Integer, nullable=False, default=0, server_default="0", index=True)
    has_modifiers = Column(Integer, nullable=False, default=0, server_default="0", index=True)

    __table_args__ = (
        Index("idx_orders_restaurant_guid_businessDate", "restaurant_guid", "businessDate"),
        Index("idx_orders_restaurant_guid_businessDay", "restaurant_guid", "businessDay"),
        Index("idx_orders_restaurant_guid_has_discounts", "restaurant_guid", "has_discounts"),
        Index("idx_orders_restaurant_guid_has_modifiers", "restaurant_guid", "has_modifiers"),
    )


class Check(Base):
    __tablename__ = "checks"

    id = Column(Integer, primary_key=True, autoincrement=True)

    order_guid = Column(String(100), nullable=False, index=True)
    check_guid = Column(String(100), unique=True, nullable=False, index=True)

    amount = Column(Float, nullable=True)
    taxAmount = Column(Float, nullable=True)
    totalAmount = Column(Float, nullable=True)
    totalServiceCharges = Column(Float, nullable=True)

    tabName = Column(String(1000), nullable=True)

    closedDate = Column(DateTime, nullable=True)
    createdDate = Column(DateTime, nullable=True)
    modifiedDate = Column(DateTime, nullable=True)
    openedDate = Column(DateTime, nullable=True)
    paidDate = Column(DateTime, nullable=True)

    # Service metadata
    serviceName = Column(String(50), nullable=True)
    serviceOpenTime = Column(String(20), nullable=True)
    serviceCloseTime = Column(String(20), nullable=True)

    # ✅ NEW: flags
    has_discounts = Column(Integer, nullable=False, default=0, server_default="0", index=True)
    has_modifiers = Column(Integer, nullable=False, default=0, server_default="0", index=True)

    __table_args__ = (
        Index("idx_checks_order_guid", "order_guid"),
        Index("idx_checks_order_guid_has_discounts", "order_guid", "has_discounts"),
        Index("idx_checks_order_guid_has_modifiers", "order_guid", "has_modifiers"),
    )


class Selection(Base):
    __tablename__ = "selections"

    id = Column(Integer, primary_key=True, autoincrement=True)

    order_guid = Column(String(100), nullable=False, index=True)
    check_guid = Column(String(100), nullable=False, index=True)
    selection_guid = Column(String(100), unique=True, nullable=False, index=True)

    createdDate = Column(DateTime, nullable=True)
    diningOption = Column(String(100), nullable=True)

    displayName = Column(String(200), nullable=True, index=True)
    itemGroup = Column(String(100), nullable=True, index=True)
    menuGroup = Column(String(100), nullable=True, index=True)

    # Category field
    category = Column(String(50), nullable=True, index=True)

    modifiedDate = Column(DateTime, nullable=True)

    preDiscountPrice = Column(Float, nullable=True)
    price = Column(Float, nullable=True)
    quantity = Column(Float, nullable=True)

    receiptLinePrice = Column(Float, nullable=True)
    tax = Column(Float, nullable=True)

    # ✅ NEW: flags
    has_discounts = Column(Integer, nullable=False, default=0, server_default="0", index=True)
    has_modifiers = Column(Integer, nullable=False, default=0, server_default="0", index=True)

    __table_args__ = (
        Index("idx_selections_order_check", "order_guid", "check_guid"),
        Index("idx_selections_check_has_discounts", "check_guid", "has_discounts"),
        Index("idx_selections_check_has_modifiers", "check_guid", "has_modifiers"),
    )


class Payment(Base):
    __tablename__ = "payments"

    id = Column(Integer, primary_key=True, autoincrement=True)

    guid = Column(String(100), unique=True, nullable=False, index=True)

    order_guid = Column(String(100), nullable=False, index=True)
    check_guid = Column(String(100), nullable=False, index=True)

    amount = Column(Float, nullable=True)

    cardEntryMode = Column(String(50), nullable=True)
    cardType = Column(String(50), nullable=True)
    last4Digits = Column(String(10), nullable=True)

    originalProcessingFee = Column(Float, nullable=True)

    paidBusinessDate = Column(Integer, nullable=True, index=True)
    paidDate = Column(DateTime, nullable=True)

    refund = Column(String(50), nullable=True)
    refundStatus = Column(String(50), nullable=True)

    server = Column(String(100), nullable=True)
    tipAmount = Column(Float, nullable=True)

    type = Column(String(50), nullable=True)

    __table_args__ = (
        Index("idx_payments_order_check", "order_guid", "check_guid"),
    )


# --------------------------------------------------------
# ORDER MODIFIERS
# --------------------------------------------------------
class OrderModifier(Base):
    __tablename__ = "order_modifiers"

    id = Column(Integer, primary_key=True, autoincrement=True)

    # Core identifiers
    order_guid = Column(String(36), nullable=False, index=True)
    modifier_guid = Column(String(36), nullable=False, index=True)

    # Display info
    display_name = Column(String(255), nullable=True)
    option_name = Column(String(255), nullable=True)
    menu_group_name = Column(String(255), nullable=True)

    # Menu item linkage
    menu_item_guid = Column(String(36), nullable=True, index=True)
    menu_item_multi_location_id = Column(String(50), nullable=True)

    # Option group linkage
    option_group_guid = Column(String(36), nullable=True, index=True)
    option_group_multi_location_id = Column(String(50), nullable=True)

    # Pricing
    pre_discount_price = Column(DECIMAL(10, 2), nullable=True)
    price = Column(DECIMAL(10, 2), nullable=True)
    receipt_line_price = Column(DECIMAL(10, 2), nullable=True)

    # Quantity
    quantity = Column(Integer, nullable=True)

    # Type (e.g. MODIFIER, INSTRUCTION, ALLERGY, etc.)
    selection_type = Column(String(50), nullable=True)

    # Timestamps
    created_at = Column(DateTime, nullable=True)
    modified_at = Column(DateTime, nullable=True)
    inserted_at = Column(DateTime, nullable=True)

    # Allergy flag (0/1 in MySQL)
    is_allergy = Column(Integer, nullable=True)

    __table_args__ = (
        Index("idx_order_modifiers_order_guid", "order_guid"),
        Index("idx_order_modifiers_modifier_guid", "modifier_guid"),
        Index("idx_order_modifiers_menu_item_guid", "menu_item_guid"),
        Index("idx_order_modifiers_option_group_guid", "option_group_guid"),
    )


# --------------------------------------------------------
# RESTAURANT SCHEDULE (YOUR TABLE NAME + COLUMNS)
# --------------------------------------------------------
class RestaurantSchedule(Base):
    __tablename__ = "restaurantschedule"

    id = Column(BigInteger, primary_key=True, autoincrement=True)

    restaurantGuid = Column(String(50), nullable=False, index=True)
    restaurantName = Column(String(150), nullable=True)

    scheduleDay = Column(String(10), nullable=False, index=True)

    restaurantOpenTime = Column(Time, nullable=True)
    restaurantCloseTime = Column(Time, nullable=True)

    serviceName = Column(String(50), nullable=True, index=True)
    serviceOpenTime = Column(Time, nullable=True)
    serviceCloseTime = Column(Time, nullable=True)

    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("idx_restaurantschedule_restaurant_day", "restaurantGuid", "scheduleDay"),
        Index("idx_restaurantschedule_restaurant_service", "restaurantGuid", "serviceName"),
    )