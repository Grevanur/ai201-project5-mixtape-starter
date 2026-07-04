"""
tests/test_feed.py — Mixtape

Tests for the "Friends Listening Now" feed logic (Issue #2).

Regression test for the bug where the recency window was 24 hours, so
friends who listened *yesterday* leaked into a feed that is supposed to
show who is listening *now*.
"""

import pytest
from datetime import datetime, timedelta, timezone
from app import create_app, db
from models import User, Song, ListeningEvent, friendships
from services.feed_service import get_friends_listening_now


@pytest.fixture
def app():
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


def _make_friendship(a, b):
    db.session.execute(friendships.insert().values(user_id=a.id, friend_id=b.id))
    db.session.execute(friendships.insert().values(user_id=b.id, friend_id=a.id))


@pytest.fixture
def seed_feed(app):
    """A user with two friends: one who listened just now, one who listened yesterday."""
    with app.app_context():
        now = datetime.now(timezone.utc)

        me = User(username="me", email="me@example.com")
        fresh = User(username="fresh_friend", email="fresh@example.com")
        yesterday = User(username="yesterday_friend", email="yday@example.com")
        db.session.add_all([me, fresh, yesterday])
        db.session.flush()

        _make_friendship(me, fresh)
        _make_friendship(me, yesterday)

        song = Song(title="Test Song", artist="Tester", shared_by=me.id)
        db.session.add(song)
        db.session.flush()

        db.session.add(ListeningEvent(
            user_id=fresh.id, song_id=song.id,
            listened_at=now - timedelta(minutes=10),
        ))
        db.session.add(ListeningEvent(
            user_id=yesterday.id, song_id=song.id,
            listened_at=now - timedelta(hours=20),  # "yesterday"
        ))
        db.session.commit()
        yield {"me": me.id, "fresh": "fresh_friend", "yesterday": "yesterday_friend"}


def test_listening_now_includes_recent_friend(app, seed_feed):
    """A friend who listened minutes ago appears in the feed."""
    with app.app_context():
        feed = get_friends_listening_now(seed_feed["me"])
        usernames = [f["friend"]["username"] for f in feed]
        assert seed_feed["fresh"] in usernames


def test_listening_now_excludes_friend_from_yesterday(app, seed_feed):
    """
    A friend who listened 20 hours ago must NOT appear in 'listening now'.
    Before the fix, the 24-hour window let them leak in.
    """
    with app.app_context():
        feed = get_friends_listening_now(seed_feed["me"])
        usernames = [f["friend"]["username"] for f in feed]
        assert seed_feed["yesterday"] not in usernames
