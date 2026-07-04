# Project 5 — Mixtape Bug Hunt: Submission

Branch: `bugfix/mixtape` (5 commits, one per fix)
Final test state: **15 passed, 0 failed** (`pytest tests/`)

---

## AI Usage

I used Claude (Claude Code) as a pair-programmer, but I verified every claim empirically
rather than trusting explanations. Being specific about the split:

**Where AI helped (explanation / navigation):**
- Reading `models.py` and summarizing the data model (association tables, the extra
  `position`/`added_by` columns on `playlist_entries`, the `lazy="subquery"` tag relationship).
- Tracing route → service call chains so I opened the right files instead of guessing.
- Drafting the plain-English root-cause write-ups and the commit messages below.

**Where I had to verify things myself (empirically, not by trusting the AI):**
- **Bug #3 (search duplicates) was the big one.** The obvious hypothesis — "the join is
  missing `DISTINCT`, so the user sees duplicates" — is *wrong as stated*. I ran the exact
  ORM query three ways and compared: `search_songs()` returns **1** row, but the raw SQL
  join returns **3** rows for a 3-tag song, and `session.execute(query.statement)` also
  returns **3**. The duplication is real in the SQL but is masked by SQLAlchemy's legacy
  `Query.all()` deduplicating entities by primary key. If I'd trusted the first hypothesis
  I'd have "confirmed" a bug the current tests already prove *doesn't* surface. I only
  trusted this after printing actual row counts.
- **Bug #2 (feed recency):** I suspected a naive-vs-aware datetime comparison bug. I checked
  the raw stored values (`tzinfo=None` — SQLite strips tz) and added a 5-day-old friend to
  the probe. The 24h filter **correctly excluded** the 5-day friend, disproving the
  datetime-comparison theory. The real issue was just the window size.
- Every fix was re-run against its reproduction script/test **and** the full suite before
  committing.

Reproduction probes live in the scratchpad (not committed); the committed regression test is
`tests/test_feed.py`.

---

## Codebase Map

| File | Responsibility |
|------|----------------|
| `app.py` | Flask app factory; initializes SQLAlchemy, registers the 4 blueprints, calls `db.create_all()`. |
| `models.py` | SQLAlchemy models: `User`, `Tag`, `Song`, `ListeningEvent`, `Rating`, `Playlist`, `Notification`, plus 3 association tables (`friendships`, `song_tags`, `playlist_entries`). `playlist_entries` carries extra columns `position`, `added_by`, `added_at`. |
| `routes/songs.py` | `/songs` — search, song detail, rate (`POST /<id>/rate`), listen (`POST /<id>/listen`). Thin: parses request, calls a service. |
| `routes/playlists.py` | `/playlists` — create, detail, list songs (`GET /<id>/songs`), add song. |
| `routes/users.py` | `/users` — profile, streak, notifications, mark-read. |
| `routes/feed.py` | `/feed` — `listening-now` and `activity`. |
| `services/streak_service.py` | Listening-streak rules; `update_listening_streak()` is the core logic. |
| `services/feed_service.py` | "Friends Listening Now" (recency-filtered) and activity feed. |
| `services/search_service.py` | Song search by title/artist. |
| `services/notification_service.py` | Creating/reading notifications; also owns `add_to_playlist` and `rate_song`. |
| `services/playlist_service.py` | Playlist creation + ordered song retrieval. |
| `seed_data.py` | Drops/recreates the DB and inserts 5 users, 13 songs, 3 playlists, listening events, and one sample notification. |
| `tests/` | `test_streaks.py`, `test_search.py`, `test_playlists.py` (given) + `test_feed.py` (added by me). |

### Data-flow trace: rating a song end-to-end

1. **Client** → `POST /songs/<song_id>/rate` with JSON `{ "user_id", "score" }`.
2. **`routes/songs.py::rate`** — reads `user_id`/`score`, validates both are present,
   casts `score` to `int`, and calls `rate_song(user_id, song_id, int(score))`.
   Wraps `ValueError` → HTTP 400.
3. **`services/notification_service.py::rate_song`**:
   - Validates `1 <= score <= 5`.
   - Loads the `Song` (`db.session.get`) and rater `User`; raises `ValueError` if missing.
   - Looks up an existing `Rating` for `(user_id, song_id)` (there's a unique constraint):
     updates its `score` if found, otherwise inserts a new `Rating`.
   - `db.session.commit()`.
   - **(fix for Bug #4)** If `song.shared_by != user_id`, calls `create_notification(...)`
     with type `song_rated` for the original sharer.
4. **`create_notification`** inserts a `Notification` row and commits.
5. **`routes/songs.py`** returns `rating.to_dict()` as HTTP 201.
6. Later, the sharer calls `GET /users/<id>/notifications` →
   `notification_service.get_notifications` → the `song_rated` notification is returned.

---

## Root Cause Analysis (all 5 bugs)

### Issue #1 — "My listening streak keeps resetting"
- **Reproduction:** Existing test `tests/test_streaks.py::test_streak_increments_on_sunday`
  failed (`assert 1 == 2`): Saturday then Sunday listen reset the streak to 1 instead of
  incrementing to 2.
- **Finding the root cause:** Route `POST /songs/<id>/listen` → `streak_service.record_listening_event`
  → `update_listening_streak`. Read the branch logic in `update_listening_streak`.
- **Root cause (`services/streak_service.py:73`):** the consecutive-day branch was
  `elif days_since_last == 1 and today.weekday() != 6:`. `weekday() == 6` is Sunday, so when
  the second listen of a two-day run fell on a Sunday, the increment branch was skipped and
  control fell through to the `else`, which sets `listening_streak = 1`. The day-of-week
  check has nothing to do with "did they listen on consecutive calendar days."
- **Fix + side-effect check:** Removed the `and today.weekday() != 6` clause. Re-ran the
  Sunday test (pass) and the whole `test_streaks.py` — same-day-no-double-count,
  skipped-day-reset, and new-user cases all still pass.

### Issue #2 — "Friends Listening Now shows people from yesterday"
- **Reproduction:** No given test. Wrote a probe (`scratchpad/repro_feed.py`) with three
  friends who listened 10 min, 20 hours, and 5 days ago. The 20-hour ("yesterday") friend
  appeared in `get_friends_listening_now`.
- **Finding the root cause:** Route `GET /feed/<user_id>/listening-now` →
  `feed_service.get_friends_listening_now`. Inspected `RECENT_THRESHOLD` and the filter
  `ListeningEvent.listened_at >= now - RECENT_THRESHOLD`. I first suspected a naive/aware
  datetime bug, but the 5-day friend was **correctly excluded**, proving the SQL comparison
  works — so the filter logic is fine, the window is just too wide.
- **Root cause (`services/feed_service.py:13`):** `RECENT_THRESHOLD = timedelta(hours=24)`.
  A "listening now" feed with a 24-hour window includes anyone who listened at any point in
  the past day, i.e. "people from yesterday." `seed_data.py` confirms intent: recent events
  are seeded "within the past 30 minutes — should appear," older events "should NOT appear
  in 'listening now' after fix."
- **Fix + side-effect check:** Narrowed to `timedelta(minutes=30)`. Added
  `tests/test_feed.py`; verified the exclusion test **fails on the old 24h value and passes
  on 30m**. Full suite green. `get_activity_feed` (which is intentionally not recency-filtered)
  is untouched.

### Issue #3 — "The same song keeps showing up twice in search"
- **Reproduction:** No *failing* given test — and notably the given `test_search.py`
  duplicate tests **pass**. Wrote `scratchpad/repro_search.py` to compare the service result,
  the raw SQL rows, and the ORM statement rows for a 3-tag song.
- **Finding the root cause:** Route `GET /songs/search` → `search_service.search_songs`.
  The query does `.outerjoin(song_tags, ...)`. Measured: `search_songs()` → **1** row, raw
  SQL join → **3** rows, `session.execute(query.statement)` → **3** rows. So the join *does*
  fan out to one row per tag; the user-visible duplicate is only suppressed because legacy
  `Query.all()` deduplicates full entities by primary key.
- **Root cause (`services/search_service.py:27`):** an unnecessary
  `.outerjoin(song_tags, Song.id == song_tags.c.song_id)`. Search filters only on
  `Song.title`/`Song.artist`, and tags are loaded independently through the
  `lazy="subquery"` relationship in `models.py:90`, so the join contributes nothing except a
  latent one-row-per-tag fan-out (fragile: any refactor to `session.execute(select(...))`,
  or selecting extra columns, would surface real duplicates).
- **Fix + side-effect check:** Removed the dead join (and the now-orphaned `song_tags`/`Tag`
  import). Verified via `scratchpad/verify_search.py`: raw query now returns **1** row, and
  `to_dict()["tags"]` still contains all three tag names (the relationship still loads them).
  All existing `test_search.py` tests still pass.

### Issue #4 — "Got notified when a friend added my song to a playlist but not when they rated it"
- **Reproduction:** No given test. Wrote `scratchpad/repro_notif.py`: a friend rates the
  sharer's song, then check the sharer's notifications → **0** (`song_rated` count 0).
  (While building the probe I also noticed `add_to_playlist` raises a `NOT NULL` error on
  `playlist_entries.position` because `playlist.songs.append` doesn't fill the association
  columns — that's a separate defect, not one of the five issues, so I left it alone and
  reproduced #4 through the rating path directly.)
- **Finding the root cause:** Route `POST /songs/<id>/rate` → `notification_service.rate_song`.
  Compared it side-by-side with `add_to_playlist` in the same file.
- **Root cause (`services/notification_service.py:73–110`):** `rate_song` saves/updates the
  `Rating` and commits, but never calls `create_notification`. `add_to_playlist` (lines
  64–70) *does* notify `song.shared_by`. The notification step was simply missing from the
  rating path.
- **Fix + side-effect check:** After the commit, added a `create_notification(...)` with type
  `song_rated` for `song.shared_by`, guarded by `song.shared_by != user_id` so a user rating
  their own song isn't self-notified (mirroring the playlist-add guard). Re-ran the probe →
  exactly 1 `song_rated` notification with the right body; self-rating produces none. Full
  suite green.

### Issue #5 — "The last song in a playlist never shows up"
- **Reproduction:** Existing tests `test_playlist_returns_all_songs` (`4 != 5`) and
  `test_playlist_returns_songs_in_order` (missing `Track 5`) failed.
- **Finding the root cause:** Route `GET /playlists/<id>/songs` →
  `playlist_service.get_playlist_songs`. The query orders correctly by
  `playlist_entries.position`; the defect is in the return statement.
- **Root cause (`services/playlist_service.py:66`):** returned
  `[song.to_dict() for song in songs[:-1]]` — the `[:-1]` slice drops the last element of the
  ordered list, so the final song of every playlist disappears, contradicting the function's
  own "returns all songs" docstring.
- **Fix + side-effect check:** Removed the `[:-1]` slice. Both playlist tests pass; the
  empty-playlist test still passes (`[][:-1]` and `[]` are both `[]`, so removing the slice
  doesn't change the empty case). Full suite: 15 passed.

---

## Regression Test

`tests/test_feed.py::test_listening_now_excludes_friend_from_yesterday` was written for
**Issue #2**, which had no existing test. It seeds a friend who listened 20 hours ago and
asserts they do **not** appear in `get_friends_listening_now`. I confirmed it **fails against
the original 24-hour window** and **passes with the 30-minute fix**, so it genuinely would
have caught the bug before the fix. `test_listening_now_includes_recent_friend` guards the
other direction (a friend who listened 10 minutes ago still appears).


## Git commits Screenshot

<img width="942" height="150" alt="Screenshot 2026-07-04 at 11 30 08 AM" src="https://github.com/user-attachments/assets/0bce1260-6d68-4300-902b-592b1ea46783" />
