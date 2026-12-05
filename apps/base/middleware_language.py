"""V126: use the signed-in user's chosen language (UserProfile.language) for the request."""
from django.utils import translation

from .i18n import user_language


class UserLanguageMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        language = user_language(user) if getattr(user, "is_authenticated", False) else "en"
        translation.activate(language)
        request.LANGUAGE_CODE = language
        response = self.get_response(request)
        response.headers.setdefault("Content-Language", language)
        translation.deactivate()
        return response
