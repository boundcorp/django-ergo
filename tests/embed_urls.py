from django.urls import include
from django.urls import path

urlpatterns = [path("embed/", include("django_ergo.embed.urls"))]
