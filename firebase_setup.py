"""Firebase Admin SDK initialization and Firestore client access."""
import json
import os

import firebase_admin
from firebase_admin import credentials, firestore

_db = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Filenames we look for in the project root, in order.
KEY_FILENAMES = ("serviceAccount.json", "serviceAccountKey.json")


def _find_key_file():
    """Return the path to the service account JSON, or None if there isn't one."""
    configured = os.environ.get("FIREBASE_CREDENTIALS_PATH")
    if configured:
        path = configured if os.path.isabs(configured) else os.path.join(BASE_DIR, configured)
        return path if os.path.exists(path) else None

    for name in KEY_FILENAMES:
        path = os.path.join(BASE_DIR, name)
        if os.path.exists(path):
            return path
    return None


def _build_credentials():
    """Load service account credentials from a file path or an inline JSON env var."""
    cred_json = os.environ.get("FIREBASE_CREDENTIALS_JSON")
    if cred_json:
        return credentials.Certificate(json.loads(cred_json))

    path = _find_key_file()
    if path is None:
        raise FileNotFoundError(
            "Firebase service account key not found. Expected one of "
            f"{' or '.join(KEY_FILENAMES)} in {BASE_DIR}, or set "
            "FIREBASE_CREDENTIALS_PATH in your .env file.\n"
            "Download it from Firebase Console > Project settings > "
            "Service accounts > Generate new private key."
        )
    return credentials.Certificate(path)


def get_db():
    """Return a shared Firestore client, initializing the app on first use."""
    global _db
    if _db is None:
        if not firebase_admin._apps:
            firebase_admin.initialize_app(_build_credentials())
        _db = firestore.client()
    return _db
