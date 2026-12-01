"""Standalone discovery, REST wire compatibility, and profile security contracts."""

from __future__ import annotations

import json
import shutil
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, quote_plus, urlsplit

import pytest

from agent.secret_scope import (
    is_multiplex_active,
    reset_secret_scope,
    set_multiplex_active,
    set_secret_scope,
)
from hermes_cli.plugins import PluginManager
from tools.registry import registry


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
# Public IP literals pass Hermes's URL safety check without a DNS lookup, so the tests run
# offline. Nothing is sent to these addresses: every request goes to the local test server.
PAGE_URL = "https://93.184.216.34/article"
BLOCKED_URL = "https://93.184.216.35/private"
FILE_URL = "file:///srv/article.html"
SCOPED_TOKEN = "scope/token+key"
TOOL_NAMES = {
    "mrscraper_status", "mrscraper_scrape_html", "mrscraper_scrape_markdown",
    "mrscraper_get_screenshot", "mrscraper_scrape_brand", "mrscraper_scrape_json",
    "mrscraper_web_search",
}
SHARED_DEFAULTS = {"timeout": "300", "saveResult": "true", "maxAge": "0"}
LOADING_DEFAULTS = {"warmStart": "false", "blockResources": "false"}
COOKIE = "cookie_name=value"
ENCODED_PAGE_URL = quote_plus(PAGE_URL)
REMOVED = (
    "super", "wait_until", "proxy_country", "proxy", "return_cookie", "markdown",
    "save_result", "action",
)
# Standard texts from the MrScraper service reference v1.3, copied verbatim.
SERVICE_DESCRIPTIONS = {
    "mrscraper_status": "Return the raw account status API response without summarizing, redacting body fields, or adding calculated fields.",
    "mrscraper_scrape_html": "Retrieve the raw HTML of a page. Browser rendering is optional.",
    "mrscraper_scrape_markdown": "Retrieve a page as clean Markdown. Browser rendering is optional.",
    "mrscraper_get_screenshot": "Capture a base64 PNG screenshot of the full page, the first viewport, or a custom viewport. Browser rendering is always enabled.",
    "mrscraper_scrape_brand": "Extract a website's colors, typography, logos, and social links as JSON.",
    "mrscraper_scrape_json": "Extract structured JSON from a page using a natural-language prompt.",
    "mrscraper_web_search": "Search the web and return ranked results with titles, URLs, descriptions, and sources.",
}
STANDARD = {
    "url": "Absolute HTTP or HTTPS URL of the page to process.",
    "prompt": "Describe the data shape you want back (e.g. fields like title, price, rating). This prompt only parses the scraped content. It cannot instruct the scraper flow itself.",
    "html": "Whether to include the page HTML in the response.",
    "browser_rendering": "Whether to load the page in a browser: true enables it, false disables it unless required. Omit to try without a browser first and switch automatically if blocked. waitForSelector forces true.",
    "timeout": "Maximum seconds to wait for the page to fully load before the request times out. Increase for slow or complex pages.",
    "warm_start": "Warm up session before going directly to the target URL.",
    "block_resources": "Block images, fonts, and stylesheets from loading. Speeds up scraping and reduces bandwidth usage.",
    "wait_for_selector": "Pause until a specific CSS selector or text appears on the page. Useful for content that loads asynchronously after the initial page load. Requires a rendered page. Setting this parameter automatically forces browserRendering to true.",
    "geo_code": "Two-letter country code to load the page from, sent in lowercase.",
    "max_age": "Return a cached result of the same request when it is newer than the selected age. Set to 0 to always fetch fresh results. A cached result costs the same tokens as the original scrape.",
    "max_retries": "Maximum number of retries, as a non-negative integer. Omit this parameter for no limit.",
    "token_cap": "Maximum total tokens the scrape and its retries can use. Automatic retries are bounded by this cap, so the total tokens for a single run stay at or below the value you set. Omit for no limit.",
    "cookies": "Cookies to send to the target site, as name=value pairs separated by semicolons (URL-encoded), for pages behind a login session. The gateway sends them as the Cookie header and never forwards the parameter itself. A standard Cookie request header works too; this parameter wins when both are sent. Requests with cookies skip the result cache.",
    "screenshot_capture": "Capture a screenshot too (forces browser rendering). Set to true to include a screenshot, or false (default) for none.",
    "screenshot_area": "full (default) captures the entire scroll height, top captures the first viewport, or a custom size WIDTHxHEIGHT with optional -ZOOM, e.g. 1280x800 or 1920x1080-75. Width/height 100 to 3840, zoom 25 to 300.",
    "include_screenshot": "Whether to include a base64 screenshot in the response.",
    "query": "Search query text, trimmed before sending, containing 1 to 1000 characters.",
    "country": "Two-letter country code to search from, sent in lowercase.",
    "num_results": "Number of search results to request, as an integer from 10 to 100. Fewer results may be returned.",
}
SCREENSHOT_TEXT = {
    "mrscraper_scrape_html": "screenshot_capture",
    "mrscraper_get_screenshot": "screenshot_area",
    "mrscraper_scrape_json": "include_screenshot",
}


def _kind(query: dict, body: dict | None) -> str:
    action = query.get("action", [None])[0]
    if action == "websearch":
        return "search"
    if action == "brand-scraping":
        return "brand"
    if query.get("agent") == ["general"] or (body or {}).get("agent") == "general":
        return "json"
    if query.get("markdown") == ["true"]:
        return "markdown"
    if query.get("html") == ["true"]:
        return "html_screenshot" if query.get("screenshot") == ["true"] else "html"
    return "screenshot"


@pytest.fixture
def installed_plugin(tmp_path, monkeypatch):
    """Use the external install path and actual HTTP, with no paid-service calls."""
    home = tmp_path / ".hermes"
    plugin_dir = home / "plugins" / "mrscraper"
    # Copy only the plugin itself: never a local .env (it may hold a real token), live-call
    # results, or tool caches.
    shutil.copytree(
        PLUGIN_ROOT,
        plugin_dir,
        ignore=shutil.ignore_patterns(
            "tests", "__pycache__", ".git", ".pytest_cache", ".env", ".env.*", "test-results",
            ".ruff_cache",
        ),
    )
    (home / "config.yaml").write_text(
        "plugins:\n  enabled: [mrscraper]\n"
        "security:\n  website_blocklist:\n    enabled: true\n"
        "    domains: ['93.184.216.35']\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("MRSCRAPER_API_TOKEN", "another-profile-token")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    was_multiplex = is_multiplex_active()
    set_multiplex_active(True)
    secret_scope = set_secret_scope({"MRSCRAPER_API_TOKEN": SCOPED_TOKEN})
    requests_seen = []
    http_timeouts = []
    json_type = "application/json; charset=utf-8"
    responses = {
        "html": (200, "<h1>Local page</h1>", "text/html; charset=utf-8"),
        "html_screenshot": (200, {
            "html": "<h1>Local page</h1>", "screenshot": "BASE64_PNG_DATA",
        }, json_type),
        "markdown": (200, "# Local page", "text/markdown; charset=utf-8"),
        "screenshot": (200, {
            "html": "<h1>Local page</h1>", "screenshot": "BASE64_PNG_DATA",
            "markdown": "# Local page",
        }, json_type),
        "brand": (200, {"data": {
            "job_id": "JOB_ID", "status": "succeeded", "url": PAGE_URL,
            "brand": {"name": "Fixture", "colors": {"text": "#222222"}}, "error": None,
        }, "message": "Brand completed"}, "application/json"),
        "json": (200, {"success": True, "data": [{"title": "Item", "price": "10.00"}],
                       "status": "Results ready", "html": "", "screenshot": ""},
                 "application/json"),
        "search": (200, {"success": True, "message": "Search completed", "data": [
            {"rank": 7, "title": "First", "url": PAGE_URL,
             "description": "First result", "source": "example.com"},
            {"rank": 8, "title": "Second", "url": "https://93.184.216.34/second"},
        ], "tokenUsage": 1}, json_type),
        "account": (200, {"message": "Account", "data": {
            "stripeStatus": "active", "tokenLimit": 100, "tokenUsage": 25,
            "stripeCustomerId": "billing-id", "apiToken": SCOPED_TOKEN,
            "subscriptionItem": {"name": "Plan"}, "scraperAllowance": {"remaining": 75},
            "user": {"name": "Fixture", "email": "fixture@example.com", "isVerified": True},
        }}, json_type),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.respond()

        def do_POST(self):
            self.respond()

        def respond(self):
            target = urlsplit(self.path)
            raw_body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            query = parse_qs(target.query, keep_blank_values=True)
            body = json.loads(raw_body) if raw_body else None
            kind = "account" if target.path == "/account" else _kind(query, body)
            requests_seen.append({
                "method": self.command, "path": target.path, "kind": kind, "raw": target.query,
                "query": query, "flat": {key: values[0] for key, values in query.items()},
                "headers": {key.lower(): value for key, value in self.headers.items()},
                "body": body,
            })
            status, payload, content_type = responses[kind]
            encoded = (payload if isinstance(payload, str) else json.dumps(payload)).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("X-Request-Id", "fixture-request")
            self.send_header("Set-Cookie", "session=private-cookie")
            self.send_header("Authorization", "Bearer private-response-token")
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    manager = PluginManager()
    try:
        manager.discover_and_load()
        loaded = manager._plugins["mrscraper"]
        assert loaded.enabled and loaded.error is None
        module = loaded.module
        base_url = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr(module.client, "SCRAPER_API_URL", base_url + "/api")
        monkeypatch.setattr(module.client, "ACCOUNT_API_URL", base_url + "/account")
        real_request = module.client.requests.request

        def request_with_observed_timeout(*args, **kwargs):
            http_timeouts.append(kwargs["timeout"])
            return real_request(*args, **kwargs)

        monkeypatch.setattr(module.client.requests, "request", request_with_observed_timeout)
        yield SimpleNamespace(
            loaded=loaded, module=module, manager=manager,
            requests=requests_seen, timeouts=http_timeouts, responses=responses,
        )
    finally:
        manager.unload()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        reset_secret_scope(secret_scope)
        set_multiplex_active(was_multiplex)


def _call(plugin, name, arguments):
    return json.loads(registry.dispatch(name, arguments, scope=plugin.manager.scope_key))


def test_seven_tools_register_with_standard_schemas(installed_plugin):
    plugin = installed_plugin
    assert set(plugin.loaded.tools_registered) == set(plugin.loaded.manifest.provides_tools) == TOOL_NAMES
    schemas = {name: schema for name, schema, _handler in plugin.module.mrscraper_tools.MRSCRAPER_TOOLS}
    for name in TOOL_NAMES:
        assert registry.get_entry(name, scope=plugin.manager.scope_key).schema == schemas[name]
    params = {name: schema["parameters"]["properties"] for name, schema in schemas.items()}
    loading = ["browser_rendering", "timeout", "warm_start", "block_resources", "wait_for_selector"]
    cache = ["geo_code", "max_age", "max_retries"]
    assert params["mrscraper_status"] == {}
    assert list(params["mrscraper_scrape_html"]) == [
        "url", *loading, *cache, "screenshot", "token_cap", "cookies",
    ]
    assert list(params["mrscraper_scrape_markdown"]) == ["url", *loading, *cache, "token_cap", "cookies"]
    assert list(params["mrscraper_get_screenshot"]) == [
        "url", "screenshot", "timeout", "wait_for_selector", *cache, "token_cap", "cookies",
    ]
    assert list(params["mrscraper_scrape_brand"]) == ["url"]
    assert list(params["mrscraper_scrape_json"]) == [
        "url", "prompt", "html", *loading, *cache, "screenshot", "token_cap",
    ]
    assert list(params["mrscraper_web_search"]) == ["query", "country", "num_results"]
    for name in TOOL_NAMES:
        assert schemas[name]["description"] == SERVICE_DESCRIPTIONS[name], name
        assert schemas[name]["parameters"]["required"] == (
            [] if name == "mrscraper_status" else ["query"] if name == "mrscraper_web_search" else ["url"]
        )
        assert not set(REMOVED) & set(params[name]), name
        for parameter, schema in params[name].items():
            text = SCREENSHOT_TEXT[name] if parameter == "screenshot" else parameter
            assert schema["description"] == STANDARD[text], (name, parameter)
    for name in ("mrscraper_scrape_html", "mrscraper_scrape_markdown", "mrscraper_scrape_json"):
        for flag in ("warm_start", "block_resources"):
            assert params[name][flag] == {
                "type": "boolean", "description": STANDARD[flag], "default": False,
            }
        assert params[name]["browser_rendering"] == {
            "type": "boolean", "description": STANDARD["browser_rendering"],
        }
    for name in ("mrscraper_scrape_html", "mrscraper_scrape_markdown",
                 "mrscraper_get_screenshot", "mrscraper_scrape_json"):
        assert params[name]["timeout"] == {
            "type": "integer", "minimum": 1, "maximum": 330, "default": 300,
            "description": STANDARD["timeout"],
        }
        assert params[name]["max_age"] == {
            "type": "integer", "minimum": 0, "maximum": 604800000, "default": 0,
            "description": STANDARD["max_age"],
        }
        assert params[name]["token_cap"] == {
            "type": "integer", "minimum": 1, "description": STANDARD["token_cap"],
        }
        assert params[name]["wait_for_selector"]["maxLength"] == 500
        for optional in ("geo_code", "max_retries", "wait_for_selector", "token_cap"):
            assert "default" not in params[name][optional], (name, optional)
    for name in ("mrscraper_scrape_html", "mrscraper_scrape_markdown", "mrscraper_get_screenshot"):
        assert params[name]["cookies"] == {
            "type": "string", "minLength": 1, "description": STANDARD["cookies"],
        }
    assert params["mrscraper_scrape_html"]["screenshot"] == {
        "type": "boolean", "default": False, "description": STANDARD["screenshot_capture"],
    }
    assert params["mrscraper_get_screenshot"]["screenshot"] == {
        "type": "string", "pattern": "^(full|top|[0-9]{3,4}x[0-9]{3,4}(-[0-9]{2,3})?)$",
        "default": "full", "description": STANDARD["screenshot_area"],
    }
    assert params["mrscraper_scrape_json"]["screenshot"] == {
        "type": "boolean", "description": STANDARD["include_screenshot"], "default": False,
    }
    assert params["mrscraper_scrape_json"]["prompt"] == {
        "type": "string", "default": "Extract all data as complete as possible.",
        "description": STANDARD["prompt"],
    }
    assert params["mrscraper_scrape_json"]["html"]["default"] is True
    assert "default" not in params["mrscraper_web_search"]["country"]
    assert params["mrscraper_web_search"]["num_results"]["default"] == 10


def test_page_tools_match_cli_wire_contract(installed_plugin):
    plugin = installed_plugin

    html = _call(plugin, "mrscraper_scrape_html", {"url": PAGE_URL})
    request = plugin.requests[-1]
    assert html["status_code"] == 200 and html["data"] == "<h1>Local page</h1>"
    assert request["method"] == "GET" and request["path"] == "/api" and request["body"] is None
    assert list(request["flat"].items()) == [
        ("url", PAGE_URL), ("html", "true"), ("markdown", "false"), ("timeout", "300"),
        ("warmStart", "false"), ("blockResources", "false"), ("saveResult", "true"),
        ("maxAge", "0"), ("screenshot", "false"),
    ]
    assert plugin.timeouts[-1] == 300 + 30

    # The reference request for Scrape HTML, byte for byte after the url.
    _call(plugin, "mrscraper_scrape_html", {
        "url": PAGE_URL, "browser_rendering": True, "warm_start": True,
        "wait_for_selector": "body", "timeout": 120, "token_cap": 20, "cookies": COOKIE,
    })
    assert plugin.requests[-1]["raw"] == (
        f"url={ENCODED_PAGE_URL}&html=true&markdown=false&browserRendering=true&timeout=120"
        "&warmStart=true&blockResources=false&waitForSelector=body&saveResult=true"
        "&tokenCap=20&maxAge=0&screenshot=false&cookies=cookie_name%3Dvalue"
    )
    assert plugin.timeouts[-1] == 120 + 30

    target_url = PAGE_URL + "?q=a%2Bb&tag=café#section"
    html_capture = _call(plugin, "mrscraper_scrape_html", {
        "url": target_url, "browser_rendering": False, "timeout": 330, "warm_start": True,
        "block_resources": True, "wait_for_selector": " body ", "geo_code": "ID",
        "max_age": 3600000, "max_retries": 0, "screenshot": True, "token_cap": 1,
        "cookies": " a=1; b=2 ",
    })
    # screenshot=true sends browserRendering=true even when browser_rendering is false;
    # cookies are trimmed and sent last.
    assert html_capture["data"] == {"html": "<h1>Local page</h1>", "screenshot": "BASE64_PNG_DATA"}
    assert list(plugin.requests[-1]["flat"].items()) == [
        ("url", target_url), ("html", "true"), ("markdown", "false"),
        ("browserRendering", "true"), ("timeout", "330"), ("warmStart", "true"),
        ("blockResources", "true"), ("waitForSelector", "body"), ("geoCode", "id"),
        ("saveResult", "true"), ("tokenCap", "1"), ("maxAge", "3600000"),
        ("maxRetries", "0"), ("screenshot", "true"), ("cookies", "a=1; b=2"),
    ]
    assert plugin.requests[-1]["raw"].endswith("&screenshot=true&cookies=a%3D1%3B+b%3D2")
    assert plugin.timeouts[-1] == 330 + 30

    for rendering in (None, True, False):
        choice = {} if rendering is None else {"browser_rendering": rendering}
        _call(plugin, "mrscraper_scrape_html", {"url": PAGE_URL, "screenshot": True, **choice})
        flat = plugin.requests[-1]["flat"]
        assert flat["browserRendering"] == "true" and flat["screenshot"] == "true"
        assert list(flat)[:4] == ["url", "html", "markdown", "browserRendering"]
        # A selector needs a rendered page, so it forces browserRendering=true.
        for name, position in (("mrscraper_scrape_html", 3), ("mrscraper_scrape_markdown", 4),
                               ("mrscraper_scrape_json", 4)):
            _call(plugin, name, {"url": PAGE_URL, "wait_for_selector": " #main ", **choice})
            flat = plugin.requests[-1]["flat"]
            assert list(flat)[position] == "browserRendering", name
            assert (flat["browserRendering"], flat["waitForSelector"]) == ("true", "#main"), name
        # Without a screenshot or selector, browser_rendering is sent as chosen.
        for name in ("mrscraper_scrape_html", "mrscraper_scrape_markdown", "mrscraper_scrape_json"):
            arguments = {"url": PAGE_URL, **choice}
            if name != "mrscraper_scrape_markdown":
                arguments["screenshot"] = False
            _call(plugin, name, arguments)
            flat = plugin.requests[-1]["flat"]
            assert flat.get("browserRendering") == (
                None if rendering is None else str(rendering).lower()), name
            assert "waitForSelector" not in flat and flat["screenshot"] == "false", name

    markdown = _call(plugin, "mrscraper_scrape_markdown", {"url": PAGE_URL})
    assert markdown["data"] == "# Local page"
    assert plugin.requests[-1]["flat"] == {
        "url": PAGE_URL, "markdown": "true", "html": "false", "screenshot": "false",
        **SHARED_DEFAULTS, **LOADING_DEFAULTS,
    }
    assert list(plugin.requests[-1]["flat"])[:4] == ["url", "markdown", "html", "screenshot"]
    _call(plugin, "mrscraper_scrape_markdown", {
        "url": PAGE_URL, "browser_rendering": True, "max_age": 86400000,
    })
    assert list(plugin.requests[-1]["flat"].items()) == [
        ("url", PAGE_URL), ("markdown", "true"), ("html", "false"), ("screenshot", "false"),
        ("browserRendering", "true"), ("timeout", "300"), ("warmStart", "false"),
        ("blockResources", "false"), ("saveResult", "true"),
        ("maxAge", "86400000"),
    ]
    # The reference request for Scrape Markdown.
    _call(plugin, "mrscraper_scrape_markdown", {
        "url": PAGE_URL, "warm_start": True, "max_age": 86400000, "token_cap": 20,
        "cookies": COOKIE,
    })
    assert plugin.requests[-1]["raw"] == (
        f"url={ENCODED_PAGE_URL}&markdown=true&html=false&screenshot=false&timeout=300"
        "&warmStart=true&blockResources=false&saveResult=true&tokenCap=20&maxAge=86400000"
        "&cookies=cookie_name%3Dvalue"
    )
    _call(plugin, "mrscraper_scrape_markdown", {
        "url": PAGE_URL, "browser_rendering": False, "timeout": 45, "block_resources": True,
        "wait_for_selector": "main", "geo_code": "GB", "max_retries": 2, "token_cap": 20,
        "cookies": COOKIE,
    })
    assert list(plugin.requests[-1]["flat"].items()) == [
        ("url", PAGE_URL), ("markdown", "true"), ("html", "false"), ("screenshot", "false"),
        ("browserRendering", "true"), ("timeout", "45"), ("warmStart", "false"),
        ("blockResources", "true"), ("waitForSelector", "main"), ("geoCode", "gb"),
        ("saveResult", "true"), ("tokenCap", "20"), ("maxAge", "0"), ("maxRetries", "2"),
        ("cookies", COOKIE),
    ]
    assert plugin.timeouts[-1] == 45 + 30

    screenshot = _call(plugin, "mrscraper_get_screenshot", {"url": PAGE_URL})
    assert screenshot["data"]["screenshot"] == "BASE64_PNG_DATA"
    assert list(plugin.requests[-1]["flat"].items()) == [
        ("url", PAGE_URL), ("screenshot", "full"), ("html", "false"), ("markdown", "false"),
        ("browserRendering", "true"), ("timeout", "300"), ("saveResult", "true"),
        ("maxAge", "0"),
    ]
    # The reference request for Get screenshot.
    _call(plugin, "mrscraper_get_screenshot", {
        "url": PAGE_URL, "screenshot": "top", "timeout": 120, "token_cap": 20, "cookies": COOKIE,
    })
    assert plugin.requests[-1]["raw"] == (
        f"url={ENCODED_PAGE_URL}&screenshot=top&html=false&markdown=false&browserRendering=true"
        "&timeout=120&saveResult=true&tokenCap=20&maxAge=0&cookies=cookie_name%3Dvalue"
    )
    _call(plugin, "mrscraper_get_screenshot", {
        "url": PAGE_URL, "screenshot": "1280x800", "timeout": 60, "wait_for_selector": "#results",
        "geo_code": "DE", "max_age": 5, "max_retries": 1, "token_cap": 20,
        "cookies": "\tcookie_name=value\n",
    })
    assert list(plugin.requests[-1]["flat"].items()) == [
        ("url", PAGE_URL), ("screenshot", "1280x800"), ("html", "false"), ("markdown", "false"),
        ("browserRendering", "true"), ("timeout", "60"), ("waitForSelector", "#results"),
        ("geoCode", "de"), ("saveResult", "true"), ("tokenCap", "20"), ("maxAge", "5"),
        ("maxRetries", "1"), ("cookies", COOKIE),
    ]
    assert plugin.timeouts[-1] == 60 + 30
    for area in ("full", "top", "1920x1080-75", "3840x3840-300", "100x100-25"):
        _call(plugin, "mrscraper_get_screenshot", {"url": PAGE_URL, "screenshot": area})
        assert list(plugin.requests[-1]["flat"].items())[:5] == [
            ("url", PAGE_URL), ("screenshot", area), ("html", "false"), ("markdown", "false"),
            ("browserRendering", "true"),
        ]

    for request in plugin.requests:
        assert "token" not in request["query"]
        assert not {"super", "waitUntil", "proxyCountry", "proxy", "returnCookie"} & set(request["flat"])
        assert all(len(values) == 1 for values in request["query"].values())
        assert request["headers"]["x-api-token"] == SCOPED_TOKEN
        assert request["headers"]["authorization"] == f"Bearer {SCOPED_TOKEN}"
        # Cookies travel only as the cookies query field, never as a request header.
        assert "cookie" not in request["headers"]
    for response in (html, markdown, screenshot):
        assert response["headers"].get("X-Request-Id", response["headers"].get("x-request-id")) == "fixture-request"
        assert not ({"set-cookie", "authorization", "x-api-token"} & {key.lower() for key in response["headers"]})


def test_status_brand_json_and_search_match_cli_wire_contract(installed_plugin):
    plugin = installed_plugin

    status = _call(plugin, "mrscraper_status", {})
    request = plugin.requests[-1]
    assert request["method"] == "GET" and request["path"] == "/account"
    assert request["body"] is None and not request["query"]
    assert plugin.timeouts[-1] == 600
    account = status["data"]["data"]
    assert account["tokenLimit"] == 100 and account["stripeCustomerId"] == "billing-id"
    assert account["subscriptionItem"] == {"name": "Plan"}
    assert "token_remaining" not in json.dumps(status)
    assert account["apiToken"] == "[REDACTED]" and SCOPED_TOKEN not in json.dumps(status)
    assert not ({"set-cookie", "authorization"} & {key.lower() for key in status["headers"]})

    brand = _call(plugin, "mrscraper_scrape_brand", {"url": PAGE_URL})
    assert list(plugin.requests[-1]["flat"].items()) == [
        ("action", "brand-scraping"), ("url", PAGE_URL), ("bundle", "none"),
    ]
    assert plugin.requests[-1]["method"] == "GET" and plugin.timeouts[-1] == 120
    assert brand["data"]["data"]["brand"]["name"] == "Fixture"

    extracted = _call(plugin, "mrscraper_scrape_json", {"url": PAGE_URL})
    assert plugin.requests[-1]["method"] == "GET" and plugin.requests[-1]["body"] is None
    assert list(plugin.requests[-1]["flat"].items()) == [
        ("url", PAGE_URL), ("prompt", "Extract all data as complete as possible."),
        ("agent", "general"), ("html", "true"), ("timeout", "300"), ("warmStart", "false"),
        ("blockResources", "false"), ("saveResult", "true"), ("maxAge", "0"),
        ("screenshot", "false"),
    ]
    assert plugin.timeouts[-1] == 330
    assert extracted["data"]["data"][0]["title"] == "Item"

    _call(plugin, "mrscraper_scrape_json", {
        "url": PAGE_URL, "html": False, "screenshot": True, "warm_start": True,
        "block_resources": True, "geo_code": "SG",
    })
    flat = plugin.requests[-1]["flat"]
    # Scrape JSON's boolean screenshot does not force browser rendering.
    assert list(flat.items()) == [
        ("url", PAGE_URL), ("prompt", "Extract all data as complete as possible."),
        ("agent", "general"), ("html", "false"), ("timeout", "300"), ("warmStart", "true"),
        ("blockResources", "true"), ("geoCode", "sg"), ("saveResult", "true"),
        ("maxAge", "0"), ("screenshot", "true"),
    ]

    # The reference request for Scrape JSON.
    _call(plugin, "mrscraper_scrape_json", {
        "url": PAGE_URL, "prompt": "Extract the first 2 items with title and price.",
        "browser_rendering": True, "token_cap": 20,
    })
    assert plugin.requests[-1]["method"] == "GET"
    assert plugin.requests[-1]["raw"] == (
        f"url={ENCODED_PAGE_URL}&prompt=Extract+the+first+2+items+with+title+and+price."
        "&agent=general&html=true&browserRendering=true&timeout=300&warmStart=false"
        "&blockResources=false&saveResult=true&tokenCap=20&maxAge=0&screenshot=false"
    )
    _call(plugin, "mrscraper_scrape_json", {
        "url": PAGE_URL, "browser_rendering": False, "wait_for_selector": "body",
        "max_retries": 0, "token_cap": 20,
    })
    assert list(plugin.requests[-1]["flat"].items()) == [
        ("url", PAGE_URL), ("prompt", "Extract all data as complete as possible."),
        ("agent", "general"), ("html", "true"), ("browserRendering", "true"),
        ("timeout", "300"), ("warmStart", "false"), ("blockResources", "false"),
        ("waitForSelector", "body"), ("saveResult", "true"), ("tokenCap", "20"),
        ("maxAge", "0"), ("maxRetries", "0"), ("screenshot", "false"),
    ]

    schema_prompt = "Extract every item. Json Schema: " + json.dumps(
        {"type": "array", "items": {"type": "object", "description": "x" * 9000}})
    _call(plugin, "mrscraper_scrape_json", {
        "url": PAGE_URL, "prompt": schema_prompt, "browser_rendering": True,
        "html": True, "screenshot": True, "timeout": 90, "max_retries": 2, "token_cap": 20,
    })
    long_request = plugin.requests[-1]
    assert long_request["method"] == "POST"
    assert long_request["body"] == {"url": PAGE_URL, "prompt": schema_prompt, "agent": "general"}
    # Above 8,000 URL characters, every field except url, prompt, and agent stays in the query.
    assert list(long_request["flat"].items()) == [
        ("html", "true"), ("browserRendering", "true"), ("timeout", "90"),
        ("warmStart", "false"), ("blockResources", "false"), ("saveResult", "true"),
        ("tokenCap", "20"), ("maxAge", "0"), ("maxRetries", "2"), ("screenshot", "true"),
    ]
    assert plugin.timeouts[-1] == 90 + 30

    searched = _call(plugin, "mrscraper_web_search", {
        "query": "  hermes agent  ", "country": "ID", "num_results": 100,
    })
    request = plugin.requests[-1]
    assert request["method"] == "GET" and request["body"] is None
    assert request["flat"] == {
        "action": "websearch", "query": "hermes agent", "country": "id", "numResults": "100",
    }
    assert plugin.timeouts[-1] == 120
    assert searched["data"]["data"][0]["title"] == "First"
    _call(plugin, "mrscraper_web_search", {"query": "café & tea"})
    assert plugin.requests[-1]["flat"] == {
        "action": "websearch", "query": "café & tea", "numResults": "10",
    }
    for request in plugin.requests:
        assert "token" not in request["query"]
        assert request["headers"]["x-api-token"] == SCOPED_TOKEN


def test_standard_web_provider_uses_search_and_page_services(installed_plugin):
    plugin = installed_plugin
    from agent.web_search_registry import get_provider

    provider = get_provider("mrscraper")
    assert provider.is_available() and provider.supports_search() and provider.supports_extract()
    assert provider.search("hermes agent", limit=1) == {
        "success": True, "data": {"web": [{
            "title": "First", "url": PAGE_URL, "description": "First result", "position": 7,
        }]},
    }
    assert plugin.requests[-1]["flat"] == {
        "action": "websearch", "query": "hermes agent", "numResults": "10",
    }
    provider.search("more results", limit=25)
    assert plugin.requests[-1]["flat"]["numResults"] == "25"
    provider.search("maximum results", limit=101)
    assert plugin.requests[-1]["flat"]["numResults"] == "100"

    extracted = provider.extract([PAGE_URL])
    assert extracted[0]["url"] == PAGE_URL
    assert extracted[0]["content"] == extracted[0]["raw_content"] == "# Local page"
    request = plugin.requests[-1]["flat"]
    assert (request["markdown"], request["html"], request["timeout"], request["maxRetries"]) == (
        "true", "false", "120", "3")
    as_html = provider.extract([PAGE_URL], format="html")
    assert as_html[0]["content"] == "<h1>Local page</h1>"
    assert (plugin.requests[-1]["flat"]["html"], plugin.requests[-1]["flat"]["markdown"],
            plugin.requests[-1]["flat"]["screenshot"]) == ("true", "false", "false")
    for request in plugin.requests:
        assert not {"tokenCap", "cookies", "browserRendering"} & set(request["flat"])

    plugin.responses["markdown"] = (200, {"data": {
        "markdown": "# Nested page", "title": "Nested page",
    }}, "application/json")
    nested = provider.extract([PAGE_URL])[0]
    assert nested["content"] == "# Nested page" and nested["title"] == "Nested page"


@pytest.mark.parametrize(("name", "options"), [
    ("mrscraper_status", {"timeout": 30}),
    ("mrscraper_scrape_html", {"url": PAGE_URL, "timeout": 331}),
    ("mrscraper_scrape_html", {"url": PAGE_URL, "timeout": 0}),
    ("mrscraper_scrape_html", {"url": PAGE_URL, "max_retries": -1}),
    ("mrscraper_scrape_html", {"url": PAGE_URL, "geo_code": "usa"}),
    ("mrscraper_scrape_html", {"url": PAGE_URL, "warm_start": "yes"}),
    ("mrscraper_scrape_html", {"url": PAGE_URL, "browser_rendering": "auto"}),
    ("mrscraper_scrape_html", {"url": PAGE_URL, "save_result": "false"}),
    ("mrscraper_scrape_html", {"url": PAGE_URL, "max_age": -1}),
    ("mrscraper_scrape_html", {"url": PAGE_URL, "max_age": 604800001}),
    ("mrscraper_scrape_html", {"url": PAGE_URL, "save_result": True}),
    ("mrscraper_get_screenshot", {"url": PAGE_URL, "save_result": False}),
    ("mrscraper_scrape_html", {"url": PAGE_URL, "wait_for_selector": "a" * 501}),
    ("mrscraper_scrape_html", {"url": PAGE_URL, "action": "product-flow"}),
    ("mrscraper_scrape_markdown", {"url": PAGE_URL, "action": "docs"}),
    # Scrape HTML's screenshot is a strict boolean; capture strings are rejected.
    *[("mrscraper_scrape_html", {"url": PAGE_URL, "screenshot": value})
      for value in ("false", "true", "full", "top", "1280x800", "1920x1080-75", "middle", "",
                    0, 1, [])],
    ("mrscraper_scrape_html", {"url": PAGE_URL, "screenshot": True, "browser_rendering": "no"}),
    *[(name, {"url": PAGE_URL, "wait_for_selector": "body", "browser_rendering": "no"})
      for name in ("mrscraper_scrape_html", "mrscraper_scrape_markdown", "mrscraper_scrape_json")],
    ("mrscraper_scrape_html", {"url": PAGE_URL, "home_page": True}),
    ("mrscraper_scrape_html", {"url": PAGE_URL, "use_proxy": False}),
    *[("mrscraper_scrape_html", {"url": PAGE_URL, name: value}) for name, value in (
        ("super", True), ("wait_until", "load"), ("proxy_country", "sg"),
        ("proxy", "http://proxy.example.com:8080"), ("return_cookie", True), ("markdown", True),
        ("tokenCap", 20), ("cookie", COOKIE),
    )],
    ("mrscraper_scrape_markdown", {"url": PAGE_URL, "html": True}),
    ("mrscraper_scrape_markdown", {"url": PAGE_URL, "screenshot": "top"}),
    ("mrscraper_scrape_markdown", {"url": PAGE_URL, "screenshot": False}),
    # token_cap is an integer of at least 1, accepted only by the four page tools.
    *[(name, {"url": PAGE_URL, "token_cap": value})
      for name in ("mrscraper_scrape_html", "mrscraper_scrape_markdown",
                   "mrscraper_get_screenshot", "mrscraper_scrape_json")
      for value in (0, -1, 1.5, 20.0, True, False, "20")],
    ("mrscraper_status", {"token_cap": 20}),
    ("mrscraper_scrape_brand", {"url": PAGE_URL, "token_cap": 20}),
    ("mrscraper_web_search", {"query": "hermes", "token_cap": 20}),
    # cookies is a non-blank string, accepted only by HTML, Markdown, and screenshots.
    *[(name, {"url": PAGE_URL, "cookies": value})
      for name in ("mrscraper_scrape_html", "mrscraper_scrape_markdown", "mrscraper_get_screenshot")
      for value in ("", "   ", 123, True, ["cookie_name=value"], {"cookie_name": "value"})],
    ("mrscraper_scrape_json", {"url": PAGE_URL, "cookies": COOKIE}),
    ("mrscraper_status", {"cookies": COOKIE}),
    ("mrscraper_scrape_brand", {"url": PAGE_URL, "cookies": COOKIE}),
    ("mrscraper_web_search", {"query": "hermes", "cookies": COOKIE}),
    *[("mrscraper_get_screenshot", {"url": PAGE_URL, "screenshot": value})
      for value in ("1280x800\n", " 1280x800", "1280x800 ", "\u0661\u0662\u0668\u0660x800",
                    "1280x800-75\n")],
    ("mrscraper_get_screenshot", {"url": PAGE_URL, "screenshot": False}),
    ("mrscraper_get_screenshot", {"url": PAGE_URL, "screenshot": True}),
    ("mrscraper_get_screenshot", {"url": PAGE_URL, "screenshot": "false"}),
    ("mrscraper_get_screenshot", {"url": PAGE_URL, "screenshot": "middle"}),
    ("mrscraper_get_screenshot", {"url": PAGE_URL, "screenshot": "99x800"}),
    ("mrscraper_get_screenshot", {"url": PAGE_URL, "screenshot": "1280x800-301"}),
    ("mrscraper_get_screenshot", {"url": PAGE_URL, "browser_rendering": False}),
    ("mrscraper_get_screenshot", {"url": PAGE_URL, "warm_start": True}),
    ("mrscraper_get_screenshot", {"url": PAGE_URL, "html": False}),
    ("mrscraper_get_screenshot", {"url": PAGE_URL, "action": "flow"}),
    ("mrscraper_scrape_json", {"url": PAGE_URL, "prompt": "  "}),
    ("mrscraper_scrape_json", {"url": PAGE_URL, "action": "flow"}),
    ("mrscraper_scrape_json", {"url": PAGE_URL, "screenshot": "top"}),
    ("mrscraper_scrape_json", {"url": PAGE_URL, "html": "true"}),
    ("mrscraper_scrape_brand", {"url": PAGE_URL, "timeout": 60}),
    ("mrscraper_scrape_brand", {"url": PAGE_URL, "warm_start": False}),
    ("mrscraper_scrape_brand", {"url": PAGE_URL, "timeout": 0}),
    ("mrscraper_scrape_brand", {"url": PAGE_URL, "timeout": 331}),
    ("mrscraper_scrape_brand", {"url": PAGE_URL, "warm_start": "yes"}),
    ("mrscraper_scrape_brand", {"url": PAGE_URL, "geo_code": "usa"}),
    ("mrscraper_scrape_brand", {"url": PAGE_URL, "max_age": 0}),
    ("mrscraper_scrape_brand", {"url": PAGE_URL, "bundle": "full"}),
    ("mrscraper_web_search", {"query": "   "}),
    ("mrscraper_web_search", {"query": "x" * 1001}),
    ("mrscraper_web_search", {"query": "hermes", "num_results": 9}),
    ("mrscraper_web_search", {"query": "hermes", "num_results": 101}),
    ("mrscraper_web_search", {"query": "hermes", "num_results": True}),
    ("mrscraper_web_search", {"query": "hermes", "num_results": 10.5}),
    ("mrscraper_web_search", {"query": "hermes", "country": "indonesia"}),
    ("mrscraper_web_search", {"url": "hermes agent"}),
    ("mrscraper_web_search", {"query": "hermes", "region": "us"}),
    ("mrscraper_web_search", {"query": "hermes", "render_js": True}),
])
def test_invalid_or_removed_options_never_reach_transport(installed_plugin, name, options):
    result = _call(installed_plugin, name, options)
    assert result.get("error"), (name, options)
    assert not installed_plugin.requests


def test_validation_scope_and_error_redaction_precede_transport(installed_plugin, monkeypatch):
    plugin = installed_plugin
    page_tools = (
        "mrscraper_scrape_html", "mrscraper_scrape_markdown", "mrscraper_get_screenshot",
        "mrscraper_scrape_brand", "mrscraper_scrape_json",
    )
    for name in page_tools:
        for url in (FILE_URL, "http://127.0.0.1/private",
                    "http://169.254.169.254/latest/meta-data", BLOCKED_URL, ""):
            result = _call(plugin, name, {"url": url})
            assert result.get("error"), (name, url)
    assert not plugin.requests

    from agent.web_search_registry import get_provider

    provider = get_provider("mrscraper")
    denied = provider.extract([FILE_URL, BLOCKED_URL])
    assert all(result.get("error") for result in denied)
    assert not plugin.requests

    calls = (
        ("account", "mrscraper_status", {}),
        ("html", "mrscraper_scrape_html", {"url": PAGE_URL}),
        ("markdown", "mrscraper_scrape_markdown", {"url": PAGE_URL}),
        ("screenshot", "mrscraper_get_screenshot", {"url": PAGE_URL}),
        ("brand", "mrscraper_scrape_brand", {"url": PAGE_URL}),
        ("json", "mrscraper_scrape_json", {"url": PAGE_URL}),
        ("search", "mrscraper_web_search", {"query": "hermes agent"}),
    )
    empty_scope = set_secret_scope({})
    try:
        assert not plugin.module.client.is_mrscraper_available()
        assert not provider.is_available()
        for _kind_name, name, arguments in calls:
            entry = registry.get_entry(name, scope=plugin.manager.scope_key)
            assert entry.check_fn() is False
            result = _call(plugin, name, arguments)
            assert "MRSCRAPER_API_TOKEN" in result["error"]
        assert not plugin.requests
    finally:
        reset_secret_scope(empty_scope)

    leaked_error = " ".join({SCOPED_TOKEN, quote(SCOPED_TOKEN, safe=""), quote_plus(SCOPED_TOKEN)})
    for kind, name, arguments in calls:
        plugin.responses[kind] = (403, {"message": leaked_error}, "application/json")
        result = _call(plugin, name, arguments)
        assert result.get("error") and result.get("status_code") == 403
        for secret in (SCOPED_TOKEN, quote(SCOPED_TOKEN, safe=""), "another-profile-token"):
            assert secret not in json.dumps(result)
    assert [request["kind"] for request in plugin.requests] == [kind for kind, _, _ in calls]

    plugin.responses["html"] = (401, {"message": "bad token"}, "application/json")
    unauthorized = _call(plugin, "mrscraper_scrape_html", {"url": PAGE_URL})
    assert "MRSCRAPER_API_TOKEN" in unauthorized["error"]

    plugin.responses["search"] = (200, {"success": False, "message": leaked_error}, "application/json")
    failed_search = provider.search("hermes agent")
    assert failed_search["success"] is False and failed_search.get("error")
    assert SCOPED_TOKEN not in json.dumps(failed_search)
    for payload in ({"error": leaked_error}, {"html": "", "markdown": "", "error": None}):
        plugin.responses["markdown"] = (200, payload, "application/json")
        failed_extract = provider.extract([PAGE_URL])[0]
        assert failed_extract.get("error") and "content" not in failed_extract
        assert SCOPED_TOKEN not in json.dumps(failed_extract)

    # Cookie values are secrets: failed requests never echo them or the request URL.
    secret_cookie = "session=private-cookie-value"
    cookie_calls = (
        ("html", "mrscraper_scrape_html"), ("markdown", "mrscraper_scrape_markdown"),
        ("screenshot", "mrscraper_get_screenshot"),
    )
    for kind, name in cookie_calls:
        plugin.responses[kind] = (500, {"message": "upstream failure"}, "application/json")
        result = _call(plugin, name, {"url": PAGE_URL, "cookies": secret_cookie})
        assert result.get("error") and result.get("status_code") == 500
        assert plugin.requests[-1]["flat"]["cookies"] == secret_cookie
        for secret in ("private-cookie-value", quote_plus(secret_cookie), PAGE_URL):
            assert secret not in json.dumps(result), (name, secret)
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    closed_port = closed.getsockname()[1]
    closed.close()
    monkeypatch.setattr(plugin.module.client, "SCRAPER_API_URL", f"http://127.0.0.1:{closed_port}/api")
    for _kind_name, name in cookie_calls:
        result = _call(plugin, name, {"url": PAGE_URL, "cookies": secret_cookie})
        assert result["error"] == "MrScraper request failed (ConnectionError)."
        assert "private-cookie-value" not in json.dumps(result)
