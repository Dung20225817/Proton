from __future__ import annotations

import json
import re
import time
import unicodedata
from urllib.parse import urlparse
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Dict, List, Optional

import pandas as pd
from playwright.sync_api import (
    Browser,
    Error as PlaywrightError,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)


# =========================
# CONFIG - TUNE HERE
# =========================
DEFAULT_ACCESS_URL = "http://192.168.1.7/javis/admin"

USERNAME = "admin"
PASSWORD = "admin123"
TARGET_AGENT = "qwen35"

QUESTIONS = [
    "Xin chao, hay gioi thieu ngan gon ve ban.",
    "Hay tom tat ve vai tro cua automation test trong du an SPA.",
    "Cho 3 best practices khi viet test voi Playwright.",
]

OUTPUT_XLSX = "ket_qua_chat.xlsx"
HEADLESS = False
DEFAULT_TIMEOUT_MS = 30000
ANSWER_TIMEOUT_MS = 60000
EARLY_NO_ANSWER_RESET_MS = 10000
MAX_RETRY_PER_QUESTION = 2
MAX_CONSECUTIVE_NO_ANSWER_FAILURES = 3

# Context extraction mode
# True: use offset slice only, fallback to short snippet when offset is unavailable/invalid.
# False: allow long heuristic fallback based on snippet matching in markdown.
STRICT_OFFSET_ONLY = True
FALLBACK_SNIPPET_MAX_CHARS = 600
DEBUG_CONTEXT_STATS = True
REQUIRE_OFFSETS_FOR_CONTEXT = True

# Auto-reset conversation when token/context usage is too high
CONTEXT_RELOAD_PERCENT_THRESHOLD = 100
CONTEXT_RELOAD_RATIO_THRESHOLD = 0.98

# === IMPORTANT SELECTOR AREA (inspect with F12 and customize for your app) ===
# Login selectors (ordered by priority)
# Adjust these lists by inspecting real DOM with F12.
USERNAME_SELECTOR_CANDIDATES = [
    "input[name='username']",
    "input[type='text']",
    "input[placeholder='admin']",
    "input[id*='user' i]",
    "input[placeholder*='user' i]",
    "form input[type='text']",
]
PASSWORD_SELECTOR_CANDIDATES = [
    "input[name='password']",
    "input[type='password']",
    "input[placeholder*='password' i]",
]
LOGIN_BUTTON_SELECTOR_CANDIDATES = [
    "button:has-text('SIGN IN')",
    "button:has-text('Sign In')",
    "button:has-text('LOGIN')",
    "button:has-text('Login')",
    "button[type='submit']",
    "input[type='submit']",
]

# Agent item candidates. {agent_id} will be replaced at runtime.
# Keep several patterns so script can adapt to id/data-id layout differences.
AGENT_SELECTOR_CANDIDATES = [
    "[id='{agent_id}']",
    "[data-id='{agent_id}']",
    "[data-assistant-id='{agent_id}']",
]

# Start conversation button
SELECTOR_START_CONVERSATION_BUTTON = "button:has-text('START CONVERSATION')"

# Chat input and send behavior
CHAT_INPUT_SELECTOR_CANDIDATES = [
    "textarea",
    "div.tiptap-chat-input[contenteditable='true']",
    ".ProseMirror[contenteditable='true']",
    "[role='textbox'][contenteditable='true']",
]
SEND_WITH_ENTER = True
SELECTOR_SEND_BUTTON = "button[type='submit']"
SELECTOR_STARTING_CONVERSATION_TEXT = "text=Starting conversation..."

# Waiting strategy selectors (optional/fallback)
SELECTOR_LOADING_INDICATOR = "[data-testid='loading'], .loading, .spinner"
SELECTOR_STOP_GENERATING_BUTTON = "button:has-text('Stop generating'), button:has-text('Stop')"
SELECTOR_ASSISTANT_MESSAGES = (
    "[data-role='assistant-message'], "
    ".assistant-message, "
    ".message.assistant, "
    "[class*='_content_'], "
    "[class*='chat-content']"
)
SELECTOR_CONTEXT_USAGE_HINT = "text=/\\d+(?:[.,]\\d+)?[KMBkmb]?\\s*/\\s*\\d+(?:[.,]\\d+)?[KMBkmb]?\\s*\\(\\d+%\\)/"

# API endpoint hint for assistants list interception
ASSISTANTS_API_KEYWORD = "/api/assistants"


@dataclass
class ChatResult:
    question: str
    answer: str
    status: str
    contexts: List[str]


class SPAAgentChatTool:
    def __init__(self, page: Page, access_url: str = DEFAULT_ACCESS_URL) -> None:
        self.page = page
        self._latest_stream_citations: List[dict] = []
        self._document_markdown_cache: Dict[str, str] = {}
        self.access_url, self.login_url, self.assistants_url, self.playground_url = self._build_urls(access_url)
        self._new_port_mode = self._is_new_port_mode(self.access_url)

    def _build_urls(self, access_url: str) -> tuple[str, str, str, str]:
        raw = (access_url or "").strip()
        if not raw:
            raise RuntimeError("access_url is empty")

        if not re.match(r"^https?://", raw, flags=re.IGNORECASE):
            raw = "http://" + raw

        raw = raw.rstrip("/")
        lowered = raw.lower()

        if "/javis/admin" in lowered:
            idx = lowered.index("/javis/admin")
            admin_root = raw[:idx] + "/javis/admin"
        elif "/javis" in lowered:
            idx = lowered.index("/javis")
            admin_root = raw[:idx] + "/javis/admin"
        else:
            admin_root = raw

        origin = admin_root
        if "/javis/admin" in admin_root.lower():
            origin = admin_root[: admin_root.lower().index("/javis/admin")]

        login_url = f"{origin}/javis/login"
        assistants_url = f"{admin_root}/assistants"
        playground_url = f"{admin_root}/playground"
        return admin_root, login_url, assistants_url, playground_url

    def _is_new_port_mode(self, access_url: str) -> bool:
        """Tách 2 luồng: cổng cũ giữ nguyên, cổng mới dùng flow phù hợp hơn."""
        parsed = urlparse(access_url)
        netloc = (parsed.netloc or "").lower()
        path = (parsed.path or "").lower()

        # Cổng mới hiện tại: 192.168.3.7:6801/javis/admin
        return ":6801" in netloc or "192.168.3.7" in netloc or ("/javis/admin" in path and ":6801" in access_url)

    def _extract_agent_mapping_from_dom(self) -> Dict[str, str]:
        """Fallback cho cổng mới: lấy danh sách agent trực tiếp từ DOM assistants page."""
        selectors = [
            "[class*='assistantCard']",
            "[class*='assistant-card']",
            "[role='option']",
            "[data-testid*='assistant']",
        ]

        mapping: Dict[str, str] = {}
        for selector in selectors:
            try:
                locator = self.page.locator(selector)
                count = locator.count()
                if count == 0:
                    continue

                for i in range(count):
                    item = locator.nth(i)
                    raw_text = (item.inner_text() or "").strip()
                    if not raw_text:
                        continue

                    # Lấy dòng đầu làm tên agent hiển thị.
                    agent_name = raw_text.splitlines()[0].strip()
                    if not agent_name:
                        continue

                    # Nếu không có id thì vẫn lưu tên làm key để flow chọn theo tên hoạt động.
                    agent_id = (
                        (item.get_attribute("data-id") or "").strip()
                        or (item.get_attribute("data-assistant-id") or "").strip()
                        or (item.get_attribute("id") or "").strip()
                        or agent_name
                    )
                    mapping[agent_name] = agent_id

                if mapping:
                    return mapping
            except PlaywrightError:
                continue

        return mapping

    def _looks_like_chat_stream_response(self, response) -> bool:
        url = response.url.lower()
        return response.status == 200 and "/chat/stream" in url

    def _extract_citations_from_stream_text(self, stream_text: str) -> List[dict]:
        """
        Parse citation arrays from SSE text where each citation item may contain:
        index, chunkId, documentName, content, startOffset, endOffset.
        """
        if not stream_text:
            return []

        candidates: List[list] = []

        # Parse JSON arrays from `data:` lines.
        for line in stream_text.splitlines():
            s = line.strip()
            if not s.startswith("data:"):
                continue
            payload = s[len("data:") :].strip()
            if not payload or "startOffset" not in payload:
                continue
            if not payload.startswith("["):
                continue
            try:
                parsed = json.loads(payload)
                if isinstance(parsed, list):
                    candidates.append(parsed)
            except Exception:
                continue

        # Fallback: parse raw array blocks in stream body.
        if not candidates:
            array_pattern = re.compile(r"\[(?:.|\n)*?\]", re.DOTALL)
            for m in array_pattern.finditer(stream_text):
                block = m.group(0)
                if "startOffset" not in block:
                    continue
                try:
                    parsed = json.loads(block)
                    if isinstance(parsed, list):
                        candidates.append(parsed)
                except Exception:
                    continue

        best: List[dict] = []
        for arr in candidates:
            rows: List[dict] = []
            for item in arr:
                if not isinstance(item, dict):
                    continue
                s = self._to_int_or_none(item.get("startOffset", item.get("start_offset")))
                e = self._to_int_or_none(item.get("endOffset", item.get("end_offset")))
                if s is None or e is None or e <= s:
                    continue
                rows.append(
                    {
                        "index": self._to_int_or_none(item.get("index")),
                        "chunkId": str(item.get("chunkId") or "").strip(),
                        "documentId": str(item.get("documentId") or "").strip(),
                        "documentName": str(item.get("documentName") or "").strip(),
                        "content": str(item.get("content") or "").strip(),
                        "startOffset": s,
                        "endOffset": e,
                    }
                )

            if len(rows) > len(best):
                best = rows

        best.sort(key=lambda x: (x.get("index") or 9999))
        return best

    def _fill_with_fallback_selectors(self, selectors: List[str], value: str, field_name: str) -> str:
        for selector in selectors:
            locator = self.page.locator(selector)
            try:
                if locator.count() > 0:
                    locator.first.fill(value)
                    return selector
            except PlaywrightError:
                continue
        raise RuntimeError(
            f"Khong tim thay input cho '{field_name}'. Hay sua selector candidates theo DOM that."
        )

    def _click_with_fallback_selectors(self, selectors: List[str], element_name: str) -> str:
        for selector in selectors:
            locator = self.page.locator(selector)
            try:
                if locator.count() > 0:
                    locator.first.click(timeout=DEFAULT_TIMEOUT_MS)
                    return selector
            except PlaywrightError:
                continue
        raise RuntimeError(
            f"Khong tim thay nut '{element_name}'. Hay sua selector candidates theo DOM that."
        )

    def _extract_agent_mapping_from_payload(self, payload: object) -> Dict[str, str]:
        """Extract name->id from different JSON shapes and reject unrelated JSON."""
        records: List[object] = []

        if isinstance(payload, dict):
            if isinstance(payload.get("content"), list):
                records = payload["content"]
            elif isinstance(payload.get("data"), list):
                records = payload["data"]
            elif isinstance(payload.get("result"), list):
                records = payload["result"]
        elif isinstance(payload, list):
            records = payload

        mapping: Dict[str, str] = {}
        for item in records:
            if not isinstance(item, dict):
                continue
            agent_name = str(item.get("name", "")).strip()
            agent_id = str(item.get("id", "")).strip()
            if agent_name and agent_id:
                mapping[agent_name] = agent_id

        return mapping

    def _response_looks_like_assistants_api(self, response) -> bool:
        url = response.url.lower()
        return (
            response.status == 200
            and "/api/" in url
            and ("assistant" in url or ASSISTANTS_API_KEYWORD in url)
        )

    def login(self, username: str, password: str) -> None:
        """Open login page, submit credentials, and wait for SPA to settle."""
        try:
            self.page.goto(self.login_url, wait_until="domcontentloaded")
            used_user_selector = self._fill_with_fallback_selectors(
                USERNAME_SELECTOR_CANDIDATES, username, "username"
            )
            used_pass_selector = self._fill_with_fallback_selectors(
                PASSWORD_SELECTOR_CANDIDATES, password, "password"
            )
            used_login_selector = self._click_with_fallback_selectors(
                LOGIN_BUTTON_SELECTOR_CANDIDATES, "login"
            )
            self.page.wait_for_load_state("networkidle")
            print(
                f"[DEBUG] Login selectors: user='{used_user_selector}', "
                f"pass='{used_pass_selector}', btn='{used_login_selector}'"
            )

            # Optional post-login sanity check (adjust if app routes differently)
            if "/login" in self.page.url:
                raise RuntimeError("Dang nhap that bai: van dang o trang /login")
        except PlaywrightTimeoutError as exc:
            raise RuntimeError(f"Timeout khi dang nhap: {exc}") from exc
        except PlaywrightError as exc:
            raise RuntimeError(f"Loi Playwright khi dang nhap: {exc}") from exc

    def fetch_agent_mapping(self) -> Dict[str, str]:
        """Intercept assistants API response and build name->id mapping."""
        if self._new_port_mode:
            try:
                self.page.goto(self.assistants_url, wait_until="domcontentloaded")
                self.page.wait_for_load_state("networkidle")

                # Cổng mới ưu tiên đọc trực tiếp từ DOM để tránh phụ thuộc endpoint API.
                mapping = self._extract_agent_mapping_from_dom()
                if mapping:
                    return mapping

                print("[DEBUG] Khong lay duoc mapping tu DOM assistants (new-port mode), se tiep tuc fallback API capture.")
            except Exception as exc:
                print(f"[DEBUG] Loi khi doc assistants DOM (new-port mode): {exc}")

        try:
            # First attempt: strict interception around navigation.
            with self.page.expect_response(
                lambda r: self._response_looks_like_assistants_api(r),
                timeout=DEFAULT_TIMEOUT_MS,
            ) as response_info:
                self.page.goto(self.assistants_url, wait_until="domcontentloaded")

            response = response_info.value
            payload = response.json()
            mapping = self._extract_agent_mapping_from_payload(payload)
            if mapping:
                return mapping

            print(
                "[DEBUG] Bat duoc API nhung payload khong dung schema Agent. "
                "Thu fallback capture them responses..."
            )

            # Fallback: reload and keep waiting for next matching API responses.
            self.page.reload(wait_until="domcontentloaded")
            deadline = time.monotonic() + (DEFAULT_TIMEOUT_MS / 1000.0)
            while time.monotonic() < deadline:
                remaining_ms = int(max((deadline - time.monotonic()) * 1000, 1))
                resp = self.page.wait_for_event(
                    "response",
                    predicate=lambda r: self._response_looks_like_assistants_api(r),
                    timeout=remaining_ms,
                )
                try:
                    mapping = self._extract_agent_mapping_from_payload(resp.json())
                except Exception:
                    mapping = {}
                if mapping:
                    return mapping

            raise RuntimeError(
                "Da bat duoc response lien quan assistants nhung khong thay schema id/name. "
                "Hay mo rong predicate hoac in debug URL de xac dinh endpoint dung."
            )
        except PlaywrightTimeoutError as exc:
            if self._new_port_mode:
                # Cổng mới có thể không expose assistants API; để flow chọn theo tên xử lý tiếp.
                print("[DEBUG] New-port mode: khong bat duoc /api/assistants, fallback chon agent theo ten tren playground.")
                return {}
            raise RuntimeError(
                "Khong bat duoc response /api/assistants. Kiem tra endpoint hoac login session."
            ) from exc
        except Exception as exc:
            if self._new_port_mode:
                print(f"[DEBUG] New-port mode fallback khi lay mapping that bai: {exc}")
                return {}
            raise RuntimeError(f"Loi khi lay mapping Agent-ID: {exc}") from exc

    def _find_agent_locator_by_id(self, agent_id: str):
        """Try multiple selector templates to locate an agent item by id."""
        for template in AGENT_SELECTOR_CANDIDATES:
            selector = template.format(agent_id=agent_id)
            try:
                locator = self.page.locator(selector)
                if locator.count() > 0:
                    return locator.first
            except PlaywrightError:
                continue
        return None

    def _find_agent_locator_by_name(self, agent_name: str):
        """Fallback: find assistant card by visible text when id is not rendered in DOM."""
        name_based_candidates = [
            f"[class*='assistantCard']:has-text('{agent_name}')",
            f"[class*='assistant-card']:has-text('{agent_name}')",
            f"[role='option']:has-text('{agent_name}')",
            f"[data-testid*='assistant']:has-text('{agent_name}')",
        ]

        for selector in name_based_candidates:
            try:
                locator = self.page.locator(selector)
                if locator.count() > 0:
                    return locator.first
            except PlaywrightError:
                continue

        try:
            text_locator = self.page.get_by_text(agent_name, exact=True)
            if text_locator.count() > 0:
                return text_locator.first
        except PlaywrightError:
            pass

        return None

    def _find_chat_input_locator(self):
        """Locate chat input that can be either textarea or contenteditable div."""
        for selector in CHAT_INPUT_SELECTOR_CANDIDATES:
            try:
                locator = self.page.locator(selector)
                if locator.count() > 0:
                    return locator.first, selector
            except PlaywrightError:
                continue
        return None, None

    def _wait_for_chat_input(self, timeout_ms: int = DEFAULT_TIMEOUT_MS):
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            input_locator, input_selector = self._find_chat_input_locator()
            if input_locator is not None:
                return input_locator, input_selector
            remaining_ms = int(max((deadline - time.monotonic()) * 1000, 1))
            self.page.wait_for_timeout(min(remaining_ms, 300))
        return None, None

    def _wait_until_chat_ready(self) -> None:
        """Wait until conversation bootstrap completes and input is available."""
        starting = self.page.locator(SELECTOR_STARTING_CONVERSATION_TEXT)
        try:
            if starting.count() > 0 and starting.first.is_visible():
                starting.first.wait_for(state="hidden", timeout=DEFAULT_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            pass

        input_locator, input_selector = self._wait_for_chat_input()
        if input_locator is None:
            raise RuntimeError(
                "Khong tim thay o nhap chat (textarea/contenteditable). "
                "Hay cap nhat CHAT_INPUT_SELECTOR_CANDIDATES theo F12."
            )
        print(f"[DEBUG] Chat input selector: {input_selector}")

    def _send_question(self, question: str) -> None:
        input_locator, input_selector = self._wait_for_chat_input(timeout_ms=120000)
        if input_locator is None:
            raise RuntimeError(
                "Khong tim thay o nhap chat de gui cau hoi."
            )

        if "textarea" in input_selector:
            input_locator.fill(question)
            if SEND_WITH_ENTER:
                input_locator.press("Enter")
            else:
                self.page.click(SELECTOR_SEND_BUTTON)
            return

        # Contenteditable flow (Tiptap/ProseMirror)
        try:
            input_locator.click(timeout=5000)
        except PlaywrightError:
            # New-port UI can keep document overlay focused; try dismissing and refocus once.
            self.page.keyboard.press("Escape")
            self.page.wait_for_timeout(200)
            input_locator, input_selector = self._wait_for_chat_input(timeout_ms=5000)
            if input_locator is None:
                raise RuntimeError("Khong the focus o nhap chat de gui cau hoi.")
            input_locator.click(timeout=5000)

        self.page.keyboard.press("Control+A")
        self.page.keyboard.press("Backspace")
        self.page.keyboard.type(question)
        if SEND_WITH_ENTER:
            self.page.keyboard.press("Enter")
        else:
            try:
                self.page.click(SELECTOR_SEND_BUTTON, timeout=5000)
            except PlaywrightError:
                # Fallback: dispatch Enter directly on contenteditable input.
                sent = self.page.evaluate(
                    """
                    () => {
                        const selectors = [
                            "div.tiptap-chat-input[contenteditable='true']",
                            "[contenteditable='true']",
                        ];
                        for (const sel of selectors) {
                            const el = document.querySelector(sel);
                            if (!el) continue;
                            el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
                            el.dispatchEvent(new KeyboardEvent('keyup', { key: 'Enter', bubbles: true }));
                            return true;
                        }
                        return false;
                    }
                    """
                )
                if not sent:
                    raise RuntimeError("Khong the gui cau hoi: khong click duoc nut Send.")

    def open_playground_and_select_agent(self, agent_mapping: Dict[str, str], target_agent: str) -> str:
        """Navigate to playground, select target agent by id-based selectors, then start conversation."""
        if not self._new_port_mode and target_agent not in agent_mapping:
            known = ", ".join(agent_mapping.keys())
            raise RuntimeError(
                f"Khong tim thay TARGET_AGENT='{target_agent}'. Agents hien co: {known}"
            )

        agent_id = agent_mapping.get(target_agent, "")

        try:
            self.page.goto(self.playground_url, wait_until="domcontentloaded")
            self.page.wait_for_load_state("networkidle")

            agent_locator = self._find_agent_locator_by_id(agent_id) if agent_id else None
            if agent_locator is None:
                print(
                    "[DEBUG] Khong thay agent theo ID tren DOM, "
                    "thu fallback chon theo ten hien thi..."
                )
                agent_locator = self._find_agent_locator_by_name(target_agent)

            if agent_locator is None:
                raise RuntimeError(
                    "Khong tim thay phan tu Agent theo ID/ten tren UI. "
                    "Hay sua AGENT_SELECTOR_CANDIDATES hoac selector fallback theo ten tu F12."
                )

            agent_locator.scroll_into_view_if_needed()
            agent_locator.click(timeout=DEFAULT_TIMEOUT_MS)

            self.page.locator(SELECTOR_START_CONVERSATION_BUTTON).click(timeout=DEFAULT_TIMEOUT_MS)
            self._wait_until_chat_ready()
            return agent_id
        except PlaywrightTimeoutError as exc:
            raise RuntimeError(f"Timeout khi chon agent/start conversation: {exc}") from exc
        except PlaywrightError as exc:
            raise RuntimeError(f"Loi Playwright khi chon agent: {exc}") from exc

    def _wait_for_answer_done(self, timeout_ms: int = 120000) -> None:
        """
        Smart wait strategy without hard sleep:
        1) If loading indicator exists, wait until hidden.
        2) If stop-generating exists, wait until hidden.
        3) Wait until latest assistant message text is stable for 1.2s.
        """
        end_time = time.monotonic() + (timeout_ms / 1000.0)

        # Wait loading indicator hidden if exists.
        loading = self.page.locator(SELECTOR_LOADING_INDICATOR)
        try:
            if loading.count() > 0:
                loading.first.wait_for(state="hidden", timeout=min(timeout_ms, 30000))
        except PlaywrightTimeoutError:
            pass

        # Wait stop button hidden if exists.
        stop_button = self.page.locator(SELECTOR_STOP_GENERATING_BUTTON)
        try:
            if stop_button.count() > 0:
                stop_button.first.wait_for(state="hidden", timeout=min(timeout_ms, 60000))
        except PlaywrightTimeoutError:
            pass

        remaining_ms = int(max((end_time - time.monotonic()) * 1000, 1))
        # Wait for text stability on latest assistant message.
        try:
            self.page.wait_for_function(
                """
                ([selector, stableMs]) => {
                    const nodes = document.querySelectorAll(selector);
                    if (!nodes.length) return false;

                    const latest = nodes[nodes.length - 1];
                    const text = (latest.innerText || latest.textContent || '').trim();
                    if (!text) return false;

                    window.__assistantStableState = window.__assistantStableState || {
                        previousText: '',
                        stableSince: Date.now(),
                    };

                    const state = window.__assistantStableState;
                    if (state.previousText !== text) {
                        state.previousText = text;
                        state.stableSince = Date.now();
                        return false;
                    }

                    return Date.now() - state.stableSince >= stableMs;
                }
                """,
                arg=[SELECTOR_ASSISTANT_MESSAGES, 1200],
                timeout=remaining_ms,
            )
        except PlaywrightTimeoutError:
            print("[DEBUG] Wait answer stable timeout, thu doc ket qua hien tai tren UI...")

    def _parse_compact_number(self, value: str) -> float:
        cleaned = value.strip().replace(",", "")
        match = re.fullmatch(r"(\d+(?:\.\d+)?)([KMBkmb]?)", cleaned)
        if not match:
            raise ValueError(f"Khong parse duoc so token: {value}")

        base = float(match.group(1))
        suffix = match.group(2).upper()
        multiplier = {"": 1.0, "K": 1_000.0, "M": 1_000_000.0, "B": 1_000_000_000.0}[suffix]
        return base * multiplier

    def _read_context_usage(self):
        """
        Parse token usage text pattern like: '2.1K / 256 (100%)'.
        Returns tuple (used_tokens, max_tokens, percent) or None when not found.
        """
        try:
            # The pattern can appear anywhere in layout, so read visible text of body.
            body_text = self.page.inner_text("body")
        except PlaywrightError:
            return None

        match = re.search(
            r"(\d+(?:[.,]\d+)?[KMBkmb]?)\s*/\s*(\d+(?:[.,]\d+)?[KMBkmb]?)\s*\((\d+)%\)",
            body_text,
        )
        if not match:
            return None

        try:
            used = self._parse_compact_number(match.group(1).replace(",", ""))
            max_tokens = self._parse_compact_number(match.group(2).replace(",", ""))
            percent = int(match.group(3))
            return used, max_tokens, percent
        except Exception:
            return None

    def _ensure_context_available(self, agent_mapping: Dict[str, str], target_agent: str) -> bool:
        """
        Check context/token usage before sending a question.
        If usage is too high, reload playground and start a fresh conversation.
        Returns True if a reset occurred.
        """
        usage = self._read_context_usage()
        if usage is None:
            print("[DEBUG] Khong doc duoc token usage tren UI, tiep tuc test binh thuong.")
            return False

        used, max_tokens, percent = usage
        ratio = used / max_tokens if max_tokens > 0 else 0.0
        print(f"[DEBUG] Context usage: {used:.0f} / {max_tokens:.0f} ({percent}%)")

        should_reset = (
            percent >= CONTEXT_RELOAD_PERCENT_THRESHOLD
            or ratio >= CONTEXT_RELOAD_RATIO_THRESHOLD
        )
        if not should_reset:
            return False

        print("[DEBUG] Context da full/gioi han, reload trang va tao conversation moi...")
        self.open_playground_and_select_agent(agent_mapping, target_agent)
        return True

    def _is_context_exhausted(self) -> bool:
        usage = self._read_context_usage()
        if usage is None:
            return False

        used, max_tokens, percent = usage
        ratio = used / max_tokens if max_tokens > 0 else 0.0
        return (
            percent >= CONTEXT_RELOAD_PERCENT_THRESHOLD
            or ratio >= CONTEXT_RELOAD_RATIO_THRESHOLD
        )

    def _is_meta_thinking_line(self, line: str) -> bool:
        """Detect model-side thinking scaffolding lines that should not appear in final answers."""
        cleaned = re.sub(r"\s+", " ", line.strip()).strip(" \t\r\n.,:;!?-_")
        if not cleaned:
            return True

        lowered = cleaned.lower()
        if re.fullmatch(r"[a-z]\d+", lowered):
            return True
        if re.fullmatch(r"thinking(?:\.{0,3})?", lowered):
            return True
        if re.fullmatch(r"reasoning(?:\.{0,3})?", lowered):
            return True
        if re.fullmatch(r"thought\s+for\s+\d+s", lowered):
            return True
        return False

    def _is_noise_line(self, line: str, target_agent: str, question: str) -> bool:
        stripped = line.strip()
        lowered = stripped.lower()
        uppered = stripped.upper()

        if not lowered:
            return True
        if self._is_meta_thinking_line(stripped):
            return True
        if lowered in {"you", target_agent.lower()}:
            return True
        if stripped == question:
            return True
        if uppered in {"Q", "TL", "AP", "XL", "DRAFT"}:
            return True
        if re.fullmatch(r"\d+(?:[.,]\d+)?[KMBkmb]?\s*/\s*\d+(?:[.,]\d+)?[KMBkmb]?\s*\(\d+%\)", stripped):
            return True
        if re.fullmatch(r"\(\d+\s+results?\)", lowered):
            return True
        if re.fullmatch(r"[A-Z]{1,3}", stripped):
            return True
        if re.fullmatch(r"[a-z_]{3,}", lowered):
            return True
        if re.fullmatch(r'".*"', stripped):
            return True
        if lowered in {
            "an error occurred.",
            "an error occurred",
            "error",
        }:
            return True
        if lowered in {
            "conversations",
            "knowledge base",
            "config",
            "libraries",
            "dashboard",
            "users",
            "models",
            "assistants",
            "api keys",
            "playground",
            "logs",
            "temp",
            "top p",
            "rag k",
            "threshold",
        }:
            return True
        return False

    def _is_placeholder_answer(self, answer: str) -> bool:
        text = answer.strip()
        if not text:
            return True

        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if lines:
            meta_only = True
            for ln in lines:
                if self._is_meta_thinking_line(ln):
                    continue
                meta_only = False
                break
            if meta_only:
                return True

        lowered = text.lower()
        if lowered in {
            "an error occurred.",
            "an error occurred",
            "error",
        }:
            return True
        if re.fullmatch(r"\(\d+\s+results?\)", lowered):
            return True
        if len(text) < 12:
            return True
        return False

    def _extract_contexts_from_tail_text(self, tail_text: str, question: str) -> List[str]:
        signal_text = tail_text.lower()
        has_signal = (
            "search_knowledge" in signal_text
            or re.search(r"\(\d+\s+results?\)", signal_text) is not None
            or ".pdf" in signal_text
            or re.search(r"\[\d+\]", tail_text) is not None
        )
        if not has_signal:
            return []

        lines = [line.strip() for line in tail_text.splitlines() if line.strip()]
        contexts: List[str] = []
        for line in lines:
            if line == question or self._is_noise_line(line, "", question):
                continue
            if re.fullmatch(r"\(\d+\s+results?\)", line.lower()):
                continue
            if line.lower() == "search_knowledge":
                continue
            if re.fullmatch(r'".+"', line):
                cleaned = line.strip().strip('"').strip()
                if cleaned and cleaned not in contexts:
                    contexts.append(cleaned)
                continue
            lowered = line.lower()
            if ".pdf" in lowered or re.match(r"^\[\d+\]", line):
                if line not in contexts:
                    contexts.append(line)
            if len(contexts) >= 10:
                break
        return contexts

    def _extract_contexts_from_ranked_text(self, tail_text: str) -> List[str]:
        """
        Parse contexts from ranked text blocks rendered as:
        [1]file.pdf54%snippet...
        [2]another.pdf53%...
        """
        try:
            pattern = re.compile(
                r"\[(\d+)\]\s*(.+?\.pdf)\s*(\d+%)?\s*(.*?)"
                r"(?=(?:\n\s*\[\d+\])|$)",
                flags=re.IGNORECASE | re.DOTALL,
            )
            matches = pattern.findall(tail_text)
            if not matches:
                return []

            parsed: List[tuple[int, str]] = []
            for rank_s, filename, score, snippet in matches:
                rank = int(rank_s)
                fname = filename.strip()
                snip = re.sub(r"\s+", " ", snippet).strip()
                if not snip:
                    snip = "(no snippet)"
                ctx = f"[{rank}] {fname}" + (f" ({score})" if score else "") + f" - {snip}"
                parsed.append((rank, ctx))

            parsed.sort(key=lambda x: x[0])
            ordered: List[str] = []
            for _, ctx in parsed:
                if ctx not in ordered:
                    ordered.append(ctx)
            return ordered
        except Exception:
            return []

    def _extract_highlighted_contexts_via_click(self) -> List[str]:
        """
        Try to click each search result context and collect highlighted text in PDF/content panel.
        If UI selectors are not available, return empty and caller will fallback.
        """
        try:
            search_nodes = self.page.locator("button:has-text('search_knowledge')")
            if search_nodes.count() > 0:
                search_nodes.last.click(timeout=3000)
                self.page.wait_for_timeout(500)
        except PlaywrightError:
            pass

        contexts: List[str] = []
        item_selectors = [
            "[role='listitem'] button",
            "[class*='result'] button",
            "[class*='context'] button",
            "[class*='result-item']",
            "[class*='context-item']",
        ]

        clicked_any = False
        for selector in item_selectors:
            try:
                items = self.page.locator(selector)
                count = min(items.count(), 10)
                if count == 0:
                    continue

                for idx in range(count):
                    item = items.nth(idx)
                    text = item.inner_text().strip()
                    if not text:
                        continue
                    # Ignore container labels/tool names.
                    low = text.lower()
                    if low in {"search_knowledge"} or re.fullmatch(r"\(\d+\s+results?\)", low):
                        continue

                    try:
                        item.click(timeout=2000)
                        clicked_any = True
                        self.page.wait_for_timeout(450)
                    except PlaywrightError:
                        continue

                    # Try to read highlighted text after clicking context entry.
                    highlights = self.page.evaluate(
                        """
                        () => {
                            const out = [];
                            const nodes = document.querySelectorAll(
                                'mark, .highlight, [class*=highlight], [data-highlight], .textLayer span[style*="background-color"]'
                            );
                            for (const n of nodes) {
                                const t = (n.innerText || n.textContent || '').trim();
                                if (!t) continue;
                                out.push(t);
                                if (out.length >= 6) break;
                            }
                            return out;
                        }
                        """
                    )
                    if isinstance(highlights, list):
                        merged = " | ".join([str(x).strip() for x in highlights if str(x).strip()])
                        candidate = merged if merged else text
                    else:
                        candidate = text

                    if candidate and candidate not in contexts:
                        contexts.append(candidate)
                if contexts:
                    break
            except PlaywrightError:
                continue

        if clicked_any:
            return contexts
        return []

    def _to_int_or_none(self, value: object) -> Optional[int]:
        if value is None:
            return None
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        text = str(value).strip()
        if not text:
            return None
        if re.fullmatch(r"-?\d+", text):
            try:
                return int(text)
            except Exception:
                return None
        return None

    def _extract_text_by_offsets(self, markdown: str, start_offset: Optional[int], end_offset: Optional[int]) -> str:
        if not markdown:
            return ""
        if start_offset is None or end_offset is None:
            return ""
        if start_offset < 0 or end_offset <= start_offset:
            return ""

        md_len = len(markdown)
        start = min(start_offset, md_len)
        end = min(end_offset, md_len)
        if end <= start:
            return ""

        sliced = markdown[start:end].strip()
        if not sliced:
            return ""
        return re.sub(r"\s+", " ", sliced).strip()

    def _shorten_text(self, text: str, max_chars: int = FALLBACK_SNIPPET_MAX_CHARS) -> str:
        normalized = re.sub(r"\s+", " ", str(text or "")).strip()
        if len(normalized) <= max_chars:
            return normalized

        shortened = normalized[:max_chars].rsplit(" ", 1)[0].strip()
        if not shortened:
            shortened = normalized[:max_chars].strip()
        return f"{shortened} ..."

    def _count_words(self, text: str) -> int:
        return len(re.findall(r"\w+", text, flags=re.UNICODE))

    def _resolve_offsets_from_payload(
        self,
        payload: dict,
        snippet: str,
        chunk_id: str,
        current_start: Optional[int],
        current_end: Optional[int],
    ) -> tuple[Optional[int], Optional[int]]:
        if current_start is not None and current_end is not None and current_end > current_start:
            return current_start, current_end

        candidate_lists: List[list] = []
        for key in ("chunks", "contentChunks", "contexts", "items", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                candidate_lists.append(value)

        snippet_tokens = {t for t in re.findall(r"\w+", snippet.lower()) if len(t) >= 4}
        best_score = -1
        best_pair: tuple[Optional[int], Optional[int]] = (None, None)

        for items in candidate_lists:
            for item in items:
                if not isinstance(item, dict):
                    continue

                s = self._to_int_or_none(item.get("startOffset", item.get("start_offset")))
                e = self._to_int_or_none(item.get("endOffset", item.get("end_offset")))
                if s is None or e is None or e <= s:
                    continue

                score = 0
                item_chunk_id = str(item.get("chunkId") or item.get("id") or "").strip()
                if chunk_id and item_chunk_id and item_chunk_id == chunk_id:
                    score += 4

                content = str(item.get("content") or "")
                if content and snippet_tokens:
                    content_tokens = {t for t in re.findall(r"\w+", content.lower()) if len(t) >= 4}
                    score += len(snippet_tokens.intersection(content_tokens))

                if score > best_score:
                    best_score = score
                    best_pair = (s, e)

        return best_pair

    def _extract_contexts_from_citation_items(self) -> List[str]:
        """
        Extract ordered contexts from search_knowledge citation list, e.g. buttons like:
        [1]file.pdf54%snippet...
        """
        try:
            data = self.page.evaluate(
                """
                () => {
                    const items = Array.from(document.querySelectorAll('button.citation-item'));
                    if (!items.length) return [];

                    return items.map((btn, index) => ({
                        index,
                        text: (btn.innerText || '').trim(),
                        chunkId: btn.getAttribute('data-chunk-id') || btn.dataset?.chunkId || '',
                        documentId: btn.getAttribute('data-document-id') || btn.dataset?.documentId || '',
                        startOffset: btn.getAttribute('data-start-offset') || btn.dataset?.startOffset || '',
                        endOffset: btn.getAttribute('data-end-offset') || btn.dataset?.endOffset || '',
                    })).filter(x => x.text);
                }
                """
            )

            if not isinstance(data, list):
                data = []

            # Merge with citations parsed from event-stream (source of truth for offsets).
            stream_rows = self._latest_stream_citations if isinstance(self._latest_stream_citations, list) else []
            stream_by_chunk = {
                str(row.get("chunkId") or "").strip(): row
                for row in stream_rows
                if isinstance(row, dict) and str(row.get("chunkId") or "").strip()
            }
            stream_by_index = {
                int(row.get("index")): row
                for row in stream_rows
                if isinstance(row, dict) and self._to_int_or_none(row.get("index")) is not None
            }

            if not data and not stream_rows:
                return []

            parsed_items: List[dict] = []
            source_rows = data[:10] if data else stream_rows[:10]
            for row in source_rows:
                if not isinstance(row, dict):
                    continue
                idx = int(row.get("index", 0))
                text = str(row.get("text", "")).strip()
                chunk_id_raw = str(row.get("chunkId") or "").strip()
                stream_row = None
                if chunk_id_raw and chunk_id_raw in stream_by_chunk:
                    stream_row = stream_by_chunk[chunk_id_raw]
                elif (idx + 1) in stream_by_index:
                    stream_row = stream_by_index[idx + 1]

                if not text and stream_row:
                    text = str(stream_row.get("content") or "").strip()
                if not text:
                    continue

                rank_match = re.search(r"\[(\d+)\]", text)
                score_match = re.search(r"(\d+%)", text)
                file_match = re.search(r"\]\s*(.+?\.pdf)", text, flags=re.IGNORECASE)

                rank = int(rank_match.group(1)) if rank_match else (idx + 1)
                score = score_match.group(1) if score_match else ""
                filename = file_match.group(1).strip() if file_match else ""

                snippet = text
                if file_match:
                    snippet = snippet[file_match.end() :].strip()
                if score_match:
                    snippet = re.sub(r"^\s*\d+%", "", snippet).strip()
                if not snippet:
                    snippet = text

                if stream_row:
                    stream_doc_name = str(stream_row.get("documentName") or "").strip()
                    stream_content = str(stream_row.get("content") or "").strip()
                    if stream_doc_name:
                        filename = stream_doc_name
                    if stream_content and len(stream_content) > len(snippet):
                        snippet = stream_content

                parsed_items.append(
                    {
                        "rank": rank,
                        "idx": idx,
                        "filename": filename,
                        "score": score,
                        "snippet": snippet,
                        "chunk_id": chunk_id_raw or (str(stream_row.get("chunkId") or "").strip() if stream_row else ""),
                        "document_id": str(row.get("documentId") or "").strip() or (
                            str(stream_row.get("documentId") or "").strip() if stream_row else ""
                        ),
                        "start_offset": self._to_int_or_none(row.get("startOffset"))
                        if self._to_int_or_none(row.get("startOffset")) is not None
                        else (self._to_int_or_none(stream_row.get("startOffset")) if stream_row else None),
                        "end_offset": self._to_int_or_none(row.get("endOffset"))
                        if self._to_int_or_none(row.get("endOffset")) is not None
                        else (self._to_int_or_none(stream_row.get("endOffset")) if stream_row else None),
                    }
                )

            if not parsed_items:
                return []

            parsed_items.sort(key=lambda x: int(x.get("rank", 0)))
            contexts: List[str] = []
            fallback_contexts: List[str] = []

            for item in parsed_items:
                rank = int(item.get("rank", 0))
                idx = int(item.get("idx", 0))
                filename = str(item.get("filename") or "").strip()
                score = str(item.get("score") or "").strip()
                snippet = str(item.get("snippet") or "").strip()
                chunk_id = str(item.get("chunk_id") or "").strip()
                start_offset = self._to_int_or_none(item.get("start_offset"))
                end_offset = self._to_int_or_none(item.get("end_offset"))

                doc_name = filename
                full_highlight = ""
                resolved_start: Optional[int] = start_offset
                resolved_end: Optional[int] = end_offset
                document_id = str(item.get("document_id") or "").strip()
                markdown_cache_key = document_id or doc_name or chunk_id
                cached_markdown = self._document_markdown_cache.get(markdown_cache_key, "") if markdown_cache_key else ""

                if cached_markdown:
                    full_highlight = self._extract_text_by_offsets(cached_markdown, resolved_start, resolved_end)
                    if not full_highlight and not STRICT_OFFSET_ONLY:
                        full_highlight = self._extract_full_highlight_from_markdown(cached_markdown, snippet)

                # Click each citation to load detailed content from API response.
                # Some items are hidden/collapsed, JS click still triggers fetch in this SPA.
                try:
                    with self.page.expect_response(
                        lambda r: r.status == 200 and "/content" in r.url and (
                            "/documents/" in r.url
                            or "/document/" in r.url
                            or "/api/" in r.url
                        ),
                        timeout=2000,
                    ) as resp_info:
                        self.page.evaluate(
                            """
                            (i) => {
                                const items = Array.from(document.querySelectorAll('button.citation-item'));
                                if (items[i]) items[i].click();
                            }
                            """,
                            idx,
                        )
                    payload = resp_info.value.json()
                    if isinstance(payload, dict):
                        doc_name = str(payload.get("name") or doc_name).strip() or doc_name
                        markdown = str(payload.get("markdownContent") or "")
                        if markdown and markdown_cache_key:
                            self._document_markdown_cache[markdown_cache_key] = markdown
                        resolved_start, resolved_end = self._resolve_offsets_from_payload(
                            payload,
                            snippet,
                            chunk_id,
                            start_offset,
                            end_offset,
                        )
                        full_highlight = self._extract_text_by_offsets(markdown, resolved_start, resolved_end)
                        if not full_highlight and not STRICT_OFFSET_ONLY:
                            full_highlight = self._extract_full_highlight_from_markdown(markdown, snippet)
                except Exception:
                    # Keep parsed text fallback if response not captured.
                    pass

                if not full_highlight:
                    dom_panel_text = self._extract_document_panel_text()
                    if dom_panel_text and len(dom_panel_text) > len(snippet):
                        full_highlight = dom_panel_text

                used_offset = bool(full_highlight)
                if STRICT_OFFSET_ONLY and not full_highlight:
                    full_highlight = self._shorten_text(snippet)

                if full_highlight:
                    if doc_name:
                        context_text = f"{doc_name}:\n{full_highlight}"
                    else:
                        context_text = full_highlight
                else:
                    # Fallback when full highlighted content cannot be derived.
                    if doc_name:
                        prefix = f"[{rank}] " if rank else ""
                        score_text = f" ({score})" if score else ""
                        context_text = f"{prefix}{doc_name}{score_text}:\n{snippet}"
                    else:
                        context_text = f"[{rank}] " + snippet

                context_text = context_text.replace("\r\n", "\n").strip()
                if "\n" in context_text:
                    context_text = "\n".join(line.strip() for line in context_text.split("\n")).strip()
                else:
                    context_text = re.sub(r"\s+", " ", context_text).strip()
                if not context_text:
                    continue

                if DEBUG_CONTEXT_STATS:
                    body = context_text.split("\n", 1)[1] if "\n" in context_text else context_text
                    mode = "offset" if used_offset else ("snippet_fallback" if STRICT_OFFSET_ONLY else "heuristic_or_fallback")
                    print(
                        "[DEBUG] Context "
                        f"rank={rank} mode={mode} "
                        f"offset=({resolved_start},{resolved_end}) "
                        f"chars={len(body)} words={self._count_words(body)}"
                    )

                if full_highlight:
                    if context_text not in contexts:
                        contexts.append(context_text)
                else:
                    if context_text not in fallback_contexts:
                        fallback_contexts.append(context_text)

            if contexts:
                target_count = min(5, len(parsed_items))
                combined = contexts.copy()
                for fb in fallback_contexts:
                    if len(combined) >= target_count:
                        break
                    if fb not in combined:
                        combined.append(fb)
                return combined

            return fallback_contexts
        except PlaywrightError:
            return []

    def _extract_document_panel_text(self) -> str:
        """Fallback cho cổng mới: đọc nội dung panel tài liệu đã mở sau khi click citation."""
        try:
            text = self.page.evaluate(
                """
                () => {
                    const selectors = [
                        "[class*='document'] [class*='content']",
                        "[class*='pdf'] [class*='textLayer']",
                        "[class*='viewer'] [class*='content']",
                        "[class*='right'] [class*='content']",
                        "[class*='panel'] [class*='content']",
                    ];

                    let best = '';
                    for (const sel of selectors) {
                        const nodes = Array.from(document.querySelectorAll(sel));
                        for (const node of nodes) {
                            const t = (node.innerText || node.textContent || '').trim();
                            if (!t) continue;
                            if (t.length > best.length) best = t;
                        }
                    }

                    if (!best) return '';
                    best = best.replace(/\s+/g, ' ').trim();
                    return best.length > 120 ? best.slice(0, 4000) : '';
                }
                """
            )
            return str(text or "").strip()
        except Exception:
            return ""

    def _extract_full_highlight_from_markdown(self, markdown: str, snippet: str) -> str:
        if not markdown or not snippet:
            return ""

        snippet_clean = re.sub(r"\s+", " ", snippet).strip().strip('"')
        snippet_clean = re.sub(r"(\.\.\.|…)$", "", snippet_clean).strip()
        if len(snippet_clean) < 20:
            return ""

        words = [w for w in snippet_clean.split(" ") if w]
        if len(words) < 4:
            return ""

        def find_anchor(text: str, ws: List[str]) -> int:
            for n in (12, 10, 8, 6, 5):
                if len(ws) < n:
                    continue
                anchor = " ".join(ws[:n])
                pattern = re.compile(re.escape(anchor).replace("\\ ", r"\\s+"), re.IGNORECASE)
                match = pattern.search(text)
                if match:
                    return match.start()
            return -1

        start = find_anchor(markdown, words)

        def normalize_text(text: str) -> str:
            text = unicodedata.normalize("NFD", text)
            text = "".join(ch for ch in text if not unicodedata.combining(ch))
            text = text.lower()
            text = re.sub(r"[^a-z0-9\s]", " ", text)
            text = re.sub(r"\s+", " ", text).strip()
            return text

        if start < 0:
            # Fuzzy fallback: find the best markdown line by token overlap.
            snippet_norm = normalize_text(snippet_clean)
            snippet_tokens = {tok for tok in snippet_norm.split(" ") if len(tok) >= 3}
            if not snippet_tokens:
                return ""

            lines = [ln.strip() for ln in markdown.splitlines()]
            best_idx = -1
            best_score = 0
            for idx, line in enumerate(lines):
                if len(line) < 20:
                    continue
                line_norm = normalize_text(line)
                if not line_norm:
                    continue
                line_tokens = {tok for tok in line_norm.split(" ") if len(tok) >= 3}
                if not line_tokens:
                    continue
                score = len(snippet_tokens.intersection(line_tokens))
                if score > best_score:
                    best_score = score
                    best_idx = idx

            if best_idx < 0 or best_score < 4:
                return ""

            # Expand around best matching line to capture full highlighted chunk.
            collected: List[str] = []
            for idx in range(best_idx, min(best_idx + 18, len(lines))):
                line = lines[idx].strip()
                if not line:
                    if collected:
                        break
                    continue
                if line.startswith("#") and collected:
                    break
                collected.append(line)
                if len(" ".join(collected)) >= 2500:
                    break

            fuzzy_chunk = re.sub(r"\s+", " ", " ".join(collected)).strip()
            if len(fuzzy_chunk) > len(snippet_clean):
                return fuzzy_chunk
            return ""

        # Capture a long chunk and stop at the next major heading if present.
        tail = markdown[start : start + 3000]
        cut_points = []
        for marker in ("\n## ", "\n# ", "\n\n\n"):
            pos = tail.find(marker)
            if pos > 80:
                cut_points.append(pos)
        end = min(cut_points) if cut_points else len(tail)

        chunk = tail[:end].strip()
        chunk = re.sub(r"\s+", " ", chunk).strip()
        if len(chunk) <= len(snippet_clean):
            return ""
        return chunk

    def _extract_ordered_contexts(self, question: str) -> List[str]:
        try:
            main_locator = self.page.locator("[class*='_main_']")
            source_text = main_locator.first.inner_text() if main_locator.count() > 0 else self.page.inner_text("body")
            if not source_text:
                return []

            anchor_idx = source_text.rfind(question)
            if anchor_idx < 0:
                return []
            tail_text = source_text[anchor_idx + len(question):]

            citation_contexts = self._extract_contexts_from_citation_items()
            if citation_contexts:
                return citation_contexts

            ranked_contexts = self._extract_contexts_from_ranked_text(tail_text)
            if ranked_contexts:
                return ranked_contexts

            click_contexts = self._extract_highlighted_contexts_via_click()
            if click_contexts:
                return click_contexts

            return self._extract_contexts_from_tail_text(tail_text, question)
        except PlaywrightError:
            return []

    def _clean_assistant_text(self, raw_text: str, target_agent: str, question: str) -> str:
        lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
        if not lines:
            return ""

        cleaned: List[str] = []
        for line in lines:
            if self._is_noise_line(line, target_agent, question):
                continue
            cleaned.append(line)

        if cleaned:
            return "\n".join(cleaned).strip()

        # Relaxed fallback: keep whatever remains after removing basic role markers.
        relaxed = [
            line
            for line in lines
            if not self._is_noise_line(line, target_agent, question)
        ]
        if relaxed:
            return "\n".join(relaxed).strip()

        return raw_text.strip()

    def _get_latest_answer_text(self, target_agent: str, question: str) -> str:
        try:
            main_locator = self.page.locator("[class*='_main_']")
            if main_locator.count() > 0:
                source_text = main_locator.first.inner_text()
            else:
                source_text = self.page.inner_text("body")

            if not source_text:
                return ""

            anchor_idx = source_text.rfind(question)
            if anchor_idx < 0:
                return ""

            tail_text = source_text[anchor_idx + len(question):]

            lines = [line.strip() for line in tail_text.splitlines() if line.strip()]
            if not lines:
                return ""

            answer_lines: List[str] = []
            for line in lines:
                if line.lower() == "you":
                    if answer_lines:
                        break
                    continue
                if self._is_noise_line(line, target_agent, question):
                    continue

                answer_lines.append(line)

            return "\n".join(answer_lines).strip()
        except PlaywrightError as exc:
            raise RuntimeError(f"Loi khi boc text cau tra loi: {exc}") from exc

    def ask_questions(
        self,
        questions: List[str],
        agent_mapping: Dict[str, str],
        target_agent: str,
        progress_callback: Optional[Callable[[int, int, str], None]] = None,
    ) -> List[ChatResult]:
        results: List[ChatResult] = []
        total_questions = len(questions)
        consecutive_no_answer_failures = 0

        def is_no_answer_error(error_text: str) -> bool:
            return (
                "Context exhausted before answer completed" in error_text
                or "Khong lay duoc cau tra loi" in error_text
                or "Khong lay duoc offset tu chat stream" in error_text
            )

        for idx, q in enumerate(questions, start=1):
            answer = ""
            last_error: Exception | None = None
            self._latest_stream_citations = []
            self._document_markdown_cache = {}

            if progress_callback:
                progress_callback(idx - 1, total_questions, f"Đang cào câu hỏi {idx}/{total_questions}")

            for attempt in range(1, MAX_RETRY_PER_QUESTION + 1):
                try:
                    self._ensure_context_available(agent_mapping, target_agent)
                    stream_response = None
                    question_sent = False
                    try:
                        with self.page.expect_response(
                            lambda r: self._looks_like_chat_stream_response(r),
                            timeout=10000,
                        ) as stream_info:
                            self._send_question(q)
                            question_sent = True
                        stream_response = stream_info.value
                    except Exception:
                        if not question_sent:
                            self._send_question(q)

                    deadline = time.monotonic() + (ANSWER_TIMEOUT_MS / 1000.0)
                    early_reset_deadline = time.monotonic() + (EARLY_NO_ANSWER_RESET_MS / 1000.0)
                    while time.monotonic() < deadline:
                        remaining_ms = int(max((deadline - time.monotonic()) * 1000, 1))
                        self._wait_for_answer_done(timeout_ms=min(remaining_ms, 5000))
                        answer = self._get_latest_answer_text(target_agent, q)
                        answer = self._clean_assistant_text(answer, target_agent, q)
                        if answer and not self._is_placeholder_answer(answer):
                            break

                        if time.monotonic() >= early_reset_deadline:
                            raise RuntimeError(
                                "Model stuck in thinking/no-answer state; trigger early reset."
                            )

                        # If context is exhausted before answer appears, retry same question.
                        if self._is_context_exhausted():
                            raise RuntimeError(
                                "Context exhausted before answer completed."
                            )
                        self.page.wait_for_timeout(800)

                    if stream_response is not None:
                        try:
                            stream_text = stream_response.text()
                            citations = self._extract_citations_from_stream_text(stream_text)
                            if citations:
                                self._latest_stream_citations = citations
                                print(
                                    f"[DEBUG] Parsed citations from stream: {len(citations)} items"
                                )
                        except Exception:
                            pass

                    if REQUIRE_OFFSETS_FOR_CONTEXT and not self._latest_stream_citations:
                        raise RuntimeError(
                            "Khong lay duoc offset tu chat stream (citation)."
                        )

                    if answer and not self._is_placeholder_answer(answer):
                        break

                    if self._is_context_exhausted():
                        raise RuntimeError("Context exhausted before answer completed.")
                    raise RuntimeError("Khong lay duoc cau tra loi sau khi cho toi da 60 giay.")
                except Exception as exc:
                    last_error = exc
                    error_text = str(exc)
                    should_retry = (
                        attempt < MAX_RETRY_PER_QUESTION
                        and (
                            "Context exhausted before answer completed" in error_text
                            or "Khong lay duoc cau tra loi" in error_text
                            or "Khong lay duoc offset tu chat stream" in error_text
                            or "Model stuck in thinking/no-answer state" in error_text
                            or "Locator.click: Timeout" in error_text
                            or "Timeout khi chon agent/start conversation" in error_text
                            or "Khong the focus o nhap chat de gui cau hoi" in error_text
                            or "Khong the gui cau hoi" in error_text
                        )
                    )
                    if should_retry:
                        if progress_callback:
                            progress_callback(
                                idx - 1,
                                total_questions,
                                f"Retry câu hỏi {idx}/{total_questions} ({attempt + 1}/{MAX_RETRY_PER_QUESTION})",
                            )
                        print(
                            f"[DEBUG] Retry cau hoi do chua lay duoc answer (attempt {attempt + 1}/{MAX_RETRY_PER_QUESTION})"
                        )
                        self.open_playground_and_select_agent(agent_mapping, target_agent)
                        continue
                    break

            if answer:
                consecutive_no_answer_failures = 0
                contexts = self._extract_ordered_contexts(q)
                results.append(ChatResult(question=q, answer=answer, status="ok", contexts=contexts))
                if progress_callback:
                    progress_callback(idx, total_questions, f"Đã cào xong câu hỏi {idx}/{total_questions}")
            else:
                err_text = str(last_error) if last_error else "Khong ro loi"
                contexts = self._extract_ordered_contexts(q)
                results.append(ChatResult(question=q, answer=f"[ERROR] {err_text}", status="failed", contexts=contexts))

                if is_no_answer_error(err_text):
                    consecutive_no_answer_failures += 1
                else:
                    consecutive_no_answer_failures = 0

                if progress_callback:
                    progress_callback(idx, total_questions, f"Lỗi câu hỏi {idx}/{total_questions}: {err_text}")

                if consecutive_no_answer_failures >= MAX_CONSECUTIVE_NO_ANSWER_FAILURES:
                    # Do not abort entire crawl; refresh conversation and continue next questions.
                    print(
                        "[WARN] Nhieu cau hoi lien tiep khong co answer, "
                        "se reset conversation va tiep tuc."
                    )
                    try:
                        self.open_playground_and_select_agent(agent_mapping, target_agent)
                    except Exception as reset_exc:
                        print(f"[WARN] Khong the reset conversation sau chuoi no-answer: {reset_exc}")
                    consecutive_no_answer_failures = 0

        return results


def export_results_to_excel(results: List[ChatResult], output_path: str) -> None:
    max_context_count = 0
    for item in results:
        max_context_count = max(max_context_count, len(item.contexts))

    rows = [
        {
            "question": item.question,
            "answer": item.answer,
            "status": item.status,
            **{f"context_{idx + 1}": (item.contexts[idx] if idx < len(item.contexts) else "") for idx in range(max_context_count)},
        }
        for item in results
    ]
    df = pd.DataFrame(rows)
    try:
        df.to_excel(output_path, index=False)
        print(f"Da luu ket qua: {output_path}")
    except PermissionError:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        fallback_path = output_path.replace(".xlsx", f"_{timestamp}.xlsx")
        df.to_excel(fallback_path, index=False)
        print(
            f"[WARN] File '{output_path}' dang duoc mo. "
            f"Da luu ket qua sang file moi: {fallback_path}"
        )


def run() -> None:
    with sync_playwright() as p:
        browser: Browser = p.chromium.launch(headless=HEADLESS)
        context = browser.new_context()
        page = context.new_page()
        page.set_default_timeout(DEFAULT_TIMEOUT_MS)

        tool = SPAAgentChatTool(page)

        try:
            print("[1/5] Dang nhap...")
            tool.login(USERNAME, PASSWORD)

            print("[2/5] Lay danh sach Agent qua network interception...")
            mapping = tool.fetch_agent_mapping()
            print(f"Agents tim thay: {list(mapping.keys())}")

            print("[3/5] Chon Agent va bat dau hoi dap...")
            selected_agent_id = tool.open_playground_and_select_agent(mapping, TARGET_AGENT)
            print(f"Da chon agent '{TARGET_AGENT}' voi ID: {selected_agent_id}")

            print("[4/5] Chay vong lap hoi-dap...")
            chat_results = tool.ask_questions(QUESTIONS, mapping, TARGET_AGENT)

            print("[5/5] Xuat ket qua ra Excel...")
            export_results_to_excel(chat_results, OUTPUT_XLSX)
            print(f"Hoan tat. File ket qua: {OUTPUT_XLSX}")
        finally:
            context.close()
            browser.close()


if __name__ == "__main__":
    run()
