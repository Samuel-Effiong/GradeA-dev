from rest_framework.renderers import JSONRenderer

from users.renderers import APIJSONRenderer, api_response, is_error_response


class EmptyListJSONRenderer(APIJSONRenderer):
    """The house envelope, with a GET's empty list sent as `[]` (FR-G-07).

    Used by the two department lists only: `GET departments` and
    `GET school-admin/departments` (owner, 2026-12-02). `api_response` sends
    every empty value as `{}`; that stays so everywhere else, and for every
    other reply of these two views.
    """

    def render(self, data, accepted_media_type=None, renderer_context=None):
        context = renderer_context or {}
        response, request = context.get("response"), context.get("request")
        if (
            response is None
            or request is None
            or request.method != "GET"
            or is_error_response(response)
            or data != []
        ):
            return super().render(data, accepted_media_type, renderer_context)
        payload = api_response(success=True, message="Request Successful")
        payload["data"] = []
        return JSONRenderer.render(self, payload, accepted_media_type, renderer_context)
