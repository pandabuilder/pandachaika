"""JSON API endpoints for SavedFilterPreset ("Smart Views") CRUD."""

from __future__ import annotations

import json
import logging
import typing

from django.http import HttpRequest, JsonResponse

from viewer.models import SavedFilterPreset
from viewer.services.filter_presets import (
    can_create_preset,
    can_edit_preset,
    can_share_preset,
    can_use_preset,
    preset_to_json,
    validate_and_save_preset,
    visible_presets,
)
from viewer.utils.actions import event_log
from viewer.utils.requests import double_check_auth

logger = logging.getLogger(__name__)


def _parse_bool(value: typing.Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() not in ("", "0", "false", "off", "no")


def _parse_payload(request: HttpRequest) -> dict[str, typing.Any]:
    content_type = (request.content_type or "").lower()
    if "application/json" in content_type or request.method in ("PUT", "PATCH"):
        raw = request.body.decode("utf-8", errors="replace").strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError as e:
            raise ValueError("Invalid JSON body.") from e
        if not isinstance(parsed, dict):
            raise ValueError("Request body must be a JSON object.")
        return parsed
    # Form-encoded POST fallback
    payload: dict[str, typing.Any] = {k: v for k, v in request.POST.items()}
    if "filter_params" in payload and isinstance(payload["filter_params"], str):
        try:
            payload["filter_params"] = json.loads(payload["filter_params"])
        except ValueError as e:
            raise ValueError("Invalid filter_params JSON.") from e
    return payload


def filter_presets_api(request: HttpRequest) -> JsonResponse:
    """List (GET) or create (POST) saved filter presets."""
    authenticated, user = double_check_auth(request)
    if request.method == "GET":
        target = (request.GET.get("target") or SavedFilterPreset.Target.ARCHIVE).strip()
        if target == "all":
            all_presets = []
            for t in SavedFilterPreset.Target.values:
                all_presets.extend(visible_presets(user, target=t, allow_public_for_anonymous=not authenticated))
            return JsonResponse(
                {
                    "target": "all",
                    "presets": [preset_to_json(p, user) for p in all_presets],
                    "is_staff": bool(authenticated and getattr(user, "is_staff", False)),
                }
            )
        if target not in SavedFilterPreset.Target.values:
            return JsonResponse({"error": f"Unknown target '{target}'."}, status=400)
        if not authenticated and target != SavedFilterPreset.Target.ARCHIVE:
            return JsonResponse({"error": "Authentication required."}, status=403)
        presets = visible_presets(user, target=target, allow_public_for_anonymous=not authenticated)
        return JsonResponse(
            {
                "target": target,
                "presets": [preset_to_json(p, user) for p in presets],
                "can_create": can_create_preset(user, target),
                "can_share": can_share_preset(user, target),
                "is_staff": bool(authenticated and getattr(user, "is_staff", False)),
            }
        )

    if request.method == "POST":
        if not authenticated or user is None:
            return JsonResponse({"error": "Authentication required."}, status=403)
        try:
            payload = _parse_payload(request)
        except ValueError as e:
            return JsonResponse({"error": str(e)}, status=400)

        target = str(payload.get("target") or SavedFilterPreset.Target.ARCHIVE).strip()
        filter_params = payload.get("filter_params")
        if not isinstance(filter_params, dict):
            return JsonResponse({"error": "filter_params must be an object."}, status=400)

        try:
            preset = validate_and_save_preset(
                user=user,
                target=target,
                name=str(payload.get("name", "") or ""),
                description=str(payload.get("description", "") or ""),
                filter_params=filter_params,
                is_shared=_parse_bool(payload.get("is_shared")),
                is_public=_parse_bool(payload.get("is_public")),
                pin_to_report=_parse_bool(payload.get("pin_to_report")),
                position=payload.get("position", 0),
            )
        except PermissionError as e:
            return JsonResponse({"error": str(e)}, status=403)
        except ValueError as e:
            return JsonResponse({"error": str(e)}, status=400)

        event_log(user, "CREATE_FILTER_PRESET", content_object=preset, result="created")
        logger.info("User %s created filter preset #%d (%s)", user.username, preset.pk, preset.slug)
        return JsonResponse({"preset": preset_to_json(preset, user)}, status=201)

    return JsonResponse({"error": "Method not allowed."}, status=405)


def filter_preset_detail_api(request: HttpRequest, pk: int) -> JsonResponse:
    """Read (GET), update (PUT/PATCH), or delete (DELETE) a single saved filter preset."""
    authenticated, user = double_check_auth(request)
    preset = SavedFilterPreset.objects.select_related("owner").filter(pk=pk).first()
    if preset is None:
        return JsonResponse({"error": "Filter preset not found."}, status=404)

    if request.method == "GET":
        if not can_use_preset(preset, user, allow_public_for_anonymous=not authenticated):
            return JsonResponse({"error": "Filter preset not found."}, status=404)
        return JsonResponse({"preset": preset_to_json(preset, user)})

    if not authenticated or user is None:
        return JsonResponse({"error": "Authentication required."}, status=403)

    if not can_edit_preset(preset, user):
        return JsonResponse({"error": "You don't have permission to modify this preset."}, status=403)

    if request.method in ("PUT", "PATCH"):
        try:
            payload = _parse_payload(request)
        except ValueError as e:
            return JsonResponse({"error": str(e)}, status=400)

        filter_params = payload.get("filter_params", preset.filter_params)
        if not isinstance(filter_params, dict):
            return JsonResponse({"error": "filter_params must be an object."}, status=400)

        try:
            updated = validate_and_save_preset(
                user=user,
                target=preset.target,
                name=str(payload["name"]) if "name" in payload else preset.name,
                description=str(payload["description"]) if "description" in payload else preset.description,
                filter_params=filter_params,
                is_shared=_parse_bool(payload["is_shared"]) if "is_shared" in payload else preset.is_shared,
                is_public=_parse_bool(payload["is_public"]) if "is_public" in payload else preset.is_public,
                pin_to_report=(
                    _parse_bool(payload["pin_to_report"]) if "pin_to_report" in payload else preset.pin_to_report
                ),
                position=payload.get("position", preset.position),
                preset=preset,
            )
        except PermissionError as e:
            return JsonResponse({"error": str(e)}, status=403)
        except ValueError as e:
            return JsonResponse({"error": str(e)}, status=400)

        event_log(user, "UPDATE_FILTER_PRESET", content_object=updated, result="updated")
        logger.info("User %s updated filter preset #%d (%s)", user.username, updated.pk, updated.slug)
        return JsonResponse({"preset": preset_to_json(updated, user)})

    if request.method == "DELETE":
        slug = preset.slug
        preset_id = preset.pk
        event_log(user, "DELETE_FILTER_PRESET", content_object=preset, result="deleted", data=slug)
        preset.delete()
        logger.info("User %s deleted filter preset #%d (%s)", user.username, preset_id, slug)
        return JsonResponse({"deleted": True, "id": preset_id})

    return JsonResponse({"error": "Method not allowed."}, status=405)
