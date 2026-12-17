from django.urls import path

from django_ergo.embed import views

app_name = "ergo_embed"

urlpatterns = [
    path("conversations/", views.create, name="create"),
    path("conversations/<uuid:conversation_id>/turns/", views.submit, name="submit"),
    path("conversations/<uuid:conversation_id>/turns/list/", views.turns, name="turns"),
    path(
        "conversations/<uuid:conversation_id>/turns/<uuid:turn_id>/",
        views.status,
        name="status",
    ),
    path(
        "conversations/<uuid:conversation_id>/turns/<uuid:turn_id>/stop/",
        views.stop,
        name="stop",
    ),
    path(
        "conversations/<uuid:conversation_id>/history/", views.history, name="history"
    ),
]
