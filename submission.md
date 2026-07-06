# Project 5 — Mixtape Bug Hunt: Submission

**Summary:** I fixed all 5 bugs (the required 3 plus both stretch bugs) and wrote a regression test for Issue #4. Each fix is its own commit on `bugfix/mixtape`, and the full test suite (15 tests) passes.


## AI Usage

I used AI (Claude) mostly as a navigation and sanity-checking partner. Here's the breakdown:

- **Codebase orientation.** I pasted the `services/` files and asked it to summarize what each module is responsible for and to trace the call chain for "user rates a song" and "user views a playlist." This mostly confirmed what I'd already read in the README's "How to Read the Code" section, and it was a fast way to double-check I hadn't missed a service.
- **Date/time semantics.** For the streak bug I already suspected the `weekday()` comparison, so I asked AI to confirm what Python's `datetime.weekday()` returns for each day (Monday = 0 … Sunday = 6) versus `isoweekday()` (Sunday = 7). This was purely to verify my reading of the code — I did *not* ask it "where is the bug," because when I tried that early on it pointed me at plausible-but-wrong spots (it flagged the `tzinfo` handling as suspicious, which turned out to be fine).
- **Comparing two code paths.** For the notification bug I gave it `add_to_playlist` and `rate_song` side by side and asked "what's the structural difference between these two functions." It correctly pointed out that `add_to_playlist` calls `create_notification` and `rate_song` doesn't — but I'd already spotted that by reading; it just confirmed it.

Where I overrode / verified it myself: the actual root causes I found by reading the code and reproducing each bug in a Python shell against the seeded DB. Every fix below I confirmed by re-running the test suite and, for the two bugs without existing tests, by re-running my reproduction scripts. AI never touched the diagnosis without me verifying it against running code.

---

## Codebase Map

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

### Issue #3 — The same song keeps showing up twice in search

**How I reproduced it.** The hint said the bug is conditional — it depends on the song's state. Looking at `seed_data.py`, songs are deliberately created with 0, 1, and 3 tags. I searched for the 3-tag song in a shell: `search_songs("Crown Heights")` returned the song **three times**, while `search_songs("Midnight Drive")` (a 0-tag song) returned it once and `search_songs("Block Party")` (1-tag) once. So the number of duplicates equals the number of tags. The existing test `test_search_no_duplicates_multi_tag_song` asserts exactly one result and was failing.

**How I found the root cause.** `/songs/search` → `search()` in [routes/songs.py](routes/songs.py) → `search_songs` in [services/search_service.py](services/search_service.py). The query is:

```python
db.session.query(Song)
  .outerjoin(song_tags, Song.id == song_tags.c.song_id)
  .filter(db.or_(Song.title.ilike(...), Song.artist.ilike(...)))
  .all()
```

The moment it clicked was matching "duplicate count == tag count" to the `outerjoin` against `song_tags`. A song with N tags has N rows in the `song_tags` join table, so joining fans the song out into N result rows. A song with 0 tags produces 1 row (outer join keeps the unmatched song), 1 tag → 1 row, 3 tags → 3 rows. That's precisely the observed pattern.

**The root cause.** The query outer-joins `Song` to the `song_tags` association table but the join isn't deduplicated. Because `song_tags` has one row per (song, tag), the join multiplies each song by its tag count, so multi-tag songs appear once per tag in the results. The join was presumably added to fetch tags, but tags are actually loaded separately by `Song.to_dict()` (the relationship is `lazy="subquery"`), so the join contributes nothing but duplicate rows.

**My fix and side-effect check.** Added `.distinct()` to the query so each `Song` row is returned once regardless of how many `song_tags` rows it joins to. This is the minimal change that fixes the root cause (removing the join entirely would also work, but `.distinct()` is the smallest edit and keeps the query shape intact). I verified all three tag-count cases with the full `tests/test_search.py` suite (5 passing): 0-tag, 1-tag, and 3-tag songs each now appear exactly once, matching by title still works, and a no-match query still returns `[]`. Tags still come back correctly in each dict because they're loaded via the relationship, not the join.

### Issue #5 — The last song in a playlist never shows up

**How I reproduced it.** `test_playlist_returns_all_songs` in `tests/test_playlists.py` seeds a 5-song playlist and asserts `len(songs) == 5`; it was failing with `4`. I also hit `GET /playlists/<id>/songs` for a seeded playlist and confirmed the highest-`position` song was always missing from the response.

**How I found the root cause.** `/playlists/<id>/songs` → `get_songs()` in [routes/playlists.py](routes/playlists.py) → `get_playlist_songs` in [services/playlist_service.py](services/playlist_service.py). The query itself is correct — it joins `playlist_entries`, filters by playlist, and orders by `position` ascending. The bug is the very last line:

```python
return [song.to_dict() for song in songs[:-1]]
```

The `[:-1]` slice drops the final element of the ordered list. Since the query is ordered by `position` ascending, the dropped element is always the last song in the playlist. The docstring even says "This function returns all songs in the playlist," which contradicts the slice — that mismatch is what made me certain this was the bug and not intended behavior.

**The root cause.** `get_playlist_songs` slices the result list with `songs[:-1]`, which returns everything except the last element. Combined with the ascending `position` ordering, this silently drops the last song of every playlist. There's no off-by-one in the query or the position data — it's purely the errant slice in the return statement.

**My fix and side-effect check.** Changed `songs[:-1]` to `songs` so the full ordered list is returned. I checked the boundary case that a slice fix could break: the empty-playlist path. `test_empty_playlist_returns_empty_list` still passes — `[][:-1]` and `[]` both give `[]`, so that case was never broken and still isn't. Order is preserved (the `order_by(asc(position))` is untouched), verified by `test_playlist_returns_songs_in_order`. All 3 playlist tests pass.

### Issue #4 — I got notified when a friend added my song to a playlist but not when they rated it

**How I reproduced it.** In a shell against the seeded DB: `simone` shares "Crown Heights Anthem," `nova` rates it 5/5 via `rate_song(nova.id, song.id, 5)`, then I checked `get_notifications(simone.id)`. Count stayed at 0. For contrast, the "added to playlist" flow (`add_to_playlist`) *does* create a notification — the seed even pre-loads one so you can see the working pattern. So the reproduction is: rate someone else's song, then look at the sharer's notifications — nothing appears.

**How I found the root cause.** The hint said this is architectural, not a typo, and to compare the working notification line-by-line with the missing one. Both live in [services/notification_service.py](services/notification_service.py). `add_to_playlist` ends with:

```python
if song.shared_by != added_by_user_id:
    create_notification(user_id=song.shared_by, notification_type="song_added_to_playlist", body=...)
```

`rate_song` does all the rating work — validates the score, upserts the `Rating`, commits — and then just `return rating`. There is no `create_notification` call anywhere in it. Putting the two functions side by side made it obvious: the notification step that `add_to_playlist` performs was simply never written into `rate_song`. Not a broken condition — a missing block.

**The root cause.** `rate_song` never notifies anyone. The notification feature was implemented for the "added to playlist" event (`add_to_playlist` calls `create_notification`) but the parallel "song rated" event was left out entirely. There's no guard that's failing and no typo'd type string — the whole notify step is absent from `rate_song`.

**My fix and side-effect check.** After the commit that persists the rating, I added the same notification pattern `add_to_playlist` uses: if `song.shared_by != user_id`, call `create_notification` with type `"song_rated"` and a body naming the rater, song, and score. I placed it *after* `db.session.commit()` so a failed rating never emits a stray notification. Side-effect checks: (1) rating your own song must not self-notify — confirmed in the shell, the `song.shared_by != user_id` guard mirrors the playlist function's guard and the count stayed flat. (2) The upsert path still works — re-rating an existing song updates the score and (reasonably) also notifies the sharer of the new rating; since `create_notification` is only reached after a successful commit, the unique-constraint upsert is unaffected. (3) Ran the whole test suite to be sure nothing else regressed.

### Issue #2 — Friends Listening Now shows people from yesterday

**How I reproduced it.** In a shell I gave a friend a single listening event 18 hours ago and called `get_friends_listening_now`. They still appeared in the "listening now" feed even though they'd last listened the previous evening. The seed data comments back this up: recent events are placed "within the past 30 minutes — should appear" and older ones "1–14 days ago — should NOT appear after fix." With the current code, any friend event from up to a full day ago surfaces as "listening now."

**How I found the root cause.** `/feed/<id>/listening-now` → `get_friends_listening_now` in [services/feed_service.py](services/feed_service.py). The function is structurally fine — it computes `cutoff = now - RECENT_THRESHOLD`, filters events newer than the cutoff, and dedupes to the most recent per friend. The problem is the constant at the top of the file:

```python
RECENT_THRESHOLD = timedelta(hours=24)
```

A 24-hour window means "listening *now*" actually means "listened any time in the last day." That's the whole bug — the query logic is correct, the threshold value is just far too wide for a real-time "now" feed.

**The root cause.** `RECENT_THRESHOLD` was set to 24 hours, so the recency filter admitted any listening event from the previous full day. A "listening now" feed should only show people actively listening in the last several minutes, so someone who listened yesterday evening still qualified and appeared as currently listening.

**My fix and side-effect check.** Changed `RECENT_THRESHOLD` to `timedelta(minutes=30)`, which matches the intent baked into the seed data (recent = last 30 min). After re-seeding, `get_friends_listening_now` returns only the three friends with events 10–20 minutes old and drops the hours-old ones. Boundary check on both sides of the window: events inside 30 min appear, events older than 30 min don't. Important side-effect I verified: `get_activity_feed` in the same file is **intentionally not** recency-filtered (its docstring says so and it uses no threshold), and it still returns all 8 seeded events — so tightening the constant only affects the "listening now" feed, not the activity feed.

---

## Regression Test

I added `tests/test_notifications.py` (there was no notification test file before). `test_rating_notifies_sharer` seeds a sharer and a different rater, has the rater rate the song, and asserts the sharer receives exactly one `song_rated` notification. I verified it does its job by checking it out against the pre-fix `rate_song`: it fails with `assert 0 == 1` (no notification created). Against the fixed code it passes. I also added `test_rating_own_song_does_not_notify` to lock in the self-rating guard.
