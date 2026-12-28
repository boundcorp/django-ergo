from django.urls import path

from ergonaut.apps.vault import views

urlpatterns = [
    path("", views.index, name="vault-index"),
    path("unlock/", views.unlock, name="vault-unlock"),
    path("lock/", views.lock_view, name="vault-lock"),
]
