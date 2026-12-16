from django.contrib.auth import views as auth
from django.urls import include, path

from desk import health
from desk.throttle import ThrottledAuthenticationForm

urlpatterns = [
    path("health/live", health.live, name="health_live"),
    path("health/ready", health.ready, name="health_ready"),
    path("accounts/login/", auth.LoginView.as_view(authentication_form=ThrottledAuthenticationForm), name="login"),
    path("accounts/logout/", auth.LogoutView.as_view(), name="logout"),
    path("", include("desk.urls")),
]

