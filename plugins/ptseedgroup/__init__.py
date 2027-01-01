import hashlib
import inspect
import re
import random
import time
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from typing import Any, Dict, List, Optional, Tuple

import requests
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from bencode import bdecode, bencode

from app.application.downloader import DownloaderHelper
from app.db.site_oper import SiteOper
from app.log import logger
from app.plugins import _PluginBase
from app.schemas import NotificationType

try:
    from app.modules.indexer import IndexerModule
    from app.sdk.network import SitesHelper
except Exception:
    IndexerModule = None

# MP 站点搜索观察上下文：能拿到「这次搜索到底是站点报错还是真没结果」，
# 用来精准熔断（老版本 MP 没有该模块时退回保守空返回计数）
try:
    from app.application.site.observation import capture_site_search_observation
except Exception:
    capture_site_search_observation = None


def _save_path_of(tor: Any) -> str:
    """兼容不同下载器的保存路径字段：TR 用 download_dir，qB 用 save_path。"""
    for attr in ("download_dir", "save_path", "savePath", "downloadDir"):
        try:
            val = getattr(tor, attr, None)
        except Exception:
            val = None
        if val:
            return str(val)
    if isinstance(tor, dict):
        for key in ("download_dir", "save_path", "downloadDir", "savePath"):
            val = tor.get(key)
            if val:
                return str(val)
    return ""


def _added_hash(tor: Any) -> Optional[str]:
    """兼容两类 add_torrent 返回值：TR 返回 Torrent，qB 返回 (bool, [hash])。"""
    if isinstance(tor, tuple):
        ids = tor[1] if len(tor) > 1 else None
        if isinstance(ids, str):
            return ids or None
        if isinstance(ids, (list, tuple)) and ids:
            return str(ids[0])
        return None
    return getattr(tor, "hashString", None) or getattr(tor, "hash", None) or None


def _parse_add_result(tor: Any) -> Tuple[bool, Optional[str]]:
    """统一解析 add_torrent 返回值：qB 封装 (bool,[hash])、Tr Torrent、dict 或 None。"""
    if tor is None:
        return False, None
    if isinstance(tor, tuple):
        ok = bool(tor[0]) if tor else False
        return ok, _added_hash(tor)
    if isinstance(tor, dict):
        h = tor.get("hash") or tor.get("hashString") or tor.get("torrent_hash")
        ids = tor.get("added_torrent_ids") or tor.get("torrent_ids")
        if not h and isinstance(ids, list) and ids:
            h = str(ids[0])
        return True, (str(h) if h else None)
    return True, _added_hash(tor)


# Transmission 旧版 RPC 状态码 -> 字符串（transmission-rpc 新版已返回字符串，这里仅兜底）
_TR_STATUS_NUM = {0: "stopped", 1: "checking", 2: "checking", 3: "downloading",
                  4: "downloading", 5: "seeding", 6: "seeding"}


def _torrent_state(client: Any, info_hash: str) -> str:
    """
    查询单个种子的小写状态，兼容：
    qBittorrent 4.x(paused*/checking*) 与 5.x(stopped*/checking*)，MP 封装返回 dict；
    Transmission 3.x/4.x（对象 .status，旧版可能为数字）。查询失败返回空串。
    """
    try:
        get_torrents = getattr(client, "get_torrents", None)
        if callable(get_torrents):
            torrents, err = get_torrents(ids=[info_hash])
            if not err and torrents:
                tor = torrents[0]
                if isinstance(tor, dict):
                    state = tor.get("state") or tor.get("status") or ""
                else:
                    state = getattr(tor, "status", None) or getattr(tor, "state", None) or ""
                state = str(state).strip().lower()
                if state.isdigit():
                    state = _TR_STATUS_NUM.get(int(state), state)
                return state
    except Exception:
        pass
    # 兜底：直接走底层 SDK（qbc / trc）
    try:
        qbc = getattr(client, "qbc", None)
        if qbc is not None:
            infos = qbc.torrents_info(torrent_hashes=[info_hash]) or []
            if infos:
                return str(getattr(infos[0], "state", "") or "").lower()
        trc = getattr(client, "trc", None)
        if trc is not None:
            tor = trc.get_torrent(info_hash)
            if tor is not None:
                status = str(getattr(tor, "status", "") or "").strip().lower()
                if status.isdigit():
                    status = _TR_STATUS_NUM.get(int(status), status)
                return status
    except Exception:
        pass
    return ""


def _is_stopped_state(state: str) -> bool:
    """qB 4.x paused* / 5.x stopped*，Tr stopped。"""
    return bool(state) and (state.startswith("stopped") or state.startswith("paused"))


def _is_checking_state(state: str) -> bool:
    return "check" in state or "verif" in state


def _torrent_tags(tor: Any) -> List[str]:
    """兼容 qB dict（tags 为逗号字符串）与 Tr 对象（labels 为列表）的标签读取。"""
    if isinstance(tor, dict):
        raw = tor.get("tags") or tor.get("labels") or ""
    else:
        raw = getattr(tor, "labels", None) or getattr(tor, "tags", None) or ""
    if isinstance(raw, str):
        return [t.strip() for t in raw.split(",") if t.strip()]
    if isinstance(raw, (list, tuple, set)):
        return [str(t).strip() for t in raw if str(t).strip()]
    return []


_DRY_RUN = False  # 试运行开关

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)


def _dl_services(name_filters=None):
    """
    兼容 MoviePilot V3 的下载器服务读取：get_services 可能返回 dict（名字->服务）或列表。
    """
    try:
        if name_filters:
            raw = DownloaderHelper().get_services(name_filters=name_filters)
        else:
            raw = DownloaderHelper().get_services()
    except Exception as err:
        logger.error(f"站点保种组：读取下载器失败 {err}")
        return []
    items = []
    if isinstance(raw, dict):
        for key, svc in raw.items():
            items.append((getattr(svc, "name", None) or key, svc))
    else:
        for svc in raw or []:
            items.append((getattr(svc, "name", None) or str(svc), svc))
    return items


def _sig_from_files(files: List[Tuple[str, int]]) -> str:
    lines = []
    for raw_path, size in files:
        p = str(raw_path).replace("\\", "/").lstrip("/")
        lines.append(f"{p}\t{int(size)}")
    lines.sort()
    return hashlib.sha1("\n".join(lines).encode("utf-8")).hexdigest()


def _size_sig_from_files(files: List[Tuple[str, int]]) -> str:
    """忽略相对路径，只比对排序后的文件大小清单；跨站种子目录/文件名不同但内容一致时兜底。"""
    sizes = sorted(int(size) for _, size in files)
    return hashlib.sha1("\n".join(str(s) for s in sizes).encode("utf-8")).hexdigest()


def _meta_from_bytes(data: bytes) -> Optional[Dict[str, Any]]:
    try:
        torrent = bdecode(data)
        info = torrent["info"]
        files: List[Tuple[str, int]] = []
        if "files" in info:
            for f in info["files"]:
                segs = f["path"]
                if isinstance(segs, list):
                    rel = "/".join(
                        s.decode("utf-8", "ignore") if isinstance(s, bytes) else str(s)
                        for s in segs
                    )
                else:
                    rel = str(segs)
                files.append((rel, int(f["length"])))
        else:
            name = info["name"]
            name = name.decode("utf-8", "ignore") if isinstance(name, bytes) else str(name)
            files.append((name, int(info["length"])))
        return {
            "info_hash": hashlib.sha1(bencode(info)).hexdigest(),
            "files": files,
            "total_size": sum(s for _, s in files),
            "signature": _sig_from_files(files),
            "size_signature": _size_sig_from_files(files),
        }
    except Exception as err:
        logger.debug(f"站点保种组：解析种子失败 {err}")
        return None


class PtSeedGroup(_PluginBase):
    plugin_name = "站点保种组"
    plugin_desc = "读 MP 站点管理里的站点，把站上有、本地也有的种子拉回来一起做种；不依赖站点 api/pieces-hash。"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/crossseed.png"
    plugin_version = "1.4.0"
    plugin_author = "zhaoliang"
    author_url = ""
    plugin_config_prefix = "ptseedgroup_"
    plugin_order = 22
    auth_level = 2

    _scheduler: Optional[BackgroundScheduler] = None
    _enabled = False
    _enable_seed = True
    _notify = True
    _onlyonce = False
    _sites: List[int] = []
    _api_key = ""
    _downloaders: List[str] = []
    _read_downloaders: List[str] = []
    _cron: Optional[str] = None
    _hourly_limit = 0
    _tag = "cross-seed"
    _extra_tags = ""
    _inherit_tags = True
    _retry_first = True
    _skip_check = False
    _fail_fallback = False
    _max_search = 120
    _site_daily_limit = 20
    _site_interval = 5
    _daily_run_limit = 2
    _fail_retry_limit = 1
    _exclude_keywords: List[str] = []
    _skip_cached = True
    _running = False
    _last_result = ""
    _stop_event: Optional[Event] = None

    # ------------------------------------------------------------ 生命周期
    def init_plugin(self, config: Optional[dict] = None) -> None:
        self.stop_service()
        if config:
            self._enabled = bool(config.get("enabled"))
            self._enable_seed = bool(config.get("enable_seed"))
            self._notify = bool(config.get("notify"))
            self._onlyonce = bool(config.get("onlyonce"))
            self._sites = [int(s) for s in (config.get("sites") or [])]
            self._api_key = (config.get("api_key") or "").strip()
            self._downloaders = list(config.get("downloaders") or [])
            self._read_downloaders = list(config.get("read_downloaders") or [])
            self._cron = config.get("cron")
            self._tag = (config.get("tag") or "cross-seed").strip()
            self._extra_tags = config.get("extra_tags") or ""
            self._inherit_tags = bool(config.get("inherit_tags"))
            self._retry_first = bool(config.get("retry_first"))
            self._skip_check = bool(config.get("skip_check"))
            # 站点级「已辅种」缓存开关，历史配置里没有这一项时默认打开
            self._skip_cached = (True if config.get("skip_cached") is None
                                 else bool(config.get("skip_cached")))
            self._fail_fallback = bool(config.get("fail_fallback"))
            try:
                self._hourly_limit = int(config.get("hourly_limit") or 0)
            except Exception:
                self._hourly_limit = 0
            try:
                self._max_search = min(300, max(1, int(config.get("max_search") or 120)))
            except Exception:
                self._max_search = 120
            raw_daily = config.get("site_daily_limit")
            if raw_daily is None or str(raw_daily).strip() == "":
                self._site_daily_limit = 20
            else:
                try:
                    self._site_daily_limit = max(0, int(raw_daily))
                except Exception:
                    self._site_daily_limit = 20
            raw_interval = config.get("site_interval")
            if raw_interval is None or str(raw_interval).strip() == "":
                self._site_interval = 5
            else:
                try:
                    self._site_interval = max(0, int(raw_interval))
                except Exception:
                    self._site_interval = 5
            # IYUU 实现里超过 30 秒的间隔不真 sleep，而是拆到下一轮；这里统一按 30 秒封顶
            if self._site_interval > 30:
                self._site_interval = 30
            raw_runs = config.get("daily_run_limit")
            if raw_runs is None or str(raw_runs).strip() == "":
                self._daily_run_limit = 2
            else:
                try:
                    self._daily_run_limit = max(0, int(raw_runs))
                except Exception:
                    self._daily_run_limit = 2
            try:
                self._fail_retry_limit = max(0, int(config.get("fail_retry_limit")))
            except Exception:
                self._fail_retry_limit = 1
            raw_ex = config.get("exclude_keywords")
            if isinstance(raw_ex, list):
                self._exclude_keywords = [str(x).strip() for x in raw_ex if str(x).strip()]
            else:
                self._exclude_keywords = [x.strip() for x in str(raw_ex or "").replace("，", ",").split(",")
                                         if x.strip()]
        self._stop_event = Event()

        if not self._enabled or not self._enable_seed:
            return
        if self._onlyonce:
            self._scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
            self._scheduler.add_job(self.__run_job, "date",
                                    run_date=datetime.now() + timedelta(seconds=3))
            self._scheduler.start()
            self._onlyonce = False
            self.update_config(self.__config())
            return
        if self._cron:
            try:
                self._scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
                self._scheduler.add_job(self.__run_job, CronTrigger.from_crontab(self._cron))
                self._scheduler.start()
                logger.info(f"站点保种组：已按 {self._cron} 定时运行")
            except Exception as err:
                logger.error(f"站点保种组：定时任务启动失败 {err}")

    def get_state(self) -> bool:
        return bool(self._enabled and self._enable_seed)

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return [{
            "cmd": "/ptseedgroup",
            "event": "PtSeedGroupRun",
            "desc": "立即执行一次站点保种",
            "category": "站点保种组",
            "data": {},
        }]

    def get_api(self) -> List[Dict[str, Any]]:
        return [{
            "path": "/run",
            "endpoint": self.__api_run,
            "methods": ["GET"],
            "summary": "立即执行一次",
            "description": "手动触发一轮保种扫描",
        }, {
            "path": "/diag",
            "endpoint": self.__api_diag,
            "methods": ["GET"],
            "summary": "只读诊断：统计搜索/下载/指纹各环节",
            "description": "不注入种子，仅复现匹配链路并返回跳过原因计数",
        }]

    def __api_run(self) -> Dict[str, Any]:
        self.__run_job(manual=True)
        return {"success": True, "message": self._last_result or "已触发"}

    def __api_diag(self) -> Dict[str, Any]:
        try:
            return self.__diag()
        except Exception as err:
            import traceback
            return {"success": False, "error": str(err), "trace": traceback.format_exc()}

    def __diag(self) -> Dict[str, Any]:
        """只读诊断：复现 搜索→大小→下载→解析→hash→指纹 全链路，不注入。"""
        import requests as _rq
        report: Dict[str, Any] = {
            "success": True,
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "config": {
                "sites": self._sites,
                "downloaders": self._downloaders,
                "max_search": self._max_search,
                "site_daily_limit": self._site_daily_limit,
                "site_interval": self._site_interval,
                "daily_run_limit": self._daily_run_limit,
                "fail_retry_limit": self._fail_retry_limit,
                "exclude_keywords": self._exclude_keywords,
                "skip_check": self._skip_check,
            },
        }
        by_sig, by_size, by_hash, samples = self.__local_index()
        report["local"] = {"sig": len(by_sig), "size_sig": len(by_size),
                          "hash": len(by_hash), "samples": len(samples)}
        sites = self.__build_sites()
        report["built_sites"] = [
            {"id": s.get("id"), "name": s.get("name"),
             "cookie": bool(s.get("cookie")), "apikey": bool(s.get("apikey")),
             "ua": bool(s.get("ua")), "proxy": s.get("proxy")}
            for s in sites
        ]
        picks = self.__pick_samples(samples, 3, persist=False)
        report["picks"] = [
            {"dl": s.get("downloader"), "hash": str(s.get("hash"))[:12],
             "size": int(s.get("size") or 0), "files": s.get("file_count"),
             "kw": self.__keyword_of(s.get("title")),
             "title": s.get("title", "")[:120]}
            for s in picks
        ]
        if IndexerModule is None:
            report["fatal"] = "IndexerModule 不可用"
            return report
        ix = IndexerModule()
        site_reports = []
        for site in sites:
            name = site.get("name")
            sr: Dict[str, Any] = {"site": name, "keywords": [], "counters": {}, "details": []}
            c = {"search": 0, "results": 0, "no_enclosure": 0, "size_skip": 0,
                 "fetch_fail": 0, "parse_fail": 0, "hash_exists": 0,
                 "sig_miss": 0, "hit": 0}
            for sample in picks:
                kw = self.__keyword_of(sample.get("title"))
                if not kw:
                    continue
                sr["keywords"].append(kw)
                try:
                    results = ix.search_torrents(site=site, keyword=kw) or []
                except Exception as err:
                    sr.setdefault("search_error", []).append(f"{kw}: {err!r}")
                    continue
                c["search"] += 1
                for tor in results:
                    c["results"] += 1
                    if len(sr["details"]) < 15 and c["results"] <= 15:
                        try:
                            attrs = list(getattr(tor, "__dict__", {}).keys())[:25]
                        except Exception:
                            attrs = []
                        sr["details"].append({
                            "stage": "result",
                            "type": type(tor).__name__,
                            "title": str(getattr(tor, "title", None))[:90],
                            "size": getattr(tor, "size", None),
                            "enclosure": str(getattr(tor, "enclosure", None))[:140],
                            "attrs": attrs,
                        })
                    enc = getattr(tor, "enclosure", None)
                    if not enc:
                        c["no_enclosure"] += 1
                        continue
                    size = float(getattr(tor, "size", 0) or 0)
                    base = float(sample.get("size") or 0)
                    if size and base and abs(size - base) / max(base, 1) > 0.02:
                        c["size_skip"] += 1
                        if len(sr["details"]) < 30:
                            sr["details"].append({
                                "stage": "size_skip",
                                "title": str(getattr(tor, "title", None))[:90],
                                "remote_size": int(size), "local_size": int(base),
                                "diff_pct": round(abs(size - base) / max(base, 1) * 100, 1),
                            })
                        continue
                    status, clen, head, err, data, via = None, 0, b"", None, None, None
                    # 优先官方下载链（换票描述符/代理/确认页）
                    try:
                        data = self.__download_candidate(tor, site)
                        if data:
                            via = "download_chain"
                    except Exception as e:
                        err = repr(e)
                    if not data:
                        headers = {"User-Agent": site.get("ua") or DEFAULT_UA}
                        if site.get("cookie"):
                            headers["Cookie"] = site["cookie"]
                        try:
                            resp = _rq.get(enc, headers=headers, timeout=20, verify=False)
                            status = resp.status_code
                            clen = len(resp.content)
                            head = resp.content[:1]
                            if status == 200 and head == b"d":
                                data = resp.content
                                via = "requests"
                        except Exception as e:
                            err = repr(e)
                    if not data:
                        c["fetch_fail"] += 1
                        if len(sr["details"]) < 40:
                            sr["details"].append({
                                "stage": "fetch_fail",
                                "title": str(getattr(tor, "title", None))[:90],
                                "enc": str(enc)[:160], "status": status,
                                "clen": clen, "head": head.decode("latin1", "ignore"),
                                "err": err,
                            })
                        continue
                    if via:
                        sr["details"].append({"stage": "fetch_ok", "via": via,
                                             "title": str(getattr(tor, "title", None))[:90],
                                             "len": len(data)})
                    meta = _meta_from_bytes(data)
                    if not meta:
                        c["parse_fail"] += 1
                        continue
                    if meta["info_hash"] in by_hash:
                        c["hash_exists"] += 1
                        continue
                    hit = by_sig.get(meta["signature"])
                    match_kind = "路径+大小"
                    if not hit:
                        hit = by_size.get(meta.get("size_signature"))
                        match_kind = "仅大小清单"
                    if not hit:
                        c["sig_miss"] += 1
                        if len(sr["details"]) < 50:
                            sr["details"].append({
                                "stage": "sig_miss",
                                "title": str(getattr(tor, "title", None))[:90],
                                "remote_size": meta["total_size"],
                                "files": len(meta["files"]),
                                "sig": meta["signature"][:12],
                            })
                        continue
                    c["hit"] += 1
                    if match_kind == "仅大小清单":
                        c["size_sig_hit"] = c.get("size_sig_hit", 0) + 1
                    sr["details"].append({
                        "stage": "HIT",
                        "match": match_kind,
                        "title": str(getattr(tor, "title", None))[:110],
                        "downloader": hit.get("downloader"),
                        "local_title": str(hit.get("title", ""))[:110],
                    })
            sr["counters"] = c
            site_reports.append(sr)
        report["sites"] = site_reports
        return report

    def stop_service(self) -> None:
        try:
            if self._scheduler:
                self._scheduler.remove_all_jobs()
                if self._scheduler.running:
                    self._scheduler.shutdown()
                self._scheduler = None
        except Exception as err:
            logger.error(f"站点保种组：停止调度失败 {err}")
        if self._stop_event:
            self._stop_event.set()

    # ------------------------------------------------------------ 配置页
    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        try:
            site_items = [{"title": s.name, "value": s.id} for s in SiteOper().list_order_by_pri()]
        except Exception as err:
            logger.error(f"站点保种组：读取站点失败 {err}")
            site_items = []
        try:
            dl_items = [{"title": nm, "value": nm} for nm, svc in _dl_services() if svc is not None]
        except Exception as err:
            logger.error(f"站点保种组：读取下载器失败 {err}")
            dl_items = []

        def row(*cols):
            return {"component": "VRow", "content": list(cols)}

        def col(md, *content):
            return {
                "component": "VCol",
                "props": {"cols": 12, "md": md},
                "content": list(content),
            }

        def switch(model, label):
            return {"component": "VSwitch", "props": {"model": model, "label": label}}

        def alert(text, type_="info"):
            return {
                "component": "VAlert",
                "props": {"type": type_, "variant": "tonal", "text": text},
            }

        def section(title):
            return {
                "component": "VAlert",
                "props": {"type": "info", "variant": "tonal", "title": title},
            }

        form = [
            {
                "component": "VForm",
                "content": [
                    row(
                        col(12, switch("enabled", "启用插件（总开关）")),
                        col(12, switch("enable_seed", "启用辅种（功能一）")),
                        col(12, switch("notify", "任务结果通知")),
                        col(12, switch("onlyonce", "立即运行一次")),
                    ),
                    alert("本插件只做辅种：把 MP 站点管理里的站，和本地已有的种子按文件清单指纹比对，"
                          "命中的拉回指定下载器一起做种。总开关关闭后整条链路不跑。"),
                    section("① 站点（取自 MP 站点管理）"),
                    row(
                        col(12, {
                            "component": "VSelect",
                            "props": {
                                "chips": True, "multiple": True, "model": "sites",
                                "label": "MP 站点管理里的站点（可多选）",
                                "items": site_items,
                            },
                        }),
                        col(12, {
                            "component": "VTextField",
                            "props": {
                                "model": "api_key", "type": "password",
                                "label": "API Key（可选，手填覆盖站点管理里的令牌）",
                                "placeholder": "留空则用站点管理里保存的 apikey/token",
                            },
                        }),
                    ),
                    section("② 下载器（取自 MP 设置 → 下载器）"),
                    row(
                        col(12, {
                            "component": "VSelect",
                            "props": {
                                "chips": True, "multiple": True, "model": "downloaders",
                                "label": "辅种目标下载器（可多选）",
                                "items": dl_items,
                            },
                        }),
                        col(12, {
                            "component": "VSelect",
                            "props": {
                                "chips": True, "multiple": True, "clearable": True,
                                "model": "read_downloaders",
                                "label": "读取下载器（建本地索引用，可多选；留空 = 同上）",
                                "items": dl_items,
                            },
                        }),
                        col(12, alert("读取下载器决定「拿哪些下载器里已完成的种子当本地素材」，"
                                      "辅种目标下载器决定「新种子注入到哪」。两者可以不同，"
                                      "例如读取 9092 的种子、注入 9091 一起做种；读取列表留空时"
                                      "等同于只读辅种目标下载器（默认行为）。")),
                    ),
                    section("③ 辅种行为"),
                    row(
                        col(6, {
                            "component": "VTextField",
                            "props": {"model": "cron", "label": "执行周期（cron，5 段）",
                                      "placeholder": "如 7 5 * * *"},
                        }),
                        col(6, {
                            "component": "VTextField",
                            "props": {"model": "hourly_limit", "label": "每小时上限（0 = 不限）",
                                      "placeholder": "0"},
                        }),
                    ),
                    row(
                        col(12, alert("执行周期要错峰：IYUU 官方文档明确 :00 / :05 / :10 / :15 / :20 / :25 / :30 "
                                      "这些分钟用的人最多，经常连不上 API 服务器，还会被判「辅种太频繁」；"
                                      "建议放到凌晨或清晨的非整五分钟（例：7 5 * * *）。"
                                      "辅种任务一天最多跑一次即可，不要设成每小时。", "warning")),
                    ),
                    row(
                        col(6, {
                            "component": "VTextField",
                            "props": {"model": "tag", "label": "辅种标签", "placeholder": "cross-seed"},
                        }),
                        col(6, {
                            "component": "VTextField",
                            "props": {"model": "extra_tags", "label": "额外标签（逗号分隔）",
                                      "placeholder": "可选"},
                        }),
                    ),
                    row(
                        col(6, switch("inherit_tags", "继承原种子标签")),
                        col(6, switch("retry_first", "失败下轮先重试")),
                    ),
                    row(
                        col(6, switch("skip_check", "辅种：跳过校验")),
                        col(6, switch("fail_fallback", "校验失败降级为跳过校验重试")),
                    ),
                    row(
                        col(6, switch("skip_cached", "站点已辅种就不再搜（省搜索请求）")),
                        col(6, alert("打开后：某条种子已在某站辅种成功过，之后不再向该站搜这条种子"
                                     "（缓存 180 天，每站最多记 8000 条）；关闭则恢复每次都搜。"
                                     "插件页表格里这类站点会标成「已辅种跳过」。", "info")),
                    ),
                    row(
                        col(3, {
                            "component": "VTextField",
                            "props": {"model": "max_search", "label": "每轮取样条数",
                                      "placeholder": "120",
                                      "persistent-hint": True,
                                      "hint": "只决定每轮拿多少条本地种子去各站搜，可调大，上限 300（建议 200~300）；它不改变每站每天上限，一条样本也不会在同站搜多次"},
                        }),
                        col(3, {
                            "component": "VTextField",
                            "props": {"model": "site_daily_limit",
                                      "label": "每站每天辅种上限（默认 20，0 = 不限）",
                                      "placeholder": "建议 10~30",
                                      "persistent-hint": True,
                                      "hint": "强烈不建议调高：IYUU 官方默认 20，调大易被判辅种过频、触发站点风控，账号异常自负。若多天辅种数为 0，请先看报告里的关键词与站点报错，不要靠调高本项解决"},
                        }),
                        col(3, {
                            "component": "VTextField",
                            "props": {"model": "site_interval",
                                      "label": "同站辅种间隔（秒，默认 5，最大 30）",
                                      "placeholder": "5"},
                        }),
                        col(3, {
                            "component": "VTextField",
                            "props": {"model": "daily_run_limit",
                                      "label": "每天最多运行轮数（默认 2，0 = 不限）",
                                      "placeholder": "1"},
                        }),
                    ),
                    row(
                        col(3, {
                            "component": "VTextField",
                            "props": {"model": "fail_retry_limit",
                                      "label": "失败重试次数上限（默认 1，0 = 不重试）",
                                      "placeholder": "1"},
                        }),
                        col(9, {
                            "component": "VTextField",
                            "props": {"model": "exclude_keywords",
                                      "label": "排除关键字（逗号分隔，标题命中就不辅种）",
                                      "placeholder": "sample,花絮,字幕,特典"},
                        }),
                    ),
                    row(
                        col(12, alert("「每轮取样条数」= 每轮从本地库里抽多少条种子去搜，每条会在勾选的"
                                     "每个站点各搜一次（实际请求数 ≈ 取样条数 × 站点数），并按各站剩余"
                                     "额度自动收缩。「每站每天辅种上限」按站点分别计数，用滚动 24 小时"
                                     "窗口统计（不是零点清零），成功和失败都计一次额度，用完该站当轮直接"
                                     "跳过、下个周期自动恢复。「同站辅种间隔」= 同一站点两次注入之间至少间隔"
                                     "的秒数。「每天最多运行轮数」只约束定时任务，手动「运行一次」不受限。"
                                     "「失败重试次数上限」= 同一条失败后最多再重试几次，超了就不再试。"
                                     "匹配只认文件清单（相对路径+字节数）完全一致；注入后正常添加并自动"
                                     "校验，停止态自动兜底启动，兼容 qB 4.x/5.1/5.3 与 Tr 3.x/4.x。"
                                     "「排除关键字」同时过滤本地样本与站点候选标题（如 sample、花絮、"
                                     "字幕包），避免低质小种子被辅种。每轮还会比对站点服务器时间，"
                                     "偏差超过 5 分钟会在通知里给出校时告警。")),
                    ),
                    row(
                        col(12, alert("每站每天辅种上限强烈建议不要调高（IYUU 官方默认值就是每站每天 20 个）："
                                      "默认 20，建议 10~30，单站单日新增不要超过 50，别填几百上千。"
                                      "IYUU 官方文档同样警告「擅自调大辅种数量可能导致站点账号异常」，"
                                      "并且它自己统计额度时把失败也计入——因为每注入一个种子都会在站上"
                                      "多一条做种记录、多一次站点搜索请求，一天在同站批量新增几百条很容易"
                                      "被站方风控判为异常刷量（轻则限制搜索，重则封号）。想多辅就把上限调小、"
                                      "拉长天数慢慢积累，或分散到多个站点，而不是把单站上限设大。"
                                      "0 = 不限，仅在你确知该站不限制时才用。", "warning")),
                    ),
                    row(
                        col(12, alert("「辅种：跳过校验」不建议打开：IYUU 官方明确说明「不建议自己手动跳校验，"
                                      "因跳校验被 ban 号与 IYUU 无关」，跳过的坏种会被站方判定为作弊。"
                                      "默认关闭，仅在明确知道自己在做什么时临时开启。", "warning")),
                    ),
                ],
            }
        ]
        return form, {
            "enabled": self._enabled,
            "enable_seed": self._enable_seed,
            "notify": self._notify,
            "onlyonce": False,
            "sites": self._sites,
            "api_key": self._api_key,
            "downloaders": self._downloaders,
            "read_downloaders": self._read_downloaders,
            "cron": self._cron,
            "hourly_limit": self._hourly_limit,
            "tag": self._tag,
            "extra_tags": self._extra_tags,
            "inherit_tags": self._inherit_tags,
            "retry_first": self._retry_first,
            "skip_check": self._skip_check,
            "fail_fallback": self._fail_fallback,
            "max_search": self._max_search,
            "site_daily_limit": self._site_daily_limit,
            "site_interval": self._site_interval,
            "daily_run_limit": self._daily_run_limit,
            "fail_retry_limit": self._fail_retry_limit,
            "exclude_keywords": ",".join(self._exclude_keywords),
            "skip_cached": self._skip_cached,
        }

    PAGE_STYLE = """
.ptsg-page { display: flex; flex-direction: column; gap: 12px;
  width: 100%; max-width: 100%; min-width: 0; box-sizing: border-box; }
.ptsg-stats { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; }
.ptsg-stat { border: 1px solid rgba(var(--v-theme-on-surface), .08); border-radius: 8px;
  padding: 10px 12px; box-sizing: border-box; }
.ptsg-stat-head { display: flex; align-items: center; gap: 4px; }
.ptsg-stat-label { font-size: .75rem; font-weight: 600; line-height: 1.25; }
.ptsg-stat-num { margin-top: 6px; font-size: 1.15rem; font-weight: 700; line-height: 1.05;
  font-variant-numeric: tabular-nums; display: flex; align-items: baseline; gap: 2px; }
.ptsg-stat-unit { font-size: .7rem; font-weight: 500;
  color: rgba(var(--v-theme-on-surface), .42); }
.ptsg-updated { color: rgba(var(--v-theme-on-surface), .62); font-size: .75rem; line-height: 1.25; }
.ptsg-num-info { color: rgb(var(--v-theme-info)); }
.ptsg-num-success { color: rgb(var(--v-theme-success)); }
.ptsg-num-error { color: rgb(var(--v-theme-error)); }
.ptsg-num-warning { color: rgb(var(--v-theme-warning)); }
.ptsg-num-grey { color: rgba(var(--v-theme-on-surface), .42); }
.ptsg-section-block { display: flex; flex-direction: column; gap: 6px;
  width: 100%; max-width: 100%; min-width: 0; box-sizing: border-box; }
.ptsg-section { display: flex; align-items: center; gap: 8px; }
.ptsg-table-wrap { width: 100%; max-width: 100%; min-width: 0; box-sizing: border-box;
  overflow-x: auto; -webkit-overflow-scrolling: touch; overscroll-behavior-x: contain;
  border: 1px solid rgba(var(--v-theme-on-surface), .08); border-radius: 8px; }
.ptsg-table { min-width: 0; }
.ptsg-table table { width: 100%; min-width: 0; table-layout: fixed; }
.ptsg-table th, .ptsg-table td { vertical-align: middle; }
.ptsg-table th:nth-child(1), .ptsg-table td:nth-child(1) { width: 26%; }
.ptsg-table th:nth-child(2), .ptsg-table td:nth-child(2) { width: 24%; }
.ptsg-table th:nth-child(3), .ptsg-table td:nth-child(3) { width: 50%; }
.ptsg-status-cell { white-space: nowrap; }
.ptsg-site { font-weight: 600; line-height: 1.25; }
.ptsg-result { font-size: .84rem; line-height: 1.45; word-break: break-word;
  overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
@media (max-width: 720px) {
  .ptsg-stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .ptsg-stat { padding: 8px 10px; }
  .ptsg-table { min-width: 560px; }
  .ptsg-table th, .ptsg-table td { padding-left: 6px; padding-right: 6px; }
  .ptsg-result { font-size: .8rem; }
}
"""

    # 状态优先级：数字越小越靠前，一眼先看到没成功的
    STATUS_META = {
        "fail": {"label": "辅种失败", "color": "error", "icon": "mdi-close-circle", "rank": 0},
        "unreachable": {"label": "站点不通", "color": "deep-orange",
                        "icon": "mdi-lan-disconnect", "rank": 1},
        "partial": {"label": "中途掉线", "color": "warning",
                    "icon": "mdi-alert-decagram", "rank": 2},
        "success": {"label": "辅种成功", "color": "success", "icon": "mdi-check-circle", "rank": 3},
        "idle": {"label": "无候选", "color": "grey",
                 "icon": "mdi-minus-circle-outline", "rank": 4},
        "capped": {"label": "已达上限", "color": "grey", "icon": "mdi-timer-sand", "rank": 5},
        "cached": {"label": "已辅种跳过", "color": "grey", "icon": "mdi-history", "rank": 6},
    }

    def get_page(self) -> List[dict]:
        """插件详情页：顶部四个数字卡 + 站点｜状态｜结果 彩色表格。"""
        last = self.get_data("last_run") or {}
        rows = list(last.get("rows") or [])
        if not rows:
            history = self.get_data("history") or []
            if not history:
                return [{"component": "VAlert", "props": {"type": "info", "variant": "tonal",
                                                          "text": "暂无运行记录"}}]
            return [{"component": "style", "text": self.PAGE_STYLE},
                    {"component": "div", "props": {"class": "ptsg-page"}, "content": [
                        {"component": "VAlert",
                         "props": {"type": "info", "variant": "tonal",
                                   "text": str(history[-1].get("text") or "")}}]}]
        summary = last.get("summary") or {}
        counts: Dict[str, int] = {}
        for row in rows:
            key = str(row.get("status") or "idle")
            counts[key] = counts.get(key, 0) + 1
        # 四个数字卡与表格同口径，均按「站数」统计，避免与表格行数对不上
        metrics = [
            ("辅种成功", counts.get("success", 0), "success", "mdi-check-circle"),
            ("辅种失败", counts.get("fail", 0), "error", "mdi-alert-circle-outline"),
            ("站点不通", counts.get("unreachable", 0) + counts.get("partial", 0),
             "warning", "mdi-lan-disconnect"),
            ("已辅种跳过", counts.get("cached", 0), "grey", "mdi-history"),
        ]
        body: List[dict] = [{"component": "div", "props": {"class": "ptsg-stats"},
                             "content": [self.__stat(*m) for m in metrics]}]
        if last.get("time"):
            detail = [f"搜索 {summary.get('searched', 0)} 次",
                      f"命中 {summary.get('matched', 0)}",
                      f"注入成功 {summary.get('injected', 0)} 条"]
            if summary.get("cached_skip"):
                detail.append(f"跳过重复搜索 {summary.get('cached_skip')} 次")
            if counts.get("idle") or counts.get("capped"):
                detail.append(f"未搜索/已达上限 {counts.get('idle', 0) + counts.get('capped', 0)} 站")
            body.append({"component": "div", "props": {"class": "ptsg-updated"},
                         "text": (f"最近一轮 {last.get('time')} 开始 → "
                                  f"{last.get('finished') or '未结束'} 结束"
                                  f"（{' · '.join(detail)}）")})
        rows.sort(key=lambda r: (
            self.STATUS_META.get(str(r.get("status")),
                                 self.STATUS_META["idle"])["rank"], str(r.get("site") or "")))
        table_rows = []
        for row in rows:
            meta = self.STATUS_META.get(str(row.get("status")), self.STATUS_META["idle"])
            table_rows.append({"component": "tr", "content": [
                {"component": "td", "content": [
                    {"component": "div", "props": {"class": "ptsg-site"},
                     "text": str(row.get("site") or "未知站点")}]},
                {"component": "td", "props": {"class": "ptsg-status-cell"}, "content": [
                    {"component": "VChip",
                     "props": {"size": "small", "variant": "tonal", "color": meta["color"],
                               "prepend-icon": meta["icon"]},
                     "text": str(row.get("label") or meta["label"])}]},
                {"component": "td", "props": {"class": "ptsg-result"},
                 "text": str(row.get("result") or "—")},
            ]})
        table = {"component": "div", "props": {"class": "ptsg-table-wrap"}, "content": [
            {"component": "VTable",
             "props": {"density": "compact", "hover": True, "class": "ptsg-table"},
             "content": [
                 {"component": "thead", "content": [
                     {"component": "tr", "content": [
                         {"component": "th", "text": "站点"},
                         {"component": "th", "text": "状态"},
                         {"component": "th", "text": "结果"}]}]},
                 {"component": "tbody", "content": table_rows}]}]}
        body.append({"component": "div", "props": {"class": "ptsg-section-block"}, "content": [
            {"component": "div", "props": {"class": "ptsg-section"}, "content": [
                {"component": "VChip",
                 "props": {"size": "small", "variant": "tonal", "color": "primary",
                           "prepend-icon": "mdi-seed"},
                 "text": f"本轮站点明细（{len(rows)}）"}]},
            table]})
        return [{"component": "style", "text": self.PAGE_STYLE},
                {"component": "div", "props": {"class": "ptsg-page"}, "content": body}]

    @staticmethod
    def __stat(label: str, value: Any, color: str, icon: str) -> Dict[str, Any]:
        """顶部摘要卡：数字为 0 时转灰，避免一片彩色。"""
        tone = color if value else "grey"
        return {"component": "div", "props": {"class": "ptsg-stat"}, "content": [
            {"component": "div", "props": {"class": "ptsg-stat-head"}, "content": [
                {"component": "VIcon", "props": {"size": "x-small", "color": tone}, "text": icon},
                {"component": "span", "props": {"class": "ptsg-stat-label"}, "text": label}]},
            {"component": "div", "props": {"class": "ptsg-stat-num ptsg-num-" + tone},
             "content": [{"component": "span", "text": str(value)},
                         {"component": "span", "props": {"class": "ptsg-stat-unit"}, "text": "站"}]}]}

    # ---- 站点级「已辅种」缓存：某条种子在某站辅种过，之后不再向该站搜这条 ----
    CACHE_TTL_DAYS = 180
    CACHE_PER_SITE = 8000

    def __site_cache(self) -> Dict[str, Dict[str, float]]:
        data = self.get_data("site_done") or {}
        return data if isinstance(data, dict) else {}

    def __cache_hit(self, cache: Dict[str, Dict[str, float]], site_name: str,
                    sample_hash: Optional[str]) -> bool:
        if not self._skip_cached or not sample_hash:
            return False
        ts = float((cache.get(site_name) or {}).get(str(sample_hash)) or 0)
        if not ts:
            return False
        return (time.time() - ts) < self.CACHE_TTL_DAYS * 24 * 3600

    def __cache_mark(self, cache: Dict[str, Dict[str, float]], site_name: str,
                     sample_hash: Optional[str]) -> None:
        if not self._skip_cached or not sample_hash:
            return
        bucket = cache.setdefault(site_name, {})
        bucket[str(sample_hash)] = time.time()
        if len(bucket) > self.CACHE_PER_SITE:
            keep = sorted(bucket.items(), key=lambda kv: kv[1])[-self.CACHE_PER_SITE:]
            cache[site_name] = dict(keep)
        if len(cache) > 200:
            for key in sorted(cache.keys())[:-200]:
                cache.pop(key, None)

    def __cache_flush(self, cache: Dict[str, Dict[str, float]]) -> None:
        """存盘前清掉过期项，避免数据无界增长。"""
        if not self._skip_cached:
            return
        limit = self.CACHE_TTL_DAYS * 24 * 3600
        now = time.time()
        cleaned = {}
        for site_name, bucket in cache.items():
            if not isinstance(bucket, dict):
                continue
            alive = {}
            for key, val in bucket.items():
                try:
                    ts = float(val)
                except Exception:
                    continue
                if ts and now - ts < limit:
                    alive[str(key)] = ts
            if alive:
                cleaned[site_name] = alive
        self.save_data("site_done", cleaned)

    # ------------------------------------------------------------ 内部
    def __config(self) -> Dict[str, Any]:
        return {
            "enabled": self._enabled,
            "enable_seed": self._enable_seed,
            "notify": self._notify,
            "onlyonce": False,
            "sites": self._sites,
            "api_key": self._api_key,
            "downloaders": self._downloaders,
            "read_downloaders": self._read_downloaders,
            "cron": self._cron,
            "hourly_limit": self._hourly_limit,
            "tag": self._tag,
            "extra_tags": self._extra_tags,
            "inherit_tags": self._inherit_tags,
            "retry_first": self._retry_first,
            "skip_check": self._skip_check,
            "fail_fallback": self._fail_fallback,
            "max_search": self._max_search,
            "site_daily_limit": self._site_daily_limit,
            "site_interval": self._site_interval,
            "daily_run_limit": self._daily_run_limit,
            "fail_retry_limit": self._fail_retry_limit,
            "exclude_keywords": ",".join(self._exclude_keywords),
            "skip_cached": self._skip_cached,
        }

    def __record(self, level: str, text: str) -> None:
        history = self.get_data("history") or []
        history.append({"time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "type": level, "text": text})
        self.save_data("history", history[-50:])
        self._last_result = text

    def __run_job(self, manual: bool = False) -> None:
        if self._running:
            logger.warn("站点保种组：上一轮未结束，跳过")
            return
        # 每天最多运行轮数（IYUU 官方建议辅种任务一天最多跑一次）；手动触发不受限
        if (not manual and self._daily_run_limit
                and self.__runs_today() >= self._daily_run_limit):
            text = (f"今日已运行 {self.__runs_today()}/{self._daily_run_limit} 轮，"
                    f"按「每天最多运行轮数」跳过本轮（IYUU 建议一天最多一次）")
            logger.info(f"站点保种组：{text}")
            self.__record("info", text)
            return
        self._running = True
        try:
            self.__run()
        except Exception as err:
            logger.error(f"站点保种组：运行异常 {err}")
            self.__record("error", f"运行异常：{err}")
        finally:
            self._running = False

    @staticmethod
    def __site_dict(site) -> Dict[str, Any]:
        if isinstance(site, dict):
            return site
        try:
            return site.model_dump()
        except Exception:
            return dict(getattr(site, "__dict__", {}))

    def __build_sites(self) -> List[Dict[str, Any]]:
        rows = {}
        try:
            for row in SiteOper().list_order_by_pri():
                rows[int(row.id)] = row
        except Exception as err:
            logger.error(f"站点保种组：读取站点表失败 {err}")
        indexers = []
        try:
            indexers = SitesHelper().get_indexers() or []
        except Exception as err:
            logger.error(f"站点保种组：读取站点索引配置失败 {err}")
        by_id = {}
        for ix in indexers:
            try:
                by_id[int(ix.get("id"))] = ix
            except Exception:
                continue
        sites = []
        for sid in self._sites:
            try:
                key = int(sid)
            except Exception:
                continue
            ix = by_id.get(key)
            if not ix:
                logger.warning(f"站点保种组：站点 {key} 无索引配置，跳过")
                continue
            data = dict(ix)
            row = rows.get(key)
            if row is not None:
                if getattr(row, "cookie", None):
                    data["cookie"] = row.cookie
                if getattr(row, "apikey", None):
                    data["apikey"] = row.apikey
                if getattr(row, "ua", None):
                    data["ua"] = row.ua
                data["proxy"] = getattr(row, "proxy", data.get("proxy"))
            if self._api_key:
                data["apikey"] = self._api_key
            sites.append(data)
        return sites

    def __hour_bucket(self) -> str:
        return datetime.now().strftime("%Y%m%d%H")

    def __hour_count(self) -> int:
        data = self.get_data("hourly") or {}
        return int(data.get(self.__hour_bucket()) or 0)

    def __hour_incr(self, n: int = 1) -> None:
        data = self.get_data("hourly") or {}
        key = self.__hour_bucket()
        # 只保留最近 24 个桶
        if len(data) > 24:
            keep = sorted(data.keys())[-24:]
            data = {k: data[k] for k in keep}
        data[key] = int(data.get(key) or 0) + n
        self.save_data("hourly", data)

    def __day_key(self) -> str:
        return datetime.now().strftime("%Y%m%d")

    @staticmethod
    def __retry_key(item: Dict[str, Any]) -> str:
        """失败重试队列的去重键：站点 + 标题 + 目标下载器。"""
        return f"{item.get('site')}|{item.get('title')}|{item.get('downloader')}"

    def __excluded(self, text: str) -> bool:
        """命中排除关键字（如 sample、花絮、字幕包）就不参与辅种。"""
        if not self._exclude_keywords:
            return False
        low = str(text or "").lower()
        return any(key.lower() in low for key in self._exclude_keywords)

    def __check_clock(self, sites: List[Dict[str, Any]]) -> str:
        """比对站点服务器 Date 头，偏差 > 5 分钟返回告警（对应 IYUU「时间戳已过期」）。"""
        import email.utils
        targets = []
        for site in sites[:3]:
            dom = site.get("domain") or site.get("url") or site.get("site")
            if not dom:
                continue
            dom = str(dom).strip()
            if not dom:
                continue
            if not dom.startswith("http"):
                dom = "https://" + dom
            targets.append(dom.rstrip("/") + "/")
        if not targets:
            targets = ["https://www.baidu.com/"]
        try:
            import requests as _rq
        except Exception:
            return ""
        for url in targets:
            try:
                resp = _rq.head(url, timeout=8, verify=False, allow_redirects=True)
                date_hdr = resp.headers.get("Date")
                if not date_hdr:
                    continue
                server_ts = email.utils.parsedate_to_datetime(date_hdr).timestamp()
                diff = int(abs(time.time() - server_ts))
                if diff > 300:
                    return (f"本机时间与该站服务器相差 {diff} 秒（服务器 {date_hdr}），"
                            f"请校正 NTP，否则时间戳类报错与校验失败都会增多")
                return ""
            except Exception:
                continue
        return ""

    # ---- 每站配额：对齐 IYUU 的滚动 24 小时窗口（成功与失败都占额度）----
    def __quota_used(self, site_name: str) -> int:
        """某站点最近 24 小时内已用掉的辅种次数（小时桶求和）。"""
        data = self.get_data("quota") or {}
        buckets = data.get(site_name) or {}
        now = time.time()
        total = 0
        for key, cnt in buckets.items():
            try:
                ts = datetime.strptime(key, "%Y%m%d%H").timestamp()
            except Exception:
                continue
            if now - ts < 24 * 3600:
                total += int(cnt or 0)
        return total

    def __quota_incr(self, site_name: str, n: int = 1) -> None:
        """累加某站点当前小时的辅种次数，并清理 48 小时以前的桶。"""
        data = self.get_data("quota") or {}
        key = datetime.now().strftime("%Y%m%d%H")
        buckets = data.get(site_name) or {}
        buckets[key] = int(buckets.get(key) or 0) + n
        now = time.time()
        for k in list(buckets.keys()):
            try:
                ts = datetime.strptime(k, "%Y%m%d%H").timestamp()
            except Exception:
                buckets.pop(k, None)
                continue
            if now - ts > 48 * 3600:
                buckets.pop(k, None)
        data[site_name] = buckets
        # 站点维度最多保留 200 个，避免数据无限膨胀
        if len(data) > 200:
            for k in sorted(data.keys())[:-200]:
                data.pop(k, None)
        self.save_data("quota", data)

    def __quota_snapshot(self) -> Dict[str, int]:
        data = self.get_data("quota") or {}
        return {name: self.__quota_used(name) for name in data.keys()}

    # ---- 每天运行轮数：IYUU 官方建议辅种任务一天最多跑一次 ----
    def __runs_today(self) -> int:
        data = self.get_data("runs") or {}
        return int(data.get(self.__day_key()) or 0)

    def __runs_incr(self) -> None:
        data = self.get_data("runs") or {}
        if len(data) > 7:
            keep = sorted(data.keys())[-7:]
            data = {k: data[k] for k in keep}
        key = self.__day_key()
        data[key] = int(data.get(key) or 0) + 1
        self.save_data("runs", data)

    def __tags_for(self, origin_tags: Optional[str]) -> List[str]:
        tags: List[str] = []
        if self._tag:
            tags.append(self._tag)
        for t in (self._extra_tags or "").split(","):
            t = t.strip()
            if t and t not in tags:
                tags.append(t)
        if self._inherit_tags and origin_tags:
            for t in str(origin_tags).replace(",", " ").split():
                if t not in tags:
                    tags.append(t)
        return tags

    def __local_index(self):
        by_sig: Dict[str, dict] = {}
        by_size: Dict[str, dict] = {}
        by_hash: Dict[str, str] = {}
        samples: List[dict] = []
        seen_samples = set()
        read_names = self._read_downloaders or self._downloaders
        if not read_names:
            return by_sig, by_size, by_hash, samples
        if self._read_downloaders and set(self._read_downloaders) != set(self._downloaders):
            logger.info(f"站点保种组：本地索引读取 {self._read_downloaders}，辅种目标 {self._downloaders}")
        for svc_name, svc in _dl_services(read_names):
            client = getattr(svc, "instance", None)
            if not client:
                continue
            try:
                torrents = client.get_completed_torrents()
            except Exception as err:
                logger.error(f"站点保种组：{svc_name} 读取种子失败 {err}")
                continue
            torrents = torrents or []
            logger.info(f"站点保种组：{svc_name} 已完成种子 {len(torrents)} 个")
            for tor in torrents:
                h = getattr(tor, "hashString", None) or getattr(tor, "hash", None)
                if not h:
                    continue
                by_hash[h] = svc_name
                # 同一 hash 可能同时存在于 9091/9092，样本只保留一份，避免重复搜索
                if h in seen_samples:
                    continue
                seen_samples.add(h)
                title = str(getattr(tor, "name", "") or "")
                save_path = _save_path_of(tor)
                size = float(getattr(tor, "total_size", 0) or getattr(tor, "size_when_done", 0) or 0)
                raw_labels = getattr(tor, "labels", None) or getattr(tor, "tags", None) or []
                labels = raw_labels if isinstance(raw_labels, str) else ",".join(str(x) for x in raw_labels)
                try:
                    files = client.get_files(h) or []
                except Exception as err:
                    logger.debug(f"站点保种组：{svc_name} 读取种子文件失败 {err}")
                    files = []
                pairs = []
                for f in files:
                    p = getattr(f, "name", None) or getattr(f, "path", None)
                    s = getattr(f, "size", None)
                    if p is None or s is None:
                        continue
                    pairs.append((str(p), int(s)))
                target = (svc_name if svc_name in self._downloaders
                          else (self._downloaders[0] if self._downloaders else svc_name))
                item = {"downloader": target, "source": svc_name, "hash": h, "title": title,
                        "size": size, "save_path": save_path,
                        "tags": labels,
                        "file_count": len(pairs)}
                samples.append(item)
                if not pairs:
                    continue
                by_sig.setdefault(_sig_from_files(pairs), item)
                by_size.setdefault(_size_sig_from_files(pairs), item)
        return by_sig, by_size, by_hash, samples

    def __pick_samples(self, samples: List[dict], limit: int, persist: bool = True) -> List[dict]:
        history = self.get_data("searched") or {}
        now = time.time()
        fresh = [s for s in samples
                 if s.get("title") and now - float(history.get(s["hash"]) or 0) > 7 * 24 * 3600]
        # 单文件种子（电影/单集）在各站同压制版本多、文件清单容易完全一致；
        # 多文件合集（整季 Pack）跨站文件结构差异大，优先给单文件样本名额。
        single = [s for s in fresh if int(s.get("file_count") or 0) <= 1]
        multi = [s for s in fresh if int(s.get("file_count") or 0) > 1]
        random.shuffle(single)
        random.shuffle(multi)
        n_single = min(len(single), max(1, int(limit * 0.7)))
        picked = single[:n_single]
        picked += multi[:limit - len(picked)]
        if len(picked) < limit:
            picked += single[n_single:n_single + (limit - len(picked))]
        random.shuffle(picked)
        picked = picked[:limit]
        if persist:
            for s in picked:
                history[s["hash"]] = now
            if len(history) > 50000:
                history = dict(sorted(history.items(), key=lambda kv: kv[1])[-50000:])
            self.save_data("searched", history)
        return picked

    def __fetch_torrent(self, url: str, site: dict, referer: Optional[str] = None) -> Optional[bytes]:
        headers = {"User-Agent": site.get("ua") or DEFAULT_UA}
        cookie = site.get("cookie")
        if cookie:
            headers["Cookie"] = cookie
        if referer:
            headers["Referer"] = referer
        proxies = None
        if site.get("proxy"):
            try:
                from app.application.configuration import get_chain_runtime_config_snapshot
                proxies = getattr(get_chain_runtime_config_snapshot(), "proxy", None)
            except Exception:
                proxies = None
        try:
            res = requests.get(url, headers=headers, timeout=30, verify=False, proxies=proxies)
            if res.status_code == 200 and res.content[:1] == b"d":
                return res.content
            logger.debug(f"站点保种组：直链下载失败 {url[:120]} status={res.status_code} "
                         f"len={len(res.content)} head={res.content[:1]!r}")
        except Exception as err:
            logger.debug(f"站点保种组：下载种子异常 {url[:120]} -> {err}")
        return None

    def __download_candidate(self, tor, site: dict) -> Optional[bytes]:
        """
        下载搜索候选的 .torrent：
        1) 优先走 MP 官方下载链，支持可乐PT 等站点的 base64 换票描述符、
           站点代理、首次下载确认页、临时签名链接；
        2) 失败再回退到带 cookie/代理/Referer 的普通 requests 直链。
        """
        enclosure = getattr(tor, "enclosure", None)
        if not enclosure:
            return None
        # 1) 官方下载链（TorrentInfo 已带 site_cookie/site_ua/site_proxy）
        try:
            from app.chain.download import DownloadChain
            chain = DownloadChain()
            result = chain._get_torrent_content(tor, retry=False)
            if result:
                content = result[0]
                if isinstance(content, bytes) and content[:1] == b"d":
                    return content
                if isinstance(content, str) and content.startswith("magnet:"):
                    logger.debug("站点保种组：候选仅为磁力链，跳过")
        except Exception as err:
            logger.debug(f"站点保种组：官方下载链异常，回退直链：{err}")
        # 2) 普通直链回退（描述符字符串不能直接 requests）
        if str(enclosure).startswith(("http://", "https://")):
            return self.__fetch_torrent(
                enclosure, site, referer=getattr(tor, "page_url", None))
        return None

    def __search_site(self, indexer, site, name, keyword, quiet=False):
        """跑一次站点搜索。返回 (结果列表, 观察对象, 异常文本)，异常文本为空表示调用没抛错。"""
        obs = None
        try:
            if capture_site_search_observation is not None:
                with capture_site_search_observation() as _obs:
                    results = indexer.search_torrents(site=site, keyword=keyword) or []
                obs = _obs
            else:
                results = indexer.search_torrents(site=site, keyword=keyword) or []
        except Exception as err:
            return [], None, str(err) or err.__class__.__name__
        if not quiet:
            logger.debug(f"站点保种组：[{name}] 「{keyword}」→ {len(results)} 条")
        return list(results), obs, ""

    @staticmethod
    def _title_parts(title: str) -> Dict[str, str]:
        """把种子标题拆成「中文名 / 英文名 / 年份 / 季集」四块，供关键词组装用。"""
        raw = title or ""
        for ch in ("_", ".", "[", "]", "【", "】", "(", ")", "（", "）"):
            raw = raw.replace(ch, " ")
        raw = " ".join(raw.split())
        year = re.search(r"(19|20)\d{2}", raw)
        year_txt = year.group(0) if year else ""
        se = re.search(r"[sS]\d{1,2}([eE]\d{1,3})?", raw)
        se_txt = se.group(0).upper() if se else ""
        cn_tags = ("中字", "简繁", "简中", "繁中", "双语", "中英", "国语", "粤语", "国配",
                   "台配", "字幕", "内嵌", "外挂", "无字", "特效", "合集", "全集")
        cn_parts = []
        for match in re.finditer(r"[\u4e00-\u9fff][\u4e00-\u9fff0-9]{0,20}", raw):
            seg = match.group(0)
            for tag in cn_tags:
                seg = seg.replace(tag, " ")
            seg = " ".join(seg.split())
            if len(seg) >= 2 and seg not in cn_parts:
                cn_parts.append(seg)
        stop = {"2160p", "1080p", "720p", "480p", "1080", "2160", "720", "4k", "8k", "web",
                "webdl", "web-dl", "bluray", "blu-ray", "remux", "hdtv", "complete", "mkv",
                "mp4", "chs", "cht", "edition", "proper", "repack", "internal", "10bit",
                "ma", "hd", "dd", "flac", "lpcm", "opus", "av1", "vp9"}
        stop_sub = ("x264", "x265", "h264", "h265", "hevc", "avc", "dts", "aac", "truehd",
                    "atmos", "remux", "web", "bluray", "blu-ray", "hdtv", "uhd", "ddp",
                    "hdr", "dv", "sdr")
        en_parts = []
        for token in raw.split():
            if re.match(r"^[\u4e00-\u9fff]", token):
                continue
            low = token.lower()
            if low in stop or re.fullmatch(r"(19|20)\d{2}", token):
                continue
            if len(token) <= 1 or re.fullmatch(r"\d{1,4}", token):
                continue
            if any(sub in low for sub in stop_sub):
                continue
            if re.fullmatch(r"\d{1,2}-[A-Za-z0-9]+", token):
                continue
            en_parts.append(token)
        return {"cn": " ".join(cn_parts), "en": " ".join(en_parts[:5]),
                "year": year_txt, "se": se_txt}

    @staticmethod
    def __compose(words: str, year: str, se: str, limit: int) -> str:
        kw = (words or "").strip()
        if not kw:
            return ""
        if year and year not in kw:
            kw = f"{kw} {year}"
        if se and se not in kw.upper():
            kw = f"{kw} {se}"
        return kw.strip()[:limit]

    @classmethod
    def __keyword_of(cls, title: str) -> str:
        """主关键词：中英混合标题优先用英文原名（PT 站内多为英文发布名），纯中文标题才用中文名。"""
        p = cls._title_parts(title)
        if p["en"] and len(p["en"]) >= 3:
            return cls.__compose(p["en"], p["year"], p["se"], 60)
        if p["cn"]:
            return cls.__compose(p["cn"], p["year"], p["se"], 40)
        return (title or "").strip()[:40]

    @classmethod
    def __fallback_keyword_of(cls, title: str) -> str:
        """备用关键词：主词用英文时补中文名（中文站/译名站用），主词是中文时不补（英文站用英文主词已覆盖）。"""
        p = cls._title_parts(title)
        if p["en"] and len(p["en"]) >= 3 and p["cn"]:
            return cls.__compose(p["cn"], p["year"], p["se"], 40)
        return ""

    def __inject(self, hit: dict, data: bytes, origin_tags: Optional[str]) -> bool:
        if _DRY_RUN:
            logger.info(f"站点保种组：试运行命中 {hit.get('title')} @ {hit.get('downloader')}")
            return True
        try:
            services = _dl_services([hit["downloader"]])
            if not services:
                self._last_inject_err = "下载器不存在"
                return False
            client = getattr(services[0][1], "instance", None)
            if not client:
                self._last_inject_err = "下载器不可用"
                return False
            tags = self.__tags_for(origin_tags)
            save_path = hit.get("save_path") or None
            logger.info(f"站点保种组：注入 {hit.get('title')} → {hit['downloader']}，保存路径 {save_path or '下载器默认路径'}")
            # qBittorrent 的 add_torrent 只接受 tag，Transmission 只接受 labels
            try:
                add_params = inspect.signature(client.add_torrent).parameters
            except (TypeError, ValueError):
                add_params = {}
            # 正常添加（不暂停）：让下载器对已存在文件自动校验并开始，
            # 避免“暂停入库 -> recheck -> start”异步竞态导致种子停在 stopped/paused、
            # 手动开始后又被要求重新校验（qB 5.1/5.3 与 Tr 4.x 均有该现象）。
            # is_paused 也按签名探测，兼容更旧的 MP 下载器封装（不支持时用下载器默认行为，通常即开始）。
            add_kwargs: Dict[str, Any] = {}
            if "is_paused" in add_params:
                add_kwargs["is_paused"] = False
            if "tag" in add_params:
                add_kwargs["tag"] = tags or None
            elif "labels" in add_params:
                add_kwargs["labels"] = tags or None
            # 仅 qB 支持跳过校验（旧 skip_checking / qB5.3 seedMode 由 MP 封装映射）；
            # Transmission 无该参数，对已存在文件会自动校验，忽略此选项。
            if self._skip_check and "is_skip_checking" in add_params:
                add_kwargs["is_skip_checking"] = True
            tor = client.add_torrent(content=data, download_dir=save_path, **add_kwargs)
            ok, ret_hash = _parse_add_result(tor)
            if not ok:
                self._last_inject_err = "下载器拒绝添加"
                return False
            # 跨站辅种的 info_hash 与本地原种不同，优先用新种子内容解析出的 hash，
            # 其次用 add 返回值，hit["hash"]（本地种）仅作最后兜底。
            meta = _meta_from_bytes(data) or {}
            info_hash = meta.get("info_hash") or ret_hash or hit.get("hash")
            if not info_hash:
                logger.warning(f"站点保种组：{hit.get('title')} 已添加但无法取得 hash，跳过启动确认")
                return True
            if tags and hasattr(client, "set_torrent_tag"):
                try:
                    client.set_torrent_tag(ids=[info_hash], tags=tags)
                except Exception as err:
                    logger.debug(f"站点保种组：打标签失败 {err}")
            # 添加后状态确认 + 延迟后台兜底，确保离开停止态
            self.__ensure_running(client, info_hash)
            self.__schedule_repair(client, info_hash)
            self.__remember_injected(info_hash, hit.get("downloader"))
            return True
        except Exception as err:
            self._last_inject_err = str(err)[:120]
            logger.error(f"站点保种组：注入失败 {err}")
            return False

    def __ensure_running(self, client: Any, info_hash: str, *, wait: float = 10.0) -> bool:
        """确保种子离开停止态；校验/下载/做种/排队均视为已接管。兼容 qB 4.x/5.1/5.3、Tr 3.x/4.x。"""
        if not info_hash:
            return False

        def _state() -> str:
            return _torrent_state(client, info_hash)

        time.sleep(2)
        state = _state()
        if state and not _is_stopped_state(state):
            return True
        try:
            client.start_torrents([info_hash])
        except Exception as err:
            logger.warning(f"站点保种组：启动种子 {info_hash[:8]} 失败：{err}")
        deadline = time.time() + wait
        while time.time() < deadline:
            time.sleep(1)
            state = _state()
            if state and not _is_stopped_state(state):
                return True
        # 仍停止：多为添加时跳过校验或校验未触发，强制校验后再启动
        state = _state()
        if not state or _is_stopped_state(state):
            try:
                client.recheck_torrents([info_hash])
            except Exception as err:
                logger.warning(f"站点保种组：校验种子 {info_hash[:8]} 失败：{err}")
            try:
                client.start_torrents([info_hash])
            except Exception:
                pass
            deadline = time.time() + wait
            while time.time() < deadline:
                time.sleep(1)
                state = _state()
                if state and not _is_stopped_state(state):
                    return True
        logger.warning(
            f"站点保种组：种子 {info_hash[:8]} 未确认进入运行态（state={state or '未知'}），后台将重试"
        )
        return False

    def __schedule_repair(self, client: Any, info_hash: str) -> None:
        """注入后延迟复查两次，覆盖 qB/Tr 异步校验与启动状态竞争。"""
        def _job():
            for delay in (25, 70):
                time.sleep(delay)
                try:
                    state = _torrent_state(client, info_hash)
                    if _is_stopped_state(state):
                        logger.info(f"站点保种组：后台兜底启动 {info_hash[:8]}（{state}）")
                        self.__ensure_running(client, info_hash, wait=8)
                except Exception as err:
                    logger.debug(f"站点保种组：后台兜底异常 {err}")

        Thread(target=_job, daemon=True, name="ptseed-repair").start()

    def __remember_injected(self, info_hash: str, downloader: Optional[str]) -> None:
        """记录本插件注入的 hash，供后续运行自愈；仅保留 7 天、最多 300 条。"""
        try:
            injected = self.get_data("injected") or {}
            now = int(time.time())
            injected[info_hash] = [downloader or "", now]
            injected = {h: v for h, v in injected.items()
                        if isinstance(v, list) and len(v) > 1 and now - int(v[1]) < 7 * 86400}
            if len(injected) > 300:
                injected = dict(sorted(injected.items(), key=lambda kv: int(kv[1][1]))[-300:])
            self.save_data("injected", injected)
        except Exception as err:
            logger.debug(f"站点保种组：记录注入 hash 失败 {err}")

    def __repair_injected(self) -> None:
        """
        每轮运行前自愈停止态辅种种子，分两层：
        1) 本插件近 24h 注入记录里仍停止的 hash；
        2) 下载器中带本插件标签（默认 cross-seed，用户可改）但处于停止态的历史种子，
           用于修复旧版本/其他用户“辅种后路径正确但全部已停止、手动开始又重新校验”的遗留任务。
        只处理本插件记录或带本插件标签的种子，不触碰无关任务；每个下载器每轮最多处理 50 个。
        """
        try:
            services = _dl_services(self._downloaders or None)
            if not services:
                return
            now = time.time()

            # 1) 注入记录按下载器分组
            injected = self.get_data("injected") or {}
            by_dl: Dict[str, List[str]] = {}
            for h, v in injected.items():
                if not isinstance(v, list) or len(v) < 2:
                    continue
                dl, ts = str(v[0] or ""), float(v[1])
                if now - ts > 24 * 3600:
                    continue
                by_dl.setdefault(dl, []).append(h)

            tag = (self._tag or "").strip()

            for dl_name, svc in services:
                client = getattr(svc, "instance", None)
                if not client:
                    continue
                handled = 0

                # 1a) 本插件注入记录
                for h in by_dl.get(dl_name, [])[:50]:
                    state = _torrent_state(client, h)
                    if _is_stopped_state(state):
                        logger.info(
                            f"站点保种组：自愈注入记录停止态种子 {h[:8]} @ {dl_name}（{state}）"
                        )
                        self.__ensure_running(client, h, wait=8)
                        handled += 1

                # 1b) 按插件标签扫描历史遗留停止种子（解决旧版卡住的任务）
                if not tag or handled >= 50:
                    continue
                try:
                    torrents = None
                    try:
                        torrents, err = client.get_torrents(tags=tag)
                    except TypeError:
                        # 旧版 MP 封装不支持 tags 参数：拉全量后本地按标签过滤
                        torrents, err = client.get_torrents()
                    if err:
                        torrents = None
                    if not torrents:
                        continue
                    for tor in torrents:
                        if handled >= 50:
                            break
                        if isinstance(tor, dict):
                            h = tor.get("hash") or tor.get("hashString")
                            state = str(tor.get("state") or tor.get("status") or "").lower()
                        else:
                            h = getattr(tor, "hashString", None) or getattr(tor, "hash", None)
                            state = str(
                                getattr(tor, "status", None) or getattr(tor, "state", None) or ""
                            ).lower()
                        if not h or not _is_stopped_state(state):
                            continue
                        # 双保险：封装未按标签过滤时，本地再校验一次
                        if tag and tag not in _torrent_tags(tor):
                            continue
                        logger.info(
                            f"站点保种组：自愈标签[{tag}]停止态种子 {str(h)[:8]} @ {dl_name}（{state}）"
                        )
                        self.__ensure_running(client, str(h), wait=8)
                        handled += 1
                except Exception as err:
                    logger.debug(f"站点保种组：标签自愈跳过 {dl_name}：{err}")
        except Exception as err:
            logger.debug(f"站点保种组：注入自愈跳过 {err}")

    @staticmethod
    def __is_auth_error(msg: str) -> bool:
        """鉴权类错误（API Key / Cookie / 401、403）：不重试，第一次就整站熔断。"""
        low = (msg or "").lower()
        keys = ("api key", "apikey", "illegal api", "unauthorized", "forbidden",
                "401", "403", "cookie", "login fail", "not logged", "登录失败", "未登录", "未登录站点")
        return any(k in low for k in keys)

    @staticmethod
    def __site_fail_reason(errors: List[str], fallback: str) -> str:
        """把站点失败原因翻译成人话，便于在报告里直接给出处理建议。"""
        last = (errors[-1] if errors else "").strip()
        low = last.lower()
        if "api key" in low or "apikey" in low:
            return "站点 API Key 未配置或无效（Illegal api key），需在 MP 站点管理补 Key"
        if "cookie" in low or "login" in low or "未登录" in last:
            return "站点 Cookie 失效或未登录，需更新 Cookie"
        if last:
            return f"{fallback}，末次错误：{last[:100]}"
        return f"{fallback}（MP 只记 WARNING 未返回数据，多为 API Key/权限问题）"

    def __load_checkpoint(self) -> Dict[str, Any]:
        """读取上一轮被中断后留下的断点（12 小时内且未标记完成才续跑）。"""
        try:
            ck = self.get_data("run_checkpoint") or {}
        except Exception as err:
            logger.warn(f"站点保种组：断点读取失败 {err}")
            return {}
        if not isinstance(ck, dict) or ck.get("finished"):
            return {}
        try:
            ts = float(ck.get("ts") or 0)
        except Exception:
            ts = 0
        if not ts or time.time() - ts > 12 * 3600:
            return {}
        return ck

    def __save_checkpoint(self, payload: Dict[str, Any]) -> None:
        """每站结束即落盘，进程被 SIGKILL 也能保住已完成站点的统计。"""
        try:
            data = dict(payload or {})
            data["ts"] = float(data.get("ts") or time.time())
            data["finished"] = False
            self.save_data("run_checkpoint", data)
        except Exception as err:
            logger.warn(f"站点保种组：断点写入失败 {err}")

    def __run(self) -> None:
        run_started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if not self._sites:
            logger.warn("站点保种组：未选择站点")
            return
        if not self._downloaders:
            logger.warn("站点保种组：未选择下载器")
            return
        # 先自愈上一轮注入后停在停止态的种子（仅本插件记录过的 hash）
        self.__repair_injected()
        if IndexerModule is None:
            self.__record("error", "站点搜索模块不可用")
            return
        try:
            indexer = IndexerModule()
        except Exception as err:
            self.__record("error", f"初始化站点搜索失败：{err}")
            return

        by_sig, by_size, by_hash, samples = self.__local_index()
        logger.info(f"站点保种组：本地指纹 {len(by_sig)}，种子 {len(by_hash)}")
        if not by_sig:
            self.__record("warning", "本地索引为空，检查下载器与文件清单权限")
            return
        if self._exclude_keywords:
            before = len(samples)
            samples = [s for s in samples if not self.__excluded(s.get("title"))]
            if len(samples) != before:
                logger.info(f"站点保种组：排除关键字过滤掉 {before - len(samples)} 条本地样本")

        sites = self.__build_sites()
        if not sites:
            self.__record("warning", "所选站点不在站点管理里")
            return
        # 校时：宿主机时间不准会让站点时间戳校验失败（IYUU 同源问题）
        # 断点续跑：上一轮被 MP 重启/在线更新强杀时，已完成站点与统计落在这里
        ck = self.__load_checkpoint()
        ck_done = ck.get("done") or {}
        resume_note = ""
        clock_warn = self.__check_clock(sites)
        if clock_warn:
            logger.warn(f"站点保种组：{clock_warn}")

        # 站点不通由「运行中熔断」判定：MP 的 Indexer 遇到站点错误常常只记 WARNING 并返回空列表，
        # 不抛异常，所以不能靠开跑前的一次试探拦下来（像 Illegal api key 就是这样漏过去的）
        unreachable: Dict[str, str] = {}


        # 每站配额：滚动 24 小时窗口统计（对齐 IYUU：成功与失败都占额度）
        quota_used, remaining = {}, {}
        for site in sites:
            nm = site.get("name")
            quota_used[nm] = self.__quota_used(nm)
            remaining[nm] = (max(0, self._site_daily_limit - quota_used[nm])
                             if self._site_daily_limit else 999999)
        if self._site_daily_limit and not any(remaining.values()):
            text = (f"所有站点近 24 小时均已达到每站 {self._site_daily_limit} 个上限，"
                    f"本轮不发起搜索，等下个周期再跑")
            logger.info(f"站点保种组：{text}")
            self.__record("info", text)
            return

        budget = min(self._max_search, max(1, sum(remaining.values())))
        picks = self.__pick_samples(samples, budget)
        # 失败重试队列：同一条最多尝试「1 + fail_retry_limit」次，超了就不再重试
        retry_items = []
        if self._retry_first:
            for item in (self.get_data("retry") or []):
                if int(item.get("retry") or 0) >= self._fail_retry_limit:
                    continue
                it = dict(item)
                it["__is_retry"] = True
                retry_items.append(it)
        else:
            self.save_data("retry", [])
        picks = retry_items + picks
        if not picks:
            logger.info("站点保种组：本轮无需搜索")
            return
        # 真正开始搜索才记一轮，空跑不消耗「每天最多运行轮数」；续跑不重复计数
        if not ck_done:
            self.__runs_incr()
        site_last_inject = {}
        retry_ok_keys, retry_fail_keys = set(), set()

        matched, injected, failed, searched = [], [], [], 0
        by_site_dl = {}
        fail_sites = []
        capped_sites = []
        site_rows: List[dict] = []
        site_cache = self.__site_cache()
        cached_skip = 0
        stats = {"results": 0, "no_enclosure": 0, "size_skip": 0, "download_fail": 0,
                 "parse_fail": 0, "hash_exists": 0, "sig_miss": 0, "hit": 0,
                 "size_sig_hit": 0, "inject_fail": 0, "excluded": 0}
        if ck_done:
            matched.extend(ck.get("matched") or [])
            injected.extend(ck.get("injected") or [])
            failed.extend(ck.get("failed_items") or [])
            searched = int(ck.get("searched") or 0)
            if ck.get("by_site_dl"):
                by_site_dl = dict(ck.get("by_site_dl"))
            if ck.get("fail_sites"):
                fail_sites = list(ck.get("fail_sites"))
            if ck.get("capped"):
                capped_sites = list(ck.get("capped"))
            if ck.get("unreachable"):
                unreachable = dict(ck.get("unreachable"))
            if ck.get("rows"):
                site_rows = list(ck.get("rows"))
            cached_skip = int(ck.get("cached_skip") or 0)
            if ck.get("stats"):
                stats = dict(ck.get("stats"))
            resume_note = (f"本轮为断点续跑：{len(ck_done)} 站沿用上一轮中断前的结果"
                           f"（上一轮开始于 {ck.get('started') or '未知时间'}）")
            logger.info(f"站点保种组：{resume_note}")
        for site in sites:
            name = site.get("name")
            if name in ck_done:
                logger.info(f"站点保种组：[{name}] 上一轮已完成，本次跳过")
                continue
            # 每站每日上限（滚动 24 小时）：用完就整站跳过，省掉这一站的搜索请求
            if self._site_daily_limit and remaining.get(name, 0) <= 0:
                capped_sites.append(
                    f"{name}（近 24 小时 {quota_used.get(name, 0)}/{self._site_daily_limit}）")
                site_rows.append({"site": name, "status": "capped",
                                  "result": (f"近 24 小时已辅种 {quota_used.get(name, 0)}/"
                                             f"{self._site_daily_limit}，本轮不再搜索该站")})
                logger.info(f"站点保种组：[{name}] 近 24 小时已达每站每日上限，本轮跳过")
                continue
            site_stats = {"results": 0, "size_skip": 0, "download_fail": 0,
                          "parse_fail": 0, "hash_exists": 0, "sig_miss": 0,
                          "hit": 0, "size_sig_hit": 0, "excluded": 0,
                          "alt_used": 0, "alt_hit": 0, "cached_skip": 0}
            site_searched, site_errors = 0, []
            site_cached = 0
            hard_fail, soft_empty = 0, 0
            for sample in picks:
                if self._stop_event and self._stop_event.is_set():
                    break
                if self._hourly_limit and self.__hour_count() >= self._hourly_limit:
                    logger.info("站点保种组：达到每小时上限，停止")
                    break
                if self._site_daily_limit and remaining.get(name, 0) <= 0:
                    logger.info(f"站点保种组：[{name}] 达到每站每日上限，本轮停止该站")
                    capped_sites.append(
                        f"{name}（近 24 小时 {quota_used.get(name, 0)}/{self._site_daily_limit}）")
                    break
                # 该站此前已辅种过这条种子：直接跳过，省掉一次搜索请求
                if self.__cache_hit(site_cache, name, sample.get("hash")):
                    site_stats["cached_skip"] += 1
                    site_cached += 1
                    cached_skip += 1
                    continue
                keyword = sample.get("keyword") or self.__keyword_of(sample.get("title"))
                if not keyword:
                    continue
                results, obs, err_txt = self.__search_site(indexer, site, name, keyword)
                if err_txt:
                    logger.warn(f"站点保种组：{name} 搜索「{keyword}」失败 {err_txt}")
                    site_errors.append(err_txt[:120])
                    hard_fail += 1
                    if self.__is_auth_error(err_txt) or hard_fail >= 2:
                        reason = self.__site_fail_reason(site_errors, "连续 2 次搜索异常")
                        unreachable[name] = reason
                        logger.warning(f"站点保种组：[{name}] 熔断，本轮不再搜索：{reason}")
                        break
                    continue
                # 用 MP 的站点搜索观察上下文，区分「真没搜到」与「站点接口报错」
                if obs is not None and obs.error:
                    site_errors.append(str(obs.error)[:120])
                    if (obs.outcome in ("forbidden", "login_invalid")
                            or self.__is_auth_error(str(obs.error))):
                        reason = self.__site_fail_reason(site_errors, "站点鉴权失败")
                        unreachable[name] = reason
                        logger.warning(f"站点保种组：[{name}] 熔断，本轮不再搜索：{reason}")
                        break
                    if obs.outcome == "deferred":
                        # MP 判定该站仍在冷却/额度等待上限内，继续搜只会整轮空转
                        reason = f"站点请求被 MP 限流延后（{str(obs.error)[:60]}），本轮跳过"
                        unreachable[name] = reason
                        logger.warning(f"站点保种组：[{name}] 熔断，本轮不再搜索：{reason}")
                        break
                    hard_fail += 1
                    if hard_fail >= 2:
                        reason = self.__site_fail_reason(site_errors, "连续 2 次搜索报错")
                        unreachable[name] = reason
                        logger.warning(f"站点保种组：[{name}] 熔断，本轮不再搜索：{reason}")
                        break
                # 备用关键词：中英混合标题主词是英文全名，中文译名站用英文搜不到，
                # 0 结果且无报错时用中文名补搜一次（只在这一种情况多花一次请求）
                if not results and not (obs is not None and obs.error):
                    alt = self.__fallback_keyword_of(sample.get("title"))
                    if alt and alt != keyword:
                        time.sleep(random.uniform(0.6, 1.2))
                        r2, obs2, e2 = self.__search_site(indexer, site, name, alt, quiet=True)
                        site_stats["alt_used"] += 1
                        if r2:
                            results = r2
                            site_stats["alt_hit"] += len(r2)
                            logger.debug(f"站点保种组：[{name}] 备用词「{alt}」补中 {len(r2)} 条")
                        elif e2:
                            logger.debug(f"站点保种组：[{name}] 备用词「{alt}」也失败：{e2[:80]}")
                if results:
                    hard_fail, soft_empty = 0, 0
                else:
                    soft_empty += 1
                # 兜底（读不到观察上下文的老版本 MP）：整站 0 候选且连续 8 次空返回才判不通
                if obs is None and soft_empty >= 8 and site_stats["results"] == 0:
                    reason = self.__site_fail_reason(site_errors, f"连续 {soft_empty} 次搜索无任何返回")
                    unreachable[name] = reason
                    logger.warning(f"站点保种组：[{name}] 熔断，本轮不再搜索：{reason}")
                    break
                searched += 1
                site_searched += 1
                time.sleep(random.uniform(1.2, 2.5))
                for tor in results:
                    stats["results"] += 1
                    site_stats["results"] += 1
                    enclosure = getattr(tor, "enclosure", None)
                    if not enclosure:
                        stats["no_enclosure"] += 1
                        continue
                    # 排除关键字：候选标题命中就不再处理（如 sample/花絮/字幕包）
                    if self._exclude_keywords and self.__excluded(getattr(tor, "title", "")):
                        stats["excluded"] += 1
                        site_stats["excluded"] += 1
                        continue
                    size = float(getattr(tor, "size", 0) or 0)
                    base = float(sample.get("size") or 0)
                    if size and base and abs(size - base) / max(base, 1) > 0.02:
                        stats["size_skip"] += 1
                        site_stats["size_skip"] += 1
                        continue
                    data = self.__download_candidate(tor, site)
                    if not data:
                        stats["download_fail"] += 1
                        site_stats["download_fail"] += 1
                        continue
                    meta = _meta_from_bytes(data)
                    if not meta:
                        stats["parse_fail"] += 1
                        site_stats["parse_fail"] += 1
                        continue
                    if meta["info_hash"] in by_hash:
                        stats["hash_exists"] += 1
                        site_stats["hash_exists"] += 1
                        self.__cache_mark(site_cache, name, sample.get("hash"))
                        continue
                    hit = by_sig.get(meta["signature"])
                    match_kind = "路径+大小"
                    if not hit:
                        # 兜底：跨站种子内目录/文件名不同，但文件大小清单完全一致
                        hit = by_size.get(meta.get("size_signature"))
                        match_kind = "仅大小清单"
                    if not hit:
                        stats["sig_miss"] += 1
                        site_stats["sig_miss"] += 1
                        continue
                    stats["hit"] += 1
                    site_stats["hit"] += 1
                    if match_kind == "仅大小清单":
                        stats["size_sig_hit"] += 1
                        site_stats["size_sig_hit"] += 1
                    desc = (f"[{name}] {getattr(tor, 'title', '') or keyword} → "
                             f"{hit['downloader']}（{match_kind}）")
                    matched.append(desc)
                    # 每站辅种间隔：同站两个种子之间等待若干秒（对齐 IYUU 的 limit.sleep）
                    if self._site_interval:
                        wait = self._site_interval - (time.time() - site_last_inject.get(name, 0))
                        if wait > 0:
                            time.sleep(wait)
                    ok = self.__inject(hit, data, sample.get("tags"))
                    site_last_inject[name] = time.time()
                    # 成功与失败都计入该站 24 小时额度（IYUU 同口径）
                    if self._site_daily_limit:
                        remaining[name] = max(0, remaining.get(name, 0) - 1)
                        quota_used[name] = quota_used.get(name, 0) + 1
                    self.__quota_incr(name)
                    if ok:
                        injected.append(desc)
                        self.__cache_mark(site_cache, name, sample.get("hash"))
                        per_dl = by_site_dl.setdefault(name, {})
                        per_dl[hit["downloader"]] = per_dl.get(hit["downloader"], 0) + 1
                        self.__hour_incr()
                        if sample.get("__is_retry"):
                            retry_ok_keys.add(self.__retry_key(sample))
                        logger.info(f"站点保种组：已辅种 {desc}")
                    else:
                        stats["inject_fail"] += 1
                        inj_err = getattr(self, "_last_inject_err", "") or "未知原因"
                        self._last_inject_err = ""
                        failed.append({"site": name, "keyword": keyword,
                                       "title": getattr(tor, "title", "") or keyword,
                                       "size": size, "downloader": hit["downloader"],
                                       "reason": inj_err,
                                       "retry": int(sample.get("retry") or 0) + 1})
                        if sample.get("__is_retry"):
                            retry_fail_keys.add(self.__retry_key(sample))
                        fail_sites.append(f"{name}：注入失败 {inj_err}"
                                          f"（{hit['downloader']}）")
                        logger.warn(f"站点保种组：辅种失败 {desc}")
            logger.info(f"站点保种组：[{name}] 候选 {site_stats['results']}，"
                        f"大小不符 {site_stats['size_skip']}，下载失败 {site_stats['download_fail']}，"
                        f"解析失败 {site_stats['parse_fail']}，已存在 {site_stats['hash_exists']}，"
                        f"指纹不符 {site_stats['sig_miss']}，命中 {site_stats['hit']}"
                        f"（大小兜底 {site_stats['size_sig_hit']}），排除 {site_stats['excluded']}，"
                        f"备用词补搜 {site_stats['alt_used']} 次补中 {site_stats['alt_hit']} 条）")
            if not site_stats["hit"]:
                reasons = []
                if site_errors:
                    reasons.append(f"搜索异常 {len(site_errors)} 次：{site_errors[0]}")
                if site_searched and not site_stats["results"]:
                    reasons.append(f"未搜索到可下载数据（搜索 {site_searched} 次，疑似 Cookie 失效或站点搜索异常，建议在 MP 站点管理复核）")
                if site_stats["results"]:
                    cats = []
                    for key, label in (("size_skip", "大小不符"),
                                       ("sig_miss", "指纹不符"),
                                       ("download_fail", "下载失败"),
                                       ("parse_fail", "解析失败"),
                                       ("hash_exists", "已存在")):
                        if site_stats[key]:
                            cats.append(f"{label} {site_stats[key]}")
                    reasons.append(f"候选 {site_stats['results']}，"
                                   f"{'、'.join(cats) or '无可下载种子'}")
                if not reasons:
                    reasons.append("无可下载种子")
                fail_sites.append(f"{name}：{'；'.join(reasons)}")
            got_n = sum(int(c or 0) for c in (by_site_dl.get(name) or {}).values())
            dl_parts = " · ".join(f"{dl} {cnt} 个"
                                  for dl, cnt in (by_site_dl.get(name) or {}).items() if cnt)
            err_head = (f"搜索异常 {len(site_errors)} 次：{site_errors[0]}；"
                        if site_errors else "")
            if name in unreachable:
                if got_n:
                    status = "partial"
                    result = f"已成功 {got_n} 个后掉线：{unreachable[name]}"
                else:
                    status = "unreachable"
                    result = unreachable[name]
            elif got_n:
                status, result = "success", f"成功 {got_n} 个（{dl_parts}）"
            elif not site_searched and site_cached:
                status = "cached"
                result = f"该站这条种子此前已辅种过，本轮跳过 {site_cached} 次搜索"
            elif not site_searched and not site_errors:
                if self._site_daily_limit and remaining.get(name, 0) <= 0:
                    status = "capped"
                    result = (f"近 24 小时已辅种 {quota_used.get(name, 0)}/"
                              f"{self._site_daily_limit}，本轮不再搜索")
                else:
                    status, result = "idle", "本轮未发起搜索"
            elif not site_stats["results"]:
                status = "fail"
                result = (err_head + f"搜索 {site_searched} 次零候选"
                          f"（疑似 Cookie 失效或站点搜索异常，建议在 MP 站点复核）")
            else:
                cats = []
                for key, label in (("size_skip", "大小不符"), ("sig_miss", "指纹不符"),
                                   ("download_fail", "下载失败"), ("parse_fail", "解析失败"),
                                   ("hash_exists", "已存在"), ("excluded", "排除词过滤")):
                    if site_stats[key]:
                        cats.append(f"{label} {site_stats[key]}")
                status = "fail"
                result = (err_head + f"候选 {site_stats['results']}："
                          f"{'、'.join(cats) or '无可下载种子'}，无可辅种")
            site_rows.append({"site": name, "status": status, "result": result})
            ck_done[name] = {"searched": site_searched,
                             "cands": site_stats["results"],
                             "hit": site_stats["hit"]}
            self.__save_checkpoint({
                "started": ck.get("started") or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "ts": ck.get("ts") or time.time(),
                "searched": searched,
                "matched": matched,
                "injected": injected,
                "failed_items": failed,
                "by_site_dl": by_site_dl,
                "fail_sites": fail_sites,
                "capped": capped_sites,
                "unreachable": unreachable,
                "stats": stats,
                "rows": site_rows,
                "cached_skip": cached_skip,
                "done": ck_done,
            })

        # 失败队列：本轮重试成功的移出；重试再失败的次数 +1；达到上限自动淘汰
        if self._retry_first:
            new_retry = []
            for item in retry_items:
                key = self.__retry_key(item)
                if key in retry_ok_keys:
                    continue
                if key in retry_fail_keys:
                    item = dict(item)
                    item["retry"] = int(item.get("retry") or 0) + 1
                item.pop("__is_retry", None)
                new_retry.append(item)
            for item in failed:
                if int(item.get("retry") or 0) > self._fail_retry_limit:
                    continue
                new_retry.append(item)
            self.save_data("retry", new_retry[:200])

        # 通知只报结论（几行说清），站点级明细放在插件详情页的表格里
        finished = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        started = str(ck.get("started") or run_started)
        counts: Dict[str, int] = {}
        for row in site_rows:
            key = str(row.get("status") or "idle")
            counts[key] = counts.get(key, 0) + 1
        bad_n = counts.get("unreachable", 0) + counts.get("partial", 0)
        lines = [f"{started[5:16]} 开始 · {finished[5:16]} 结束",
                 f"搜索 {searched} 次 · 命中 {len(matched)} · "
                 f"成功 {len(injected)} · 失败 {len(failed)}"]
        seg = []
        if by_site_dl:
            seg.append(f"成功 {len(by_site_dl)} 站")
        if counts.get("fail"):
            seg.append(f"无匹配 {counts['fail']} 站")
        if bad_n:
            seg.append(f"不通 {bad_n} 站")
        if counts.get("capped"):
            seg.append(f"达上限 {counts['capped']} 站")
        if cached_skip:
            seg.append(f"缓存跳过 {cached_skip} 次")
        if seg:
            lines.append(" · ".join(seg))
        if by_site_dl:
            lines.append("成功站点：" + " · ".join(
                f"{site_name} {sum(int(c or 0) for c in per_dl.values())}"
                for site_name, per_dl in by_site_dl.items()))
        bad_rows = [r for r in site_rows
                    if str(r.get("status")) in ("fail", "unreachable", "partial")]
        if bad_rows:
            shown = bad_rows[:8]
            tail = (f" 等 {len(bad_rows)} 站" if len(bad_rows) > len(shown) else "")
            lines.append("问题站点：" + "、".join(
                f"{r.get('site')}（{self.STATUS_META.get(str(r.get('status')), {}).get('label', '')}）"
                for r in shown) + tail)
        if clock_warn:
            lines.append(f"校时告警：{clock_warn}")
        if resume_note:
            lines.append(resume_note)
        lines.append("站点级明细见「站点保种组」插件页表格")
        text = "\n".join(lines)
        self.save_data("last_run", {
            "time": started,
            "finished": finished,
            "summary": {"searched": searched, "matched": len(matched),
                        "injected": len(injected), "failed": len(failed),
                        "unreachable": bad_n, "cached_skip": cached_skip},
            "rows": site_rows,
        })
        self.__cache_flush(site_cache)
        self.save_data("run_checkpoint", {})
        self.__record("success" if injected else "info", text)
        if self._notify:
            self.post_message(mtype=NotificationType.Plugin,
                              title="站点保种组", text=text)

