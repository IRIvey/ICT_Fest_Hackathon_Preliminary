# Bug Report — CoWork API (ICT Fest Preliminary)

All line numbers refer to the **original buggy code** (initial commit `5bb6f56`).
Fixes are in the current code at the same locations.

---

## Auth bugs

### 1. Access tokens lived 900 minutes instead of 900 seconds
- **File:** `app/auth.py:50` (`create_access_token`)
- **Bug:** `lifetime = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES * 60)` — the `* 60` was applied to a value already in **minutes**, producing `exp − iat = 54000 s` (15 hours) instead of exactly 900 s.
- **Fix:** `timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)` → `exp − iat = 900`.

### 2. Logout never actually invalidated the token
- **File:** `app/auth.py:97` (`get_token_payload`)
- **Bug:** `revoke_access_token` stored the token's **`jti`** in the blacklist, but the check compared **`payload.get("sub")`** (the user id) against the set. Since a `sub` never equals a `jti`, the blacklist never matched — a logged-out token kept working (spec: subsequent use → 401).
- **Fix:** check `payload.get("jti") in _revoked_tokens`.

### 3. Refresh tokens were not single-use
- **Files:** `app/auth.py`, `app/routers/auth.py:91` (`refresh`)
- **Bug:** `/auth/refresh` decoded the token and issued a new pair, but never recorded that the presented refresh token was consumed. The same refresh token could be replayed forever (spec: reuse → 401).
- **Fix:** added `consume_refresh_token`: a `set` of used `jti`s guarded by a `threading.Lock` so the check-and-mark is atomic; reuse (including concurrent reuse of the same token) → 401.

### 4. Registering a taken username returned the existing account instead of 409
- **File:** `app/routers/auth.py:38-43` (`register`)
- **Bug:** when the username already existed in the org, the endpoint returned `201` with the **existing user's** data (their id and role) instead of failing. Spec: duplicate username within the org → `409 USERNAME_TAKEN`.
- **Fix:** raise `AppError(409, "USERNAME_TAKEN", ...)`.

### 5. Concurrent registration raced and 500'd
- **File:** `app/routers/auth.py:26-33` (`register`)
- **Bug:** two simultaneous registrations for a new org (or for the same username) both passed the pre-checks; the loser blew up with an unhandled `IntegrityError` → HTTP 500, violating both liveness and the registration rule.
- **Fix:** wrap both commits in `try/except IntegrityError`; on an org race, the loser re-fetches the org and joins as **member**; on a username race → `409 USERNAME_TAKEN`.

---

## Datetime bug

### 6. UTC offsets were dropped instead of converted
- **File:** `app/timeutils.py:13` (`parse_input_datetime`)
- **Bug:** `dt.replace(tzinfo=None)` threw away the offset without converting: `2026-07-10T10:00:00+06:00` was stored as `10:00 UTC` instead of `04:00 UTC`. This corrupted stored times, price windows, refund notice calculations, and made conflict detection miss real overlaps expressed in different offsets.
- **Fix:** `dt.astimezone(timezone.utc).replace(tzinfo=None)`.

---

## Booking-creation bugs

### 7. Five-minute grace window for past start times
- **File:** `app/routers/bookings.py:86`
- **Bug:** `if start <= now - timedelta(seconds=300)` accepted bookings starting up to 5 minutes in the past. Spec: `start_time` must be **strictly in the future — no grace window of any size**.
- **Fix:** `if start <= now`.

### 8. Missing `end_time > start_time` and minimum-duration validation
- **File:** `app/routers/bookings.py:88-93`
- **Bug:** there was no `end <= start` check and only `duration > MAX` was rejected. `end == start` (0 hours, whole number) passed all checks and created a free 0-hour booking; the 1-hour minimum was never enforced.
- **Fix:** added `end <= start → 400 INVALID_BOOKING_WINDOW` and `duration < MIN_DURATION_HOURS` to the range check.

### 9. Back-to-back bookings rejected as conflicts
- **File:** `app/routers/bookings.py:50` (`_has_conflict`)
- **Bug:** overlap used inclusive comparisons `b.start_time <= end and start <= b.end_time`, so a booking starting exactly when another ends was a 409. Spec: overlap iff `existing.start < new.end AND new.start < existing.end` (strict) — back-to-back is allowed.
- **Fix:** strict `<` on both sides.

### 10. Unparseable datetimes crashed with 500
- **File:** `app/routers/bookings.py:82-83`
- **Bug:** `parse_input_datetime` raises `ValueError` on garbage input; it was uncaught, so `POST /bookings` returned HTTP 500 instead of an application error.
- **Fix:** `try/except ValueError` → `400 INVALID_BOOKING_WINDOW`.

### 11. Double-booking and quota races (concurrency)
- **File:** `app/routers/bookings.py:63-121` (`create_booking`, `_has_conflict`, `_check_quota`)
- **Bug:** the conflict check, quota check and insert were check-then-act with **no synchronization** — and deliberate `time.sleep` calls (`_pricing_warmup`, `_quota_audit`) widened the race window. Concurrent identical requests all saw "no conflict"/"under quota" and all committed → double bookings and >3 bookings in the 24h window.
- **Fix:** a module-level `threading.Lock` (`_booking_write_lock`) serializes conflict check + quota check + insert + commit; the sleeps were removed. Exactly one of N concurrent identical requests succeeds.

---

## Listing / detail bugs

### 12. Pagination broken three ways
- **File:** `app/routers/bookings.py:137-139` (`list_bookings`)
- **Bug:**
  - ordered by `start_time.desc()` — spec requires **ascending** `start_time` (ties by ascending id);
  - `offset(page * limit)` — page 1 skipped the first `limit` items (off-by-one page);
  - `.limit(10)` was hardcoded, ignoring the `limit` query param.
  Sequential pages skipped items, violating "never skip or repeat".
- **Fix:** `order_by(start_time.asc(), id.asc()).offset((page - 1) * limit).limit(limit)`.

### 13. Booking detail returned `created_at` as `start_time`
- **File:** `app/routers/bookings.py:166` (`get_booking`)
- **Bug:** after serializing, the handler overwrote `response["start_time"] = iso_utc(booking.created_at)`, so the detail endpoint reported the creation timestamp as the booking's start.
- **Fix:** removed the overwrite.

### 14. Members could read other members' bookings
- **File:** `app/routers/bookings.py:150-163` (`get_booking`)
- **Bug:** the detail endpoint only scoped by org — any member could read any booking in their org. Spec: members read **only their own** bookings; another member's id → `404 BOOKING_NOT_FOUND`.
- **Fix:** shared `_get_visible_booking` helper: non-admins get 404 for bookings they don't own (used by both detail and cancel).

---

## Cancellation / refund bugs

### 15. Wrong refund tiers
- **File:** `app/routers/bookings.py:197-204` (`cancel_booking`)
- **Bug:** two errors:
  - `notice_hours = int(notice.total_seconds() // 3600)` then `notice_hours > 48` — exactly 48h notice (and anything up to 49h due to truncation) fell into the 50% tier instead of 100% (spec: **≥ 48h → 100%**);
  - the `< 24h` branch returned **50%** instead of **0%**.
- **Fix:** compare `timedelta`s directly: `>= 48h → 100`, `>= 24h → 50`, else `0`.

### 16. Refund rounding wrong, and response ≠ RefundLog
- **Files:** `app/routers/bookings.py:206-208`, `app/services/refunds.py:14-17` (`log_refund`)
- **Bug:**
  - the response used Python `round()` (banker's rounding: 50% of 1001 → `round(500.5)` = **500**, spec requires half-cents rounding **up** → 501);
  - `log_refund` was passed the **percent**, not the amount, and recomputed the amount via floats with `int()` **truncation** — so the amount stored in the RefundLog could differ from the amount returned by the cancel response (spec: they must be equal).
- **Fix:** integer half-up rounding `(price_cents * percent + 50) // 100` computed once, and `log_refund` now receives and stores that exact amount.

### 17. Concurrent cancels produced multiple refunds
- **File:** `app/routers/bookings.py:186-212` (`cancel_booking`)
- **Bug:** check-then-act on `booking.status` with a `time.sleep(0.12)` (`_settlement_pause`) before the write: N concurrent cancels all read `confirmed`, all returned 200, and each wrote a RefundLog (spec: exactly one refund; losers → `409 ALREADY_CANCELLED`).
- **Fix:** atomic claim via `UPDATE bookings SET status='cancelled' WHERE id=? AND status='confirmed'`; only the request whose UPDATE affected a row proceeds, the rest get 409. Exactly one RefundLog per cancelled booking.

---

## Stats / caching / reporting bugs

### 18. Room stats kept in a racy in-memory counter
- **Files:** `app/services/stats.py` (whole module, deleted), `app/routers/rooms.py:110-114`
- **Bug:** stats were incremented in a plain dict with a read–sleep–write pattern: concurrent bookings lost updates, and a restart wiped everything, so `/rooms/{id}/stats` disagreed with the actual bookings table (spec: always equals values derivable from the bookings).
- **Fix:** stats are computed directly from the bookings table (`COUNT` + `SUM(price_cents)` where status = confirmed); the stats module was removed.

### 19. Stale caches: report not invalidated on create, availability not invalidated on cancel
- **File:** `app/routers/bookings.py` (create ~line 121, cancel ~line 214)
- **Bug:** `create_booking` never called `cache.invalidate_report(...)`, so `/admin/usage-report` served stale cached counts after new bookings; `cancel_booking` never called `cache.invalidate_availability(...)`, so a cancelled booking kept showing as busy. Spec: both endpoints reflect current state **immediately**.
- **Fix:** create invalidates both the availability entry and the org's report cache; cancel invalidates the org's report cache **and** the room/date availability entry.

---

## Reference code / rate limit / liveness bugs

### 20. Duplicate reference codes
- **File:** `app/services/reference.py` (whole module)
- **Bug:** codes came from an unsynchronized in-memory counter with a `sleep` between read and increment — concurrent requests read the same value and issued the **same code**; the counter also reset to 1000 on every restart, colliding with codes already stored in the database.
- **Fix:** codes are derived from `uuid4` (`CW-<32 hex>`) — unique under concurrency and across restarts.

### 21. Rate limiter not enforced under concurrency
- **File:** `app/services/ratelimit.py:16-23` (`record_and_check`)
- **Bug:** the trim–append–check sequence on the per-user bucket was unsynchronized (with a `sleep` in the middle): concurrent requests each read the same bucket and under-counted, letting far more than 20 requests/60s through.
- **Fix:** the whole sequence runs under a `threading.Lock`; the sleep was removed.

### 22. Lock-order deadlock in notifications (liveness)
- **File:** `app/services/notifications.py:24-35`
- **Bug:** `notify_created` acquired `_email_lock` → `_audit_lock` **nested**, while `notify_cancelled` acquired `_audit_lock` → `_email_lock` — the classic ABBA deadlock. A concurrent create + cancel could each grab one lock and wait forever on the other, hanging the whole service (each handler also slept while holding locks, widening the window).
- **Fix:** the locks are never held together — each is acquired and released sequentially; the sleeps were removed.

---

## Multi-tenancy bugs

### 23. Export leaked other organizations' bookings
- **Files:** `app/services/export.py:22-30` (`fetch_bookings_raw`), `app/routers/admin.py:65-73` (`export`)
- **Bug:** with `include_all=true&room_id=<id>`, the export used `fetch_bookings_raw`, which filtered **only by room id with no org filter** — an admin could pass another org's room id and download its bookings CSV. Spec: every code path stays inside the caller's org; cross-org ids behave as non-existent.
- **Fix:** all export paths go through the org-scoped query (`join(Room).filter(Room.org_id == org_id)`); additionally the router now 404s (`ROOM_NOT_FOUND`) when `room_id` doesn't belong to the caller's org.

### 24. Availability cache keyed by the raw date string
- **File:** `app/routers/rooms.py:69` (`availability`)
- **Bug:** the availability cache was keyed by the raw `date` query string, but invalidation on booking create/cancel uses the canonical `date.isoformat()` form. A non-padded but valid date such as `2026-7-15` (accepted by `strptime`) created a cache entry that no invalidation could ever hit, so that query served stale availability forever — violating "reflects the current state immediately".
- **Fix:** parse the date first and key the cache by the canonical `day.isoformat()`, so cache reads/writes and invalidation always use the same key regardless of how the input date was formatted.

---

## Cache invalidation bug

### 25. Usage report cache not invalidated on room creation
- **File:** `app/routers/rooms.py:42-57` (`create_room`)
- **Bug:** `create_room` committed the new room but never called `cache.invalidate_report(admin.org_id)`. `GET /admin/usage-report` caches its result per `(org_id, from, to)` (`app/cache.py:8-22`); if a report for a date range was already cached before a new room was created, that cached response kept omitting the new room (even at its correct 0-booking count) until an unrelated booking create/cancel happened to invalidate the org's report cache. Spec: the usage report must reflect the current state **immediately** (rule 12).
- **Fix:** `create_room` now calls `cache.invalidate_report(admin.org_id)` after commit, same as booking create/cancel already do.

---

## Verification

All fixes were verified black-box against a running server: 57 assertions covering
every business rule (including the concurrency rules — concurrent double-booking,
concurrent cancel, concurrent refresh reuse, rate-limit burst) pass.
