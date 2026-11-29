from django.urls import path

from . import views

urlpatterns = [
    path("orders/<int:order_id>/checkout/", views.checkout, name="checkout"),
    path("receipts/<int:pk>/", views.receipt, name="receipt"),
]
