from django.urls import path
from . import views

urlpatterns = [
    path("query/", views.analytics_query, name="analytics-query"),
    path("search/", views.analytics_search, name="analytics-search"),
    path("day-detail/", views.analytics_day_detail, name="analytics-day-detail"),
    path("backlog-at/", views.analytics_backlog_at, name="analytics-backlog-at"),
    path("plant-history/", views.analytics_plant_history, name="analytics-plant-history"),
    path("export/", views.analytics_export, name="analytics-export"),
    path("saved-views/", views.saved_views, name="analytics-saved-views"),
]
