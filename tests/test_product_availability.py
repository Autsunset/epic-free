import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import Error as PlaywrightError

from epic_free.epic import store as store_module
from epic_free.epic.store import PRODUCT_SIDEBAR, URL_ORDER_HISTORY, EpicAgent, EpicGames
from epic_free.models import PromotionGame

GAME = PromotionGame(
    title="Skull and Bones Deluxe Edition",
    id="offer",
    namespace="game",
    description="",
    offerType="OTHERS",
    url="https://store.epicgames.com/en-US/p/skull-and-bones--deluxe-edition",
)
REGION_MESSAGE = "This content is currently unavailable in your platform or region."
ORDER = {
    "orderType": "PURCHASE",
    "orderId": "123",
    "items": [{"offerId": GAME.id, "namespace": GAME.namespace, "description": GAME.title}],
}


def make_store(
    *, body="", button=None, container="", disabled=None, aria_disabled=None, destination=None
):
    attributes = {"disabled": disabled, "aria-disabled": aria_disabled}
    panel = SimpleNamespace(inner_text=AsyncMock(return_value=container))
    purchase = SimpleNamespace(
        wait_for=AsyncMock(),
        is_visible=AsyncMock(return_value=button is not None),
        inner_text=AsyncMock(return_value=button),
        get_attribute=AsyncMock(side_effect=lambda name, **kwargs: attributes.get(name)),
        locator=lambda selector: panel,
    )
    sidebar = Mock()
    sidebar.first.is_visible = AsyncMock(return_value=False)
    legacy = Mock()
    legacy.or_.return_value = purchase
    history = SimpleNamespace(first=SimpleNamespace(text_content=AsyncMock(return_value="<html>")))
    locators = {
        store_module.CHECKOUT_DIALOG: SimpleNamespace(all=AsyncMock(return_value=[])),
        store_module.PURCHASE_IFRAME_SELECTOR: SimpleNamespace(
            first=SimpleNamespace(is_visible=AsyncMock(return_value=False))
        ),
        "body": SimpleNamespace(inner_text=AsyncMock(return_value=body)),
        "//button//span[text()='Continue']": SimpleNamespace(
            is_visible=AsyncMock(return_value=False)
        ),
        PRODUCT_SIDEBAR: sidebar,
        "button[data-testid='purchase-cta-button']:visible": legacy,
        "pre": history,
    }

    async def navigate(url, **kwargs):
        page.url = destination if destination and url != URL_ORDER_HISTORY else url
        return SimpleNamespace(ok=True)

    page = SimpleNamespace(
        url=GAME.url,
        goto=AsyncMock(side_effect=navigate),
        wait_for_load_state=AsyncMock(),
        title=AsyncMock(return_value=GAME.title),
        locator=locators.__getitem__,
        get_by_text=Mock(),
        frames=[],
    )
    store = EpicGames(page)
    store._capture_purchase_debug = AsyncMock()
    store._click_purchase_button = AsyncMock(return_value=True)
    store._handle_device_not_supported_modal = AsyncMock()
    return store


@pytest.mark.parametrize(
    "product",
    [
        {"body": REGION_MESSAGE},
        {"body": f"{REGION_MESSAGE}\nIn Library"},
        {"body": "Coming Soon"},
        {"body": "Not owned"},
        {"button": "Unavailable", "disabled": ""},
        {"button": "Coming Soon"},
        {"button": "Get", "container": REGION_MESSAGE},
        {"button": "Get", "disabled": ""},
        {"button": "Get", "aria_disabled": "true"},
        {"body": "Game\nIn Library\nShare"},
        {"button": "Get", "container": "Free\nIn Library", "disabled": ""},
        {"button": "Owned", "disabled": ""},
        {"button": "View in Library", "aria_disabled": "true"},
        {"button": "In Library."},
        {"button": "Not In Library"},
        {"button": "IN LIBRARY"},
    ],
)
async def test_blocked_product_is_a_failed_claim(product):
    store = make_store(**product)
    with pytest.raises(RuntimeError, match="skull-and-bones--deluxe-edition"):
        await store.collect_weekly_games([GAME])
    store._click_purchase_button.assert_not_awaited()


@pytest.mark.parametrize(
    "product",
    [
        {"button": "In Library"},
        {"button": "In Library", "disabled": ""},
        {"button": " In Library\n", "aria_disabled": "true"},
    ],
)
async def test_owned_product_is_skipped(product):
    store = make_store(**product)
    await store.collect_weekly_games([GAME])
    store._click_purchase_button.assert_not_awaited()


async def test_unavailable_game_does_not_prevent_other_games_from_being_processed():
    other = GAME.model_copy(
        update={"title": "Other", "url": "https://store.epicgames.com/en-US/p/other"}
    )
    store = make_store(button="Add to Cart")
    purchase = store._purchase_button(store.page)
    purchase.inner_text.side_effect = ["Unavailable", "Add to Cart"]
    store._purchase_free_game = AsyncMock()
    store.page.wait_for_url = AsyncMock()
    with pytest.raises(RuntimeError, match="skull-and-bones--deluxe-edition"):
        await store.collect_weekly_games([GAME, other])
    store._purchase_free_game.assert_awaited_once()
    store._click_purchase_button.assert_awaited_once()
    assert store._click_purchase_button.await_args.args[-1] == other.url


@pytest.mark.parametrize("destination", [None, GAME.url.replace("/en-US/", "/")])
async def test_free_get_button_ignores_unrelated_coming_soon(monkeypatch, destination):
    store = make_store(
        body="Base Game\nFree\nGet\nAdd-ons\nComing Soon", button="Get", destination=destination
    )
    monkeypatch.setattr(
        EpicGames, "_is_device_not_supported_visible", AsyncMock(return_value=False)
    )
    store._handle_instant_checkout = AsyncMock(return_value=True)
    assert await store.add_promotion_to_cart(store.page, [GAME]) == (False, 1, [])
    sidebar = store.page.locator(PRODUCT_SIDEBAR)
    store.page.get_by_text.assert_called_once_with("Free", exact=True)
    sidebar.filter.assert_called_once_with(
        has=store.page.get_by_text.return_value.filter.return_value
    )
    sidebar.filter.return_value.get_by_role.assert_any_call("button", name="Get", exact=True)
    sidebar.filter.return_value.get_by_role.assert_any_call("button", name="In Library", exact=True)
    store._click_purchase_button.assert_awaited_once()


async def test_unrelated_owned_label_does_not_confirm_an_unavailable_offer():
    store = make_store(body="Game\nComing Soon\nOther games\nIn Library")
    sidebar = store.page.locator(PRODUCT_SIDEBAR).first
    sidebar.is_visible.return_value = True
    sidebar.inner_text = AsyncMock(return_value="Game\nCN¥62.00\nBuy Now")
    assert await store.add_promotion_to_cart(store.page, [GAME]) == (False, 0, [GAME.url])
    store._click_purchase_button.assert_not_awaited()


async def test_non_json_history_verifies_each_product_separately(monkeypatch):
    other = GAME.model_copy(
        update={"id": "other", "url": "https://store.epicgames.com/en-US/bundles/other"}
    )
    store = make_store(body="In Library", button="In Library", disabled="")
    store._purchase_button(store.page).inner_text.side_effect = ["In Library", "Get"]
    agent = EpicAgent(store.page)
    agent.epic_games = store
    agent._goto_claim_page = AsyncMock()
    agent._wait_for_claim_page_login_state = AsyncMock(return_value="true")
    monkeypatch.setattr(store_module, "get_promotions", AsyncMock(return_value=[GAME, other]))

    with pytest.raises(RuntimeError) as exc:
        await agent.collect_epic_games()
    assert str(exc.value) == f"Failed to confirm claim flow for promotions: {other.url}"
    assert [call.args[0] for call in store.page.goto.await_args_list] == [
        URL_ORDER_HISTORY,
        GAME.url,
        other.url,
    ]
    store._click_purchase_button.assert_not_awaited()


@pytest.mark.parametrize(
    ("button", "confirmed"),
    [
        ("In Library", True),
        ("View in Library", False),
        ("Owned", False),
        ("Get", False),
        (None, False),
    ],
)
async def test_final_revisit_uses_only_exact_purchase_button_after_non_json_history(
    button, confirmed
):
    store = make_store(body="In Library\nOrder confirmed", button=button)
    assert await store._finalize_unconfirmed_checkout(store.page, GAME) is confirmed
    visits = [call.args[0] for call in store.page.goto.await_args_list]
    assert visits[:2] == [URL_ORDER_HISTORY, GAME.url]
    assert visits.count(GAME.url) == 1
    store._click_purchase_button.assert_not_awaited()


async def test_final_history_match_skips_storefront():
    store = make_store()
    store.page.locator("pre").first.text_content.return_value = json.dumps({"orders": [ORDER]})
    assert await store._finalize_unconfirmed_checkout(store.page, GAME)
    assert [call.args[0] for call in store.page.goto.await_args_list] == [URL_ORDER_HISTORY]


async def test_order_can_appear_while_waiting_for_the_storefront():
    store = make_store(button="Get")
    store.page.locator("pre").first.text_content.side_effect = [
        '{"orders": []}',
        json.dumps({"orders": [ORDER]}),
    ]
    assert await store._finalize_unconfirmed_checkout(store.page, GAME)
    assert [call.args[0] for call in store.page.goto.await_args_list] == [
        URL_ORDER_HISTORY,
        GAME.url,
        URL_ORDER_HISTORY,
    ]
    store._click_purchase_button.assert_not_awaited()


async def test_matching_offer_after_malformed_order_avoids_storefront(monkeypatch):
    store = make_store()
    store.page.locator("pre").first.text_content.return_value = json.dumps(
        {"orders": [None, {}, ORDER]}
    )
    monkeypatch.setattr(store_module, "get_promotions", AsyncMock(return_value=[GAME]))
    agent = EpicAgent(store.page)
    await agent._check_orders()
    assert agent._promotions == []
    assert [call.args[0] for call in store.page.goto.await_args_list] == [URL_ORDER_HISTORY]


@pytest.mark.parametrize(
    "url",
    [
        "http://store.epicgames.com/en-US/p/game",
        "https://store.epicgames.com.example.org/en-US/p/game",
        "https://store.epicgames.com@other.example/en-US/p/game",
        "https://store.epicgames.com:444/en-US/p/game",
        "https://store.epicgames.com/en-US/cart",
        "https://store.epicgames.com/en-US/p/../cart",
        "https://store.epicgames.com/en-US/p/",
    ],
)
async def test_untrusted_promotion_is_never_visited(url):
    store = make_store(button="In Library")
    game = GAME.model_copy(update={"url": url})
    assert await store.add_promotion_to_cart(store.page, [game]) == (False, 0, [url])
    assert not await store._finalize_unconfirmed_checkout(store.page, game)
    assert all(call.args[0] == URL_ORDER_HISTORY for call in store.page.goto.await_args_list)


@pytest.mark.parametrize("kind", ["p", "bundles"])
async def test_epic_can_drop_the_locale_on_the_same_offer(kind):
    game = GAME.model_copy(update={"url": GAME.url.replace("/p/", f"/{kind}/")})
    product = game.url.replace("/en-US/", "/")
    store = make_store(button="In Library", destination=f"{product}/?lang=en-US")
    assert await store.add_promotion_to_cart(store.page, [game]) == (False, 0, [])
    assert await store._is_claimed_state(store.page, game.url)
    assert await store._finalize_unconfirmed_checkout(store.page, game)
    store._click_purchase_button.assert_not_awaited()


@pytest.mark.parametrize(
    "destination",
    [
        "https://store.epicgames.com/en-US/p/other",
        "https://store.epicgames.com/p/other",
        "https://store.epicgames.com/bundles/skull-and-bones--deluxe-edition",
        "https://other.example/en-US/p/game",
    ],
)
async def test_redirect_cannot_prove_ownership_of_another_product(destination):
    store = make_store(button="In Library", destination=destination)
    assert await store.add_promotion_to_cart(store.page, [GAME]) == (False, 0, [GAME.url])
    assert not await store._finalize_unconfirmed_checkout(store.page, GAME)
    assert not await store._is_claimed_state(store.page, GAME.url)
    store._click_purchase_button.assert_not_awaited()


async def test_ambiguous_purchase_buttons_are_unconfirmed():
    store = make_store(button="In Library")
    store._purchase_button(store.page).wait_for.side_effect = PlaywrightError("multiple buttons")
    assert await store.add_promotion_to_cart(store.page, [GAME]) == (False, 0, [GAME.url])
    assert not await store._finalize_unconfirmed_checkout(store.page, GAME)
    store._click_purchase_button.assert_not_awaited()


async def test_error_page_with_unrelated_purchase_button_is_unconfirmed():
    store = make_store(button="In Library")
    store.page.title.return_value = "404 | Page Not Found"
    assert await store.add_promotion_to_cart(store.page, [GAME]) == (False, 0, [GAME.url])
    assert not await store._finalize_unconfirmed_checkout(store.page, GAME)
    store._purchase_button(store.page).inner_text.assert_not_awaited()


async def test_checkout_observation_ignores_unrelated_library_text():
    store = make_store(
        body="Other games\nIn Library\nThank you for your order\nOrder number", button="Add to Cart"
    )
    store.page.frames = [SimpleNamespace(locator=lambda selector: store.page.locator("body"))]
    assert not await store._is_claimed_state(store.page, GAME.url)
    store._purchase_button(store.page).inner_text.return_value = "In Library"
    assert await store._is_claimed_state(store.page, GAME.url)


async def test_live_checkout_needs_receipt_in_one_visible_dialog():
    store = make_store(button="Get")
    confirmation = SimpleNamespace(inner_text=AsyncMock(return_value="Thanks for your order"))
    detail = SimpleNamespace(inner_text=AsyncMock(return_value="Order number 123"))
    store.page.locator(store_module.CHECKOUT_DIALOG).all.return_value = [confirmation, detail]
    assert not await store._is_claimed_state(store.page, GAME.url)
    confirmation.inner_text.return_value = "Thanks for your order\nOrder number 123"
    assert await store._is_claimed_state(store.page, GAME.url)


async def test_live_checkout_checks_cart_success_location():
    store = make_store()
    store.page.url = f"{GAME.url}?next={store_module.URL_CART_SUCCESS}"
    assert not await store._is_claimed_state(store.page, GAME.url)
    store.page.url = f"{store_module.URL_CART_SUCCESS}?order=123"
    assert await store._is_claimed_state(store.page, GAME.url)
