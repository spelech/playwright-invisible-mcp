"""Registration of multi-tab, caller-tab claiming, and context-forking MCP tools."""

from __future__ import annotations

from typing import Annotated, Any, Callable, Optional

from invisible_playwright_mcp.mcp.server import DEFAULT_BROWSER_ID, _says
from pydantic import Field

FlexibleBrowser = Annotated[
    Optional[str],
    Field(
        description="Browser session ID (`main`, `support`, or a forked session ID). Defaults to `main`."
    ),
]
TabIdParam = Annotated[
    Optional[int],
    Field(
        description="Optional 0-based tab ID within the browser session for this call only (keeps the active tab pinned)."
    ),
]
CallerIdParam = Annotated[
    Optional[str],
    Field(
        description="Optional caller/agent identifier claimed via `browser_claim_tab` to route this call to its isolated tab."
    ),
]


def register_tab_and_fork_tools(
    *,
    mcp: Any,
    work: Any,
    fork_service: Any,
) -> dict[str, Callable[..., Any]]:
    """Register tab management, caller-tab claiming, and context fork tools on FastMCP."""

    @mcp.tool(annotations=_says("Claim an isolated tab for a caller identifier", destructive=True))
    async def browser_claim_tab(
        caller_id: str,
        url: Optional[str] = None,
        browser: FlexibleBrowser = None,
    ) -> str:
        """Idempotently claim an isolated tab in `browser` (auto-opening `main` if needed) for `caller_id`."""
        session_id = browser or DEFAULT_BROWSER_ID
        return await work.acting(
            fork_service.claim_tab,
            caller_id,
            url=url,
            session_id=session_id,
            role=browser,
        )

    @mcp.tool(annotations=_says("Open a new tab in this browser session", destructive=True))
    async def browser_new_tab(
        url: Optional[str] = None,
        activate: bool = True,
        browser: FlexibleBrowser = None,
    ) -> str:
        """Open a new tab inside the same authenticated browser context."""
        session_id = browser or DEFAULT_BROWSER_ID
        return await work.acting(
            fork_service.new_tab,
            url=url,
            activate=activate,
            session_id=session_id,
            role=browser,
        )

    @mcp.tool(annotations=_says("List tabs in this browser session", read_only=True))
    async def browser_list_tabs(browser: FlexibleBrowser = None) -> str:
        """List all live tabs (`tabId`, `active`, `url`, `title`, `callerId`) in the browser session."""
        session_id = browser or DEFAULT_BROWSER_ID
        return await work.reading(
            fork_service.list_tabs,
            session_id=session_id,
            role=browser,
        )

    @mcp.tool(annotations=_says("Switch active tab in this browser session", destructive=False))
    async def browser_select_tab(
        tab_id: int,
        browser: FlexibleBrowser = None,
    ) -> str:
        """Pin `tab_id` as the active tab for subsequent commands on this browser session."""
        session_id = browser or DEFAULT_BROWSER_ID
        return await work.acting(
            fork_service.select_tab,
            tab_id,
            session_id=session_id,
            role=browser,
        )

    @mcp.tool(annotations=_says("Close a tab in this browser session", destructive=True))
    async def browser_close_tab(
        tab_id: Optional[int] = None,
        caller_id: CallerIdParam = None,
        browser: FlexibleBrowser = None,
    ) -> str:
        """Close `tab_id`, `caller_id`'s claimed tab, or the active tab without closing the browser."""
        session_id = browser or DEFAULT_BROWSER_ID
        return await work.acting(
            fork_service.close_tab,
            tab_id=tab_id,
            caller_id=caller_id,
            session_id=session_id,
            role=browser,
        )

    @mcp.tool(annotations=_says("Fork an authenticated browser context checkpoint", destructive=False))
    async def browser_fork_session(
        from_browser: FlexibleBrowser = "main",
        session_id: Optional[str] = None,
        url: Optional[str] = None,
        inherit_url: bool = False,
    ) -> str:
        """Snapshot `from_browser` cookies and `localStorage` into an isolated `BrowserContext` fork."""
        return await fork_service.fork_session(
            from_browser=from_browser or DEFAULT_BROWSER_ID,
            session_id=session_id,
            url=url,
            inherit_url=inherit_url,
        )

    @mcp.tool(annotations=_says("Promote a forked browser session back to its parent", destructive=True))
    async def browser_promote_fork(
        session_id: str,
        target_browser: FlexibleBrowser = "main",
        close_fork: bool = True,
        navigate: bool = False,
    ) -> str:
        """Promote cookies and `localStorage` from a fork back onto `target_browser`."""
        return await fork_service.promote_fork(
            session_id=session_id,
            target_browser=target_browser or DEFAULT_BROWSER_ID,
            close_fork=close_fork,
            navigate=navigate,
        )

    @mcp.tool(annotations=_says("Discard an isolated forked browser session", destructive=True))
    async def browser_discard_fork(session_id: str) -> str:
        """Close and discard an isolated fork without touching the parent session."""
        return await fork_service.discard_fork(session_id=session_id)

    return {
        "browser_claim_tab": browser_claim_tab,
        "browser_new_tab": browser_new_tab,
        "browser_list_tabs": browser_list_tabs,
        "browser_select_tab": browser_select_tab,
        "browser_close_tab": browser_close_tab,
        "browser_fork_session": browser_fork_session,
        "browser_promote_fork": browser_promote_fork,
        "browser_discard_fork": browser_discard_fork,
    }
