import logging
import sys
import traceback

from django.apps import AppConfig
from django.core.signals import got_request_exception

log = logging.getLogger(__name__)


def log_failure(**kwargs):
    """Say where a page failed. The error's own text can name a patient, so it stays out."""
    kind, _, trace = sys.exc_info()
    if kind:
        frames = reversed(traceback.extract_tb(trace)[-6:])
        path = " from ".join(f"{f.filename}:{f.lineno}" for f in frames)
        log.error("A page failed: %s at %s", kind.__name__, path)


class StandaloneConfig(AppConfig):
    name = "standalone"
    verbose_name = "Lab Connect"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        got_request_exception.connect(log_failure)
