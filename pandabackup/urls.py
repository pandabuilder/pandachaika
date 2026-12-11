from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import URLPattern, URLResolver, include, path

admin.autodiscover()

urlpatterns: list[URLPattern | URLResolver] = [
    path(f"{settings.MAIN_URL}admin/", admin.site.urls),
    path(settings.MAIN_URL, include("viewer.autocomplete_urls")),
]

if settings.DEBUG:
    try:
        import debug_toolbar

        urlpatterns += [
            path(f"{settings.MAIN_URL}__debug__/", include(debug_toolbar.urls)),
        ]
        urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
        urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    except ImportError:
        pass


urlpatterns += [
    path(settings.MAIN_URL, include("viewer.urls")),
]
