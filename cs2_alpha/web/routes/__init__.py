"""Web API 路由包（按业务域拆分）。"""

from cs2_alpha.web.routes.admin import build_admin_routes
from cs2_alpha.web.routes.backtest import build_backtest_routes
from cs2_alpha.web.routes.dashboard import build_dashboard_routes
from cs2_alpha.web.routes.events import build_events_routes
from cs2_alpha.web.routes.holdings import build_holdings_routes
from cs2_alpha.web.routes.items import build_items_routes

__all__ = [
    "build_admin_routes",
    "build_backtest_routes",
    "build_dashboard_routes",
    "build_events_routes",
    "build_holdings_routes",
    "build_items_routes",
]
