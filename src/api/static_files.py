"""统一网页静态资源缓存策略，模块引用不再维护手工版本号。"""

from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope


class WebStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        is_html = path.endswith(".html") or response.headers.get("content-type", "").startswith("text/html")
        # 保留框架生成的 ETag、Last-Modified 和 304；页面入口不保存，其他资源每次复用前校验。
        response.headers["Cache-Control"] = "no-store" if is_html else "no-cache"
        return response
