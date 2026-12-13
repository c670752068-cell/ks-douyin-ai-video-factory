import base64
import json
import os
import random
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

from .budget_guard import HardQuotaCircuitError, budget_guard, classify_api_error, estimate_micro_yuan
from .config import resolve_alibaba_base_url
from .ffmpeg_utils import extract_audio_wav, extract_keyframes

_WHISPER_MODEL = None
_WHISPER_SIZE_LOADED = None

STYLE_PERSONA_MAP = {
    "seed_grass": "【闺蜜种草安利风】语气像闺蜜淘到便宜实用好货忍不住分享，亲切自然有生活感",
    "promo_excited": "【高能爆款促销风】开头前2秒直接亮性价比反差亮点，节奏紧凑有感染力，让人想马上入手",
    "pain_point": "【实在老铁实测风】不整虚的，从日常使用痛点切入，直接展示它到底多实用好使，接地气有信任感",
    "calm_review": "【质感品质好物风】温和沉稳有质感，细致讲清做工材质与贴心细节，客观不浮夸",
}

PLATFORM_TONE_MAP: Dict[str, Tuple[str, str]] = {
    "auto_multi": (
        "抖快淘通用",
        "【抖快淘一稿多发调性】前2秒直接用画面直观亮点或生活痛点抓人，中段紧凑讲清真实核心体验，结尾自然收束种草；严禁出现单一平台引流词（如“老铁双击”“左下角小黄车”“淘宝逛逛同款”），确保成片可同时发抖音、快手和淘宝光合",
    ),
    "douyin": (
        "抖音带货",
        "【抖音强钩子调性】前2秒必须用强反差痛点或直观结果抓眼球，节奏利落有网感、短句信息密度高，结尾可自然带一句感兴趣去下方购物车看看",
    ),
    "kuaishou": (
        "快手老铁",
        "【快手实在老铁调性】接地气不端着，像熟人面对面掏心窝分享，重点突出抗造耐用、省心划算，少拽生硬专业词",
    ),
    "taobao": (
        "淘宝光合",
        "【淘宝光合实证调性】重真实开箱细节、材质做工与多场景实际上手体验，讲清楚解决什么具体问题，帮正在挑货对比的买家快速下决定",
    ),
}

PROJECT_BRIEF_FILENAMES: Tuple[str, ...] = (
    "项目要点.txt",
    "项目要点.md",
    "卖点要点.txt",
    "商品要点.txt",
    "提示词.txt",
)

TRACK_HINT_MAP = {
    "general": "日常百货实用好物，突出一物多用、省心顺手、性价比高",
    "footwear": "鞋靴/棉拖/穿搭类，突出上脚轻盈舒服、软乎回弹、百搭耐穿（注意画面底部商品完整性）",
    "beauty": "美妆个护类，突出温和肤感、颜值质感、日常打理方便（避免医疗功效词）",
    "digital": "数码小家电/桌面配件，突出功能设计巧思、稳固耐用、提升桌面幸福感",
    "kitchen": "厨房居家美食工具，突出顺手省力、干净好收纳、居家刚需",
    "clothing": "服装穿搭服饰，突出版型显瘦百搭、面料舒服亲肤、日常好搭",
    "pet_snack": "宠物零食（猫条/冻干/肉干/罐头/磨牙棒等），突出毛孩子适口性爱吃、肉质冻干质地、配料简单干净、互动喂食奖励场景",
    "pet_general": "宠物日用好物（猫砂/窝垫/饮水机/玩具等），突出毛孩子用着舒服、铲屎官省心好清理、耐抓耐咬",
    "appliance": "家电/小家电，突出解决日常痛点、真实实测效果（省力/省时/静音/易清洗/操作傻瓜式）与实用质感",
    "home": "家居日用收纳好物，突出省空间、提升居家幸福感与氛围感、免打孔好打理、耐用百搭",
    "food": "人类休闲零食/食品，突出入口口感香气、解馋过瘾、独立包装方便分享",
}

CATEGORY_PROMPT_PROFILES: Dict[str, Dict[str, Any]] = {
    "pet_snack": {
        "key": "pet_snack",
        "label": "宠物零食",
        "selling_focus": "突出适口性（毛孩子抢着吃/挑食也爱吃/一开袋就围过来）、看得见的冻干/肉干/肉泥质地、配料表简单干净、训练奖励/互动喂食/磨牙解馋场景",
        "audience_tone": "必须用养宠口吻（如：铲屎官、家里养猫养狗的、毛孩子、主子），严禁出现“姐妹们自己尝一口/人吃好香/下午茶解馋”等错把宠物零食说成人吃的表述",
        "compliance_rules": "严禁兽药及医疗功效词（治疗、治病、预防疾病、消炎、治皮肤病、改善肠胃病、根治泪痕、增强免疫力等）；严禁编造包装未展示的配料比例或“100%纯肉/0添加任何成分”等绝对化表述",
        "hashtag_hints": ["#宠物零食", "#铲屎官好物", "#猫狗零食推荐"],
        "bottom_subject_hint": True,
        "recommended_personas": ["girl_excited", "cozy_vlog"],
    },
    "pet_general": {
        "key": "pet_general",
        "label": "宠物用品",
        "selling_focus": "突出毛孩子使用舒适度、铲屎官日常省心好清理、除味/防漏/耐抓耐咬等实用体验",
        "audience_tone": "用养宠铲屎官分享真实体验的口吻（铲屎官、毛孩子、主子），亲切实在",
        "compliance_rules": "严禁医疗除菌治病等夸大功效词，严禁编造未展示的材质或检测数据",
        "hashtag_hints": ["#宠物用品", "#养宠好物", "#铲屎官必备"],
        "bottom_subject_hint": True,
        "recommended_personas": ["girl_excited", "cozy_vlog"],
    },
    "appliance": {
        "key": "appliance",
        "label": "家电/小家电",
        "selling_focus": "突出日常真实使用痛点切入、开机/上手实测效果（省时省力/好清洗/操作简单/静音省心/占地小）、做工细节与居家幸福感",
        "audience_tone": "偏实在实测/理智种草口吻，讲清楚到底省了什么事、怎么用顺手，避免空洞尖叫式夸张吹嘘",
        "compliance_rules": "严禁编造画面或原音频未明确展示的功率(W)、容量(L)、续航时长、除菌率99.9%、省电XX%等具体参数；严禁“绝对安全、永不坏、全网第一、国家级”等违禁极限词",
        "hashtag_hints": ["#实用小家电", "#提升幸福感家电", "#家电实测"],
        "bottom_subject_hint": True,
        "recommended_personas": ["crisp_tech", "sunny_guy"],
    },
    "home": {
        "key": "home",
        "label": "家居日用",
        "selling_focus": "突出收纳省空间、提升居家整洁度与氛围感、免打孔/好安装/防水防潮好打理、颜值百搭与高性价比",
        "audience_tone": "居家生活好物分享/整理达人口吻，自然有生活气息",
        "compliance_rules": "严禁编造画面未证明的承重公斤数、材质标准（未看清不得编造“纯实木/食品级304/100%纯棉”等）与极限词",
        "hashtag_hints": ["#家居好物", "#居家收纳", "#提升幸福感好物"],
        "bottom_subject_hint": False,
        "recommended_personas": ["cozy_vlog", "girl_excited"],
    },
    "kitchen": {
        "key": "kitchen",
        "label": "厨房用品",
        "selling_focus": "突出做饭备菜顺手省力、干净好清洗、省台面空间、居家高频刚需",
        "audience_tone": "接地气居家做饭分享口吻，实在不浮夸",
        "compliance_rules": "严禁编造未展示的材质等级（如304/316不锈钢、0涂层等）和医疗保健词",
        "hashtag_hints": ["#厨房好物", "#居家实用", "#做饭神器"],
        "bottom_subject_hint": False,
        "recommended_personas": ["dongbei_sister", "cozy_vlog"],
    },
    "food": {
        "key": "food",
        "label": "零食食品",
        "selling_focus": "突出酥脆/软糯/香气等真实口感、追剧办公解馋场景、独立包装方便吃、性价比高",
        "audience_tone": "吃货安利口吻，活泼有食欲感",
        "compliance_rules": "严禁减肥瘦身、降糖降脂、养胃治病等保健医疗宣传，严禁编造未展示的配料和产地",
        "hashtag_hints": ["#解馋零食", "#美食分享", "#吃货安利"],
        "bottom_subject_hint": False,
        "recommended_personas": ["girl_excited", "dongbei_sister"],
    },
    "footwear": {
        "key": "footwear",
        "label": "鞋靴穿搭",
        "selling_focus": "突出上脚轻盈舒服、软乎回弹、防滑耐穿、百搭显脚小",
        "audience_tone": "日常穿搭试穿分享口吻",
        "compliance_rules": "严禁编造医疗矫形功效及极限词",
        "hashtag_hints": ["#鞋靴分享", "#百搭好穿", "#日常穿搭"],
        "bottom_subject_hint": True,
        "recommended_personas": ["girl_excited", "cozy_vlog"],
    },
    "beauty": {
        "key": "beauty",
        "label": "美妆个护",
        "selling_focus": "突出温和肤感、使用方便、颜值质感与日常打理省心",
        "audience_tone": "闺蜜日常护肤彩妆安利口吻",
        "compliance_rules": "严禁医疗/药妆功效词（祛斑、生发、消炎治痘、抗衰老根治等）和极限词",
        "hashtag_hints": ["#好物分享", "#日常个护", "#高颜值好物"],
        "bottom_subject_hint": False,
        "recommended_personas": ["girl_excited", "cozy_vlog"],
    },
    "digital": {
        "key": "digital",
        "label": "数码3C",
        "selling_focus": "突出结构巧思、稳固耐用、兼容性与桌面效率提升",
        "audience_tone": "干脆利落的数码测评博主口吻",
        "compliance_rules": "严禁编造画面未展示的电池容量、快充瓦数、芯片型号等参数和极限词",
        "hashtag_hints": ["#数码好物", "#桌面搭配", "#实用数码"],
        "bottom_subject_hint": False,
        "recommended_personas": ["crisp_tech", "sunny_guy"],
    },
    "clothing": {
        "key": "clothing",
        "label": "服装服饰",
        "selling_focus": "突出版型显瘦遮肉、面料亲肤舒服、日常百搭耐穿",
        "audience_tone": "闺蜜试穿穿搭种草口吻",
        "compliance_rules": "严禁编造未展示的面料成分比例（如100%纯棉/真丝/羊绒）和极限词",
        "hashtag_hints": ["#日常穿搭", "#显瘦百搭", "#平价好物"],
        "bottom_subject_hint": False,
        "recommended_personas": ["girl_excited", "cozy_vlog"],
    },
    "general": {
        "key": "general",
        "label": "通用百货",
        "selling_focus": "突出一物多用、省心顺手、细节贴心与高性价比",
        "audience_tone": "像闺蜜/老铁随口安利实用好货，亲切接地气",
        "compliance_rules": "严禁极限违禁词（全网第一、最便宜、绝对、国家级、顶级、100%）与编造画面未展示的参数",
        "hashtag_hints": ["#实用好物", "#好物分享", "#居家好物"],
        "bottom_subject_hint": False,
        "recommended_personas": ["girl_excited", "dongbei_sister", "cozy_vlog"],
    },
}

_PET_SNACK_KWS = (
    "宠物零食", "猫零食", "狗零食", "猫条", "冻干", "肉干", "鸡肉干", "鸭肉干", "鸡胸肉",
    "牛肉粒", "肉粒", "磨牙棒", "洁齿骨", "猫罐头", "狗罐头", "主食罐", "零食罐",
    "小鱼干", "蛋黄冻干", "宠物饼干", "营养膏", "化毛膏", "羊奶粉", "猫布丁", "火腿肠",
    "猫粮", "狗粮", "犬粮", "拌粮", "肉松",
)
_PET_GENERAL_KWS = (
    "宠物", "猫咪", "狗狗", "猫砂", "猫窝", "狗窝", "猫抓板", "猫爬架", "牵引绳",
    "宠物碗", "猫碗", "狗碗", "饮水机", "逗猫棒", "铲屎", "航空箱", "宠物包", "尿垫", "猫厕所",
)
_APPLIANCE_KWS = (
    "家电", "小家电", "大家电", "空气炸锅", "吹风机", "电吹风", "扫地机", "洗地机", "吸尘器",
    "除螨仪", "挂烫机", "电熨斗", "电饭煲", "电煮锅", "电热锅", "破壁机", "豆浆机", "榨汁机",
    "咖啡机", "微波炉", "电烤箱", "烤箱", "电磁炉", "电陶炉", "加湿器", "除湿机", "净化器",
    "电风扇", "落地扇", "循环扇", "暖风机", "取暖器", "小太阳", "空调", "冰箱", "洗衣机",
    "烘干机", "干衣机", "热水器", "电水壶", "烧水壶", "养生壶", "剃须刀", "电动牙刷", "冲牙器",
    "绞肉机", "酸奶机", "早餐机", "三明治机", "投影仪", "电饼铛", "电压力锅", "电炖锅", "蒸蛋器",
)
_HOME_KWS = (
    "家居", "收纳", "置物架", "衣架", "鞋架", "地毯", "地垫", "窗帘", "四件套", "被套", "枕头",
    "台灯", "小夜灯", "氛围灯", "垃圾桶", "纸巾盒", "挂钩", "抹布", "拖把", "扫把", "脸盆",
    "香薰", "抱枕", "坐垫", "防尘罩", "收纳盒", "收纳箱", "收纳袋", "桌面整理",
)
_KITCHEN_KWS = ("厨房", "锅铲", "菜板", "砧板", "削皮", "保鲜膜", "饭盒", "碗碟", "餐具", "调料瓶", "油壶", "洗菜篮")
_FOOTWEAR_KWS = ("鞋", "拖鞋", "棉拖", "凉鞋", "靴", "运动鞋", "帆布鞋", "洞洞鞋")
_BEAUTY_KWS = ("美妆", "护肤", "个护", "洗面奶", "面霜", "口红", "粉底", "防晒", "洗发水", "沐浴露", "护手霜", "面膜", "化妆刷", "粉扑")
_DIGITAL_KWS = ("数码", "3c", "耳机", "充电宝", "数据线", "手机壳", "手机支架", "键盘", "鼠标", "音响", "插排", "充电头")
_CLOTHING_KWS = ("服饰", "服装", "穿搭", "T恤", "卫衣", "外套", "裤子", "连衣裙", "袜子", "内衣", "睡衣")
_FOOD_KWS = ("零食食品", "零食", "美食", "饼干", "薯片", "辣条", "坚果", "果干", "糖果", "巧克力", "面包", "糕点", "饮品", "奶茶", "螺蛳粉")


def _has_any(text: str, keywords: Tuple[str, ...]) -> bool:
    return any(k in text for k in keywords)


def resolve_platform_tone(cfg: Dict[str, Any]) -> Tuple[str, str, str]:
    """Returns (platform_key, platform_label, tone_instruction) for Layer 3 platform adaptation."""
    key = str(cfg.get("platform_preset") or "auto_multi").strip().lower()
    if key not in PLATFORM_TONE_MAP:
        key = "auto_multi"
    label, instruction = PLATFORM_TONE_MAP[key]
    return key, label, instruction


def _read_text_auto_encoding(fp: Path, max_chars: int = 600) -> str:
    """Reads UTF-8 / UTF-8-BOM / Windows GBK/GB18030 text cleanly and strips `#` comment lines."""
    try:
        raw = fp.read_bytes()
    except OSError:
        return ""
    text = ""
    for enc in ("utf-8-sig", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        text = raw.decode("utf-8", errors="ignore")

    lines: List[str] = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or s.startswith("//"):
            continue
        lines.append(s)
    joined = "；".join(lines)
    joined = re.sub(r"[；;]{2,}", "；", joined).strip("；; ")
    return joined[:max_chars]


def _find_brief_file_in_dir(folder: Path) -> Optional[Path]:
    if not folder or not folder.is_dir():
        return None
    try:
        entries = {p.name.casefold(): p for p in folder.iterdir() if p.is_file()}
    except OSError:
        return None
    for target in PROJECT_BRIEF_FILENAMES:
        hit = entries.get(target.casefold())
        if hit is not None:
            return hit
    return None


def load_project_brief_for_video(
    video_path: Optional[Path],
    work_folder: Optional[Path] = None,
) -> Tuple[str, str]:
    """
    Layer 2 per-project / per-item brief loader.
    Search order:
      1. `<video_stem>.要点.txt` / `<video_stem>.prompt.txt` next to the video
      2. `项目要点.txt` (or alias) inside `video_path.parent` (product subfolder)
      3. `项目要点.txt` (or alias) inside `work_folder` (or `video_path.parent.parent`)
    Returns `(brief_text, source_label)`.
    """
    if video_path is not None:
        vp = Path(video_path)
        parent = vp.parent
        if parent.is_dir():
            for suffix in (".要点.txt", ".prompt.txt"):
                per_vid = parent / f"{vp.stem}{suffix}"
                if per_vid.is_file():
                    txt = _read_text_auto_encoding(per_vid)
                    if txt:
                        return txt, per_vid.name

            hit_sub = _find_brief_file_in_dir(parent)
            if hit_sub is not None:
                txt = _read_text_auto_encoding(hit_sub)
                if txt:
                    rel = f"{parent.name}/{hit_sub.name}" if (work_folder and parent.resolve() != Path(work_folder).resolve()) else hit_sub.name
                    return txt, rel

        anc_candidates: List[Path] = []
        if work_folder is not None:
            anc_candidates.append(Path(work_folder))
        elif parent.parent and parent.parent != parent:
            anc_candidates.append(parent.parent)
        seen_dirs = {parent.resolve()} if parent.exists() else set()
        for anc in anc_candidates:
            try:
                anc_res = anc.resolve()
            except OSError:
                continue
            if anc_res in seen_dirs or not anc.is_dir():
                continue
            seen_dirs.add(anc_res)
            hit_root = _find_brief_file_in_dir(anc)
            if hit_root is not None:
                txt = _read_text_auto_encoding(hit_root)
                if txt:
                    return txt, hit_root.name
    elif work_folder is not None:
        hit = _find_brief_file_in_dir(Path(work_folder))
        if hit is not None:
            txt = _read_text_auto_encoding(hit)
            if txt:
                return txt, hit.name
    return "", ""


def resolve_project_brief(
    cfg: Dict[str, Any],
    video_path: Optional[Path] = None,
    work_folder: Optional[Path] = None,
) -> Tuple[str, str]:
    """Combines folder `项目要点.txt` (product-specific) + UI `project_brief` (batch extra note)."""
    wf = work_folder
    if wf is None and cfg.get("work_folder"):
        try:
            wf = Path(str(cfg["work_folder"])).expanduser()
        except OSError:
            wf = None
    file_txt, file_src = load_project_brief_for_video(video_path, wf)
    ui_txt = re.sub(r"\s+", " ", str(cfg.get("project_brief") or "")).strip()[:400]

    if file_txt and ui_txt:
        if ui_txt in file_txt:
            return file_txt, file_src
        return f"{file_txt}；补充要求：{ui_txt}", f"{file_src}+界面要点"
    if file_txt:
        return file_txt, file_src
    if ui_txt:
        return ui_txt, "界面要点"
    return "", ""


def scan_folder_project_briefs(work_folder: Path, include_subfolders: bool = True) -> Dict[str, Any]:
    """Scans `work_folder` and 1st-level subfolders for `项目要点.txt` files so UI can display live detection."""
    root = Path(work_folder).expanduser()
    if not root.is_dir():
        return {"count": 0, "files": []}
    found: List[Dict[str, str]] = []
    root_hit = _find_brief_file_in_dir(root)
    if root_hit is not None:
        txt = _read_text_auto_encoding(root_hit, max_chars=160)
        if txt:
            found.append({"rel": root_hit.name, "path": str(root_hit.resolve()), "preview": txt})
    if include_subfolders:
        try:
            names = sorted(os.listdir(root))
        except OSError:
            names = []
        for nm in names:
            if nm.startswith(".") or nm in ("制作成功", "制作失败"):
                continue
            sub = root / nm
            if sub.is_dir() and not sub.is_symlink():
                sub_hit = _find_brief_file_in_dir(sub)
                if sub_hit is not None:
                    txt = _read_text_auto_encoding(sub_hit, max_chars=160)
                    if txt:
                        found.append({"rel": f"{nm}/{sub_hit.name}", "path": str(sub_hit.resolve()), "preview": txt})
    return {"count": len(found), "files": found[:20]}


def build_project_brief_template(niche: str = "") -> str:
    """Builds a ready-to-edit UTF-8 `项目要点.txt` template tailored to the selected category."""
    n = (niche or "").strip()
    header = (
        "# 项目专属要点配置文件（以 # 开头的说明行会自动忽略，直接修改下方内容并保存即可）\n"
        "# 放于当前工作文件夹（对整批生效）或某个单品子文件夹内（仅对该单品生效，优先级更高）\n\n"
    )
    if "宠物" in n:
        return header + (
            "核心商品名称：冻干鸡肉粒（猫狗通用）\n"
            "主打核心卖点：大块纯肉看得见、挑食毛孩子抢着吃、可直接喂或泡水骗喝水拌粮\n"
            "目标受众称呼：家里养猫养狗的铲屎官\n"
            "避坑与禁说项：不要提具体价格和克数；严禁说治病、改善肠胃或人能吃\n"
        )
    if "家电" in n and "家居" not in n:
        return header + (
            "核心商品名称：家用多功能空气炸锅\n"
            "主打核心卖点：免翻面受热均匀、少油健康解馋、不粘内胆一冲即净、旋钮操作老人也会用\n"
            "目标受众称呼：平时爱在家做美食、怕麻烦懒得刷锅的朋友\n"
            "避坑与禁说项：不要虚构具体功率瓦数或容量升数（除非画面明确拍到）；不要提具体价格\n"
        )
    if "家居" in n:
        return header + (
            "核心商品名称：可折叠透明收纳箱\n"
            "主打核心卖点：换季衣服一目了然好找、叠放稳固省衣柜空间、不用时折叠不占地\n"
            "目标受众称呼：家里衣服多、想做衣柜收纳整理的姐妹\n"
            "避坑与禁说项：不要编造承重多少斤或材质等级；不要提具体价格\n"
        )
    return header + (
        "核心商品名称：（在这里填真实商品名，如：高速负离子吹风机）\n"
        "主打核心卖点：（填2~3个最打动买家的核心卖点，AI会重点围绕这些点写口播）\n"
        "目标受众称呼：（如：长发女生 / 宝妈 / 租房党 / 养猫铲屎官）\n"
        "避坑与禁说项：（如：不要提价格、不要虚构参数）\n"
    )


def resolve_prompt_profile(
    cfg: Dict[str, Any],
    product_meta: Optional[Dict[str, str]] = None,
    video_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Resolves the most specific Qwen prompt profile from UI publish_niche + folder/filename + legacy ecommerce_track."""
    niche = str(cfg.get("publish_niche") or "").strip()
    meta_parts: List[str] = []
    if product_meta:
        meta_parts.append(str(product_meta.get("product_name") or ""))
        meta_parts.append(str(product_meta.get("raw_hint") or ""))
    if video_path is not None:
        vp = Path(video_path)
        meta_parts.append(vp.stem)
        meta_parts.extend(list(vp.parent.parts)[-4:])
    signal = " ".join(meta_parts).lower()

    # 1. Explicit UI publish_niche (with smart sub-category refinement for broad niches)
    if niche:
        n_low = niche.lower()
        if "宠物零食" in niche:
            return dict(CATEGORY_PROMPT_PROFILES["pet_snack"])
        if "宠物" in niche or "萌宠" in niche:
            if _has_any(signal, _PET_SNACK_KWS):
                return dict(CATEGORY_PROMPT_PROFILES["pet_snack"])
            return dict(CATEGORY_PROMPT_PROFILES["pet_general"])
        if niche in ("家电", "小家电", "大家电") or ("家电" in niche and "家居" not in niche):
            return dict(CATEGORY_PROMPT_PROFILES["appliance"])
        if niche in ("家居", "家居日用", "家装") or ("家居" in niche and "家电" not in niche):
            if _has_any(signal, _APPLIANCE_KWS):
                return dict(CATEGORY_PROMPT_PROFILES["appliance"])
            return dict(CATEGORY_PROMPT_PROFILES["home"])
        if "家居家电" in niche:
            if _has_any(signal, _APPLIANCE_KWS):
                return dict(CATEGORY_PROMPT_PROFILES["appliance"])
            return dict(CATEGORY_PROMPT_PROFILES["home"])
        if "厨房" in niche:
            if _has_any(signal, _APPLIANCE_KWS):
                return dict(CATEGORY_PROMPT_PROFILES["appliance"])
            return dict(CATEGORY_PROMPT_PROFILES["kitchen"])
        if "零食" in niche or "食品" in niche or "美食" in niche:
            if _has_any(signal, _PET_SNACK_KWS) or _has_any(signal, _PET_GENERAL_KWS):
                return dict(CATEGORY_PROMPT_PROFILES["pet_snack"])
            return dict(CATEGORY_PROMPT_PROFILES["food"])
        if "鞋" in niche:
            if _has_any(signal, _FOOTWEAR_KWS):
                return dict(CATEGORY_PROMPT_PROFILES["footwear"])
            return dict(CATEGORY_PROMPT_PROFILES["clothing"])
        if "服饰" in niche or "服装" in niche or "穿搭" in niche:
            if _has_any(signal, _FOOTWEAR_KWS):
                return dict(CATEGORY_PROMPT_PROFILES["footwear"])
            return dict(CATEGORY_PROMPT_PROFILES["clothing"])
        if "美妆" in niche or "个护" in niche or "护肤" in niche:
            return dict(CATEGORY_PROMPT_PROFILES["beauty"])
        if "数码" in n_low or "3c" in n_low:
            if _has_any(signal, _APPLIANCE_KWS):
                return dict(CATEGORY_PROMPT_PROFILES["appliance"])
            return dict(CATEGORY_PROMPT_PROFILES["digital"])

    # 2. Auto-detect from folder path & product metadata when publish_niche is blank or custom
    if signal.strip():
        if _has_any(signal, _PET_SNACK_KWS):
            return dict(CATEGORY_PROMPT_PROFILES["pet_snack"])
        if _has_any(signal, _PET_GENERAL_KWS):
            return dict(CATEGORY_PROMPT_PROFILES["pet_general"])
        if _has_any(signal, _APPLIANCE_KWS):
            return dict(CATEGORY_PROMPT_PROFILES["appliance"])
        if _has_any(signal, _FOOTWEAR_KWS):
            return dict(CATEGORY_PROMPT_PROFILES["footwear"])
        if _has_any(signal, _KITCHEN_KWS):
            return dict(CATEGORY_PROMPT_PROFILES["kitchen"])
        if _has_any(signal, _HOME_KWS):
            return dict(CATEGORY_PROMPT_PROFILES["home"])
        if _has_any(signal, _BEAUTY_KWS):
            return dict(CATEGORY_PROMPT_PROFILES["beauty"])
        if _has_any(signal, _DIGITAL_KWS):
            return dict(CATEGORY_PROMPT_PROFILES["digital"])
        if _has_any(signal, _CLOTHING_KWS):
            return dict(CATEGORY_PROMPT_PROFILES["clothing"])
        if _has_any(signal, _FOOD_KWS):
            return dict(CATEGORY_PROMPT_PROFILES["food"])

    # 3. Legacy ecommerce_track fallback
    legacy_track = str(cfg.get("ecommerce_track") or "general").strip()
    if legacy_track in CATEGORY_PROMPT_PROFILES and legacy_track != "general":
        return dict(CATEGORY_PROMPT_PROFILES[legacy_track])
    return dict(CATEGORY_PROMPT_PROFILES["general"])

KUAISHOU_PERSONA_HOOKS = [
    "【省钱平替反问风】开头用性价比反差提问留人，语气像闺蜜淘到便宜好货忍不住分享",
    "【实在老铁实测风】不整虚的，直接上来展示它到底多实用、解决啥痛点，接地气有信任感",
    "【高颜值惊喜种草风】刚拆快递就被颜值和质感惊艳到，口语活泼自然",
    "【居家日常刚需风】从日常居家生活场景切入，自然带出舒服好用的真实体验",
    "【后悔没早买分享风】用生活化聊天口吻讲拿到手试了一下真香，节奏紧凑不拖泥带水",
    "【快节奏卖点直给风】前2秒直接亮核心亮点，每句话一个实在卖点，干脆利落",
]


def sanitize_filename(name: str, max_len: int = 48) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "", name).strip()
    cleaned = re.sub(r"\s+", "_", cleaned)
    return (cleaned[:max_len] or "好物视频").strip("._ ")


def parse_product_meta_from_filename(video_path: Path, parent_group: Optional[str] = None) -> Dict[str, str]:
    stem = video_path.stem
    product_id = ""
    # 2.1V Fix F01: Real e-commerce SKU/Item IDs are >= 6 digits; never mistake 001/012 sequence numbers for product IDs!
    m_id = re.match(r"^(\d{6,20})[_\-\s]+(.+)$", stem)
    if m_id:
        product_id = m_id.group(1)
        rest = m_id.group(2)
    else:
        rest = stem

    hashtags = re.findall(r"#([^\s#_❗!？?，,。～~😍🐷]+)", rest)
    clean_desc = re.sub(r"#[^\s#_]+", " ", rest)
    clean_desc = re.sub(r"[_\-]+", " ", clean_desc).strip()

    if parent_group and parent_group not in ("input", "videos"):
        product_name = parent_group
    elif hashtags:
        generic = {
            "好物分享", "日常好物分享", "平价实用好物", "实用主义好物", "神奇好物",
            "快手好物", "居家好物", "种草", "可爱到犯规", "晒晒今天穿的鞋",
        }
        specific = [h for h in hashtags if h not in generic and len(h) <= 10]
        product_name = specific[0] if specific else (clean_desc[:10] or "实用好物")
    else:
        product_name = clean_desc[:12] if clean_desc else "实用好物"

    # Strip emoji from product_name used in file prefix for maximum publisher software compatibility
    clean_pname = re.sub(r"[^\w\u4e00-\u9fff\-]", "", product_name)[:14] or "好物"
    product_prefix = f"{product_id}_{clean_pname}" if product_id else clean_pname
    return {
        "product_id": product_id,
        "product_name": clean_pname,
        "product_prefix": sanitize_filename(product_prefix),
        "raw_hint": f"{clean_desc} {' '.join(hashtags)}".strip()[:220],
    }


def transcribe_local_whisper(video_path: Path, work_dir: Path, model_size: str = "base") -> str:
    global _WHISPER_MODEL, _WHISPER_SIZE_LOADED
    wav_path = work_dir / "orig_audio.wav"
    if not extract_audio_wav(video_path, wav_path):
        return ""
    try:
        from faster_whisper import WhisperModel
        if _WHISPER_MODEL is None or _WHISPER_SIZE_LOADED != model_size:
            try:
                _WHISPER_MODEL = WhisperModel(model_size, device="cuda", compute_type="float16")
            except Exception:
                _WHISPER_MODEL = WhisperModel(model_size, device="cpu", compute_type="int8")
            _WHISPER_SIZE_LOADED = model_size
        segments, _ = _WHISPER_MODEL.transcribe(str(wav_path), language="zh", beam_size=2, vad_filter=True)
        texts = [seg.text.strip() for seg in segments if seg.text and seg.text.strip()]
        return "，".join(texts)
    except Exception:
        return ""


def _parse_json_lenient(raw_txt: str) -> Optional[Dict[str, Any]]:
    """Resilient JSON extractor that tolerates markdown fences, trailing commas, and unquoted #hashtags."""
    if not raw_txt:
        return None
    txt = raw_txt.strip()
    txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"\s*```$", "", txt)
    m = re.search(r"\{[\s\S]*\}", txt)
    if not m:
        return None
    cand = m.group(0)

    # Attempt 1: strict JSON
    try:
        obj = json.loads(cand)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    # Attempt 2: repair common LLM JSON quirks (unquoted #hashtags, trailing commas, smart quotes, raw newlines)
    repaired = cand
    repaired = re.sub(r'([\[,]\s*)(#[^\s,\]"\'\uFF0C]+)', r'\1"\2"', repaired)
    repaired = re.sub(r",\s*([}\]])", r"\1", repaired)
    repaired = repaired.replace("\r\n", "\\n").replace("\n", " ")
    try:
        obj = json.loads(repaired)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    # Attempt 3: regex field extraction for title / hashtags / script_lines
    title_m = re.search(r'"title"\s*:\s*"([^"]+)"', cand)
    lines_m = re.search(r'"script_lines"\s*:\s*\[([\s\S]*?)\]', cand)
    tags_m = re.search(r'"hashtags"\s*:\s*\[([\s\S]*?)\]', cand)
    if title_m or lines_m:
        lines: List[str] = []
        if lines_m:
            lines = [x.strip() for x in re.findall(r'"([^"]+)"', lines_m.group(1)) if x.strip()]
        tags: List[str] = []
        if tags_m:
            tags = [x.strip().strip('"\'') for x in re.split(r"[,，]", tags_m.group(1)) if x.strip().strip('"\'')]
        return {
            "title": title_m.group(1).strip() if title_m else "",
            "hashtags": tags,
            "script_lines": lines,
        }
    return None


def _call_chat_with_fallback(
    client: Any,
    candidate_models: List[str],
    messages: List[Dict[str, Any]],
    max_tokens: int = 500,
    temperature: float = 0.7,
    json_mode: bool = False,
) -> Tuple[str, str, int, int]:
    """Returns (text, model_used, prompt_tokens, completion_tokens). Trips circuit immediately on 429 quota / 401 / 403!"""
    circuit_msg = budget_guard.check_circuit()
    if circuit_msg:
        raise HardQuotaCircuitError(f"熔断保护生效中（已停止重复扣费请求）：{circuit_msg}")

    last_err = None
    seen = []
    for m in candidate_models:
        if not m or m in seen:
            continue
        seen.append(m)
        kwargs: Dict[str, Any] = {
            "model": m,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "extra_body": {"enable_thinking": False},
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        try:
            resp = client.chat.completions.create(**kwargs)
            txt = (resp.choices[0].message.content or "").strip()
            usage = getattr(resp, "usage", None)
            p_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
            c_tok = int(getattr(usage, "completion_tokens", 0) or 0)
            if txt:
                return txt, m, p_tok, c_tok
        except Exception as e1:
            act = classify_api_error(e1)
            if act in ("OPEN_QUOTA_CIRCUIT", "PAUSE_CREDENTIAL"):
                budget_guard.trip_circuit(str(e1)[:160])
                raise HardQuotaCircuitError(f"API 额度耗尽或密钥鉴权失败，已立即熔断（0次无效重试）：{str(e1)[:150]}") from e1
            # Only retry without optional kwargs on parameter errors, never on quota/auth errors!
            try:
                resp = client.chat.completions.create(
                    model=m,
                    messages=messages,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
                txt = (resp.choices[0].message.content or "").strip()
                usage = getattr(resp, "usage", None)
                p_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
                c_tok = int(getattr(usage, "completion_tokens", 0) or 0)
                if txt:
                    return txt, m, p_tok, c_tok
            except Exception as e2:
                act2 = classify_api_error(e2)
                if act2 in ("OPEN_QUOTA_CIRCUIT", "PAUSE_CREDENTIAL"):
                    budget_guard.trip_circuit(str(e2)[:160])
                    raise HardQuotaCircuitError(f"API 额度耗尽或密钥鉴权失败，已立即熔断：{str(e2)[:150]}") from e2
                last_err = e2
    raise RuntimeError(f"模型调用失败 ({seen}): {last_err}")


def analyze_video_with_qwen_vl(
    video_path: Path,
    work_dir: Path,
    dashscope_api_key: str,
    cfg: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Extracts 4 keyframes and uses Alibaba Qwen multimodal model (e.g. qwen3.8-flash / qwen3.7-plus / qwen-vl-plus)
    to extract BOTH:
      1. Accurate product selling points & original caption meaning
      2. Spatial layout (`product_at_bottom`, `has_old_subtitle`, `old_subtitle_y_pct`) so shoes/floor items
         are never chopped off while old burned-in captions are cleanly blurred/cropped!
    """
    default_layout = {
        "summary": "",
        "has_old_subtitle": True,
        "old_subtitle_y_pct": 0.78,
        "product_at_bottom": False,
        "vl_model_used": "",
    }
    if not dashscope_api_key:
        return default_layout

    frames = extract_keyframes(video_path, work_dir / "keyframes", count=4)
    if not frames:
        return default_layout

    # Stitch 4 keyframes into a single compact 2x2 grid (~45KB) so Qwen-VL responds in ~1.5s!
    from PIL import Image
    imgs = [Image.open(fp).convert("RGB").resize((360, 640)) for fp in frames[:4]]
    while len(imgs) < 4:
        imgs.append(imgs[-1])
    grid = Image.new("RGB", (720, 1280))
    grid.paste(imgs[0], (0, 0))
    grid.paste(imgs[1], (360, 0))
    grid.paste(imgs[2], (0, 640))
    grid.paste(imgs[3], (360, 640))
    grid_path = work_dir / "keyframes" / "grid_2x2.jpg"
    grid.save(str(grid_path), format="JPEG", quality=78)
    b64 = base64.b64encode(grid_path.read_bytes()).decode("ascii")

    from openai import OpenAI
    base_url = resolve_alibaba_base_url(dashscope_api_key, cfg.get("dashscope_base_url", "auto"))
    client = OpenAI(api_key=dashscope_api_key, base_url=base_url, timeout=18.0)

    content_blocks: List[Dict[str, Any]] = [
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        {
            "type": "text",
            "text": (
                "这是同一款带货短视频按左上、右上、左下、右下拼接的4张关键帧。请分析每个单格画面并严格只输出如下 JSON（不要解释）：\n"
                "{\n"
                '  "summary": "80字内概括商品名称、外观材质特点与展示的真实卖点",\n'
                '  "has_old_subtitle": true或false(单格画面中下部是否有原视频自带的中文硬字幕),\n'
                '  "old_subtitle_y_pct": 0.78(单格画面内原字幕中心距离该单格顶部的高度比例0.0~1.0),\n'
                '  "product_at_bottom": true或false(单格画面底部78%~95%区域是否有核心主体：如穿在脚上的鞋子/拖鞋、在地面吃零食的猫狗/宠物碗、落地家电如扫地机/落地扇/垃圾桶、地毯等；桌面中上部小摆件填false，底部有核心主体填true)\n'
                "}"
            ),
        },
    ]

    candidates = [
        cfg.get("qwen_vl_model", "qwen3.8-flash"),
        "qwen3.8-flash",
        "qwen3.7-plus",
    ]
    raw_txt, used_m, _, _ = _call_chat_with_fallback(
        client,
        candidates,
        [{"role": "user", "content": content_blocks}],
        max_tokens=320,
        temperature=0.2,
        json_mode=True,
    )

    data = _parse_json_lenient(raw_txt)
    if data:
        try:
            y_pct = float(data.get("old_subtitle_y_pct", 0.78))
            y_pct = max(0.55, min(0.92, y_pct))
            return {
                "summary": str(data.get("summary", "")).strip(),
                "has_old_subtitle": bool(data.get("has_old_subtitle", True)),
                "old_subtitle_y_pct": y_pct,
                "product_at_bottom": bool(data.get("product_at_bottom", False)),
                "vl_model_used": used_m,
            }
        except Exception:
            pass

    default_layout["summary"] = raw_txt[:180]
    default_layout["vl_model_used"] = used_m
    return default_layout


def generate_kuaishou_copy(
    product_meta: Dict[str, str],
    visual_summary: str,
    orig_transcript: str,
    target_sec: float,
    cfg: Dict[str, Any],
    variant_idx: int = 1,
    rng: Optional[random.Random] = None,
    video_path: Optional[Path] = None,
    work_folder: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Adapts script length seamlessly from 8~10s short videos (3~4 snappy lines)
    up to 45s detailed review videos (8~10 lines), powered by Alibaba Qwen or DeepSeek.
    """
    r = rng or random.Random()
    style_key = str(cfg.get("copy_style") or "").strip()
    if style_key in STYLE_PERSONA_MAP:
        persona = STYLE_PERSONA_MAP[style_key]
    else:
        persona = KUAISHOU_PERSONA_HOOKS[(variant_idx + r.randint(0, 99)) % len(KUAISHOU_PERSONA_HOOKS)]
    profile = resolve_prompt_profile(cfg, product_meta=product_meta, video_path=video_path)
    plat_key, plat_label, plat_tone = resolve_platform_tone(cfg)
    proj_brief, proj_brief_src = resolve_project_brief(cfg, video_path=video_path, work_folder=work_folder)
    track_hint = f"{profile['label']}：{profile['selling_focus']}"

    # Support 7s~42s adaptive duration (e.g. 10s source video -> ~9s punchy 3-line script!)
    target_clamped = max(6.8, min(42.0, target_sec))
    target_chars = max(24, int(round(target_clamped * 4.2)))
    num_lines = max(2, min(11, int(round(target_chars / 12.5))))

    provider = cfg.get("llm_provider", "qwen")
    dashscope_key = (cfg.get("dashscope_api_key") or "").strip()
    deepseek_key = (cfg.get("deepseek_api_key") or "").strip()

    use_ali = (provider == "qwen" and dashscope_key) or (not deepseek_key and dashscope_key)
    use_ds = (provider == "deepseek" and deepseek_key) or (not dashscope_key and deepseek_key)

    if provider != "offline" and (use_ali or use_ds):
        from openai import OpenAI
        if use_ali:
            base_url = resolve_alibaba_base_url(dashscope_key, cfg.get("dashscope_base_url", "auto"))
            client = OpenAI(api_key=dashscope_key, base_url=base_url, timeout=35.0)
            candidates = [
                cfg.get("qwen_model", "qwen3.7-plus"),
                "qwen3.8-flash",
                "qwen3.7-plus",
                "qwen-plus",
            ]
        else:
            base_url = cfg.get("deepseek_base_url", "https://api.deepseek.com")
            client = OpenAI(api_key=deepseek_key, base_url=base_url, timeout=35.0)
            candidates = [cfg.get("deepseek_model", "deepseek-chat"), "deepseek-chat"]

        sys_prompt = (
            "你是快手和抖音千万级好物带货短视频金牌口播编导。请根据商品真实信息创作一条100%过原创查重、听起来像真人闺蜜/老铁随口安利的种草口播稿和短标题。\n"
            "严格要求：\n"
            "1. 【去机器感核心】必须用连贯、有呼吸感的生活大白话（适当带“说实话、你看、哇塞、真的、呀、呢”等自然口语词），严禁写成四字/七字电报体或说明书排比句！\n"
            "2. 与原文案用词差异度大于65%（重做吸睛开头钩子），但商品外观和真实功能必须100%一致；\n"
            "3. 严禁出现违禁极限词（如：全网第一、最便宜、绝对、国家级、顶级、100%）；\n"
            f"4. 本条视频目标时长约 {target_clamped:.1f} 秒！全文总字数严格控制在 {target_chars} 字左右，按自然说话气口拆成 {num_lines} 句单行短句（每句 9~14 个字，前后句之间语气要连贯顺畅！）；\n"
            "5. 只输出合法 JSON：\n"
            '{"title": "12到20字吸睛短标题(不含话题和表情)", "hashtags": ["#话题1", "#话题2", "#话题3"], "script_lines": ["连贯口语短句1", "连贯口语短句2"]}'
        )
        brief_block = (
            f"【第2层·本项目专属要点（最高优先级，必须围绕此要点展开且严禁违背）】：{proj_brief}\n"
            if proj_brief
            else ""
        )
        user_prompt = (
            f"【第1层·类目赛道底座】：{track_hint}\n"
            f"【受众称呼与语气】：{profile['audience_tone']}\n"
            f"【品类合规红线】：{profile['compliance_rules']}\n"
            f"{brief_block}"
            f"【第3层·目标平台调性】：{plat_tone}\n"
            f"【风格角度】：{persona}\n"
            f"【商品名称与原标题提示】：{product_meta.get('raw_hint') or product_meta.get('product_name')}\n"
            f"【AI视觉看片提取的真实卖点】：{visual_summary or '实物细节展示'}\n"
            f"【原音频参考(严禁照抄原句)】：{orig_transcript or '请依据画面卖点与商品提示创作'}\n"
            f"【裂变批次种子】：V{variant_idx}-{r.randint(1000,9999)}"
        )

        for attempt in range(2):
            raw_txt, used_m, p_tok, c_tok = _call_chat_with_fallback(
                client,
                candidates,
                [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=550,
                temperature=0.80 if attempt == 0 else 0.45,
                json_mode=True,
            )
            parsed = _parse_json_lenient(raw_txt)
            if parsed:
                lines = [str(x).strip() for x in parsed.get("script_lines", []) if str(x).strip()]
                title = sanitize_filename(str(parsed.get("title", "")).strip(), max_len=26)
                tags = [str(t).strip() for t in parsed.get("hashtags", []) if str(t).strip()]
                tags = [t if t.startswith("#") else f"#{t}" for t in tags][:4]
                if lines and title:
                    return {
                        "title": title,
                        "hashtags": tags or [f"#{product_meta.get('product_name', '好物')}", *profile["hashtag_hints"][:2]],
                        "script_lines": lines,
                        "llm_used": used_m,
                        "prompt_tokens": p_tok,
                        "completion_tokens": c_tok,
                        "prompt_profile_key": profile["key"],
                        "prompt_profile_label": profile["label"],
                        "project_brief_source": proj_brief_src,
                        "platform_preset_label": plat_label,
                        "recommended_personas": list(profile.get("recommended_personas") or []),
                    }

    # Offline fallback (adapts line count to short 10s vs long 40s videos!)
    pname = product_meta.get("product_name", "实用好物")
    pool_lines = [
        f"刚拿到手的这个{pname}，真的太让人惊喜了",
        "颜值在线不说，做工和质感也特别扎实",
        "细节设计特别贴心，日常用起来顺手又舒服",
        "关键价格还特别实在，性价比直接拉满了",
        "平时家里备上一个，幸福感一下子就上来了",
        "喜欢的姐妹趁划算赶紧安排，真不踩雷",
    ]
    chosen_lines = pool_lines[: max(2, min(len(pool_lines), num_lines))]
    return {
        "title": sanitize_filename(f"颜值高又实用的{pname}入手太值了", max_len=26),
        "hashtags": [f"#{pname}", *profile["hashtag_hints"][:2]],
        "script_lines": chosen_lines,
        "llm_used": "offline-template",
        "prompt_profile_key": profile["key"],
        "prompt_profile_label": profile["label"],
        "project_brief_source": proj_brief_src,
        "platform_preset_label": plat_label,
        "recommended_personas": list(profile.get("recommended_personas") or []),
    }


    # 2.1V Single-Call Multimodal Vision + Copywriting (cuts LLM round-trips by 50% & reserves micro-yuan budget!)
def analyze_and_write_copy_once(
    video_path: Path,
    work_dir: Path,
    product_meta: Dict[str, str],
    orig_transcript: str,
    target_sec: float,
    cfg: Dict[str, Any],
    creative_id: str,
    variant_idx: int = 1,
    rng: Optional[random.Random] = None,
    work_folder: Optional[Path] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Combines Qwen-VL 2x2 keyframe visual inspection AND colloquial e-commerce script/title generation
    into ONE single structured multimodal API call with pre-call micro-yuan budget reservation!
    """
    r = rng or random.Random()
    dashscope_key = (cfg.get("dashscope_api_key") or "").strip()
    provider = cfg.get("llm_provider", "qwen")

    profile = resolve_prompt_profile(cfg, product_meta=product_meta, video_path=video_path)
    plat_key, plat_label, plat_tone = resolve_platform_tone(cfg)
    proj_brief, proj_brief_src = resolve_project_brief(cfg, video_path=video_path, work_folder=work_folder)

    default_layout: Dict[str, Any] = {
        "summary": "",
        "has_old_subtitle": True,
        "old_subtitle_y_pct": 0.78,
        "product_at_bottom": bool(cfg.get("ecommerce_track") == "footwear" or profile["key"] == "footwear"),
        "vl_model_used": "",
    }

    if provider == "qwen" and dashscope_key and cfg.get("enable_qwen_vl", True):
        frames = extract_keyframes(video_path, work_dir / "keyframes", count=4)
        if frames:
            import uuid as _uuid
            from PIL import Image
            from openai import OpenAI

            imgs = [Image.open(fp).convert("RGB").resize((360, 640)) for fp in frames[:4]]
            while len(imgs) < 4:
                imgs.append(imgs[-1])
            grid = Image.new("RGB", (720, 1280))
            grid.paste(imgs[0], (0, 0))
            grid.paste(imgs[1], (360, 0))
            grid.paste(imgs[2], (0, 640))
            grid.paste(imgs[3], (360, 640))
            grid_path = work_dir / "keyframes" / "grid_2x2.jpg"
            grid.save(str(grid_path), format="JPEG", quality=78)
            b64 = base64.b64encode(grid_path.read_bytes()).decode("ascii")

            req_id = f"vl_copy_{creative_id}_{_uuid.uuid4().hex[:8]}"
            upper_micro = estimate_micro_yuan(input_tokens=3000, output_tokens=700, billed_characters=0)
            resv = budget_guard.reserve(
                request_id=req_id,
                creative=creative_id,
                upper_micro=upper_micro,
                stage="vl_copy_once",
                daily_yuan=float(cfg.get("daily_budget_yuan", 60.0)),
                per_creative_yuan=float(cfg.get("per_video_limit_yuan", 0.30)),
            )
            if resv != "RESERVED":
                raise HardQuotaCircuitError(f"预算护栏拦截({resv})：已达到单条或每日预算上限，停止调用云端大模型")

            target_clamped = max(6.8, min(42.0, target_sec))
            target_chars = max(24, int(round(target_clamped * 3.9)))
            num_lines = max(2, min(11, int(round(target_chars / 11.5))))
            style_key = str(cfg.get("copy_style") or "").strip()
            persona = STYLE_PERSONA_MAP.get(style_key) or KUAISHOU_PERSONA_HOOKS[(variant_idx + r.randint(0, 99)) % len(KUAISHOU_PERSONA_HOOKS)]
            track_hint = f"{profile['label']}：{profile['selling_focus']}"
            brief_block = (
                f"【第2层·本项目专属要点（最高优先级，必须围绕以下要点写口播与标题，严禁违背）】：{proj_brief}\n"
                if proj_brief
                else ""
            )

            base_url = resolve_alibaba_base_url(dashscope_key, cfg.get("dashscope_base_url", "auto"))
            client = OpenAI(api_key=dashscope_key, base_url=base_url, timeout=24.0)
            prompt_txt = (
                "这是同一款带货短视频按左上、右上、左下、右下拼接的4张关键帧。请一次完成看片布局分析与爆款口播文案创作，严格只输出合法 JSON：\n"
                f"【第1层·类目赛道底座】：{track_hint}\n"
                f"【受众称呼与语气】：{profile['audience_tone']}\n"
                f"【品类合规红线】：{profile['compliance_rules']}\n"
                f"{brief_block}"
                f"【第3层·目标平台调性】：{plat_tone}\n"
                f"【风格角度】：{persona}\n"
                f"【商品提示】：{product_meta.get('raw_hint') or product_meta.get('product_name')}\n"
                f"【原音频参考(禁照抄)】：{orig_transcript or '依据画面真实细节创作'}\n"
                f"【时长要求】：目标约 {target_clamped:.1f} 秒，总字数约 {target_chars} 字，按自然说话气口拆成 {num_lines} 句单行短句（每句 8~12 字，口语自然，严禁极限违禁词和编造画面未展示的参数）。\n"
                "JSON 格式：\n"
                "{\n"
                '  "summary": "60字内概括画面里真实的商品名称与外观细节",\n'
                '  "has_old_subtitle": true或false,\n'
                '  "old_subtitle_y_pct": 0.78,\n'
                '  "product_at_bottom": true或false(底部78%~95%是否有核心主体，如鞋/拖鞋、在地面进食的猫狗/宠物碗、落地家电如扫地机/落地扇/垃圾桶、地毯等),\n'
                '  "title": "8到18字吸睛实证短标题(不含话题和表情)",\n'
                f'  "hashtags": {json.dumps(profile["hashtag_hints"][:2], ensure_ascii=False)},\n'
                '  "script_lines": ["自然口语短句1", "自然口语短句2"]\n'
                "}"
            )
            raw_txt, used_m, p_tok, c_tok = _call_chat_with_fallback(
                client,
                [cfg.get("qwen_vl_model", "qwen3.8-flash"), "qwen3.8-flash", "qwen3.7-plus"],
                [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                            {"type": "text", "text": prompt_txt},
                        ],
                    }
                ],
                max_tokens=680,
                temperature=0.45,
                json_mode=True,
            )
            actual_micro = estimate_micro_yuan(p_tok or 1800, c_tok or 360, 0)
            budget_guard.settle(req_id, actual_micro)

            parsed = _parse_json_lenient(raw_txt)
            if parsed:
                y_pct = max(0.55, min(0.92, float(parsed.get("old_subtitle_y_pct", 0.78) or 0.78)))
                layout = {
                    "summary": str(parsed.get("summary", "")).strip(),
                    "has_old_subtitle": bool(parsed.get("has_old_subtitle", True)),
                    "old_subtitle_y_pct": y_pct,
                    "product_at_bottom": bool(parsed.get("product_at_bottom", False)),
                    "vl_model_used": used_m,
                }
                lines = [str(x).strip() for x in parsed.get("script_lines", []) if str(x).strip()]
                title = sanitize_filename(str(parsed.get("title", "")).strip(), max_len=26)
                tags = [str(t).strip() for t in parsed.get("hashtags", []) if str(t).strip()]
                tags = [t if t.startswith("#") else f"#{t}" for t in tags][:3]
                if lines and title:
                    return layout, {
                        "title": title,
                        "hashtags": tags or [f"#{product_meta.get('product_name', '好物')}", *profile["hashtag_hints"][:2]],
                        "script_lines": lines,
                        "llm_used": f"{used_m}(单次合体)",
                        "prompt_profile_key": profile["key"],
                        "prompt_profile_label": profile["label"],
                        "project_brief_source": proj_brief_src,
                        "platform_preset_label": plat_label,
                        "recommended_personas": list(profile.get("recommended_personas") or []),
                    }

    # Fallback path (e.g. DeepSeek text mode or VL disabled)
    layout = default_layout
    if cfg.get("enable_qwen_vl", True) and dashscope_key:
        try:
            layout = analyze_video_with_qwen_vl(video_path, work_dir / "vl_probe", dashscope_key, cfg)
        except HardQuotaCircuitError:
            raise
        except Exception:
            pass
    copy_data = generate_kuaishou_copy(
        product_meta=product_meta,
        visual_summary=layout.get("summary", ""),
        orig_transcript=orig_transcript,
        target_sec=target_sec,
        cfg=cfg,
        variant_idx=variant_idx,
        rng=r,
        video_path=video_path,
        work_folder=work_folder,
    )
    return layout, copy_data


def test_api_connections(cfg: Dict[str, Any]) -> Dict[str, str]:
    results: Dict[str, str] = {}
    from openai import OpenAI
    budget_guard.reset_circuit()

    ali_key = (cfg.get("dashscope_api_key") or "").strip()
    if ali_key:
        try:
            base_url = resolve_alibaba_base_url(ali_key, cfg.get("dashscope_base_url", "auto"))
            client = OpenAI(api_key=ali_key, base_url=base_url, timeout=15.0)
            txt, used_m, _, _ = _call_chat_with_fallback(
                client,
                [cfg.get("qwen_model", "qwen3.8-flash"), "qwen3.8-flash"],
                [{"role": "user", "content": "回复OK"}],
                max_tokens=12,
                temperature=0.1,
            )
            results["dashscope"] = f"✅ 阿里接口连接成功 (模型: {used_m} | 节点: {base_url.split('//')[-1].split('/')[0]})"
        except Exception as e:
            results["dashscope"] = f"❌ 连接失败: {str(e)[:120]}"
    else:
        results["dashscope"] = "未填写阿里密钥"

    ds_key = (cfg.get("deepseek_api_key") or "").strip()
    if ds_key:
        try:
            client = OpenAI(
                api_key=ds_key,
                base_url=cfg.get("deepseek_base_url", "https://api.deepseek.com"),
                timeout=15.0,
            )
            r = client.chat.completions.create(
                model=cfg.get("deepseek_model", "deepseek-chat"),
                messages=[{"role": "user", "content": "回复OK"}],
                max_tokens=10,
            )
            results["deepseek"] = f"✅ DeepSeek连接成功 ({(r.choices[0].message.content or '').strip()})"
        except Exception as e:
            results["deepseek"] = f"❌ 连接失败: {str(e)[:120]}"
    else:
        results["deepseek"] = "未填写(当前全套使用阿里即可)"

    return results
