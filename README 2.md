# MealBridge

A Flask web app that connects meal donors/providers with community groups who
distribute meals to people in need. This stage covers **registration and login**
backed by Firebase Firestore.

## Setup

1. Install dependencies:

   ```
   .venv/bin/pip install -r requirements.txt
   ```

2. Create a Firebase project at https://console.firebase.google.com, then:
   - Open **Build > Firestore Database** and create a database.
   - Go to **Project settings > Service accounts > Generate new private key**.
   - Save the downloaded JSON as `serviceAccount.json` in this folder.

   The app looks for `serviceAccount.json` (then `serviceAccountKey.json`) in the
   project root. To keep the key elsewhere, set `FIREBASE_CREDENTIALS_PATH` in
   `.env`. Either filename is gitignored — never commit the key.

3. Copy `.env.example` to `.env` and set a real `SECRET_KEY`.

4. Run it:

   ```
   .venv/bin/python app.py
   ```

   Then open http://127.0.0.1:5000.

## Firestore data

Users live in the `users` collection, one document per account:

| Field           | Notes                                  |
| --------------- | -------------------------------------- |
| `name`          | Full name                              |
| `email`         | Lowercased, used for login lookup      |
| `password_hash` | Werkzeug PBKDF2 hash — never the plain password |
| `role`          | `donor` or `community`                 |
| `organization`  | Optional                               |
| `phone`         | Optional                               |
| `created_at`    | ISO-8601 UTC timestamp                 |

Because all reads and writes go through the Admin SDK on the server, lock the
client down in Firestore rules:

```
rules_version = '2';
service cloud.firestore {
  match /databases/{database}/documents {
    match /{document=**} {
      allow read, write: if false;
    }
  }
}
```

## Files

- `app.py` — routes, session handling, server-side validation
- `models.py` — Firestore user queries and password hashing
- `firebase_setup.py` — Firebase Admin initialization
- `templates/` — Jinja templates (`base`, `index`, `login`, `register`, `dashboard`)
- `static/css/style.css`, `static/js/main.js` — styling and client-side validation
