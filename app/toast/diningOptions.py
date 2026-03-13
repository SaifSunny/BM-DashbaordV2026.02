# app/toast/diningOptions.py

from __future__ import annotations

import requests
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config import Config
from app.models import Base, DiningOption
from app.toast.auth import ToastAuth


class ToastDiningOptions:
    """
    Fetches Dining Options from Toast for all configured restaurants and saves them to DB.

    Key behavior:
    - Does NOT insert duplicates (checks existing rows by restaurant_guid + guid).
    - Updates existing rows if fields changed (name/behavior/curbside/restaurant_name).
    - Commits once at the end for efficiency.
    """

    def __init__(self):
        self.auth = ToastAuth()
        self.hostname = Config.HOSTNAME
        self.restaurants = Config.RESTAURANTS

        # DB setup
        self.engine = create_engine(Config.SQLALCHEMY_DATABASE_URI)
        Base.metadata.create_all(self.engine)
        SessionLocal = sessionmaker(bind=self.engine)
        self.session = SessionLocal()

    def get_all_dining_options(self) -> List[Dict[str, Any]]:
        headers = self.auth.get_headers()

        all_options: List[Dict[str, Any]] = []
        inserted_count = 0
        updated_count = 0
        skipped_count = 0

        for restaurant_name, restaurant_guid in self.restaurants.items():
            print(f"🔹 Fetching dining options for: {restaurant_name}")
            headers["Toast-Restaurant-External-ID"] = restaurant_guid
            url = f"{self.hostname}/config/v2/diningOptions"

            try:
                response = requests.get(url, headers=headers, timeout=30)
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, list):
                    print(f"❌ Unexpected diningOptions payload for {restaurant_name}: not a list")
                    continue
            except requests.RequestException as e:
                print(f"❌ Failed to fetch dining options for {restaurant_name}: {e}")
                continue
            except ValueError:
                print(f"❌ Invalid JSON for {restaurant_name}")
                continue

            # ---- preload existing rows for this restaurant to avoid N queries ----
            existing_rows = self.session.query(DiningOption).filter_by(restaurant_guid=restaurant_guid).all()
            existing_map: Dict[str, DiningOption] = {row.guid: row for row in existing_rows if row.guid}

            for option in data:
                if not isinstance(option, dict):
                    continue

                guid = option.get("guid")
                if not guid:
                    continue

                name = option.get("name")
                behavior = option.get("behavior")
                curbside_val = option.get("curbside")
                curbside = None if curbside_val is None else str(curbside_val)

                row = existing_map.get(guid)

                if row is None:
                    # INSERT (new)
                    row = DiningOption(
                        restaurant_guid=restaurant_guid,
                        restaurant_name=restaurant_name,
                        guid=guid,
                        name=name,
                        behavior=behavior,
                        curbside=curbside,
                    )
                    self.session.add(row)
                    existing_map[guid] = row
                    inserted_count += 1
                else:
                    # UPDATE ONLY IF CHANGED (prevents pointless writes)
                    changed = False

                    if getattr(row, "restaurant_name", None) != restaurant_name:
                        row.restaurant_name = restaurant_name
                        changed = True

                    if getattr(row, "name", None) != name:
                        row.name = name
                        changed = True

                    if getattr(row, "behavior", None) != behavior:
                        row.behavior = behavior
                        changed = True

                    if getattr(row, "curbside", None) != curbside:
                        row.curbside = curbside
                        changed = True

                    if changed:
                        updated_count += 1
                    else:
                        skipped_count += 1

                all_options.append(
                    {
                        "restaurant": restaurant_name,
                        "restaurant_guid": restaurant_guid,
                        "guid": guid,
                        "name": name,
                        "behavior": behavior,
                        "curbside": curbside_val,
                    }
                )

        self.session.commit()
        print(
            f"✅ Dining options saved. inserted={inserted_count}, updated={updated_count}, skipped={skipped_count}"
        )
        return all_options