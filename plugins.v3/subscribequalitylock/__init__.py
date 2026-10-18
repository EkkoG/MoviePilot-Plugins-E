import json
import re
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

from app.sdk.events import DownloadAddedContractData, Event, eventmanager
from app.sdk.logging import logger
from app.sdk.plugin import PluginChain, _PluginBase
from app.sdk.queries import (
    DownloadHistoryFilter,
    QueryPageRequest,
    SubscriptionFilter,
    list_download_history,
    list_subscriptions,
)
from app.schemas.types import EventType, MediaType


# 与订阅规则自动填充（subscribegroup）中 __parse_pix 的 4K 分支一致，便于订阅筛选匹配
RESOLUTION_4K_PATTERN = "4K|2160p|x2160"

# 与 subscribegroup.__parse_effect 同源；HDR 细分为四档，写入订阅时取下载资源中**最高**一档（DV > HDR10+ > HDR10 > HDR）
EFFECT_PATTERN_DV = "Dolby[\\s.]+Vision|DOVI|[\\s.]+DV[\\s.]+"
EFFECT_PATTERN_HDR10PLUS = "HDR10\\+|HDR10Plus|HDR[\\s.]*10[\\s.]*\\+"
EFFECT_PATTERN_HDR10 = "HDR10(?!\\s*\\+)(?!Plus)"
EFFECT_PATTERN_HDR = "[\\s.]+HDR[\\s.]+|\\bHDR\\b"

# Ordered from highest to lowest priority; used for inclusive pattern building
EFFECT_PATTERNS_ORDERED = [
    EFFECT_PATTERN_DV,
    EFFECT_PATTERN_HDR10PLUS,
    EFFECT_PATTERN_HDR10,
    EFFECT_PATTERN_HDR,
]


class SubscribeQualityLock(_PluginBase):
    """在电视剧下载到 4K 资源后收窄对应订阅的画质规则。"""

    plugin_name = "电视剧订阅画质锁"
    plugin_desc = (
        "电视剧在下载到 4K/2160p 种子后，可按开关分别将订阅分辨率锁定为 4K、将订阅特效按"
        "DV > HDR10+ > HDR10 > HDR 渐进式锁定（首次锁定包含所有更高优先级，后续下载自动收窄）。"
    )
    plugin_icon = "teamwork.png"
    plugin_version = "3.0.0"
    plugin_author = "EkkoG"
    author_url = "https://github.com/EkkoG/MoviePilot-Plugins"
    plugin_config_prefix = "subscribequalitylock_"
    plugin_order = 27
    auth_level = 2

    _enabled: bool = False
    _lock_resolution: bool = True
    _lock_effect: bool = True
    _only_when_empty: bool = False
    _clear_history: bool = False
    _clear_handle: bool = False
    _chain: Optional[PluginChain] = None

    def init_plugin(self, config: dict = None):
        """初始化插件配置与 v3 订阅事务入口。"""
        self._enabled = False
        self._lock_resolution = True
        self._lock_effect = True
        self._only_when_empty = False
        self._clear_history = False
        self._clear_handle = False
        self._chain = PluginChain()
        if not config:
            return
        self._enabled = config.get("enabled")
        self._lock_resolution = config.get("lock_resolution", True)
        self._lock_effect = config.get("lock_effect", True)
        self._only_when_empty = config.get("only_when_empty")
        self._clear_history = config.get("clear_history")
        self._clear_handle = config.get("clear_handle")

        if self._clear_handle:
            self.del_data(key="history_handle")
            self._clear_handle = False
            self.__persist_config()
            logger.info("订阅画质锁：已清空「已处理下载」记录")

        if self._clear_history:
            self.del_data(key="history")
            self._clear_history = False
            self.__persist_config()
            logger.info("订阅画质锁：已清空操作历史")

    def __persist_config(self):
        """持久化清理一次性开关后的配置。"""
        self.update_config({
            "enabled": self._enabled,
            "lock_resolution": self._lock_resolution,
            "lock_effect": self._lock_effect,
            "only_when_empty": self._only_when_empty,
            "clear_history": self._clear_history,
            "clear_handle": self._clear_handle,
        })

    @staticmethod
    def __is_4k(resource_pix: str) -> bool:
        if not resource_pix:
            return False
        return bool(re.search(r"4K|2160p|x2160", str(resource_pix), re.IGNORECASE))

    @staticmethod
    def __parse_pix(resource_pix: str) -> Optional[str]:
        """
        与 subscribegroup.__parse_pix 一致：将原始分辨率元信息规范为订阅用正则串。
        """
        if not resource_pix:
            return None
        s = str(resource_pix)
        if re.match(r"1080[pi]|x1080", s, re.IGNORECASE):
            return "1080[pi]|x1080"
        if re.match(r"4K|2160p|x2160", s, re.IGNORECASE):
            return RESOLUTION_4K_PATTERN
        if re.match(r"720[pi]|x720", s, re.IGNORECASE):
            return "720[pi]|x720"
        return s

    @staticmethod
    def __effect_pattern_from_meta(resource_effect: Optional[str]) -> Optional[str]:
        """
        按 DV > HDR10+ > HDR10 > HDR 从元信息中择一；无匹配则不改订阅特效。
        使用 re.search（整条标题/特效串任意位置），避免 subscribegroup 内 re.match 仅从串首匹配的问题。
        """
        if not resource_effect:
            return None
        s = str(resource_effect)
        if re.search(
            r"Dolby[\s.]+Vision|DOVI|[\s.\[\(-]DV[\s.\]\)-]|(?<![A-Za-z0-9])DV(?![A-Za-z0-9])",
            s,
            re.IGNORECASE,
        ):
            return EFFECT_PATTERN_DV
        if re.search(r"HDR10\+|HDR10Plus|HDR[\s.]*10[\s.]*\+", s, re.IGNORECASE):
            return EFFECT_PATTERN_HDR10PLUS
        if re.search(r"HDR10(?!\s*\+)(?!Plus)", s, re.IGNORECASE):
            return EFFECT_PATTERN_HDR10
        if re.search(r"[\s.]+HDR[\s.]+|\bHDR\b", s, re.IGNORECASE):
            return EFFECT_PATTERN_HDR
        return None

    @staticmethod
    def __build_inclusive_effect(single_pattern: str) -> str:
        """
        给定单级特效模式，返回包含该级别及所有更高优先级的组合正则。
        HDR → DV|HDR10+|HDR10|HDR; DV → DV（已是最高，无需拓宽）。
        确保更高品质资源仍能通过订阅过滤，后续下载可触发渐进升级。
        """
        try:
            idx = EFFECT_PATTERNS_ORDERED.index(single_pattern)
        except ValueError:
            return single_pattern
        return "|".join(EFFECT_PATTERNS_ORDERED[:idx + 1])

    @staticmethod
    def __effect_min_level(pattern: Optional[str]) -> int:
        """
        返回正则中最低优先级（最宽松）的特效等级索引。
        0=DV（最严格）, 3=HDR（最宽松）, 999=未知/空。
        """
        if not pattern:
            return 999
        level = -1
        for i, p in enumerate(EFFECT_PATTERNS_ORDERED):
            if p in pattern:
                level = i
        return level if level >= 0 else 999

    @staticmethod
    def __season_arg(download_history) -> Optional[int]:
        seasons = download_history.seasons
        if seasons and str(seasons).count("-") == 0:
            try:
                return int(str(seasons).replace("S", "").replace("s", ""))
            except ValueError:
                return None
        return None

    @staticmethod
    def __list_subscribes(filters: SubscriptionFilter) -> List[Any]:
        """遍历 v3 查询分页，返回符合媒体身份与季条件的全部订阅。"""
        subscribes: List[Any] = []
        page_number = 1
        while True:
            page = list_subscriptions(
                filters,
                QueryPageRequest(page=page_number, count=200),
            )
            subscribes.extend(page.items)
            if not page.has_next:
                return subscribes
            page_number += 1

    @eventmanager.register(EventType.DownloadAdded)
    def on_download_added(self, event: Event = None):
        """处理下载添加事件并更新同一媒体身份、同一季的电视剧订阅。"""
        if not self._enabled:
            return
        if not event or not event.event_data:
            return
        event_snapshot = event.snapshot()
        payload = event_snapshot.payload
        if not isinstance(payload, DownloadAddedContractData):
            logger.warning(
                f"订阅画质锁：下载事件不符合 v3 契约 "
                f"{'; '.join(event_snapshot.errors) or event.event_data}"
            )
            return

        download_hash = payload.hash
        history_handle: List[str] = self.get_data("history_handle") or []
        if download_hash in history_handle:
            logger.debug(f"订阅画质锁：种子 hash {download_hash} 已处理过，跳过")
            return

        download_page = list_download_history(
            DownloadHistoryFilter(download_hash=download_hash),
            QueryPageRequest(page=1, count=1),
        )
        download_history = download_page.items[0] if download_page.items else None
        if not download_history:
            logger.warning(f"订阅画质锁：hash {download_hash} 无下载历史记录")
            return

        if download_history.type != MediaType.TV.value:
            return

        meta = payload.context.meta_info
        resource_pix = meta.resource_pix if meta else None
        if not self.__is_4k(resource_pix):
            return

        if not self._lock_resolution and not self._lock_effect:
            logger.debug("订阅画质锁：已关闭分辨率与特效锁定，跳过")
            return

        resource_effect = meta.resource_effect if meta else None
        target_effect = self.__effect_pattern_from_meta(resource_effect) if self._lock_effect else None

        if not download_history.media_source or not download_history.media_id:
            logger.warning(
                f"订阅画质锁：{download_history.title} 的下载历史缺少 v3 规范媒体身份，跳过"
            )
            return

        season = self.__season_arg(download_history)
        subscribe_filter: Dict[str, Any] = {
            "media_source": download_history.media_source,
            "media_id": download_history.media_id,
            "media_types": (MediaType.TV,),
        }
        if season is not None:
            subscribe_filter["season"] = season
        subscribes = self.__list_subscribes(SubscriptionFilter(**subscribe_filter))
        if not subscribes:
            logger.info(
                f"订阅画质锁：{download_history.title} "
                f"{download_history.media_source}:{download_history.media_id} "
                f"未找到匹配订阅（季参数 {season}）"
            )
            return

        parsed_res = self.__parse_pix(resource_pix)
        target_resolution = (
            RESOLUTION_4K_PATTERN
            if parsed_res == RESOLUTION_4K_PATTERN or self.__is_4k(resource_pix)
            else (parsed_res or RESOLUTION_4K_PATTERN)
        )
        updated_any = False
        actor = SimpleNamespace(name=self.__class__.__name__, is_superuser=True)

        if self._chain is None:
            logger.error("订阅画质锁：v3 订阅事务入口尚未初始化")
            return

        with self._chain.sync_subscription_mutation_scope() as mutation:
            for subscribe in subscribes:
                update_dict: Dict[str, Any] = {}

                if self._lock_resolution:
                    if not (self._only_when_empty and subscribe.resolution):
                        current_res = subscribe.resolution or ""
                        if current_res != target_resolution:
                            update_dict["resolution"] = target_resolution
                    else:
                        logger.info(
                            f"订阅画质锁：订阅「{subscribe.name}」已设置分辨率，跳过分辨率（仅空缺时写入已开启）"
                        )

                if self._lock_effect and target_effect:
                    if not (self._only_when_empty and subscribe.effect):
                        current_fx = subscribe.effect or ""
                        target_inclusive = self.__build_inclusive_effect(target_effect)
                        cur_min = self.__effect_min_level(current_fx)
                        try:
                            new_level = EFFECT_PATTERNS_ORDERED.index(target_effect)
                        except ValueError:
                            new_level = 999
                        if cur_min > new_level and current_fx != target_inclusive:
                            update_dict["effect"] = target_inclusive
                            logger.info(
                                f"订阅画质锁：订阅「{subscribe.name}」特效渐进升级 "
                                f"({current_fx or '空'} → {target_inclusive})"
                            )
                    else:
                        logger.info(
                            f"订阅画质锁：订阅「{subscribe.name}」已设置特效，跳过特效（仅空缺时写入已开启）"
                        )

                if not update_dict:
                    logger.debug(f"订阅画质锁：订阅「{subscribe.name}」无需更新（已与目标一致或受选项跳过）")
                    continue

                result = mutation.update(
                    subscribe.id,
                    update_dict,
                    actor,
                    scene="plugin:subscribe-quality-lock",
                )
                if result is None or not result.business_committed:
                    logger.warning(f"订阅画质锁：订阅「{subscribe.name}」更新未提交")
                    continue
                updated_any = True
                parts = []
                if "resolution" in update_dict:
                    parts.append(f"分辨率={update_dict['resolution']}")
                if "effect" in update_dict:
                    parts.append(f"特效={update_dict['effect']}")
                logger.info(f"订阅画质锁：已将订阅「{subscribe.name}」更新：{', '.join(parts)}")

                history = self.get_data("history") or []
                history.append({
                    "name": subscribe.name,
                    "type": "4K 下载后更新订阅规则",
                    "content": json.dumps(update_dict, ensure_ascii=False),
                    "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time())),
                })
                self.save_data(key="history", value=history)

        if updated_any:
            history_handle.append(download_hash)
            self.save_data("history_handle", history_handle)

    def get_state(self) -> bool:
        """返回插件启用状态。"""
        return bool(self._enabled)

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """返回插件远程命令列表。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """返回插件 API 列表。"""
        return []

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回插件配置表单与默认值。"""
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
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "lock_resolution",
                                            "label": "锁定分辨率（4K）",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "lock_effect",
                                            "label": "锁定特效（HDR/DV）",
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
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "only_when_empty",
                                            "label": "仅空缺时写入（分辨率/特效分项）",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "clear_handle",
                                            "label": "清空已处理下载记录",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "clear_history",
                                            "label": "清空操作历史",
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
                                            "text": "监听「下载添加」事件：仅处理电视剧；须先识别为 4K/2160p 才触发。"
                                            "「锁定分辨率」「锁定特效」可分别关闭；特效采用渐进式锁定：首次写入包含当前级别及所有更高级别"
                                            "（如 HDR 同时匹配 DV/HDR10+/HDR10/HDR），后续下载到更高级别时自动收窄。"
                                            "「仅空缺时写入」对分辨率与特效分别判断。两项锁定均关闭时本插件不修改订阅。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "lock_resolution": True,
            "lock_effect": True,
            "only_when_empty": False,
            "clear_history": False,
            "clear_handle": False,
        }

    def get_page(self) -> List[dict]:
        """返回插件操作历史页面。"""
        rows = self.get_data("history")
        if not rows:
            return [
                {
                    "component": "div",
                    "text": "暂无操作记录",
                    "props": {"class": "text-center"},
                }
            ]
        if not isinstance(rows, list):
            rows = [rows]
        rows = sorted(rows, key=lambda x: x.get("time") or "", reverse=True)

        tbody = [
            {
                "component": "tr",
                "props": {"class": "text-sm"},
                "content": [
                    {"component": "td", "props": {"class": "whitespace-nowrap"}, "text": h.get("time")},
                    {"component": "td", "text": h.get("name")},
                    {"component": "td", "text": h.get("type")},
                    {"component": "td", "text": h.get("content") or ""},
                ],
            }
            for h in rows
        ]

        return [
            {
                "component": "VRow",
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 12},
                        "content": [
                            {
                                "component": "VTable",
                                "props": {"hover": True},
                                "content": [
                                    {
                                        "component": "thead",
                                        "content": [
                                            {
                                                "component": "th",
                                                "props": {"class": "text-start ps-4"},
                                                "text": "时间",
                                            },
                                            {
                                                "component": "th",
                                                "props": {"class": "text-start ps-4"},
                                                "text": "订阅",
                                            },
                                            {
                                                "component": "th",
                                                "props": {"class": "text-start ps-4"},
                                                "text": "类型",
                                            },
                                            {
                                                "component": "th",
                                                "props": {"class": "text-start ps-4"},
                                                "text": "内容",
                                            },
                                        ],
                                    },
                                    {"component": "tbody", "content": tbody},
                                ],
                            }
                        ],
                    }
                ],
            }
        ]

    def stop_service(self):
        """释放插件持有的宿主链入口。"""
        self._chain = None
