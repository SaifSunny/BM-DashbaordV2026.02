# app/toast/employees.py

from __future__ import annotations

import requests
from typing import Any, Dict, List

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config import Config
from app.models import Base, ToastEmployee
from app.toast.auth import ToastAuth


class ToastEmployees:
    """
    Fetches employees from Toast for all configured restaurants and saves them to DB.

    REQUIREMENT (your ask):
    - Do NOT fetch employees again if they already exist in DB.
      -> This implementation SKIPS the Toast API call for a restaurant if employees already exist for that branch.
         (This is the only way to truly avoid re-fetching existing employees.)

    Notes:
    - If you want "incremental updates" (fetch anyway but only insert new), tell me and I’ll switch modes.
    """

    def __init__(self):
        self.auth = ToastAuth()
        self.hostname = Config.HOSTNAME
        self.restaurants = Config.RESTAURANTS  # dict: {restaurant_name: restaurant_guid}

        # DB setup
        self.engine = create_engine(Config.SQLALCHEMY_DATABASE_URI, echo=False, future=True)
        Base.metadata.create_all(self.engine)
        SessionLocal = sessionmaker(bind=self.engine)
        self.session = SessionLocal()

    def get_all_employees(self) -> List[Dict[str, Any]]:
        headers = self.auth.get_headers()
        all_employees: List[Dict[str, Any]] = []

        inserted_count = 0
        skipped_branch_count = 0
        skipped_existing_count = 0

        for restaurant_name, restaurant_guid in self.restaurants.items():
            # ---- HARD SKIP: if branch already has any employees, do not fetch again ----
            already_has_any = (
                self.session.query(ToastEmployee.id)
                .filter(ToastEmployee.restaurant_guid == restaurant_guid)
                .limit(1)
                .first()
            )
            if already_has_any:
                print(f"⏭️ Skipping employees fetch for {restaurant_name} ({restaurant_guid}) - already in DB")
                skipped_branch_count += 1
                continue

            print(f"🔹 Fetching employees for: {restaurant_name} ({restaurant_guid})")
            headers["Toast-Restaurant-External-ID"] = restaurant_guid
            url = f"{self.hostname}/labor/v1/employees"

            try:
                response = requests.get(url, headers=headers, timeout=15)
                response.raise_for_status()
                data = response.json()
            except requests.RequestException as e:
                print(f"❌ Failed to fetch employees for {restaurant_name}: {e}")
                continue
            except ValueError:
                print(f"❌ Invalid JSON response for {restaurant_name}")
                continue

            if not isinstance(data, list):
                print(f"❌ Unexpected employees payload for {restaurant_name}: not a list")
                continue

            # ---- preload existing map (should be empty because we skipped if any exist) ----
            existing_map: Dict[str, ToastEmployee] = {
                e.employee_guid: e
                for e in self.session.query(ToastEmployee)
                .filter(ToastEmployee.restaurant_guid == restaurant_guid)
                .all()
                if e.employee_guid
            }

            for emp in data:
                if not isinstance(emp, dict):
                    continue

                emp_guid = emp.get("guid")
                if not emp_guid:
                    continue

                # If somehow exists, skip insert (extra safety)
                if emp_guid in existing_map:
                    skipped_existing_count += 1
                    continue

                row = ToastEmployee(
                    restaurant_guid=restaurant_guid,
                    employee_guid=emp_guid,
                    v2EmployeeGuid=emp.get("v2EmployeeGuid"),
                    firstName=emp.get("firstName"),
                    lastName=emp.get("lastName"),
                    chosenName=emp.get("chosenName"),
                    createdDate=emp.get("createdDate"),
                    phoneNumber=emp.get("phoneNumber"),
                    externalEmployeeId=emp.get("externalEmployeeId"),
                    email=emp.get("email"),
                )

                self.session.add(row)
                existing_map[emp_guid] = row
                inserted_count += 1

                all_employees.append(
                    {
                        "restaurant": restaurant_name,
                        "restaurant_guid": restaurant_guid,
                        "employee_guid": emp_guid,
                        "v2EmployeeGuid": emp.get("v2EmployeeGuid"),
                        "firstName": emp.get("firstName"),
                        "lastName": emp.get("lastName"),
                        "chosenName": emp.get("chosenName"),
                        "createdDate": emp.get("createdDate"),
                        "phoneNumber": emp.get("phoneNumber"),
                        "externalEmployeeId": emp.get("externalEmployeeId"),
                        "email": emp.get("email"),
                    }
                )

        try:
            self.session.commit()
            print(
                f"✅ Employees saved. inserted={inserted_count}, "
                f"skipped_branches={skipped_branch_count}, skipped_existing={skipped_existing_count}"
            )
        except Exception as e:
            self.session.rollback()
            print(f"❌ Error saving employees to DB: {e}")

        return all_employees


if __name__ == "__main__":
    te = ToastEmployees()
    employees = te.get_all_employees()
    print(f"Total employees inserted this run: {len(employees)}")