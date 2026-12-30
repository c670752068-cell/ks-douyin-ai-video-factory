import json
from pathlib import Path
from typing import Any, Dict

BASE_DIR = Path(__file__).resolve().parent.parent
WORKSPACE_DIR = BASE_DIR / "workspace"
INPUT_DIR = WORKSPACE_DIR / "input"
OUTPUT_DIR = WORKSPACE_DIR / "output"
BGM_DIR = WORKSPACE_DIR / "bgm"
VOICES_DIR = WORKSPACE_DIR / "voices"
KS_ACCOUNTS_DIR = WORKSPACE_DIR / "ks_accounts"
TB_ACCOUNTS_DIR = WORKSPACE_DIR / "tb_accounts"
DY_ACCOUNTS_DIR = WORKSPACE_DIR / "dy_accounts"
JD_ACCOUNTS_DIR = WORKSPACE_DIR / "jd_accounts"
TEMP_DIR = WORKSPACE_DIR / "temp"
CONFIG_PATH = BASE_DIR / "config.json"

DEFAULT_CONFIG: Dict[str, Any] = {
    # All-in-one Alibaba Qwen / Token Plan / Bailian Configuration (Keys stored locally in gitignored config.json)
    "llm_provider": "qwen",
    "dashscope_api_key": "",
    "dashscope_base_url": "auto",
    "qwen_model": "qwen3.8-flash",
    "qwen_vl_model": "qwen3.8-flash",
    "enable_qwen_vl": True,

    # Optional standalone DeepSeek config
    "deepseek_api_key": "",
    "deepseek_base_url": "https://api.deepseek.com",
    "deepseek_model": "deepseek-chat",

    # ASR & TTS Settings
    "enable_local_asr": False,
    "asr_model_size": "base",
    # "qwen3_tts" (当前阿里套餐内置3.0真人网红大模型音色,0额外费用!) | "clone_cosy2" (1:1克隆原片/网红样本声音) | "doubao" | "cosyvoice" | "edge"
    "tts_provider": "qwen3_tts",
    "qwen3_persona": "girl_excited",  # Locked default: confirmed high-converting influencer girl voice!
    "clone_source": "voice_bank",  # "current_video" (直接1:1克隆原视频自己的博主声音) | "voice_bank" (交叉克隆网红音色库里的声音)
    "siliconflow_api_key": "",  # Used for 1:1 zero-shot CosyVoice2-0.5B Base64 voice cloning (¥0.01/video)
    "cloned_voice_cache": {},
    "edge_voice": "zh-CN-XiaoyiNeural",
    "tts_rate": "+13%",
    "bailian_tts_api_key": "",
    "cosyvoice_model": "cosyvoice-v2",
    "cosyvoice_voice": "longanhuan",
    "doubao_appid": "",
    "doubao_access_token": "",
    "doubao_cluster": "volcano_tts",
    "doubao_voice": "zh_female_shuangkuaisisi_emo_v2_mars_bigtts",

    # Platform & Single-Folder Workflow Settings (2.1V Safe Defaults)
    "platform_preset": "auto_multi",  # "auto_multi"(抖快淘通用) | "douyin" | "kuaishou" | "taobao"
    "project_brief": "",  # 本批项目专属核心卖点/受众/禁说词（可选，也可在文件夹内放 项目要点.txt 自动读取）
    "work_folder": str(INPUT_DIR),
    "include_subfolders": True,  # 包含子文件夹（一层）
    "create_success_folder": True,  # 2.1V 安全默认=True：输出到 制作成功/ 保留原文件，手动关闭才原地覆盖
    "process_qty": 0,  # 0 = 全部
    "copy_style": "seed_grass",  # "seed_grass"(种草安利风) | "promo_excited"(激动促销风) | "pain_point"(痛点实测风) | "calm_review"(品质好物风)
    "rename_only_mode": False,  # True=仅AI看画面起爆款标题重命名(保留原画面原声) | False=完整AI换声+单行字幕+无黑边消重重制
    "ecommerce_track": "general",  # "general" | "footwear" | "beauty" | "digital" | "kitchen" | "clothing"
    "open_after_complete": False,  # 完成后自动打开输出文件夹
    "move_failed_to_subfolder": False,  # False=失败时原视频和同名封面均不移动 | True=移入 制作失败/
    "keep_product_id_prefix": True,  # 原文件名带>=6位数字商品ID前缀时自动保留以便挂车
    "daily_budget_yuan": 60.0,  # 2.1V 每日AI云端调用预算上限(元)
    "per_video_limit_yuan": 0.30,  # 2.1V 单条视频AI调用软上限(元，硬顶<1元)
    "batch_mode": "single_fission",  # "single_fission" (1对1单文件夹模式) | "multi_pool" (同款跨片混剪到制作成功) | "ai_video_gen" (HappyWan/Wan3.0 AI生视频)
    "variants_per_item": 1,
    "mix_target_sec": 30,  # 混剪每条成片的目标秒数；0 = 按素材平均时长
    # 3.3V HappyWan / Wan 3.0 Video AI 生成视频设置
    "ai_video_model": "happywan",  # "happywan" (最长45s) | "wan3.0-video" (最长30s)
    "ai_video_duration": 10,  # 2~45 (wan3.0上限30) 或 -1=AI自动
    "ai_video_resolution": "720P",  # "480P" | "720P" | "1080P"
    "ai_video_ratio": "9:16",  # "9:16" | "16:9" | "1:1" | "adaptive"
    "ai_video_audio": True,  # 同步生成原生口播与配乐音效
    "ai_video_prompt_extend": True,  # 自动润色镜头提示词
    "ai_video_group_images": True,  # True=同文件夹多张商品图合并作为参考生成1条(按裂变数) | False=每张图单独生成1条
    # 同款混剪由谁看镜头编排："qwen"(千问，需 API Key) | "antigravity"(反重力会员额度，调用本机官方 agy) | "off"(按原来的方式随机排镜头)
    "director_provider": "qwen",
    "antigravity_model": "gemini-helium-medium",
    "max_workers": 2,

    # Visual Deduplication & Smart Subtitle Removal
    "target_width": 1080,
    "target_height": 1920,
    "rotate_min_deg": 1.4,
    "rotate_max_deg": 2.3,
    "crop_bottom_pct": 0.23,  # Auto-reduced when Qwen-VL detects product occupies bottom 20% (e.g. shoes/slippers)
    "enable_smart_layout": True,  # Lets Qwen-VL protect bottom products & place frosted blur strip over old captions
    "enable_bottom_blur_shield": True,
    "enable_dynamic_zoom": True,
    "color_jitter_strength": 0.5,
    "noise_strength": 3,
    "shuffle_scenes": True,
    "allow_horizontal_flip": False,
    "enable_bgm": True,
    "bgm_volume": 0.06,
    "enable_smart_cover": True,  # 2.2V P1-01: 智能高清晰度抽帧封面（无原封面或开启重绘时生效）
    "rebuild_cover_from_video": False,  # True=总是用成品最高清画面重建封面；False=有原封面则干净重编，无原封面则自动抽帧
    "cover_add_title_banner": False,  # 智能封面上叠加6~10字安全区实证标题条
    "enable_visual_mount_check": True,  # 2.2V P1-03: 挂品时开启规格冲突+视觉相似度防串货校对

    # Subtitle & Publisher Export Formatting
    "burn_subtitles": True,
    "subtitle_style": "random_clean",
    "filename_template": "{title}",
    "export_sidecar_txt": False,
    "export_excel_manifest": False,

    # Downloader & Kuaishou Auto-Publisher Settings
    "watch_folder_enabled": False,
    "auto_publish_after_remix": False,
    "ks_default_account": "默认快手号1",
    "ks_default_product_kw": "",  # Optional default Kuaishou product ID / keyword for yellow cart mounting
    "ks_auto_match_product": True,  # True=留空默认商品词时，自动用AI从每条视频标题/标签提取精准商品名去快手小黄车搜索匹配
    "ks_max_publish_count": 20,  # 每次最多上传发布条数（0=全部；默认20防单号触发风控，首次可改1测试）
    "ks_auto_click_publish": False,  # 首次默认半自动核对，测通第1条后再开启全自动点击发布
    "ks_publish_interval_sec": 30,
    "ks_single_shelf_fallback": True,  # 货架只有1个商品且与视频无法判定时，默认挂这1个（单品批量混剪时很实用）
    "ks_semi_auto_wait_sec": 180,  # 半自动模式每条等待人工点发布的最长秒数；超时则保留该标签页、下一条开新标签页

    # Taobao Guanghe (淘宝·光合平台) Auto-Publisher Settings
    "auto_publish_tb_after_remix": False,
    "tb_default_account": "默认淘宝逛逛号1",
    "tb_default_product_kw": "",  # 留空则一键按视频内容自动提取精准商品名去淘宝搜索同款挂载
    "tb_auto_match_product": True,
    "tb_upload_cover": True,
    "tb_max_publish_count": 20,  # 每次最多上传条数（0=全部；首次测试可填 1）
    "tb_auto_click_publish": False,  # 首次默认半自动核对，确认挂载精准后再开全自动
    "tb_publish_interval_sec": 30,
    "tb_min_sell_level": 2,  # 淘宝光合 G 层级达到几级才挂车带货（低于则只发作品）
    "tb_skip_mount_below_level": True,  # 层级不够时只发作品、不挂车
    # 赛道（账号定位）：制作时给本批视频选赛道，发布时只发到同赛道的账号，防止串赛道
    "niches": ["宠物", "宠物零食", "零食食品", "家居家电", "家电", "家居日用", "厨房用品", "服饰鞋包", "美妆个护", "数码3C", "母婴玩具", "运动户外", "文具办公"],
    "publish_niche": "",  # 本批制作的视频归属赛道（空=不指定）
    # 抖音创作者中心（creator.douyin.com）：网页端挂车只能粘贴商品链接，优先用货盘里的抖音商品ID/链接
    "auto_publish_dy_after_remix": False,
    "dy_default_account": "默认抖音号1",
    "dy_default_product_kw": "",  # 可填固定商品链接/ID；留空按货盘 > 抖音链接.txt > 文件名ID > 橱窗关键词
    "dy_auto_match_product": True,
    "dy_upload_cover": True,
    "dy_max_publish_count": 20,
    "dy_auto_click_publish": False,
    "dy_publish_interval_sec": 60,
    "dy_semi_auto_wait_sec": 180,
    # 京东达人/内容创作平台
    "auto_publish_jd_after_remix": False,
    "jd_default_account": "默认京东号1",
    "jd_default_product_kw": "",  # 可填固定 SKU/商品链接
    "jd_auto_match_product": True,
    "jd_upload_cover": True,
    "jd_max_publish_count": 20,
    "jd_auto_click_publish": False,
    "jd_publish_interval_sec": 60,
    "jd_semi_auto_wait_sec": 180,
    "jd_home_url": "https://dr.jd.com/",
    "jd_publish_url": "",  # 京东发布视频页网址（打开后台“发布视频”页复制地址栏填这里最稳）
}


def resolve_alibaba_base_url(api_key: str, configured_url: str = "auto") -> str:
    url = (configured_url or "auto").strip()
    if url and url != "auto":
        return url.rstrip("/")
    k = (api_key or "").strip()
    if k.startswith("sk-sp-"):
        return "https://token-plan.maas.qianwenaiapi.com/compatible-mode/v1"
    if k.startswith("sk-ws-"):
        return "https://maas.qianwenaiapi.com/compatible-mode/v1"
    return "https://dashscope.aliyuncs.com/compatible-mode/v1"


def ensure_dirs() -> None:
    for d in (WORKSPACE_DIR, INPUT_DIR, OUTPUT_DIR, BGM_DIR, VOICES_DIR, KS_ACCOUNTS_DIR, TB_ACCOUNTS_DIR, DY_ACCOUNTS_DIR, JD_ACCOUNTS_DIR, TEMP_DIR, BASE_DIR / "bin", BASE_DIR / "logs"):
        d.mkdir(parents=True, exist_ok=True)


def load_config() -> Dict[str, Any]:
    ensure_dirs()
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                cfg.update(saved)
        except Exception:
            pass
    return cfg


SECRET_CONFIG_KEYS = (
    "dashscope_api_key",
    "deepseek_api_key",
    "siliconflow_api_key",
    "bailian_tts_api_key",
    "doubao_access_token",
)


def mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "****"
    return f"{s[:6]}****{s[-4:]}"


def redact_config_for_ui(cfg: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(cfg)
    for k in SECRET_CONFIG_KEYS:
        raw = str(out.get(k) or "").strip()
        out[f"{k}_set"] = bool(raw)
        out[k] = mask_secret(raw) if raw else ""
    return out


def save_config(updates: Dict[str, Any]) -> Dict[str, Any]:
    cfg = load_config()
    cleaned = dict(updates)
    # Never overwrite stored secrets with masked placeholders (`sk-sp-****1hAw`) returned to UI!
    for k in SECRET_CONFIG_KEYS:
        if k in cleaned:
            val = str(cleaned[k] or "").strip()
            if "****" in val:
                cleaned.pop(k, None)
    cfg.update(cleaned)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg
