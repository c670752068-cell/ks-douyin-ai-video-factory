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

    # Platform & Single-Folder Workflow Settings (Modeled on 发财树 AI 4.6V)
    "platform_preset": "kuaishou",  # "kuaishou" | "douyin"
    "work_folder": str(INPUT_DIR),
    "include_subfolders": True,  # 包含子文件夹（一层）
    "create_success_folder": False,  # False=成功后直接覆盖原视频+同步改封面(不留备份) | True=输出到 制作成功/ 原文件不动
    "process_qty": 0,  # 0 = 全部
    "copy_style": "seed_grass",  # "seed_grass"(种草安利风) | "promo_excited"(激动促销风) | "pain_point"(痛点实测风) | "calm_review"(品质好物风)
    "rename_only_mode": False,  # True=仅AI看画面起爆款标题重命名(保留原画面原声) | False=完整AI换声+单行字幕+无黑边消重重制
    "ecommerce_track": "general",  # "general" | "footwear" | "beauty" | "digital" | "kitchen" | "clothing"
    "open_after_complete": False,  # 完成后自动打开输出文件夹
    "move_failed_to_subfolder": False,  # False=失败时原视频和同名封面均不移动 | True=移入 制作失败/
    "keep_product_id_prefix": True,  # 原文件名带数字商品ID前缀(如 102938_xxx)时自动保留以便挂车
    "batch_mode": "single_fission",  # "single_fission" (1对1单文件夹模式) | "multi_pool" (同款跨片混剪到制作成功)
    "variants_per_item": 1,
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
    "bgm_volume": 0.07,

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

    # Taobao Guanghe (淘宝·光合平台) Auto-Publisher Settings
    "auto_publish_tb_after_remix": False,
    "tb_default_account": "默认淘宝逛逛号1",
    "tb_default_product_kw": "",  # 留空则一键按视频内容自动提取精准商品名去淘宝搜索同款挂载
    "tb_auto_match_product": True,
    "tb_upload_cover": True,
    "tb_max_publish_count": 20,  # 每次最多上传条数（0=全部；首次测试可填 1）
    "tb_auto_click_publish": False,  # 首次默认半自动核对，确认挂载精准后再开全自动
    "tb_publish_interval_sec": 30,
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
    for d in (WORKSPACE_DIR, INPUT_DIR, OUTPUT_DIR, BGM_DIR, VOICES_DIR, KS_ACCOUNTS_DIR, TB_ACCOUNTS_DIR, TEMP_DIR, BASE_DIR / "bin", BASE_DIR / "logs"):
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


def save_config(updates: Dict[str, Any]) -> Dict[str, Any]:
    cfg = load_config()
    cfg.update(updates)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg
