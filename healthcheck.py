import os
import sys
import urllib.request

url = os.getenv("HEALTHCHECK_URL", "http://127.0.0.1:8000/health")

try:
    with urllib.request.urlopen(url, timeout=5) as response:
        sys.exit(0 if response.status == 200 else 1)
except (OSError, urllib.error.URLError):
    sys.exit(1)
