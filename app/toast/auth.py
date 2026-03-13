import requests
from config import Config

class ToastAuth:
    def __init__(self):
        self.access_token: str | None = None

    def authenticate(self) -> str:
        """Authenticate with Toast API and store access token."""
        if self.access_token:
            return self.access_token

        url = f"{Config.HOSTNAME}/authentication/v1/authentication/login"
        payload = {
            "clientId": Config.CLIENT_ID,
            "clientSecret": Config.CLIENT_SECRET,
            "userAccessType": "TOAST_MACHINE_CLIENT"
        }

        response = requests.post(url, json=payload)
        if response.status_code != 200:
            raise Exception(f"Authentication failed: {response.text}")

        token_data = response.json().get("token", {})
        self.access_token = token_data.get("accessToken")
        print("✅ Authenticated successfully.")
        return self.access_token

    def get_headers(self) -> dict:
        """Return headers with Bearer token for API calls."""
        token = self.authenticate()
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
