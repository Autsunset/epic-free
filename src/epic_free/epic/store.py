# -*- coding: utf-8 -*-
# Time       : 2022/1/16 0:25
# Author     : QIN2DIM
# GitHub     : https://github.com/QIN2DIM
# Description: 游戏商城控制句柄

import asyncio
import json
import time
from contextlib import suppress
from typing import List
from urllib.parse import urlsplit

from hcaptcha_challenger.agent import AgentV
from loguru import logger
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Frame, Page
from playwright.async_api import expect, TimeoutError, FrameLocator
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from tenacity import retry, retry_if_exception_type, stop_after_attempt

from epic_free.models import Order, OrderItem
from epic_free.models import PromotionGame
from epic_free.epic.auth import EpicAuthorization, EpicManualActionRequiredError
from epic_free.epic.promotions import get_promotions
from epic_free.config import RUNTIME_DIR, settings
from epic_free.captcha import prepare_challenge_agent

URL_CLAIM = "https://store.epicgames.com/en-US/free-games"
URL_LOGIN = (
    f"https://www.epicgames.com/id/login?lang=en-US&noHostRedirect=true&redirectUrl={URL_CLAIM}"
)
URL_CART = "https://store.epicgames.com/en-US/cart"
URL_CART_SUCCESS = "https://store.epicgames.com/en-US/cart/success"
URL_ORDER_HISTORY = "https://www.epicgames.com/account/v2/payment/ajaxGetOrderHistory"
ORDER_HISTORY_PATH = "/account/v2/payment/ajaxGetOrderHistory"


URL_PRODUCT_PAGE = "https://store.epicgames.com/en-US/p/"
URL_PRODUCT_BUNDLES = "https://store.epicgames.com/en-US/bundles/"
PURCHASE_IFRAME_SELECTOR = (
    "//iframe[contains(@id, 'webPurchaseContainer') or contains(@src, 'purchase')]"
)
CHECKOUT_BUTTON_TEXTS = ("PLACE ORDER", "ADD TO LIBRARY")
PRODUCT_SIDEBAR = 'main section[class*="sidebar" i]:visible'
OWNERSHIP_LABELS = {
    "IN LIBRARY",
    "OWNED",
    "IN YOUR LIBRARY",
    "ALREADY OWNED",
    "VIEW IN LIBRARY",
    "GO TO LIBRARY",
    "YOU OWN THIS GAME",
    "YOU ALREADY OWN THIS GAME",
}
PurchaseContainer = FrameLocator | Frame | Page


def _unavailable_reason(text: str) -> str | None:
    text = " ".join(text.upper().split())
    if "UNAVAILABLE" in text:
        if "PLATFORM OR REGION" in text:
            return "unavailable on this platform or in this region"
        return "unavailable"
    if "COMING SOON" in text:
        return "coming soon"
    return None


async def _select_saved_account_if_needed(page: Page) -> bool:
    """Handle Epic's account chooser during both order lookup and checkout."""
    current = urlsplit(page.url)
    if current.hostname == "www.epicgames.com" and current.path == "/id/login":
        await page.wait_for_function(
            "() => location.pathname !== '/id/login'", timeout=10000
        )
        current = urlsplit(page.url)
    if current.hostname != "www.epicgames.com" or current.path != "/id/login/switch-account":
        return False

    await page.locator('[role="button"][id^="account-"]').first.wait_for(
        state="visible", timeout=10000
    )
    if not await EpicAuthorization(page)._select_saved_account():
        raise RuntimeError("Epic account selection is unavailable")
    return True


async def _fetch_order_history(page: Page) -> dict:
    """Read the first order-history page, completing the saved-account handoff if needed."""
    await page.goto(URL_ORDER_HISTORY, wait_until="domcontentloaded", timeout=15000)
    if await _select_saved_account_if_needed(page):
        await page.wait_for_function(
            """() => location.hostname === 'accounts.epicgames.com'
                && location.pathname === '/account/v2/payment/ajaxGetOrderHistory'""",
            timeout=15000,
        )

    current = urlsplit(page.url)
    if current.hostname not in {"www.epicgames.com", "accounts.epicgames.com"} or (
        current.path != ORDER_HISTORY_PATH
    ):
        raise RuntimeError(
            "Epic order history redirected to an unexpected page "
            f"(host={current.hostname!r}, path={current.path!r})"
        )

    text_content = await page.locator("pre").first.text_content(timeout=5000)
    payload = json.loads(text_content or "")
    if not isinstance(payload, dict) or not isinstance(payload.get("orders"), list):
        raise ValueError("Epic order history returned an invalid response")
    return payload


def _matches_promotion(item: OrderItem, promotion: PromotionGame) -> bool:
    """A shared product namespace may contain several distinct editions."""
    if promotion.id:
        return item.offerId == promotion.id
    return bool(promotion.namespace) and item.namespace == promotion.namespace


class EpicAgent:
    def __init__(self, page: Page):
        self.page = page
        self.epic_games = EpicGames(self.page)
        self._promotions: List[PromotionGame] = []
        self._orders: List[OrderItem] = []

    def _needs_privacy_policy_correction(self) -> bool:
        return "/id/login/correction/privacy-policy" in self.page.url

    def _needs_mfa_setup_prompt(self) -> bool:
        return "/id/login/mfa/add" in self.page.url

    @staticmethod
    def _privacy_policy_confirmation_message(current_url: str) -> str:
        return (
            "Epic account requires a manual privacy-policy confirmation. "
            "Please sign in once in a normal browser, complete the confirmation page, "
            f"and rerun the workflow. current_url={current_url}"
        )

    @staticmethod
    def _mfa_setup_prompt_message(current_url: str) -> str:
        return (
            "Epic account is showing the MFA setup prompt after login. "
            "Please sign in once in a normal browser, skip or finish that prompt, "
            f"and rerun the workflow. current_url={current_url}"
        )

    async def _get_login_status(self, timeout_ms: int = 30000) -> str | None:
        if self._needs_privacy_policy_correction() or self._needs_mfa_setup_prompt():
            return None

        try:
            return await self.page.locator("//egs-navigation").get_attribute(
                "isloggedin", timeout=timeout_ms
            )
        except PlaywrightTimeoutError:
            logger.warning(
                "Timed out while waiting for //egs-navigation on claim page | current_url='{}'",
                self.page.url,
            )
            return None

    async def _wait_for_claim_page_login_state(self, timeout_seconds: int = 45) -> str:
        deadline = time.monotonic() + timeout_seconds

        while time.monotonic() < deadline:
            if self._needs_privacy_policy_correction():
                raise EpicManualActionRequiredError(
                    self._privacy_policy_confirmation_message(self.page.url)
                )

            if self._needs_mfa_setup_prompt():
                raise EpicManualActionRequiredError(self._mfa_setup_prompt_message(self.page.url))

            status = await self._get_login_status(timeout_ms=1500)
            if status in {"true", "false"}:
                return status

            await self.page.wait_for_timeout(500)

        if self._needs_mfa_setup_prompt():
            raise EpicManualActionRequiredError(self._mfa_setup_prompt_message(self.page.url))

        raise RuntimeError(
            "Could not determine Epic login state because //egs-navigation did not appear. "
            f"current_url={self.page.url}"
        )

    async def _goto_claim_page(self, attempts: int = 3) -> None:
        for attempt in range(1, attempts + 1):
            try:
                await self.page.goto(URL_CLAIM, wait_until="domcontentloaded", timeout=45000)
                return
            except (PlaywrightTimeoutError, PlaywrightError) as err:
                logger.warning(
                    "Claim page navigation timed out during collection ({}/{}) | current_url='{}' err={}",
                    attempt,
                    attempts,
                    self.page.url,
                    err,
                )
                with suppress(Exception):
                    await self.page.evaluate("window.stop()")

                if "store.epicgames.com" in self.page.url and "free-games" in self.page.url:
                    logger.warning(
                        "Continuing with partially loaded claim page during collection | current_url='{}'",
                        self.page.url,
                    )
                    return

                if attempt < attempts:
                    await self.page.wait_for_timeout(2000 * attempt)

        raise PlaywrightTimeoutError("Timed out navigating to Epic claim page")

    async def _sync_order_history(self):
        if self._orders:
            return
        completed_orders: List[OrderItem] = []
        try:
            data = await _fetch_order_history(self.page)
            for _order in data["orders"]:
                order = Order(**_order)
                if order.orderType != "PURCHASE":
                    continue
                for item in order.items:
                    if not item.namespace or len(item.namespace) != 32:
                        continue
                    completed_orders.append(item)
        except Exception as err:
            logger.warning(err)
        self._orders = completed_orders

    async def _check_orders(self):
        await self._sync_order_history()
        all_promotions = await get_promotions(raise_on_error=True)
        claimed_promotions = []
        self._promotions = []
        for promotion in all_promotions:
            if any(_matches_promotion(item, promotion) for item in self._orders):
                claimed_promotions.append(promotion)
            else:
                self._promotions.append(promotion)

        for promotion in claimed_promotions:
            logger.success(
                f"Game already claimed previously - title='{promotion.title}' url='{promotion.url}'"
            )

        if not all_promotions:
            logger.info("No active free games in the Epic promotions feed")
        elif not self._promotions:
            logger.success("All week-free games are already in the library")

    async def collect_epic_games(self):
        await self._goto_claim_page()

        if self._needs_privacy_policy_correction():
            raise EpicManualActionRequiredError(
                self._privacy_policy_confirmation_message(self.page.url)
            )

        status = await self._wait_for_claim_page_login_state()
        if status == "false":
            raise RuntimeError("Epic Games session cookies are unavailable after authentication")

        await self._check_orders()
        if not self._promotions:
            return

        for p in self._promotions:
            pj = json.dumps({"title": p.title, "url": p.url}, indent=2, ensure_ascii=False)
            logger.debug(f"Discover promotion \n{pj}")

        await self.epic_games.collect_weekly_games(self._promotions)
        logger.debug("All tasks in the workflow have been completed")


class EpicGames:
    def __init__(self, page: Page):
        self.page = page
        self._promotions: List[PromotionGame] = []

    @staticmethod
    async def _locator_visible_text(locator, timeout: int | None = None) -> str:
        with suppress(Exception):
            options = {} if timeout is None else {"timeout": timeout}
            return " ".join(((await locator.inner_text(**options)) or "").upper().split())
        return ""

    @staticmethod
    async def _page_text(page: Page, timeout: int | None = None) -> str:
        return await EpicGames._locator_visible_text(page.locator("body"), timeout=timeout)

    @staticmethod
    async def _frame_texts(page: Page, timeout: int | None = None) -> list[str]:
        texts: list[str] = []
        options = {} if timeout is None else {"timeout": timeout}
        for frame in page.frames:
            with suppress(Exception):
                body = frame.locator("body")
                text = await body.inner_text(**options)
                if text:
                    texts.append(" ".join(text.upper().split()))
        return texts

    @staticmethod
    async def _combined_text(
        page: Page, timeout: int | None = None, frame_timeout: int | None = None
    ) -> str:
        chunks = [await EpicGames._page_text(page, timeout=timeout)]
        chunks.extend(
            await EpicGames._frame_texts(
                page, timeout=frame_timeout if frame_timeout is not None else timeout
            )
        )
        return "\n".join(filter(None, chunks))

    @staticmethod
    def _purchase_button(page: Page):
        legacy = page.locator("button[data-testid='purchase-cta-button']:visible")
        # The new storefront has no test id. Keep the free price and Get button
        # in the same product sidebar, away from paid add-ons and recommendations.
        free_price = page.get_by_text("Free", exact=True).filter(visible=True)
        sidebar = page.locator(PRODUCT_SIDEBAR).filter(has=free_price)
        get_button = sidebar.get_by_role("button", name="Get", exact=True)
        return legacy.or_(get_button).first

    @staticmethod
    async def _purchase_button_text(page: Page) -> str:
        purchase_btn = EpicGames._purchase_button(page)
        with suppress(Exception):
            if await purchase_btn.is_visible(timeout=500):
                return await EpicGames._locator_visible_text(purchase_btn, timeout=1000)
        return ""

    @staticmethod
    async def _purchase_frame_text(page: Page) -> str:
        with suppress(Exception):
            purchase_frame_body = page.frame_locator(PURCHASE_IFRAME_SELECTOR).first.locator("body")
            frame_text = await purchase_frame_body.inner_text()
            if frame_text:
                return " ".join(frame_text.upper().split())
        return ""

    @staticmethod
    async def _visible_hcaptcha_frame_urls(
        page: Page, min_width: int = 160, min_height: int = 40
    ) -> list[str]:
        urls: list[str] = []

        for frame in page.frames:
            frame_url = (frame.url or "").lower()
            if "hcaptcha" not in frame_url:
                continue

            with suppress(Exception):
                frame_element = await frame.frame_element()
                frame_box = await frame_element.evaluate("""
                    (element) => {
                      const rect = element.getBoundingClientRect();
                      const style = window.getComputedStyle(element);
                      return {
                        width: rect.width,
                        height: rect.height,
                        visible:
                          rect.width > 0 &&
                          rect.height > 0 &&
                          style.visibility !== 'hidden' &&
                          style.display !== 'none' &&
                          style.opacity !== '0'
                      };
                    }
                    """)
                if (
                    isinstance(frame_box, dict)
                    and frame_box.get("visible")
                    and frame_box.get("width", 0) >= min_width
                    and frame_box.get("height", 0) >= min_height
                ):
                    urls.append(frame.url)

        return urls

    @staticmethod
    async def _is_locator_visible(locator, timeout: int = 300) -> bool:
        with suppress(Exception):
            return await locator.first.is_visible(timeout=timeout)
        return False

    @staticmethod
    async def _click_visible_continue_button(page: Page) -> bool:
        candidates = [
            page.get_by_role("button", name="Continue"),
            page.locator(
                "//button[normalize-space(.)='Continue' or .//span[normalize-space(.)='Continue']]"
            ),
        ]

        for locator in candidates:
            with suppress(Exception):
                count = await locator.count()
                for index in range(count - 1, -1, -1):
                    button = locator.nth(index)
                    if not await button.is_visible(timeout=250):
                        continue
                    try:
                        await button.click(timeout=2000, force=True)
                        return True
                    except Exception:
                        with suppress(Exception):
                            await button.evaluate("(element) => element.click()")
                            return True

        with suppress(Exception):
            clicked = await page.evaluate("""
                () => {
                  const isVisible = (element) => {
                    const rect = element.getBoundingClientRect();
                    const style = window.getComputedStyle(element);
                    return rect.width > 0 && rect.height > 0 &&
                      style.visibility !== 'hidden' &&
                      style.display !== 'none';
                  };

                  const candidates = Array.from(document.querySelectorAll('button'))
                    .filter((button) => (button.innerText || '').trim() === 'Continue')
                    .filter(isVisible);

                  const button = candidates.at(-1);
                  if (!button) {
                    return false;
                  }

                  button.click();
                  return true;
                }
                """)
            if clicked:
                return True

        with suppress(Exception):
            clicked = await page.evaluate("""
                () => {
                  const normalize = (value) => (value || '').replace(/\\s+/g, ' ').trim().toUpperCase();
                  const isVisible = (element) => {
                    const rect = element.getBoundingClientRect();
                    const style = window.getComputedStyle(element);
                    return rect.width > 0 && rect.height > 0 &&
                      style.visibility !== 'hidden' &&
                      style.display !== 'none' &&
                      style.opacity !== '0';
                  };

                  const modalMarkers = [
                    'DEVICE NOT SUPPORTED',
                    'NOT COMPATIBLE WITH YOUR CURRENT DEVICE'
                  ];
                  const containerSelectors = [
                    '[role="dialog"]',
                    'dialog',
                    '[aria-modal="true"]',
                    '[data-testid*="modal"]',
                    '[class*="modal"]',
                    '[class*="Modal"]',
                    '[class*="overlay"]',
                    '[class*="Overlay"]'
                  ];

                  const containers = [];
                  for (const selector of containerSelectors) {
                    for (const element of document.querySelectorAll(selector)) {
                      if (containers.includes(element) || !isVisible(element)) {
                        continue;
                      }
                      const text = normalize(element.innerText);
                      if (modalMarkers.some((marker) => text.includes(marker))) {
                        containers.push(element);
                      }
                    }
                  }

                  const visibleButtons = [];
                  for (const container of containers) {
                    for (const button of container.querySelectorAll('button')) {
                      if (isVisible(button)) {
                        visibleButtons.push(button);
                      }
                    }
                  }

                  let continueButton = null;
                  for (let index = visibleButtons.length - 1; index >= 0; index -= 1) {
                    const button = visibleButtons[index];
                    if (normalize(button.innerText).includes('CONTINUE')) {
                      continueButton = button;
                      break;
                    }
                  }
                  const fallbackButton =
                    visibleButtons.length > 0 ? visibleButtons[visibleButtons.length - 1] : null;
                  const button = continueButton || fallbackButton;

                  if (!button) {
                    return false;
                  }

                  button.click();
                  return true;
                }
                """)
            if clicked:
                return True

        return False

    @staticmethod
    async def _device_not_supported_marker_present(
        page: Page, timeout: int = 500, frame_timeout: int = 300
    ) -> bool:
        try:
            combined_text = await EpicGames._combined_text(
                page, timeout=timeout, frame_timeout=frame_timeout
            )
        except Exception:
            return False

        markers = ("DEVICE NOT SUPPORTED", "NOT COMPATIBLE WITH YOUR CURRENT DEVICE")
        return any(marker in combined_text for marker in markers)

    @staticmethod
    async def _claim_state_reason(page: Page, url: str) -> str | None:
        if URL_CART_SUCCESS in page.url:
            return "cart success URL"

        combined_text = await EpicGames._combined_text(page)
        button_text = await EpicGames._purchase_button_text(page)

        visible_order_confirmation = [
            page.get_by_text("Thanks for your order", exact=False),
            page.get_by_text("Thank you for your order", exact=False),
        ]
        visible_order_supporting = [
            page.get_by_text("Order number", exact=False),
            page.get_by_text("Ready to install your product", exact=False),
            page.get_by_text("Continue browsing", exact=False),
            page.get_by_text("Download launcher", exact=False),
        ]

        if any(
            [await EpicGames._is_locator_visible(locator) for locator in visible_order_confirmation]
        ) and any(
            [await EpicGames._is_locator_visible(locator) for locator in visible_order_supporting]
        ):
            return "visible checkout order confirmation modal"

        order_popup_markers = [
            ("THANK YOU FOR YOUR ORDER", "ORDER NUMBER"),
            ("THANK YOU FOR YOUR ORDER", "READY TO INSTALL YOUR PRODUCT"),
            ("THANKS FOR YOUR ORDER", "ORDER NUMBER"),
            ("THANKS FOR YOUR ORDER", "READY TO INSTALL YOUR PRODUCT"),
        ]
        page_claim_markers = [
            "ORDER CONFIRMED",
            "IN LIBRARY",
            "IN YOUR LIBRARY",
            "VIEW IN LIBRARY",
            "GO TO LIBRARY",
        ]

        for primary_marker, secondary_marker in order_popup_markers:
            if primary_marker in combined_text and secondary_marker in combined_text:
                return (
                    f"checkout order confirmation markers '{primary_marker}' + '{secondary_marker}'"
                )

        if _unavailable_reason(button_text) or (
            "UNAVAILABLE IN YOUR PLATFORM OR REGION" in combined_text
        ):
            return None

        if button_text in OWNERSHIP_LABELS:
            return f"purchase button marker '{button_text}'"

        if "GET" == button_text and "DEVICE NOT SUPPORTED" in combined_text:
            logger.warning(
                f"Page still shows Get and device modal text; claim is not complete - {url=}"
            )

        for marker in page_claim_markers:
            if marker in combined_text and (marker == "ORDER CONFIRMED" or button_text != "GET"):
                return f"page/frame marker '{marker}'"

        return None

    @staticmethod
    async def _is_claimed_state(page: Page, url: str) -> bool:
        reason = await EpicGames._claim_state_reason(page, url)
        if reason:
            logger.success(f"Game already claimed / in library ({reason}) - {url=}")
            return True

        return False

    @staticmethod
    async def _capture_purchase_debug(page: Page, reason: str, url: str):
        stamp = int(time.time())
        target = RUNTIME_DIR.joinpath("purchase_debug")
        target.mkdir(parents=True, exist_ok=True)
        safe_reason = reason.lower().replace(" ", "_")
        await page.screenshot(path=target.joinpath(f"{safe_reason}-{stamp}.png"), full_page=True)
        with suppress(Exception):
            page_text = await page.locator("body").text_content()
            frame_texts = await EpicGames._frame_texts(page)
            target.joinpath(f"{safe_reason}-{stamp}.txt").write_text(
                (
                    f"URL: {page.url}\nSOURCE_URL: {url}\n\n"
                    f"[MAIN PAGE]\n{page_text or ''}\n\n"
                    f"[FRAMES]\n" + "\n\n--- FRAME ---\n".join(frame_texts)
                ),
                encoding="utf-8",
            )
        logger.info(f"Saved purchase debug screenshot - reason={reason} url={url}")

    @staticmethod
    async def _goto_product_page(page: Page, url: str, title: str, attempts: int = 3) -> bool:
        for attempt in range(1, attempts + 1):
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                with suppress(Exception):
                    await page.wait_for_load_state("networkidle", timeout=8000)
                return True
            except TimeoutError as err:
                logger.warning(
                    "Product page navigation timed out ({}/{}) - title='{}' url='{}' err={}",
                    attempt,
                    attempts,
                    title,
                    url,
                    err,
                )
                with suppress(Exception):
                    await page.evaluate("window.stop()")

                if url.rstrip("/") in page.url.rstrip("/"):
                    purchase_btn = EpicGames._purchase_button(page)
                    body_text = ""
                    with suppress(Exception):
                        body_text = await page.locator("body").text_content(timeout=2000) or ""
                    if await EpicGames._is_locator_visible(purchase_btn, timeout=1000) or body_text:
                        logger.warning(
                            "Continuing with partially loaded product page - title='{}' url='{}'",
                            title,
                            url,
                        )
                        return True

                if attempt < attempts:
                    await page.wait_for_timeout(2000 * attempt)
                    continue

        await EpicGames._capture_purchase_debug(page, "navigation_failed", url)
        return False

    @staticmethod
    async def _is_device_not_supported_visible(page: Page) -> bool:
        return await EpicGames._device_not_supported_marker_present(page)

    @staticmethod
    async def _has_purchase_progress(page: Page, url: str) -> bool:
        if URL_CART_SUCCESS in page.url:
            return True

        if await EpicGames._is_claimed_state(page, url):
            return True

        if await EpicGames._is_checkout_security_check_visible(page):
            return True

        with suppress(Exception):
            iframe = page.locator(PURCHASE_IFRAME_SELECTOR).first
            if await iframe.is_visible(timeout=500):
                return True

        with suppress(Exception):
            button_text = await EpicGames._purchase_button_text(page)
            if any(marker in button_text for marker in ("IN CART", "VIEW IN CART", "CHECK OUT")):
                return True

        for frame_text in await EpicGames._frame_texts(page):
            if EpicGames._looks_like_checkout_frame(frame_text):
                return True

        return False

    @staticmethod
    def _looks_like_checkout_frame(text: str) -> bool:
        normalized = " ".join((text or "").upper().split())
        if not normalized:
            return False

        checkout_markers = (
            ("CHECKOUT", "PLACE ORDER"),
            ("CHECKOUT", "ADD TO LIBRARY"),
            ("THIS IS FREE", "ADD TO LIBRARY"),
            ("ADD IT TO YOUR LIBRARY", "ADD TO LIBRARY"),
            ("REVIEW AND PLACE ORDER", "ORDER SUMMARY"),
            ("VERIFY YOUR INFORMATION", "ORDER SUMMARY"),
        )
        return any(all(marker in normalized for marker in markers) for markers in checkout_markers)

    @staticmethod
    async def _click_by_coordinates(page: Page, locator) -> None:
        box = await locator.bounding_box(timeout=2000)
        if not box:
            raise RuntimeError("button bounding box is unavailable")
        await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)

    async def _click_purchase_button(self, page: Page, purchase_btn, url: str) -> bool:
        with suppress(Exception):
            await purchase_btn.scroll_into_view_if_needed(timeout=2000)

        click_attempts = (
            ("standard", lambda: purchase_btn.click(timeout=5000, no_wait_after=True)),
            ("dispatch", lambda: purchase_btn.dispatch_event("click")),
            ("dom", lambda: purchase_btn.evaluate("(button) => button.click()")),
            ("coordinate", lambda: self._click_by_coordinates(page, purchase_btn)),
            ("force", lambda: purchase_btn.click(force=True, timeout=5000, no_wait_after=True)),
        )

        for name, action in click_attempts:
            if await EpicGames._is_device_not_supported_visible(page):
                logger.warning(
                    "Device not supported modal blocking purchase click - dismissing before {} attempt - {}",
                    name,
                    url,
                )
                await EpicGames._handle_device_not_supported_modal(page, url, timeout_ms=5000)

            try:
                await asyncio.wait_for(action(), timeout=7000)
            except Exception as err:
                logger.warning("Purchase button {} click failed - {} err={!r}", name, url, err)
                continue

            await page.wait_for_timeout(2500)

            # Get sometimes routes through the saved-account chooser even when
            # the store reports a valid session. Checkout resumes automatically.
            if await _select_saved_account_if_needed(page):
                await page.wait_for_function(
                    "() => location.hostname === 'store.epicgames.com'", timeout=30000
                )
                logger.debug("Returned to Epic Store after selecting the checkout account")
                return True

            if await EpicGames._is_device_not_supported_visible(page):
                logger.warning(
                    "Device not supported modal appeared after {} click - dismissing - {}",
                    name,
                    url,
                )
                await EpicGames._handle_device_not_supported_modal(page, url, timeout_ms=5000)
                await page.wait_for_timeout(1500)

            if await self._has_purchase_progress(page, url):
                logger.debug("Purchase button {} click produced progress - {}", name, url)
                return True

            logger.debug(
                "Purchase button {} click returned without visible progress - {}", name, url
            )

        if await EpicGames._device_not_supported_marker_present(
            page, timeout=1500, frame_timeout=800
        ):
            logger.warning(
                "Purchase button click made no progress because device modal is still blocking - {}",
                url,
            )
            await EpicGames._handle_device_not_supported_modal(page, url, timeout_ms=5000)
            await page.wait_for_timeout(1500)
            if await self._has_purchase_progress(page, url):
                logger.debug("Device modal dismissal restored claim progress - {}", url)
                return True

        await self._capture_purchase_debug(page, "click_no_effect", url)
        return False

    @staticmethod
    async def _handle_device_not_supported_modal(
        page: Page, url: str, timeout_ms: int = 8000
    ) -> bool:
        elapsed = 0
        captured = False

        while elapsed < timeout_ms:
            if await EpicGames._device_not_supported_marker_present(page):
                logger.warning(
                    f"Device not supported modal detected - attempting to continue. {url=}"
                )
                if not captured:
                    await EpicGames._capture_purchase_debug(page, "device_not_supported", url)
                    captured = True

                try:
                    if await EpicGames._click_visible_continue_button(page):
                        await page.wait_for_timeout(2000)
                        if not await EpicGames._device_not_supported_marker_present(
                            page, timeout=1200, frame_timeout=800
                        ):
                            logger.success("Dismissed device not supported modal")
                            return True

                        logger.warning(
                            "Device not supported modal is still visible after clicking Continue"
                        )
                    else:
                        logger.debug(
                            "Device modal is visible but its Continue button is not clickable yet"
                        )
                except Exception as err:
                    logger.warning(f"Failed to dismiss device not supported modal: {err}")
                    await EpicGames._capture_purchase_debug(
                        page, "device_not_supported_click_failed", url
                    )

            await page.wait_for_timeout(500)
            elapsed += 500

        if captured:
            logger.warning(f"Device not supported modal did not clear before timeout - {url=}")
            await EpicGames._capture_purchase_debug(page, "device_not_supported_timeout", url)

        return False

    @staticmethod
    async def _log_purchase_button_context(page: Page, purchase_btn, url: str):
        btn_text = ""
        with suppress(Exception):
            btn_text = ((await purchase_btn.inner_text(timeout=1000)) or "").strip()

        disabled = None
        with suppress(Exception):
            disabled = await purchase_btn.get_attribute("disabled", timeout=1000)

        aria_disabled = None
        with suppress(Exception):
            aria_disabled = await purchase_btn.get_attribute("aria-disabled", timeout=1000)

        btn_class = None
        with suppress(Exception):
            btn_class = await purchase_btn.get_attribute("class", timeout=1000)

        btn_testid = None
        with suppress(Exception):
            btn_testid = await purchase_btn.get_attribute("data-testid", timeout=1000)

        container_text = ""

        with suppress(Exception):
            container = purchase_btn.locator(
                "xpath=ancestor::*[self::section or self::aside or self::div][1]"
            )
            container_text = ((await container.inner_text(timeout=1000)) or "").strip()[:800]

        logger.debug(
            (
                "Purchase button context | url={} | text='{}' | disabled={} | "
                "aria-disabled={} | testid={} | class={} | container='{}'"
            ),
            url,
            btn_text,
            disabled,
            aria_disabled,
            btn_testid,
            btn_class,
            container_text,
        )
        return btn_text, container_text, disabled, aria_disabled

    @staticmethod
    async def _agree_license(page: Page):
        logger.debug("Agree license")
        with suppress(TimeoutError):
            await page.click("//label[@for='agree']", timeout=4000)
            accept = page.locator("//button//span[text()='Accept']")
            if await accept.is_enabled():
                await accept.click()

    @staticmethod
    async def _active_purchase_container(
        page: Page, place_order_timeout: int = 15000, confirm_timeout: int = 5000
    ):
        logger.debug("Scanning for purchase iframe...")
        wpc = page.frame_locator(PURCHASE_IFRAME_SELECTOR).first

        logger.debug("Looking for checkout submit button...")
        confirm_btn = wpc.locator("//button[contains(@class, 'payment-confirm__btn')]")

        for button_text in CHECKOUT_BUTTON_TEXTS:
            checkout_btn = wpc.locator("button", has_text=button_text)
            try:
                await expect(checkout_btn).to_be_visible(timeout=place_order_timeout)
                logger.debug("✅ Found '{}' button via text match", button_text)
                return wpc, checkout_btn
            except AssertionError:
                pass

        try:
            await expect(confirm_btn).to_be_visible(timeout=confirm_timeout)
            logger.debug("✅ Found button via CSS class match")
            return wpc, confirm_btn
        except AssertionError:
            pass

        logger.debug(
            "Primary checkout buttons not found with purchase iframe selector; scanning frames."
        )

        containers = [*page.frames, page]
        for container in containers:
            with suppress(Exception):
                body_text = await container.locator("body").inner_text(timeout=500)
                if not EpicGames._looks_like_checkout_frame(body_text):
                    continue

                confirm_btn = container.locator(
                    "//button[contains(@class, 'payment-confirm__btn')]"
                )

                for button_text in CHECKOUT_BUTTON_TEXTS:
                    checkout_btn = container.locator("button", has_text=button_text)
                    try:
                        await expect(checkout_btn).to_be_visible(timeout=place_order_timeout)
                        logger.debug(
                            "✅ Found '{}' button by scanning checkout containers", button_text
                        )
                        return container, checkout_btn
                    except AssertionError:
                        pass

                try:
                    await expect(confirm_btn).to_be_visible(timeout=confirm_timeout)
                    logger.debug("✅ Found payment confirm button by scanning checkout containers")
                    return container, confirm_btn
                except AssertionError:
                    pass

        logger.warning("Primary buttons not found in checkout containers.")
        raise AssertionError("Could not find checkout submit button in checkout containers")

    @staticmethod
    async def _uk_confirm_order(wpc: PurchaseContainer):
        logger.debug("UK confirm order")
        with suppress(TimeoutError):
            accept = wpc.locator("//button[contains(@class, 'payment-confirm__btn')]")
            if await accept.is_enabled(timeout=5000):
                await accept.click()
                return True

    @staticmethod
    async def _has_disabled_payment_state(payment_btn) -> bool:
        disabled = await payment_btn.get_attribute("disabled")
        aria_disabled = await payment_btn.get_attribute("aria-disabled")
        class_name = (await payment_btn.get_attribute("class") or "").lower()

        return (
            disabled is not None
            or aria_disabled == "true"
            or "payment-btn--disabled" in class_name
            or "disabled" in class_name.split()
        )

    @staticmethod
    async def _visible_talon_overlay_id(page: Page) -> str | None:
        overlay = page.locator(
            "//*[contains(@id, 'talon_container') or contains(@class, 'talon_container')]"
        )
        count = await overlay.count()

        for index in range(count - 1, -1, -1):
            candidate = overlay.nth(index)
            with suppress(Exception):
                if not await candidate.is_visible(timeout=200):
                    continue
                overlay_id = await candidate.get_attribute("id")
                if overlay_id:
                    return overlay_id
                return "talon_overlay"

        return None

    async def _wait_for_checkout_ready(
        self, page: Page, url: str, timeout_ms: int = 15000
    ) -> tuple[PurchaseContainer, object] | None:
        elapsed = 0

        while elapsed < timeout_ms:
            if await self._is_checkout_security_check_visible(page):
                logger.debug(f"Checkout readiness interrupted by security check. {url=}")
                return None

            try:
                payload = await self._active_purchase_container(
                    page, place_order_timeout=500, confirm_timeout=500
                )
            except AssertionError:
                await page.wait_for_timeout(500)
                elapsed += 500
                continue

            _wpc, payment_btn = payload
            overlay_id = await self._visible_talon_overlay_id(page)
            disabled_state = await self._has_disabled_payment_state(payment_btn)

            if not overlay_id and not disabled_state:
                return payload

            logger.debug(
                "Checkout container is visible but not ready yet. {} | overlay={} | button={}",
                url,
                overlay_id,
                await self._payment_button_state(payment_btn),
            )
            await page.wait_for_timeout(750)
            elapsed += 750

        logger.debug(f"Checkout container never became ready before timeout. {url=}")
        return None

    async def _wait_for_purchase_state(self, page: Page, url: str, timeout_ms: int = 20000):
        elapsed = 0

        while elapsed < timeout_ms:
            await self._handle_device_not_supported_modal(page, url, timeout_ms=1000)

            if await self._is_claimed_state(page, url):
                return "claimed", None

            if await self._is_checkout_security_check_visible(page):
                return "security", None

            payload = await self._wait_for_checkout_ready(page, url, timeout_ms=1000)
            if payload is not None:
                return "checkout", payload

            await page.wait_for_timeout(500)
            elapsed += 1500

        return "pending", None

    @staticmethod
    async def _is_checkout_security_check_visible(page: Page) -> bool:
        page_markers = [
            "ONE MORE STEP",
            "PLEASE COMPLETE A SECURITY CHECK TO CONTINUE",
            "PLEASE DRAG THE ICON ON THE BOTTOM TO THE PLACE WHERE IT FITS",
            "PLEASE DRAG THE ICON ON THE LEFT TO THE PLACE WHERE IT FITS",
            "VERIFY THAT YOU ARE HUMAN",
            "VERIFY YOU ARE HUMAN",
        ]
        purchase_frame_markers = [*page_markers, "I AM HUMAN", "SKIP"]
        purchase_frame_marker_pairs = [("PLEASE TRY AGAIN", "VERIFY")]

        visible_locators = [
            page.get_by_text("One more step", exact=False),
            page.get_by_text("Please complete a security check to continue", exact=False),
            page.locator("//iframe[contains(@src, 'hcaptcha') or contains(@title, 'hCaptcha')]"),
            page.frame_locator(PURCHASE_IFRAME_SELECTOR).first.locator(
                "//iframe[contains(@src, 'hcaptcha') or contains(@title, 'hCaptcha')]"
            ),
        ]

        for locator in visible_locators:
            with suppress(Exception):
                if await locator.first.is_visible(timeout=300):
                    return True

        if await EpicGames._visible_hcaptcha_frame_urls(page):
            return True

        page_text = await EpicGames._page_text(page)
        if any(marker in page_text for marker in page_markers):
            return True

        purchase_frame_text = await EpicGames._purchase_frame_text(page)
        return any(marker in purchase_frame_text for marker in purchase_frame_markers) or any(
            all(marker in purchase_frame_text for marker in markers)
            for markers in purchase_frame_marker_pairs
        )

    async def _resolve_checkout_security_check(
        self,
        page: Page,
        agent: AgentV,
        url: str,
        max_wait_ms: int = 600000,
        max_consecutive_failures: int = 3,
    ) -> bool:
        if not await self._is_checkout_security_check_visible(page):
            return True

        logger.warning(f"Checkout security check detected - starting solve loop. {url=}")

        started_at = time.monotonic()
        attempt = 0
        # ``last_solve_clean`` records whether the most recent ``agent.wait_for_challenge()``
        # returned without raising. A vanished security-check dialog is only treated as
        # solved when the prior solve was clean — otherwise a captcha *timeout* that closed
        # the dialog would be misreported as success and leave Place Order spinning on a
        # game that was never claimed. ``consecutive_failures`` bails out of the loop early
        # when the solver keeps failing (e.g. hCaptcha never returns a payload on a
        # datacenter IP), so this game is abandoned quickly instead of burning max_wait_ms.
        last_solve_clean = False
        consecutive_failures = 0

        while (time.monotonic() - started_at) * 1000 < max_wait_ms:
            attempt += 1

            if await self._is_claimed_state(page, url):
                logger.success(f"Checkout security check resolved into claimed state - {url=}")
                return True

            if last_solve_clean and not await self._is_checkout_security_check_visible(page):
                logger.success(
                    f"Checkout security check cleared before solve attempt {attempt} - {url=}"
                )
                return True

            elapsed_seconds = int(time.monotonic() - started_at)
            logger.info(
                f"Solving checkout security check (attempt {attempt}, elapsed {elapsed_seconds}s)"
            )

            if attempt <= 3 or attempt % 2 == 0:
                await self._capture_purchase_debug(
                    page, f"checkout_security_check_attempt_{attempt}", url
                )

            await page.wait_for_timeout(2500)

            try:
                await agent.wait_for_challenge()
                last_solve_clean = True
                consecutive_failures = 0
            except Exception as err:
                last_solve_clean = False
                consecutive_failures += 1
                logger.warning(
                    f"Checkout security check solve attempt failed (attempt {attempt}): {err}"
                )
                if attempt <= 3 or attempt % 2 == 0:
                    await self._capture_purchase_debug(
                        page, f"checkout_security_check_failed_{attempt}", url
                    )
                if consecutive_failures >= max_consecutive_failures:
                    logger.warning(
                        f"Checkout security check gave up after {consecutive_failures} "
                        f"consecutive solve failures - {url=}"
                    )
                    await self._capture_purchase_debug(
                        page, "checkout_security_check_unresolved", url
                    )
                    return False

            await page.wait_for_timeout(1500)

            if await self._is_claimed_state(page, url):
                logger.success(
                    f"Checkout security check solved successfully into claimed state - {url=}"
                )
                return True

            if last_solve_clean and not await self._is_checkout_security_check_visible(page):
                logger.success(f"Checkout security check solved successfully - {url=}")
                return True

            outcome = await self._observe_checkout_outcome(page, url, timeout_ms=10000)
            logger.debug(
                f"Checkout security check follow-up outcome after attempt {attempt}: {outcome} | {url=}"
            )
            if outcome == "claimed":
                logger.success(f"Checkout security check resolved into claimed state - {url=}")
                return True
            if outcome == "checkout" and last_solve_clean:
                logger.success(f"Checkout security check cleared back to checkout - {url=}")
                return True

        logger.warning(f"Checkout security check remained visible after timeout - {url=}")
        await self._capture_purchase_debug(page, "checkout_security_check_unresolved", url)
        return False

    async def _probe_checkout_challenge(self, page: Page, agent: AgentV, url: str) -> bool:
        logger.debug(f"Probing checkout for latent challenge. {url=}")
        if await self._is_checkout_security_check_visible(page):
            logger.debug(f"Checkout challenge probe found visible challenge before waiting. {url=}")
            return True

        try:
            await asyncio.wait_for(agent.wait_for_challenge(), timeout=25)
        except Exception as err:
            if await self._is_checkout_security_check_visible(page):
                logger.warning(
                    f"Checkout challenge probe detected challenge artifacts after wait failure: {err} | {url=}"
                )
                return True
            logger.info(f"No solvable latent checkout challenge detected: {err}")
            return False

        await page.wait_for_timeout(1500)
        await self._capture_purchase_debug(page, "checkout_challenge_probe", url)
        return True

    async def _extended_checkout_challenge_probe(
        self, page: Page, agent: AgentV, url: str, timeout_seconds: int = 90
    ) -> bool:
        logger.warning(
            "Checkout remained on Place Order after repeated attempts - running extended challenge probe. {}",
            url,
        )

        try:
            await asyncio.wait_for(agent.wait_for_challenge(), timeout=timeout_seconds)
        except Exception as err:
            if await self._is_checkout_security_check_visible(page):
                logger.warning(
                    f"Extended checkout challenge probe left a visible challenge behind: {err} | {url=}"
                )
                await self._capture_purchase_debug(page, "checkout_challenge_extended_visible", url)
                return True

            logger.info(
                f"Extended checkout challenge probe ended without a solvable challenge: {err}"
            )
            return False

        await page.wait_for_timeout(1500)
        await self._capture_purchase_debug(page, "checkout_challenge_extended_probe", url)
        return True

    async def _is_promotion_in_order_history(self, promotion: PromotionGame) -> bool:
        try:
            payload = await _fetch_order_history(self.page)
        except Exception as err:
            logger.warning(
                f"Failed to verify order history for promotion '{promotion.title}': {err!r}"
            )
            return False

        for order_payload in payload.get("orders", []):
            with suppress(Exception):
                order = Order(**order_payload)
                if order.orderType != "PURCHASE":
                    continue
                for item in order.items:
                    if _matches_promotion(item, promotion):
                        logger.success(
                            "Promotion found in order history - title='{}' namespace='{}' offer='{}'",
                            promotion.title,
                            promotion.namespace,
                            promotion.id,
                        )
                        return True

        return False

    async def _finalize_unconfirmed_checkout(self, page: Page, promotion: PromotionGame) -> bool:
        url = promotion.url

        await self._handle_device_not_supported_modal(page, url, timeout_ms=5000)
        if await self._is_claimed_state(page, url):
            logger.success(
                f"🎉 Instant checkout confirmed claim state during final verification - {url=}"
            )
            return True

        if await self._is_promotion_in_order_history(promotion):
            logger.success(f"🎉 Instant checkout confirmed via order history - {url=}")
            return True

        try:
            await page.goto(url, wait_until="load", timeout=15000)
            await page.wait_for_timeout(2500)
        except Exception as reload_err:
            logger.warning(f"Final instant checkout page revisit failed: {reload_err}")
            await self._capture_purchase_debug(page, "instant_checkout_final_reload_failed", url)
            return False

        if await self._is_claimed_state(page, url):
            logger.success(f"🎉 Instant checkout confirmed claim state after final reload - {url=}")
            return True

        if await self._is_promotion_in_order_history(promotion):
            logger.success(f"🎉 Instant checkout confirmed via order history after reload - {url=}")
            return True

        return False

    @staticmethod
    async def _payment_button_state(payment_btn) -> str:
        parts: list[str] = []

        with suppress(Exception):
            text = ((await payment_btn.text_content()) or "").strip()
            if text:
                parts.append(f"text='{text}'")

        for attr in ("disabled", "aria-disabled", "aria-busy", "class"):
            with suppress(Exception):
                value = await payment_btn.get_attribute(attr)
                if value:
                    parts.append(f"{attr}='{value}'")

        return " | ".join(parts) if parts else "state_unavailable"

    async def _submit_place_order(self, payment_btn, url: str) -> None:
        logger.debug(
            "Submitting place order. {} | before={}",
            url,
            await self._payment_button_state(payment_btn),
        )

        with suppress(Exception):
            await payment_btn.scroll_into_view_if_needed(timeout=2000)

        async def current_payment_button():
            with suppress(Exception):
                _wpc, refreshed_btn = await self._active_purchase_container(
                    self.page, place_order_timeout=1000, confirm_timeout=500
                )
                return refreshed_btn
            return payment_btn

        click_attempts = (
            ("standard", lambda btn: btn.click(timeout=5000)),
            ("force", lambda btn: btn.click(force=True, timeout=5000)),
            ("dispatch", lambda btn: btn.dispatch_event("click", timeout=5000)),
            ("dom", lambda btn: btn.evaluate("(button) => button.click()", timeout=5000)),
            ("keyboard", lambda btn: btn.press("Enter", timeout=2000)),
        )

        for name, action in click_attempts:
            active_btn = await current_payment_button()

            try:
                await action(active_btn)
            except TimeoutError as err:
                logger.warning(f"Place Order {name} click timed out. {url=} err={err}")
                continue
            except Exception as err:
                logger.warning(f"Place Order {name} click failed. {url=} err={err}")
                continue

            await self.page.wait_for_timeout(1500)
            if not await self._is_locator_visible(active_btn, timeout=750):
                logger.debug(f"Place Order button disappeared after {name} click. {url=}")
                return

            logger.debug(
                "Place Order state after {} click: {} | {}",
                name,
                url,
                await self._payment_button_state(active_btn),
            )
            return

        logger.warning(
            "All Place Order submission strategies completed without a visible click success. {} | {}",
            url,
            await self._payment_button_state(payment_btn),
        )
        await self.page.wait_for_timeout(1500)

    async def _observe_checkout_outcome(self, page: Page, url: str, timeout_ms: int = 20000) -> str:
        elapsed = 0

        while elapsed < timeout_ms:
            await self._handle_device_not_supported_modal(page, url, timeout_ms=1000)

            if await self._is_checkout_security_check_visible(page):
                return "security"

            if await self._is_claimed_state(page, url):
                return "claimed"

            with suppress(Exception):
                await self._active_purchase_container(
                    page, place_order_timeout=500, confirm_timeout=500
                )

            await page.wait_for_timeout(1000)
            elapsed += 1500

        return "checkout"

    async def _handle_instant_checkout(self, page: Page, promotion: PromotionGame) -> bool:
        url = promotion.url
        logger.info("🚀 Triggering Instant Checkout Flow...")
        agent = prepare_challenge_agent(AgentV(page=page, agent_config=settings))

        try:
            state, payload = await self._wait_for_purchase_state(page, url, timeout_ms=25000)
            if state == "claimed":
                logger.success(f"🎉 Instant checkout resolved to claimed state - {url=}")
                return True

            if state == "security":
                if not await self._resolve_checkout_security_check(page, agent, url):
                    return False
                state = "checkout"
                payload = None

            if state != "checkout" or payload is None:
                logger.warning(f"Instant checkout never reached a checkout container - {url=}")
                await self._capture_purchase_debug(page, "instant_checkout_not_reached", url)
                return False

            for attempt in range(1, 5):
                if state == "claimed":
                    logger.success(f"🎉 Instant checkout confirmed claim state - {url=}")
                    return True

                if state != "checkout" or payload is None:
                    state, payload = await self._wait_for_purchase_state(
                        page, url, timeout_ms=10000
                    )
                    if state == "claimed":
                        logger.success(
                            f"🎉 Instant checkout confirmed claim state after state refresh - {url=}"
                        )
                        return True
                    if state == "security":
                        if not await self._resolve_checkout_security_check(page, agent, url):
                            return False
                        state = "checkout"
                        payload = None
                        continue
                    if state != "checkout" or payload is None:
                        break

                _wpc, payment_btn = payload
                logger.debug(
                    "Place Order submission cycle ({}/{}) | button_text={}",
                    attempt,
                    4,
                    await payment_btn.text_content(),
                )
                await self._submit_place_order(payment_btn, url)

                if await self._is_checkout_security_check_visible(page):
                    if not await self._resolve_checkout_security_check(page, agent, url):
                        return False
                    outcome = await self._observe_checkout_outcome(page, url, timeout_ms=20000)
                    logger.debug(
                        f"Checkout outcome after solving security check: {outcome} | {url=}"
                    )
                    if outcome == "claimed":
                        logger.success(
                            f"🎉 Instant checkout confirmed claim state after security check - {url=}"
                        )
                        return True
                    state = "checkout" if outcome == "checkout" else outcome
                    payload = None
                    continue

                logger.debug("No explicit checkout security check detected after Place Order")
                with suppress(Exception):
                    await self._probe_checkout_challenge(page, agent, url)

                outcome = await self._observe_checkout_outcome(page, url, timeout_ms=20000)
                logger.debug(f"Checkout outcome after Place Order: {outcome} | {url=}")
                if outcome == "claimed":
                    logger.success(
                        f"🎉 Instant checkout confirmed claim state after Place Order - {url=}"
                    )
                    return True
                if outcome == "checkout" and attempt >= 2:
                    challenge_detected = await self._extended_checkout_challenge_probe(
                        page, agent, url
                    )
                    if challenge_detected and await self._is_checkout_security_check_visible(page):
                        if not await self._resolve_checkout_security_check(page, agent, url):
                            return False
                    if challenge_detected:
                        outcome = await self._observe_checkout_outcome(page, url, timeout_ms=30000)
                        logger.debug(f"Checkout outcome after extended probe: {outcome} | {url=}")
                        if outcome == "claimed":
                            logger.success(
                                f"🎉 Instant checkout confirmed claim state after extended probe - {url=}"
                            )
                            return True
                state = "checkout" if outcome == "checkout" else outcome
                payload = None

            logger.warning(f"Instant checkout ended without a confirmed claim state - {url=}")
            await self._capture_purchase_debug(page, "instant_checkout_unconfirmed", url)
            return await self._finalize_unconfirmed_checkout(page, promotion)

        except Exception as err:
            logger.warning(f"Instant checkout warning: {err}")
            return await self._recover_after_checkout_error(page, promotion, url)

    async def _recover_after_checkout_error(
        self, page: Page, promotion: PromotionGame, url: str
    ) -> bool:
        """Best-effort recovery after an exception during instant checkout.

        Every step here touches the page and may itself fail if the browser/driver
        is already dead (e.g. "Connection closed while reading from the driver").
        Such secondary failures are contained so a single game's crash does not
        propagate and abort the whole collection run — the game is simply skipped.
        """
        with suppress(Exception):
            await self._capture_purchase_debug(page, "instant_checkout_warning", url)
        try:
            with suppress(Exception):
                logger.debug(f"Instant checkout fallback | current_url={page.url}")
            await self._handle_device_not_supported_modal(page, url, timeout_ms=5000)
            if await self._is_claimed_state(page, url):
                logger.success(f"🎉 Instant checkout recovered into claimed state - {url=}")
                return True

            return await self._finalize_unconfirmed_checkout(page, promotion)
        except Exception as recovery_err:
            logger.warning(
                f"Instant checkout recovery abandoned after a browser error: "
                f"{recovery_err} - {url=}"
            )
            return False

    async def add_promotion_to_cart(
        self, page: Page, promotions: List[PromotionGame]
    ) -> tuple[bool, int, List[str]]:
        has_pending_cart_items = False
        instant_claimed = 0
        failed_urls: List[str] = []

        for promotion in promotions:
            url = promotion.url
            game_title = promotion.title
            if not await self._goto_product_page(page, url, game_title):
                failed_urls.append(url)
                continue

            # 404 检测
            title = await page.title()
            if "404" in title or "Page Not Found" in title:
                logger.error(f"❌ Invalid URL (404 Page): {url}")
                failed_urls.append(url)
                continue

            # 处理年龄限制弹窗
            try:
                continue_btn = page.locator("//button//span[text()='Continue']")
                if await continue_btn.is_visible(timeout=5000):
                    await continue_btn.click()
            except Exception:
                pass

            purchase_btn = self._purchase_button(page)
            with suppress(PlaywrightTimeoutError):
                await purchase_btn.wait_for(state="visible", timeout=5000)
            button_visible = await purchase_btn.is_visible()
            if button_visible:
                btn_text, container_text, disabled, aria_disabled = (
                    await self._log_purchase_button_context(page, purchase_btn, url)
                )
                product_text = f"{btn_text}\n{container_text}"
                button_disabled = disabled is not None or aria_disabled == "true"
            else:
                sidebar = page.locator(PRODUCT_SIDEBAR).first
                panel = sidebar if await sidebar.is_visible() else page.locator("body")
                product_text = await panel.inner_text(timeout=5000)
                button_disabled = False
                btn_text = ""

            # Epic can replace the purchase panel with a regional availability notice.
            reason = _unavailable_reason(product_text)
            if reason:
                logger.error(f"Game {reason} - title='{game_title}' url='{url}'")
                failed_urls.append(url)
                continue

            # Match whole visible labels so e.g. "Not owned" cannot confirm ownership.
            labels = (
                " ".join(line.upper().split()).rstrip(".") for line in product_text.splitlines()
            )
            if any(label in OWNERSHIP_LABELS for label in labels):
                logger.success(f"Game already in library - title='{game_title}' url='{url}'")
                continue

            if not button_visible or button_disabled:
                reason = "button_disabled" if button_disabled else "button_missing"
                logger.error(
                    f"Cannot confirm ownership ({reason}) - title='{game_title}' url='{url}'"
                )
                failed_urls.append(url)
                with suppress(PlaywrightError):
                    await self._capture_purchase_debug(page, reason, url)
                continue

            if "CART" in btn_text.upper():
                logger.debug(f"🛒 Logic: Add To Cart - {url=}")
                if not await self._click_purchase_button(page, purchase_btn, url):
                    failed_urls.append(url)
                    continue
                has_pending_cart_items = True
                continue

            logger.debug(f"⚡️ Logic: Aggressive Click (Text: {btn_text}) - {url=}")
            if await EpicGames._is_device_not_supported_visible(page):
                logger.warning(
                    f"Pre-click: device not supported modal detected, dismissing first. {url=}"
                )
                await EpicGames._handle_device_not_supported_modal(page, url, timeout_ms=5000)

            if not await self._click_purchase_button(page, purchase_btn, url):
                failed_urls.append(url)
                continue

            await self._handle_device_not_supported_modal(page, url)

            # 点击后，转入即时结账流程
            if await self._handle_instant_checkout(page, promotion):
                instant_claimed += 1
            else:
                failed_urls.append(url)
            # ------------------------------------------------------------

        return has_pending_cart_items, instant_claimed, failed_urls

    async def _empty_cart(self, page: Page, wait_rerender: int = 30) -> bool | None:
        has_paid_free = False
        try:
            cards = await page.query_selector_all("//div[@data-testid='offer-card-layout-wrapper']")
            for card in cards:
                is_free = await card.query_selector("//span[text()='Free']")
                if not is_free:
                    has_paid_free = True
                    wishlist_btn = await card.query_selector(
                        "//button//span[text()='Move to wishlist']"
                    )
                    await wishlist_btn.click()

            if has_paid_free and wait_rerender:
                wait_rerender -= 1
                await page.wait_for_timeout(2000)
                return await self._empty_cart(page, wait_rerender)
            return True
        except TimeoutError as err:
            logger.warning("Failed to empty shopping cart", err=err)
            return False

    async def _purchase_free_game(self):
        await self.page.goto(URL_CART, wait_until="domcontentloaded")
        logger.debug("Move ALL paid games from the shopping cart out")
        await self._empty_cart(self.page)

        agent = prepare_challenge_agent(AgentV(page=self.page, agent_config=settings))
        await self.page.click("//button//span[text()='Check Out']")
        await self._agree_license(self.page)

        try:
            logger.debug("Move to webPurchaseContainer iframe")
            wpc, payment_btn = await self._active_purchase_container(self.page)
            logger.debug("Click payment button")
            await self._uk_confirm_order(wpc)
            await agent.wait_for_challenge()
        except Exception as err:
            logger.warning(f"Failed to solve captcha - {err}")
            await self.page.reload()
            return await self._purchase_free_game()

    @retry(retry=retry_if_exception_type(TimeoutError), stop=stop_after_attempt(2), reraise=True)
    async def collect_weekly_games(self, promotions: List[PromotionGame]):
        has_cart_items, instant_claimed, failed_urls = await self.add_promotion_to_cart(
            self.page, promotions
        )
        cart_claimed = False

        if has_cart_items:
            await self._purchase_free_game()
            try:
                await self.page.wait_for_url(URL_CART_SUCCESS)
                logger.success("🎉 Successfully collected cart games")
                cart_claimed = True
            except TimeoutError:
                logger.warning("Failed to collect cart games")

        if failed_urls:
            raise RuntimeError(
                "Failed to confirm claim flow for promotions: " + ", ".join(failed_urls)
            )

        if has_cart_items and not cart_claimed:
            raise RuntimeError("Failed to confirm cart checkout success")

        if instant_claimed:
            logger.success(f"🎉 Confirmed {instant_claimed} instant claim(s)")
        elif not has_cart_items:
            logger.success("🎉 Process completed (No cart items pending)")
