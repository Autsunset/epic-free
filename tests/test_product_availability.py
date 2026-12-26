from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from epic_free.epic.store import PRODUCT_SIDEBAR, EpicGames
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


def make_store(*, body="", button=None, container="", disabled=None, aria_disabled=None):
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
    legacy.or_.return_value.first = purchase
    locators = {
        "body": SimpleNamespace(inner_text=AsyncMock(return_value=body)),
        "//button//span[text()='Continue']": SimpleNamespace(
            is_visible=AsyncMock(return_value=False)
        ),
        PRODUCT_SIDEBAR: sidebar,
        "button[data-testid='purchase-cta-button']:visible": legacy,
    }
    page = SimpleNamespace(
        title=AsyncMock(return_value=GAME.title), locator=locators.__getitem__, get_by_text=Mock()
    )
    store = EpicGames(page)
    store._goto_product_page = AsyncMock(return_value=True)
    store._capture_purchase_debug = AsyncMock()
    store._click_purchase_button = AsyncMock(return_value=True)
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
        {"body": "Game\nIn Library\nShare"},
        {"button": "Owned", "disabled": ""},
        {"button": "View in Library", "aria_disabled": "true"},
    ],
)
async def test_owned_product_is_skipped(product):
    store = make_store(**product)
    await store.collect_weekly_games([GAME])
    store._click_purchase_button.assert_not_awaited()


async def test_unavailable_game_does_not_prevent_other_games_from_being_processed():
    other = GAME.model_copy(update={"title": "Other", "url": "https://example.org/other"})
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


async def test_free_get_button_ignores_unrelated_coming_soon(monkeypatch):
    store = make_store(body="Base Game\nFree\nGet\nAdd-ons\nComing Soon", button="Get")
    monkeypatch.setattr(
        EpicGames, "_is_device_not_supported_visible", AsyncMock(return_value=False)
    )
    store._handle_device_not_supported_modal = AsyncMock()
    store._handle_instant_checkout = AsyncMock(return_value=True)
    assert await store.add_promotion_to_cart(store.page, [GAME]) == (False, 1, [])
    sidebar = store.page.locator(PRODUCT_SIDEBAR)
    store.page.get_by_text.assert_called_once_with("Free", exact=True)
    sidebar.filter.assert_called_once_with(
        has=store.page.get_by_text.return_value.filter.return_value
    )
    sidebar.filter.return_value.get_by_role.assert_called_once_with(
        "button", name="Get", exact=True
    )
    store._click_purchase_button.assert_awaited_once()


async def test_unrelated_owned_label_does_not_confirm_an_unavailable_offer():
    store = make_store(body="Game\nComing Soon\nOther games\nIn Library")
    sidebar = store.page.locator(PRODUCT_SIDEBAR).first
    sidebar.is_visible.return_value = True
    sidebar.inner_text = AsyncMock(return_value="Game\nCN¥62.00\nBuy Now")
    assert await store.add_promotion_to_cart(store.page, [GAME]) == (False, 0, [GAME.url])
    store._click_purchase_button.assert_not_awaited()
