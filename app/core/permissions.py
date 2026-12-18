from typing import Any

from bson import ObjectId

from app.core.exceptions import (
    EmailNotVerifiedException,
    ForbiddenException,
    NotFoundException,
)
from app.enums.user import UserRole, UserStatus


def assert_active_user(user: dict[str, Any]) -> None:
    if user.get("status") != UserStatus.ACTIVE:
        raise ForbiddenException(message="This account is inactive or suspended.")


def assert_verified_user(user: dict[str, Any]) -> None:
    if not user.get("is_verified", False):
        raise EmailNotVerifiedException()


def assert_admin_user(user: dict[str, Any]) -> None:
    if user.get("role") != UserRole.ADMIN:
        raise ForbiddenException(message="Administrator privileges are required.")


def assert_resource_owner(
    resource: dict[str, Any] | None,
    user_id: ObjectId | str,
    *,
    owner_field: str = "user_id",
    not_found_message: str = "Resource not found",
) -> dict[str, Any]:
    """Enforce ownership; return 404 when missing or owned by another user to avoid IDOR leaks."""
    if resource is None:
        raise NotFoundException(message=not_found_message)
    if str(resource.get(owner_field)) != str(user_id):
        raise NotFoundException(message=not_found_message)
    return resource
