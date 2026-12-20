"""推送后端包"""
from stock_robot.interfaces.push.backends.base import PushBackend, get_backend

__all__ = ["PushBackend", "get_backend"]
