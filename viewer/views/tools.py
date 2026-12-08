from django.contrib.auth.decorators import permission_required
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render

from viewer.models import UserLongLivedToken
from viewer.utils.requests import double_check_auth


def compare_archives_viewer(request: HttpRequest) -> HttpResponse:
    authenticated, actual_user = double_check_auth(request, UserLongLivedToken.SCOPE_READ)
    if authenticated:
        return render(request, "viewer/collaborators/compare_archives.html")
    else:
        return render(request, "viewer/collaborators/compare_archives_public.html")


@permission_required("viewer.change_archivegroup", raise_exception=True)
def archive_group_editor(request: HttpRequest) -> HttpResponse:

    return render(request, "viewer/collaborators/archive_group_editor.html")
