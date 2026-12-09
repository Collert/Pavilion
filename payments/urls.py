from django.urls import path

from . import pos_app, views

urlpatterns = [
    path("web-payment-window", views.web_payment, name="web-payment-window"),
    path("process-web-payment", views.process_web_payment, name="process-web-payment"),
    path("save-card", views.save_card, name="save-card"),
    path("pay/<str:link>", views.phone_pay, name="phone_pay"),
    path("pos-app/square-credentials", pos_app.square_credentials, name="pos_app_square_credentials"),
]