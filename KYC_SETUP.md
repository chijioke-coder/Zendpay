# KYC document-upload setup

This build adds front/back document uploads, private Supabase Storage, owner-only document viewing, a separate verification-lobby visibility switch, and audit records for document views.

## Before testing

1. Run the separately supplied `Zendpay_KYC_migration.sql` in the Supabase SQL Editor.
2. In Vercel Environment Variables, set:
   - `SUPABASE_URL` — your Supabase project URL (already used by the app's auth/email integration).
   - `SUPABASE_SERVICE_ROLE_KEY` — the server-side service-role key. Mark it Sensitive. Never put it in frontend code, HTML, JavaScript, or a public repository.
3. Redeploy the application after setting the environment variable.
4. Keep the simulation notice in place. Use test/sample documents only until the service is legally and operationally ready to collect real customer IDs.

## What this build does

- Accepts JPEG, PNG, WebP and PDF, up to 5 MB per file.
- Requires front and back for National ID and Driver's Licence; Passport requires front only.
- Checks declared MIME type against basic file signatures before upload.
- Stores files in the private `kyc-documents` bucket; database rows store object paths only.
- Generates 60-second signed URLs only after an owner/admin session check.
- Logs owner document-view events in `kyc_access_logs`.
- Hides the customer verification lobby after approval and lets an owner manually hide/show it per customer.
- Keeps lobby visibility separate from the customer's KYC status.

## Important security limits before production

This is a secure-by-default application integration, not a guarantee that identity data can never leak. Before real customer documents are accepted, add independent security testing, malware scanning, image re-encoding/metadata stripping, monitored access alerts, backup/retention controls, and a documented incident-response process. Confirm the lawful basis, notices, retention period, processor contracts and applicable Nigerian data-protection obligations. A human clicking Approve is a manual review decision, not an automated identity-provider verification.

The app's server-side database connection must remain trusted. Do not expose the service-role key to the browser or grant public/authenticated users Storage object policies for this bucket.
