"""GoHighLevel, Calendly and Shopify tools act only on the caller's own records.

Provider HTTP is faked with ``httpx.MockTransport`` (no network). For every tool
that reads or changes a person's record:

* another person's id gets the same text as an id that does not exist, and no
  write request is made;
* with no call context (or none with a usable number) the tool refuses and makes
  no HTTP request at all;
* the caller's own id works.

Phone numbers are placeholders; the provider stores the caller's with formatting.
"""

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from app.services.call_context import CallContext
from app.services.tools.calendly_tools import CalendlyTools
from app.services.tools.gohighlevel_tools import GHL_BASE_URL, GoHighLevelTools
from app.services.tools.registry import ToolRegistry
from app.services.tools.shopify_tools import ShopifyTools

CALLER = "+15550001111"
CALLER_STORED = "+1 (555) 000-1111"
OTHER = "+15550002222"
SHOP = "demo-shop.myshopify.com"
SHOPIFY_BASE = f"https://{SHOP}/admin/api/{ShopifyTools.API_VERSION}"
REFUSAL = "phone call"  # NO_VERIFIED_CALLER mentions it

CTX = CallContext(provider="twilio", call_id="CAint", direction="inbound", caller_number=CALLER)
NO_NUMBER = CallContext(provider="twilio", call_id="CAint", direction="inbound", caller_number=None)

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class Wire:
    """Records every request a tool makes against a fake provider."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self.requests: list[httpx.Request] = []
        self._handler = handler

    def client(self, base_url: str) -> httpx.AsyncClient:
        def record(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self._handler(request)

        return httpx.AsyncClient(
            base_url=base_url, transport=httpx.MockTransport(record), timeout=5.0
        )

    @property
    def writes(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method in WRITE_METHODS]


def _json(data: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=data)


# --------------------------------------------------------------------------- GHL

GHL_CONTACTS = {
    "c_mine": {"id": "c_mine", "firstName": "Mina", "phone": CALLER_STORED},
    "c_other": {"id": "c_other", "firstName": "Otto", "phone": OTHER},
    "c_nophone": {"id": "c_nophone", "firstName": "Nia", "phone": None},
}
GHL_EVENTS = {"c_mine": [{"id": "e_mine"}], "c_other": [{"id": "e_other"}]}


def _ghl_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/contacts/" and request.method == "GET":
        return _json({"contacts": list(GHL_CONTACTS.values())})  # worst case: everyone
    parts = path.strip("/").split("/")
    if parts[0] == "contacts" and len(parts) == 2 and request.method == "GET":
        contact = GHL_CONTACTS.get(parts[1])
        return _json({"contact": contact}) if contact else _json({}, 404)
    if parts[0] == "contacts" and parts[-1] == "appointments":
        return _json({"events": GHL_EVENTS.get(parts[1], [])})
    return _json({"id": "new", "contact": {"id": "new"}, "event": {"id": "ev"}})


def _ghl(wire: Wire) -> GoHighLevelTools:
    tools = GoHighLevelTools("token", "loc1")
    tools._client = wire.client(GHL_BASE_URL)
    return tools


GHL_BOUND: list[tuple[str, Callable[[GoHighLevelTools, str, CallContext | None], Any]]] = [
    ("get_contact", lambda t, i, c: t.ghl_get_contact(i, call_context=c)),
    ("update_contact", lambda t, i, c: t.ghl_update_contact(i, first_name="Sam", call_context=c)),
    ("add_tags", lambda t, i, c: t.ghl_add_contact_tags(i, ["vip"], call_context=c)),
    (
        "book",
        lambda t, i, c: t.ghl_book_appointment(
            "cal1", i, "2030-01-02T10:00:00Z", "2030-01-02T10:30:00Z", call_context=c
        ),
    ),
    ("get_appointments", lambda t, i, c: t.ghl_get_appointments(i, call_context=c)),
    (
        "opportunity",
        lambda t, i, c: t.ghl_create_opportunity(i, "p1", "s1", "Deal", call_context=c),
    ),
]


@pytest.mark.parametrize(("label", "call"), GHL_BOUND, ids=[g[0] for g in GHL_BOUND])
class TestGhlContactIds:
    async def test_other_persons_contact_is_not_found_and_nothing_is_written(
        self, label: str, call: Callable[..., Any]
    ) -> None:
        wire = Wire(_ghl_handler)
        other = await call(_ghl(wire), "c_other", CTX)
        missing = await call(_ghl(Wire(_ghl_handler)), "c_missing", CTX)
        no_phone = await call(_ghl(wire), "c_nophone", CTX)

        assert other["success"] is False
        assert other == missing == no_phone
        assert wire.writes == []
        assert "Otto" not in json.dumps(other)

    async def test_without_a_context_it_refuses_and_calls_nothing(
        self, label: str, call: Callable[..., Any]
    ) -> None:
        for ctx in (None, NO_NUMBER):
            wire = Wire(_ghl_handler)
            result = await call(_ghl(wire), "c_mine", ctx)
            assert result["success"] is False
            assert REFUSAL in result["error"]
            assert wire.requests == []

    async def test_own_contact_works(self, label: str, call: Callable[..., Any]) -> None:
        wire = Wire(_ghl_handler)
        result = await call(_ghl(wire), "c_mine", CTX)
        assert result["success"] is True, result


class TestGhlOther:
    async def test_cancel_other_persons_appointment_is_not_found_and_not_deleted(self) -> None:
        wire = Wire(_ghl_handler)
        other = await _ghl(wire).ghl_cancel_appointment("e_other", call_context=CTX)
        missing = await _ghl(Wire(_ghl_handler)).ghl_cancel_appointment("e_nope", call_context=CTX)

        assert other["success"] is False
        assert other == missing
        assert wire.writes == []

    async def test_cancel_own_appointment_deletes_it(self) -> None:
        wire = Wire(_ghl_handler)
        result = await _ghl(wire).ghl_cancel_appointment("e_mine", call_context=CTX)
        assert result["success"] is True
        assert [(r.method, r.url.path) for r in wire.writes] == [
            ("DELETE", "/calendars/events/e_mine")
        ]

    async def test_cancel_without_a_context_refuses(self) -> None:
        wire = Wire(_ghl_handler)
        result = await _ghl(wire).ghl_cancel_appointment("e_mine")
        assert result["success"] is False
        assert wire.requests == []

    async def test_search_uses_the_servers_number_and_ignores_the_models_query(self) -> None:
        wire = Wire(_ghl_handler)
        result = await _ghl(wire).ghl_search_contact(OTHER, call_context=CTX)

        assert wire.requests[0].url.params["query"] == CALLER
        assert result["success"] is True
        assert [c["id"] for c in result["contacts"]] == ["c_mine"]

    async def test_search_without_context_refuses(self) -> None:
        wire = Wire(_ghl_handler)
        result = await _ghl(wire).ghl_search_contact(CALLER)
        assert result["success"] is False
        assert wire.requests == []

    async def test_create_contact_for_another_number_is_refused(self) -> None:
        wire = Wire(_ghl_handler)
        result = await _ghl(wire).ghl_create_contact("Sam", OTHER, call_context=CTX)
        assert result["success"] is False
        assert wire.requests == []

    async def test_create_contact_stores_the_callers_number(self) -> None:
        wire = Wire(_ghl_handler)
        result = await _ghl(wire).ghl_create_contact("Sam", "555 000 1111", call_context=CTX)
        # a national-format number is the caller's; it is stored as the server knows it
        assert result["success"] is True
        assert json.loads(wire.writes[0].content)["phone"] == CALLER

    async def test_create_contact_without_context_refuses(self) -> None:
        wire = Wire(_ghl_handler)
        result = await _ghl(wire).ghl_create_contact("Sam", CALLER)
        assert result["success"] is False
        assert wire.requests == []

    async def test_update_cannot_move_a_contact_to_another_number(self) -> None:
        wire = Wire(_ghl_handler)
        result = await _ghl(wire).ghl_update_contact("c_mine", phone=OTHER, call_context=CTX)
        assert result["success"] is False
        assert wire.writes == []


# ---------------------------------------------------------------------- Calendly


def _invitee(number: str | None) -> dict[str, Any]:
    return {
        "email": "x@example.test",
        "name": "Inv",
        "status": "active",
        "text_reminder_number": number,
    }


CAL_EVENTS = {
    "ev_mine": [_invitee(CALLER_STORED)],
    "ev_other": [_invitee(OTHER)],
    "ev_group": [_invitee(OTHER), _invitee(CALLER)],
    "ev_nophone": [_invitee(None)],
}


def _cal_event(uuid: str) -> dict[str, Any]:
    return {
        "uri": f"https://api.calendly.com/scheduled_events/{uuid}",
        "name": "Visit",
        "status": "active",
        "start_time": "2030-01-02T10:00:00Z",
        "end_time": "2030-01-02T10:30:00Z",
        "created_at": "2029-01-01T00:00:00Z",
    }


def _cal_handler(request: httpx.Request) -> httpx.Response:
    parts = request.url.path.strip("/").split("/")
    if parts == ["users", "me"]:
        return _json({"resource": {"uri": "u1", "current_organization": "o1"}})
    if parts == ["scheduled_events"]:
        return _json({"collection": [_cal_event(u) for u in CAL_EVENTS]})
    if parts[0] == "scheduled_events" and parts[1] not in CAL_EVENTS:
        return _json({}, 404)
    if parts[0] == "scheduled_events" and len(parts) == 2:
        return _json({"resource": _cal_event(parts[1])})
    if parts[0] == "scheduled_events" and parts[2] == "invitees":
        return _json({"collection": CAL_EVENTS[parts[1]]})
    return _json({"resource": {}}, 201)  # cancellation


def _cal(wire: Wire) -> CalendlyTools:
    tools = CalendlyTools("token")
    tools._client = wire.client(CalendlyTools.BASE_URL)
    return tools


CAL_BOUND: list[tuple[str, Callable[[CalendlyTools, str, CallContext | None], Any]]] = [
    ("get_event", lambda t, i, c: t.get_event(i, call_context=c)),
    ("cancel_event", lambda t, i, c: t.cancel_event(i, "why", call_context=c)),
]


@pytest.mark.parametrize(("label", "call"), CAL_BOUND, ids=[c[0] for c in CAL_BOUND])
class TestCalendlyEventIds:
    async def test_other_persons_event_is_not_found_and_not_cancelled(
        self, label: str, call: Callable[..., Any]
    ) -> None:
        wire = Wire(_cal_handler)
        other = await call(_cal(wire), "ev_other", CTX)
        missing = await call(_cal(Wire(_cal_handler)), "ev_missing", CTX)
        no_phone = await call(_cal(wire), "ev_nophone", CTX)

        assert other["success"] is False
        assert other == missing == no_phone
        assert wire.writes == []

    async def test_without_a_context_it_refuses_and_calls_nothing(
        self, label: str, call: Callable[..., Any]
    ) -> None:
        for ctx in (None, NO_NUMBER):
            wire = Wire(_cal_handler)
            result = await call(_cal(wire), "ev_mine", ctx)
            assert result["success"] is False
            assert REFUSAL in result["error"]
            assert wire.requests == []

    async def test_own_event_works(self, label: str, call: Callable[..., Any]) -> None:
        wire = Wire(_cal_handler)
        result = await call(_cal(wire), "ev_mine", CTX)
        assert result["success"] is True, result


class TestCalendlyOther:
    async def test_cancel_own_event_posts_the_cancellation(self) -> None:
        wire = Wire(_cal_handler)
        await _cal(wire).cancel_event("ev_mine", call_context=CTX)
        assert [r.url.path for r in wire.writes] == ["/scheduled_events/ev_mine/cancellation"]

    async def test_a_group_event_shows_only_the_callers_own_invitee(self) -> None:
        wire = Wire(_cal_handler)
        result = await _cal(wire).get_event("ev_group", call_context=CTX)
        assert result["success"] is True
        assert len(result["event"]["invitees"]) == 1

    async def test_list_returns_only_events_the_caller_is_invited_to(self) -> None:
        wire = Wire(_cal_handler)
        result = await _cal(wire).list_events(invitee_email="victim@example.test", call_context=CTX)

        assert result["success"] is True
        assert sorted(e["uuid"] for e in result["events"]) == ["ev_group", "ev_mine"]
        assert "invitee_email" not in wire.requests[1].url.params

    async def test_list_without_context_refuses(self) -> None:
        wire = Wire(_cal_handler)
        result = await _cal(wire).list_events()
        assert result["success"] is False
        assert wire.requests == []


# ----------------------------------------------------------------------- Shopify

SHOP_ORDERS = {
    "1001": {"id": 1001, "name": "#1001", "phone": None, "customer": {"phone": CALLER_STORED}},
    "2002": {"id": 2002, "name": "#2002", "phone": OTHER, "customer": {"phone": OTHER}},
    "3003": {"id": 3003, "name": "#3003", "phone": None, "customer": None},
    # a gift: bought by someone else, shipped to the caller
    "4004": {
        "id": 4004,
        "name": "#4004",
        "email": "buyer@example.test",
        "phone": OTHER,
        "customer": {"phone": OTHER},
        "note": "buyer note",
        "shipping_address": {"name": "Recipient", "phone": CALLER, "address1": "1 Test Road"},
        "billing_address": {"name": "Buyer", "phone": OTHER},
        "line_items": [{"name": "Mug", "quantity": 1, "price": "5.00"}],
    },
}
SHOP_CUSTOMERS = {
    "11": {"id": 11, "phone": CALLER_STORED},
    "22": {"id": 22, "phone": OTHER},
}


def _order_body(order: dict[str, Any]) -> dict[str, Any]:
    return {
        "created_at": "2029-01-01T00:00:00Z",
        "financial_status": "paid",
        "fulfillment_status": None,
        "total_price": "10.00",
        "subtotal_price": "10.00",
        "currency": "GBP",
        "line_items": [],
        **order,
    }


def _shop_handler(request: httpx.Request) -> httpx.Response:  # noqa: PLR0911
    path = request.url.path.removeprefix(f"/admin/api/{ShopifyTools.API_VERSION}")
    if path == "/orders.json":
        customer_id = request.url.params.get("customer_id")
        if customer_id:
            return _json({"orders": [_order_body(SHOP_ORDERS["1001"])]})
        wanted = request.url.params.get("name")
        everyone = [o for o in SHOP_ORDERS.values() if wanted in (None, o["name"].lstrip("#"))]
        return _json({"orders": [_order_body(o) for o in everyone]})
    if path.startswith("/orders/") and path.endswith("/fulfillments.json"):
        return _json({"fulfillments": []})
    if path.startswith("/orders/"):
        order = SHOP_ORDERS.get(path.split("/")[2].removesuffix(".json"))
        return _json({"order": _order_body(order)}) if order else _json({}, 404)
    if path == "/customers/search.json":
        return _json({"customers": list(SHOP_CUSTOMERS.values())})
    if path.startswith("/customers/"):
        customer = SHOP_CUSTOMERS.get(path.split("/")[2].removesuffix(".json"))
        return _json({"customer": customer}) if customer else _json({}, 404)
    return _json({}, 404)


def _shop(wire: Wire) -> ShopifyTools:
    tools = ShopifyTools("token", SHOP)
    tools._client = wire.client(SHOPIFY_BASE)
    return tools


SHOP_BOUND: list[tuple[str, str, str, Callable[[ShopifyTools, str, CallContext | None], Any]]] = [
    ("get_order", "1001", "2002", lambda t, i, c: t.get_order(i, call_context=c)),
    ("get_order_tracking", "1001", "2002", lambda t, i, c: t.get_order_tracking(i, call_context=c)),
    ("get_customer_orders", "11", "22", lambda t, i, c: t.get_customer_orders(i, call_context=c)),
]


@pytest.mark.parametrize(
    ("label", "own", "other", "call"), SHOP_BOUND, ids=[s[0] for s in SHOP_BOUND]
)
class TestShopifyIds:
    async def test_other_persons_record_is_not_found(
        self, label: str, own: str, other: str, call: Callable[..., Any]
    ) -> None:
        result = await call(_shop(Wire(_shop_handler)), other, CTX)
        missing = await call(_shop(Wire(_shop_handler)), "999999", CTX)

        assert result["success"] is False
        assert result == missing
        assert "2002" not in json.dumps(result)

    async def test_without_a_context_it_refuses_and_calls_nothing(
        self, label: str, own: str, other: str, call: Callable[..., Any]
    ) -> None:
        for ctx in (None, NO_NUMBER):
            wire = Wire(_shop_handler)
            result = await call(_shop(wire), own, ctx)
            assert result["success"] is False
            assert REFUSAL in result["error"]
            assert wire.requests == []

    async def test_own_record_works(
        self, label: str, own: str, other: str, call: Callable[..., Any]
    ) -> None:
        result = await call(_shop(Wire(_shop_handler)), own, CTX)
        assert result["success"] is True, result


class TestShopifyOther:
    async def test_customer_orders_for_another_customer_asks_for_no_orders(self) -> None:
        wire = Wire(_shop_handler)
        await _shop(wire).get_customer_orders("22", call_context=CTX)
        assert all("customer_id" not in r.url.params for r in wire.requests)

    async def test_search_orders_keeps_only_the_callers(self) -> None:
        result = await _shop(Wire(_shop_handler)).search_orders("1001", call_context=CTX)
        assert result["success"] is True
        assert [o["id"] for o in result["orders"]] == [1001]

    async def test_search_orders_without_context_refuses(self) -> None:
        wire = Wire(_shop_handler)
        result = await _shop(wire).search_orders("1001")
        assert result["success"] is False
        assert wire.requests == []

    async def test_search_customers_uses_the_servers_number(self) -> None:
        wire = Wire(_shop_handler)
        result = await _shop(wire).search_customers(OTHER, call_context=CTX)

        assert wire.requests[0].url.params["query"] == f"phone:{CALLER}"
        assert [c["id"] for c in result["customers"]] == [11]

    async def test_search_customers_without_context_refuses(self) -> None:
        wire = Wire(_shop_handler)
        result = await _shop(wire).search_customers("anything")
        assert result["success"] is False
        assert wire.requests == []

    async def test_catalogue_tools_stay_unbound(self) -> None:
        wire = Wire(lambda _r: _json({"products": []}))
        result = await _shop(wire).execute_tool("shopify_search_products", {"query": "mug"})
        assert result["success"] is True


# ----------------------------------------------------------------------- Registry


async def test_registry_hands_the_call_context_to_all_three() -> None:
    registry = ToolRegistry.__new__(ToolRegistry)
    registry.call_context = CTX
    seen: dict[str, CallContext | None] = {}

    class Spy:
        async def execute_tool(
            self, name: str, arguments: dict[str, Any], *, call_context: CallContext | None = None
        ) -> dict[str, Any]:
            seen[name] = call_context
            return {"success": True}

    registry._get_ghl_tools = Spy  # type: ignore[method-assign,assignment]
    registry._get_calendly_tools = Spy  # type: ignore[method-assign,assignment]
    registry._get_shopify_tools = Spy  # type: ignore[method-assign,assignment]

    for name in ("ghl_get_contact", "calendly_get_event", "shopify_get_order"):
        await registry.execute_tool(name, {})

    assert seen == {
        "ghl_get_contact": CTX,
        "calendly_get_event": CTX,
        "shopify_get_order": CTX,
    }


# ------------------------------------------------------------- review follow-ups


class TestCalendlyCouldNotCheck:
    @staticmethod
    def _handler(
        fail_invitees_for: set[str] = frozenset(),  # type: ignore[assignment]
        pages: dict[str | None, tuple[list[str], str | None]] | None = None,
    ) -> Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            parts = request.url.path.strip("/").split("/")
            if pages is not None and parts == ["scheduled_events"]:
                uuids, nxt = pages[request.url.params.get("page_token")]
                body: dict[str, Any] = {"collection": [_cal_event(u) for u in uuids]}
                if nxt:
                    body["pagination"] = {"next_page_token": nxt}
                return _json(body)
            if len(parts) == 3 and parts[2] == "invitees" and parts[1] in fail_invitees_for:
                return _json({}, 429)
            return _cal_handler(request)

        return handler

    async def test_list_never_says_no_bookings_when_an_invitee_fetch_failed(self) -> None:
        wire = Wire(self._handler({"ev_mine"}))
        result = await _cal(wire).list_events(call_context=CTX)

        assert result["success"] is False
        assert "events" not in result
        assert "couldn't check" in result["error"]

    async def test_list_follows_pagination(self) -> None:
        pages = {None: (["ev_other"], "p2"), "p2": (["ev_mine"], None)}
        result = await _cal(Wire(self._handler(pages=pages))).list_events(call_context=CTX)

        assert result["success"] is True
        assert [e["uuid"] for e in result["events"]] == ["ev_mine"]

    async def test_list_that_hits_the_cap_fails_rather_than_look_complete(self) -> None:
        from app.services.tools import calendly_tools

        pages = {None: (["ev_other", "ev_other"], "p2"), "p2": (["ev_mine"], None)}
        original = calendly_tools.LIST_SCAN_LIMIT
        calendly_tools.LIST_SCAN_LIMIT = 2
        try:
            result = await _cal(Wire(self._handler(pages=pages))).list_events(call_context=CTX)
        finally:
            calendly_tools.LIST_SCAN_LIMIT = original

        assert result["success"] is False
        assert "couldn't check" in result["error"]

    @pytest.mark.parametrize("label", ["get", "cancel"])
    async def test_failed_invitee_fetch_is_could_not_check_not_not_found(self, label: str) -> None:
        wire = Wire(self._handler({"ev_mine"}))
        tools = _cal(wire)
        if label == "get":
            result = await tools.get_event("ev_mine", call_context=CTX)
        else:
            result = await tools.cancel_event("ev_mine", call_context=CTX)

        assert result["success"] is False
        assert "couldn't check" in result["error"]
        assert "not found" not in result["error"].lower()
        assert wire.writes == []


class TestCalendlyCancelSharedEvent:
    async def test_event_with_another_active_invitee_is_not_cancelled(self) -> None:
        wire = Wire(_cal_handler)
        result = await _cal(wire).cancel_event("ev_group", call_context=CTX)

        assert result["success"] is False
        assert "other people" in result["error"]
        assert wire.writes == []

    async def test_other_invitee_already_cancelled_does_not_block(self) -> None:
        CAL_EVENTS["ev_half"] = [{**_invitee(OTHER), "status": "canceled"}, _invitee(CALLER)]
        try:
            wire = Wire(_cal_handler)
            result = await _cal(wire).cancel_event("ev_half", call_context=CTX)
        finally:
            del CAL_EVENTS["ev_half"]

        assert result["success"] is True
        assert [r.url.path for r in wire.writes] == ["/scheduled_events/ev_half/cancellation"]


class TestShopifyGiftRecipient:
    async def test_recipient_gets_status_but_nothing_about_the_buyer(self) -> None:
        result = await _shop(Wire(_shop_handler)).get_order("4004", call_context=CTX)

        assert result["success"] is True
        text = json.dumps(result)
        for secret in ("buyer@example.test", OTHER, "Buyer", "buyer note", "5.00", "10.00"):
            assert secret not in text
        assert result["order"]["order_number"] == "#4004"

    async def test_recipient_may_get_tracking(self) -> None:
        result = await _shop(Wire(_shop_handler)).get_order_tracking("4004", call_context=CTX)
        assert result["success"] is True

    async def test_buyer_still_gets_full_details(self) -> None:
        result = await _shop(Wire(_shop_handler)).get_order("1001", call_context=CTX)
        assert result["success"] is True
        assert "total" in result["order"]

    async def test_search_orders_does_not_list_a_gift_with_buyer_details(self) -> None:
        result = await _shop(Wire(_shop_handler)).search_orders("4004", call_context=CTX)
        assert result["orders"] == []


class TestCheckedIdIsTheSentId:
    async def test_ghl_book_and_opportunity_send_the_normalised_id(self) -> None:
        wire = Wire(_ghl_handler)
        tools = _ghl(wire)
        await tools.ghl_book_appointment(
            "cal1", " c_mine ", "2030-01-02T10:00:00Z", "2030-01-02T10:30:00Z", call_context=CTX
        )
        await tools.ghl_create_opportunity(" c_mine ", "p1", "s1", "Deal", call_context=CTX)

        assert [json.loads(r.content)["contactId"] for r in wire.writes] == ["c_mine", "c_mine"]

    async def test_shopify_customer_orders_asks_for_the_checked_customer(self) -> None:
        wire = Wire(_shop_handler)
        await _shop(wire).get_customer_orders(" 11 ", call_context=CTX)
        asked = [
            r.url.params["customer_id"] for r in wire.requests if "customer_id" in r.url.params
        ]
        assert asked == ["11"]


class TestCalendlyInviteePages:
    """The invitee list of one event is paged; a partial list must never pass as whole."""

    @staticmethod
    def _handler(
        pages: dict[str | None, list[dict[str, Any]]],
        order: list[str | None],
        failing_page: str | None = None,
    ) -> Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            parts = request.url.path.strip("/").split("/")
            if len(parts) == 3 and parts[2] == "invitees":
                token = request.url.params.get("page_token")
                if failing_page is not None and token == failing_page:
                    return _json({}, 500)
                body: dict[str, Any] = {"collection": pages[token]}
                idx = order.index(token)
                if idx + 1 < len(order):
                    body["pagination"] = {"next_page_token": order[idx + 1]}
                return _json(body)
            return _cal_handler(request)

        return handler

    async def test_caller_on_page_two_is_found(self) -> None:
        pages = {None: [_invitee(OTHER)], "p2": [_invitee(CALLER)]}
        wire = Wire(self._handler(pages, [None, "p2"]))
        result = await _cal(wire).get_event("ev_mine", call_context=CTX)

        assert result["success"] is True
        first = next(r for r in wire.requests if r.url.path.endswith("/invitees"))
        assert first.url.params.get("count") == "100"

    async def test_other_active_invitee_on_page_two_blocks_cancel(self) -> None:
        pages = {None: [_invitee(CALLER)], "p2": [_invitee(OTHER)]}
        wire = Wire(self._handler(pages, [None, "p2"]))
        result = await _cal(wire).cancel_event("ev_mine", call_context=CTX)

        assert result["success"] is False
        assert "other people" in result["error"]
        assert wire.writes == []

    async def test_failed_page_two_is_could_not_check_and_nothing_is_written(self) -> None:
        pages = {None: [_invitee(CALLER)], "p2": [_invitee(OTHER)]}
        wire = Wire(self._handler(pages, [None, "p2"], failing_page="p2"))
        result = await _cal(wire).cancel_event("ev_mine", call_context=CTX)

        assert result["success"] is False
        assert "couldn't check" in result["error"]
        assert wire.writes == []

    async def test_endless_pages_hit_the_cap_and_are_could_not_check(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            parts = request.url.path.strip("/").split("/")
            if len(parts) == 3 and parts[2] == "invitees":
                return _json(
                    {"collection": [_invitee(OTHER)], "pagination": {"next_page_token": "again"}}
                )
            return _cal_handler(request)

        wire = Wire(handler)
        result = await _cal(wire).cancel_event("ev_mine", call_context=CTX)

        assert result["success"] is False
        assert "couldn't check" in result["error"]
        assert wire.writes == []
        assert len(wire.requests) < 30
