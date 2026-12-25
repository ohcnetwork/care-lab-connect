"""Shared pieces of the operator and edge HTTP views."""

import base64
import hashlib
from functools import wraps

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from . import services
from .models import Device
from .operators import operator_scope, tenant


def operation(method, role):
    """One facility route: session and CSRF, then method, then role, in one transaction."""

    def decorate(view):
        @never_cache
        @api_view([method])
        @permission_classes([IsAuthenticated])
        @transaction.atomic
        @wraps(view)
        def handler(request, facility_id, **route):
            return view(request, operator_scope(request, facility_id, role), **route)

        handler.role = role
        return handler

    return decorate


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encoded(data):
    return base64.b64encode(bytes(data)).decode("ascii")


def validated(cls, request):
    serializer = cls(data=request.data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


def locked_device(facility, pk):
    return get_object_or_404(
        Device.objects.select_for_update(of=("self",), no_key=True).select_related(
            "gateway"
        ),
        pk=pk,
        gateway__tenant=tenant(),
        gateway__facility_id=facility,
    )


def audit_device(request, device, action, subject, **details):
    services.audit(
        device.gateway, action, subject, device=device, actor=request.user, **details
    )
