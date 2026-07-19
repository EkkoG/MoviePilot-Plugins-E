"""
TTL调试(一次性诊断插件)

用途:
  验证 MoviePilot 内存缓存后端(app.core.cache.MemoryBackend)用 setdefault
  建 region 级 TTLCache,导致 region 的 ttl 在首次写入时定型、之后所有
  per-key ttl 失效的问题。

  打开「启用」开关并保存后立即把所有 region 的 type/ttl/maxsize/size 写入日志,
  并单独打印 p115strmhelper_r302_cache 的定型 ttl。用完请关闭开关并卸载。
"""

from typing import Any, Dict, List, Tuple

from app.core.cache import MemoryBackend
from app.log import logger
from app.plugins import _PluginBase


class TtlDebug(_PluginBase):
    plugin_name = "TTL调试"
    plugin_desc = "一次性诊断:打印内存缓存 region 的定型 TTL(排查 per-key ttl 失效)"
    plugin_icon = "bug.png"
    plugin_version = "0.2.0"
    plugin_author = "EkkoG"
    author_url = "https://github.com/EkkoG/MoviePilot-Plugins"
    plugin_config_prefix = "ttldebug_"
    plugin_order = 99
    auth_level = 1

    _enabled: bool = False

    def init_plugin(self, config: dict = None):
        self._enabled = bool(config and config.get("enabled"))
        if self._enabled:
            self._dump()

    def get_state(self) -> bool:
        return bool(self._enabled)

    @staticmethod
    def stop_service():
        pass

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        return []

    @staticmethod
    def _dump():
        try:
            caches = getattr(MemoryBackend, "_region_caches", None)
            if caches is None:
                logger.error("[ttl-debug] MemoryBackend 没有 _region_caches 属性")
                return

            logger.error(f"[ttl-debug] 全部 regions({len(caches)}): {list(caches.keys())}")

            for region_name, rc in caches.items():
                ttl = getattr(rc, "ttl", None)
                maxsize = getattr(rc, "maxsize", None)
                try:
                    size = len(rc)
                except Exception:  # noqa
                    size = "?"
                logger.error(
                    f"[ttl-debug] region={region_name} type={type(rc).__name__} "
                    f"ttl={ttl} maxsize={maxsize} size={size}"
                )

            target = caches.get("region:p115strmhelper_r302_cache")
            if target is None:
                logger.error(
                    "[ttl-debug] 未找到 region:p115strmhelper_r302_cache"
                    "(可能尚未缓存任何 115 链,或缓存后端是 Redis 而非内存)"
                )
                return

            ttl = getattr(target, "ttl", None)
            human = f"{ttl / 3600:.2f} 小时" if isinstance(ttl, (int, float)) else "?"
            logger.error(
                f"[ttl-debug] >>> p115strmhelper_r302_cache 定型 ttl = {ttl} 秒 ≈ {human}"
            )
            if isinstance(ttl, (int, float)):
                if ttl >= 365 * 24 * 3600:
                    logger.error("[ttl-debug] >>> 结论:定型为 365 天(DEFAULT_CACHE_TTL 兜底),per-key ttl 失效")
                elif ttl >= 24 * 3600:
                    logger.error("[ttl-debug] >>> 结论:定型为超过一天的大值,per-key ttl 未生效")
                else:
                    logger.error("[ttl-debug] >>> 结论:定型值较小,需进一步核对 43h 命中原因")
        except Exception as e:  # noqa
            logger.exception(f"[ttl-debug] 执行失败: {e}")

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "打开「启用」并保存后,立即把各缓存 region 的定型 TTL 写入日志"
                                            "(搜索 ttl-debug)。看完请关闭开关并卸载本插件。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ], {"enabled": False}

    def get_page(self) -> List[dict]:
        return [
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": "一次性诊断插件:打开「启用」开关并保存后,region TTL 会写入日志(搜索 ttl-debug)。",
                },
            }
        ]
