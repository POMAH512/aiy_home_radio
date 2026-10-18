"""Быстрый смоук SFTP-обмена с youtubot (не часть пакета)."""
import sys

sys.path.insert(0, "src")

from radio.config import load_config
from radio.yt_fetcher import YtFetcher

cfg = load_config()
fetcher = YtFetcher(cfg.youtubot)
fetcher.connect()
try:
    print("MEDIA:", fetcher.list_remote_media())
    print("PLAYLIST:", fetcher.read_playlist())
finally:
    fetcher.close()
print("OK")
