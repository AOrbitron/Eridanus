"""The configured LLM chooses the outfit and scene directly from the full wardrobe."""
import json
import random
import re
from run.wardrobe.outfit_policy import validate_outfit_prompt


_SEASON_KEYWORDS = {
    "春": ("春", "樱", "踏青", "野餐", "风衣", "spring", "sakura", "cherry blossom", "picnic"),
    "夏": ("夏", "泳装", "海滩", "踏浪", "西瓜", "空调", "蝉", "烟花", "盛夏", "summer", "beach", "swimsuit", "pool", "ocean waves"),
    "秋": ("秋", "银杏", "枫叶", "落叶", "中秋", "桂花", "万圣", "autumn", "fall ", "ginkgo", "maple", "halloween", "mid-autumn"),
    "冬": ("冬", "雪", "羽绒", "围炉", "暖气", "圣诞", "元宵", "初雪", "寒风", "winter", "snow", "christmas", "muffler", "down jacket"),
}

_OPPOSITE_SEASON = {"春": "秋", "秋": "春", "夏": "冬", "冬": "夏"}

_OUTFIT_DOMAIN_KEYWORDS = {
    "sleepwear": ("bedroom", "bedtime", "睡前", "卧室", "被窝", "睡裙", "床头", "失眠", "赖床"),
    "bedtime": ("bedroom", "bedtime", "睡前", "卧室", "被窝", "睡裙", "床头", "失眠"),
    "bedroom": ("bedroom", "bedtime", "睡前", "卧室", "被窝", "床头", "房间"),
    "lounge": ("home", "room", "沙发", "宅家", "客厅", "窗台", "追剧", "发呆"),
    "home": ("home", "room", "沙发", "宅家", "客厅", "窗台", "房间"),
    "amusement park": ("amusement", "ferris", "游乐园", "摩天轮", "旋转木马", "爆米花"),
    "painting": ("art studio", "easel", "painting", "画室", "颜料", "画板", "写生"),
    "rock": ("band", "bass", "livehouse", "排练", "乐队", "贝斯", "演出"),
    "gardening": ("greenhouse", "gardening", "花房", "园艺", "修枝", "盆栽"),
    "library": ("library", "bookshelf", "图书馆", "书架", "自习", "诗集", "书店"),
    "moon festival": ("mid-autumn", "中秋", "赏月", "荷花灯", "古街", "桂花"),
    "lantern": ("lantern", "元宵", "花灯", "汤圆"),
    "christmas": ("christmas", "圣诞", "姜饼", "平安夜"),
    "halloween": ("halloween", "万圣", "南瓜", "捣蛋"),
    "beach": ("beach", "ocean", "海边", "沙滩", "踏浪", "海风", "泳池"),
    "rainy": ("rain", "umbrella", "雨天", "雨伞", "水坑", "细雨"),
    "snow": ("snow", "初雪", "积雪", "雪夜", "雪景", "冬日"),
    "baking": ("baking", "kitchen", "烘焙", "厨房", "烤箱", "曲奇", "蛋糕"),
    "dance": ("ballet", "dance", "芭蕾", "练功房", "舞蹈", "旋转"),
    "stage": ("stage", "theater", "livehouse", "舞台", "剧场", "演出", "排练"),
    "banquet": ("banquet", "chandelier", "晚宴", "宴会", "礼服", "音乐会"),
    "tea party": ("tea party", "茶会", "甜品", "草莓塔", "下午茶", "洛丽塔"),
    "gothic party": ("gothic", "哥特", "蝙蝠", "暗夜"),
    "cafe": ("cafe", "coffee", "咖啡", "甜品", "探店", "女仆"),
    "school": ("school", "campus", "校园", "放学", "天台", "教室", "站台"),
    "campus": ("school", "campus", "校园", "放学", "天台", "教室", "自习"),
    "picnic": ("picnic", "野餐", "草坪", "公园", "花海"),
    "park": ("park", "公园", "草坪", "散步", "长椅", "野餐"),
    "date": ("甜品", "散步", "花店", "约会", "咖啡", "公园", "逛街", "蛋糕", "下午茶"),
    "street": ("street", "街头", "逛街", "便利店", "霓虹", "晚风", "路过", "散步"),
    "shopping": ("shopping", "逛街", "橱窗", "甜品店", "奶茶", "买菜", "超市"),
    "gaming": ("gaming", "streaming", "直播", "游戏", "下播", "麦克风"),
    "convention": ("convention", "漫展", "试装", "对镜", "打卡", "拍照"),
}

_SIGNATURE_OUTFIT_MARKERS = (
    "花嫁", "礼裙", "晚礼服", "洛丽塔", "芭蕾", "马面裙", "唐装", "女仆",
    "斗篷", "波莱罗", "魔法少女", "小恶魔", "水手", "和服", "汉服", "旗袍",
    "围裙", "罩衫", "朋克", "睡裙", "睡衣", "蛋糕裙", "背带短裙", "连衣裙",
    "泳装", "雨衣", "地雷系",
)


def is_signature_outfit(outfit_key: str, outfit_obj: dict) -> bool:
    """判断该套装是否具备高辨识度原设，推荐优先采用原设保真模式避免被随机配色改崩。"""
    cat = str(outfit_obj.get("category") or "").strip().lower()
    if cat in ("special", "festival", "sleepwear"):
        return True
    name_desc = f"{outfit_key} {outfit_obj.get('description', '')}"
    return any(m in name_desc for m in _SIGNATURE_OUTFIT_MARKERS)


def _normalize_season_key(season_name: str) -> str:
    s = str(season_name or "")
    for key in ("春", "夏", "秋", "冬"):
        if key in s:
            return key
    low = s.lower()
    if "spring" in low:
        return "春"
    if "summer" in low:
        return "夏"
    if "autumn" in low or "fall" in low:
        return "秋"
    if "winter" in low:
        return "冬"
    return ""


def compute_theme_season_weight(theme_item: dict, season_name: str) -> float:
    """计算主题在当前季节下的软采样权重（当季加权、跨反季节降权但不完全封死）。"""
    cur = _normalize_season_key(season_name)
    if not cur:
        return 1.0
    blob = f"{theme_item.get('category', '')} {theme_item.get('theme', '')} {' '.join(theme_item.get('elements', []))} {theme_item.get('sd_hint', '')}".lower()
    matched = [sk for sk, kws in _SEASON_KEYWORDS.items() if any(kw in blob for kw in kws)]
    if not matched:
        return 1.0
    if cur in matched:
        return 2.0
    if _OPPOSITE_SEASON.get(cur) in matched:
        return 0.12
    return 0.45


def _outfit_match_keywords(outfit_key: str, outfit_obj: dict) -> set:
    kws = set()
    cat = str(outfit_obj.get("category") or "").strip().lower()
    if cat in _OUTFIT_DOMAIN_KEYWORDS:
        kws.update(_OUTFIT_DOMAIN_KEYWORDS[cat])
    for occ in str(outfit_obj.get("occasion") or "").split(","):
        o = occ.strip().lower()
        if o in _OUTFIT_DOMAIN_KEYWORDS:
            kws.update(_OUTFIT_DOMAIN_KEYWORDS[o])
        elif o and o not in ("daily", "casual", "all", "indoor", "outdoor"):
            kws.add(o)
    name = str(outfit_key or "")
    for trigger, domain in (
        ("兔耳", "amusement park"), ("游乐园", "amusement park"), ("烘焙", "baking"),
        ("花房", "gardening"), ("美术", "painting"), ("贝斯", "rock"), ("芭蕾", "dance"),
        ("女仆", "cafe"), ("中秋", "moon festival"), ("元宵", "lantern"), ("圣诞", "christmas"),
        ("万圣", "halloween"), ("泳装", "beach"), ("雨衣", "rainy"), ("雪", "snow"),
        ("图书馆", "library"), ("水手", "school"), ("晚礼服", "banquet"), ("花嫁", "tea party"),
        ("洛丽塔", "tea party"), ("哥特", "gothic party"), ("野餐", "picnic"), ("睡", "sleepwear"),
    ):
        if trigger in name and domain in _OUTFIT_DOMAIN_KEYWORDS:
            kws.update(_OUTFIT_DOMAIN_KEYWORDS[domain])
    return kws


def _outfit_fits_season(outfit_obj: dict, season_key: str) -> bool:
    if not season_key:
        return True
    s = str(outfit_obj.get("season") or "all").lower()
    if not s or "all" in s:
        return True
    en_map = {"春": "spring", "夏": "summer", "秋": "autumn", "冬": "winter"}
    return en_map[season_key] in s or season_key in s


def _weighted_sample_without_replacement(items: list, weights: list, k: int) -> list:
    if not items or k <= 0:
        return []
    k = min(k, len(items))
    pool = list(zip(items, weights))
    chosen = []
    for _ in range(k):
        total_w = sum(max(0.001, w) for _, w in pool)
        r = random.uniform(0.0, total_w)
        acc = 0.0
        pick_idx = len(pool) - 1
        for idx, (_, w) in enumerate(pool):
            acc += max(0.001, w)
            if acc >= r:
                pick_idx = idx
                break
        chosen.append(pool.pop(pick_idx)[0])
    return chosen


def sample_theme_candidates(
    pools: list,
    *,
    task_name: str,
    manager=None,
    season_name: str = "",
    festival_name: str = "",
    used_ids=(),
    recent_categories=(),
    total_count: int = 12,
    outfit_pull_slots: int = 3,
) -> list:
    """
    综合抽样动态候选主题：
    1. 避开近期已用 theme_id（15次）及近期已用 category（分类防重）；
    2. 节日当天自动优先顶入对应节日主题；
    3. 预留 outfit_pull_slots 个席位，由衣橱中 usage_count 最低的当季/适时服装反向牵引匹配主题；
    4. 其余席位按当前季节软加权抽样，降低反季节主题占比。
    """
    used_id_set = set(used_ids or ())
    recent_cat_set = {str(c).strip() for c in (recent_categories or ()) if str(c).strip()}
    season_key = _normalize_season_key(season_name)

    all_items = []
    seen_all = set()
    for pool in pools:
        for t in (pool or []):
            tid = t.get("id")
            if tid and tid not in seen_all:
                seen_all.add(tid)
                all_items.append(t)

    def _filter_available(pool_items: list) -> list:
        strict = [
            t for t in pool_items
            if t.get("id") not in used_id_set and str(t.get("category") or "").strip() not in recent_cat_set
        ]
        if len(strict) >= min(4, len(pool_items)):
            return strict
        relaxed = [t for t in pool_items if t.get("id") not in used_id_set]
        return relaxed or list(pool_items)

    selected = []
    selected_ids = set()
    selected_cats = set()

    def _try_add(item: dict, allow_dup_cat: bool = False) -> bool:
        tid = item.get("id")
        cat = str(item.get("category") or "").strip()
        if not tid or tid in selected_ids:
            return False
        if not allow_dup_cat and cat and cat in selected_cats:
            return False
        selected.append(item)
        selected_ids.add(tid)
        if cat:
            selected_cats.add(cat)
        return True

    avail_all = _filter_available(all_items)

    # 1. 节日当天优先顶入 1~2 条节日契合主题
    if festival_name:
        fest_kws = [w for w in ("中秋", "元宵", "圣诞", "万圣", "春节", "除夕", "七夕", "端午", "清明", "重阳") if w in str(festival_name)]
        if fest_kws:
            fest_matches = [
                t for t in avail_all
                if any(fk in f"{t.get('category', '')} {t.get('theme', '')} {' '.join(t.get('elements', []))}" for fk in fest_kws)
            ]
            random.shuffle(fest_matches)
            added_fest = 0
            for t in fest_matches:
                if _try_add(t):
                    added_fest += 1
                    if added_fest >= 2:
                        break

    # 2. 低频服装反向牵引主题（优先从未穿过/usage_count 最低的适时服装）
    if manager and outfit_pull_slots > 0 and (not hasattr(manager, "is_enabled") or manager.is_enabled()):
        try:
            candidates_map = manager.get_qzone_candidates() if hasattr(manager, "get_qzone_candidates") else {}
            recent_outfits = set(manager.get_recent_qzone_outfits() if hasattr(manager, "get_recent_qzone_outfits") else [])
            counts = (getattr(manager, "_data", None) or {}).get("qzone_outfit_usage", {}) or {}

            eligible_outfits = []
            for key, obj in (candidates_map or {}).items():
                if key in recent_outfits:
                    continue
                cat = str(obj.get("category") or "").lower()
                if task_name == "晚安":
                    # 晚安允许睡裙及夜间特色装
                    if cat not in ("sleepwear", "special", "festival", "daily", "seasonal"):
                        continue
                else:
                    # 非晚安时段不主动用纯睡裙反向牵引户外/白天主题
                    if cat == "sleepwear":
                        continue
                if not _outfit_fits_season(obj, season_key):
                    continue
                eligible_outfits.append((int(counts.get(key, 0)), random.random(), key, obj))

            eligible_outfits.sort(key=lambda x: (x[0], x[1]))
            pulled = 0
            for _, _, o_key, o_obj in eligible_outfits:
                if pulled >= outfit_pull_slots or len(selected) >= total_count:
                    break
                kws = _outfit_match_keywords(o_key, o_obj)
                if not kws:
                    continue
                matched_themes = [
                    t for t in avail_all
                    if t.get("id") not in selected_ids
                    and any(kw in f"{t.get('category', '')} {t.get('theme', '')} {' '.join(t.get('elements', []))} {t.get('sd_hint', '')}".lower() for kw in kws)
                ]
                if not matched_themes:
                    continue
                fresh_matched = [
                    t for t in matched_themes
                    if str(t.get("category") or "").strip() not in selected_cats
                ] or matched_themes
                weights = [compute_theme_season_weight(t, season_name) for t in fresh_matched]
                picked = _weighted_sample_without_replacement(fresh_matched, weights, 1)
                if picked and _try_add(picked[0]):
                    pulled += 1
        except Exception:
            pass

    # 3. 其余席位按池子与当前季节软加权补足
    remaining = max(0, total_count - len(selected))
    if remaining > 0 and pools:
        per_pool_quota = max(1, (remaining + len(pools) - 1) // len(pools))
        for pool in pools:
            if len(selected) >= total_count:
                break
            pool_avail = [t for t in _filter_available(pool) if t.get("id") not in selected_ids]
            if not pool_avail:
                continue
            # 尽量优先不同 category
            fresh_cat_pool = [t for t in pool_avail if str(t.get("category") or "").strip() not in selected_cats] or pool_avail
            weights = [compute_theme_season_weight(t, season_name) for t in fresh_cat_pool]
            need = min(per_pool_quota, total_count - len(selected), len(fresh_cat_pool))
            for item in _weighted_sample_without_replacement(fresh_cat_pool, weights, need):
                if not _try_add(item):
                    _try_add(item, allow_dup_cat=True)

    # 4. 兜底补满（避免某子池条目偏少导致最终候选不足 total_count）
    if len(selected) < total_count:
        fallback_pool = [t for t in avail_all if t.get("id") not in selected_ids]
        if not fallback_pool:
            fallback_pool = [t for t in all_items if t.get("id") not in selected_ids]
        if fallback_pool:
            weights = [compute_theme_season_weight(t, season_name) for t in fallback_pool]
            need = min(total_count - len(selected), len(fallback_pool))
            for item in _weighted_sample_without_replacement(fallback_pool, weights, need):
                if not _try_add(item):
                    _try_add(item, allow_dup_cat=True)

    random.shuffle(selected)
    return selected[:total_count]


def outfit_seed_catalog():
    """Expose the original seeds verbatim; the LLM chooses their suitability."""
    from run.qq_zone import qzone_themes as themes
    details = []
    for prefix, values in (("indoor", themes.OUTFIT_INDOOR_DETAILS),
                           ("general", themes.OUTFIT_GENERAL_DETAILS),
                           ("headwear", themes.OUTFIT_OUTDOOR_HEADWEAR_DETAILS)):
        details.extend({"id": f"{prefix}_{index:02d}", "tags": value}
                       for index, value in enumerate(values))
    return {"styles": [dict(value, id=f"style_{index:02d}") for index, value in enumerate(themes.OUTFIT_STYLE_SEEDS)],
            "palettes": [dict(value, id=f"palette_{index:02d}") for index, value in enumerate(themes.OUTFIT_PALETTE_SEEDS)],
            "details": details}


def parse_json_response(response):
    raw = response.strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    try:
        result = json.loads(raw)
    except json.JSONDecodeError:
        # Some compatible gateways prepend status text to the JSON payload.
        decoder = json.JSONDecoder()
        for offset, character in enumerate(raw):
            if character != "{":
                continue
            try:
                candidate, _ = decoder.raw_decode(raw[offset:])
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict):
                result = candidate
                break
        else:
            raise ValueError("LLM response contains no complete JSON object")
    if not isinstance(result, dict):
        raise ValueError("LLM response must be a JSON object")
    return result


async def select_post_theme(llm, candidates, task_name, context="", recent_posts=()):
    """The scheduler offers varied candidates; the LLM makes the actual choice."""
    if not llm or not candidates:
        raise RuntimeError("主题选择需要已配置的LLM和可用主题")
    choices = {item["id"]: item for item in candidates}
    prompt = (f"动态类型：{task_name}\n当前情境：{context}\n近期动态：{json.dumps(recent_posts, ensure_ascii=False)}\n"
              f"{post_scene_instruction(task_name)}\n"
              f"候选主题（含原生sd_hint）：{json.dumps(candidates, ensure_ascii=False)}\n"
              "由你选择最适合当前时段、情绪且不同于近期动态的一个主题，之后将以它发散写正文。"
              "日常动态的候选包含晨间、日常、夜间来源，由你结合当前真实时间判断适合的活动："
              "晚上可以选择夜间主题，白天优先白天的自然活动。主题池来源不限制选择，实际时间和语义才是依据。"
              "只返回JSON：{\"theme_id\":\"候选中的精确id\"}。")
    for attempt in range(2):
        response = await llm.chat(messages=[{"role": "user", "content": prompt}],
                                  system_prompt="你负责选择空间动态主题，只输出JSON对象。")
        try:
            key = parse_json_response(response).get("theme_id")
            if isinstance(key, str) and key in choices:
                return choices[key]
            raise ValueError("unknown theme_id")
        except (ValueError, TypeError, AttributeError) as exc:
            if attempt:
                raise
            prompt += f"\n上次输出无法使用：{exc}。请严格返回候选中的精确theme_id。"


def post_scene_instruction(task_name):
    if task_name == "晚安":
        return ("本次是晚安动态。没有明确的当前活动或场景时，在室内卧室穿舒适睡裙。"
                "卧室睡前的读书、看手机、发呆也自然穿睡裙。由你理解完整文案和主题，"
                "区分当前活动与回忆、比喻、已结束的活动；明确正在外出或运动时按实际活动穿衣。"
                "卧室种子的变体保留睡前语境，不发散成夜游。")
    if task_name == "早安":
        return "本次是早安动态。由你根据起床、早餐、通勤等实际活动选择穿搭和场景，不沿用昨晚着装。"
    return "本次是日常动态。由你根据完整文案和主题选择合适穿搭和场景。"


def parse_publish_response(response):
    """Decode JSON or Qzone's JSON-in-HTML callback without executing JS."""
    if isinstance(response, dict):
        return response
    if not isinstance(response, str):
        return {}
    try:
        parsed = json.loads(response)
    except ValueError:
        # The HTML includes try/catch blocks before the actual payload, so a
        # greedy brace match is not JSON. Decode only the known callback arg.
        match = re.search(r'(?<![\w.])(?:frameElement\.callback|_Callback|callback)\s*\(', response)
        if not match:
            return {}
        try:
            parsed, end = json.JSONDecoder().raw_decode(response[match.end():].lstrip())
        except ValueError:
            return {}
        if not response[match.end():].lstrip()[end:].lstrip().startswith(')'):
            return {}
    return parsed if isinstance(parsed, dict) else {}


def commit_post_outfit(manager, selection, response, has_image):
    """Record this published outfit without creating a daily outfit constraint."""
    if not manager or not selection or not has_image:
        return False
    response = parse_publish_response(response)
    if response.get("code", response.get("ret")) != 0:
        return False
    manager.update_from_qzone_tags(selection["name"], selection["clothing_tags"],
                                   no_hat=selection.get("no_hat", False))
    manager.record_qzone_outfit_usage(selection["name"])
    return True


async def select_post_outfit(manager, llm, post_text, theme_desc, season_name="", task_name="日常",
                             character_anchor="", art_anchor=""):
    """Choose a wardrobe blueprint and original design seeds after text divergence."""
    if not llm:
        raise RuntimeError("Qzone 穿搭决策需要已配置的 LLM")
    candidates = manager.get_qzone_candidates() if manager else {}
    recent = manager.get_recent_qzone_outfits() if manager else []
    excluded = list(recent)
    # Match theme deduplication: remove recently published outfits before the
    # model chooses. For a small wardrobe, release oldest entries only as needed.
    while candidates:
        available = {key: obj for key, obj in candidates.items() if key not in excluded}
        if available:
            candidates = available
            break
        excluded.pop(0)
    counts = manager._data.get("qzone_outfit_usage", {}) if manager else {}
    catalog = [{"key": key, "description": obj.get("description", ""),
                "occasion": obj.get("occasion", ""), "season": obj.get("season", "all"),
                "category": obj.get("category", ""),
                "fidelity_recommended": is_signature_outfit(key, obj),
                "clothing_tags": obj["clothing_tags"], "usage_count": counts.get(key, 0)}
               for key, obj in candidates.items()]
    # 按使用次数从低到高排序（同次数随机打散），确保从未穿过的服装优先曝光并被选用
    random.shuffle(catalog)
    catalog.sort(key=lambda item: item["usage_count"])
    if manager:
        character_anchor = manager.get_character_anchor() or character_anchor
        art_anchor = manager.get_art_anchor() or art_anchor
    seeds = outfit_seed_catalog()
    messages = [{"role": "user", "content": (
            f"动态类型：{task_name}\n已确定的动态文案：{post_text}\n主题参考：{theme_desc}\n季节：{season_name}\n"
            f"character_anchor: {character_anchor}\nart_anchor: {art_anchor}\n"
            f"完整可选衣橱：{json.dumps(catalog, ensure_ascii=False)}\n"
            f"近期已发布服饰（按时间先后）：{json.dumps(recent, ensure_ascii=False)}\n"
            f"本次排除的近期服饰：{json.dumps(excluded, ensure_ascii=False)}\n"
            f"原生服饰设计种子：{json.dumps(seeds, ensure_ascii=False)}\n"
            f"{post_scene_instruction(task_name)}\n"
            "每条动态独立设计，不沿用当天首条或上一条动态的着装。近期服饰已从可选衣橱排除，禁止重新选择或用自定义复刻；"
            "在剩余衣橱中选择符合实际活动的款式，晚安睡裙也应轮换；必须优先从 usage_count 最低（尤其是 0 次从未穿过）的合适款式中挑选，严禁反复穿少数几套常用服装！"
            "正文已经发散完成。根据正文结果选择服饰款型。\n"
            "【原设保真模式（重要）】：\n"
            "- 当选中套装的 fidelity_recommended=true（如花嫁、洛丽塔、礼服、芭蕾、斗篷裙、波莱罗、睡裙、国风/节日/特色裙装等原设已经非常精致完整的服装），"
            "强烈推荐开启原设保真模式：设置 preserve_original=true，并将 style_id=null、palette_id=null，仅按需附带 0~2 个兼容 detail_ids，绝不强行改色或混搭毁掉原设！\n"
            "- 仅当选中普通日常基础款且希望换配色/微调剪裁时，设置 preserve_original=false，并从原生种子中选一个最匹配的 style_id、palette_id 和 0~3 个 detail_ids。\n"
            "选择 style 时不要把互斥服装拼在一起；睡裙若未保真也只能配睡裙种子。"
            "文案中的当前实际活动优先于主题参考。主题与实际活动优先于季节；允许跨季节穿搭。"
            "season只是穿搭参考，不是选择限制；不要输出场景分类标签。"
            "结合usage_count优先选合适且少用的款式，兼顾轮换；最终由你决定精确衣橱key。"
            "如果确实没有合适款式或衣橱为空，outfit_key=null，依据角色和画风设计完整服饰的clothing_tags。"
            "scene_tags只含背景、动作、表情、镜头、光照，不含服饰。no_hat由你判断是否不应戴帽子。"
            "只返回JSON：{\"outfit_key\":\"精确衣橱key或null\","
            "\"clothing_tags\":\"仅自定义服饰时填写英文SD tags\","
            "\"preserve_original\":true或false,"
            "\"style_id\":\"原生style的精确id或null\","
            "\"palette_id\":\"原生palette的精确id或null\","
            "\"detail_ids\":[\"原生detail的精确id\"],"
            "\"scene_tags\":\"英文逗号分隔的场景tags\",\"no_hat\":true或false}"
        )}]
    system_prompt = "你负责空间动态的穿搭与配图决策。直接选服装并设计一致的场景，只输出一个JSON对象。"
    response = await llm.chat(messages=messages, system_prompt=system_prompt)
    choice = parse_json_response(response)
    if isinstance(choice.get("outfit_key"), str) and choice["outfit_key"] in excluded:
        # A stale model choice must not silently bypass the exclusion window.
        retry_prompt = "你选择的服饰属于近期排除项，请按上述完整要求重新选择；不得选择近期排除项或用自定义复刻。"
        response = await llm.chat(
            messages=[dict(messages[0], content=messages[0]["content"] + "\n" + retry_prompt)],
            system_prompt=system_prompt)
        choice = parse_json_response(response)
    if not isinstance(choice, dict) or "outfit_key" not in choice:
        raise ValueError("LLM missing outfit_key")
    if (not isinstance(choice.get("scene_tags"), str) or not choice["scene_tags"].strip()
            or type(choice.get("no_hat")) is not bool):
        raise ValueError("LLM missing scene_tags or no_hat")
    key = choice["outfit_key"]
    if isinstance(key, str) and key in candidates:
        result = manager.resolve_qzone_outfit(key)
    elif key is None and isinstance(choice.get("clothing_tags"), str) and choice["clothing_tags"].strip():
        result = {"name": "自动设计", "clothing_tags": choice["clothing_tags"].strip(), "matched_by": "llm_custom"}
    else:
        raise ValueError("LLM returned unknown outfit key or empty custom outfit")
    styles = {item["id"]: item for item in seeds["styles"]}
    palettes = {item["id"]: item for item in seeds["palettes"]}
    details = {item["id"]: item for item in seeds["details"]}

    raw_style_id = choice.get("style_id")
    raw_palette_id = choice.get("palette_id")
    preserve_original = bool(choice.get("preserve_original", False))
    if raw_style_id is not None and raw_style_id not in styles:
        raise ValueError("LLM returned unknown style_id")
    if raw_palette_id is not None and raw_palette_id not in palettes:
        raise ValueError("LLM returned unknown palette_id")
    if preserve_original or (raw_style_id is None and raw_palette_id is None):
        style_obj = None
        palette_obj = None
        preserve_original = True
    else:
        if raw_style_id is None or raw_palette_id is None:
            style_obj = None
            palette_obj = None
            preserve_original = True
        else:
            style_obj = styles[raw_style_id]
            palette_obj = palettes[raw_palette_id]

    detail_ids = choice.get("detail_ids") or []
    if not isinstance(detail_ids, list) or len(detail_ids) > 3 or any(not isinstance(dk, str) or dk not in details for dk in detail_ids):
        raise ValueError("LLM returned invalid detail_ids")
    result["preserve_original"] = preserve_original
    result["design_seeds"] = {"style": style_obj, "palette": palette_obj,
                              "details": [details[dk] for dk in dict.fromkeys(detail_ids)]}
    result.update(scene_tags=choice["scene_tags"].strip(), no_hat=choice["no_hat"])
    return result


async def render_post_outfit(llm, selection, post_text, theme_desc, task_name="日常"):
    """Synthesize the final clothes from the chosen garment (supports preserve_original fidelity mode or seed remix)."""
    seeds = selection.get("design_seeds") or {}
    style_seed = seeds.get("style")
    palette = seeds.get("palette")
    preserve_original = bool(selection.get("preserve_original")) or (style_seed is None or palette is None)

    if preserve_original:
        prompt = (
            f"动态类型：{task_name}\n发散后的最终正文：{post_text}\n"
            f"【主要画面依据：主题原生sd_hint】：{theme_desc}\n"
            f"【已选服饰款型（原设保真模式）】：{selection['name']}\n原设完整服饰tags：{selection['clothing_tags']}\n"
            f"【可选轻点缀细节seeds】：{json.dumps(seeds.get('details') or [], ensure_ascii=False)}\n"
            f"【已理解的场景】：{selection['scene_tags']}\n{post_scene_instruction(task_name)}\n"
            "【原设保真铁律】：完整忠实保留已选衣橱套装的原版剪裁、主体结构、主配色与标志性特征，"
            "严禁私自改色或替换成其他款式！只剥离原服饰 tags 中混杂的背景词（若有），按需轻轻融入兼容小细节，并根据 no_hat 决定是否保留帽子。\n"
            "原生sd_hint是画面的主要基底：保留其地点、物件、构图、动作、光线等与正文相容的细节，"
            "在native_hint_tags中保留这些原生画面信息；补充scene_tags最多三个简短tag，不要重复native_hint_tags。\n"
            "正文明确改变活动时，以正文实际场景为准；clothing_tags只写最终服饰，native_hint_tags与scene_tags只写画面环境动作。\n"
            "只返回JSON：{\"clothing_tags\":\"原设保真后的最终服饰tags\","
            "\"native_hint_tags\":\"保留原生hint主要画面信息的tags\","
            "\"scene_tags\":\"少量补充tags\",\"no_hat\":true或false}"
        )
    else:
        template = style_seed["template"].format(p=palette["primary"], s=palette["secondary"])
        prompt = (
            f"动态类型：{task_name}\n发散后的最终正文：{post_text}\n"
            f"【主要画面依据：主题原生sd_hint】：{theme_desc}\n"
            f"【已选服饰款型】：{selection['name']}\n款型参考tags：{selection['clothing_tags']}\n"
            f"【必须实际使用的原生服饰seed】：{json.dumps(style_seed, ensure_ascii=False)}\n"
            f"【必须实际使用的原生配色seed】：{json.dumps(palette, ensure_ascii=False)}\n"
            f"配色代入后的种子模板：{template}\n"
            f"【已选细节seeds】：{json.dumps(seeds.get('details') or [], ensure_ascii=False)}\n"
            f"【已理解的场景】：{selection['scene_tags']}\n{post_scene_instruction(task_name)}\n"
            "完成可直接提交绘图的英文逗号分隔tags，不是照抄衣橱原tags。"
            "保留已选服饰的主体款型与角色气质，用原生palette重新协调主辅色，"
            "将style的面料、剪裁、层次和兼容details融入一套完整穿搭；种子和款型有出入时自然改写种子以适配款型。"
            "每个配色都明确落到衣服或饰品上，不只写抽象色板名。不得混入另一套互斥服饰，不添加未选择的帽子。"
            "原生sd_hint是画面的主要基底：保留其地点、物件、构图、动作、光线等与正文相容的细节，"
            "在native_hint_tags中保留这些原生画面信息；补充scene_tags只写必要的情绪和发散细节。"
            "整体背景信息约70%-80%来自原生hint，补充约20%-30%，避免另起一个泛化场景。"
            "相容的原生hint片段尽量直接保留，不做无意义同义改写。scene_tags最多三个短tag，"
            "不要重复native_hint_tags，补充总长度不超过原生部分的约三分之一。"
            "正文明确改变活动时，以正文实际场景为准，自然调整冲突的原生提示；原生hint中的服装移入服饰设计或替换为已选款型，不能在背景重复塞服装。"
            "clothing_tags只写最终服饰，native_hint_tags与scene_tags只写画面环境动作。"
            "服饰搭配、背景物件、人物是否戴帽子都由你根据完整语义决定，代码不会再删词、补衣服或替换你的结果。"
            "只返回JSON：{\"clothing_tags\":\"完整且协调的最终服饰tags\","
            "\"native_hint_tags\":\"保留原生hint主要画面信息的tags\","
            "\"scene_tags\":\"少量补充tags\",\"no_hat\":true或false}"
        )
    for attempt in range(2):
        response = await llm.chat(messages=[{"role": "user", "content": prompt}],
                                  system_prompt="你负责把已选服饰与原生服饰、配色、细节种子融合为最终绘图提示词，只输出JSON。")
        try:
            rendered = parse_json_response(response)
            validate_outfit_prompt(rendered, require_native_hint=bool(theme_desc))
            extra = rendered["scene_tags"]
            if len([tag for tag in extra.split(",") if tag.strip()]) > 3:
                raise ValueError("补充scene_tags过长；最多三个简短tag，不重复原生hint")
            return dict(selection, baseline_clothing_tags=selection["clothing_tags"], **rendered)
        except (ValueError, TypeError, AttributeError) as exc:
            if attempt:
                raise
            prompt += f"\n上次输出不符合要求：{exc}。保留完整服饰设计和原生hint，缩短补充后重新输出JSON。"
