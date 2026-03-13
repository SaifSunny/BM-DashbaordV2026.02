# app/toast/serviceAreas.py
from __future__ import annotations

import requests
from typing import Any, Dict, List, Set, Tuple

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.toast.auth import ToastAuth
from config import Config
from app.models import Base, ServiceArea


class ToastServiceAreas:
    """
    Fetch service areas from Toast for all configured restaurants.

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
        """Load existing (restaurant_guid, guid) combinations once."""
        rows = self.session.query(ServiceArea.restaurant_guid, ServiceArea.guid).all()
        return {(r, g) for (r, g) in rows if r and g}

    def get_all_service_areas(self) -> List[Dict[str, Any]]:
        headers = self.auth.get_headers()
        all_areas: List[Dict[str, Any]] = []

        existing_keys = self._load_existing_keys()
        new_rows: List[ServiceArea] = []

        for restaurant_name, restaurant_guid in self.restaurants.items():
            print(f"🔹 Fetching service areas for: {restaurant_name}")
            headers["Toast-Restaurant-External-ID"] = restaurant_guid
            url = f"{self.hostname}/config/v2/serviceAreas"

            try:
                response = requests.get(url, headers=headers, timeout=30)
                response.raise_for_status()
                data = response.json()
            except requests.RequestException as e:
                print(f"❌ Failed to fetch service areas for {restaurant_name}: {e}")
                continue
            except ValueError:
                print(f"❌ Invalid JSON for {restaurant_name}")
                continue

            if not isinstance(data, list):
                print(f"❌ Unexpected response shape for {restaurant_name}: expected list.")
                continue

            for area in data:
                if not isinstance(area, dict):
                    continue

                guid = area.get("guid")
                if not guid:
                    continue

                key = (restaurant_guid, guid)

                # Always append to return payload
                all_areas.append(
                    {
                        "restaurant": restaurant_name,
                        "restaurant_guid": restaurant_guid,
                        "guid": guid,
                        "entityType": area.get("entityType"),
                        "name": area.get("name"),
                    }
                )

                # Skip if already exists
                if key in existing_keys:
                    continue

                # Add new DB row
                new_rows.append(
                    ServiceArea(
                        restaurant=restaurant_name,
                        restaurant_guid=restaurant_guid,
                        guid=guid,
                        entityType=area.get("entityType"),
                        name=area.get("name"),
                    )
                )
                existing_keys.add(key)

        # Bulk insert only new rows
        if new_rows:
            self.session.bulk_save_objects(new_rows)
            self.session.commit()

        print(f"✅ Service areas sync complete. Added {len(new_rows)} new rows.")
        return all_areas


# -----------------------------
# Usage
# -----------------------------
if __name__ == "__main__":
    toast_sa = ToastServiceAreas()
    result = toast_sa.get_all_service_areas()
    print(f"Fetched: {len(result)}")