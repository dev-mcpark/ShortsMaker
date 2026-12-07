"""Audit tags from the existing bounded episode worker."""

import os
import re
import sqlite3


def reservation_episode_id(db: sqlite3.Connection, columns: set[str]) -> str | None:
    """Add the optional tag column within the reservation transaction."""
    if 'episode_id' not in columns:
        db.execute('ALTER TABLE requests ADD COLUMN episode_id TEXT')
    episode_id = os.getenv('SHORTSMAKER_EPISODE_ID', '')
    return episode_id if re.fullmatch(r'[0-9a-f]{32}', episode_id) else None
