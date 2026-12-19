"""UTC cache slots shared by the Dewey publisher and the regional refresh job."""

from datetime import timedelta

SNAPSHOT_KEY = "published/buckets.json.gz"
WINDOW_DAYS = 31


def slot_for(now):
    return now.replace(hour=now.hour // 6 * 6, minute=0, second=0, microsecond=0)


def manifest_key(slot):
    return f"scope/{slot.hour:02d}/manifest.jsonl.gz"


def report_window(slot):
    return slot.date() - timedelta(days=WINDOW_DAYS - 1), slot.date()
