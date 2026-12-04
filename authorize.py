from google_auth_oauthlib.flow import InstalledAppFlow
import json
import os

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify"
]
TOKEN_PATH = "token.json"


def load_refresh_token(path=TOKEN_PATH):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, TypeError):
        return None
    refresh_token = data.get("refresh_token") if isinstance(data, dict) else None
    return refresh_token if isinstance(refresh_token, str) and refresh_token else None


def save_token(creds, path=TOKEN_PATH):
    token_data = json.loads(creds.to_json())
    if not token_data.get("refresh_token"):
        refresh_token = load_refresh_token(path)
        if refresh_token:
            token_data["refresh_token"] = refresh_token
    temp_path = f"{path}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(token_data, f)
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)
    return bool(token_data.get("refresh_token"))


def main():
    flow = InstalledAppFlow.from_client_secrets_file("oauth-credentials.json", SCOPES)
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    if save_token(creds):
        print("Authorization successful. token.json saved.")
    else:
        print("WARNING: token.json has no refresh token; scheduled runs may fail.")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
