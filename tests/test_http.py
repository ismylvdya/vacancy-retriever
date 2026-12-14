from contextlib import closing

import httpx

from vacancy_retriever.collectors.http import PoliteHttpClient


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
