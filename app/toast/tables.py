# app/toast/tables.py
from __future__ import annotations

import requests
from typing import Any, Dict, List, Set, Tuple

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.toast.auth import ToastAuth
from config import Config
from app.models import Base, ToastTable


class ToastTables:
    """
    Fetch tables from Toast for all configured restaurants and save into DB.

    Key requirement:
    - Do NOT insert already existing rows.
    - Uses preloaded (restaurant_guid, guid) key set to avoid per-row DB queries.
    """

    def __init__(self) -> None:
        self.auth = ToastAuth()
        self.hostname = Config.HOSTNAME
        self.restaurants = Config.RESTAURANTS  # dict: {restaurant_name: guid}

        # Database setup
        self.engine = create_engine(Config.SQLALCHEMY_DATABASE_URI)
        Base.metadata.create_all(self.engine)
        SessionLocal = sessionmaker(bind=self.engine)
        self.session = SessionLocal()

    def _load_existing_keys(self) -> Set[Tuple[str, str]]:
        """Load existing (restaurant_guid, guid) once to prevent duplicates."""
        rows = self.session.query(ToastTable.restaurant_guid, ToastTable.guid).all()
        return {(r, g) for (r, g) in rows if r and g}

    @staticmethod
    def _safe_int(val: Any) -> Any:
        """Convert to int safely or return None."""
        if val is None or val == "":
            return None
        try:
            return int(val)
        except Exception:
            return None

    def get_all_tables(self) -> List[Dict[str, Any]]:
        headers = self.auth.get_headers()
        all_tables: List[Dict[str, Any]] = []

        existing_keys = self._load_existing_keys()
        new_rows: List[ToastTable] = []

        for name, restaurant_guid in self.restaurants.items():
            print(f"🔹 Fetching tables for: {name}")
            headers["Toast-Restaurant-External-ID"] = restaurant_guid
            url = f"{self.hostname}/config/v2/tables"

            try:
                response = requests.get(url, headers=headers, timeout=30)
                response.raise_for_status()
                data = response.json()
            except requests.RequestException as e:
                print(f"❌ Failed to fetch tables for {name}: {e}")
                continue
            except ValueError:
                print(f"❌ Invalid JSON for {name}")
                continue

            if not isinstance(data, list):
                print(f"❌ Unexpected response shape for {name}: expected list.")
                continue

            for table in data:
                if not isinstance(table, dict):
                    continue

                guid = table.get("guid")
                if not guid:
                    continue

                # Safely extract serviceArea guid if exists
                service_area_guid = None
                service_area = table.get("serviceArea")
                if isinstance(service_area, dict):
                    service_area_guid = service_area.get("guid")

                # Seat might exist depending on your Toast config / API version
                seat_val = None
                if "seat" in table:
                    seat_val = self._safe_int(table.get("seat"))
                elif "seats" in table:
                    seat_val = self._safe_int(table.get("seats"))
                elif "seatsCount" in table:
                    seat_val = self._safe_int(table.get("seatsCount"))

                key = (restaurant_guid, guid)

                # Always append to return payload
                all_tables.append(
                    {
                        "restaurant": name,
                        "restaurant_guid": restaurant_guid,
                        "guid": guid,
                        "name": table.get("name"),
                        "entityType": table.get("entityType"),
                        "serviceArea_guid": service_area_guid,
                        "seat": seat_val,
                    }
                )

                # Skip if already exists
                if key in existing_keys:
                    continue

                new_rows.append(
                    ToastTable(
                        restaurant_guid=restaurant_guid,
                        restaurant=name,
                        guid=guid,
                        name=table.get("name"),
                        seat=seat_val,  # your model has seat nullable
                        entityType=table.get("entityType"),
                        serviceArea_guid=service_area_guid,
                    )
                )
                existing_keys.add(key)

        # Bulk insert only new rows
        if new_rows:
            self.session.bulk_save_objects(new_rows)
            self.session.commit()

        print(f"✅ Tables sync complete. Added {len(new_rows)} new rows.")
        return all_tables


# -----------------------------
# Usage
# -----------------------------
if __name__ == "__main__":
    toast_tables = ToastTables()
    result = toast_tables.get_all_tables()
    print(f"Fetched: {len(result)}")