# app/toast/revenueCenters.py
from __future__ import annotations

import requests
from typing import Any, Dict, List, Set, Tuple

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.toast.auth import ToastAuth
from config import Config
from app.models import Base, RevenueCenter


class ToastRevenueCenters:
    """
    Fetch revenue centers from Toast for all configured restaurants and save into DB.

    Key requirement:
    - Do NOT insert rows that already exist.
    - Uses a preloaded set of existing (restaurant_guid, guid) keys to avoid per-row DB queries.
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

    def _load_existing_keys(self) -> Set[Tuple[str, str]]:
        """Load existing (restaurant_guid, guid) keys once to prevent duplicates."""
        rows = self.session.query(RevenueCenter.restaurant_guid, RevenueCenter.guid).all()
        return {(r, g) for (r, g) in rows if r and g}

    def get_all_revenue_centers(self) -> List[Dict[str, Any]]:
        headers = self.auth.get_headers()
        all_centers: List[Dict[str, Any]] = []

        existing_keys = self._load_existing_keys()
        new_rows: List[RevenueCenter] = []

        for name, restaurant_guid in self.restaurants.items():
            print(f"🔹 Fetching revenue centers for: {name}")
            headers["Toast-Restaurant-External-ID"] = restaurant_guid
            url = f"{self.hostname}/config/v2/revenueCenters"

            try:
                response = requests.get(url, headers=headers, timeout=30)
                response.raise_for_status()
                data = response.json()
            except requests.RequestException as e:
                print(f"❌ Failed to fetch revenue centers for {name}: {e}")
                continue
            except ValueError:
                print(f"❌ Invalid JSON for {name}")
                continue

            if not isinstance(data, list):
                print(f"❌ Unexpected response shape for {name}: expected list, got {type(data)}")
                continue

            for center in data:
                if not isinstance(center, dict):
                    continue

                guid = center.get("guid")
                if not guid:
                    continue

                key = (restaurant_guid, guid)

                # Build response payload always (even if already exists)
                all_centers.append(
                    {
                        "restaurant": name,
                        "restaurant_guid": restaurant_guid,
                        "guid": guid,
                        "name": center.get("name"),
                        "description": center.get("description"),
                    }
                )

                # Skip if exists
                if key in existing_keys:
                    continue

                # Create new row
                new_rows.append(
                    RevenueCenter(
                        restaurant_guid=restaurant_guid,
                        guid=guid,
                        name=center.get("name"),
                        description=center.get("description"),
                    )
                )
                existing_keys.add(key)

        # Insert only new rows
        if new_rows:
            self.session.bulk_save_objects(new_rows)
            self.session.commit()

        print(f"✅ Revenue centers sync complete. Added {len(new_rows)} new rows.")
        return all_centers


# -----------------------------
# Usage
# -----------------------------
if __name__ == "__main__":
    toast_rc = ToastRevenueCenters()
    result = toast_rc.get_all_revenue_centers()
    print(f"Fetched: {len(result)}")