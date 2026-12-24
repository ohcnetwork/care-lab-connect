from django.urls import include, path

from . import dashboard_views, edge_views, operators
from . import setup_views as setup
from . import work_views as work

FACILITY = "v1/facilities/<uuid:facility_id>/"


def facility(route, view, name):
    return path(FACILITY + route, view, name=name)


urlpatterns = [
    *(
        path(
            f"v1/edge/{action}/",
            edge_views.edge,
            {"action": action},
            name=f"lc-edge-{action}",
        )
        for action in ["enroll", "config", *edge_views.EDGE_INPUTS]
    ),
    facility("dashboard/", dashboard_views.dashboard, "lc-dashboard"),
    facility("enroll/", setup.enroll, "lc-enroll"),
    facility("gateways/<uuid:pk>/rotate/", setup.rotate, "lc-rotate"),
    facility("gateways/<uuid:pk>/revoke/", setup.revoke, "lc-revoke"),
    facility("devices/", setup.register_device, "lc-devices"),
    facility("devices/<uuid:pk>/commission/", setup.commission, "lc-commission"),
    facility("devices/<uuid:pk>/activate/", setup.activate, "lc-activate"),
    facility("devices/<uuid:pk>/pause/", setup.pause, "lc-pause"),
    facility("devices/<uuid:pk>/connection/", setup.edit_connection, "lc-connection"),
    facility("devices/<uuid:pk>/ignore/", setup.ignore, "lc-ignore"),
    facility(
        "devices/<uuid:pk>/activities/preview/",
        setup.preview_activities,
        "lc-activity-preview",
    ),
    facility(
        "devices/<uuid:pk>/activities/", setup.approve_activities, "lc-activity-approve"
    ),
    facility("profiles/<slug:profile>/pause/", setup.pause_profile, "lc-profile-pause"),
    facility("activities/", setup.activities, "lc-activities"),
    facility("definitions/", setup.definitions, "lc-definitions"),
    facility("mappings/", setup.add_mapping, "lc-mappings"),
    facility("locations/", setup.locations, "lc-locations"),
    facility("order-locations/", setup.save_order_locations, "lc-order-locations"),
    facility("refresh/", work.refresh, "lc-refresh"),
    facility("assignments/<uuid:pk>/send/", work.send, "lc-send"),
    facility("assignments/<uuid:pk>/rerun/", work.rerun, "lc-rerun"),
    facility("exceptions/<uuid:pk>/resolve/", work.resolve, "lc-resolve"),
    facility("receipts/<uuid:pk>/raw/", work.raw, "lc-raw"),
    facility("receipts/<uuid:pk>/test-copy/", work.test_copy, "lc-test-copy"),
    path(FACILITY + "clinical/", include("standalone.clinical_urls")),
    path("v1/auth/", include(operators.auth_urlpatterns)),
]
