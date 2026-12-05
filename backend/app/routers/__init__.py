"""业务路由汇总：分级装运专用路由优先注册，其余模块共用一套资源路由，外加跨模块API路由。"""
from __future__ import annotations

from app.routers import graded_shipment
from app.routers import resource
from app.routers import cross_module

# 分级装运包含 /api/graded_shipment/overview、POST /api/graded_shipment
# 等与通用资源路由同形的路径，必须排在 resource 之前，避免被
# /api/{module}/{entry_id}（entry_id 为 int）抢先匹配成 422。
ROUTERS = [graded_shipment, resource, cross_module]

# Export resource router for backward compatibility
router = resource.router
