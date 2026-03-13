# app/toast/restaurant.py
from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any, Dict, List

import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.toast.auth import ToastAuth
from config import Config
from app.models import Base, Restaurant

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")


class ToastRestaurant:
    """
    Fetch and save ONLY restaurant-level data from Toast.

    - Removes all schedule-related logic.
    - Upserts Restaurant rows by restaurantGuid.
    - Does not assume external sources beyond Toast.
    """

    def __init__(self) -> None:
        self.auth = ToastAuth()
        self.hostname = Config.HOSTNAME
        self.restaurants = Config.RESTAURANTS

        self.engine = create_engine(Config.SQLALCHEMY_DATABASE_URI)
        Base.metadata.create_all(self.engine)
        SessionLocal = sessionmaker(bind=self.engine)
        self.session = SessionLocal()

    @staticmethod
    def _to_decimal_6(val: Any) -> Any:
        """Convert lat/long safely to Decimal(10,6)-friendly value or None."""
        if val is None or val == "":
            return None
        try:
            # keep 6 dp (DB column is DECIMAL(10,6))
            return Decimal(str(val)).quantize(Decimal("0.000001"))
        except Exception:
            return None

    def get_all_restaurants(self) -> List[Dict[str, Any]]:
        headers = self.auth.get_headers()
        all_data: List[Dict[str, Any]] = []

        for name, guid in self.restaurants.items():
            logging.info(f"📦 Fetching restaurant data for: {name}")
            headers["Toast-Restaurant-External-ID"] = guid
            url = f"{self.hostname}/restaurants/v1/restaurants/{guid}"

            try:
                response = requests.get(url, headers=headers, timeout=30)
                response.raise_for_status()
                data = response.json()
            except requests.RequestException as e:
                logging.error(f"❌ HTTP request failed for {name}: {e}")
                continue
            except ValueError:
                logging.error(f"❌ Invalid JSON response for {name}")
                continue

            general = data.get("general", {}) or {}
            urls = data.get("urls", {}) or {}
            location = data.get("location", {}) or {}

            # -------- Upsert Restaurant --------
            restaurant = self.session.query(Restaurant).filter_by(restaurantGuid=guid).first()
            if not restaurant:
                restaurant = Restaurant(restaurantGuid=guid)

            restaurant.name = general.get("name")
            restaurant.locationName = general.get("locationName")
            restaurant.description = general.get("description")
            restaurant.timeZone = general.get("timeZone")
            restaurant.currencyCode = general.get("currencyCode")
            restaurant.firstBusinessDate = general.get("firstBusinessDate")

            restaurant.website = urls.get("website")
            restaurant.facebook = urls.get("facebook")
            restaurant.twitter = urls.get("twitter")
            restaurant.orderOnline = urls.get("orderOnline")

            restaurant.address1 = location.get("address1")
            restaurant.address2 = location.get("address2")
            restaurant.city = location.get("city")
            restaurant.stateCode = location.get("stateCode")
            restaurant.zipCode = location.get("zipCode")
            restaurant.country = location.get("country")
            restaurant.phone = location.get("phone")

            restaurant.latitude = self._to_decimal_6(location.get("latitude"))
            restaurant.longitude = self._to_decimal_6(location.get("longitude"))

            self.session.add(restaurant)
            self.session.commit()

            all_data.append(
                {
                    "restaurantGuid": guid,
                    "name": restaurant.name,
                    "locationName": restaurant.locationName,
                    "timeZone": restaurant.timeZone,
                    "currencyCode": restaurant.currencyCode,
                    "firstBusinessDate": restaurant.firstBusinessDate,
                    "address1": restaurant.address1,
                    "address2": restaurant.address2,
                    "city": restaurant.city,
                    "stateCode": restaurant.stateCode,
                    "zipCode": restaurant.zipCode,
                    "country": restaurant.country,
                    "phone": restaurant.phone,
                    "latitude": str(restaurant.latitude) if restaurant.latitude is not None else None,
                    "longitude": str(restaurant.longitude) if restaurant.longitude is not None else None,
                    "website": restaurant.website,
                    "facebook": restaurant.facebook,
                    "twitter": restaurant.twitter,
                    "orderOnline": restaurant.orderOnline,
                }
            )

        logging.info("✅ All restaurant data saved successfully!")
        return all_data


# -----------------------------
# Usage
# -----------------------------
if __name__ == "__main__":
    toast_restaurant = ToastRestaurant()
    result = toast_restaurant.get_all_restaurants()
    print(result)