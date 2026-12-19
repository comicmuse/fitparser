# RunCoach Mobile API Reference

Base URL: `http://localhost:5000/api/v1` (or your deployment URL)

## Authentication

### Server info
Public; tells the sign-in screen what this server supports.
```bash
GET /api/v1/auth/server-info

# Response 200
{
  "setup_required": false,          # true until the first admin is created at /setup
  "password_reset_available": true  # false when the server has no email (SMTP) set up
}
```

While the server isn't set up, every other API call answers
`503 {"error": "...", "code": "setup_required"}`.

### Login
`username` may be the account's username or email address.
```bash
POST /api/v1/auth/login
Content-Type: application/json

{
  "username": "athlete",
  "password": "your-password"
}

# Response 200
{
  "access_token": "eyJ...",
  "refresh_token": "eyJ...",
  "user_id": 1,
  "username": "athlete",
  "email": "athlete@example.com",   # null for accounts that haven't added one yet
  "email_verified": true,
  "must_change_password": false     # true after an admin set a temporary password
}

# Error 401: {"error": "Invalid credentials"}
# Error 403: {"error": "...", "code": "account_deactivated" | "email_not_verified" | "pending_approval"}
# Error 429: {"code": "rate_limited"}   (too many failed sign-ins from this client or for this account)
```

`username` may be an email address: it finds the account that verified that
address (or the only account that added it without verifying). Usernames
can't contain `@`.

Tokens carry the account's token version: changing or resetting the password
makes every earlier access and refresh token invalid (401).

While `must_change_password` is true (an admin set a temporary password),
every endpoint that needs a token answers
`403 {"error": "...", "code": "password_change_required"}`, except
change-password, `GET /account` and logout.

### Refresh Token
```bash
POST /api/v1/auth/refresh
Content-Type: application/json

{
  "refresh_token": "eyJ..."
}

# Response 200
{
  "access_token": "eyJ..."
}
```

### Logout
```bash
POST /api/v1/auth/logout
Authorization: Bearer <access_token>

# Response 200
{
  "message": "Logged out successfully"
}
```

### Change password
Signs out every other session. Store the returned tokens in place of the old ones.
```bash
POST /api/v1/auth/change-password
Authorization: Bearer <access_token>

{"current_password": "...", "new_password": "..."}   # new password: at least 8 characters

# Response 200
{"access_token": "eyJ...", "refresh_token": "eyJ..."}

# Error 400: {"error": "...", "code": "wrong_password" | "invalid_password"}
```

### Forgot password
Emails a 6-digit reset code (valid 15 minutes) if the account has a verified
email address. The response is the same whether or not the account exists.
Each code allows 5 wrong guesses, and an account accepts 20 wrong codes a day
(after that, `too_many_attempts_today` until the next day).
```bash
POST /api/v1/auth/forgot-password
{"identifier": "username or email"}

# Response 200
{"message": "If that account exists and has a verified email address, we've sent it a reset code."}

# Error 400: {"code": "reset_unavailable"}   (no email on this server)
# Error 429: {"code": "rate_limited"}
```

### Reset password
```bash
POST /api/v1/auth/reset-password
{"identifier": "username or email", "code": "123456", "new_password": "..."}

# Response 200
{"message": "Password changed. Sign in with your new password."}

# Error 400: {"error": "...", "code": "invalid_code" | "expired_code" | "too_many_attempts" | "too_many_attempts_today" | "invalid_password"}
# Error 429: {"code": "rate_limited"}
```

## Account

### Get account
```bash
GET /api/v1/account
Authorization: Bearer <access_token>

# Response 200
{"user_id": 1, "username": "athlete", "email": "athlete@example.com",
 "email_verified": true, "must_change_password": false}
```

### Add or change email
An account with no email has the new address saved straight away (unverified).
A changed address only replaces the old one once verified.
```bash
PUT /api/v1/account/email
Authorization: Bearer <access_token>
{"email": "new@example.com"}

# Response 200
{"verification_sent": true}   # false when the server has no email set up

# Error 400: {"code": "invalid_email"}   (invalid, or verified by another account)
# Error 429: {"code": "rate_limited"}
```

### Verify email
```bash
POST /api/v1/account/email/verify
Authorization: Bearer <access_token>
{"code": "123456"}

# Response 200: the account, as GET /account
# Error 400: {"code": "invalid_code" | "expired_code" | "too_many_attempts" | "too_many_attempts_today" | "invalid_email"}
```

## Runs

All run endpoints require `Authorization: Bearer <access_token>` header.

### List Runs
```bash
GET /api/v1/runs?page=1&per_page=20
Authorization: Bearer <access_token>

# Response 200
{
  "runs": [
    {
      "id": 436,
      "name": "Day 62 - EZ Aerobic / Recovery Run",
      "date": "2026-03-07",
      "distance_km": 4.66,
      "distance_m": 4657.0,
      "duration_s": 1801,
      "duration_formatted": "30:01",
      "avg_power_w": 164.0,
      "avg_hr": 131,
      "stryd_rss": 42.5,
      "workout_name": "Day 62 - EZ Aerobic / Recovery Run",
      "stage": "parsed",
      "is_manual_upload": false,
      "commentary": null,
      "analyzed_at": null,
      "model_used": null,
      "error_message": null
    }
  ],
  "pagination": {
    "page": 1,
    "per_page": 20,
    "total": 439,
    "total_pages": 22
  }
}
```

### Get Run Detail
```bash
GET /api/v1/runs/:id
Authorization: Bearer <access_token>

# Response 200
{
  "id": 436,
  "name": "Day 62 - EZ Aerobic / Recovery Run",
  "date": "2026-03-07",
  "distance_km": 4.66,
  "duration_formatted": "30:01",
  "avg_power_w": 164.0,
  "avg_hr": 131,
  "stage": "parsed",
  "yaml_data": {
    "workout_name": "Day 62 - EZ Aerobic / Recovery Run",
    "date": "2026-03-07",
    "distance_km": 4.66,
    "duration_min": 30.0,
    "avg_power": 164,
    "avg_hr": 131,
    "critical_power": 202,
    "blocks": {
      "warmup": {
        "duration_min": 5.2,
        "distance_km": 0.85,
        "avg_power": 155,
        "avg_hr": 125,
        "hr_zones": {
          "Z1_pct": 10,
          "Z2_pct": 85,
          "Z3_pct": 5
        }
      },
      "active_1": {
        "duration_min": 20.5,
        "distance_km": 3.2,
        "avg_power": 168,
        "avg_hr": 133,
        "target_power": {
          "min_w": 150,
          "max_w": 170
        },
        "pct_time_in_range": 87.3
      }
    },
    "session_hr_zones": {
      "Z1_pct": 5,
      "Z2_pct": 75,
      "Z3_pct": 15,
      "Z4_pct": 5
    }
  }
}
```

### Upload FIT File
```bash
POST /api/v1/runs/upload
Authorization: Bearer <access_token>
Content-Type: multipart/form-data

file=@/path/to/activity.fit

# Response 201
{
  "run_id": 440,
  "message": "File uploaded successfully. Parsing and analysis will begin shortly."
}
```

### Trigger Analysis
```bash
POST /api/v1/runs/:id/analyze
Authorization: Bearer <access_token>

# Response 202
{
  "message": "Analysis started"
}

# Error 400 (wrong stage)
{
  "error": "Run must be in 'parsed' stage (currently 'synced')"
}
```

## Sync

### Trigger Sync
```bash
POST /api/v1/sync
Authorization: Bearer <access_token>

# Response 202
{
  "message": "Sync started"
}

# Error 409 (already running)
{
  "error": "Sync already in progress"
}
```

### Get Sync Status
```bash
GET /api/v1/sync/status
Authorization: Bearer <access_token>

# Response 200
{
  "last_sync": {
    "id": 42,
    "started_at": "2026-03-07T17:09:44.172142+00:00",
    "finished_at": "2026-03-07T17:10:15.523842+00:00",
    "status": "success",
    "activities_found": 437,
    "activities_new": 4,
    "error_message": null
  },
  "stats": {
    "total_runs": 439,
    "pending_parse": 0,
    "pending_analyze": 397,
    "errors": 0
  }
}
```

## Push Notifications

### Register UnifiedPush Subscription
```bash
POST /api/v1/push/register
Authorization: Bearer <access_token>
Content-Type: application/json

{
  "endpoint": "https://ntfy.sh/up-abc123def456",
  "topic": "up-abc123def456"
}

# Response 201
{
  "message": "Push subscription registered"
}
```

### Unregister Subscription
```bash
POST /api/v1/push/unregister
Authorization: Bearer <access_token>
Content-Type: application/json

{
  "endpoint": "https://ntfy.sh/up-abc123def456"
}

# Response 200
{
  "message": "Push subscription removed"
}
```

### Test Notification
```bash
POST /api/v1/push/test
Authorization: Bearer <access_token>

# Response 200
{
  "message": "Test notification sent"
}

# Error 404 (no subscriptions)
{
  "error": "No push subscriptions found"
}
```

## Error Responses

### 401 Unauthorized
```json
{
  "error": "Missing or invalid authorization header"
}
```

```json
{
  "error": "Invalid or expired token"
}
```

### 400 Bad Request
```json
{
  "error": "Missing username or password"
}
```

### 404 Not Found
```json
{
  "error": "Run not found"
}
```

### 409 Conflict
```json
{
  "error": "Sync already in progress"
}
```

## UnifiedPush Notification Format

When analysis completes, the following notification is sent:

```json
{
  "title": "Analysis Ready",
  "message": "Your run \"Morning Tempo\" has been analyzed",
  "data": {
    "type": "analysis_complete",
    "run_id": 436,
    "run_name": "Morning Tempo"
  }
}
```

**Deep Link**: `runcoach://run/436`

## Authentication Flow

1. **Login**: POST to `/auth/login`, receive access_token and refresh_token
2. **Store tokens**: Save to secure storage (AsyncStorage, Keychain, etc.)
3. **API requests**: Include `Authorization: Bearer <access_token>` header
4. **Token expiry**: Access token expires after 1 hour
5. **Auto-refresh**: On 401 response, use refresh_token to get new access_token
6. **Logout**: Delete stored tokens locally

## Rate Limiting

Currently no rate limiting implemented. Consider adding in production:
- 100 requests per minute per user
- 10 login attempts per hour
- 5 sync triggers per hour

## CORS

API endpoints accept requests from any origin in development.
Configure CORS properly for production deployment.

## Testing

Run the test suite:
```bash
python test_api.py
```

Test individual endpoints with curl:
```bash
# Store token in variable
TOKEN=$(curl -X POST http://localhost:5000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username":"athlete","password":"your-password"}' \
  | jq -r '.access_token')

# Use token for requests
curl http://localhost:5000/api/v1/runs \
  -H "Authorization: Bearer $TOKEN" \
  | jq '.runs[0]'
```

## Next: React Native Client

See Phase 2 documentation for React Native implementation:
- Axios client with interceptors
- Token refresh logic
- AsyncStorage persistence
- Zustand state management
