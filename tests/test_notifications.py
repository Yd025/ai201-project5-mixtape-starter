"""
tests/test_notifications.py — Mixtape

Regression tests for notification logic.

The test_rating_notifies_sharer test below would have caught Issue #4
(a friend rating your song produced no notification) before it shipped:
against the buggy rate_song, the sharer's notification count stays 0 and
the assertion fails.
"""

import pytest
from app import create_app, db
from models import User, Song
from services.notification_service import rate_song, get_notifications


@pytest.fixture
def app():
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


@pytest.fixture
def sharer_and_rater(app):
    """A user who shared a song, and a different user who will rate it."""
    with app.app_context():
        sharer = User(username="sharer", email="sharer@example.com")
        rater = User(username="rater", email="rater@example.com")
        db.session.add_all([sharer, rater])
        db.session.flush()

        song = Song(title="After Hours", artist="Night City", shared_by=sharer.id)
        db.session.add(song)
        db.session.commit()
        yield {"sharer": sharer, "rater": rater, "song": song}


def test_rating_notifies_sharer(app, sharer_and_rater):
    """
    Rating someone else's song should create a 'song_rated' notification
    for the user who originally shared it. (Regression test for Issue #4.)
    """
    with app.app_context():
        sharer = sharer_and_rater["sharer"]
        rater = sharer_and_rater["rater"]
        song = sharer_and_rater["song"]

        assert get_notifications(sharer.id) == []

        rate_song(rater.id, song.id, 5)

        notifs = get_notifications(sharer.id)
        assert len(notifs) == 1  # Bug caused this to be 0
        assert notifs[0]["type"] == "song_rated"


def test_rating_own_song_does_not_notify(app, sharer_and_rater):
    """Rating your own song should not create a notification for yourself."""
    with app.app_context():
        sharer = sharer_and_rater["sharer"]
        song = sharer_and_rater["song"]

        rate_song(sharer.id, song.id, 4)

        assert get_notifications(sharer.id) == []
