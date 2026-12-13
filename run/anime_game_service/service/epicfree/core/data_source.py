import asyncio
import inspect
from datetime import datetime, timezone as dt_timezone
from traceback import format_exc
from typing import Any, Dict, List, Optional

from httpx import AsyncClient

from framework_common.utils.install_and_import import install_and_import

pytz = install_and_import("pytz")
from pytz import timezone

EPIC_FREE_GAMES_API = "https://store-site-backend-static-ipv4.ak.epicgames.com/freeGamesPromotions"
EPIC_FREE_GAMES_FALLBACK_URL = "https://store.epicgames.com/zh-CN/free-games"
EPIC_HEADERS = {
    "Referer": "https://www.epicgames.com/store/zh-CN/",
    "Content-Type": "application/json; charset=utf-8",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        " (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}
SHANGHAI_TZ = timezone("Asia/Shanghai")


def _make_async_client(proxy: Optional[str] = None, timeout: float = 15.0) -> AsyncClient:
    """Build an httpx.AsyncClient compatible with both httpx 0.27 and 0.28+."""
    kwargs: Dict[str, Any] = {"timeout": timeout, "trust_env": False}
    if proxy:
        sig = inspect.signature(AsyncClient.__init__)
        if "proxy" in sig.parameters:
            kwargs["proxy"] = proxy
        elif "proxies" in sig.parameters:
            kwargs["proxies"] = {"http://": proxy, "https://": proxy}
    return AsyncClient(**kwargs)


def _parse_iso_datetime(value: Optional[str]) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
            try:
                return datetime.strptime(s, fmt)
            except ValueError:
                continue
    return None


def _format_cn_time(dt: Optional[datetime]) -> str:
    if dt is None:
        return "未知时间"
    return dt.astimezone(SHANGHAI_TZ).strftime("%m月%d日 %H:%M")


def _extract_image_url(game: Dict[str, Any]) -> str:
    key_images = game.get("keyImages") or []
    priority = (
        "OfferImageWide",
        "DieselStoreFrontWide",
        "Thumbnail",
        "VaultOpened",
        "VaultClosed",
        "OfferImageTall",
    )
    by_type: Dict[str, str] = {}
    fallback = ""
    for image in key_images:
        if not isinstance(image, dict):
            continue
        url = (image.get("url") or "").strip()
        if not url:
            continue
        if not fallback:
            fallback = url
        img_type = image.get("type") or ""
        if img_type and img_type not in by_type:
            by_type[img_type] = url

    for img_type in priority:
        if img_type in by_type:
            return by_type[img_type]
    return fallback


def _extract_game_url(game: Dict[str, Any]) -> str:
    direct_url = (game.get("url") or "").strip()
    if direct_url.startswith("http"):
        return direct_url

    candidates: List[str] = []
    for mapping in game.get("offerMappings") or []:
        if isinstance(mapping, dict) and mapping.get("pageType") == "productHome":
            candidates.append(str(mapping.get("pageSlug") or ""))
    catalog_ns = game.get("catalogNs") or {}
    for mapping in catalog_ns.get("mappings") or []:
        if isinstance(mapping, dict) and mapping.get("pageType") == "productHome":
            candidates.append(str(mapping.get("pageSlug") or ""))
    if game.get("productSlug"):
        candidates.append(str(game["productSlug"]))
    for pair in game.get("customAttributes") or []:
        if isinstance(pair, dict) and "productSlug" in str(pair.get("key") or ""):
            candidates.append(str(pair.get("value") or ""))

    for raw in candidates:
        slug = raw.strip().strip("/")
        if not slug or slug in ("[]", "{}", "null", "None", "free-games"):
            continue
        # Epic slugs occasionally include trailing "/home"
        if slug.endswith("/home"):
            slug = slug[:-5].strip("/")
        if slug:
            return f"https://store.epicgames.com/zh-CN/p/{slug}"

    return EPIC_FREE_GAMES_FALLBACK_URL


def _extract_companies(game: Dict[str, Any]) -> str:
    seller = game.get("seller") or {}
    seller_name = str(seller.get("name") or "").strip()
    game_dev = seller_name
    game_pub = seller_name

    for pair in game.get("customAttributes") or []:
        if not isinstance(pair, dict):
            continue
        key = pair.get("key")
        val = str(pair.get("value") or "").strip()
        if not val:
            continue
        if key == "developerName":
            game_dev = val
        elif key == "publisherName":
            game_pub = val

    if not game_pub or game_pub == "Epic Dev Test Account":
        return ""
    dev_part = f"{game_dev} 开发、" if game_dev and game_dev != game_pub else ""
    return f"由 {dev_part}{game_pub} 发行"


def _extract_original_price(game: Dict[str, Any]) -> str:
    total_price = (game.get("price") or {}).get("totalPrice") or {}
    orig_int = total_price.get("originalPrice")
    fmt_orig = str((total_price.get("fmtPrice") or {}).get("originalPrice") or "").strip()
    if isinstance(orig_int, (int, float)) and orig_int <= 0:
        return ""
    if not fmt_orig or fmt_orig in ("0", "0.00", "¥0", "¥0.00", "$0", "$0.00"):
        return ""
    return fmt_orig


def _is_free_offer(offer: Dict[str, Any]) -> bool:
    setting = offer.get("discountSetting") or {}
    pct = setting.get("discountPercentage")
    if pct is not None:
        return pct == 0
    return False


def _pick_active_free_offer(
    game: Dict[str, Any], now_utc: datetime
) -> Optional[Dict[str, Any]]:
    promos = (game.get("promotions") or {}).get("promotionalOffers") or []
    total_price = (game.get("price") or {}).get("totalPrice") or {}
    discount_int = total_price.get("discountPrice")
    fmt_discount = str((total_price.get("fmtPrice") or {}).get("discountPrice") or "").strip()

    for group in promos:
        for offer in (group or {}).get("promotionalOffers") or []:
            start_dt = _parse_iso_datetime(offer.get("startDate"))
            end_dt = _parse_iso_datetime(offer.get("endDate"))
            if start_dt and start_dt > now_utc:
                continue
            if end_dt and end_dt <= now_utc:
                continue
            if _is_free_offer(offer) or discount_int == 0 or fmt_discount == "0":
                return {"start_dt": start_dt, "end_dt": end_dt}
    return None


def _pick_upcoming_free_offer(
    game: Dict[str, Any], now_utc: datetime
) -> Optional[Dict[str, Any]]:
    upcoming = (game.get("promotions") or {}).get("upcomingPromotionalOffers") or []
    for group in upcoming:
        for offer in (group or {}).get("promotionalOffers") or []:
            if not _is_free_offer(offer):
                continue
            start_dt = _parse_iso_datetime(offer.get("startDate"))
            end_dt = _parse_iso_datetime(offer.get("endDate"))
            if start_dt and start_dt <= now_utc:
                continue
            return {"start_dt": start_dt, "end_dt": end_dt}
    return None


async def query_epic_api(
    country: str = "CN",
    locale: str = "zh-CN",
    proxy: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    获取 Epic Game Store 指定区域的促销/周免游戏列表。
    默认优先直连；若直连失败且传入了 proxy，则自动回退代理重试。
    """
    params = {"locale": locale, "country": country, "allowCountries": country}
    attempts: List[Optional[str]] = [None]
    if proxy:
        attempts.append(proxy)

    last_err: Optional[Exception] = None
    for current_proxy in attempts:
        try:
            async with _make_async_client(proxy=current_proxy, timeout=12.0) as client:
                res = await client.get(
                    EPIC_FREE_GAMES_API,
                    params=params,
                    headers=EPIC_HEADERS,
                )
                res.raise_for_status()
                res_json = res.json()
                elements = (
                    res_json.get("data", {})
                    .get("Catalog", {})
                    .get("searchStore", {})
                    .get("elements")
                )
                if isinstance(elements, list):
                    return elements
                return []
        except Exception as exc:
            last_err = exc
            if current_proxy is None and proxy:
                continue

    if last_err is not None:
        print(
            f"请求 Epic Store API ({country}) 错误 {last_err.__class__.__name__}\n{format_exc()}"
        )
    return []


def _build_game_entry(
    game: Dict[str, Any],
    offer_window: Dict[str, Any],
    region_locked: bool,
) -> Dict[str, Any]:
    game_name = str(game.get("title") or "未知游戏").strip()
    desc = str(game.get("description") or "").strip()
    if desc == game_name:
        desc = ""
    return {
        "id": str(game.get("id") or game_name),
        "game_name": game_name,
        "original_price": _extract_original_price(game),
        "description": desc,
        "companies": _extract_companies(game),
        "start_date": _format_cn_time(offer_window.get("start_dt")),
        "end_date": _format_cn_time(offer_window.get("end_dt")),
        "game_url": _extract_game_url(game),
        "img": _extract_image_url(game),
        "region_locked": region_locked,
    }


async def get_epic_free(proxy: Optional[str] = None) -> Dict[str, Any]:
    """
    获取 Epic Game Store 当前免费游戏及即将免费预告。
    同时查询国区 (CN) 与美区 (US) 并去重合并：
    - 国区可领游戏优先保留国区价格与中文信息；
    - 仅海外区可领的游戏保留并标记 region_locked=True（锁国区），避免漏报。
    """
    cn_games, us_games = await asyncio.gather(
        query_epic_api(country="CN", locale="zh-CN", proxy=proxy),
        query_epic_api(country="US", locale="zh-CN", proxy=proxy),
    )

    json_return: Dict[str, Any] = {
        "status": False,
        "msg": "",
        "content": [],
        "upcoming": [],
    }
    if not cn_games and not us_games:
        json_return["msg"] = "Epic 接口暂时无法访问，请稍后再试或检查代理配置"
        return json_return

    now_utc = datetime.now(dt_timezone.utc)
    cn_ids = {str(g.get("id") or g.get("title") or "") for g in cn_games}

    # 合并两区结果：CN 优先，US 补充锁国区条目
    merged: List[tuple[Dict[str, Any], bool]] = []
    seen_keys = set()
    for game in cn_games:
        key = str(game.get("id") or game.get("title") or "")
        if key and key not in seen_keys:
            seen_keys.add(key)
            merged.append((game, False))
    for game in us_games:
        key = str(game.get("id") or game.get("title") or "")
        if key and key not in seen_keys:
            seen_keys.add(key)
            merged.append((game, bool(cn_games) and key not in cn_ids))

    for game, region_locked in merged:
        game_name = str(game.get("title") or "未知")
        try:
            if not game.get("promotions"):
                continue

            active_window = _pick_active_free_offer(game, now_utc)
            if active_window is not None:
                json_return["content"].append(
                    _build_game_entry(game, active_window, region_locked)
                )
                continue

            upcoming_window = _pick_upcoming_free_offer(game, now_utc)
            if upcoming_window is not None:
                json_return["upcoming"].append(
                    _build_game_entry(game, upcoming_window, region_locked)
                )
        except Exception as exc:
            print(f"处理 Epic 游戏 {game_name} 时出错 {exc.__class__.__name__}\n{format_exc()}")

    cur_cnt = len(json_return["content"])
    upc_cnt = len(json_return["upcoming"])
    msg_lines: List[str] = []
    if cur_cnt:
        locked_cnt = sum(1 for item in json_return["content"] if item["region_locked"])
        suffix = f"（其中 {locked_cnt} 款锁国区，需非国区账号领取）" if locked_cnt else ""
        msg_lines.append(f"Epic 当前有 {cur_cnt} 款游戏正在免费领取！{suffix}")
        for item in json_return["content"]:
            lock_tag = "[锁国区] " if item["region_locked"] else ""
            msg_lines.append(f"- {lock_tag}{item['game_name']}：{item['game_url']}")
    else:
        msg_lines.append("Epic 当前暂无正在免费领取的游戏")

    if upc_cnt:
        msg_lines.append(f"即将免费预告（{upc_cnt} 款）：")
        for item in json_return["upcoming"]:
            lock_tag = "[锁国区] " if item["region_locked"] else ""
            msg_lines.append(
                f"- {lock_tag}{item['game_name']}（{item['start_date']} 开启）"
            )

    json_return["msg"] = "\n".join(msg_lines)
    json_return["status"] = True
    return json_return


if __name__ == "__main__":
    print(asyncio.run(get_epic_free()))
