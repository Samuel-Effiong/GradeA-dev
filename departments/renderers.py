from rest_framework.renderers import JSONRenderer

from users.renderers import APIJSONRenderer, api_response, is_error_response


class EmptyListJSONRenderer(APIJSONRenderer):
    """The house envelope, with an empty list sent as `[]` (FR-G-07).

    `api_response` sends every empty value as `{}`; that stays so everywhere
    else (owner, 2026-12-02: this endpoint only).
    """

    def render(self, data, accepted_media_type=None, renderer_context=None):
        response = (renderer_context or {}).get("response")
        if response is None or is_error_response(response) or data != []:
            return super().render(data, accepted_media_type, renderer_context)
        payload = api_response(success=True, message="Request Successful")
        payload["data"] = []
        return JSONRenderer.render(self, payload, accepted_media_type, renderer_context)
