from django.urls import include, path
from . import studio_api, views

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("shoots/", views.shoots_list, name="shoots_list"),
    path("edits/", views.edits_dashboard, name="edits_dashboard"),
    path("opportunities/", views.game_opportunities, name="game_opportunities"),
    path("api/opportunities/sync/", views.sync_game_opportunities, name="sync_game_opportunities"),
    path("api/footage/shoots/", views.footage_feed, name="footage_feed"),
    path("api/footage/recommendations/", views.footage_recommendations, name="footage_recommendations"),
    path("api/footage/shoots/<int:shoot_id>/assign/", views.footage_assign_videographer, name="footage_assign_videographer"),
    path("api/shoots/client-names/sync/", views.sync_client_names, name="sync_client_names"),
    path("shoots/<int:shoot_id>/", views.shoot_detail, name="shoot_detail"),
    path("shoots/<int:shoot_id>/client-name/", views.edit_client_name, name="edit_client_name"),
    path("shoots/<int:shoot_id>/manual-send/", views.manual_send, name="manual_send"),
    path("shoots/<int:shoot_id>/queue/add/", views.add_queue_invite, name="add_queue_invite"),
    path("shoots/<int:shoot_id>/reorder-invites/", views.reorder_invites, name="reorder_invites"),
    path("invites/<int:invite_id>/test-accept/", views.simulate_accept, name="simulate_accept"),
    path("invites/<int:invite_id>/test-escalate/", views.simulate_escalate, name="simulate_escalate"),
    path("webhook/pipedrive/", views.pipedrive_webhook, name="pipedrive_webhook"),
    path("webhook/facebook/", views.facebook_webhook, name="facebook_webhook"),
    path("events/<int:event_id>/resolve/", views.resolve_attention_event, name="resolve_attention_event"),
    # Private JSON API for PuckPro Studio → Schedule (Bearer STUDIO_API_SECRET; see scheduler/studio_api.py).
    path("api/studio/v1/", include(studio_api.urlpatterns)),
    path("healthz", views.healthz, name="healthz"),
    path("internal/cron/<slug:task>/", views.internal_cron, name="internal_cron"),
]
