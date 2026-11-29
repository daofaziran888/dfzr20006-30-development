"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import resource, supplement

ROUTERS = [resource]

# 固定前缀的业务流程路由，需在 /api/{module} 动态路由之前注册。
FIXED_ROUTERS = [supplement]
