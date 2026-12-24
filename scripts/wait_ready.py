"""Wait until the registered CARE service responds on its loopback endpoint."""

import time
import urllib.error
import urllib.request

for _ in range(60):
    try:
        with urllib.request.urlopen("http://127.0.0.1:9000/ping/", timeout=2) as result:
            if result.status == 200:
                break
    except (urllib.error.URLError, TimeoutError, OSError):
        pass
    time.sleep(1)
else:
    raise SystemExit("CARE did not become ready. Check .standalone-demo/stock-api.log")
