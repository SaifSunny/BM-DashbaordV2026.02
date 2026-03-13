# app/toast/serviceCharges.py
from __future__ import annotations

import requests
from typing import Any, Dict, List, Set, Tuple

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.toast.auth import ToastAuth
from config import Config
from app.models import Base, ServiceCharge


class ToastServiceCharges:
    """
    Fetch service charges from Toast for all configured restaurants and save into DB.

    Key requirement:
    - Do NOT insert rows that already exist.
    - Uses a preloaded set of existing (restaurant_guid, guid) keys to avoid per-row DB queries.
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
        """Load existing (restaurant_guid, guid) keys once to prevent duplicates."""
        rows = self.session.query(ServiceCharge.restaurant_guid, ServiceCharge.guid).all()
        return {(r, g) for (r, g) in rows if r and g}

    @staticmethod
    def _safe_percent(val: Any) -> Any:
        """
        Your ServiceCharge.percent column is String(20).
        Toast may return int/float/Decimal/None.
        Store as string or None.
        """
        if val is None or val == "":
            return None
        try:
            return str(val)
        except Exception:
            return None

    def fetch_and_save(self) -> List[Dict[str, Any]]:
        headers = self.auth.get_headers()
        all_service_charges: List[Dict[str, Any]] = []

        existing_keys = self._load_existing_keys()
        new_rows: List[ServiceCharge] = []

        for restaurant_name, restaurant_guid in self.restaurants.items():
            print(f"🔹 Fetching service charges for: {restaurant_name}")
            headers["Toast-Restaurant-External-ID"] = restaurant_guid
            url = f"{self.hostname}/config/v2/serviceCharges"

            try:
                response = requests.get(url, headers=headers, timeout=30)
                response.raise_for_status()
                data = response.json()
            except requests.RequestException as e:
                print(f"❌ Failed to fetch service charges for {restaurant_name}: {e}")
                continue
            except ValueError:
                print(f"❌ Invalid JSON for {restaurant_name}")
                continue

            if not isinstance(data, list):
                print(f"❌ Unexpected response shape for {restaurant_name}: expected list.")
                continue

            for sc in data:
                if not isinstance(sc, dict):
                    continue

                guid = sc.get("guid")
                if not guid:
                    continue

                key = (restaurant_guid, guid)

                # Always include in returned payload
                all_service_charges.append(
                    {
                        "restaurant_guid": restaurant_guid,
                        "restaurant_name": restaurant_name,
                        "guid": guid,
                        "name": sc.get("name"),
                        "entityType": sc.get("entityType"),
                        "destination": sc.get("destination"),
                        "gratuity": sc.get("gratuity"),
                        "percent": sc.get("percent"),
                    }
                )

                # Skip if already saved
                if key in existing_keys:
                    continue

                new_rows.append(
                    ServiceCharge(
                        restaurant_guid=restaurant_guid,
                        restaurant_name=restaurant_name,
                        guid=guid,
                        name=sc.get("name"),
                        entityType=sc.get("entityType"),
                        destination=sc.get("destination"),
                        gratuity=sc.get("gratuity"),
                        percent=self._safe_percent(sc.get("percent")),
                    )
                )
                existing_keys.add(key)

        # Bulk insert only new rows
        if new_rows:
            self.session.bulk_save_objects(new_rows)
            self.session.commit()

        print(f"✅ Service charges sync complete. Added {len(new_rows)} new rows.")
        return all_service_charges


# -----------------------------
# Usage
# -----------------------------
if __name__ == "__main__":
    toast_sc = ToastServiceCharges()
    result = toast_sc.fetch_and_save()
    print(f"Fetched: {len(result)}")