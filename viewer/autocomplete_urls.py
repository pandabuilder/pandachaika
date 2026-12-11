from django.urls import path

from viewer.views import complete

# Root-level (unnamespaced) autocomplete URLs shared by JalTextWidget, dal_alight,
# and the React pickers / image viewer.
urlpatterns = [
    path("archive-autocomplete/", complete.ArchiveAutocomplete.as_view(), name="archive-autocomplete"),
    path("archive-group-autocomplete/", complete.ArchiveGroupAutocomplete.as_view(), name="archive-group-autocomplete"),
    path(
        "archive-group-select-autocomplete/",
        complete.ArchiveGroupSelectAutocomplete.as_view(create_field="title"),
        name="archive-group-select-autocomplete",
    ),
    path(
        "gallery-match-group-autocomplete/",
        complete.GalleryMatchGroupAutocomplete.as_view(),
        name="gallery-match-group-autocomplete",
    ),
    path(
        "archive-select-simple-autocomplete/",
        complete.ArchiveSelectSimpleAutocomplete.as_view(),
        name="archive-select-simple-autocomplete",
    ),
    path(
        "archive-select-autocomplete/",
        complete.ArchiveSelectAutocomplete.as_view(),
        name="archive-select-autocomplete",
    ),
    path("gallery-autocomplete/", complete.GalleryAutocomplete.as_view(), name="gallery-autocomplete"),
    path("gallery-all-autocomplete/", complete.GalleryAllAutocomplete.as_view(), name="gallery-all-autocomplete"),
    path(
        "gallery-select-autocomplete/",
        complete.GallerySelectAutocomplete.as_view(),
        name="gallery-select-autocomplete",
    ),
    path("tag-autocomplete/", complete.TagAutocomplete.as_view(), name="tag-autocomplete"),
    path("tag-json-autocomplete/", complete.TagAutocompleteJson.as_view(), name="tag-json-autocomplete"),
    path("tag-pk-autocomplete/", complete.TagPkAutocomplete.as_view(), name="tag-pk-autocomplete"),
    path(
        "noncustomtag-autocomplete/",
        complete.NonCustomTagAutocomplete.as_view(),
        name="noncustomtag-autocomplete",
    ),
    path(
        "customtag-autocomplete/",
        complete.CustomTagAutocomplete.as_view(create_field="name"),
        name="customtag-autocomplete",
    ),
    path(
        "wanted-gallery-autocomplete/",
        complete.WantedGalleryAutocomplete.as_view(),
        name="wanted-gallery-autocomplete",
    ),
    path(
        "wanted-gallery-select-autocomplete/",
        complete.WantedGallerySelectAutocomplete.as_view(),
        name="wanted-gallery-select-autocomplete",
    ),
    path(
        "col-wanted-gallery-autocomplete/",
        complete.WantedGalleryColAutocomplete.as_view(),
        name="col-wanted-gallery-autocomplete",
    ),
    # Archive field autocompletes
    path("source-autocomplete/", complete.SourceAutocomplete.as_view(), name="source-autocomplete"),
    path("provider-autocomplete/", complete.ProviderAutocomplete.as_view(), name="provider-autocomplete"),
    path("provider-pk-autocomplete/", complete.ProviderPkAutocomplete.as_view(), name="provider-pk-autocomplete"),
    path("reason-autocomplete/", complete.ReasonAutocomplete.as_view(), name="reason-autocomplete"),
    path("uploader-autocomplete/", complete.UploaderAutocomplete.as_view(), name="uploader-autocomplete"),
    path("category-autocomplete/", complete.CategoryAutocomplete.as_view(), name="category-autocomplete"),
    path("category-pk-autocomplete/", complete.CategoryPkAutocomplete.as_view(), name="category-pk-autocomplete"),
    # Gallery field autocompletes
    path(
        "gallery-provider-autocomplete/",
        complete.GalleryProviderAutocomplete.as_view(),
        name="gallery-provider-autocomplete",
    ),
    path(
        "gallery-category-autocomplete/",
        complete.GalleryCategoryAutocomplete.as_view(),
        name="gallery-category-autocomplete",
    ),
    path(
        "gallery-uploader-autocomplete/",
        complete.GalleryUploaderAutocomplete.as_view(),
        name="gallery-uploader-autocomplete",
    ),
    path(
        "gallery-reason-autocomplete/",
        complete.GalleryReasonAutocomplete.as_view(),
        name="gallery-reason-autocomplete",
    ),
    path(
        "gallery-dl-type-autocomplete/",
        complete.GalleryDlTypeAutocomplete.as_view(),
        name="gallery-dl-type-autocomplete",
    ),
    # Explicit JSON aliases consumed by the React pickers / Archive Manager
    path(
        "gallery-category-json-autocomplete/",
        complete.GalleryCategoryJSONAutocomplete.as_view(),
        name="gallery-category-json-autocomplete",
    ),
    path(
        "gallery-provider-json-autocomplete/",
        complete.GalleryProviderJSONAutocomplete.as_view(),
        name="gallery-provider-json-autocomplete",
    ),
    path("source-json-autocomplete/", complete.SourceJSONAutocomplete.as_view(), name="source-json-autocomplete"),
    path("reason-json-autocomplete/", complete.ReasonJSONAutocomplete.as_view(), name="reason-json-autocomplete"),
    path("provider-json-autocomplete/", complete.ProviderJSONAutocomplete.as_view(), name="provider-json-autocomplete"),
    path("category-json-autocomplete/", complete.CategoryJSONAutocomplete.as_view(), name="category-json-autocomplete"),
    path(
        "archive-manager-reason-json-autocomplete/",
        complete.ArchiveManageEntryMarkReasonJSONAutocomplete.as_view(),
        name="archive-manager-reason-json-autocomplete",
    ),
    path(
        "archive-manager-reason-autocomplete/",
        complete.ArchiveManageEntryMarkReasonAutocomplete.as_view(),
        name="archive-manager-reason-autocomplete",
    ),
]
