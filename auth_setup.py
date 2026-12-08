"""One-time Google OAuth 2.0 login helper to create token.json."""

from app.config import load_config
from app.google_client import GoogleDriveClient


def main() -> None:
    cfg = load_config()
    drive = GoogleDriveClient(cfg)
    print("Membuka browser untuk login Google OAuth...")
    user = drive.authenticate_interactive()
    print(
        f"Berhasil login sebagai: {user.get('displayName', '')} "
        f"<{user.get('emailAddress', '')}>"
    )
    print(f"Token tersimpan di: {cfg.token_path}")


if __name__ == "__main__":
    main()
