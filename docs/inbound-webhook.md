# Inbound limit webhook

Lets another tool tell Ready Signal that an account hit its limit and when it resets. Ready Signal then runs that account's cooldown until the reset time and sends the usual Slack notification when it ends.

```bash
curl -X POST http://127.0.0.1:8080/hooks/limit \
  -H 'Content-Type: application/json' \
  -d '{"app": "Claude (nk.ujwal)", "reset": "3:20 PM", "event": "session_over", "window": "Claude"}'
```

| Field | Meaning |
|---|---|
| `app` | Required. Searched in the names of non-archived accounts, ignoring case and extra spaces. An exact name wins; otherwise the account name must *contain* the text. No match → `404`, several matches → `409` (nothing changes). |
| `reset` | Required. A clock time: `3:20 PM`, `3:20pm`, `3 PM`, `15:20`. It means the **next** time that clock reads this in the effective time zone (Settings or `READY_SIGNAL_TIMEZONE`): today if still ahead, otherwise tomorrow. |
| `event` | Optional, default `session_over`; any other value → `422`. |
| `window` | Optional, informational only (echoed back, not stored). |

## What happens
* Account **available** → a cooldown starts now and ends at the reset time (counts as one reset, like Start). The configured default duration is not changed.
* Account **cooling** → the running expiry is moved to the reset time (new expiry id, **no** extra reset counted; same as editing *Cooldown completes at*). Posting the same time again changes nothing (`"action": "unchanged"`).
* When the time arrives the account becomes available and, if Slack is enabled, the normal notification is sent.

Response: `{"account": "Claude (nk.ujwal)", "action": "started|moved|unchanged", "status": "cooling", "reset_at": "2026-10-15T09:50:00Z", "window": "Claude"}`.

## Access
No login, like the widget: intended for a private network. To require a shared secret set `READY_SIGNAL_HOOK_TOKEN` (≥ 16 characters; put it in the untracked `.env`, then `docker compose up -d`) and send it as `X-Webhook-Token: <token>` or `Authorization: Bearer <token>`; a missing/wrong token gets `401`. The endpoint needs no CSRF cookie.
