"""An unknown address or a wrong method: JSON under /api/v1, a page elsewhere.

The /api page says every API error is JSON; a typo in an endpoint's path or a
GET to a POST endpoint is an API error too. A person who follows a dead link
gets the site's message page, with the nav and a way back, rather than the
bare server text.
"""
import pytest


@pytest.mark.parametrize("method,path,status", [
    ("POST", "/api/v1/nope", 404),
    ("GET", "/api/v1/nope", 404),
    ("GET", "/api/v1/merge", 405),
    ("PUT", "/api/v1/watermark", 405),
])
def test_api_errors_are_json(client, method, path, status):
    response = client.open(path, method=method)
    assert response.status_code == status
    assert response.is_json
    assert response.get_json()["error"]


def test_api_405_names_the_allowed_method(client):
    response = client.get("/api/v1/merge")
    assert "POST" in response.headers["Allow"]


def test_an_unknown_page_is_the_message_page(client):
    response = client.get("/no-such-page", headers={"Accept": "text/html"})
    assert response.status_code == 404
    body = response.get_data(as_text=True)
    assert "Page not found" in body
    assert 'href="/"' in body
    assert "The requested URL was not found on the server" not in body


def test_a_wrong_method_on_a_page_is_the_message_page(client):
    response = client.post("/healthz-nope")
    assert response.status_code == 404
    response = client.open("/pricing", method="DELETE")
    assert response.status_code == 405
    assert "GET" in response.headers["Allow"]
    assert "Method Not Allowed" not in response.get_data(as_text=True)


def test_a_404_carries_no_page_meta(client):
    # /connect is a listed page while the connector is on; while it is off,
    # its 404 must not describe it.
    response = client.get("/connect")
    assert response.status_code == 404
    body = response.get_data(as_text=True)
    assert 'rel="canonical"' not in body and "og:title" not in body
