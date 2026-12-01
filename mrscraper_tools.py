"""The seven native tool surfaces for MrScraper's direct HTTP API.

Tool and parameter descriptions follow the MrScraper standard service reference
shared by the CLI, SDKs, and integrations. Each tool offers only the parameters
the Scraper API reference documents.
"""

from __future__ import annotations

import copy
from typing import Any

from .client import MrScraperClient, MrScraperError
from .request_options import (
    DEFAULT_JSON_PROMPT,
    MAX_CACHE_AGE_MS,
    MAX_SELECTOR_LENGTH,
    MAX_TIMEOUT,
    SCREENSHOT_AREA_PATTERN,
)
from tools.registry import tool_error, tool_result


def _handler(operation: str):
    def handle(args: dict, **_kwargs: Any) -> str:
        try:
            return tool_result(getattr(MrScraperClient(), operation)(args))
        except MrScraperError as exc:
            status = getattr(exc, "status_code", None)
            return tool_error(str(exc), **({"status_code": status} if status is not None else {}))
    return handle


def _schema(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "name": name,
        "description": description,
        "parameters": {
            # Shared property definitions must not alias across registered schemas.
            "type": "object", "properties": copy.deepcopy(properties),
            "required": required, "additionalProperties": False,
        },
    }


def _boolean(description: str, default: bool | None = False) -> dict:
    schema: dict[str, Any] = {"type": "boolean", "description": description}
    if default is not None:
        schema["default"] = default
    return schema


def _country(description: str) -> dict:
    return {"type": "string", "pattern": "^[A-Za-z]{2}$", "description": description}


URL = {"type": "string", "description": "Absolute HTTP or HTTPS URL of the page to process."}
BROWSER_RENDERING = _boolean(
    "Whether to load the page in a browser: true enables it, false disables it unless "
    "required. Omit to try without a browser first and switch automatically if blocked. "
    "waitForSelector forces true.",
    default=None,
)
TIMEOUT = {"type": "integer", "minimum": 1, "maximum": MAX_TIMEOUT, "default": 300,
           "description": "Maximum seconds to wait for the page to fully load before the "
                          "request times out. Increase for slow or complex pages."}
WARM_START = _boolean("Warm up session before going directly to the target URL.")
BLOCK_RESOURCES = _boolean(
    "Block images, fonts, and stylesheets from loading. Speeds up scraping and reduces "
    "bandwidth usage.")
WAIT_FOR_SELECTOR = {"type": "string", "maxLength": MAX_SELECTOR_LENGTH,
                     "description": "Pause until a specific CSS selector or text appears on the "
                                    "page. Useful for content that loads asynchronously after "
                                    "the initial page load. Requires a rendered page. Setting "
                                    "this parameter automatically forces browserRendering to "
                                    "true."}
CACHE = {
    "geo_code": _country("Two-letter country code to load the page from, sent in lowercase."),
    "max_age": {"type": "integer", "minimum": 0, "maximum": MAX_CACHE_AGE_MS, "default": 0,
                "description": "Return a cached result of the same request when it is newer "
                               "than the selected age. Set to 0 to always fetch fresh results. "
                               "A cached result costs the same tokens as the original scrape."},
    "max_retries": {"type": "integer", "minimum": 0,
                    "description": "Maximum number of retries, as a non-negative integer. "
                                   "Omit this parameter for no limit."},
}
LOADING = {
    "browser_rendering": BROWSER_RENDERING,
    "timeout": TIMEOUT,
    "warm_start": WARM_START,
    "block_resources": BLOCK_RESOURCES,
    "wait_for_selector": WAIT_FOR_SELECTOR,
}
TOKEN_CAP = {"type": "integer", "minimum": 1,
             "description": "Maximum total tokens the scrape and its retries can use. Automatic "
                            "retries are bounded by this cap, so the total tokens for a single "
                            "run stay at or below the value you set. Omit for no limit."}
COOKIES = {"type": "string", "minLength": 1,
           "description": "Cookies to send to the target site, as name=value pairs separated by "
                          "semicolons (URL-encoded), for pages behind a login session. The "
                          "gateway sends them as the Cookie header and never forwards the "
                          "parameter itself. A standard Cookie request header works too; this "
                          "parameter wins when both are sent. Requests with cookies skip the "
                          "result cache."}
SCREENSHOT_CAPTURE = _boolean(
    "Capture a screenshot too (forces browser rendering). Set to true to include a "
    "screenshot, or false (default) for none.")
SCREENSHOT_AREA = {
    "type": "string", "pattern": SCREENSHOT_AREA_PATTERN, "default": "full",
    "description": "full (default) captures the entire scroll height, top captures the first "
                   "viewport, or a custom size WIDTHxHEIGHT with optional -ZOOM, e.g. 1280x800 "
                   "or 1920x1080-75. Width/height 100 to 3840, zoom 25 to 300.",
}

SERVICES = (
    ("mrscraper_status", "status",
     "Return the raw account status API response without summarizing, redacting body fields, "
     "or adding calculated fields.",
     {}, []),
    ("mrscraper_scrape_html", "scrape_html",
     "Retrieve the raw HTML of a page. Browser rendering is optional.",
     {"url": URL, **LOADING, **CACHE, "screenshot": SCREENSHOT_CAPTURE,
      "token_cap": TOKEN_CAP, "cookies": COOKIES},
     ["url"]),
    ("mrscraper_scrape_markdown", "scrape_markdown",
     "Retrieve a page as clean Markdown. Browser rendering is optional.",
     {"url": URL, **LOADING, **CACHE, "token_cap": TOKEN_CAP, "cookies": COOKIES},
     ["url"]),
    ("mrscraper_get_screenshot", "get_screenshot",
     "Capture a base64 PNG screenshot of the full page, the first viewport, or a custom "
     "viewport. Browser rendering is always enabled.",
     {"url": URL, "screenshot": SCREENSHOT_AREA, "timeout": TIMEOUT,
      "wait_for_selector": WAIT_FOR_SELECTOR, **CACHE,
      "token_cap": TOKEN_CAP, "cookies": COOKIES},
     ["url"]),
    ("mrscraper_scrape_brand", "scrape_brand",
     "Extract a website's colors, typography, logos, and social links as JSON.",
     {"url": URL}, ["url"]),
    ("mrscraper_scrape_json", "scrape_json",
     "Extract structured JSON from a page using a natural-language prompt.",
     {"url": URL,
      "prompt": {"type": "string", "default": DEFAULT_JSON_PROMPT,
                 "description": "Describe the data shape you want back (e.g. fields like title, "
                                "price, rating). This prompt only parses the scraped content. "
                                "It cannot instruct the scraper flow itself."},
      "html": _boolean("Whether to include the page HTML in the response.", True),
      **LOADING, **CACHE,
      "screenshot": _boolean("Whether to include a base64 screenshot in the response."),
      "token_cap": TOKEN_CAP},
     ["url"]),
    ("mrscraper_web_search", "web_search",
     "Search the web and return ranked results with titles, URLs, descriptions, and sources.",
     {"query": {"type": "string", "minLength": 1, "maxLength": 1000,
                "description": "Search query text, trimmed before sending, containing "
                               "1 to 1000 characters."},
      "country": _country("Two-letter country code to search from, sent in lowercase."),
      "num_results": {"type": "integer", "minimum": 10, "maximum": 100, "default": 10,
                      "description": "Number of search results to request, as an integer "
                                     "from 10 to 100. Fewer results may be returned."}},
     ["query"]),
)

MRSCRAPER_TOOLS = [
    (name, _schema(name, description, properties, required), _handler(operation))
    for name, operation, description, properties, required in SERVICES
]
