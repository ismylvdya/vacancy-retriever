import ssl
from contextlib import closing

import httpx
import pytest
from pydantic import ValidationError

from vacancy_retriever.collectors.http import PoliteHttpClient
from vacancy_retriever.config import SourcesFile


def test_source_proxy_routes_only_the_configured_https_host(monkeypatch):
    proxy_url = "socks5://127.0.0.1:52872"

    def proxy_transport(*, proxy, verify):
        assert proxy == proxy_url
        assert verify is not False
        return httpx.MockTransport(lambda request: httpx.Response(200, text="proxied"))

    monkeypatch.setattr(httpx, "HTTPTransport", proxy_transport)
    direct = httpx.MockTransport(lambda request: httpx.Response(200, text="direct"))
    with closing(PoliteHttpClient(0, 0, transport=direct,
                                  source_proxies={"changellenge.com": proxy_url})) as client:
        assert client.get_text("https://changellenge.com/vacancy/") == "proxied"
        assert client.get_text("https://youngjunior.ru/api/vacancies/") == "direct"
        assert client.get_text("https://other.changellenge.com/") == "direct"


def test_source_ca_is_used_only_for_its_exact_https_hosts(config, monkeypatch):
    proxies = config.sources.source_proxies
    bank_hosts = {"job.mtsbank.ru", "www.tbank.ru"}
    system_trust = object()
    contexts = {}

    def proxy_transport(*, proxy, verify):
        def respond(request):
            assert proxy == proxies[request.url.host]
            contexts[request.url.host] = verify
            return httpx.Response(200, text="proxied")

        return httpx.MockTransport(respond)

    monkeypatch.setattr("vacancy_retriever.collectors.http._system_trust", lambda: system_trust)
    monkeypatch.setattr(httpx, "HTTPTransport", proxy_transport)
    direct = httpx.MockTransport(lambda request: httpx.Response(200, text="direct"))
    with closing(PoliteHttpClient(0, 0, transport=direct, source_proxies=proxies,
                                  source_ca_files=config.source_ca_files)) as client:
        for host in (*sorted(bank_hosts), "changellenge.com", "youngjunior.ru"):
            assert client.get_text(f"https://{host}/") == "proxied"
        for url in ("https://tbank.ru/", "https://sub.www.tbank.ru/", "http://www.tbank.ru/", "https://example.org/"):
            assert client.get_text(url) == "direct"

    for host, context in contexts.items():
        if host in bank_hosts:
            assert isinstance(context, ssl.SSLContext)
            assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
            assert context.cert_store_stats()["x509_ca"] == 1
        else:
            assert context is system_trust


def test_source_ca_rejects_wildcard_hosts():
    with pytest.raises(ValidationError, match="source_ca_bundles"):
        SourcesFile(sources=[], source_ca_bundles={"*.tbank.ru": "certificate.pem"})
