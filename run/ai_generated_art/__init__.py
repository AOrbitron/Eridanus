import copy
import os
import sys
from typing import Optional

from framework_common.framework_util.yamlLoader import YAMLManager

plugin_description = "ai绘画"

_NATURAL_LANGUAGE_BACKENDS = {
    "gptimage2",
    "gpt_official",
    "openai",
    "dalle",
    "nano_banana",
    "google官方nano_banana",
}


def _get_yaml_manager():
    try:
        return YAMLManager.get_instance()
    except Exception:
        return None


def _get_bot_name(cfg=None) -> str:
    try:
        cfg = cfg or _get_yaml_manager()
        if cfg is not None:
            return cfg.common_config.basic_config.get("bot", "Bot") or "Bot"
    except Exception:
        pass
    return "Bot"


def get_text2img_backend(cfg=None) -> str:
    try:
        cfg = cfg or _get_yaml_manager()
        if cfg is not None:
            art_cfg = getattr(cfg, "ai_generated_art", None)
            raw_cfg = getattr(art_cfg, "config", None) if art_cfg is not None else None
            if isinstance(raw_cfg, dict):
                return str(raw_cfg.get("文生图function_calling后端", "comfyui") or "comfyui").strip().lower()
    except Exception:
        pass

    cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml")
    if os.path.exists(cfg_path):
        try:
            from ruamel.yaml import YAML
            with open(cfg_path, "r", encoding="utf-8") as f:
                doc = YAML().load(f)
            if isinstance(doc, dict):
                return str(doc.get("文生图function_calling后端", "comfyui") or "comfyui").strip().lower()
        except Exception:
            pass
    return "comfyui"


def is_danbooru_tag_backend(backend: Optional[str] = None, cfg=None) -> bool:
    active = (backend if backend is not None else get_text2img_backend(cfg)).strip().lower()
    return active not in _NATURAL_LANGUAGE_BACKENDS


def build_declarations(cfg=None):
    current_bot_name = _get_bot_name(cfg)
    if is_danbooru_tag_backend(cfg=cfg):
        text2img_prompt_desc = "纯英文逗号分隔Danbooru tags（动作/服装/场景/氛围），严禁中文和句子。"
    else:
        text2img_prompt_desc = "画面内容描述（角色动作、服装、场景与氛围，中英文均可）。"

    return [
        {
            "name": "call_aiArtModerate",
            "description": "检测图片是否为ai生成，只有当用户要求检测时才可触发。",
            "parameters": {
                "type": "object",
                "properties": {
                    "img_url": {
                        "type": "string",
                        "description": "目标图片的url"
                    }
                },
                "required": [
                    "img_url"
                ]
            }
        },
        {
            "name": "image_edit",
            "description": "改图/修图工具。对用户发送或引用的已有图片做修改、P图或编辑时必须调用，勿用 text2img。",
            "parameters": {
                "type": "object",
                "properties": {
                    "img_url": {
                        "type": "string",
                        "description": "消息或引用中的原图url（若当前消息已附带或引用图片可留空，工具会自动提取）"
                    },
                    "prompt": {
                        "type": "string",
                        "description": "具体修改要求"
                    }
                },
                "required": [
                    "prompt"
                ]
            }
        },
        {
            "name": "text2img",
            "description": f"AI文生图，仅用于无原图时从零生成新图或{current_bot_name}自拍。改图/修图请用 image_edit，勿用此工具。在调用本工具的同时，需调用 call_change_outfit 工具更新衣橱中的当前穿着",
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": text2img_prompt_desc
                    },
                    "is_about_bot": {
                        "type": "boolean",
                        "description": f"是否绘制{current_bot_name}本人或自拍。涉及{current_bot_name}、'你'或'她'时为 true。"
                    },
                    "aspect_ratio": {
                        "type": "string",
                        "description": "画幅比例，如 '1:1'、'3:4'、'4:3'、'9:16'、'16:9'，默认竖屏。"
                    }
                },
                "required": ["prompt"]
            }
        }
    ]


def _sync_declarations_in_place(updated):
    updated_by_name = {
        d["name"]: d for d in updated if isinstance(d, dict) and "name" in d
    }

    for decl in declarations:
        name = decl.get("name") if isinstance(decl, dict) else None
        if name in updated_by_name and decl is not updated_by_name[name]:
            decl.clear()
            decl.update(copy.deepcopy(updated_by_name[name]))

    fml = sys.modules.get("framework_common.framework_util.func_map_loader")
    if fml is not None:
        all_decls = getattr(fml, "all_function_declarations", None)
        if isinstance(all_decls, list):
            for decl in all_decls:
                name = decl.get("name") if isinstance(decl, dict) else None
                if name in updated_by_name and decl is not updated_by_name[name]:
                    decl.clear()
                    decl.update(copy.deepcopy(updated_by_name[name]))

    re_mod = sys.modules.get("run.core_reply.service.reply_engine")
    if re_mod is not None:
        engine_cls = getattr(re_mod, "ReplyEngine", None)
        inst = getattr(engine_cls, "_instance", None) if engine_cls is not None else None
        tools = getattr(inst, "_tools", None) if inst is not None else None
        if isinstance(tools, dict):
            for name, new_decl in updated_by_name.items():
                entry = tools.get(name)
                if isinstance(entry, dict) and isinstance(entry.get("declaration"), dict):
                    if entry["declaration"] is not new_decl:
                        entry["declaration"].clear()
                        entry["declaration"].update(copy.deepcopy(new_decl))


def refresh_function_declarations(plugin_name=None):
    """配置热重载时原地同步 function_declarations，使后端切换立即反映到工具描述中。"""
    if plugin_name not in (None, "ai_generated_art", "common_config"):
        return
    _sync_declarations_in_place(build_declarations())


refresh_function_declarations._ai_art_decl_sync = True

config = _get_yaml_manager()
bot_name = _get_bot_name(config)
declarations = build_declarations(config)

dynamic_imports = {
    "run.ai_generated_art.aiDraw": ["call_aiArtModerate"],
    "run.ai_generated_art.function_collection": ["text2img", "image_edit"]
}

function_declarations = declarations

if __name__ == "run.ai_generated_art":
    _sync_declarations_in_place(build_declarations(config))
    if config is not None and hasattr(config, "register_reload_callback"):
        try:
            cbs = getattr(config, "_reload_callbacks", None)
            if isinstance(cbs, list):
                cbs[:] = [cb for cb in cbs if not getattr(cb, "_ai_art_decl_sync", False)]
            config.register_reload_callback(refresh_function_declarations)
        except Exception:
            pass
