from django.urls import path

from itou.www.login import views


# https://docs.djangoproject.com/en/dev/topics/http/urls/#url-namespaces-and-included-urlconfs
app_name = "login"

urlpatterns = [
    path("existing", views.ExistingUserLoginView.as_view(), name="existing_user"),
    path("demo", views.demo_login_view, name="demo"),
]
