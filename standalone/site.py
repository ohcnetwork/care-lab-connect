"""This installation's CARE connection: the setup page's saved row first, then the env file."""

import base64
import os
import uuid
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.db import DatabaseError
from django.utils.crypto import salted_hmac


class SecretUnreadable(Exception):
    """The saved password was encrypted under a secret key this server no longer has."""


def _fernet():
    # Keys come from LABCONNECT_SECRET_KEY (and SECRET_KEY_FALLBACKS while rotating it), so a
    # copy of the database or its backups alone cannot sign in to CARE.
    secrets = [settings.SECRET_KEY, *getattr(settings, "SECRET_KEY_FALLBACKS", [])]
    return MultiFernet(
        [
            Fernet(
                base64.urlsafe_b64encode(
                    salted_hmac(
                        "labconnect.care-password", "", secret=s, algorithm="sha256"
                    ).digest()
                )
            )
            for s in secrets
        ]
    )


def seal(password):
    return _fernet().encrypt(password.encode()).decode()


def unseal(token):
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        raise SecretUnreadable(
            "The saved CARE password cannot be read with this server's secret key. Sign in to CARE on the Setup page to reconnect."
        ) from None


def saved():
    from .models import CareConnection

    try:
        return CareConnection.objects.filter(pk=1).first()
    except DatabaseError:  # before the first migration
        return None


def current():
    """Plain values for every reader; the password is read only by password()."""
    row = saved()
    if row:
        return {
            "api_url": row.api_url.rstrip("/"),
            "web_url": row.web_url.rstrip("/"),
            "facility_id": str(row.facility_id),
            "facility_name": row.facility_name,
            "username": row.username,
            "location_ids": list(row.location_ids),
            "encounter_ids": [],
            "version": row.updated_at.isoformat(),
            "source": "setup",
        }
    return {
        "api_url": os.environ.get("CARE_API_URL", "").rstrip("/"),
        "web_url": getattr(settings, "CARE_WEB_URL", "").rstrip("/"),
        "facility_id": getattr(settings, "LABCONNECT_FACILITY_ID", ""),
        "facility_name": getattr(settings, "LABCONNECT_FACILITY_NAME", "Laboratory"),
        "username": os.environ.get("CARE_SERVICE_USERNAME", ""),
        "location_ids": _env_ids("CARE_LOCATION_IDS"),
        "encounter_ids": _env_ids("CARE_ENCOUNTER_IDS"),
        "version": "env",
        "source": "env",
    }


def _env_ids(key):
    raw = os.environ.get(key, "")
    if path := os.environ.get(key + "_FILE"):
        raw = Path(path).read_text().strip()
    return [x.strip() for x in raw.split(",") if x.strip()]


def password():
    if row := saved():
        return unseal(row.password)
    if path := os.environ.get("CARE_SERVICE_PASSWORD_FILE"):
        return Path(path).read_text().rstrip("\r\n")
    return os.environ.get("CARE_SERVICE_PASSWORD", "")


def facility_id():
    """The configured CARE facility UUID, or None before setup."""
    try:
        return uuid.UUID(str(current()["facility_id"]))
    except ValueError:
        return None


def configured():
    """The console can open: a facility is chosen (CARE work also needs the account)."""
    return facility_id() is not None
