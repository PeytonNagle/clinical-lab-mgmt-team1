from django.urls import path

from . import portal_views, views

urlpatterns = [
    path("patients/", views.patient_list, name="patient_list"),
    path("patients/new/", views.patient_create, name="patient_create"),
    path("patients/<int:pk>/", views.patient_detail, name="patient_detail"),
    path("patients/<int:pk>/edit/", views.patient_update, name="patient_update"),
    path("patients/<int:pk>/remove/", views.patient_remove, name="patient_remove"),
    path("orders/", views.order_list, name="order_list"),
    path("orders/new/", views.order_create, name="order_create"),
    path("orders/<int:pk>/", views.order_detail, name="order_detail"),
    path("orders/<int:pk>/validate/", views.order_validate, name="order_validate"),
    path("results/upload/", views.result_upload, name="result_upload"),
    path("results/validate/", views.validation_queue, name="validation_queue"),
    path("samples/<int:pk>/label/", views.sample_label, name="sample_label"),
    path("samples/<int:pk>/print/", views.sample_print, name="sample_print"),
    path("samples/<int:pk>/reprint/", views.sample_reprint, name="sample_reprint"),
    path("lab/collect/", views.collector_dashboard, name="collector_dashboard"),
    path("lab/collect/<int:order_id>/", views.collect_sample, name="collect_sample"),
    path("lab/collect/samples/<int:pk>/supplies/", views.supply_check, name="supply_check"),
    path("portal/", portal_views.portal, name="portal"),
    path("patients/<int:pk>/portal-login/", portal_views.create_portal_login, name="create_portal_login"),
]
