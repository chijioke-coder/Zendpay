# instantPay (simulation)

A banking **simulation**: virtual funds only, no real money. Flask + Supabase Postgres, deployed on Vercel.

## Deploy
1. Push this folder to GitHub, import it in Vercel (Flask is detected from `app.py`).
2. Supabase > SQL Editor: run, in order, everything in `supabase/migrations/` (the two earlier files only if you never ran them, then `20261124000000_instantpay_features.sql`).
3. Vercel > Settings > Environment Variables: `DATABASE_URL` (Transaction pooler string, port 6543), `SECRET_KEY`, `OWNER_EMAIL`, `OWNER_PASSWORD`. Redeploy.
4. Open `/healthz` on your site: `{"ok":true}` means the database connection works. A 503 means `DATABASE_URL` is wrong (copy the exact string from Supabase > Connect > Transaction pooler; check the project is not paused).
5. Sign in with OWNER_EMAIL / OWNER_PASSWORD to reach the management dashboard.

## Management dashboard
Customers (approve, fund, restrict, suspend, delete, message), Verification (identity reviews, answered by notification), Banks, Transactions, Activity, Settings (logo, favicon, password).

## Local run
`pip install -r requirements.txt && ./run.sh` (uses SQLite, no env vars needed; owner is `owner@instantpay.local` unless OWNER_EMAIL/OWNER_PASSWORD are set).

## Forgotten password
No email is used. The customer enters their email, then confirms the phone number and 4-digit transaction PIN they registered with, then sets a new password (5 wrong tries = 15 minute lockout). The management account is not resettable this way; it changes its password in Management > Settings.
