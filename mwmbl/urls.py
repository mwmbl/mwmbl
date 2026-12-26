"""
URL configuration for app project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/4.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from debug_toolbar.toolbar import debug_toolbar_urls
from django.conf import settings
from django.contrib import admin
from django.urls import include, path, re_path
from django.views.generic import RedirectView

import mwmbl.crawler.app as crawler
from mwmbl.admin_views import (
    blacklist_status_view,
    dropped_pages_view,
    index_count_view,
    paying_users_view,
    provider_costs_view,
    search_traffic_view,
    worst_agreements_view,
)
from mwmbl.api import api as v1_api
from mwmbl.api import register_routers, v2_api
from mwmbl.search_setup import combined_ranker, ranker, tiny_index
from mwmbl.tinysearchengine import search
from mwmbl.views import memory_view

# Initialise the unified v1 API by registering all sub-routers with their runtime dependencies.
# This must be called before urlpatterns is evaluated.
register_routers(ranker=ranker, combined_ranker=combined_ranker, tiny_index=tiny_index)


def trigger_error(request):
    1 / 0


urlpatterns = [
    # Before admin.site.urls so the admin catch-all does not shadow it. Access is gated by
    # staff_member_required on the view, matching the rest of the admin.
    path("admin/blacklist-status/", blacklist_status_view, name="blacklist_status"),
    path("admin/search-traffic/", search_traffic_view, name="search_traffic"),
    path("admin/paying-users/", paying_users_view, name="paying_users"),
    path("admin/provider-costs/", provider_costs_view, name="provider_costs"),
    path("admin/index-count/", index_count_view, name="index_count"),
    path("admin/worst-agreements/", worst_agreements_view, name="worst_agreements"),
    path("admin/dropped-pages/", dropped_pages_view, name="dropped_pages"),
    path("admin/", admin.site.urls),
    path("accounts/", include("allauth.urls")),
    # The Django UI moved to the front end; keep old links working. Most requests here are
    # searches (/?q=...), so the query string has to survive the redirect.
    path("", RedirectView.as_view(url=settings.FRONTEND_URL, permanent=True, query_string=True)),
    re_path(r"^stats/?$", RedirectView.as_view(url=f"{settings.FRONTEND_URL}/stats", permanent=True)),
    re_path(
        r"^app/domain-submissions(/new)?/?$",
        RedirectView.as_view(url=f"{settings.FRONTEND_URL}/domain-submissions", permanent=True),
    ),
    # TODO: these are the old APIs, deprecated and to be removed once all clients have moved over
    path("search/", search.create_router(ranker, "0.1").urls),
    path("crawler/", crawler.create_router(ranker, version="0.1").urls),
    # Unified v1 API — search returns plain list; single docs page at /api/v1/docs
    path("api/v1/", v1_api.urls),
    # v2 API — search returns object with quota metadata; docs at /api/v2/docs
    path("api/v2/", v2_api.urls),
    # Redirects from old per-router docs URLs to the unified docs page
    path("api/v1/search/docs", RedirectView.as_view(url="/api/v1/docs", permanent=True)),
    path("api/v1/crawler/docs", RedirectView.as_view(url="/api/v1/docs", permanent=True)),
    path("api/v1/platform/docs", RedirectView.as_view(url="/api/v1/docs", permanent=True)),
    path("api/v1/evaluate/docs", RedirectView.as_view(url="/api/v1/docs", permanent=True)),
    path("debug/memory", memory_view, name="memory"),
    path("sentry-debug/", trigger_error),
] + debug_toolbar_urls()
