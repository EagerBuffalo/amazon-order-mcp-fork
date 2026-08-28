#!/usr/bin/env python3
"""MCP server wrapper for amazon-orders library."""

import os
import re
import json
import time
import uuid
from pathlib import Path
from typing import Optional, Any

# Fix asyncio nested event loop issue
import nest_asyncio
nest_asyncio.apply()

from mcp.server.fastmcp import FastMCP
from dotenv import load_dotenv
from bs4 import BeautifulSoup

from amazonorders.session import AmazonSession, IODefault
from amazonorders.orders import AmazonOrders
from amazonorders.exception import AmazonOrdersError

# Load .env from current directory, then pepper project (source of truth for secrets)
load_dotenv()
load_dotenv(Path.home() / "Library/Mobile Documents/com~apple~CloudDocs/Documents/Projects/pepper/.env")

# Initialize MCP server
mcp = FastMCP(name="amazon-orders")

# Global session cache
_session: Optional[AmazonSession] = None
_orders_client: Optional[AmazonOrders] = None
_pending_otp_request: bool = False


class OTPRequiredError(Exception):
    """Raised when OTP code is needed for authentication."""
    pass


class MCPIOHandler(IODefault):
    """Custom IO handler that captures OTP prompts instead of blocking."""

    def __init__(self, otp_code: Optional[str] = None):
        self.otp_code = otp_code
        self.otp_requested = False

    def prompt(self, msg: str, type: Optional[Any] = None, **kwargs: Any) -> Any:
        # Check if this is an OTP prompt
        if "otp" in msg.lower() or "code" in msg.lower() or "verification" in msg.lower():
            self.otp_requested = True
            if self.otp_code:
                return self.otp_code
            raise OTPRequiredError("OTP_REQUIRED")
        # For other prompts, raise with the message
        raise ValueError(f"Interactive prompt required: {msg}")

    def echo(self, msg: str, **kwargs: Any) -> None:
        pass  # Suppress echo output in MCP context


def get_orders_client(otp_code: Optional[str] = None, debug: bool = False) -> AmazonOrders:
    """Get or create an authenticated AmazonOrders client."""
    global _session, _orders_client, _pending_otp_request

    if _orders_client is not None and not _pending_otp_request:
        return _orders_client

    username = os.environ.get("AMAZON_USERNAME")
    password = os.environ.get("AMAZON_PASSWORD")
    otp_secret = os.environ.get("AMAZON_OTP_SECRET")

    if not username or not password:
        raise ValueError(
            "AMAZON_USERNAME and AMAZON_PASSWORD environment variables must be set. "
            f"Found: username={'set' if username else 'NOT SET'}, password={'set' if password else 'NOT SET'}"
        )

    io_handler = MCPIOHandler(otp_code=otp_code)

    # Amazon's CVF "aamation" page (form#cvf-aamation-challenge-form) carries the
    # cvf-widget-form-captcha class but is a JS challenge, not an image captcha —
    # the default CaptchaForm claims it and crashes. Route it to the headless-
    # browser solver (amazon-orders[browser] extra) ahead of the default chain.
    auth_forms = None
    try:
        from amazonorders.conf import AmazonOrdersConfig
        from amazonorders.contrib.browser.playwright import PlaywrightJSAuthForm

        class _CvfJsForm(PlaywrightJSAuthForm):
            def select_form(self, amazon_session, parsed):
                self.amazon_session = amazon_session
                if parsed.select_one("form#cvf-aamation-challenge-form"):
                    return True
                return super().select_form(amazon_session, parsed)

        _cfg = AmazonOrdersConfig()
        auth_forms = AmazonSession.default_auth_forms(_cfg)
        auth_forms.insert(0, _CvfJsForm(_cfg))
    except ImportError:
        pass  # [browser] extra not installed — fall back to default chain

    _session = AmazonSession(
        username,
        password,
        otp_secret_key=otp_secret,
        io=io_handler,
        debug=debug,
        **({"auth_forms": auth_forms, "config": _cfg} if auth_forms else {}),
    )

    try:
        _session.login()
        _pending_otp_request = False
    except OTPRequiredError:
        _pending_otp_request = True
        raise
    except Exception as e:
        if io_handler.otp_requested:
            _pending_otp_request = True
        raise

    _orders_client = AmazonOrders(_session)
    return _orders_client


@mcp.tool()
def amazon_login(otp_code: Optional[str] = None, debug: bool = False) -> str:
    """
    Login to Amazon. CALL THIS FIRST before using other amazon tools.
    If 2FA is enabled, you must provide the current OTP code from your authenticator app.

    Args:
        otp_code: Your current 6-digit OTP code from your authenticator app (required if 2FA is enabled).
        debug: If True, enable debug mode to see what's happening during auth.

    Returns:
        Success message or error details.
    """
    global _orders_client, _session, _pending_otp_request

    # Reset session to force re-login
    _orders_client = None
    _session = None

    try:
        get_orders_client(otp_code=otp_code, debug=debug)
        return "Successfully logged in to Amazon."
    except OTPRequiredError:
        _pending_otp_request = True
        return (
            "OTP_REQUIRED: Amazon 2FA is enabled and requires a one-time password. "
            "ASK THE USER for their current 6-digit OTP code from their authenticator app, "
            "then call amazon_login again with the otp_code parameter."
        )
    except Exception as e:
        error_msg = str(e)
        # Include full traceback for debugging
        import traceback
        tb = traceback.format_exc()

        if "Authentication attempts exhausted" in error_msg:
            return (
                f"AUTH_FAILED: Could not authenticate with Amazon.\n"
                f"OTP code provided: {'yes' if otp_code else 'no'}\n"
                f"Possible causes:\n"
                f"1. Invalid username/password in environment variables\n"
                f"2. Amazon is blocking automated login (CAPTCHA)\n"
                f"3. 2FA is required - ASK THE USER for their current 6-digit OTP code\n"
                f"\nDebug info:\n{tb if debug else error_msg}"
            )
        return f"Login failed: {error_msg}\n\nTraceback:\n{tb if debug else ''}"


def order_to_dict(order) -> dict:
    """Convert an Order object to a serializable dictionary."""
    result = {
        "order_number": order.order_number,
        "order_placed_date": str(order.order_placed_date) if order.order_placed_date else None,
        "grand_total": str(order.grand_total) if order.grand_total else None,
    }

    # Add optional fields if available
    optional_fields = [
        "subtotal", "shipping_total", "estimated_tax", "total_before_tax",
        "refund_total", "promotion_applied", "coupon_savings",
        "subscription_discount", "multibuy_discount", "amazon_discount",
        "reward_points", "gift_card", "payment_method", "payment_method_last_4"
    ]

    for field in optional_fields:
        value = getattr(order, field, None)
        if value is not None:
            result[field] = str(value)

    # Add recipient info if available
    if hasattr(order, "recipient") and order.recipient:
        result["recipient"] = {
            "name": getattr(order.recipient, "name", None),
            "address": getattr(order.recipient, "address", None),
        }

    # Add items if available
    if hasattr(order, "items") and order.items:
        result["items"] = [item_to_dict(item) for item in order.items]

    return result


def item_to_dict(item) -> dict:
    """Convert an Item object to a serializable dictionary."""
    return {
        "title": item.title,
        "price": str(item.price) if item.price else None,
        "quantity": item.quantity,
        "link": item.link,
        "seller": getattr(item.seller, "name", None) if hasattr(item, "seller") and item.seller else None,
        "condition": getattr(item, "condition", None),
    }


def _handle_auth_error(e: Exception) -> str:
    """Return a helpful error message for auth failures."""
    error_msg = str(e)
    if "OTP_REQUIRED" in error_msg or isinstance(e, OTPRequiredError):
        return (
            "NOT_LOGGED_IN: You must call amazon_login first. "
            "ASK THE USER for their current 6-digit OTP code from their authenticator app, "
            "then call amazon_login with the otp_code parameter."
        )
    if "AMAZON_USERNAME" in error_msg or "AMAZON_PASSWORD" in error_msg:
        return f"CONFIG_ERROR: {error_msg}"
    if "Authentication attempts exhausted" in error_msg:
        return (
            "AUTH_FAILED: Call amazon_login first. If 2FA is enabled, "
            "ASK THE USER for their current 6-digit OTP code from their authenticator app."
        )
    return f"Error: {error_msg}"


# As of mid-2026, Amazon's /your-orders/orders page ships as a client-side-hydrated
# skeleton with no order data in the initial HTML (confirmed against both Chromium and
# Firefox UA fingerprints - it's a platform change, not bot detection). The amazonorders
# library (v4.4.4, latest) parses that initial HTML directly and raises AmazonOrdersError
# ("Could not parse Order history") because the selectors it looks for no longer exist there.
#
# The real order data still comes from the server - it's fetched by an XHR the page fires
# after load, POST {BASE_URL}/ab/your-orders/orderHistory, using an anti-CSRF token and an
# "originalRequestId" that ARE both present in the plain (unrendered) HTML of the initial
# GET. So no JS engine is needed: fetch the skeleton page for those two tokens, then POST
# to the same endpoint the page's own JS calls, and parse the returned HTML fragment
# (which contains real, non-skeleton `div#orderCard` blocks) instead of the shell page.
#
# Confirmed against the live account: only "yoPast3months" (the default filter) round-tripped
# real order data. The account's own filter dropdown only offers "Last 30 days" / "Last 3
# months" - broader time_filter/year requests aren't reliably supported by this endpoint for
# this (Amazon Business) account, so those raise a clear error rather than silently returning
# wrong/empty data.
_TIME_FILTER_IDS = {
    "months-3": "yoPast3months",
    "last30": "yoLast30days",
}


def _extract_ajax_tokens(html: str) -> tuple[str, str]:
    """Pull the anti-CSRF token Amazon embeds in the order-history page.

    Re-diagnosed 2026-08-28: Amazon moved this from a <meta name="anti-csrftoken-a2z"
    content="..."> tag to a hidden form input, <input type="hidden"
    name="anti-csrftoken-a2z" value="...">, and dropped originalRequestId from the
    HTML entirely - the page's own JS now generates it client-side at request time
    (generateNewRequestId(): a random UUID, uppercased, dashes stripped - confirmed
    by reading the page's inline JS, not guessed). It's a request-tracing id, not a
    security token, so a locally-generated one in the same shape round-trips fine.
    """
    csrf_match = re.search(r'name=["\']anti-csrftoken-a2z["\']\s+value=["\']([^"\']+)["\']', html)
    if not csrf_match:
        raise AmazonOrdersError(
            "Could not locate the anti-CSRF token on the order history page - Amazon "
            "likely changed the page markup again."
        )
    original_request_id = uuid.uuid4().hex.upper()
    return csrf_match.group(1), original_request_id


def _fetch_order_history_html(amazon_session: AmazonSession, search_keyword: str = "",
                              time_filter: str = "months-3", page_number: int = 0) -> tuple[str, int]:
    """
    Fetch one page of real order-history HTML via the same AJAX endpoint the Your Orders
    page's own JS uses to hydrate itself. Returns (html_fragment, total_orders).
    """
    if time_filter not in _TIME_FILTER_IDS:
        raise AmazonOrdersError(
            f"time_filter={time_filter!r} isn't supported. This Amazon account's order-history "
            f"endpoint only reliably serves {list(_TIME_FILTER_IDS)} - arbitrary years aren't "
            f"available through it."
        )
    time_id = _TIME_FILTER_IDS[time_filter]

    base_url = amazon_session.config.constants.BASE_URL
    history_url = f"{base_url}/your-orders/orders"

    page_response = amazon_session.get(history_url)
    csrf_token, original_request_id = _extract_ajax_tokens(page_response.response.text)

    payload = {
        "marketplaceId": "marketplaceId",
        "sessionId": "sessionId",
        "businessId": "businessId",
        "pageNumber": page_number,
        "searchKeyword": search_keyword,
        "legalEntities": [],
        "timeFilterOptions": [],
        "filters": {
            "time": {"id": time_id, "displayText": time_id},
            "sortBy": {"id": "yoOrderDate", "displayText": "yoOrderDate"},
            "orderedAndPaidBy": {"id": "yoYourOrdersPaidByYou", "displayText": "yoYourOrdersPaidByYou"},
            "users": {"id": "yoOrderedByYou", "displayText": "yoOrderedByYou"},
            "paymentType": {"id": "yoPaidByYou", "displayText": "yoPaidByYou"},
            "legalEntities": {"id": "yoAllOrganizations", "displayText": "yoAllOrganizations"},
            "orderCondition": {"id": "yoAllOrders", "displayText": "yoAllOrders"},
        },
        "isDefaultFilterSelected": not search_keyword,
        "originalRequestId": original_request_id,
    }

    resp = amazon_session.session.post(
        f"{base_url}/ab/your-orders/orderHistory",
        data={
            "orderHistoryRequestString": json.dumps(payload),
            "refMarker": "ab_ppx_yo_dt_default",
        },
        headers={
            "x-requested-with": "XMLHttpRequest",
            "anti-csrftoken-a2z": csrf_token,
            "accept": "text/html,*/*",
            "content-type": "application/x-www-form-urlencoded",
            "referer": f"{history_url}?timeFilter={time_id}",
        },
    )
    if "/ap/signin" in resp.url:
        raise AmazonOrdersError(
            "The order-history AJAX request got redirected to Amazon's sign-in page instead "
            "of returning data. This shows up after Amazon temporarily throttles/blocks this "
            "account or IP for hitting this undocumented endpoint too much - it is not a "
            "credentials problem. Wait (at least tens of minutes, possibly longer) before "
            "retrying rather than re-authenticating repeatedly, which tends to make it worse."
        )

    if resp.status_code == 503 or "Sorry! Something went wrong" in resp.text:
        raise AmazonOrdersError(
            "Amazon returned its rate-limit/bot-check page for the order-history AJAX "
            "endpoint. Wait a bit before retrying - this endpoint is undocumented and "
            "sensitive to request bursts."
        )

    resp.raise_for_status()

    total_match = re.search(r'data-totalOrders="(\d+)"', resp.text)
    total_orders = int(total_match.group(1)) if total_match else 0

    return resp.text, total_orders


def _parse_order_history_html(html: str) -> list[dict]:
    """Parse the real (non-skeleton) `div#orderCard` blocks the AJAX endpoint returns."""
    soup = BeautifulSoup(html, "html.parser")
    results = []

    for card in soup.select("div#orderCard"):
        order_number = None
        order_number_label = card.find(string=re.compile(r"^\s*Order #\s*$"))
        if order_number_label:
            label_span = order_number_label.find_parent("span")
            value_span = label_span.find_next_sibling("span") if label_span else None
            if value_span:
                order_number = value_span.get_text(strip=True)

        placed_date = None
        placed_label = card.find(string=re.compile(r"^\s*Order placed\s*$"))
        if placed_label:
            label_row = placed_label.find_parent("div")
            date_row = label_row.find_next_sibling("div") if label_row else None
            if date_row:
                placed_date = date_row.get_text(strip=True)

        grand_total = None
        total_label = card.find(string=re.compile(r"^\s*Total\s*$"))
        if total_label:
            label_row = total_label.find_parent("div")
            total_row = label_row.find_next_sibling("div") if label_row else None
            if total_row:
                grand_total = total_row.get_text(strip=True)

        items = []
        for link in card.select('a.a-link-normal[href*="/dp/"]'):
            title = link.get_text(strip=True)
            if not title:
                continue
            price = None
            item_container = link.find_parent("div", class_="a-column")
            if item_container:
                price_span = item_container.find("span", class_="a-color-price")
                if price_span:
                    price = price_span.get_text(strip=True)
            items.append({"title": title, "link": link.get("href"), "price": price, "quantity": 1})

        if order_number:
            results.append({
                "order_number": order_number,
                "order_placed_date": placed_date,
                "grand_total": grand_total,
                "items": items,
            })

    return results


def _search_order_history(amazon_session: AmazonSession, search_keyword: str = "",
                          time_filter: str = "months-3", max_pages: int = 10) -> list[dict]:
    """Page through the AJAX order-history endpoint, parsing every page into order dicts."""
    all_orders = []
    page_number = 0
    total_orders = None

    while page_number < max_pages:
        html, total_orders = _fetch_order_history_html(
            amazon_session, search_keyword=search_keyword, time_filter=time_filter, page_number=page_number
        )
        page_orders = _parse_order_history_html(html)
        if not page_orders:
            break
        all_orders.extend(page_orders)

        page_number += 1
        if total_orders and len(all_orders) >= total_orders:
            break
        time.sleep(1)  # avoid tripping Amazon's rate limiting on this undocumented endpoint

    return all_orders


@mcp.tool()
def amazon_get_order_history(
    year: Optional[int] = None,
    time_filter: Optional[str] = None,
    full_details: bool = False
) -> str:
    """
    Get Amazon order history. Requires amazon_login to be called first.

    Args:
        year: Not currently supported (see time_filter) - accepted for backwards
            compatibility but ignored.
        time_filter: "last30" for past 30 days or "months-3" for past 3 months (default).
            Arbitrary years aren't available through Amazon's order-history endpoint for
            this account.
        full_details: Unused - the AJAX order-history endpoint already returns item-level
            detail per order. Kept for backwards compatibility.

    Returns:
        JSON string containing list of orders with their details.
    """
    try:
        client = get_orders_client()
    except Exception as e:
        return _handle_auth_error(e)

    try:
        orders = _search_order_history(client.amazon_session, time_filter=time_filter or "months-3")
    except AmazonOrdersError as e:
        return f"Error: {e}"

    return json.dumps(orders, indent=2)


@mcp.tool()
def amazon_get_order(order_id: str) -> str:
    """
    Get details for a specific Amazon order. Requires amazon_login to be called first.

    Args:
        order_id: The Amazon order number (e.g., "111-1234567-1234567").

    Returns:
        JSON string containing the order details.
    """
    try:
        client = get_orders_client()
    except Exception as e:
        return _handle_auth_error(e)

    order = client.get_order(order_id)

    return json.dumps(order_to_dict(order), indent=2)


@mcp.tool()
def amazon_search_orders(
    search_term: str,
    year: Optional[int] = None,
    time_filter: Optional[str] = None
) -> str:
    """
    Search Amazon orders by item title. Requires amazon_login to be called first.

    Args:
        search_term: Text to search for in item titles (case-insensitive).
        year: Not currently supported (see time_filter) - accepted for backwards
            compatibility but ignored.
        time_filter: "last30" for past 30 days or "months-3" for past 3 months (default).
            Arbitrary years aren't available through Amazon's order-history endpoint for
            this account.

    Returns:
        JSON string containing matching orders.
    """
    try:
        client = get_orders_client()
    except Exception as e:
        return _handle_auth_error(e)

    try:
        # Filter client-side rather than relying on the endpoint's own (unverified)
        # searchKeyword server-side filtering - safer given how little of this
        # undocumented endpoint has been confirmed.
        orders = _search_order_history(client.amazon_session, time_filter=time_filter or "months-3")
    except AmazonOrdersError as e:
        return f"Error: {e}"

    search_lower = search_term.lower()
    matching_orders = [
        order for order in orders
        if any(search_lower in (item.get("title") or "").lower() for item in order.get("items", []))
    ]

    return json.dumps(matching_orders, indent=2)


def main():
    """Run the MCP server."""
    mcp.run()


if __name__ == "__main__":
    main()
