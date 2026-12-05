# MiniBot

## Run locally (Windows CMD)

1. Create a virtual environment:
   `python -m venv .venv`
2. Activate it:
   `.venv\\Scripts\\activate`
3. Install dependencies:
   `python -m pip install -r requirements.txt`
4. Copy `.env.example` to `.env` and fill only the values you have configured.
5. Start:
   `python app.py`
6. Open `http://127.0.0.1:5000`.

## Google sign-in setup

Google sign-in remains disabled until `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` are set.
Create an OAuth 2.0 Web application client in Google Cloud Console. Add this exact authorized redirect URI for local testing:

`http://127.0.0.1:5000/auth/google/callback`

For Render, add your deployed callback URI:

`https://YOUR-RENDER-SERVICE.onrender.com/auth/google/callback`

Set both OAuth values in the local `.env` for local testing and in Render Environment Variables for deployment. Do not commit `.env` or OAuth secrets to GitHub.

## Privacy notes

- Passwords created with email/password sign-in are stored as password hashes, not plaintext.
- Google sign-in relies on Google's OAuth flow and verified email claim.
- Each signed-in account's conversations, notes, tasks and memories are scoped to that account in application queries.
- SQLite chat and memory content is not end-to-end encrypted by this application. Anyone with direct access to the server/database or its backups may be able to read it.
- When Gemini is selected, chat content and selected saved-memory facts are sent to Google's Gemini API to generate replies. Do not enter passwords, payment credentials, or highly sensitive personal information into chat.
- The current chat context passed to the AI is limited to recent messages in that conversation; saved memories are user-controlled. Older conversations remain available in History but are not automatically searched across all chats.
- Browser password autofill is controlled by the user's browser/password manager. MiniBot does not store or reveal the user's plaintext password for autofill.
