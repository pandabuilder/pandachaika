import json
import os
from datetime import datetime, timedelta
from typing import Any, cast
from collections.abc import Iterable

from django import forms
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import TemporaryUploadedFile
from django.forms.models import (
    BaseModelFormSet,
    modelformset_factory,
    ModelChoiceField,
    ModelForm,
    inlineformset_factory,
    BaseInlineFormSet,
)
from django.forms.utils import ErrorList
from django.utils.html import format_html
from django.utils.encoding import force_str
from django.forms.utils import flatatt
from django.conf import settings
from django.utils import timezone as django_tz


from dal import autocomplete

from core.base.utilities import available_filename
from viewer.models import (
    AutoUpdaterSchedule,
    AutoWantedSource,
    AdminReportSubscription,
    Archive,
    Gallery,
    Profile,
    UserLongLivedToken,
    WantedGallery,
    ArchiveGroup,
    ArchiveGroupEntry,
    ArchiveTag,
    Tag,
    ArchiveManageEntry,
    GalleryMatchGroup,
    GalleryMatchGroupEntry,
    MonitoredLink,
    Provider,
    ReleaseSeries,
)
from viewer.models.user import COVER_VIEW_DEFAULT_PER_PAGE, COVER_VIEW_MAX_PER_PAGE

from dal.widgets import WidgetMixin

from django.utils.translation import gettext_lazy

crawler_settings = settings.CRAWLER_SETTINGS


class JalTextWidget(WidgetMixin, forms.TextInput):

    class Media:
        js = ("js/vendor/jal.js",)

    autocomplete_function = "jal"

    def __init__(self, url=None, forward=None, attrs=None, *args, **kwargs):
        forms.TextInput.__init__(self, *args, **kwargs)

        WidgetMixin.__init__(self, url=url, forward=forward)

        self.attrs.update(attrs or {})

    def render(self, name, value, attrs=None, renderer=None, **kwargs):
        """Proxy Django's TextInput.render()"""
        attrs = attrs or {}
        # format_html escapes every interpolated value (the current value usually comes straight from
        # the query string), flatatt already returns safely escaped attributes.
        return format_html(
            '<input id="{}" {} type="search" name="{}" value="{}" />',
            attrs.get("id", ""),
            flatatt(self.build_attrs(attrs)),
            name,
            force_str("" if value is None else value),
        )

    def build_attrs(self, *args: Any, **kwargs: Any):

        attrs = {
            "data-autocomplete-choice-selector": "[data-value]",
            "data-widget-bootstrap": "text",
            "data-autocomplete-url": self.url,
            "placeholder": gettext_lazy("type some text to search in this autocomplete"),
            "autocomplete": "off",
        }

        attrs.update(self.attrs)
        attrs.setdefault("autocomplete", "off")

        if "class" not in attrs.keys():
            attrs["class"] = ""
        attrs["class"] += " autocomplete-light-text-widget autocomplete vTextField"

        return attrs


class MatchesModelChoiceField(ModelChoiceField):
    def label_from_instance(self, obj: Gallery) -> str:
        first_artist_tag = Tag.objects.first_artist_tag(gallery=obj.id)
        tag_name = ""
        if first_artist_tag:
            tag_name = first_artist_tag.name
        return "{} >> {} >> {} >> {} >> {} >> {}".format(
            tag_name, obj.pk, obj.title, obj.provider, obj.filecount, obj.filesize
        )


class ArchiveGroupSearchForm(forms.Form):

    title = forms.CharField(
        required=False,
        widget=JalTextWidget(
            url="archive-group-autocomplete",
            attrs={
                "class": "form-control",
                "aria-label": "title",
                "placeholder": "Title, mouse click on autocomplete opens it",
                "data-autocomplete-minimum-characters": 3,
                "data-autocomplete-xhr-wait": 50,
                "data-autocomplete-auto-hilight-first": 0,
                "data-autocomplete-bind-mouse-down": 0,
            },
        ),
    )


class ArchiveSearchForm(forms.Form):

    title = forms.CharField(
        required=False,
        widget=JalTextWidget(
            url="archive-autocomplete",
            attrs={
                "class": "form-control",
                "aria-label": "title",
                "placeholder": "Title or Japanese title, mouse click on autocomplete opens it",
                "data-autocomplete-minimum-characters": 3,
                "data-autocomplete-xhr-wait": 50,
                "data-autocomplete-auto-hilight-first": 0,
                "data-autocomplete-bind-mouse-down": 0,
            },
        ),
    )

    tags = forms.CharField(
        required=False,
        widget=JalTextWidget(
            url="tag-autocomplete",
            attrs={
                "class": "form-control",
                "aria-label": "tags",
                "placeholder": "Comma separated tags. - to exclude, ^ for exact matching."
                " End a term with : to match scope only",
                "data-autocomplete-minimum-characters": 3,
            },
        ),
    )

    # For some reason, some search requests include this NULL character, remove it here.
    def clean_title(self):
        data = self.cleaned_data["title"]
        return data.replace("\x00", "")


class ArchiveSearchSimpleForm(forms.Form):

    filecount_from = forms.IntegerField(
        required=False,
        label="Images",
        widget=forms.NumberInput(attrs={"class": "form-control number-input mr-sm-1", "placeholder": "from"}),
    )
    filecount_to = forms.IntegerField(
        required=False,
        label="",
        widget=forms.NumberInput(attrs={"class": "form-control number-input mr-sm-1", "placeholder": "to"}),
    )
    # Search by rating: is it really necessary?
    # rating_from = forms.IntegerField(
    #     required=False,
    #     label='Rating',
    #     min_value=0,
    #     widget=forms.NumberInput(attrs={'class': 'form-control number-input', 'placeholder': 'from', 'size': 3})
    # )
    # rating_to = forms.IntegerField(
    #     required=False,
    #     label='',
    #     min_value=0,
    #     widget=forms.NumberInput(attrs={'class': 'form-control number-input', 'placeholder': 'to', 'size': 3})
    # )
    posted_from = forms.DateTimeField(
        required=False,
        label="Posted",
        widget=forms.DateInput(
            attrs={"class": "form-control mr-sm-1", "placeholder": "from", "type": "date", "size": 9}
        ),
        input_formats=["%Y-%m-%d"],
    )
    posted_to = forms.DateTimeField(
        required=False,
        label="",
        widget=forms.DateInput(attrs={"class": "form-control mr-sm-1", "placeholder": "to", "type": "date", "size": 9}),
        input_formats=["%Y-%m-%d"],
    )
    source_type = forms.CharField(
        required=False,
        label="Source",
        widget=JalTextWidget(
            url="source-autocomplete",
            attrs={
                "class": "form-control mr-sm-1",
                "placeholder": "",
                "data-autocomplete-minimum-characters": 0,
                "size": 10,
            },
        ),
    )

    reason = forms.CharField(
        required=False,
        label="Reason",
        widget=JalTextWidget(
            url="reason-autocomplete",
            attrs={
                "class": "form-control mr-sm-1",
                "placeholder": "",
                "data-autocomplete-minimum-characters": 0,
                "size": 10,
            },
        ),
    )

    uploader = forms.CharField(
        required=False,
        label="Uploader",
        widget=JalTextWidget(
            url="uploader-autocomplete",
            attrs={
                "class": "form-control mr-sm-1",
                "placeholder": "",
                "data-autocomplete-minimum-characters": 3,
                "size": 10,
            },
        ),
    )

    category = forms.CharField(
        required=False,
        label="Category",
        widget=JalTextWidget(
            url="category-autocomplete",
            attrs={
                "class": "form-control",
                "placeholder": "",
                "data-autocomplete-minimum-characters": 0,
                "size": 10,
            },
        ),
    )

    filesize_from = forms.IntegerField(
        required=False,
        label="Size",
        widget=forms.NumberInput(attrs={"class": "form-control mr-sm-1", "placeholder": "from"}),
    )
    filesize_to = forms.IntegerField(
        required=False, label="", widget=forms.NumberInput(attrs={"class": "form-control mr-sm-1", "placeholder": "to"})
    )


class ArchiveManageSearchSimpleForm(forms.Form):

    filecount_from = forms.IntegerField(
        required=False,
        label="Images",
        widget=forms.NumberInput(attrs={"class": "form-control number-input mr-sm-1", "placeholder": "from"}),
    )
    filecount_to = forms.IntegerField(
        required=False,
        label="",
        widget=forms.NumberInput(attrs={"class": "form-control number-input mr-sm-1", "placeholder": "to"}),
    )
    created_from = forms.DateTimeField(
        required=False,
        label="Created",
        widget=forms.DateInput(
            attrs={"class": "form-control mr-sm-1", "placeholder": "from", "type": "date", "size": 9}
        ),
        input_formats=["%Y-%m-%d"],
    )
    created_to = forms.DateTimeField(
        required=False,
        label="",
        widget=forms.DateInput(attrs={"class": "form-control mr-sm-1", "placeholder": "to", "type": "date", "size": 9}),
        input_formats=["%Y-%m-%d"],
    )
    source_type = forms.CharField(
        required=False,
        label="",
        widget=JalTextWidget(
            url="source-autocomplete",
            attrs={
                "class": "form-control mr-sm-1",
                "placeholder": "Source",
                "data-autocomplete-minimum-characters": 0,
                "size": 12,
            },
        ),
    )

    reason = forms.CharField(
        required=False,
        label="",
        widget=JalTextWidget(
            url="reason-autocomplete",
            attrs={
                "class": "form-control mr-sm-1",
                "placeholder": "Reason",
                "data-autocomplete-minimum-characters": 0,
                "size": 12,
            },
        ),
    )

    category = forms.CharField(
        required=False,
        label="",
        widget=JalTextWidget(
            url="category-autocomplete",
            attrs={
                "class": "form-control",
                "placeholder": "Category",
                "data-autocomplete-minimum-characters": 0,
                "size": 12,
            },
        ),
    )

    provider = forms.CharField(
        required=False,
        label="",
        widget=JalTextWidget(
            url="provider-autocomplete",
            attrs={
                "class": "form-control",
                "placeholder": "Provider",
                "data-autocomplete-minimum-characters": 0,
                "size": 12,
            },
        ),
    )

    gallery__status = forms.ChoiceField(
        choices=[(0, "--------"), *Gallery.StatusChoices.choices],
        required=False,
        label="Gallery Status",
        widget=forms.widgets.Select(attrs={"class": "form-control"}),
    )

    extra_files = forms.CharField(
        required=False,
        label="Extra files",
        widget=forms.widgets.TextInput(attrs={"class": "form-control"}),
    )


class DivErrorList(ErrorList):

    template_name = "viewer/forms/errors_as_div.html"


class ArchiveGroupSelectForm(forms.Form):

    archive_group = forms.ModelMultipleChoiceField(
        required=False,
        queryset=ArchiveGroup.objects.none(),
        widget=autocomplete.ModelAlightMultiple(
            url="archive-group-select-autocomplete",
            attrs={"size": 1, "data-placeholder": "Group name", "class": "form-control"},
        ),
    )


class DownloadHistoryForm(forms.Form):
    STATUS_CHOICES = [
        ("all", "All"),
        ("in_progress", "In Progress (Queued & Downloading)"),
        ("queued", "Queued"),
        ("downloading", "Downloading"),
        ("finished", "Finished"),
        ("failed", "Failed"),
        ("cancelled", "Cancelled"),
    ]

    SORT_CHOICES = [
        ("create_date", "Date"),
        ("total_size", "Size"),
        ("progress", "Progress"),
        ("status", "Status"),
    ]

    DIRECTION_CHOICES = [
        ("desc", "Descending"),
        ("asc", "Ascending"),
    ]

    name = forms.CharField(
        required=False,
        label="URL",
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Search by URL"}),
    )

    title = forms.CharField(
        required=False,
        label="Title",
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Search by Title"}),
    )

    method = forms.CharField(
        required=False,
        label="Method",
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Search by method"}),
    )

    provider = forms.CharField(
        required=False,
        label="Provider",
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Search by provider"}),
    )

    status = forms.ChoiceField(
        choices=STATUS_CHOICES,
        required=False,
        initial="in_progress",
        label="Status",
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    create_date_from = forms.DateField(
        required=False,
        label="Date From",
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}),
    )

    create_date_to = forms.DateField(
        required=False,
        label="Date To",
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}),
    )

    sort_by = forms.ChoiceField(
        choices=SORT_CHOICES,
        required=False,
        initial="create_date",
        label="Sort By",
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    direction = forms.ChoiceField(
        choices=DIRECTION_CHOICES,
        required=False,
        initial="desc",
        label="Direction",
        widget=forms.Select(attrs={"class": "form-select"}),
    )


class GallerySearchForm(forms.Form):

    title = forms.CharField(
        required=False,
        widget=JalTextWidget(
            url="gallery-autocomplete",
            attrs={
                "class": "form-control",
                "placeholder": "Title, Japanese title or ex gallery ID, mouse click on autocomplete opens it",
                "data-autocomplete-minimum-characters": 3,
                "data-autocomplete-xhr-wait": 50,
                "data-autocomplete-auto-hilight-first": 0,
                "data-autocomplete-bind-mouse-down": 0,
            },
        ),
    )

    tags = forms.CharField(
        required=False,
        widget=JalTextWidget(
            url="tag-autocomplete",
            attrs={
                "class": "form-control",
                "placeholder": "Comma separated tags. - to exclude, ^ for exact matching."
                " End a term with : to match scope only",
                "data-autocomplete-minimum-characters": 3,
            },
        ),
    )

    def __init__(self, *args, **kwargs):
        form_name = kwargs.pop("form_name", None)
        super().__init__(*args, **kwargs)
        if form_name:
            for field_name, field in self.fields.items():
                # Add a 'data-custom' attribute to every field
                field.widget.attrs.update({'form': form_name})


class GallerySearchSimpleForm(forms.Form):

    filecount_from = forms.IntegerField(
        required=False,
        label="Images",
        widget=forms.NumberInput(attrs={"class": "form-control number-input mr-sm-1", "placeholder": "from"}),
    )
    filecount_to = forms.IntegerField(
        required=False,
        label="",
        widget=forms.NumberInput(attrs={"class": "form-control number-input mr-sm-1", "placeholder": "to"}),
    )
    posted_from = forms.DateTimeField(
        required=False,
        label="Posted",
        widget=forms.DateInput(
            attrs={"class": "form-control mr-sm-1", "placeholder": "from", "type": "date", "size": 9}
        ),
        input_formats=["%Y-%m-%d"],
    )
    posted_to = forms.DateTimeField(
        required=False,
        label="",
        widget=forms.DateInput(attrs={"class": "form-control mr-sm-1", "placeholder": "to", "type": "date", "size": 9}),
        input_formats=["%Y-%m-%d"],
    )
    provider = forms.CharField(
        required=False,
        label="Source",
        widget=JalTextWidget(
            url="gallery-provider-autocomplete",
            attrs={
                "class": "form-control mr-sm-1",
                "placeholder": "panda, etc.",
                "data-autocomplete-minimum-characters": 0,
                "size": 10,
            },
        ),
    )

    reason = forms.CharField(
        required=False,
        label="Reason",
        widget=JalTextWidget(
            url="gallery-reason-autocomplete",
            attrs={
                "class": "form-control mr-sm-1",
                "placeholder": "wani, etc.",
                "data-autocomplete-minimum-characters": 0,
                "size": 10,
            },
        ),
    )

    dl_type = forms.CharField(
        required=False,
        label="DL Type",
        widget=JalTextWidget(
            url="gallery-dl-type-autocomplete",
            attrs={
                "class": "form-control mr-sm-1",
                "placeholder": "manual, etc.",
                "data-autocomplete-minimum-characters": 0,
                "size": 10,
            },
        ),
    )

    uploader = forms.CharField(
        required=False,
        label="Uploader",
        widget=JalTextWidget(
            url="gallery-uploader-autocomplete",
            attrs={
                "class": "form-control mr-sm-1",
                "placeholder": "",
                "data-autocomplete-minimum-characters": 3,
                "size": 10,
            },
        ),
    )

    category = forms.CharField(
        required=False,
        label="Category",
        widget=JalTextWidget(
            url="gallery-category-autocomplete",
            attrs={
                "class": "form-control",
                "placeholder": "",
                "data-autocomplete-minimum-characters": 0,
                "size": 10,
            },
        ),
    )

    filesize_from = forms.IntegerField(
        required=False,
        label="Size",
        widget=forms.NumberInput(attrs={"class": "form-control mr-sm-1", "placeholder": "from"}),
    )
    filesize_to = forms.IntegerField(
        required=False, label="", widget=forms.NumberInput(attrs={"class": "form-control mr-sm-1", "placeholder": "to"})
    )

    comment = forms.CharField(
        required=False,
        label="Comment",
        widget=forms.widgets.TextInput(attrs={"class": "form-control"}),
    )

    empty_comment = forms.BooleanField(
        initial=False,
        required=False,
        help_text="Match empty comment",
        widget=forms.widgets.CheckboxInput(attrs={"class": "form-check-input"})
    )

    tags_or = forms.BooleanField(
        initial=False,
        required=False,
        label="Join Tags with OR",
        help_text="By default, joins with AND",
        widget=forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    status = forms.ChoiceField(
        choices=[(0, "--------"), *Gallery.StatusChoices.choices],
        required=False,
        label="Status",
        widget=forms.widgets.Select(attrs={"class": "form-control"}),
    )


class WantedGallerySearchForm(forms.Form):

    title = forms.CharField(
        required=False,
        widget=JalTextWidget(
            url="wanted-gallery-autocomplete",
            attrs={
                "class": "form-control",
                "placeholder": "Title, Japanese title or search title, mouse click on autocomplete opens it",
                "data-autocomplete-minimum-characters": 3,
                "data-autocomplete-xhr-wait": 50,
                "data-autocomplete-auto-hilight-first": 0,
                "data-autocomplete-bind-mouse-down": 0,
            },
        ),
    )

    tags = forms.CharField(
        required=False,
        widget=JalTextWidget(
            url="tag-autocomplete",
            attrs={
                "class": "form-control",
                "placeholder": "Comma separated tags. - to exclude, ^ for exact matching."
                " End a term with : to match scope only",
                "data-autocomplete-minimum-characters": 3,
            },
        ),
    )


class EmptyChoiceField(forms.ChoiceField):
    def __init__(
        self,
        choices=(),
        empty_label=None,
        required=True,
        widget=None,
        label=None,
        initial=None,
        help_text=None,
        *args,
        **kwargs,
    ):

        # prepend an empty label if it exists (and field is not required!)
        if not required and empty_label is not None:
            choices = tuple([("", empty_label)] + list(choices))

        super(EmptyChoiceField, self).__init__(
            choices=choices,
            required=required,
            widget=widget,
            label=label,
            initial=initial,
            help_text=help_text,
            *args,
            **kwargs,
        )


class ArchiveManageEntrySimpleForm(forms.Form):

    mark_reason = forms.CharField(
        required=False,
        label="Reason",
        widget=forms.widgets.TextInput(attrs={"class": "form-control"}),
    )

    mark_comment = forms.CharField(
        required=False,
        label="Comment",
        widget=forms.widgets.TextInput(attrs={"class": "form-control"}),
    )

    origin = EmptyChoiceField(
        choices=ArchiveManageEntry.ORIGIN_CHOICES,
        required=False,
        empty_label="",
        widget=forms.widgets.Select(attrs={"class": "form-control"}),
    )

    mark_extra = forms.CharField(
        required=False,
        label="Extra",
        widget=forms.widgets.TextInput(attrs={"class": "form-control"}),
    )

    priority_from = forms.IntegerField(
        required=False,
        label="Priority",
        widget=forms.NumberInput(attrs={"class": "form-control mr-sm-1", "placeholder": "from", "size": 9}),
    )
    priority_to = forms.IntegerField(
        required=False,
        label="",
        widget=forms.NumberInput(attrs={"class": "form-control mr-sm-1", "placeholder": "to", "size": 9}),
    )


class ArchiveExtraFileSimpleForm(forms.Form):

    extra_file_name = forms.CharField(
        required=False,
        label="Name",
        widget=forms.widgets.TextInput(attrs={"class": "form-control"}),
    )

    extra_file_type = forms.CharField(
        required=False,
        label="Type",
        widget=forms.widgets.TextInput(attrs={"class": "form-control"}),
    )

    extra_file_size_from = forms.IntegerField(
        required=False,
        label="Size",
        widget=forms.NumberInput(attrs={"class": "form-control mr-sm-1", "placeholder": "from", "size": 9}),
    )
    extra_file_size_to = forms.IntegerField(
        required=False,
        label="",
        widget=forms.NumberInput(attrs={"class": "form-control mr-sm-1", "placeholder": "to", "size": 9}),
    )


class Html5DateInput(forms.DateInput):
    input_type = "date"


class WantedGalleryCreateOrEditForm(ModelForm):

    class Meta:
        model = WantedGallery
        fields = [
            "title",
            "title_jpn",
            "search_title",
            "regexp_search_title",
            "regexp_search_title_icase",
            "unwanted_title",
            "regexp_unwanted_title",
            "regexp_unwanted_title_icase",
            "wanted_tags",
            "unwanted_tags",
            "wanted_providers",
            "unwanted_providers",
            "wanted_tags_exclusive_scope",
            "exclusive_scope_name",
            "wanted_tags_accept_if_none_scope",
            "category",
            "categories",
            "wanted_page_count_lower",
            "wanted_page_count_upper",
            "match_expression",
            "add_to_archive_group",
            "release_date",
            "wait_for_time",
            "backlog_url_query",
            "should_search",
            "keep_searching",
            "reason",
            "book_type",
            "publisher",
            "page_count",
            "restricted_to_links",
        ]
        help_texts = {
            "title": "Informative only",
            "title_jpn": "Informative only",
            "search_title": "Text in Gallery title to match",
            "regexp_search_title": "Use Search Title as a regexp match",
            "regexp_search_title_icase": "Case-insensitive use of regexp Search Title",
            "unwanted_title": "Text in Gallery title to exclude",
            "regexp_unwanted_title": "Use Unwanted Title as a regexp match",
            "regexp_unwanted_title_icase": "Case-insensitive use of regexp Unwanted Title",
            "wanted_tags": "Tags in Gallery that must exist (AND logic)",
            "unwanted_tags": "Tags in Gallery that must not exist (OR logic)",
            "wanted_tags_exclusive_scope": "Do not accept Galleries that have "
            "more than 1 tag in the same wanted tag scope",
            "exclusive_scope_name": "Exclusive scope filter is restringed to an specific scope",
            "wanted_tags_accept_if_none_scope": "Scope from wanted tags that is either present"
            " with the tag names or not at all",
            "category": "Category in Gallery to match",
            "categories": "Category in Gallery to match (OR logic)",
            "wanted_page_count_lower": "Gallery must have more or equal than this value (0 is ignored)",
            "wanted_page_count_upper": "Gallery must have less or equal than this value (0 is ignored)",
            "match_expression": "Expression to match against the gallery (ElasticSearch syntax). "
                                "Default fields: title, title_jpn, tags.full. Available fields: gid, title, title_jpn, tags.full, tags.name, tags.scope, size, image_count, posted_date, provider, reason, category, rating, expunged, disowned, uploader, source_url",
            "add_to_archive_group": "ArchiveGroup to add the resulting Archive if found",
            "wanted_providers": "Limit the provider to match (panda, fakku, etc). Default is search in all providers",
            "unwanted_providers": "Exclude galleries from these providers (panda, fakku, etc)",
            "wait_for_time": "Time after gallery is posted to wait for it to be considered, in timedelta format."
            " Useful if waiting for unwanted tags",
            "backlog_url_query": (
                "String that will be used when triggering Backlog searches. It will be HTML quoted internally. "
                "If empty, Search Title is used instead, unless it's a regexp"
            ),
            "release_date": "This Gallery will only be searched when the current date is higher than this value",
            "should_search": "Enable searching for this Gallery",
            "keep_searching": "Keep searching for this Gallery after one successful match",
            "reason": "Informative only",
            "book_type": "Informative only",
            "publisher": "Informative only",
            "page_count": "Informative only",
            "restricted_to_links": "Only allow matching against specified MonitoredLinks",
        }
        widgets = {
            "title": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "title_jpn": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "search_title": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "regexp_search_title": forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
            "regexp_search_title_icase": forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
            "unwanted_title": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "regexp_unwanted_title": forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
            "regexp_unwanted_title_icase": forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
            "wanted_tags": autocomplete.ModelAlightMultiple(
                url="tag-pk-autocomplete",
                attrs={"data-placeholder": "Tag name", "class": "form-control", "data-width": "100%"},
            ),
            "unwanted_tags": autocomplete.ModelAlightMultiple(
                url="tag-pk-autocomplete",
                attrs={"data-placeholder": "Tag name", "class": "form-control", "data-width": "100%"},
            ),
            "wanted_tags_exclusive_scope": forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
            "exclusive_scope_name": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "wanted_tags_accept_if_none_scope": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "category": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "categories": autocomplete.ModelAlightMultiple(
                url="category-pk-autocomplete",
                attrs={"data-placeholder": "Category", "class": "form-control", "data-width": "100%"},
            ),
            "wanted_page_count_lower": forms.widgets.NumberInput(attrs={"min": 0, "class": "form-control"}),
            "wanted_page_count_upper": forms.widgets.NumberInput(attrs={"min": 0, "class": "form-control"}),
            "match_expression": forms.widgets.Textarea(attrs={"class": "form-control"}),
            "wanted_providers": autocomplete.ModelAlightMultiple(
                url="provider-pk-autocomplete",
                attrs={"data-placeholder": "Provider name", "class": "form-control", "data-width": "100%"},
            ),
            "unwanted_providers": autocomplete.ModelAlightMultiple(
                url="provider-pk-autocomplete",
                attrs={"data-placeholder": "Provider name", "class": "form-control", "data-width": "100%"},
            ),
            "wait_for_time": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "backlog_url_query": forms.widgets.Textarea(attrs={"class": "form-control"}),
            "release_date": Html5DateInput(attrs={"class": "form-control"}),
            "should_search": forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
            "keep_searching": forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
            "reason": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "book_type": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "publisher": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "page_count": forms.widgets.NumberInput(attrs={"min": 0, "class": "form-control"}),
            "add_to_archive_group": autocomplete.ModelAlight(
                url="archive-group-select-autocomplete",
                attrs={"size": 1, "data-placeholder": "Archive Group", "class": "form-control"},
            ),
            "restricted_to_links": forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
        }


class WantedGalleryCommand(forms.ModelForm):
    field_order = [
        "artist_or_group_tag",
        "wanted_publisher",
        "categories",
        "wanted_providers",
    ]

    artist_or_group_tag = forms.CharField(
        required=True,
        widget=forms.widgets.TextInput(attrs={"class": "form-control","data-width": "100%"}),
        help_text="Must use the full syntax, for either a artist or a group. It will be created if it doesn't exist."
    )

    wanted_publisher = forms.CharField(
        required=True,
        widget=forms.widgets.TextInput(attrs={"class": "form-control", "data-width": "100%"}),
    )

    class Meta:
        model = WantedGallery
        fields = [
            'categories',
            'wanted_providers',
        ]

        widgets = {
            "categories": autocomplete.ModelAlightMultiple(
                url="category-pk-autocomplete",
                attrs={"data-placeholder": "Category", "class": "form-control", "data-width": "100%"},
            ),
            "wanted_providers": autocomplete.ModelAlightMultiple(
                url="provider-pk-autocomplete",
                attrs={"data-placeholder": "Provider name", "class": "form-control", "data-width": "100%"},
            ),
        }


class ArchiveGroupCreateOrEditForm(ModelForm):
    default_view = forms.ChoiceField(
        required=False,
        choices=(
            ("grid", "Grid (cover cards)"),
            ("list", "List (compact table)"),
            ("extended", "Extended (list with tags & full metadata)"),
        ),
        initial="grid",
        widget=forms.widgets.Select(attrs={"class": "form-select form-select-sm"}),
        label="Default View",
    )
    default_per_page = forms.TypedChoiceField(
        required=False,
        coerce=int,
        choices=((24, "24 / page"), (48, "48 / page"), (96, "96 / page")),
        initial=48,
        widget=forms.widgets.Select(attrs={"class": "form-select form-select-sm"}),
        label="Default Page Size",
    )
    show_thumbnails = forms.BooleanField(
        required=False,
        initial=True,
        widget=forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
        label="Show thumbnails in list/extended",
    )

    class Meta:
        model = ArchiveGroup
        fields = ["title", "details", "position", "public", "group_type", "filter_preset"]
        widgets = {
            "title": forms.widgets.TextInput(attrs={"class": "form-control form-control-sm", "placeholder": "Group title"}),
            "details": forms.widgets.Textarea(
                attrs={"class": "form-control form-control-sm", "rows": 2, "placeholder": "Optional notes or description"}
            ),
            "position": forms.widgets.NumberInput(attrs={"min": 0, "class": "form-control form-control-sm"}),
            "public": forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
            "group_type": forms.widgets.Select(attrs={"class": "form-select form-select-sm"}),
            "filter_preset": forms.widgets.Select(attrs={"class": "form-select form-select-sm"}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        from viewer.models import SavedFilterPreset
        from viewer.services.filter_presets import visible_presets

        self.fields["group_type"].required = False
        filter_preset_field = self.fields["filter_preset"]
        filter_preset_field.required = False
        if isinstance(filter_preset_field, forms.ModelChoiceField):
            filter_preset_field.empty_label = "— Custom filter rules (no linked Smart View) —"
            if user is not None:
                allowed_ids = [p.pk for p in visible_presets(user, SavedFilterPreset.Target.ARCHIVE)]
                if self.instance and self.instance.filter_preset_id and self.instance.filter_preset_id not in allowed_ids:
                    allowed_ids.append(self.instance.filter_preset_id)
                filter_preset_field.queryset = SavedFilterPreset.objects.filter(pk__in=allowed_ids)
            else:
                filter_preset_field.queryset = SavedFilterPreset.objects.filter(
                    target=SavedFilterPreset.Target.ARCHIVE
                )

        if self.instance and self.instance.pk:
            self.fields["default_view"].initial = self.instance.default_view
            self.fields["default_per_page"].initial = self.instance.default_per_page
            self.fields["show_thumbnails"].initial = self.instance.default_show_thumbnails

    def clean_group_type(self):
        return self.cleaned_data.get("group_type") or ArchiveGroup.GroupType.STATIC

    def save(self, commit=True):
        from viewer.services.archive_groups import clean_display_options

        archive_group = super(ArchiveGroupCreateOrEditForm, self).save(commit=False)
        # Only update display_options when display fields were provided (or on edit form submission);
        # keeps minimal POSTs that don't include display fields working with defaults.
        if any(k in self.data for k in ("default_view", "default_per_page", "show_thumbnails")):
            archive_group.display_options = clean_display_options(
                {
                    "view": self.cleaned_data.get("default_view") or "grid",
                    "per_page": self.cleaned_data.get("default_per_page") or 48,
                    "show_thumbnails": bool(self.cleaned_data.get("show_thumbnails")),
                }
            )
        if commit:
            archive_group.save()
            if archive_group.is_static:
                for archive_group_entry in archive_group.archivegroupentry_set.all():
                    archive_group_entry.save()
        return archive_group


class ArchiveGroupEntryForm(ModelForm):
    # template_name_div = "form_snippet.html"
    class Meta:
        model = ArchiveGroupEntry
        fields = ["archive", "title"]
        widgets = {
            "title": forms.widgets.TextInput(attrs={"class": "form-control"}),
            # 'position': forms.widgets.NumberInput(attrs={'class': 'form-control'}),
            "archive": autocomplete.ModelAlight(
                url="archive-select-simple-autocomplete",
                attrs={"size": 1, "data-placeholder": "Archive", "class": "form-control", "data-width": "100%"},
            ),
        }


class _OrderingNumberInput(forms.widgets.NumberInput):
    def __init__(self, attrs: dict[str, Any] | None = None) -> None:
        merged: dict[str, Any] = {"min": 0, "class": "form-control"}
        if attrs:
            merged.update(attrs)
        super().__init__(attrs=merged)


class BaseArchiveGroupEntryFormSet(BaseInlineFormSet):
    ordering_widget = _OrderingNumberInput

    def clean(self) -> None:
        super().clean()
        if any(self.errors):
            return
        positions: list[int] = []
        for form in self.forms:
            if "ORDER" in form.cleaned_data:
                position = form.cleaned_data["ORDER"]
                if position in positions:
                    raise forms.ValidationError("Positions must be unique: {}".format(position))
                positions.append(position)


ArchiveGroupEntryFormSet = inlineformset_factory(
    ArchiveGroup,
    ArchiveGroupEntry,
    form=ArchiveGroupEntryForm,
    extra=2,
    formset=BaseArchiveGroupEntryFormSet,
    can_delete=True,
    can_order=True,
)


class ArchiveCreateForm(ModelForm):

    class Meta:
        model = Archive
        fields = ["zipped", "title", "title_jpn", "gallery", "source_type", "reason", "details"]
        widgets = {
            "zipped": forms.widgets.FileInput(attrs={"class": "form-control"}),
            "title": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "title_jpn": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "source_type": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "reason": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "gallery": autocomplete.ModelAlight(
                url="gallery-select-autocomplete",
                attrs={"size": 1, "data-placeholder": "Gallery", "class": "form-control", "data-width": "100%"},
            ),
            "details": forms.widgets.Textarea(attrs={"class": "form-control"}),
        }

    def clean_zipped(self) -> TemporaryUploadedFile:
        zipped = self.cleaned_data["zipped"]

        available_path = available_filename(
            crawler_settings.MEDIA_ROOT, "galleries/archive_uploads/{file}".format(file=zipped.name)
        )

        full_path = os.path.join(crawler_settings.MEDIA_ROOT, available_path)

        if os.path.isfile(full_path):
            raise ValidationError("There is already a file with that name on the file system")
        return zipped

    def save(self, commit: bool = True) -> Archive:
        archive = super().save(commit=commit)
        if commit:
            archive.ingest()
        return archive


class ArchiveEditForm(ModelForm):
    """Inline edit form on the archive page.

    Users with ``viewer.change_archive`` edit the metadata fields. With ``staff=True`` the form also edits the
    fields that touch the file system or the matching state (renaming the file, picking a possible match, custom
    tags, archive groups). Those fields aren't part of ``Meta.fields``: the view applies them with
    ``apply_staff_changes`` after saving.
    """

    old_gallery_to_alt = forms.BooleanField(
        initial=False, required=False, help_text="When changing the main Gallery, add the old one as Alternative Source"
    )

    freeze_titles = forms.BooleanField(
        initial=False,
        required=False,
        help_text="When an associated gallery updates its titles, don't update this Archive's titles.",
    )

    freeze_tags = forms.BooleanField(
        initial=False,
        required=False,
        help_text="When an associated gallery updates its tags, don't update this Archive's gallery tags.",
    )

    STAFF_FIELDS = ("possible_matches", "custom_tags", "archive_groups", "zipped")

    class Meta:
        model = Archive
        fields = ["title", "title_jpn", "gallery", "alternative_sources", "source_type", "reason", "details"]
        widgets = {
            "title": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "title_jpn": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "source_type": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "reason": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "gallery": autocomplete.ModelAlight(
                url="gallery-select-autocomplete",
                attrs={"size": 1, "data-placeholder": "Gallery", "class": "form-control", "data-width": "100%"},
            ),
            "alternative_sources": autocomplete.ModelAlightMultiple(
                url="gallery-select-autocomplete",
                attrs={"size": 1, "data-placeholder": "Gallery", "class": "form-control", "data-width": "100%"},
            ),
            "details": forms.widgets.Textarea(attrs={"class": "form-control", "rows": 3}),
        }

    def __init__(self, *args: Any, staff: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.staff = staff
        # Nullable text fields: a blank input keeps the archive's stored empty value ("" or None) instead of turning
        # "" into None, which the change log would record as a change.
        for name in ("title", "title_jpn", "source_type", "reason", "details"):
            field = self.fields[name]
            if isinstance(field, forms.CharField) and getattr(self.instance, name) is not None:
                field.empty_value = ""
        if not staff:
            return
        archive = self.instance
        self.fields["possible_matches"] = MatchesModelChoiceField(
            required=False,
            queryset=archive.possible_matches.order_by("-archivematches__match_accuracy"),
            widget=forms.widgets.Select(attrs={"class": "form-control"}),
            help_text="Sets it as the main Gallery (overrides the Gallery field) and clears the possible matches.",
        )
        self.fields["custom_tags"] = forms.ModelMultipleChoiceField(
            required=False,
            queryset=Tag.objects.all(),
            initial=archive.custom_tags(),
            widget=autocomplete.ModelAlightMultiple(
                url="customtag-autocomplete",
                attrs={"size": 1, "data-placeholder": "Custom tag name", "class": "form-control", "data-width": "100%"},
            ),
        )
        self.fields["archive_groups"] = forms.ModelMultipleChoiceField(
            required=False,
            queryset=ArchiveGroup.objects.filter(group_type=ArchiveGroup.GroupType.STATIC),
            initial=archive.archive_groups.filter(group_type=ArchiveGroup.GroupType.STATIC),
            widget=autocomplete.ModelAlightMultiple(
                url="archive-group-select-autocomplete",
                attrs={"size": 1, "data-placeholder": "Archive groups", "class": "form-control", "data-width": "100%"},
            ),
        )
        self.fields["zipped"] = forms.CharField(
            label="File",
            required=False,
            max_length=500,
            initial=archive.zipped.name,
            widget=forms.widgets.TextInput(attrs={"class": "form-control"}),
            help_text="Path relative to the media root. Changing it renames the file on disk.",
        )
        self.order_fields(
            [
                "title", "title_jpn", "gallery", "possible_matches", "old_gallery_to_alt", "alternative_sources",
                "source_type", "reason", "details", "custom_tags", "archive_groups", "zipped",
                "freeze_titles", "freeze_tags",
            ]
        )

    def clean_zipped(self) -> str:
        zipped = self.cleaned_data["zipped"].strip()
        if zipped and zipped != self.instance.zipped.name:
            if os.path.isabs(zipped) or ".." in zipped.split("/"):
                raise ValidationError("The file name must be a path relative to the media root")
            if os.path.exists(os.path.join(settings.MEDIA_ROOT, zipped)):
                raise ValidationError("There is already a file with that name on the file system")
        return zipped

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean() or self.cleaned_data
        if self.staff and cleaned_data.get("possible_matches"):
            cleaned_data["gallery"] = cleaned_data["possible_matches"]
        return cleaned_data

    def apply_staff_changes(self, archive: Archive) -> list[str]:
        """Apply the staff-only fields to the saved archive. Returns error messages for the changes that failed."""
        if not self.staff:
            return []
        errors: list[str] = []
        data = self.cleaned_data

        matched_gallery = data.get("possible_matches")
        if matched_gallery:
            archive.match_type = "manual:cutoff"
            archive.simple_save()
            archive.possible_matches.clear()
            if matched_gallery.dl_type and "failed" in matched_gallery.dl_type:
                matched_gallery.dl_type = "manual:matched"
                matched_gallery.save()

        # Only add and remove the differences, so unchanged custom tags don't show up in the change log.
        wanted_tags = {tag.pk for tag in data["custom_tags"]}
        current_custom = ArchiveTag.objects.filter(archive=archive, origin=ArchiveTag.ORIGIN_USER)
        current_tags = set(current_custom.values_list("tag_id", flat=True))
        if current_tags - wanted_tags:
            current_custom.filter(tag_id__in=current_tags - wanted_tags).delete()
        for tag_pk in wanted_tags - current_tags:
            ArchiveTag.objects.create(archive=archive, tag_id=tag_pk, origin=ArchiveTag.ORIGIN_USER)

        wanted_groups = {group.pk for group in data["archive_groups"]}
        current_entries = ArchiveGroupEntry.objects.filter(archive=archive)
        current_groups = set(current_entries.values_list("archive_group_id", flat=True))
        if current_groups - wanted_groups:
            current_entries.filter(archive_group_id__in=current_groups - wanted_groups).delete()
        for group in data["archive_groups"]:
            if group.pk not in current_groups:
                ArchiveGroupEntry(archive=archive, archive_group=group).save()

        zipped = data["zipped"]
        if zipped and zipped != archive.zipped.name:
            if not archive.rename_zipped_pathname(zipped):
                if archive.is_cold_stored:
                    errors.append("The file is offloaded to the cold storage, restore it before renaming it")
                else:
                    errors.append("File {} already exists, renaming failed".format(zipped))

        return errors


class ArchiveManageEditForm(ModelForm):

    class Meta:
        model = ArchiveManageEntry
        fields = [
            # 'mark_check',
            "mark_priority",
            "mark_reason",
            "mark_comment",
            "mark_extra",
            # 'resolve_check', 'resolve_comment'
        ]
        widgets = {
            # 'mark_check': forms.widgets.CheckboxInput(attrs={'class': 'form-check-input'}),
            "mark_priority": forms.widgets.NumberInput(attrs={"class": "form-control"}),
            "mark_reason": JalTextWidget(
                url="archive-manager-reason-autocomplete",
                attrs={
                    "class": "form-control",
                    "placeholder": "",
                    "data-autocomplete-minimum-characters": 0,
                    "size": 10,
                },
            ),
            "mark_comment": forms.widgets.Textarea(attrs={"class": "form-control"}),
            "mark_extra": forms.widgets.TextInput(attrs={"class": "form-control"}),
            # 'resolve_check': forms.widgets.CheckboxInput(attrs={'class': 'form-check-input'}),
            # 'resolve_comment': forms.widgets.Textarea(attrs={'class': 'form-control'})
        }
        help_texts = {
            "mark_priority": "0 to 1, low priority. 1 to 4, mid priority. 4 to 5, high priority. "
            "Low priority is hidden on search results by default.",
            "mark_comment": "Links to this site's archives, galleries and wanted galleries become references. "
            "You can also write them: [[archive:123]], [[gallery:45]], [[wanted-gallery:6]], "
            "[[compare:123,456]], with a label after a |: [[archive:123|the uncensored one]].",
        }

    def __init__(self, *args: Any, site_hosts: Iterable[str] = (), **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.site_hosts = set(site_hosts)

    def clean_mark_comment(self) -> str:
        from viewer.services.archive_marks import ArchiveMarkService

        return ArchiveMarkService.convert_site_urls(self.cleaned_data.get("mark_comment") or "", self.site_hosts)


ArchiveManageEditFormSet = inlineformset_factory(
    Archive, ArchiveManageEntry, form=ArchiveManageEditForm, extra=1, can_delete=True
)


class BootstrapPasswordChangeForm(PasswordChangeForm):

    def __init__(self, user, *args, **kwargs):
        super().__init__(user, *args, **kwargs)
        self.fields["old_password"].widget.attrs.update({"class": "form-control"})
        self.fields["new_password1"].widget.attrs.update({"class": "form-control"})
        self.fields["new_password2"].widget.attrs.update({"class": "form-control"})


class UserChangeForm(forms.ModelForm):

    class Meta:
        model = User
        fields = ["email"]
        widgets = {
            "email": forms.widgets.EmailInput(attrs={"class": "form-control"}),
        }


class UserTokenCreateForm(forms.Form):
    """Create a long-lived API token. `expiry_days` of 0 means the token never expires."""

    EXPIRY_CHOICES = (
        ("30", "30 days"),
        ("90", "90 days"),
        ("365", "1 year"),
        ("0", "Never expires"),
    )

    name = forms.CharField(max_length=100, strip=True)
    expiry_days = forms.TypedChoiceField(choices=EXPIRY_CHOICES, coerce=int, initial="365")
    scopes = forms.MultipleChoiceField(
        choices=UserLongLivedToken.SCOPE_CHOICES,
        widget=forms.CheckboxSelectMultiple,
        initial=list(UserLongLivedToken.ALL_SCOPES),
    )

    def __init__(self, *args: Any, user: User, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.user = user

    def clean_name(self) -> str:
        name = self.cleaned_data["name"]
        if self.user.long_lived_tokens.filter(name=name).exists():
            raise ValidationError("A token with this name already exists.")
        return name

    def expire_date(self) -> datetime | None:
        days = self.cleaned_data["expiry_days"]
        return django_tz.now() + timedelta(days=days) if days else None


class ProfileChangeForm(forms.ModelForm):
    """The profile options of the account form. Notifications are set up on the notifications page instead.

    ``track_reading_history`` is left out while the site has reading history off, so saving the form keeps it.
    """

    def __init__(self, *args, reading_history_available: bool = False, **kwargs):
        super(ProfileChangeForm, self).__init__(*args, **kwargs)
        self.label_suffix = ""
        if not reading_history_available:
            del self.fields["track_reading_history"]

    class Meta:
        model = Profile
        fields: list[str] = ["track_reading_history", "cover_view_per_page"]
        labels = {
            "track_reading_history": "Record my reading history",
            "cover_view_per_page": "Archives per page in cover view",
        }
        widgets = {
            "cover_view_per_page": forms.NumberInput(
                attrs={
                    "class": "form-control",
                    "min": 1,
                    "max": COVER_VIEW_MAX_PER_PAGE,
                    "placeholder": f"Default ({COVER_VIEW_DEFAULT_PER_PAGE})",
                }
            ),
        }


class AdminReportSubscriptionForm(forms.ModelForm):
    """A staff user's own admin report email schedule and contents."""

    sections = forms.MultipleChoiceField(
        required=False,
        widget=forms.CheckboxSelectMultiple,
        help_text="None selected means all sections.",
    )
    min_log_level = forms.TypedChoiceField(coerce=int, label="Minimum log level")
    time_zone = forms.CharField(max_length=64, widget=forms.TextInput(attrs={"list": "admin-report-time-zones"}))

    class Meta:
        model = AdminReportSubscription
        fields = [
            "enabled",
            "frequency",
            "interval_hours",
            "send_time",
            "weekday",
            "time_zone",
            "sections",
            "min_log_level",
            "top_n",
            "skip_if_quiet",
        ]
        widgets = {
            "send_time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
        }
        labels = {
            "enabled": "Email me this report",
            "interval_hours": "Every (hours)",
            "top_n": "List size",
            "skip_if_quiet": "Skip when nothing needs attention",
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        from viewer.services.admin_report import LOG_LEVEL_CHOICES, SECTIONS

        super().__init__(*args, **kwargs)
        cast(forms.MultipleChoiceField, self.fields["sections"]).choices = SECTIONS
        cast(forms.TypedChoiceField, self.fields["min_log_level"]).choices = LOG_LEVEL_CHOICES
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, forms.CheckboxSelectMultiple):
                continue
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs["class"] = "form-check-input"
            elif isinstance(widget, forms.Select):
                widget.attrs["class"] = "form-select form-select-sm"
            else:
                widget.attrs["class"] = "form-control form-control-sm"

    def clean_time_zone(self) -> str:
        from zoneinfo import available_timezones

        value = self.cleaned_data["time_zone"].strip()
        if value not in available_timezones():
            raise ValidationError("Unknown time zone. Use a name like Europe/Madrid or UTC.")
        return value


class GalleryCreateForm(ModelForm):

    url = forms.URLField(
        required=False, help_text="Either enter an URL (which the system will determine the GID and Provider), or enter a GID and provider",
        widget=forms.URLInput(attrs={"class": "form-control"}),
    )

    gid = forms.CharField(required=False, widget=forms.widgets.TextInput(attrs={"class": "form-control"}))
    provider = forms.CharField(required=False, widget=forms.widgets.TextInput(attrs={"class": "form-control"}))

    field_order = [
        "url",
        "gid",
        "provider",
        "token",
        "title",
        "title_jpn",
        "tags",
        "gallery_container",
        "magazine",
        "category",
        "uploader",
        "comment",
        "posted",
        "filecount",
        "filesize",
        "expunged",
        "disowned",
        "hidden",
        "fjord",
        "reason",
        "thumbnail_url",
        "thumbnail",
    ]

    class Meta:
        model = Gallery
        fields = [
            "gid",
            "token",
            "title",
            "title_jpn",
            "tags",
            "gallery_container",
            "magazine",
            "category",
            "uploader",
            "comment",
            "posted",
            "filecount",
            "filesize",
            "expunged",
            "disowned",
            "hidden",
            "fjord",
            "provider",
            "reason",
            "thumbnail_url",
            "thumbnail",
        ]
        widgets = {
            "token": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "title": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "title_jpn": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "gallery_container": autocomplete.ModelAlight(
                url="gallery-select-autocomplete",
                attrs={"size": 1, "data-placeholder": "Gallery", "class": "form-control", "data-width": "100%"},
            ),
            "magazine": autocomplete.ModelAlight(
                url="gallery-select-autocomplete",
                attrs={"size": 1, "data-placeholder": "Gallery", "class": "form-control", "data-width": "100%"},
            ),
            "tags": JalTextWidget(
                url="tag-autocomplete",
                attrs={
                    "class": "form-control",
                    "aria-label": "tags",
                    "placeholder": "Comma separated tags. It will create new tags once posted.",
                    "data-autocomplete-minimum-characters": 3,
                },
            ),
            "category": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "uploader": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "comment": forms.widgets.Textarea(attrs={"class": "form-control"}),
            "posted": forms.DateInput(attrs={"class": "form-control mr-sm-1", "type": "date", "size": 9}),
            "filecount": forms.widgets.NumberInput(attrs={"class": "form-control"}),
            "filesize": forms.widgets.NumberInput(attrs={"class": "form-control"}),
            "expunged": forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
            "disowned": forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
            "hidden": forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
            "fjord": forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
            "reason": forms.widgets.TextInput(attrs={"class": "form-control"}),
            "thumbnail_url": forms.widgets.URLInput(attrs={"class": "form-control"}),
            "thumbnail": forms.widgets.ClearableFileInput(attrs={"class": "form-control"}),
        }

        help_texts = {
            "thumbnail": "If this field is empty, the thumbnail will be fetched from the thumbnail URL",
        }

    def clean_tags(self) -> TemporaryUploadedFile:
        tags = self.cleaned_data["tags"]
        return tags


class EventLogSearchForm(forms.Form):

    data_field = forms.CharField(
        required=False,
        label="",
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Data", "autocomplete": "off"}),
    )


class AllGalleriesSearchForm(forms.Form):

    title = forms.CharField(
        required=False,
        widget=JalTextWidget(
            url="gallery-all-autocomplete",
            attrs={
                "class": "form-control",
                "placeholder": "Title, Japanese title or ex gallery ID, mouse click on autocomplete opens it",
                "data-autocomplete-minimum-characters": 3,
                "data-autocomplete-xhr-wait": 50,
                "data-autocomplete-auto-hilight-first": 0,
                "data-autocomplete-bind-mouse-down": 0,
            },
        ),
    )

    tags = forms.CharField(
        required=False,
        widget=JalTextWidget(
            url="tag-autocomplete",
            attrs={
                "class": "form-control",
                "placeholder": "Comma separated tags. - to exclude, ^ for exact matching."
                " End a term with : to match scope only",
                "data-autocomplete-minimum-characters": 3,
            },
        ),
    )


class EventSearchForm(forms.Form):

    data_field = forms.CharField(
        required=False,
        label="",
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Data", "autocomplete": "off", "size": 45}
        ),
    )

    result_field = forms.CharField(
        required=False,
        label="",
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Result", "autocomplete": "off", "size": 10}
        ),
    )

    event_date_from = forms.DateTimeField(
        required=False,
        label="When",
        widget=forms.DateInput(
            attrs={"class": "form-control mr-sm-1", "placeholder": "from", "type": "date", "size": 9}
        ),
        input_formats=["%Y-%m-%d"],
    )
    event_date_to = forms.DateTimeField(
        required=False,
        label="",
        widget=forms.DateInput(attrs={"class": "form-control mr-sm-1", "placeholder": "to", "type": "date", "size": 9}),
        input_formats=["%Y-%m-%d"],
    )

    content_type = forms.CharField(
        required=False,
        label="",
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Content Type", "autocomplete": "off", "size": 10}
        ),
    )

    content_id = forms.CharField(
        required=False,
        label="",
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Content Id", "autocomplete": "off", "size": 9}
        ),
    )


class SplitArchiveForm(forms.ModelForm):
    new_file_name = forms.CharField(required=False, widget=forms.widgets.TextInput(attrs={"class": "form-control", "size": 100}))
    starting_position = forms.IntegerField(
        required=True, widget=forms.NumberInput(attrs={"size": 10, "min": 0, "class": "form-control"})
    )
    ending_position = forms.IntegerField(
        required=True, widget=forms.NumberInput(attrs={"size": 10, "min": 0, "class": "form-control"})
    )

    class Meta:
        model = Archive
        fields: list[str] = []


class BaseSplitArchiveFormSet(BaseModelFormSet):

    def __init__(self, *args: Any, filecount: int | None, **kwargs: Any) -> None:
        self.filecount: int = filecount or 0
        super().__init__(*args, **kwargs)

    def clean(self) -> None:
        if any(self.errors):
            return
        positions: list[int] = [0] * self.filecount
        for form in self.forms:
            if not form.cleaned_data:
                continue
            starting_position = form.cleaned_data["starting_position"]
            ending_position = form.cleaned_data["ending_position"]
            if starting_position < 1 or ending_position > self.filecount:
                raise forms.ValidationError(
                    "Archive position out of bounds (1-index): [{}, {}]".format(starting_position, ending_position)
                )
            positions = [
                x[1] + 1 if x[0] >= starting_position - 1 and x[0] <= ending_position - 1 else x[1]
                for x in enumerate(positions)
            ]
            overlapping_positions = [x for x in positions if x > 1]
            if overlapping_positions:
                raise forms.ValidationError(
                    "The following positions are overlapping: {}".format(
                        ",".join([str(x) for x in overlapping_positions])
                    )
                )


SplitArchiveFormSet = cast(
    type[BaseSplitArchiveFormSet],
    modelformset_factory(
        Archive, form=SplitArchiveForm, extra=5, formset=BaseSplitArchiveFormSet, can_delete=False
    ),
)


class GallerySearchFields(forms.Form):
    field_order = [
        "providers",
        "categories"
    ]

    providers = forms.MultipleChoiceField(
        required=False,
        widget=autocomplete.TagAlight(
            url="gallery-provider-autocomplete",
            attrs={"data-placeholder": "Providers", "class": "form-control mr-sm-1", "data-width": "80%"},
        )
    )

    categories = forms.MultipleChoiceField(
        required=False,
        widget=autocomplete.TagAlight(
            url="gallery-category-autocomplete",
            attrs={"data-placeholder": "Categories", "class": "form-control mr-sm-1", "data-width": "80%"},
        ),
    )

    def __init__(self, *args, **kwargs):
        super(GallerySearchFields, self).__init__(*args, **kwargs)
        if 'providers' in self.initial:
            for field_name, field_value in self.initial.items():
                if field_name in self.fields:
                    field = self.fields[field_name]
                    if isinstance(field, forms.MultipleChoiceField):
                        field.choices = [(x, x) for x in self.initial[field_name]]


class GalleryMatchGroupSearchForm(forms.Form):

    title = forms.CharField(
        required=False,
        widget=JalTextWidget(
            url="gallery-match-group-autocomplete",
            attrs={
                "class": "form-control",
                "aria-label": "title",
                "placeholder": "Title, mouse click on autocomplete opens it",
                "data-autocomplete-minimum-characters": 3,
                "data-autocomplete-xhr-wait": 50,
                "data-autocomplete-auto-hilight-first": 0,
                "data-autocomplete-bind-mouse-down": 0,
            },
        ),
    )


class GalleryMatchGroupCreateOrEditForm(ModelForm):

    class Meta:
        model = GalleryMatchGroup
        fields = ["title"]
        widgets = {
            "title": forms.widgets.TextInput(attrs={"class": "form-control"})
        }

    def save(self, commit=True):
        gallery_match_group = super(GalleryMatchGroupCreateOrEditForm, self).save(commit=commit)

        for gallery_match_group_entry in gallery_match_group.gallerymatchgroupentry_set.all():
            gallery_match_group_entry.save()
        return gallery_match_group


class GalleryMatchGroupEntryForm(ModelForm):
    # template_name_div = "form_snippet.html"
    class Meta:
        model = GalleryMatchGroupEntry
        fields = ["gallery"]
        widgets = {
            "gallery": autocomplete.ModelAlight(
                url="gallery-select-autocomplete",
                attrs={"size": 1, "data-placeholder": "Gallery", "class": "form-control", "data-width": "100%"},
            ),
        }


class BaseGalleryMatchGroupEntryFormSet(BaseInlineFormSet):
    ordering_widget = _OrderingNumberInput

    def clean(self) -> None:
        super().clean()
        if any(self.errors):
            return
        positions: list[int] = []
        for form in self.forms:
            if "ORDER" in form.cleaned_data:
                position = form.cleaned_data["ORDER"]
                if position in positions:
                    raise forms.ValidationError("Positions must be unique: {}".format(position))
                positions.append(position)


GalleryMatchGroupEntryFormSet = inlineformset_factory(
    GalleryMatchGroup,
    GalleryMatchGroupEntry,
    form=GalleryMatchGroupEntryForm,
    extra=2,
    formset=BaseGalleryMatchGroupEntryFormSet,
    can_delete=True,
    can_order=True,
)


class MonitoredLinkCreateOrEditForm(ModelForm):
    priority = forms.IntegerField(
        required=False,
        initial=10,
        widget=forms.widgets.NumberInput(attrs={"class": "form-control", "placeholder": "10"}),
        help_text="Queue priority for crawler task (default 10; lower number means higher priority)",
    )
    stop_on_seen_link = forms.ChoiceField(
        choices=MonitoredLink.StopOnSeenChoices.choices,
        required=False,
        initial=MonitoredLink.StopOnSeenChoices.FOLLOW_GLOBAL,
        widget=forms.widgets.Select(attrs={"class": "form-select form-control"}),
    )
    already_seen_links_mode = forms.ChoiceField(
        choices=MonitoredLink.AlreadySeenLinksMode.choices,
        required=False,
        initial=MonitoredLink.AlreadySeenLinksMode.DONT_USE,
        widget=forms.widgets.Select(attrs={"class": "form-select form-control"}),
    )

    def clean_priority(self) -> int:
        priority = self.cleaned_data.get("priority")
        if priority is None:
            return 10
        return priority

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean() or {}
        if cleaned_data.get("separate_frequencies"):
            capture_frequency = cleaned_data.get("capture_frequency")
            if capture_frequency is None:
                if "capture_frequency" not in self.errors:
                    self.add_error("capture_frequency", "Required when using separate frequencies.")
            elif capture_frequency.total_seconds() <= 0:
                self.add_error("capture_frequency", "Must be greater than zero.")
        return cleaned_data

    def clean_stop_on_seen_link(self) -> str:
        return self.cleaned_data.get("stop_on_seen_link") or MonitoredLink.StopOnSeenChoices.FOLLOW_GLOBAL

    def clean_already_seen_links_mode(self) -> str:
        return self.cleaned_data.get("already_seen_links_mode") or MonitoredLink.AlreadySeenLinksMode.DONT_USE

    class Meta:
        model = MonitoredLink
        fields = [
            "name",
            "url",
            "description",
            "provider",
            "proxy",
            "stop_page",
            "stop_on_seen_link",
            "already_seen_links_mode",
            "how_long_after_already_seen",
            "priority",
            "enabled",
            "auto_start",
            "frequency",
            "separate_frequencies",
            "capture_frequency",
            "use_limited_wanted_galleries",
            "limited_wanted_galleries",
        ]
        help_texts = {
            "name": "Name/identifier for this monitored link",
            "url": "Target URL to crawl periodically (e.g. RSS/API/feed link)",
            "description": "Optional notes or description",
            "provider": "Provider associated with this link",
            "proxy": "Proxy to use when querying this URL (e.g. socks5://localhost:9050)",
            "stop_page": "Stop page limit for paginated feeds",
            "stop_on_seen_link": "Stop processing when encountering a link seen before (follow global setting, force on, or force off)",
            "already_seen_links_mode": "Whether to add previously processed links from the seen table when stopping on a seen link",
            "how_long_after_already_seen": "Time window before now (e.g. 01:00:00 for 1h, 1 00:00:00 for 1d) to include previously processed links",
            "priority": "Queue priority for crawler task (default 10; lower number means higher priority)",
            "enabled": "Whether periodic monitoring is currently enabled",
            "auto_start": "Automatically start this monitor when workers start",
            "frequency": "Crawl interval in Duration format (e.g. 01:00:00 for 1h, 00:30:00 for 30m, 1 00:00:00 for 1d)",
            "separate_frequencies": "Capture the new links from the pages/feeds on their own timer (reducing the load on the index pages), and process them (API calls, wanted galleries and global filters) on the Frequency above. Off: everything runs in sequence on the Frequency. Only Panda links can be captured separately.",
            "capture_frequency": "Interval to capture new links, in Duration format (e.g. 01:00:00 for 1h). Only used with separate frequencies; Frequency then becomes the interval to process the captured links (e.g. 00:05:00).",
            "use_limited_wanted_galleries": "Restrict matches to selected WantedGalleries only",
            "limited_wanted_galleries": "Select WantedGalleries to restrict matching against",
        }
        widgets = {
            "name": forms.widgets.TextInput(attrs={"class": "form-control", "placeholder": "Name"}),
            "url": forms.widgets.URLInput(attrs={"class": "form-control", "placeholder": "https://..."}),
            "description": forms.widgets.Textarea(attrs={"class": "form-control", "rows": 2}),
            "provider": forms.widgets.Select(attrs={"class": "form-select form-control"}),
            "proxy": forms.widgets.TextInput(attrs={"class": "form-control", "placeholder": "socks5://127.0.0.1:9050"}),
            "stop_page": forms.widgets.NumberInput(attrs={"class": "form-control", "placeholder": "Optional stop page"}),
            "stop_on_seen_link": forms.widgets.Select(attrs={"class": "form-select form-control"}),
            "already_seen_links_mode": forms.widgets.Select(attrs={"class": "form-select form-control"}),
            "how_long_after_already_seen": forms.widgets.TextInput(attrs={"class": "form-control", "placeholder": "1 00:00:00"}),
            "priority": forms.widgets.NumberInput(attrs={"class": "form-control", "placeholder": "10"}),
            "enabled": forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
            "auto_start": forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
            "frequency": forms.widgets.TextInput(attrs={"class": "form-control", "placeholder": "01:00:00"}),
            "separate_frequencies": forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
            "capture_frequency": forms.widgets.TextInput(attrs={"class": "form-control", "placeholder": "01:00:00"}),
            "use_limited_wanted_galleries": forms.widgets.CheckboxInput(attrs={"class": "form-check-input"}),
            "limited_wanted_galleries": autocomplete.ModelAlightMultiple(
                url="wanted-gallery-select-autocomplete",
                attrs={
                    "size": 1,
                    "data-placeholder": "Wanted galleries",
                    "class": "form-control",
                    "data-width": "100%",
                },
            ),
        }


class MonitoredLinkSearchForm(forms.Form):
    name = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Search name..."}),
    )
    url = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Search URL..."}),
    )
    provider = forms.ModelChoiceField(
        queryset=Provider.objects.all(),
        required=False,
        empty_label="All providers",
        widget=forms.Select(attrs={"class": "form-select form-control"}),
    )
    enabled = forms.ChoiceField(
        choices=[("", "All status"), ("yes", "Enabled"), ("no", "Disabled")],
        required=False,
        widget=forms.Select(attrs={"class": "form-select form-control"}),
    )
    auto_start = forms.ChoiceField(
        choices=[("", "All auto start"), ("yes", "Auto start: Yes"), ("no", "Auto start: No")],
        required=False,
        widget=forms.Select(attrs={"class": "form-select form-control"}),
    )
    priority = forms.IntegerField(
        required=False,
        widget=forms.NumberInput(attrs={"class": "form-control", "placeholder": "Priority"}),
    )
    status = forms.ChoiceField(
        choices=[("", "All activity"), ("running", "Running"), ("stopped", "Stopped")],
        required=False,
        widget=forms.Select(attrs={"class": "form-select form-control"}),
    )
    sort = forms.ChoiceField(
        choices=[
            ("create_date", "Created date"),
            ("name", "Name"),
            ("last_modified", "Last modified"),
            ("frequency", "Frequency"),
            ("priority", "Priority"),
        ],
        required=False,
        initial="create_date",
        widget=forms.Select(attrs={"class": "form-select form-control"}),
    )
    asc_desc = forms.ChoiceField(
        choices=[("desc", "Descending"), ("asc", "Ascending")],
        required=False,
        initial="desc",
        widget=forms.Select(attrs={"class": "form-select form-control"}),
    )

class ReleaseSeriesForm(ModelForm):
    """Create or edit a release series. Empty title regex and title texts get defaults built from the name."""

    class Meta:
        model = ReleaseSeries
        fields = [
            "name",
            "key_type",
            "title_contains",
            "title_excludes",
            "title_regex",
            "tags",
            "allowed_languages",
            "schedule",
            "lead_days",
            "backlog_query",
            "backlog_page_query",
            "active",
            "notes",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control form-control-sm", "placeholder": "COMIC Kairakuten BEAST"}),
            "key_type": forms.Select(attrs={"class": "form-select form-select-sm"}),
            "title_contains": forms.Textarea(attrs={"class": "form-control form-control-sm font-monospace", "rows": 2, "placeholder": "Defaults to the name"}),
            "title_excludes": forms.Textarea(attrs={"class": "form-control form-control-sm font-monospace", "rows": 2, "placeholder": "BEAST"}),
            "title_regex": forms.Textarea(attrs={"class": "form-control form-control-sm font-monospace", "rows": 3, "placeholder": "Built from the name and kind of issue when empty"}),
            "tags": forms.TextInput(attrs={"class": "form-control form-control-sm", "placeholder": "anthology, other:anthology"}),
            "allowed_languages": forms.TextInput(attrs={"class": "form-control form-control-sm", "placeholder": "japanese"}),
            "schedule": forms.Textarea(attrs={"class": "form-control form-control-sm font-monospace", "rows": 4, "placeholder": "2010-01 monthly\n2024-02 even"}),
            "lead_days": forms.NumberInput(attrs={"class": "form-control form-control-sm", "placeholder": "Measured from the galleries"}),
            "backlog_query": forms.Textarea(attrs={"class": "form-control form-control-sm font-monospace", "rows": 2}),
            "backlog_page_query": forms.Textarea(attrs={"class": "form-control form-control-sm font-monospace", "rows": 2}),
            "active": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "notes": forms.Textarea(attrs={"class": "form-control form-control-sm", "rows": 2}),
        }

    def clean(self) -> dict[str, Any]:
        from viewer.services import release_series as rs

        cleaned_data = super().clean() or {}
        name = (cleaned_data.get("name") or "").strip()
        key_type = cleaned_data.get("key_type")
        if not name or not key_type:
            return cleaned_data
        if not (cleaned_data.get("title_regex") or "").strip():
            cleaned_data["title_regex"] = rs.default_title_regex(name, key_type)
        if not (cleaned_data.get("title_contains") or "").strip() and not (cleaned_data.get("tags") or "").strip():
            cleaned_data["title_contains"] = name
        # Validate with a copy of the instance, without saving it.
        series = ReleaseSeries(
            name=name,
            key_type=key_type,
            title_regex=cleaned_data["title_regex"],
            backlog_query=cleaned_data.get("backlog_query") or "",
        )
        try:
            rs.compile_title_patterns(series)
        except rs.ConfigError as e:
            self.add_error("title_regex", str(e))
        try:
            rs.parse_schedule(key_type, cleaned_data.get("schedule") or "")
        except rs.ConfigError as e:
            self.add_error("schedule", str(e))
        for field in ("backlog_query", "backlog_page_query"):
            if cleaned_data.get(field):
                try:
                    rs.validate_backlog_query(cleaned_data[field])
                except rs.ConfigError as e:
                    self.add_error(field, str(e))
        return cleaned_data


class AutoWantedSourceForm(ModelForm):
    """Create or edit an auto wanted source.

    The query parameters are fields named ``p__<provider>__<name>``, from each provider's ``WANTED_PARAMS``; only the
    chosen provider's are read. ``params`` (import) gives the parameters as a dict instead.
    """

    PARAM_PREFIX = "p__"

    provider = forms.ChoiceField(widget=forms.Select(attrs={"class": "form-select form-select-sm"}))

    class Meta:
        model = AutoWantedSource
        fields = [
            "name",
            "provider",
            "active",
            "frequency",
            "force_process",
            "reason",
            "public",
            "should_search",
            "keep_searching",
            "notify_when_found",
            "wanted_providers",
            "unwanted_title",
            "regexp_unwanted_title",
            "regexp_unwanted_title_icase",
            "notes",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control form-control-sm", "placeholder": "wanimagazine comics"}),
            "frequency": forms.TextInput(attrs={"class": "form-control form-control-sm font-monospace", "placeholder": "Every cycle_timer hours"}),
            "reason": forms.TextInput(attrs={"class": "form-control form-control-sm", "placeholder": "wanimagazine"}),
            "wanted_providers": forms.TextInput(attrs={"class": "form-control form-control-sm", "placeholder": "panda, fakku"}),
            "unwanted_title": forms.TextInput(attrs={"class": "form-control form-control-sm", "placeholder": "[Chinese]"}),
            "notes": forms.Textarea(attrs={"class": "form-control form-control-sm", "rows": 2}),
            **{
                name: forms.CheckboxInput(attrs={"class": "form-check-input"})
                for name in (
                    "active",
                    "force_process",
                    "public",
                    "should_search",
                    "keep_searching",
                    "notify_when_found",
                    "regexp_unwanted_title",
                    "regexp_unwanted_title_icase",
                )
            },
        }

    def __init__(self, *args: Any, params: dict | None = None, **kwargs: Any) -> None:
        from viewer.services import auto_wanted as aw

        super().__init__(*args, **kwargs)
        self.params_override = params
        # The template explains it, with the scheduler's default.
        self.fields["frequency"].help_text = ""
        providers = aw.wanted_providers()
        current = self.instance.provider if self.instance and self.instance.pk else ""
        if current and current not in providers:
            providers = [*providers, current]
        cast(forms.ChoiceField, self.fields["provider"]).choices = [(p, p) for p in providers]
        self.param_groups: list[tuple[str, list[str]]] = []
        instance_params = (self.instance.params or {}) if self.instance and self.instance.pk else {}
        for provider in providers:
            names = []
            for param in aw.params_schema(provider):
                field_name = self.param_field_name(provider, param.name)
                self.fields[field_name] = self._param_field(param)
                if provider == current and param.name in instance_params:
                    self.initial[field_name] = instance_params[param.name]
                names.append(field_name)
            self.param_groups.append((provider, names))

    @classmethod
    def param_field_name(cls, provider: str, name: str) -> str:
        return f"{cls.PARAM_PREFIX}{provider}__{name}"

    @staticmethod
    def _param_field(param: Any) -> forms.Field:
        label = f"{param.label}{' *' if param.required else ''}"
        common = {"label": label, "required": False, "help_text": param.help}
        if param.kind == "bool":
            return forms.BooleanField(widget=forms.CheckboxInput(attrs={"class": "form-check-input"}), **common)
        if param.kind == "int":
            return forms.IntegerField(
                widget=forms.NumberInput(attrs={"class": "form-control form-control-sm", "placeholder": param.placeholder}),
                **common,
            )
        if param.kind == "choice":
            return forms.ChoiceField(
                choices=list(param.choices), widget=forms.Select(attrs={"class": "form-select form-select-sm"}), **common
            )
        attrs = {"class": "form-control form-control-sm font-monospace", "placeholder": param.placeholder}
        if param.kind == "date":
            attrs["type"] = "date"
        return forms.CharField(widget=forms.TextInput(attrs=attrs), **common)

    def provider_params(self) -> list[tuple[str, list[Any]]]:
        """Bound fields of each provider's parameters, for the template."""
        return [(provider, [self[name] for name in names]) for provider, names in self.param_groups]

    def clean(self) -> dict[str, Any]:
        from core.base.auto_wanted import ParamError
        from viewer.services import auto_wanted as aw

        cleaned_data = super().clean() or {}
        frequency = cleaned_data.get("frequency")
        if frequency is not None and frequency.total_seconds() <= 0:
            self.add_error("frequency", "Must be greater than zero.")
        provider = cleaned_data.get("provider")
        if not provider:
            return cleaned_data
        if self.params_override is not None:
            params = self.params_override
        else:
            params = {}
            for param in aw.params_schema(provider):
                params[param.name] = cleaned_data.get(self.param_field_name(provider, param.name))
        try:
            cleaned_data["params"] = aw.clean_source_params(provider, params)
        except ParamError as e:
            self.add_error(None, f"Parameters: {e}")
        slugs = AutoWantedSource(wanted_providers=cleaned_data.get("wanted_providers") or "").wanted_provider_slugs()
        known = set(settings.CRAWLER_SETTINGS.provider_context.names)
        unknown = [slug for slug in slugs if slug not in known and not Provider.objects.filter(slug=slug).exists()]
        if unknown:
            self.add_error("wanted_providers", f"Unknown provider(s): {', '.join(unknown)}")
        return cleaned_data

    def save(self, commit: bool = True) -> AutoWantedSource:
        source = super().save(commit=False)
        source.params = self.cleaned_data.get("params", source.params)
        if commit:
            source.save()
        return source


class AutoUpdaterScheduleForm(ModelForm):
    """Edit a provider's auto updater schedule. ``rules`` is the JSON the schedule editor writes."""

    rules = forms.CharField(required=False, widget=forms.HiddenInput())
    queue_every = forms.CharField(
        label="Queue every",
        widget=forms.TextInput(attrs={"class": "form-control form-control-sm", "placeholder": "1h"}),
        help_text="How often the galleries that reached an update age are queued (5m minimum): 30m, 1h, 6h. Only "
        "changes how many galleries each update task gets, not how many times a gallery is updated.",
    )

    class Meta:
        model = AutoUpdaterSchedule
        fields = ["active", "queue_every", "rules", "notes"]
        widgets = {
            "active": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "notes": forms.Textarea(attrs={"class": "form-control form-control-sm", "rows": 2}),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        from viewer.services import auto_updater as au

        super().__init__(*args, **kwargs)
        if not self.is_bound:
            instance = self.instance
            self.initial["queue_every"] = au.format_age(instance.queue_every or au.DEFAULT_QUEUE_EVERY)
            self.initial["rules"] = json.dumps(self.initial.get("rules", instance.rules) or [])

    def clean_rules(self) -> list[dict[str, str]]:
        from viewer.services import auto_updater as au

        try:
            return au.clean_rules(self.cleaned_data.get("rules") or "")
        except au.ScheduleError as e:
            raise ValidationError(str(e))

    def clean_queue_every(self) -> timedelta:
        from viewer.services import auto_updater as au

        try:
            return au.clean_queue_every(self.cleaned_data.get("queue_every"))
        except au.ScheduleError as e:
            raise ValidationError(str(e))
