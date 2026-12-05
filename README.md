# MiniBot — free pilot deployment

This package is based on the uploaded `app(3).py`. It keeps SQLite for local development and uses Supabase PostgreSQL when `DATABASE_URL` is configured.

## Included

- Flask application with account-scoped conversations, notes, tasks and explicit saved memories.
- PostgreSQL support using Psycopg 3; SQLite remains the local fallback.
- Password hashing, CSRF checks, secure cookie settings in production, request-size limit and basic IP-based authentication rate limits.
- Google OAuth support when configured.
- Password reset by Resend HTTP API or SMTP. Render's free web service blocks common SMTP ports; for hosted password resets, configure Resend and a verified sender domain.
- Conversation CSV export, account deletion, privacy notice and starter terms.
- Render Blueprint configuration and environment-variable template.

## 1. Local setup (Windows PowerShell)

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
New-Item -ItemType File .env
python -m py_compile app.py
python app.py
```

Add `APP_ENV=development`, a long random `SECRET_KEY`, and your `GEMINI_API_KEY` to `.env` if you want to test Gemini. Leave `DATABASE_URL` blank to use local SQLite. The `.gitignore` excludes all `.env*` files.

## 2. Supabase database

A dedicated Supabase project named **MiniBot** has been created. In its dashboard, click **Connect** and copy the **Session pooler** connection string. Use the full connection string as Render's `DATABASE_URL` value. Keep the database password private; do not paste it into chat, commit it, or place it in source code.

The application creates its PostgreSQL tables automatically on startup. It uses SSL and expects the Supabase pooler connection string. The app does not use the Supabase service-role key or expose database credentials to browsers.

## 3. Render deployment

1. Push the contents of this folder to the MiniBot GitHub repository. Do not upload `.env`.
2. In Render, create a **Blueprint** from that repository (or configure a Web Service manually).
3. Confirm build command: `pip install -r requirements.txt`.
4. Confirm start command: `gunicorn app:app --workers 1 --threads 4 --timeout 60 --access-logfile - --error-logfile -`.
5. Add environment variables: `APP_ENV=production`, a long random `SECRET_KEY`, `DATABASE_URL`, and `GEMINI_API_KEY`. Add `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` if using Google login. Add `RESEND_API_KEY` and `RESEND_FROM_EMAIL` for hosted password reset email.
6. If Google login is enabled, add the deployed HTTPS origin and `https://YOUR-RENDER-HOST/auth/google/callback` to the Google OAuth client. Keep the client secret in Render only.
7. Deploy and test registration, login, Google login (if enabled), chat persistence after restart, notes, tasks, memories, export and account deletion.

## 4. Password reset email

For Render free, do not rely on Gmail SMTP: Render blocks outbound SMTP ports commonly used by mail servers. Configure `RESEND_API_KEY` and `RESEND_FROM_EMAIL` with a sender/domain verified in Resend. Until email delivery is configured and tested, password reset is not operational for public users. Do not claim it works just because the form loads.

## 5. Important free-tier limitations

- Render free web services sleep when idle and may have a cold start.
- Supabase Free projects can pause after a period of inactivity and do not provide the same backup/recovery guarantees as a paid production database plan. Keep independent backups before inviting users to rely on their data.
- AI provider quotas, pricing and data-handling terms apply. Gemini requests may consume quota or incur costs depending on the provider account and model tier.
- This is a limited public pilot, not a high-availability production service. Add email verification, stronger abuse controls/CAPTCHA, monitoring, backup procedures and a reviewed privacy/terms policy before broad public launch.

## 6. Security notes

- Never commit `.env`, database connection strings, API keys, OAuth client secrets or email-provider tokens.
- If any secret has ever been pushed to a public repository, rotate it immediately.
- The privacy notice and terms are starter text and must be completed with the operator's real contact details and final provider list before public release.
- Test with disposable accounts first. Do not import real users' personal data until the full deployment and restore process has been tested.
