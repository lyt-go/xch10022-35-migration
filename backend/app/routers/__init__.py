"""业务路由汇总：绘图交换迁移路由先于通用资源路由注册。

交换路由使用静态前缀 /api/exchange，必须排在含路径参数的通用路由
/api/{module}/... 之前，否则 /api/exchange/pending-items 等二级路径
会被通用路由当作 {module}={entry_id} 抢先匹配。
"""
from __future__ import annotations

from app.routers import exchange, resource

ROUTERS = [exchange, resource]
