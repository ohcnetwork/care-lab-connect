# Synthetic lab only. Production starts the app/worker with its own environment.
export LC_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
export LC_STATE="$LC_ROOT/.standalone-demo"
export LC_DEMO_OWNER="$LC_STATE"
export CARE_SRC="${LC_UPSTREAM:-$LC_ROOT/../upstream}/care"
export CARE_FE_SRC="${LC_UPSTREAM:-$LC_ROOT/../upstream}/care_fe"
export LC_STOCK_CARE_URL=http://127.0.0.1:9000
export CARE_WEB_URL=http://localhost:3001
export LABCONNECT_URL=http://127.0.0.1:3000
export LABCONNECT_TENANT=labconnect-standalone-demo
export LABCONNECT_DEMO=true
umask 077
python3 "$LC_ROOT/deploy/standalone/demo_state.py" "$LC_STATE"
lc_compose() {
    LC_APP_DB_PASSWORD="$(cat "$LC_STATE/app-db")" LC_CARE_DB_PASSWORD="$(cat "$LC_STATE/care-db")" \
    docker compose --project-name "lcsa$(python3 -c 'import os,hashlib; print(hashlib.sha256(os.fsencode(os.environ["LC_ROOT"])).hexdigest()[:12])')" -f "$LC_ROOT/deploy/standalone/demo-compose.yaml" "$@"
}
stock_env() {
    export PATH="$LC_STATE/care-venv/bin:$PATH"
    export PYTHONPATH="$CARE_SRC:$LC_ROOT/deploy/standalone"
    export DJANGO_SETTINGS_MODULE=stock_settings ADDITIONAL_PLUGS='[]'
    export DATABASE_URL="postgresql://care:$(cat "$LC_STATE/care-db")@127.0.0.1:55441/care"
    export DJANGO_SECRET_KEY="$(cat "$LC_STATE/care-secret")"
    export REDIS_URL=redis://127.0.0.1:56390/0 CELERY_BROKER_URL=redis://127.0.0.1:56390/0
    export CARE_URL="$LC_STOCK_CARE_URL" CARE_API_URL="$LC_STOCK_CARE_URL"
    export BACKEND_DOMAIN=127.0.0.1:9000 CURRENT_DOMAIN=localhost:3001
    export AWS_EC2_METADATA_DISABLED=true ENABLE_PROMETHEUS_METRICS=False
    export SNOWSTORM_DEPLOYMENT_URL=http://127.0.0.1:9015/fhir
}
app_env() {
    export PATH="$LC_STATE/go/bin:$LC_ROOT/.standalone-venv/bin:$PATH"
    unset PYTHONPATH DATABASE_URL DJANGO_SECRET_KEY ADDITIONAL_PLUGS
    export DJANGO_SETTINGS_MODULE=lc_server.settings
    export LABCONNECT_DATABASE_URL="postgresql://labconnect:$(cat "$LC_STATE/app-db")@127.0.0.1:55440/labconnect"
    export LABCONNECT_SECRET_KEY="$(cat "$LC_STATE/app-secret")"
    if [[ -f "$LC_STATE/care-connection.env" ]]; then
        source "$LC_STATE/care-connection.env"
    fi
    export CARE_API_URL="http://127.0.0.1:19081"
    export LABCONNECT_FACILITY_ID="${CARE_FACILITY_ID:-00000000-0000-4000-8000-000000000001}"
}
