#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/demo-env.sh"
cd "$LC_ROOT"
daemon() { python scripts/service.py start "$1" --exec "${@:2}"; }
case "${1:-}" in
  setup)
    uv venv --allow-existing -p 3.13.5 "$LC_ROOT/.standalone-venv"
    uv pip sync --require-hashes --python .standalone-venv/bin/python deploy/standalone/requirements.lock
    uv pip install --no-deps --python .standalone-venv/bin/python -e .
    lc_compose up -d --wait appdb
    app_env
    python -m django migrate --noinput
    ;;
  stock)
    bash deploy/standalone/provision-stock.sh
    (cd "$CARE_FE_SRC" && npm ci --no-fund --no-audit && REACT_CARE_API_URL= REACT_ENABLED_APPS= REACT_RECAPTCHA_SITE_KEY= npm run build)
    ;;
  seed)
    lc_compose up -d --wait stockdb stockredis
    stock_env
    daemon terminology python -m deploy.demo.terminology
    LC_SERVICE_CWD="$CARE_SRC" daemon stock-api python -m gunicorn config.wsgi:application --bind 127.0.0.1:9000 --workers 2 --threads 4 --timeout 50
    python scripts/wait_ready.py
    daemon stock-ui python -m deploy.demo.stock_ui
    python -m tests.standalone_acceptance.seed
    ;;
  service)
    if [[ ! -s "$LC_STATE/care-connection.env" ]]; then echo "Prepare the synthetic site first with make demo." >&2; exit 1; fi
    lc_compose up -d --wait appdb
    app_env
    python -m django migrate --noinput
    python -m django labconnect_operator operator --roles read review approve manage --password-stdin < "$LC_STATE/operator-password"
    python - <<'PY'
import json, os
from pathlib import Path
state = Path(os.environ["LC_STATE"])
(state/"operator.json").write_text(json.dumps({"username": "operator", "password": (state/"operator-password").read_text().strip(), "facility_id": os.environ["LABCONNECT_FACILITY_ID"]})+"\n")
PY
    daemon care-proxy python -m tests.standalone_acceptance.proxy
    daemon console python -m gunicorn lc_server.wsgi:application --bind "${LABCONNECT_BIND:-127.0.0.1}:3000" --workers 2 --threads 4 --timeout 45
    LABCONNECT_ORDER_LIST_SECONDS="${LABCONNECT_ORDER_LIST_SECONDS:-5}" daemon worker python -m django labconnect_worker
    ;;
  test|schema|acceptance|interactive)
    action="$1"
    app_env
    case "$action" in
      test)
        uv pip install --python "$LC_ROOT/.standalone-venv/bin/python" types-requests==2.33.0.20261030
        areas=(standalone lc_server labconnect/ledger.py deploy/standalone tests/standalone_acceptance scripts/standalone_*.py tests/test_standalone*.py)
        uvx --from ruff==0.14.14 ruff format --check "${areas[@]}"
        uvx --from ruff==0.14.14 ruff check "${areas[@]}"
        python scripts/standalone_openapi.py --check
        python -m django makemigrations --check --dry-run
        python -m django test tests --pattern='test_standalone*.py' --keepdb --noinput
        python -m unittest discover -s tests/protocol
        (cd agent && test -z "$(gofmt -l .)" && go vet ./... && go test -race -count=1 ./...)
        uv build --wheel --out-dir dist
        python scripts/standalone_wheel.py
        uvx --from mypy==1.19.1 mypy --python-executable "$(command -v python)" --ignore-missing-imports \
          --explicit-package-bases --follow-imports=skip --check-untyped-defs "${areas[@]}"
        ;;
      schema) python scripts/standalone_openapi.py --check ;;
      acceptance)
        python -m tests.standalone_acceptance.configure
        python -m tests.standalone_acceptance.enrollment
        python -m tests.standalone_acceptance.run
        LAB_UI_SCREENSHOTS="${LAB_UI_SCREENSHOTS:-$LC_STATE/screenshots}" uv run --no-project --python "$LC_ROOT/.standalone-venv/bin/python" --with playwright==1.56.0 python -m tests.standalone_acceptance.browser
        python -m tests.standalone_acceptance.second_site
        python scripts/standalone_restore_check.py
        python scripts/standalone_log_check.py
        ;;
      interactive) python -m tests.standalone_acceptance.run --interactive ;;
    esac
    ;;
  build-agent)
    export PATH="$LC_STATE/go/bin:$PATH"
    bash scripts/go-toolchain.sh
    bash deploy/agent/build.sh
    ;;
  stop|teardown)
    python3 scripts/service.py stop console worker care-proxy stock-ui stock-api terminology
    if [[ "$1" == teardown ]]; then
      lc_compose down --volumes
      [[ "$LC_STATE" == "$LC_ROOT/.standalone-demo" && ! -L "$LC_STATE" ]]
      rm -rf -- "$LC_STATE"
    else
      lc_compose stop
    fi
    ;;
  *) echo "Unknown action" >&2; exit 2 ;;
esac
