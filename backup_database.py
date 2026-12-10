import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

root = Path(__file__).resolve().parent
source = Path(os.getenv('SQLITE_BACKUP_SOURCE', root / 'instance' / 'bomamanager.db'))
destination_directory = Path(os.getenv('BACKUP_DIRECTORY', root / 'backups'))

if not source.exists():
    raise SystemExit(f'Database not found: {source}')

destination_directory.mkdir(parents=True, exist_ok=True)
timestamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
destination = destination_directory / f'bomamanager-{timestamp}.db'
shutil.copy2(source, destination)
print(destination)
