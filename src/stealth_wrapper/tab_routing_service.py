"""Same-session multi-tab ID tracking, pinned tab routing, and async task scope overrides."""

from __future__ import annotations

import contextvars
import re
import weakref
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional

from invisible_playwright.async_api import TargetClosedError
from invisible_playwright_mcp.mcp import actions as upstream_actions
from invisible_playwright_mcp.mcp.server import DEFAULT_BROWSER_ID
from invisible_playwright_mcp.mcp.session import StealthSession
from invisible_playwright_mcp.quiet import swallow

from .models import TabActionResponse, TabClaimResponse, TabInfo, TabListResponse

_TAB_ID_OVERRIDE: contextvars.ContextVar[Optional[int]] = contextvars.ContextVar(
    "stealthfox_tab_id_override", default=None
)
_CALLER_ID_OVERRIDE: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "stealthfox_caller_id_override", default=None
)
_CALLER_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def validate_caller_id(caller_id: str) -> str:
    """Validate and normalize a caller identifier for tab claiming and routing."""
    cleaned = (caller_id or "").strip()
    if not cleaned:
        raise ValueError("Provide a non-empty `caller_id`.")
    if not _CALLER_ID_RE.fullmatch(cleaned):
        raise ValueError(
            "invalid `caller_id`: use 1-64 alphanumeric characters, `.`, `_`, or `-`."
        )
    return cleaned


@dataclass
class _TabState:
    """Tracks monotonic tab IDs, pinned active tab, and caller-claimed tabs for one session."""

    pages: list[Any] = field(default_factory=list)
    pinned_tab_id: Optional[int] = None
    caller_tabs: dict[str, int] = field(default_factory=dict)


def is_page_closed(page: Any) -> bool:
    """Return True if a Playwright Page reports closed or raises on inspection."""
    is_closed = getattr(page, "is_closed", None)
    if callable(is_closed):
        try:
            return bool(is_closed())
        except Exception:
            return True
    return False


def raw_live_pages(session: Any) -> list[Any]:
    """Return open Playwright Page objects backing a session's context."""
    ctx = getattr(session, "_context", None)
    if ctx is not None and hasattr(ctx, "pages"):
        return [p for p in getattr(ctx, "pages", []) if not is_page_closed(p)]
    fallback = getattr(session, "_page", None)
    if fallback is not None and not is_page_closed(fallback):
        return [fallback]
    return []


class TabRoutingService:
    """Tracks monotonic per-session tab IDs, pinned active tabs, and inline `tab_id` scopes."""

    def __init__(self, *, actions_module: Any = upstream_actions) -> None:
        self._actions = actions_module
        self._tab_states: weakref.WeakKeyDictionary[Any, _TabState] = weakref.WeakKeyDictionary()

    @contextmanager
    def tab_scope(
        self, tab_id: Optional[int], caller_id: Optional[str] = None
    ) -> Iterator[None]:
        """Temporarily route `session.page()` in the current async task to `tab_id` or `caller_id`."""
        tab_token = _TAB_ID_OVERRIDE.set(tab_id) if tab_id is not None else None
        caller_token = (
            _CALLER_ID_OVERRIDE.set(validate_caller_id(caller_id))
            if caller_id is not None
            else None
        )
        try:
            yield
        finally:
            if caller_token is not None:
                _CALLER_ID_OVERRIDE.reset(caller_token)
            if tab_token is not None:
                _TAB_ID_OVERRIDE.reset(tab_token)

    def clear_session(self, session: Any) -> None:
        """Drop tracked tab state for a closed session."""
        if session is not None:
            self._tab_states.pop(session, None)

    def clear_all(self) -> None:
        """Clear all tracked tab states."""
        self._tab_states.clear()

    def _ensure_session_bound(self, session: Any) -> None:
        if isinstance(session, StealthSession) or hasattr(session, "session_id"):
            return
        if getattr(session, "_tab_router_bound", False):
            return
        session._tab_router_bound = True
        router = self
        session.page = lambda: router.resolve_page(session)
        session.describe_pages = lambda: router.describe_session_pages(session)

    def _get_tab_state(self, session: Any) -> _TabState:
        self._ensure_session_bound(session)
        state = self._tab_states.get(session)
        if state is None:
            state = _TabState()
            self._tab_states[session] = state
        return state

    def sync_tabs(self, session: Any) -> list[tuple[int, Any]]:
        """Synchronize monotonic tab IDs against live context pages."""
        state = self._get_tab_state(session)
        live = raw_live_pages(session)

        for idx, tracked in enumerate(state.pages):
            if tracked is not None and (
                is_page_closed(tracked) or not any(tracked is lp for lp in live)
            ):
                state.pages[idx] = None

        for lp in live:
            if not any(existing is lp for existing in state.pages if existing is not None):
                state.pages.append(lp)

        live_pairs = [
            (idx, p)
            for idx, p in enumerate(state.pages)
            if p is not None and not is_page_closed(p)
        ]
        live_ids = {tid for tid, _ in live_pairs}
        stale_callers = [cid for cid, tid in state.caller_tabs.items() if tid not in live_ids]
        for cid in stale_callers:
            state.caller_tabs.pop(cid, None)
        return live_pairs

    def _active_tab_id(self, state: _TabState, live_pairs: list[tuple[int, Any]]) -> Optional[int]:
        if not live_pairs:
            return None
        if state.pinned_tab_id is not None:
            for tid, _page in live_pairs:
                if tid == state.pinned_tab_id:
                    return tid
        return live_pairs[-1][0]

    def resolve_page(self, session: Any) -> Any:
        """Resolve which page a tool drives, honoring `tab_id` overrides and pinned tabs."""
        live_pairs = self.sync_tabs(session)
        state = self._get_tab_state(session)

        override_id = _TAB_ID_OVERRIDE.get()
        if override_id is not None:
            for tid, page in live_pairs:
                if tid == override_id:
                    return page
            open_ids = [tid for tid, _ in live_pairs]
            raise RuntimeError(
                f"tab {override_id} is not open in this browser (open tabs: {open_ids})."
            )

        caller_id = _CALLER_ID_OVERRIDE.get()
        if caller_id is not None:
            claimed_id = state.caller_tabs.get(caller_id)
            if claimed_id is not None:
                for tid, page in live_pairs:
                    if tid == claimed_id:
                        return page
            raise RuntimeError(
                f"caller_id {caller_id!r} has no open claimed tab; call browser_claim_tab first."
            )

        if not live_pairs:
            raise RuntimeError("this browser has no page open; browser_navigate opens one")

        if state.pinned_tab_id is not None:
            for tid, page in live_pairs:
                if tid == state.pinned_tab_id:
                    return page
            state.pinned_tab_id = live_pairs[-1][0]

        return live_pairs[-1][1]

    async def describe_session_pages(self, session: Any) -> list[dict[str, Any]]:
        """Describe every live tab with its `tabId`, `active` marker, `url`, and `title`."""
        live_pairs = self.sync_tabs(session)
        state = self._get_tab_state(session)
        active_id = self._active_tab_id(state, live_pairs)
        tab_owners = {tid: cid for cid, tid in state.caller_tabs.items()}
        out: list[dict[str, Any]] = []
        for tid, page in live_pairs:
            row: dict[str, Any] = {
                "tabId": tid,
                "active": tid == active_id,
                "url": "",
                "title": "",
                "callerId": tab_owners.get(tid),
            }
            with swallow("a page that cannot say where it is answers blank"):
                row["url"] = getattr(page, "url", "") or ""
            with swallow(
                "a page mid-navigation cannot say its title",
                unless=(TargetClosedError,),
            ):
                if hasattr(page, "title"):
                    row["title"] = await page.title()
            out.append(row)
        return out

    async def claim_tab(
        self,
        session: Any,
        caller_id: str,
        *,
        url: Optional[str] = None,
        session_id: str = DEFAULT_BROWSER_ID,
    ) -> str:
        """Idempotently claim an isolated tab in `session` for `caller_id`."""
        cleaned_id = validate_caller_id(caller_id)
        state = self._get_tab_state(session)
        live_before = self.sync_tabs(session)

        existing_tid = state.caller_tabs.get(cleaned_id)
        if existing_tid is not None:
            existing_page = next((p for tid, p in live_before if tid == existing_tid), None)
            if existing_page is not None:
                title = ""
                with swallow("title read on claimed tab is best-effort"):
                    if hasattr(existing_page, "title"):
                        title = await existing_page.title()
                return TabClaimResponse(
                    status="existing",
                    callerId=cleaned_id,
                    sessionId=session_id,
                    tabId=existing_tid,
                    activeTabId=self._active_tab_id(state, live_before),
                    url=getattr(existing_page, "url", "") or "",
                    title=title,
                    tabCount=len(live_before),
                ).model_dump_json()

        prev_active_id = self._active_tab_id(state, live_before)
        prev_active_page = next((p for tid, p in live_before if tid == prev_active_id), None)
        if state.pinned_tab_id is None and prev_active_id is not None:
            state.pinned_tab_id = prev_active_id

        if hasattr(session, "new_page"):
            page = await session.new_page()
        else:
            page = await session._context.new_page()

        live_after = self.sync_tabs(session)
        new_tab_id = next(
            (tid for tid, p in live_after if p is page),
            live_after[-1][0] if live_after else 0,
        )
        state.caller_tabs[cleaned_id] = new_tab_id

        if prev_active_page is not None and hasattr(prev_active_page, "bring_to_front"):
            with swallow("previous tab focus restoration is best-effort"):
                await prev_active_page.bring_to_front()

        if url:
            with self.tab_scope(new_tab_id):
                await self._actions.navigate(session, url, wait_until="domcontentloaded")

        title = ""
        with swallow("title read on newly claimed tab is best-effort"):
            if hasattr(page, "title"):
                title = await page.title()

        final_live = self.sync_tabs(session)
        return TabClaimResponse(
            status="claimed",
            callerId=cleaned_id,
            sessionId=session_id,
            tabId=new_tab_id,
            activeTabId=self._active_tab_id(state, final_live),
            url=getattr(page, "url", "") or "",
            title=title,
            tabCount=len(final_live),
        ).model_dump_json()

    async def new_tab(
        self,
        session: Any,
        url: Optional[str] = None,
        activate: bool = True,
        session_id: str = DEFAULT_BROWSER_ID,
    ) -> str:
        """Open a new tab in the current browser context without losing existing tab state."""
        state = self._get_tab_state(session)
        live_before = self.sync_tabs(session)
        prev_active_id = self._active_tab_id(state, live_before)
        prev_active_page = next((p for tid, p in live_before if tid == prev_active_id), None)

        if not activate and state.pinned_tab_id is None and prev_active_id is not None:
            state.pinned_tab_id = prev_active_id

        if hasattr(session, "new_page"):
            page = await session.new_page()
        else:
            page = await session._context.new_page()

        live_after = self.sync_tabs(session)
        new_tab_id = next(
            (tid for tid, p in live_after if p is page),
            live_after[-1][0] if live_after else 0,
        )

        if activate:
            state.pinned_tab_id = new_tab_id
            if hasattr(page, "bring_to_front"):
                await page.bring_to_front()
        elif prev_active_page is not None and hasattr(prev_active_page, "bring_to_front"):
            with swallow("previous tab focus restoration is best-effort"):
                await prev_active_page.bring_to_front()

        if url:
            with self.tab_scope(new_tab_id):
                await self._actions.navigate(session, url, wait_until="domcontentloaded")

        active_id = self._active_tab_id(state, self.sync_tabs(session))
        title = ""
        with swallow("title read on a newly created tab is best-effort"):
            if hasattr(page, "title"):
                title = await page.title()

        return TabActionResponse(
            status="created",
            sessionId=session_id,
            tabId=new_tab_id,
            activeTabId=active_id,
            active=(new_tab_id == active_id),
            url=getattr(page, "url", "") or "",
            title=title,
            tabCount=len(self.sync_tabs(session)),
        ).model_dump_json()

    async def list_tabs(self, session: Any, session_id: str = DEFAULT_BROWSER_ID) -> str:
        """List all live tabs (`tabId`, `active`, `url`, `title`) in the browser context."""
        live_pairs = self.sync_tabs(session)
        state = self._get_tab_state(session)
        active_id = self._active_tab_id(state, live_pairs)
        rows = await self.describe_session_pages(session)
        tabs = [TabInfo(**row) for row in rows]
        return TabListResponse(
            sessionId=session_id,
            activeTabId=active_id,
            tabCount=len(tabs),
            tabs=tabs,
        ).model_dump_json()

    async def select_tab(
        self, session: Any, tab_id: int, session_id: str = DEFAULT_BROWSER_ID
    ) -> str:
        """Switch the pinned active tab for subsequent commands on this browser session."""
        live_pairs = self.sync_tabs(session)
        target = next((p for tid, p in live_pairs if tid == tab_id), None)
        if target is None:
            open_ids = [tid for tid, _ in live_pairs]
            raise ValueError(
                f"tab {tab_id} does not exist in {session_id!r} (open tabs: {open_ids})."
            )
        state = self._get_tab_state(session)
        state.pinned_tab_id = tab_id
        if hasattr(target, "bring_to_front"):
            await target.bring_to_front()

        title = ""
        with swallow("title read on selected tab is best-effort"):
            if hasattr(target, "title"):
                title = await target.title()

        return TabActionResponse(
            status="selected",
            sessionId=session_id,
            tabId=tab_id,
            activeTabId=tab_id,
            active=True,
            url=getattr(target, "url", "") or "",
            title=title,
            tabCount=len(live_pairs),
        ).model_dump_json()

    async def close_tab(
        self,
        session: Any,
        tab_id: Optional[int] = None,
        caller_id: Optional[str] = None,
        session_id: str = DEFAULT_BROWSER_ID,
    ) -> str:
        """Close `tab_id`, `caller_id`'s claimed tab, or the current active tab."""
        live_pairs = self.sync_tabs(session)
        if not live_pairs:
            raise ValueError(f"{session_id!r} has no open tabs to close.")

        state = self._get_tab_state(session)
        if tab_id is not None:
            target_id: Optional[int] = tab_id
        elif caller_id is not None:
            cleaned_id = validate_caller_id(caller_id)
            target_id = state.caller_tabs.get(cleaned_id)
            if target_id is None:
                raise ValueError(
                    f"caller_id {cleaned_id!r} has no claimed tab in {session_id!r}."
                )
        else:
            target_id = self._active_tab_id(state, live_pairs)
        target_page = next((p for tid, p in live_pairs if tid == target_id), None)
        if target_page is None or target_id is None:
            open_ids = [tid for tid, _ in live_pairs]
            raise ValueError(
                f"tab {target_id} does not exist in {session_id!r} (open tabs: {open_ids})."
            )

        if hasattr(target_page, "close"):
            await target_page.close()
        if 0 <= target_id < len(state.pages):
            state.pages[target_id] = None
        for cid in [k for k, tid in state.caller_tabs.items() if tid == target_id]:
            state.caller_tabs.pop(cid, None)

        remaining = self.sync_tabs(session)
        if state.pinned_tab_id == target_id or state.pinned_tab_id is None:
            state.pinned_tab_id = remaining[-1][0] if remaining else None

        active_id = self._active_tab_id(state, remaining)
        active_page = next((p for tid, p in remaining if tid == active_id), None)
        if active_page is not None and hasattr(active_page, "bring_to_front"):
            with swallow("focusing fallback tab is best-effort"):
                await active_page.bring_to_front()

        return TabActionResponse(
            status="closed",
            sessionId=session_id,
            tabId=target_id,
            activeTabId=active_id,
            active=False,
            url=getattr(active_page, "url", "") if active_page is not None else "",
            tabCount=len(remaining),
        ).model_dump_json()
