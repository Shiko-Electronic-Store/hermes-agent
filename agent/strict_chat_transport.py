"""Direct, TLS-only OpenAI-compatible transport for deployment-pinned providers."""
from urllib.parse import urlsplit

import httpx

from agent import process_bootstrap
from hermes_cli.managed_scope import (STRICT_CHAT_BASE, load_managed_provider_policy,
                                      requires_managed_provider_policy)

# This direct integration must not become a generic relay when its policy disappears.
REQUESTY_CHAT_BASE = 'https://router.requesty.ai/v1'
_REQUIRED_DIRECT_BASES = {'requesty': REQUESTY_CHAT_BASE}


class StrictChatTransportError(RuntimeError):
    """A pinned route cannot use an alternate client or destination."""


def _managed_bases() -> dict:
    bases = load_managed_provider_policy().get('strict_chat_bases', {})
    return bases if isinstance(bases, dict) else {}


def strict_chat_base(provider: str | None) -> str | None:
    """Read only administrator-owned configuration, never merged profile YAML."""
    required = _REQUIRED_DIRECT_BASES.get(provider or '')
    if required is not None:
        if not requires_managed_provider_policy():
            return required
        try:
            if load_managed_provider_policy(require_current=True).get('strict_chat_bases', {}).get(provider) == required:
                return required
        except ValueError:
            pass
        raise StrictChatTransportError('Direct provider requires an exact administrator-managed HTTPS route')
    bases = _managed_bases()
    if provider not in bases:
        return None
    return _validate_strict_base(bases[provider])


def strict_chat_base_for_url(url: str) -> str | None:
    """Base for metadata callers which only know the effective endpoint."""
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    for provider, base in _REQUIRED_DIRECT_BASES.items():
        if host == urlsplit(base).hostname:
            return strict_chat_base(provider)
    bases = _managed_bases()
    for base in bases.values():
        if host and host == urlsplit(base).hostname:
            return _validate_strict_base(base)
    return None


def _validate_strict_base(base: object) -> str:
    if not isinstance(base, str) or not STRICT_CHAT_BASE.fullmatch(base):
        raise StrictChatTransportError('Invalid managed HTTPS chat base')
    return base


def pin_chat_base(expected: str, actual: object) -> None:
    if actual not in (expected, expected + '/'):
        raise StrictChatTransportError('Provider route differs from its managed HTTPS chat base')


def strict_http_client(base: str, *, api_key: str | None = None,
                       timeout: float | httpx.Timeout | None = 20.0, raw_response: bool = False) -> httpx.Client:
    host = urlsplit(base).hostname

    def guard(request: httpx.Request) -> None:
        url = request.url
        if (url.scheme != 'https' or url.host != host or url.port not in (None, 443)
                or url.userinfo or url.query or url.fragment
                or (request.method, url.path) not in {('POST', '/v1/chat/completions'), ('GET', '/v1/models')}):
            raise StrictChatTransportError('Request is outside the managed HTTPS origin')
        # OpenAI merges OPENAI_CUSTOM_HEADERS even with explicit client options.
        # Replace all headers at the wire boundary, not just Authorization.
        request.headers = httpx.Headers({'Host': str(host), 'Accept': 'application/json'})
        if request.method == 'POST':
            request.headers['Content-Type'] = 'application/json'
            request.headers['Content-Length'] = str(len(request.content))
            if raw_response:
                # The SDK consults its marker after the transport returns too.
                request.headers['X-Stainless-Raw-Response'] = 'true'
        if api_key is not None:
            request.headers['Authorization'] = f'Bearer {api_key}'

    return httpx.Client(verify=True, trust_env=False, follow_redirects=False, timeout=timeout,
                        event_hooks={'request': [guard]})


def fetch_pinned_models(base: str, *, api_key: str | None = None, timeout: float = 10.0) -> list[dict] | None:
    """One exact-origin catalog response; neither SDK nor provider hooks can substitute the result."""
    with strict_http_client(base, api_key=api_key, timeout=timeout) as client:
        response = client.get(base + '/models')
        if response.status_code != 200:
            return None
        data = response.json()
        rows = data.get('data') if isinstance(data, dict) else None
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else None


def strict_openai_client(base: str, *, api_key: object, timeout: float | httpx.Timeout | None = 20.0,
                         raw_response: bool = False):
    if not isinstance(api_key, str) or not api_key.strip():
        raise StrictChatTransportError('Pinned provider requires a scoped API credential')
    # Neither the SDK's default client nor environment-selected proxy/credentials may
    # replace this construction, including when the caller rebuilds or rotates its key.
    error = 'Unable to construct strict provider transport'
    try:
        http = strict_http_client(base, api_key=api_key, timeout=timeout, raw_response=raw_response)
    except Exception:
        raise StrictChatTransportError(error) from None
    try:
        return process_bootstrap.OpenAI(
            base_url=base, api_key=api_key, http_client=http, max_retries=0,
            admin_api_key='', organization='', project='', webhook_secret='', timeout=timeout,
        )
    except Exception:
        http.close()
        raise StrictChatTransportError(error) from None
