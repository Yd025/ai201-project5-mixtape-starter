# Project 5 — Mixtape Bug Hunt: Submission

## AI Usage

I used AI (Claude) mostly as a navigation and sanity-checking partner, not as a bug-finder. Here's the honest breakdown:

- **Codebase orientation.** I pasted the `services/` files and asked it to summarize what each module is responsible for and to trace the call chain for "user rates a song" and "user views a playlist." This mostly confirmed what I'd already read in the README's "How to Read the Code" section, and it was a fast way to double-check I hadn't missed a service.
- **Date/time semantics.** For the streak bug I already suspected the `weekday()` comparison, so I asked AI to confirm what Python's `datetime.weekday()` returns for each day (Monday = 0 … Sunday = 6) versus `isoweekday()` (Sunday = 7). This was purely to verify my reading of the code — I did *not* ask it "where is the bug," because when I tried that early on it pointed me at plausible-but-wrong spots (it flagged the `tzinfo` handling as suspicious, which turned out to be fine).
- **Comparing two code paths.** For the notification bug I gave it `add_to_playlist` and `rate_song` side by side and asked "what's the structural difference between these two functions." It correctly pointed out that `add_to_playlist` calls `create_notification` and `rate_song` doesn't — but I'd already spotted that by reading; it just confirmed it.

Where I overrode / verified it myself: the actual root causes I found by reading the code and reproducing each bug in a Python shell against the seeded DB. Every fix below I confirmed by re-running the test suite and, for the two bugs without existing tests, by re-running my reproduction scripts. AI never touched the diagnosis without me verifying it against running code.

---

## Codebase Map

*(Written before opening any issue.)*

### Main files and their roles

- **`app.py`** — Flask application factory (`create_app`). Sets up the SQLAlchemy `db` object, config (SQLite by default), and registers four blueprints under URL prefixes: `/songs`, `/playlists`, `/users`, `/feed`. `db.create_all()` runs inside the app context. Note: you're meant to run it with `FLASK_APP=app:create_app flask run`, *not* `python app.py`, to avoid a double-import of the module.

- **`models.py`** — Defines 6 SQLAlchemy models plus 3 association tables:
  - `User` — has `listening_streak` and `last_listened_at` columns (streak state lives directly on the user, there's no separate streak table). `friends` is a self-referential many-to-many via the `friendships` table, stored **symmetrically** (the seed inserts both directions).
  - `Song` — shared by a user (`shared_by` FK). Many-to-many with `Tag` via `song_tags`.
  - `ListeningEvent` — one row per listen, with `listened_at`. This is what the feed reads.
  - `Rating` — a user's 1–5 score for a song, with a unique constraint on `(user_id, song_id)` so a user can only rate a song once. Ratings are their own model, not a column on `Song`.
  - `Playlist` — songs attached via the `playlist_entries` association table, which carries an extra **`position`** column. So playlist order is explicit, not insertion order.
  - `Notification` — `user_id` (recipient), `notification_type` string, `body` text, `read` flag.

- **`routes/`** — Thin HTTP layer. Each route parses input, calls exactly one service function, and formats the JSON response. `songs.py` (search, get, rate, listen), `playlists.py` (create, get, list songs, add song), `users.py` (profile, streak, notifications), `feed.py` (listening-now, activity).

- **`services/`** — All the business logic. This is where the bugs live. `streak_service`, `feed_service`, `search_service`, `notification_service`, `playlist_service`.

- **`seed_data.py`** — Drops and rebuilds the DB with 5 users, 13 songs (deliberately spanning 0-tag, 1-tag, and 3-tag songs to expose the search bug), 3 playlists, recent + older listening events, and one existing "song added to playlist" notification (so you can see the *working* notification pattern when investigating #4).

- **`tests/`** — pytest suites for streaks, search, and playlists. Several tests are written to assert the *correct* behavior and currently fail — they double as reproduction cases for issues #1, #3, and #5.

### Data flow — sharing/rating a song and getting notified

I traced the "friend rates my song" flow since issue #4 is about it:

1. `POST /songs/<song_id>/rate` hits `rate()` in [routes/songs.py](routes/songs.py) with `user_id` and `score` in the JSON body.
2. The route validates presence of both fields and calls `rate_song(user_id, song_id, int(score))` in [services/notification_service.py](services/notification_service.py).
3. `rate_song` validates the 1–5 range, looks up the song and rater, then either updates an existing `Rating` (respecting the unique `(user_id, song_id)` constraint) or inserts a new one, and commits.
4. **This is where the notification *should* fire** to `song.shared_by` — and the parallel function `add_to_playlist` in the same file does exactly that via `create_notification(...)`. `rate_song` doesn't (issue #4).

### Data flow — the "Friends Listening Now" feed

1. `GET /feed/<user_id>/listening-now` → `listening_now()` in [routes/feed.py](routes/feed.py) → `get_friends_listening_now(user_id)` in [services/feed_service.py](services/feed_service.py).
2. That function computes `cutoff = now - RECENT_THRESHOLD`, gets the user's friend IDs, queries `ListeningEvent`s from those friends newer than the cutoff, ordered newest-first, then **deduplicates to the single most-recent event per friend**.

### Patterns I noticed

- **Every route delegates immediately to a service.** Routes never touch the DB models directly except the trivial `get_user` lookup. Parsing + response formatting in routes, all logic in services.
- **All timestamps are UTC-aware** (`datetime.now(timezone.utc)`), and streak code defensively re-attaches `tzinfo` to values read back from SQLite (which drops it). Worth remembering — it's easy to misread that `tzinfo` handling as the bug when it isn't.
- **Association tables carry data** (`position`, `added_by`, `added_at` on playlist entries; nothing extra on `song_tags`). The `position` column is the key to reading playlist logic correctly.

---

## Root Cause Analysis

### Issue #1 — My listening streak keeps resetting

**How I reproduced it.** There's already a test in `tests/test_streaks.py` (`test_streak_increments_on_sunday`) that seeds a Saturday listen then a Sunday listen and asserts the streak becomes 2. Running `pytest tests/test_streaks.py` showed it failing with `assert 1 == 2` — the streak reset to 1 on the Sunday instead of incrementing. So the bug is: any listen that lands on a Sunday, after listening the day before, resets your streak instead of extending it.

**How I found the root cause.** Started at `POST /songs/<id>/listen` in [routes/songs.py](routes/songs.py) → `record_listening_event` → `update_listening_streak` in [services/streak_service.py](services/streak_service.py). Read that function top-down. The consecutive-day branch is:

```python
elif days_since_last == 1 and today.weekday() != 6:
    user.listening_streak += 1
else:
    user.listening_streak = 1
```

The `days_since_last == 1` part is correct. The `and today.weekday() != 6` tacked onto it is what made me stop — there's no rule in the docstring about weekdays at all. `datetime.weekday()` returns 6 for **Sunday**. So when "today" is a Sunday, the condition is False even though the user listened yesterday, and execution falls through to the `else` that resets the streak to 1. That's the exact line.

**The root cause.** The consecutive-day check had an extra, incorrect condition `today.weekday() != 6`. Python's `datetime.weekday()` returns 6 for Sunday, so on Sundays the "listened yesterday → increment" branch was skipped and the code fell through to the reset branch. Every Sunday listen following a Saturday listen was treated as a broken streak. There is no legitimate reason for streak logic to care what day of the week it is — a streak is about consecutive calendar days, full stop.

**My fix and side-effect check.** Removed the `and today.weekday() != 6` clause so the branch is simply `elif days_since_last == 1:`. That's the whole fix. I checked the boundaries on both sides: same-day listens (`days_since_last == 0`) still no-op, and skipped days (`days_since_last >= 2`) still reset — those go through untouched branches. Re-ran the full `tests/test_streaks.py` suite: all 5 pass, including the new-user, same-day, consecutive-day, and skipped-day cases, so I didn't regress the other streak rules.

*(AI use here: I asked AI only to confirm `weekday()` returns 6 for Sunday vs. `isoweekday()` returning 7. I found the line and the diagnosis by reading.)*

