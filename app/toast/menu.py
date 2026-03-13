# app/toast/menu.py
from __future__ import annotations

import requests
from decimal import Decimal
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config import Config
from app.toast.auth import ToastAuth
from app.models import Base, Restaurant, Menu, MenuGroup, MenuItem


class ToastMenu:
    """
    Fetch menus from Toast across all configured restaurants and save into DB.

    Key requirement:
    - Do NOT re-insert already existing rows.
    - Uses bulk "existing GUID" sets to avoid per-row DB queries.
    - Commits in controlled batches.
    """

    def __init__(self) -> None:
        self.auth = ToastAuth()
        self.hostname = Config.HOSTNAME
        self.restaurants = Config.RESTAURANTS  # dict: {name: guid}

        # Database setup
        self.engine = create_engine(Config.SQLALCHEMY_DATABASE_URI)
        Base.metadata.create_all(self.engine)
        SessionLocal = sessionmaker(bind=self.engine)
        self.session = SessionLocal()

    # --------------------------------------------------------
    # Helpers
    # --------------------------------------------------------
    @staticmethod
    def _safe_decimal(val: Any, default: str = "0.00") -> Decimal:
        """Toast price might be None/float/int/str. Convert to Decimal safely."""
        if val is None or val == "":
            return Decimal(default)
        try:
            return Decimal(str(val))
        except Exception:
            return Decimal(default)

    def _load_existing_guids(self) -> Tuple[Set[str], Set[str], Set[str], Set[str]]:
        """
        Load existing GUIDs once to prevent re-inserts.
        Returns: (restaurants, menus, groups, items)
        """
        existing_restaurants = {r.restaurantGuid for r in self.session.query(Restaurant.restaurantGuid).all()}
        existing_menus = {m.guid for m in self.session.query(Menu.guid).all()}
        existing_groups = {g.guid for g in self.session.query(MenuGroup.guid).all()}
        existing_items = {i.guid for i in self.session.query(MenuItem.guid).all()}
        return existing_restaurants, existing_menus, existing_groups, existing_items

    # --------------------------------------------------------
    # Main
    # --------------------------------------------------------
    def get_all_menus(self) -> Dict[str, Any]:
        headers = self.auth.get_headers()

        # Load existing GUIDs ONCE (fast + avoids duplicate inserts)
        (
            existing_restaurants,
            existing_menus,
            existing_groups,
            existing_items,
        ) = self._load_existing_guids()

        # Collect unique entries across all restaurants (in-memory)
        unique_restaurants: Dict[str, str] = {}  # restaurantGuid -> name
        unique_menus: Dict[str, str] = {}        # menuGuid -> menuName

        # groupGuid -> {name, menuName}
        unique_groups: Dict[str, Dict[str, str]] = {}

        # itemGuid -> {name, price, menuName, menuGroupName}
        unique_items: Dict[str, Dict[str, Any]] = {}

        for name, guid in self.restaurants.items():
            print(f"🔹 Fetching menu for: {name}")
            headers["Toast-Restaurant-External-ID"] = guid

            try:
                response = requests.get(
                    f"{self.hostname}/menus/v2/menus",
                    headers=headers,
                    timeout=30,
                )
            except requests.RequestException as e:
                print(f"❌ Network error fetching menu for {name}: {e}")
                continue

            if response.status_code != 200:
                print(f"❌ Failed to fetch menu for {name}: {response.status_code} {response.text}")
                continue

            try:
                data = response.json()
            except ValueError:
                print(f"❌ Invalid JSON returned by Toast for {name}")
                continue

            restaurant_guid = data.get("restaurantGuid") or guid
            unique_restaurants[restaurant_guid] = name

            for menu_data in data.get("menus", []) or []:
                menu_guid = menu_data.get("guid")
                if not menu_guid:
                    continue
                menu_name = menu_data.get("name") or "Unnamed Menu"
                unique_menus[menu_guid] = menu_name

                for group_data in menu_data.get("menuGroups", []) or []:
                    group_guid = group_data.get("guid")
                    if not group_guid:
                        continue
                    group_name = group_data.get("name") or "Unnamed Group"

                    # Keep group with menu name context (your schema includes menuName)
                    unique_groups[group_guid] = {
                        "name": group_name,
                        "menuName": menu_name,
                    }

                    for item_data in group_data.get("menuItems", []) or []:
                        item_guid = item_data.get("guid")
                        if not item_guid:
                            continue
                        item_name = item_data.get("name") or "Unnamed Item"
                        price = self._safe_decimal(item_data.get("price"))

                        # Keep item with both menu and group name context
                        unique_items[item_guid] = {
                            "name": item_name,
                            "price": price,
                            "menuName": menu_name,
                            "menuGroupName": group_name,
                        }

        # --------------------------------------------------------
        # Push to DB (ONLY new rows)
        # --------------------------------------------------------
        added = {
            "restaurants": 0,
            "menus": 0,
            "groups": 0,
            "items": 0,
        }

        # Restaurants
        new_restaurant_rows: List[Restaurant] = []
        for r_guid, r_name in unique_restaurants.items():
            if r_guid in existing_restaurants:
                continue
            # Your Restaurant model uses "name" not "restaurantName"
            new_restaurant_rows.append(Restaurant(restaurantGuid=r_guid, name=r_name))
            existing_restaurants.add(r_guid)

        if new_restaurant_rows:
            self.session.bulk_save_objects(new_restaurant_rows)
            self.session.commit()
            added["restaurants"] = len(new_restaurant_rows)

        # Menus
        new_menu_rows: List[Menu] = []
        for m_guid, m_name in unique_menus.items():
            if m_guid in existing_menus:
                continue
            new_menu_rows.append(Menu(guid=m_guid, name=m_name))
            existing_menus.add(m_guid)

        if new_menu_rows:
            self.session.bulk_save_objects(new_menu_rows)
            self.session.commit()
            added["menus"] = len(new_menu_rows)

        # MenuGroups
        new_group_rows: List[MenuGroup] = []
        for g_guid, g_data in unique_groups.items():
            if g_guid in existing_groups:
                continue
            new_group_rows.append(
                MenuGroup(
                    guid=g_guid,
                    name=g_data["name"],
                    menuName=g_data["menuName"],
                )
            )
            existing_groups.add(g_guid)

        if new_group_rows:
            self.session.bulk_save_objects(new_group_rows)
            self.session.commit()
            added["groups"] = len(new_group_rows)

        # MenuItems
        new_item_rows: List[MenuItem] = []
        for i_guid, i_data in unique_items.items():
            if i_guid in existing_items:
                continue
            new_item_rows.append(
                MenuItem(
                    guid=i_guid,
                    name=i_data["name"],
                    menuName=i_data["menuName"],
                    menuGroupName=i_data["menuGroupName"],
                    price=i_data["price"],
                )
            )
            existing_items.add(i_guid)

        if new_item_rows:
            self.session.bulk_save_objects(new_item_rows)
            self.session.commit()
            added["items"] = len(new_item_rows)

        print(
            "🎉 Menu sync complete. "
            f"Added restaurants={added['restaurants']}, menus={added['menus']}, "
            f"groups={added['groups']}, items={added['items']}"
        )

        # Return summary (keeps your original style)
        return {
            "status": "success",
            "added": added,
            "restaurants": list(unique_restaurants.values()),
            "menus": list(unique_menus.values()),
            "groups": [f"{g['menuName']} - {g['name']}" for g in unique_groups.values()],
            "items": [f"{i['menuName']} | {i['menuGroupName']} | {i['name']}" for i in unique_items.values()],
        }


# -----------------------------
# Usage Example
# -----------------------------
if __name__ == "__main__":
    toast = ToastMenu()
    result = toast.get_all_menus()
    print(result)