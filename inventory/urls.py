from django.urls import path

from . import reorder_views, views

urlpatterns = [
    path("inventory/", views.item_list, name="item_list"),
    path("inventory/new/", views.item_create, name="item_create"),
    path("inventory/alerts/email/", views.alerts_email, name="alerts_email"),
    path("inventory/<int:pk>/", views.item_detail, name="item_detail"),
    path("inventory/<int:pk>/edit/", views.item_update, name="item_update"),
    path("inventory/<int:pk>/remove/", views.item_remove, name="item_remove"),
    path("inventory/<int:pk>/receive/", views.lot_receive, name="lot_receive"),
    path("inventory/lots/<int:pk>/edit/", views.lot_update, name="lot_update"),
    path("inventory/lots/<int:pk>/use/", views.lot_use, name="lot_use"),
    path("inventory/<int:pk>/reorder/", reorder_views.reorder_create, name="reorder_create"),
    path("inventory/reorders/", reorder_views.reorder_list, name="reorder_list"),
    path("inventory/reorders/<int:pk>/receive/", reorder_views.reorder_receive, name="reorder_receive"),
]
