import os
from pathlib import Path

ROOT = Path(os.getenv('JW_DATA', '/data')).absolute()
DSN = os.getenv('JW_DATABASE_URL', '')
MODE = os.getenv('JW_MODE', 'api')
VERSION = '0.1.100'
INDEX_DIRECTORY_DEFAULT = 30000
INDEX_DIRECTORY_MIN = 100
INDEX_DIRECTORY_MAX = 100000
PLAYBACK_HINT_LOOKBACK_DAYS = 3
DEFAULT_POLICY = {'mode': 'cloud_direct', 'account_ids': [], 'max_size_gb': 1000, 'min_free_gb': 5,
                  'retain_seeding': True, 'seed_enabled': True, 'delete_after_upload': False, 'quality': '2160p',
                  'download_limit_kib': 4096, 'max_active': 1, 'upgrade': False, 'local_max_file_gb': 4}
DEFAULT_SYSTEM = {'paused': True, 'poll_seconds': 60, 'user_active_quota': 5,
                  'index_interval': 21600, 'index_page_size': 100, 'index_max_dirs': INDEX_DIRECTORY_DEFAULT,
                  'missing_grace_hours': 168, 'auto_update': False, 'maintenance_start': 3,
                  'maintenance_end': 5, 'timezone': 'Asia/Shanghai'}
