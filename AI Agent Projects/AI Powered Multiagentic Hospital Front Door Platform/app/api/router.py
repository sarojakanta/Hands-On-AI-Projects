"""Aggregates all /api/v1 routers."""
from fastapi import APIRouter

from app.api.v1 import (admin, admin_notifications, appointments, approvals, chat, doctors, health, insurance,
                        notifications, patients, staff, support)

api_router = APIRouter(prefix="/api/v1")
for module in (health, chat, patients, doctors, appointments, insurance, notifications, support, approvals, staff,
               admin, admin_notifications):
    api_router.include_router(module.router)
