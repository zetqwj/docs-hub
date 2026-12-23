"""Keep authenticated requests on the configured gateway."""
import urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def open_gateway(request, *, timeout):
    return urllib.request.build_opener(_NoRedirect()).open(request, timeout=timeout)
