"""Backlog sources: the search URLs offered by the backlog search of wanted galleries and release series."""

import typing

from django import forms
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.forms import modelformset_factory
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse

from viewer.models import BacklogSource
from viewer.utils.actions import event_log

_INPUT = "form-control form-control-sm"


class BacklogSourceForm(forms.ModelForm):
    class Meta:
        model = BacklogSource
        fields = ["name", "url", "active", "position", "notes"]
        widgets = {
            "name": forms.TextInput(attrs={"class": _INPUT}),
            "url": forms.URLInput(attrs={"class": _INPUT, "placeholder": "https://example.com/search?q="}),
            "active": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "position": forms.NumberInput(attrs={"class": _INPUT, "style": "width: 5rem;"}),
            "notes": forms.TextInput(attrs={"class": _INPUT}),
        }


BacklogSourceFormSet = modelformset_factory(BacklogSource, form=BacklogSourceForm, extra=1, can_delete=True)


def can_edit_backlog_sources(user: typing.Any) -> bool:
    return bool(
        user.is_superuser
        or all(user.has_perm(f"viewer.{perm}_backlogsource") for perm in ("add", "change", "delete"))
    )


@staff_member_required(login_url="viewer:login")
def backlog_sources_page(request: HttpRequest) -> HttpResponse:
    can_edit = can_edit_backlog_sources(request.user)
    queryset = BacklogSource.objects.all()
    if request.method == "POST":
        if not can_edit:
            messages.error(request, "You need permission to add, change and delete backlog sources.", extra_tags="danger")
            return HttpResponseRedirect(reverse("viewer:backlog-sources"))
        formset = BacklogSourceFormSet(request.POST, queryset=queryset)
        if formset.is_valid():
            instances = formset.save(commit=False)
            for obj in formset.deleted_objects:
                obj.delete()
            for obj in instances:
                if obj.pk is None:
                    obj.user = typing.cast(typing.Any, request.user)
                obj.save()
            changed = [obj.name for obj in instances]
            deleted = [obj.name for obj in formset.deleted_objects]
            if changed or deleted:
                parts = []
                if changed:
                    parts.append(f"saved {', '.join(changed)}")
                if deleted:
                    parts.append(f"deleted {', '.join(deleted)}")
                summary = "; ".join(parts)
                messages.success(request, f"Backlog sources: {summary}.")
                event_log(request.user, "CHANGE_BACKLOG_SOURCES", data=summary, result="changed")
            else:
                messages.info(request, "Nothing changed.")
            return HttpResponseRedirect(reverse("viewer:backlog-sources"))
    else:
        formset = BacklogSourceFormSet(queryset=queryset)
    return render(request, "viewer/backlog_sources.html", {"formset": formset, "can_edit": can_edit})
