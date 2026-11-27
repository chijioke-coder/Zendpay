# instantPay (simulation)

A banking **simulation**: virtual funds only, no real money. Flask + Supabase Postgres, deployed on Vercel.

## Deploy
1. Push this folder to GitHub, import it in Vercel (Flask is detected from `app.py`).
2. Supabase > SQL Editor: run, in order, everything in `supabase/migrations/` (the two earlier files only if you never ran them, then `20261124000000_instantpay_features.sql`).
3. Vercel > Settings > Environment Variables: `DATABASE_URL` (Transaction pooler string, port 6543), `SECRET_KEY`, `OWNER_EMAIL`, `OWNER_PASSWORD`, plus `SUPABASE_URL` and `SUPABASE_ANON_KEY` (anon/publishable key, never the service_role key) for forgotten-password emails. Redeploy.
4. Open `/healthz` on your site: `{"ok":true}` means the database connection works. A 503 means `DATABASE_URL` is wrong (copy the exact string from Supabase > Connect > Transaction pooler; check the project is not paused).
5. Sign in with OWNER_EMAIL / OWNER_PASSWORD to reach the management dashboard.

## Management dashboard
Customers (approve, fund, restrict, suspend, delete, message), Verification (identity reviews, answered by notification), Banks, Transactions, Activity, Settings (logo, favicon, password).

## Local run
`pip install -r requirements.txt && ./run.sh` (uses SQLite, no env vars needed; owner is `owner@instantpay.local` unless OWNER_EMAIL/OWNER_PASSWORD are set).

## Forgotten-password emails (sent by Supabase, no Supabase branding)
The site asks Supabase Auth to email a 6-digit code, then checks the code. In the Supabase dashboard:
1. Authentication > Emails > Templates: open **Confirm signup** and **Magic link**, paste `supabase/email-templates/code-email.html` into both, and set the subject to `Your instantPay verification code`.
2. Authentication > Emails > SMTP Settings: turn on **custom SMTP** (any provider, e.g. Resend or Brevo free tier) and set Sender name `instantPay` and your own sender address. This is the only way to change the From name; Supabase's built-in sender always says "Supabase Auth" and allows just a few emails per hour.
3. Authentication > Providers > Email: keep Email enabled. Customers' accounts stay in this app's own tables; Supabase only sends and checks the code.

### Secure KYC document viewing
Set `KYC_VIEW_PASSWORD_HASH` in Vercel Production to a Werkzeug password hash (not the plain password). Generate it locally with:

```bash
python -c 'from getpass import getpass; from werkzeug.security import generate_password_hash; print(generate_password_hash(getpass("Shared KYC viewing password: ")))' 
```

Copy the printed hash into Vercel as a Sensitive environment variable, then redeploy. The shared password is requested for every individual document view and is not stored in the browser session. Keep `SUPABASE_SERVICE_ROLE_KEY` server-side only. The `kyc-documents` bucket must remain private.
