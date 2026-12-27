"""The admin panel and the backend must agree on the URLs.

This whole class of bug - a front-end built against endpoints that were never
registered - is why the admin panel shipped unusable. A reviewer cannot catch it
by reading either side alone, so it is pinned here instead.

The test extracts the paths `admin/src` actually calls, normalises them, and
compares them with the routes `create_app()` registers. `KNOWN_GAPS` is the
explicit list of calls with no backend yet: it must only ever shrink, and the
test fails both when a *new* mismatch appears and when a listed gap is quietly
fixed without being removed here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from geekvpn.presentation.api.app import API_V1_PREFIX, create_app

pytestmark = pytest.mark.integration

ADMIN_SRC = Path(__file__).resolve().parents[2] / "admin" / "src"

#: Endpoints the admin panel calls that the backend does not serve yet.
#:
#: Empty, and meant to stay that way. Every entry it once held is closed: three
#: were routes the products screen calls and nobody had registered, and the rest
#: were stale - listed as missing long after the client had stopped calling them
#: at all, which is why the list is now checked from both directions.
KNOWN_GAPS: frozenset[str] = frozenset()

#: A `${...}` interpolation, tolerating one level of nesting so that
#: `${encodeURIComponent(key)}` collapses to a single segment rather than
#: truncating the path at the first bracket.
_TEMPLATE = re.compile(r"\$\{(?:[^{}]|\{[^{}]*\})*\}")


#: A path the client writes out: `${ROOT}/...` in a template, or a plain
#: `/api/v1/...` string. The reseller portal writes the second kind, and only
#: the first was ever checked - so its texts card called two endpoints that
#: did not exist, and this test passed.
_PATH = re.compile(
    r"(?:fetcher|mutate)<[^(]*>\(\s*(?:'[A-Z]+',\s*)?[`']"
    r"(\$\{ROOT\}/[^`']*|/api/v1/[^`']*)[`']"
)


def _normalise(raw: str) -> str:
    # A trailing `${qs(...)}` or `?a=b` is a query string, not a path segment.
    path = raw.split("${qs")[0].split("?")[0]
    # Expand ${ROOT} before collapsing the rest, or the prefix itself becomes
    # an {id} segment.
    path = path.replace("${ROOT}", f"{API_V1_PREFIX}/admin")
    return _TEMPLATE.sub("{id}", path).rstrip("/")


def called_paths() -> set[str]:
    """Every API path the admin client builds."""
    found: set[str] = set()
    for file in ADMIN_SRC.rglob("*.ts"):
        for raw in _PATH.findall(file.read_text(encoding="utf-8")):
            found.add(_normalise(raw))
    return found


def client_calls() -> set[tuple[str, str]]:
    """Every `mutate('VERB', `${ROOT}/...`)` the client makes, as (verb, path).

    Read-only calls go through `fetcher`, which is GET by construction, so only
    the mutations can disagree about the verb.
    """
    pattern = re.compile(r"mutate<[^(]*>\(\s*'(POST|PUT|PATCH|DELETE)',\s*[`']([^`']+)[`']")
    found: set[tuple[str, str]] = set()
    for file in ADMIN_SRC.rglob("*.ts"):
        for method, raw in pattern.findall(file.read_text(encoding="utf-8")):
            found.add((method, _normalise(raw)))
    return found


def registered_paths() -> set[str]:
    """Registered routes with their parameter names normalised away."""
    return {
        _TEMPLATE.sub("{id}", re.sub(r"\{[^}]*\}", "{id}", path))
        for path in create_app().openapi()["paths"]
    }


def test_the_admin_client_is_actually_reading_from_a_real_directory() -> None:
    """Guards the test itself: a bad path would make everything below vacuous."""
    assert ADMIN_SRC.is_dir()
    assert called_paths()


def test_every_endpoint_the_admin_panel_calls_is_registered() -> None:
    missing = called_paths() - registered_paths() - KNOWN_GAPS
    assert not missing, (
        "The admin panel calls endpoints the backend does not serve:\n  "
        + "\n  ".join(sorted(missing))
        + "\nEither register the route or add it to KNOWN_GAPS with a reason."
    )


def test_no_known_gap_has_been_quietly_closed() -> None:
    """Keeps the gap list honest.

    A gap that got implemented but stayed listed would hide the next real
    regression behind a stale exemption.
    """
    closed = KNOWN_GAPS & registered_paths()
    assert not closed, (
        "These are now registered and must be removed from KNOWN_GAPS:\n  "
        + "\n  ".join(sorted(closed))
    )


def test_no_gap_is_listed_that_the_panel_no_longer_calls() -> None:
    """A gap list only shrinks if a dead entry cannot hide in it.

    Six entries here outlived the calls that justified them, which made the
    list read as six missing features when the real number was three.
    """
    stale = KNOWN_GAPS - called_paths()
    assert not stale, "The admin panel no longer calls these, so they are not gaps: " + ", ".join(
        sorted(stale)
    )


def test_the_ladder_endpoints_are_registered_where_the_panel_calls_them() -> None:
    """The products screen builds three calls that had no route behind them.

    `DurationLadderService` was a finished service with tests and no caller -
    nothing outside its own test file ever constructed it - so an operator
    clicking "generate ladder" got a 404 and no packages.
    """
    registered = registered_paths()

    assert f"{API_V1_PREFIX}/admin/duration-ladder" in registered
    assert f"{API_V1_PREFIX}/admin/catalog/plans/generate-ladder" in registered
    assert f"{API_V1_PREFIX}/admin/catalog/products/{{id}}/plans" in registered


def test_the_ladder_dialog_can_build_every_plan_type_the_domain_has() -> None:
    """A catalogue that can only sell time is half a catalogue.

    The dialog hardcoded `unlimited` and asked for no volume, so `PlanType`
    had three members and the panel could reach one. The quota rule it must
    respect is `Plan._validate_quotas`: exactly one field, chosen by type.
    """
    from geekvpn.domain.catalog.enums import PlanType

    source = (ADMIN_SRC / "lib" / "plans.ts").read_text(encoding="utf-8")

    for plan_type in PlanType:
        assert f"'{plan_type.value}'" in source, (
            f"the admin panel cannot build a {plan_type.value} package"
        )


def test_the_panel_calls_every_route_with_the_method_it_declares() -> None:
    """A path that exists is not a route that answers.

    `KNOWN_GAPS` compares paths and nothing else, so the panel could call a
    real path with the wrong verb and this file stayed green. Publishing a
    package did exactly that: the route is PUT and the client sent POST, so
    every attempt answered 405 and the operator could not put anything on
    sale.
    """
    spec = create_app().openapi()["paths"]
    by_path: dict[str, set[str]] = {
        _TEMPLATE.sub("{id}", re.sub(r"\{[^}]*\}", "{id}", path)): {
            method.upper() for method in operations
        }
        for path, operations in spec.items()
    }

    mismatches: list[str] = []
    for method, path in client_calls():
        allowed = by_path.get(path)
        if allowed is None:
            continue  # a missing path is the other test's job
        if method not in allowed:
            mismatches.append(f"{method} {path} (route accepts {', '.join(sorted(allowed))})")

    assert not mismatches, "the admin panel uses a verb the route refuses:\n  " + "\n  ".join(
        sorted(mismatches)
    )


def test_the_panel_sends_the_state_verbs_the_campaign_route_accepts() -> None:
    """A method check cannot see this one: right path, right verb, wrong words.

    `/campaigns/{id}/state` takes activate, pause or archive. The screen sent
    "published" and "draft" - the vocabulary the *other* state routes use - and
    the campaign switch failed on every flick.
    """
    import re as _re

    from geekvpn.presentation.api.schemas_catalog import CampaignStateRequest

    field = CampaignStateRequest.model_fields["state"]
    pattern = next(m.pattern for m in field.metadata if hasattr(m, "pattern"))
    accepted = set(_re.findall(r"[a-z]+", pattern))

    source = (ADMIN_SRC / "lib" / "api.ts").read_text(encoding="utf-8")
    signature = source[source.index("setCampaignState") : source.index("setCampaignState") + 400]
    offered = set(_re.findall(r"'([a-z]+)'", signature)) - {"put"}

    assert offered <= accepted, (
        f"the panel offers campaign states the route rejects: {sorted(offered - accepted)}"
    )


def test_the_panel_can_walk_the_whole_chain_from_node_to_published_package() -> None:
    """Selling anything requires five links, and any one missing stops it.

    A node, a category, a product, that product bound to the node, and a
    package published under it. `Product.publish` refuses an unbound product
    and `set_plan_state` refuses a package under an unpublished one, so a
    single missing button leaves the catalogue permanently in draft - which is
    exactly what happened: `bindProductPanel` and `setProductState` both
    existed in the client with no screen calling either.
    """
    source = (ADMIN_SRC / "app" / "products" / "page.tsx").read_text(encoding="utf-8")
    client = (ADMIN_SRC / "lib" / "api.ts").read_text(encoding="utf-8")

    for call in ("bindProductPanel", "setProductState", "generateLadder", "setPlanState"):
        assert f"api.{call}(" in source or f"{call}(" in source, (
            f"the products screen never calls {call}, so the chain stops there"
        )
        assert f"{call}:" in client, f"{call} is missing from the client"


def test_the_panel_binds_a_product_with_a_field_the_route_accepts() -> None:
    """The id an operator can see, not one they cannot produce.

    Node ids are strings; the route used to demand a UUID, so the dropdown on
    the products screen could not send anything that validated.
    """
    from geekvpn.presentation.api.schemas_catalog import ProductPanelBindRequest

    accepted = set(ProductPanelBindRequest.model_fields)
    source = (ADMIN_SRC / "lib" / "api.ts").read_text(encoding="utf-8")
    call = source[source.index("bindProductPanel") : source.index("bindProductPanel") + 300]

    assert "nodeId" in call, "the panel no longer sends a node id"
    assert "node_id" in accepted, "the route no longer takes a node id"


def test_a_product_response_names_the_node_it_provisions_from() -> None:
    """`panel_id` is a derived uuid5 nobody can read. The screen shows a server."""
    from geekvpn.presentation.api.schemas_catalog import ProductAdminResponse

    assert "node_id" in ProductAdminResponse.model_fields


def test_the_platform_can_be_given_a_card_without_touching_the_database() -> None:
    """No card, no card-to-card, no sale.

    `sync_scope` reads the destination card out of `billing_card_accounts` and
    says so: rotations must be "something support can do in the panel, not a
    deployment". There was no endpoint and no screen, so the only way to have a
    card was a hand-written INSERT, and `payments.no_active_card` was the log
    line every fresh install produced forever.
    """
    registered = registered_paths()

    assert f"{API_V1_PREFIX}/admin/payments/cards" in registered
    assert f"{API_V1_PREFIX}/admin/payments/cards/{{id}}" in registered

    source = (ADMIN_SRC / "components" / "feature" / "cards-section.tsx").read_text(
        encoding="utf-8"
    )
    for call in ("api.cards(", "api.createCard(", "api.updateCard("):
        assert call in source, f"the cards screen never calls {call}"


def test_a_node_can_be_corrected_after_it_is_created() -> None:
    """The address is the field most likely to be wrong, and it was read-only.

    An operator copies the panel URL out of their browser while looking at the
    dashboard, so it arrives as ".../dashboard/" and every call 405s.
    `api.updatePanel` existed with no caller, so the only remedy was to live
    with the broken node.
    """
    source = (ADMIN_SRC / "components" / "feature" / "node-dialog.tsx").read_text(encoding="utf-8")

    assert "api.updatePanel(" in source, "nothing edits a node"
    assert "api.savePanel(" in source, "nothing creates a node"
    # A blank password must not overwrite the stored credential.
    assert "...(password ? { password } : {})" in source


def test_every_link_in_the_storefront_chain_has_a_control() -> None:
    """The bot shows a package only when category, product and package are all
    published. Each needed a switch; the category had none, so a correctly
    built catalogue stayed invisible with nothing on screen to explain it."""
    source = (ADMIN_SRC / "app" / "products" / "page.tsx").read_text(encoding="utf-8")

    for call in ("setCategoryState", "setProductState", "setPlanState"):
        assert call in source, f"nothing on the products screen calls {call}"


def test_the_review_queue_is_reachable_from_the_panel() -> None:
    """Approve and reject existed with nothing to approve.

    `GET /admin/payments` defaults to `pending_review` because that is the
    queue, and no screen called it - so a customer could transfer money, send a
    receipt, and wait while the payment sat exactly where it was meant to sit,
    with the buttons that would clear it one page away and unreachable.
    """
    client = (ADMIN_SRC / "lib" / "api.ts").read_text(encoding="utf-8")
    screen = (ADMIN_SRC / "app" / "payments" / "page.tsx").read_text(encoding="utf-8")
    nav = (ADMIN_SRC / "lib" / "nav.ts").read_text(encoding="utf-8")

    assert "payments: (params" in client, "the client cannot list payments"
    for call in ("api.payments(", "api.approvePayment(", "api.rejectPayment("):
        assert call in screen, f"the queue screen never calls {call}"
    assert "'/payments'" in nav, "the queue is not in the sidebar, so nobody will find it"


def test_the_receipt_image_is_reachable_from_the_review_screen() -> None:
    """Approving a transfer you cannot see is a signature on a blank page.

    The proof carries a Telegram file id and nothing else. The panel has no bot
    token - and must not be given one - so the image was unreachable and an
    operator either approved on trust or went looking through Telegram.
    """
    registered = registered_paths()

    assert f"{API_V1_PREFIX}/admin/payments/{{id}}/receipt" in registered

    screen = (ADMIN_SRC / "app" / "payments" / "page.tsx").read_text(encoding="utf-8")
    assert "api.receiptUrl(" in screen, "the review dialog never shows the receipt"


def test_the_receipt_endpoint_reads_the_file_id_from_the_payment() -> None:
    """A Telegram file id is a bearer token for whatever it points at.

    Taking one from the caller would turn this endpoint into a way to read any
    file the bot can see, so it is looked up from the payment being reviewed.
    """
    source = (
        ADMIN_SRC.parents[1]
        / "src"
        / "geekvpn"
        / "presentation"
        / "api"
        / "routers"
        / "admin_payments.py"
    ).read_text(encoding="utf-8")
    receipt = source[source.index('"/{payment_id}/receipt"') :]

    assert "scope.payments.get(payment_id)" in receipt
    assert "file_id: str" not in receipt.split("async def payment_receipt")[1][:400]


# -- query parameters ---------------------------------------------------------------
#
# FastAPI ignores a query parameter it does not declare, so a filter sent under
# the wrong name is not an error - it is a filter that does nothing. Three
# screens had one: products sent `categoryId` (the endpoint reads
# `category_id`), coupons sent `state` (it read `active_only`), and the
# dashboard sent `days` (it took none). Each showed the unfiltered answer.

_QS_CALL = re.compile(r"fetcher<[^(]*>\(\s*`([^`]*?)\$\{qs\((\{.*?\}|params)\)\}`", re.S)
_PARAMS_TYPE = re.compile(r"[(,]\s*params:\s*\{([^}]*)\}")
#: A key, written `key: value` or as the shorthand `{ key }`.
_KEY = re.compile(r"(?:^|[,{\s])([a-zA-Z_]\w*)\s*(?=[:,}?]|$)")


def _query_keys(source: str, start: int, argument: str) -> set[str]:
    """The keys a `qs(...)` call sends: written out, or the type of `params`."""
    if argument != "params":
        return {
            key
            for key in _KEY.findall(argument.strip("{}"))
            # `key: value` pairs and `key` shorthands; values are not keys.
            if not key[0].isupper()
        } - {"params"}
    signature = list(_PARAMS_TYPE.finditer(source, 0, start))[-1]
    return {
        line.split(":")[0].strip().rstrip("?")
        for line in re.split(r"[;\n]", signature.group(1))
        if ":" in line
    }


def query_calls() -> list[tuple[str, set[str]]]:
    found = []
    for file in ADMIN_SRC.rglob("*.ts"):
        source = file.read_text(encoding="utf-8")
        for match in _QS_CALL.finditer(source):
            # Only the key half of each `key: value` pair.
            argument = match.group(2)
            if argument != "params":
                argument = re.sub(r":\s*[^,}]+", "", argument)
            found.append((_normalise(match.group(1)), _query_keys(source, match.start(), argument)))
    return found


def declared_query_parameters() -> dict[str, set[str]]:
    declared: dict[str, set[str]] = {}
    for path, operations in create_app().openapi()["paths"].items():
        names = {
            parameter["name"]
            for operation in operations.values()
            for parameter in operation.get("parameters", [])
            if parameter["in"] == "query"
        }
        declared[_TEMPLATE.sub("{id}", re.sub(r"\{[^}]*\}", "{id}", path))] = names
    return declared


def test_the_query_calls_were_found() -> None:
    assert len(query_calls()) > 10


def test_every_query_parameter_the_panel_sends_is_one_the_endpoint_reads() -> None:
    declared = declared_query_parameters()
    # Pagination the client turns into limit/offset before sending.
    client_side = {"page", "pageSize"}
    unread = [
        f"{path}: {sorted(keys - declared.get(path, set()) - client_side)}"
        for path, keys in query_calls()
        if keys - declared.get(path, set()) - client_side
    ]

    assert not unread, "Sent and silently ignored:\n  " + "\n  ".join(unread)
