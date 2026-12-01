"""PUT command handlers for the public JSON API."""

import json
import logging

from django.contrib.auth.models import User, AnonymousUser
from django.db import transaction
from django.db.models import Prefetch
from django.http import HttpResponse, HttpRequest
from django.http.request import QueryDict

from viewer.models import Archive, ArchiveGroup, ArchiveGroupEntry, Gallery, WantedGallery
from viewer.utils.actions import event_log
from viewer.utils.functions import archive_group_entry_to_json, wanted_gallery_to_json
from viewer.views.api.errors import ApiError
from viewer.views.api.common import (
    _get_int,
    _get_int_from_data_or_body,
    apply_wanted_gallery_fields,
    apply_wanted_gallery_m2m_fields,
    gallery_by_gid_to_json,
    get_gallery_by_gid,
    get_str_from_data_or_body,
)

logger = logging.getLogger(__name__)

def handle_put_archive_group(request: HttpRequest, data: QueryDict, body: dict, user: User | AnonymousUser | None):
    from viewer.models import SavedFilterPreset
    from viewer.services.archive_groups import (
        clean_display_options,
        clean_dynamic_filter,
        serialize_archive_group,
        validate_dynamic_preset,
    )

    try:
        archive_group_id = _get_int(data, "archive-group")
    except ValueError:
        raise ApiError.not_found("ArchiveGroup does not exist.")
    try:
        with transaction.atomic():
            archive_group = ArchiveGroup.objects.select_for_update(of=("self",)).get(pk=archive_group_id)

            new_group_type = str(body.get("group_type", archive_group.group_type) or archive_group.group_type)
            if new_group_type not in ArchiveGroup.GroupType.values:
                raise ApiError.bad_request(f"Invalid group_type '{new_group_type}'. Must be 'static' or 'dynamic'.")

            new_public = bool(body["public"]) if "public" in body else archive_group.public
            archive_group.title = body["title"]
            archive_group.details = body.get("details", "")
            archive_group.position = body.get("position", archive_group.position)
            archive_group.public = new_public
            archive_group.group_type = new_group_type
            if "display_options" in body:
                try:
                    archive_group.display_options = clean_display_options(body.get("display_options"))
                except ValueError as exc:
                    raise ApiError.bad_request(str(exc))

            if new_group_type == ArchiveGroup.GroupType.DYNAMIC:
                has_preset_field = "filter_preset_id" in body or "filter_preset" in body
                raw_preset_id = body.get("filter_preset_id")
                if raw_preset_id is None and isinstance(body.get("filter_preset"), dict):
                    raw_preset_id = body["filter_preset"].get("id")

                if has_preset_field and raw_preset_id not in (None, ""):
                    try:
                        preset_pk = int(raw_preset_id)
                    except (TypeError, ValueError):
                        raise ApiError.bad_request("filter_preset_id must be an integer.")
                    preset = SavedFilterPreset.objects.filter(pk=preset_pk).first()
                    if preset is None:
                        raise ApiError.bad_request("SavedFilterPreset does not exist.")
                    try:
                        cleaned = validate_dynamic_preset(
                            preset, user, public=new_public, exclude_group_pk=archive_group.pk
                        )
                    except PermissionError as exc:
                        raise ApiError.forbidden(str(exc))
                    except ValueError as exc:
                        raise ApiError.bad_request(str(exc))
                    archive_group.filter_preset = preset
                    archive_group.filter_params = cleaned
                elif has_preset_field and raw_preset_id in (None, ""):
                    archive_group.filter_preset = None
                    raw_filter = body.get("filter_params", archive_group.filter_params) or {}
                    if not isinstance(raw_filter, dict):
                        raise ApiError.bad_request("filter_params must be a JSON object.")
                    try:
                        archive_group.filter_params = clean_dynamic_filter(
                            raw_filter, user, public=new_public, exclude_group_pk=archive_group.pk
                        )
                    except ValueError as exc:
                        raise ApiError.bad_request(str(exc))
                elif "filter_params" in body:
                    raw_filter = body.get("filter_params") or {}
                    if not isinstance(raw_filter, dict):
                        raise ApiError.bad_request("filter_params must be a JSON object.")
                    try:
                        archive_group.filter_params = clean_dynamic_filter(
                            raw_filter, user, public=new_public, exclude_group_pk=archive_group.pk
                        )
                    except ValueError as exc:
                        raise ApiError.bad_request(str(exc))
                elif archive_group.filter_preset_id is not None and archive_group.filter_preset is not None:
                    # Re-validate existing linked preset against potentially updated public flag.
                    try:
                        archive_group.filter_params = validate_dynamic_preset(
                            archive_group.filter_preset, user, public=new_public, exclude_group_pk=archive_group.pk
                        )
                    except PermissionError as exc:
                        raise ApiError.forbidden(str(exc))
                    except ValueError as exc:
                        raise ApiError.bad_request(str(exc))
                else:
                    try:
                        archive_group.filter_params = clean_dynamic_filter(
                            archive_group.filter_params or {},
                            user,
                            public=new_public,
                            exclude_group_pk=archive_group.pk,
                        )
                    except ValueError as exc:
                        raise ApiError.bad_request(str(exc))
            else:
                archive_group.filter_preset = None
                archive_group.filter_params = {}

            archive_group.save()

            if archive_group.is_static and "archive_group_entries" in body:
                body_entries = {
                    entry["id"]: entry for entry in body["archive_group_entries"] if entry.get("id") is not None
                }
                archive_group_entries = (
                    ArchiveGroupEntry.objects.filter(archive_group=archive_group)
                    .select_related("archive")
                    .select_for_update(of=("self",))
                )
                for entry in archive_group_entries:
                    if entry.pk in body_entries:
                        entry.title = body_entries[entry.pk]["title"]
                        entry.position = body_entries[entry.pk]["position"]

                        if entry.archive.id != body_entries[entry.pk]["archive"]["id"]:
                            try:
                                new_archive = Archive.objects.get(pk=body_entries[entry.pk]["archive"]["id"])
                                entry.archive = new_archive
                            except Archive.DoesNotExist:
                                pass

                        entry.save()

        archive_group = ArchiveGroup.objects.select_related("filter_preset").get(pk=archive_group.pk)
        payload = serialize_archive_group(
            archive_group,
            request,
            user_is_authenticated=True,
            user=user,
            include_entries=True,
        )
        response = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return HttpResponse(response, content_type="application/json; charset=utf-8")

    except ArchiveGroup.DoesNotExist:
        raise ApiError.not_found("ArchiveGroup does not exist.")


def handle_put_archive_group_entry(
    request: HttpRequest, data: QueryDict, body: dict, user: User | AnonymousUser | None
):
    try:
        archive_group_entry_id = _get_int(data, "archive-group-entry")
    except ValueError:
        raise ApiError.not_found("ArchiveGroupEntry does not exist.")
    try:
        with transaction.atomic():
            archive_group_entry = (
                ArchiveGroupEntry.objects.select_related("archive", "archive_group")
                .prefetch_related(
                    Prefetch(
                        "archive__tags",
                    )
                )
                .select_for_update(of=("self",))
                .get(pk=archive_group_entry_id)
            )
            if archive_group_entry.archive_group.is_dynamic:
                raise ApiError.bad_request("Cannot modify manual entries on a dynamic archive group.")

            archive_group_entry.title = body["title"]
            archive_group_entry.position = body["position"]

            if archive_group_entry.archive.id != body["archive"]["id"]:
                try:
                    new_archive = Archive.objects.get(pk=body["archive"]["id"])
                    archive_group_entry.archive = new_archive
                except Archive.DoesNotExist:
                    pass

            archive_group_entry.save()

            response = json.dumps(
                archive_group_entry_to_json(archive_group_entry, True, request),
                sort_keys=True,
                ensure_ascii=False,
            )

            return HttpResponse(response, content_type="application/json; charset=utf-8")

    except ArchiveGroupEntry.DoesNotExist:
        raise ApiError.not_found("ArchiveGroupEntry does not exist.")


def handle_put_wanted_gallery(
    request: HttpRequest, data: QueryDict, body: dict, user: User | AnonymousUser | None
):
    try:
        wanted_gallery_id = _get_int_from_data_or_body(data, "wanted-gallery", body)
    except (ValueError, TypeError):
        raise ApiError.not_found("WantedGallery does not exist.")

    try:
        with transaction.atomic():
            wanted_gallery = WantedGallery.objects.select_for_update(of=("self",)).get(pk=wanted_gallery_id)
            apply_wanted_gallery_fields(wanted_gallery, body, is_create=False)
            wanted_gallery.save()
            apply_wanted_gallery_m2m_fields(wanted_gallery, body)
            wanted_gallery.save()

        updated_wanted_gallery = (
            WantedGallery.objects.prefetch_related(
                "wanted_tags",
                "unwanted_tags",
                "wanted_providers",
                "unwanted_providers",
                "categories",
            ).get(pk=wanted_gallery_id)
        )

        response_data = wanted_gallery_to_json(
            updated_wanted_gallery,
            request=request,
            user_is_authenticated=True,
        )
        response_data["result"] = "success"
        return HttpResponse(
            json.dumps(response_data, sort_keys=True, ensure_ascii=False),
            content_type="application/json; charset=utf-8",
        )

    except WantedGallery.DoesNotExist:
        raise ApiError.not_found("WantedGallery does not exist.")
    except Exception as e:
        logger.exception("Error updating WantedGallery: %s", e)
        raise ApiError.bad_request(f"Error updating WantedGallery: {str(e)}")


VALID_GALLERY_STATUS_ACTIONS = {
    "deleted": ("viewer.mark_delete_gallery", "MARK_DELETE_GALLERY", "deleted"),
    "denied": ("viewer.approve_gallery", "MARK_DENIED_GALLERY", "success"),
    "normal": ("viewer.mark_delete_gallery", "MARK_NORMAL_GALLERY", "success"),
}


def _validate_gallery_status_request(data: QueryDict, body: dict, user: User | AnonymousUser | None) -> tuple[str, str]:
    raw_status = get_str_from_data_or_body(data, body, "status").lower()
    if raw_status not in VALID_GALLERY_STATUS_ACTIONS:
        raise ApiError.bad_request("Invalid status. Must be one of: deleted, denied, normal.")
    required_perm, _, _ = VALID_GALLERY_STATUS_ACTIONS[raw_status]
    if not user or not user.has_perm(required_perm):
        raise ApiError.forbidden()
    reason = get_str_from_data_or_body(data, body, "reason")[:200]
    return raw_status, reason


def _apply_gallery_status(
    gallery_pk: int,
    status: str,
    reason: str,
    user: User | AnonymousUser | None,
) -> HttpResponse:
    _, event_action, event_result = VALID_GALLERY_STATUS_ACTIONS[status]
    try:
        with transaction.atomic():
            gallery = Gallery.objects.select_for_update(of=("self",)).get(pk=gallery_pk)
            if status == "deleted":
                gallery.mark_as_deleted()
            elif status == "denied":
                gallery.mark_as_denied()
            elif status == "normal":
                gallery.mark_as_normal()
            if user and getattr(user, "is_authenticated", False):
                event_log(user, event_action, content_object=gallery, result=event_result, reason=reason)
    except Gallery.DoesNotExist:
        raise ApiError.not_found("Gallery does not exist.")

    logger.info(
        "User %s: Gallery %s (gid=%s) marked as %s%s",
        getattr(user, "username", "anonymous"),
        gallery.get_absolute_url(),
        gallery.gid,
        status,
        f", reason: {reason}" if reason else "",
    )

    response_data = gallery_by_gid_to_json(gallery, user_is_authenticated=True)
    response_data["result"] = "success"
    return HttpResponse(
        json.dumps(response_data, sort_keys=True, ensure_ascii=False),
        content_type="application/json; charset=utf-8",
    )


def handle_put_gid(request: HttpRequest, data: QueryDict, body: dict, user: User | AnonymousUser | None):
    status, reason = _validate_gallery_status_request(data, body, user)

    gallery = get_gallery_by_gid(data, body)
    if not gallery:
        raise ApiError.not_found("Gallery does not exist.")

    return _apply_gallery_status(gallery.pk, status, reason, user)


def handle_put_gallery(request: HttpRequest, data: QueryDict, body: dict, user: User | AnonymousUser | None):
    status, reason = _validate_gallery_status_request(data, body, user)

    try:
        gallery_id = _get_int_from_data_or_body(data, "gallery", body)
    except (ValueError, TypeError):
        raise ApiError.not_found("Gallery does not exist.")

    return _apply_gallery_status(gallery_id, status, reason, user)


