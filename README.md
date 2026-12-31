# Relay | Instagram automation

A mobile-first Flask workspace for Instagram professional accounts. Build keyword rules, test them privately, import recent comments, schedule JPEG posts and export delivery history.

**Upgrade notice.** Rotate the Instagram app secret, webhook verification token and session secret before enabling this version. Previous revisions exposed defaults. Revoke any affected access tokens. Stop old workers and retire old deployments. Use a fresh database and reconnect each account. Old tables may contain simulated deliveries and are deliberately excluded. Review and recreate legitimate rules and pending posts manually. Securely retire the old data after review.

## Setup

1. Create a Meta app with **Instagram API with Instagram Login**. Use the Instagram app credentials. Add a Business or Creator tester and accept the invitation. Configure the exact public HTTPS redirect URI `BASE_URL/callback`. Set the privacy and deletion links to `BASE_URL/privacy` and `BASE_URL/data-deletion`.
2. Set these variables in the host's secret manager or a local ignored `.env`. Generate separate random values with `python -c "import secrets; print(secrets.token_urlsafe(48))"`. Keep the same SECRET_KEY across restarts and workers. Changing it requires reconnecting accounts and invalidates queued event encryption.

| Variable | Value |
| --- | --- |
| IG_APP_ID, IG_APP_SECRET | Instagram app ID and rotated secret |
| BASE_URL | Public HTTPS origin without a path |
| VERIFY_TOKEN | Random webhook verification value |
| SECRET_KEY | Independent random string of at least 32 characters |
| DATABASE_URL | PostgreSQL connection URL for production. Local default is SQLite studio.db |
| CRON_SECRET | Independent bearer secret for external scheduling. Required on Vercel |
| GRAPH_API_BASE | Optional version override. Default https://graph.instagram.com/v25.0 |

3. Install Python 3.12 and run these commands. Without configuration the homepage offers a local example only.

```sh
python -m pip install -r requirements.txt
python -m unittest -v
gunicorn app:app --workers 1 --threads 4
```

4. Use a persistent host with the supplied Procfile for automatic processing every 10 seconds. For Vercel, configure PostgreSQL and an external scheduler calling `GET /jobs` every minute with header `Authorization: Bearer <CRON_SECRET>`. Serverless deployments do not run the background thread. Allow enough execution time for the workload and monitor scheduler responses. To use an external scheduler on a persistent host set RUN_WORKER=0.
5. Configure Instagram webhooks at `BASE_URL/webhook` with VERIFY_TOKEN and subscribe to comments and messages. Enable instagram_business_basic, instagram_business_manage_comments, instagram_business_manage_messages and instagram_business_content_publish. Complete Meta review and required verification before granting access beyond testers.
6. Connect Instagram and select **Sync posts**. Imports check up to 20 recent posts and 25 comments per post without sending anything. Create a rule, preview it, then use a second authorized account to comment on a test post. Verify both Instagram and Activity. Test an incoming DM separately and schedule a public JPEG that Meta can fetch. Confirm publication on Instagram before retrying any unconfirmed request.

## Behavior and limits

- A specific post takes priority over all-post rules, then the oldest matching active rule wins. Phrases match ignoring case at word boundaries. Each response line is a separate variant. All-post rules with private text also apply to inbound DMs.
- Signed webhooks are queued and evaluated against rules at processing time. Duplicate event IDs are retained for 14 days. One private attempt per sender per 24 hours, including failed attempts. Interrupted sends are flagged for manual review to avoid duplicate delivery.
- Times are stored in UTC. The planner displays device time. Analytics count API acknowledgements, not read receipts. Sync is a recent snapshot, not a full historical archive.
- Tests use temporary SQLite and mocked Instagram responses. Production permissions, hosting, PostgreSQL and real delivery require separate verification.
- Icons from Lucide. See [license](static/LICENSE.txt).

Vercel processes incoming webhooks immediately and runs a daily fallback for maintenance. Configure the minute scheduler above for timely scheduled posts. Check /health for database connectivity and configuration status. The exposed legacy Meta secret is blocked.
