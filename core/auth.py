"""Xác thực JWT và phân quyền cho Custom User Model của FDSS."""
from datetime import datetime, timedelta, timezone as dt_timezone

import jwt
from django.conf import settings
from rest_framework import authentication, exceptions, permissions

from core.models import User

JWT_ALGORITHM = 'HS256'
JWT_EXPIRY_HOURS = 24


def create_access_token(user: User) -> str:
    """Sinh JWT access token (HS256) cho người dùng đã xác thực."""
    now = datetime.now(dt_timezone.utc)
    payload = {
        'user_id': user.id,
        'username': user.username,
        'role': user.role,
        'iat': now,
        'exp': now + timedelta(hours=JWT_EXPIRY_HOURS),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> dict:
    """Giải mã và kiểm tra tính hợp lệ của JWT access token."""
    try:
        return jwt.decode(token, settings.SECRET_KEY, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError as exc:
        raise exceptions.AuthenticationFailed('Token đã hết hạn, vui lòng đăng nhập lại.') from exc
    except jwt.InvalidTokenError as exc:
        raise exceptions.AuthenticationFailed('Token không hợp lệ.') from exc


class JWTAuthentication(authentication.BaseAuthentication):
    """Đọc Bearer JWT token từ header Authorization và gắn User vào request."""

    keyword = 'Bearer'

    def authenticate(self, request):
        auth_header = authentication.get_authorization_header(request).decode('utf-8')
        if not auth_header:
            return None

        parts = auth_header.split()
        if len(parts) != 2 or parts[0].lower() != self.keyword.lower():
            return None

        payload = decode_access_token(parts[1])
        user_id = payload.get('user_id')
        if not user_id:
            raise exceptions.AuthenticationFailed('Token thiếu thông tin người dùng.')

        try:
            user = User.objects.get(id=user_id)
        except User.DoesNotExist as exc:
            raise exceptions.AuthenticationFailed('Người dùng không tồn tại.') from exc

        if not user.is_active:
            raise exceptions.AuthenticationFailed('Tài khoản đã bị vô hiệu hóa.')

        return (user, payload)

    def authenticate_header(self, request):
        return self.keyword


class IsOfficerOrAdmin(permissions.BasePermission):
    """Chỉ cho phép quản lý & vận hành cấp cao (Officer, Admin)."""

    ALLOWED_ROLES = {'Admin', 'Officer'}

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        return bool(user and getattr(user, 'is_authenticated', False) and user.role in self.ALLOWED_ROLES)


class IsStaffReadOnlyOrOfficer(permissions.BasePermission):
    """Admin/Officer toàn quyền; Staff chỉ được Xem (SAFE_METHODS), cấm Tạo/Sửa/Xóa cấu hình mạng."""

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        if not (user and getattr(user, 'is_authenticated', False)):
            return False
        if user.role in {'Admin', 'Officer'}:
            return True
        if user.role == 'Staff':
            return request.method in permissions.SAFE_METHODS
        return False


class IsStaffReadUpdateOrOfficer(permissions.BasePermission):
    """Admin/Officer toàn quyền; Staff chỉ được Xem (GET) và Sửa (PUT/PATCH), cấm Tạo/Xóa."""

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        if not (user and getattr(user, 'is_authenticated', False)):
            return False
        if user.role in {'Admin', 'Officer'}:
            return True
        if user.role == 'Staff':
            return request.method in (*permissions.SAFE_METHODS, 'PUT', 'PATCH')
        return False


class IsStaffCreateReadOrOfficer(permissions.BasePermission):
    """Admin/Officer toàn quyền; Staff được Xem/Tạo/Sửa dữ liệu thực địa & báo cáo, cấm Xóa."""

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        if not (user and getattr(user, 'is_authenticated', False)):
            return False
        if user.role in {'Admin', 'Officer'}:
            return True
        if user.role == 'Staff':
            return request.method in (*permissions.SAFE_METHODS, 'POST', 'PUT', 'PATCH')
        return False


class IsAdminRole(permissions.BasePermission):
    """Chỉ cho phép quản trị viên (Admin)."""

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        return bool(user and getattr(user, 'is_authenticated', False) and user.role == 'Admin')
