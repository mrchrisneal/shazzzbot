import io
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from PIL import Image, ImageDraw

from shazzzbot import events, panel, view

AT = datetime(2026, 11, 30, 12, 59, tzinfo=UTC).timestamp()


def notification(at=AT, importance="normal", subject="Array check finished", event="Parity"):
    return (f"timestamp={at}\nevent={event}\nsubject={subject}\nimportance={importance}\n"
            "description=private body\nmessage=private message\nlink=https://private.example\njunk\n").encode()


def archive(tmp_path):
    path = tmp_path / "archive"
    path.mkdir()
    return path


@pytest.mark.parametrize("importance,level", [("normal", panel.FINE), ("warning", panel.WARNING),
                                               ("alert", panel.CRITICAL), ("future", panel.FINE)])
def test_real_notification_shape_and_importance(importance, level):
    assert events.parse(notification(importance=importance)) == events.Event(AT, level, "Parity: Array check finished")
    assert events.parse(b"timestamp=1\nsubject=Fine\n") == events.Event(1, 0, "Unraid: Fine")


def test_api_events_and_file_feed_share_text_sanitization():
    value = "fixture-" + "secret-value"
    text = f"Array:\n\x1b[31m{value}\x1b[0m `finished`"
    assert events.clean_text(text, (value,)) == "Array: [redacted] 'finished'"
    assert events.Feed(1, [value]).clean(text) == "Array: [redacted] 'finished'"


def test_api_archive_replaces_only_its_page_and_keeps_stable_order_at_the_display_limit():
    feed = events.Feed(3, ["fixture-text"])
    feed.add(AT, panel.FINE, "Local notice")
    feed.set_archive([
        events.Event(AT + 1, panel.FINE, "First\nfixture-text"),
        events.Event(AT + 1, panel.FINE, "Second"),
        events.Event(AT, panel.WARNING, "Older"),
    ])
    assert [event.text for event in feed.snapshot()] == ["First [redacted]", "Second", "Local notice"]
    feed.set_archive([events.Event(AT + 2, panel.FINE, "New page")])
    assert [event.text for event in feed.snapshot()] == ["New page", "Local notice"]
    for page in ([], None):
        feed.set_archive(page)
        assert [event.text for event in feed.snapshot()] == ["Local notice"]


@pytest.mark.parametrize("data", [b"", b"timestamp=no\nsubject=x", b"timestamp=nan\nsubject=x",
    b"timestamp=inf\nsubject=x", b"timestamp=-1\nsubject=x", b"timestamp=1\nsubject=  ", b"subject=x"])
def test_invalid_notifications_are_skipped(data):
    assert events.parse(data) is None


def test_latest_events_have_stable_ties_and_bounded_clean_text():
    feed = events.Feed(3, ["known-bare-secret"])
    for i in range(5):
        feed.add(i, panel.FINE, str(i))
    assert [event.at for event in feed.snapshot()] == [4, 3, 2]
    feed.add(4, panel.WARNING, "known-bare-secret\npassword=hidden ```" + "x" * 100)
    current = feed.snapshot()
    assert current[0].text.startswith("[redacted] password=[redacted] '''")
    assert "hidden" not in json.dumps(feed.dump()) and "known-bare-secret" not in repr(current)
    assert all(len(event.text) <= 80 and "\n" not in event.text and "`" not in event.text for event in current)
    before = feed.dump()
    feed.add(float("inf"), 0, "bad")
    feed.add(1, -1, "bad")
    feed.add(1, True, "bad")
    assert feed.dump() == before


def test_poll_keeps_only_newest_deduplicates_and_prunes_deleted_names(tmp_path, monkeypatch):
    folder = archive(tmp_path)
    for i in (3, 1, 4, 2, 0):
        (folder / f"{i}.notify").write_bytes(notification(i, subject=f"item {i}"))
    feed = events.Feed(3)
    with patch.object(events, "parse", wraps=events.parse) as parser:
        feed.poll(str(tmp_path))
        assert parser.call_count == 5
        assert [event.at for event in feed.snapshot()] == [4, 3, 2]
        feed.poll(str(tmp_path))
        assert parser.call_count == 5
        (folder / "4.notify").unlink()
        (folder / "5.notify").write_bytes(notification(5))
        feed.poll(str(tmp_path))
        assert parser.call_count == 6 and "4.notify" not in feed.seen
        assert [event.at for event in feed.snapshot()] == [5, 4, 3]
    feed.close()
    feed.close()


def test_directory_work_and_seen_memory_are_bounded_with_incremental_progress(tmp_path, monkeypatch):
    folder = archive(tmp_path)
    monkeypatch.setattr(events, "SCAN_LIMIT", 2)
    monkeypatch.setattr(events, "SEEN_LIMIT", 3)
    for i in range(7):
        (folder / f"{i}.notify").write_bytes(notification(i))
    feed = events.Feed(3)
    with patch.object(feed, "_read", wraps=feed._read) as reader:
        for _ in range(8):
            before = reader.call_count
            feed.poll(str(tmp_path))
            assert reader.call_count - before <= 2 and len(feed.seen) <= 3
        assert [event.at for event in feed.snapshot()] == [6, 5, 4]
        assert len(feed.snapshot()) == 3
    feed.close()


def test_missing_or_unreadable_directory_logs_once_per_change_and_recovers(tmp_path, caplog, monkeypatch):
    feed = events.Feed(10)
    with caplog.at_level(logging.INFO):
        feed.poll(str(tmp_path))
        feed.poll(str(tmp_path))
        assert caplog.text.count("unavailable: FileNotFoundError") == 1
        archive(tmp_path)
        feed.poll(str(tmp_path))
    assert "readable again" in caplog.text and str(tmp_path) not in caplog.text
    original = events.os.open
    def denied(name, *args, **kwargs):
        if str(name).endswith("archive"):
            raise PermissionError("private details")
        return original(name, *args, **kwargs)
    monkeypatch.setattr(events.os, "open", denied)
    with caplog.at_level(logging.WARNING):
        feed.poll(str(tmp_path))
        feed.poll(str(tmp_path))
    assert caplog.text.count("unavailable: PermissionError") == 1 and "private details" not in caplog.text
    feed.close()


def test_poll_skips_symlinks_fifo_directories_oversize_and_non_notifications(tmp_path):
    folder = archive(tmp_path)
    outside = tmp_path / "outside"
    outside.write_bytes(notification(subject="private secret"))
    (folder / "link.notify").symlink_to(outside)
    (folder / "dir.notify").mkdir()
    os.mkfifo(folder / "fifo.notify")
    (folder / "big.notify").write_bytes(b"x" * (events.MAX_BYTES + 1))
    (folder / "other.txt").write_bytes(notification())
    (folder / "valid.notify").write_bytes(notification())
    feed = events.Feed(10)
    feed.poll(str(tmp_path))
    assert feed.snapshot() == [events.Event(AT, 0, "Parity: Array check finished")]
    feed.close()


def test_swapped_symlink_is_never_followed(tmp_path, monkeypatch):
    folder = archive(tmp_path)
    source = folder / "race.notify"
    source.write_bytes(notification())
    other = tmp_path / "other"
    other.write_bytes(notification(subject="private"))
    original = events.os.open
    def swap(name, flags, *args, **kwargs):
        if name == "race.notify":
            source.unlink()
            source.symlink_to(other)
            assert flags & os.O_NOFOLLOW and flags & os.O_NONBLOCK and kwargs["dir_fd"] is not None
        return original(name, flags, *args, **kwargs)
    monkeypatch.setattr(events.os, "open", swap)
    feed = events.Feed(10)
    feed.poll(str(tmp_path))
    assert not feed.snapshot()
    feed.close()


def test_read_cap_is_enforced_even_when_a_file_grows(tmp_path, monkeypatch):
    folder = archive(tmp_path)
    (folder / "grow.notify").write_bytes(notification())
    feed = events.Feed(10)
    amounts = []
    def growing(_fd, size):
        amounts.append(size)
        return b"x" * size
    monkeypatch.setattr(events.os, "read", growing)
    feed.poll(str(tmp_path))
    assert sum(amounts) == events.MAX_BYTES + 1 and not feed.snapshot()
    feed.close()


def test_subject_scrubs_syntax_and_every_known_secret_not_the_description(tmp_path):
    folder = archive(tmp_path)
    (folder / "safe.notify").write_bytes(notification(subject="bare-key token=hidden", event="normal"))
    feed = events.Feed(10, ["bare-key"])
    feed.poll(str(tmp_path))
    text = feed.snapshot()[0].text
    assert "bare-key" not in text and "hidden" not in text and "private" not in text
    assert "[redacted]" in text
    feed.close()


def test_threaded_poll_and_local_add_keep_a_consistent_bounded_snapshot(tmp_path):
    folder = archive(tmp_path)
    for i in range(20):
        (folder / f"{i}.notify").write_bytes(notification(i))
    feed = events.Feed(10)
    with ThreadPoolExecutor(2) as pool:
        pending = pool.submit(feed.poll, str(tmp_path))
        for i in range(100):
            feed.add(i + 100, panel.FINE, f"local {i}")
            assert len(feed.snapshot()) <= 10
        pending.result()
    assert [event.at for event in feed.snapshot()] == list(range(199, 189, -1))
    feed.close()


def test_capture_roundtrip_and_strict_shape():
    feed = events.Feed(3)
    feed.add(3, 1, "new")
    feed.add(1, 0, "old")
    copied = events.Feed(3)
    copied.restore(json.loads(json.dumps(feed.dump())))
    assert copied.dump() == feed.dump()
    for raw in (None, {}, [{}], [{"at": -1, "level": 0, "text": "x"}],
                [{"at": 1, "level": 3, "text": "x"}], [{"at": 1, "level": 0, "text": "x" * 81}],
                feed.dump() * 11):
        with pytest.raises(ValueError, match="captured event"):
            copied.restore(raw)
    assert copied.dump() == feed.dump()


def test_api_archive_refusal_is_distinct_from_empty_and_keeps_local_events():
    feed = events.Feed(20)
    feed.set_archive([])
    assert feed.archive_available()
    assert "No events yet" in view.text(feed.section(UTC, api=True)).description
    feed.add(AT, panel.FINE, "Local notice")
    feed.set_archive(None)
    assert not feed.archive_available()
    section = feed.section(UTC, api=True)
    assert section.parts[0].rows[0] == (panel.FINE, ("Unraid archive", "-"))
    assert "Local notice" in view.text(section).description
    assert "Unraid archive" not in view.text(feed.section(UTC)).description
    feed.set_archive([events.Event(AT + 1, panel.FINE, "Fresh notice")])
    assert "Fresh notice" in view.text(feed.section(UTC, api=True)).description
    assert "Unraid archive" not in view.text(feed.section(UTC, api=True)).description


def test_twenty_full_entries_fit_every_renderer_without_truncation(monkeypatch):
    feed = events.Feed(20)
    subjects = [f"{i:02d}" + "W" * 78 for i in range(20)]
    for subject in subjects:
        feed.add(AT, panel.CRITICAL, subject)
    section = feed.section(UTC)
    assert not section.issues and section.key == "events"
    assert "No events yet" in view.text(events.Feed(10).section(UTC)).description
    text = view.text(section).description
    rich = str(view.rich(section).to_dict())
    assert "...and" not in text and "...and" not in rich and len(text) <= 4096
    compact = "".join(text.split())
    for subject in subjects:
        assert subject in compact and subject in rich
    drawn = []
    original = ImageDraw.ImageDraw.text
    def draw(self, xy, value, *args, **kwargs):
        drawn.append(str(value))
        box = self.textbbox(xy, value, font=kwargs["font"], anchor=kwargs.get("anchor"))
        assert 0 <= box[0] <= box[2] <= self._image.width
        assert 0 <= box[1] <= box[3] <= self._image.height
        return original(self, xy, value, *args, **kwargs)
    monkeypatch.setattr(ImageDraw.ImageDraw, "text", draw)
    image = Image.open(io.BytesIO(view.image(section, now=AT, tz=UTC)))
    assert image.width > 0 and image.height > 0
    for subject in subjects:
        assert subject in "".join(drawn)
    assert "Nov 30 12:59 PM" in text


def test_ansi_and_whitespace_cannot_hide_a_known_configured_key():
    feed = events.Feed(10, ["  known-bare-secret  "])
    feed.add(1, panel.FINE, "known-\x1b[31mbare-secret\x1b[0m")
    assert feed.snapshot()[0].text == "[redacted]"


def test_eight_thousand_archive_entries_never_exceed_the_per_poll_work_cap(tmp_path, monkeypatch):
    folder = archive(tmp_path)
    for i in range(8000):
        (folder / f"{i:05d}.notify").write_bytes(notification(i, subject=f"entry {i}"))
    advances = []
    original = events.os.scandir
    class Counted:
        def __init__(self, fd):
            self.iterator = original(fd)
        def __next__(self):
            advances.append(1)
            return next(self.iterator)
        def close(self):
            self.iterator.close()
    monkeypatch.setattr(events.os, "scandir", Counted)
    feed = events.Feed(20)
    with patch.object(feed, "_read", wraps=feed._read) as reader:
        for _ in range(8000 // events.SCAN_LIMIT + 1):
            scanned, read = len(advances), reader.call_count
            feed.poll(str(tmp_path))
            assert len(advances) - scanned <= events.SCAN_LIMIT
            assert reader.call_count - read <= events.SCAN_LIMIT
            assert len(feed.seen) <= events.SEEN_LIMIT
        assert reader.call_count == 8000
        assert [event.at for event in feed.snapshot()] == list(range(7999, 7979, -1))
        assert feed._scan is None and feed._fd is None
    feed.close()


def test_invalid_notification_path_is_logged_without_breaking_collection(caplog):
    feed = events.Feed(10)
    with caplog.at_level(logging.WARNING):
        feed.poll("private\x00path")
        feed.poll("private\x00path")
    assert caplog.text.count("unavailable: ValueError") == 1 and "private" not in caplog.text
    assert not feed.snapshot()
