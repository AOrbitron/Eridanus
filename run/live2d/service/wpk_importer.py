"""
Live2DViewerEX .wpk / .lpk importer and standard Cubism 3/4 normalizer for Eridanus.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


CONFIG_MLVE_HASH = hashlib.md5(b"config.mlve").hexdigest()
HASHED_ENTRY_RE = re.compile(r"^[0-9a-f]{32}\.bin3?$")


def sanitize_name(name: str, fallback: str = "item") -> str:
    """Sanitize a string into a safe filename/directory component."""
    cleaned = str(name or "").strip()
    for ch in '<>:"/\\|?*':
        cleaned = cleaned.replace(ch, "_")
    cleaned = re.sub(r"[\x00-\x1f]", "", cleaned).strip(" .")
    return cleaned[:100] if cleaned else fallback


def genkey(seed: str) -> int:
    """Derive 64-bit sign-extended Live2DViewerEX LPK key from seed string."""
    ret = 0
    for ch in seed:
        ret = (ret * 31 + ord(ch)) & 0xFFFFFFFF
    if ret & 0x80000000:
        ret |= 0xFFFFFFFF00000000
    return ret


def decrypt_lpk_bytes(key: int, data: bytes) -> bytes:
    """Decrypt LPK entry bytes using 1024-byte chunked LCG XOR stream."""
    if key == 0:
        return data
    out = bytearray(len(data))
    mv = memoryview(data)
    for off in range(0, len(data), 1024):
        tmpkey = key
        chunk = mv[off : off + 1024]
        for idx, b in enumerate(chunk):
            tmpkey = (65535 & ((2531011 + 214013 * tmpkey) >> 16)) & 0xFFFFFFFF
            out[off + idx] = (tmpkey & 0xFF) ^ b
    return bytes(out)


def detect_file_type(data: bytes) -> tuple[str, dict[str, Any] | None]:
    """Identify decrypted asset type by magic header or JSON schema."""
    if data.startswith(b"MOC3"):
        return ".moc3", None
    if data.startswith(b"moc"):
        return ".moc", None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", None
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg", None
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp", None
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return ".wav", None
    if data.startswith(b"OggS"):
        return ".ogg", None
    if data.startswith(b"ID3") or (len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return ".mp3", None

    try:
        obj = json.loads(data.decode("utf-8"))
        if isinstance(obj, dict):
            if obj.get("Type") == "Live2D Expression" or ("Parameters" in obj and "FadeInTime" in obj):
                return ".exp3.json", obj
            if "PhysicsSettings" in obj:
                return ".physics3.json", obj
            if "Curves" in obj and "Meta" in obj:
                return ".motion3.json", obj
            if "Groups" in obj and "Version" in obj and "FileReferences" not in obj:
                return ".pose3.json", obj
            if "Parameters" in obj and "Parts" in obj:
                return ".cdi3.json", obj
            if "UserData" in obj:
                return ".userdata3.json", obj
            if "FileReferences" in obj:
                return ".model3.json", obj
        return ".json", obj if isinstance(obj, dict) else None
    except Exception:
        return ".bin", None


def infer_cubism_groups_from_moc3(moc_bytes: bytes) -> list[dict[str, Any]]:
    """Infer standard EyeBlink and LipSync parameter Groups from a .moc3 binary."""
    eye_ids: list[str] = []
    for left, right in (("ParamEyeLOpen", "ParamEyeROpen"), ("ParamEyeOpenL", "ParamEyeOpenR")):
        if left.encode("ascii") in moc_bytes:
            eye_ids.append(left)
        if right.encode("ascii") in moc_bytes:
            eye_ids.append(right)
        if eye_ids:
            break

    lip_ids = [pid for pid in ("ParamMouthOpenY",) if pid.encode("ascii") in moc_bytes]
    return [
        {"Target": "Parameter", "Name": "EyeBlink", "Ids": eye_ids},
        {"Target": "Parameter", "Name": "LipSync", "Ids": lip_ids},
    ]


@dataclass
class ImportReport:
    title: str
    output_dir: str
    models: list[str] = field(default_factory=list)
    extracted_files: int = 0


class _LpkArchive:
    def __init__(self, lpk_bytes: bytes, config: dict[str, Any] | None = None) -> None:
        self.lz = zipfile.ZipFile(io.BytesIO(lpk_bytes))
        self.config = config or {}
        if CONFIG_MLVE_HASH not in self.lz.namelist():
            raise ValueError("Invalid LPK archive: missing config.mlve")
        self.mlve = json.loads(self.lz.read(CONFIG_MLVE_HASH).decode("utf-8"))
        self.lpk_type = str(self.mlve.get("type", ""))
        if self.lpk_type == "STM_1_0" and str(self.mlve.get("encrypt", "true")).lower() == "true":
            if not self.config.get("fileId") or not self.config.get("metaData"):
                raise ValueError("Encrypted STM_1_0 LPK requires config.json with fileId and metaData")

    def derive_key(self, entry_name: str) -> int:
        if self.lpk_type == "STM_1_0":
            if str(self.mlve.get("encrypt", "true")).lower() != "true":
                return 0
            return genkey(
                str(self.mlve["id"])
                + str(self.config["fileId"])
                + entry_name
                + str(self.config["metaData"])
            )
        if self.lpk_type == "STD2_0":
            return genkey(str(self.mlve["id"]) + entry_name)
        raise ValueError(f"Unsupported LPK type: {self.lpk_type}")

    def decrypt_entry(self, entry_name: str) -> bytes:
        raw = self.lz.read(entry_name)
        if not HASHED_ENTRY_RE.match(entry_name):
            return raw
        return decrypt_lpk_bytes(self.derive_key(entry_name), raw)


def _write_unique_bytes(base_dir: Path, rel_path: str, content: bytes, by_hash: dict[str, str]) -> str:
    digest = hashlib.sha256(content).hexdigest()
    if digest in by_hash:
        return by_hash[digest]

    target = base_dir / rel_path
    idx = 2
    while target.exists():
        if rel_path.endswith(".motion3.json"):
            target = target.with_name(f"{target.name[:-len('.motion3.json')]}_{idx}.motion3.json")
        elif rel_path.endswith(".exp3.json"):
            target = target.with_name(f"{target.name[:-len('.exp3.json')]}_{idx}.exp3.json")
        else:
            target = target.with_name(f"{target.stem}_{idx}{target.suffix}")
        idx += 1

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    rel = target.relative_to(base_dir).as_posix()
    by_hash[digest] = rel
    return rel


def _normalize_model(
    archive: _LpkArchive,
    model_entry: str,
    model_stem: str,
    out_dir: Path,
    report: ImportReport,
) -> Path:
    raw_model = json.loads(archive.decrypt_entry(model_entry).decode("utf-8"))
    fr = dict(raw_model.get("FileReferences") or {})
    new_fr: dict[str, Any] = {}
    by_hash: dict[str, str] = {}
    moc_bytes = b""

    def materialize(entry_ref: str, desired_rel: str) -> str:
        if not entry_ref or entry_ref not in archive.lz.namelist():
            return entry_ref
        dec = archive.decrypt_entry(entry_ref)
        report.extracted_files += 1
        return _write_unique_bytes(out_dir, desired_rel, dec, by_hash)

    moc_ref = fr.get("Moc")
    if moc_ref and moc_ref in archive.lz.namelist():
        moc_bytes = archive.decrypt_entry(moc_ref)
        ext, _ = detect_file_type(moc_bytes)
        new_fr["Moc"] = _write_unique_bytes(
            out_dir, f"{model_stem}{ext if ext in ('.moc3', '.moc') else '.moc3'}", moc_bytes, by_hash
        )
        report.extracted_files += 1

    textures: list[str] = []
    for idx, tex_ref in enumerate(fr.get("Textures") or []):
        if not tex_ref or tex_ref not in archive.lz.namelist():
            continue
        tex_bytes = archive.decrypt_entry(tex_ref)
        ext, _ = detect_file_type(tex_bytes)
        textures.append(
            _write_unique_bytes(
                out_dir,
                f"textures/texture_{idx:02d}{ext if ext in ('.png', '.jpg', '.webp') else '.png'}",
                tex_bytes,
                by_hash,
            )
        )
        report.extracted_files += 1
    new_fr["Textures"] = textures

    physics_ref = fr.get("Physics") or (
        (fr.get("PhysicsV2") or {}).get("File") if isinstance(fr.get("PhysicsV2"), dict) else None
    )
    if physics_ref:
        new_fr["Physics"] = materialize(physics_ref, f"{model_stem}.physics3.json")
    if fr.get("Pose"):
        new_fr["Pose"] = materialize(fr["Pose"], f"{model_stem}.pose3.json")
    if fr.get("DisplayInfo"):
        new_fr["DisplayInfo"] = materialize(fr["DisplayInfo"], f"{model_stem}.cdi3.json")
    if fr.get("UserData"):
        new_fr["UserData"] = materialize(fr["UserData"], f"{model_stem}.userdata3.json")

    expressions: list[dict[str, Any]] = []
    expr_map: dict[str, str] = {}
    for idx, expr in enumerate(fr.get("Expressions") or []):
        if not isinstance(expr, dict):
            continue
        raw_name = str(expr.get("Name") or f"expr_{idx}")
        clean_name = re.sub(r"\.exp3(?:\.json)?$", "", raw_name, flags=re.IGNORECASE)
        rel_expr = materialize(expr.get("File", ""), f"expressions/{sanitize_name(clean_name, f'expr_{idx}')}.exp3.json")
        expressions.append({"Name": clean_name, "File": rel_expr})
        expr_map[raw_name] = clean_name
        expr_map[clean_name] = clean_name
    if expressions:
        new_fr["Expressions"] = expressions

    motions: dict[str, list[dict[str, Any]]] = {}
    expr_triggers: dict[str, str] = {}
    for group_name, items in (fr.get("Motions") or {}).items():
        if not isinstance(items, list):
            continue
        safe_group = sanitize_name(group_name, "motion")
        out_items: list[dict[str, Any]] = []
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            file_ref = item.get("File")
            if not file_ref and item.get("Expression"):
                target_expr = str(item["Expression"])
                expr_triggers[group_name] = expr_map.get(target_expr, target_expr)
                continue
            if not file_ref:
                continue
            label = sanitize_name(item.get("Name") or str(idx), str(idx))
            stem = f"{safe_group}_{idx:02d}_{label}" if item.get("Name") else f"{safe_group}_{idx:02d}"
            entry_out: dict[str, Any] = {"File": materialize(file_ref, f"motions/{stem}.motion3.json")}
            if item.get("Name"):
                entry_out["Name"] = item["Name"]
            if item.get("Sound") and item["Sound"] in archive.lz.namelist():
                snd_bytes = archive.decrypt_entry(item["Sound"])
                snd_ext, _ = detect_file_type(snd_bytes)
                entry_out["Sound"] = _write_unique_bytes(
                    out_dir,
                    f"sounds/{stem}{snd_ext if snd_ext in ('.wav', '.mp3', '.ogg') else '.wav'}",
                    snd_bytes,
                    by_hash,
                )
                report.extracted_files += 1
            for extra in ("Text", "TextDuration", "Priority", "FadeInTime", "FadeOutTime"):
                if extra in item:
                    entry_out[extra] = item[extra]
            out_items.append(entry_out)
        if out_items:
            motions[group_name] = out_items
    if motions:
        new_fr["Motions"] = motions

    normalized: dict[str, Any] = {"Version": int(raw_model.get("Version") or 3), "FileReferences": new_fr}
    groups = raw_model.get("Groups")
    if isinstance(groups, list) and groups:
        normalized["Groups"] = groups
    elif moc_bytes:
        normalized["Groups"] = infer_cubism_groups_from_moc3(moc_bytes)

    raw_hits = raw_model.get("HitAreas")
    if isinstance(raw_hits, list) and raw_hits:
        seen: dict[str, int] = {}
        hits_out: list[dict[str, Any]] = []
        for hit in raw_hits:
            if not isinstance(hit, dict):
                continue
            item = dict(hit)
            base_name = str(item.get("Name") or "HitArea")
            cnt = seen.get(base_name, 0) + 1
            seen[base_name] = cnt
            if cnt > 1:
                item.setdefault("GroupName", base_name)
                item["Name"] = f"{base_name}#{cnt}"
            hits_out.append(item)
        normalized["HitAreas"] = hits_out

    controllers = raw_model.get("Controllers")
    if isinstance(controllers, dict):
        ctrl_copy = json.loads(json.dumps(controllers))
        kt = ctrl_copy.get("KeyTrigger")
        if isinstance(kt, dict) and isinstance(kt.get("Items"), list):
            for kitem in kt["Items"]:
                if isinstance(kitem, dict) and kitem.get("DownMtn") in expr_triggers:
                    kitem["ToggleExpression"] = expr_triggers[kitem["DownMtn"]]
        normalized["Controllers"] = ctrl_copy

    if expr_triggers:
        normalized["ExpressionTriggers"] = expr_triggers

    model_path = out_dir / f"{model_stem}.model3.json"
    model_path.write_text(json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8")
    report.extracted_files += 1
    report.models.append(str(model_path))
    return model_path


def import_wpk_or_lpk(
    package_path: str | Path,
    models_root: str | Path,
    config_path: str | Path | None = None,
) -> ImportReport:
    """Extract a .wpk or .lpk package into models_root/<title>/ and return an ImportReport."""
    src = Path(package_path).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Package not found: {src}")

    ext = src.suffix.lower()
    cfg: dict[str, Any] = {}
    preview_bytes: bytes | None = None
    preview_name = "preview.png"

    if ext == ".wpk":
        with zipfile.ZipFile(src, "r") as wpk:
            names = wpk.namelist()
            cfg_entry = next((n for n in names if n.endswith("/config.json") or n == "config.json"), None)
            if not cfg_entry:
                raise ValueError("WPK missing config.json")
            cfg = json.loads(wpk.read(cfg_entry).decode("utf-8"))
            prefix = cfg_entry.rsplit("/", 1)[0] + "/" if "/" in cfg_entry else ""
            lpk_rel = cfg.get("lpkFile")
            lpk_entry = (prefix + lpk_rel) if lpk_rel and (prefix + lpk_rel) in names else next(
                (n for n in names if n.lower().endswith(".lpk")), None
            )
            if not lpk_entry:
                raise ValueError("WPK missing .lpk entry")
            lpk_bytes = wpk.read(lpk_entry)
            prev_rel = cfg.get("previewFile")
            if prev_rel and (prefix + prev_rel) in names:
                preview_bytes = wpk.read(prefix + prev_rel)
                preview_name = "preview" + (Path(prev_rel).suffix or ".png")
    elif ext == ".lpk":
        lpk_bytes = src.read_bytes()
        resolved_cfg = Path(config_path) if config_path else src.with_name("config.json")
        if resolved_cfg.is_file():
            cfg = json.loads(resolved_cfg.read_text(encoding="utf-8"))
    else:
        raise ValueError(f"Unsupported package extension: {ext}")

    archive = _LpkArchive(lpk_bytes, cfg)
    title = sanitize_name(cfg.get("title") or archive.mlve.get("name") or src.stem, fallback=src.stem)
    out_base = Path(models_root).resolve() / title
    out_base.mkdir(parents=True, exist_ok=True)

    report = ImportReport(title=title, output_dir=str(out_base))
    if preview_bytes:
        (out_base / preview_name).write_bytes(preview_bytes)
        report.extracted_files += 1
    if cfg:
        (out_base / "workshop_meta.json").write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        report.extracted_files += 1

    chara_list = archive.mlve.get("list") or []
    multi_chara = len(chara_list) > 1
    for c_idx, chara in enumerate(chara_list):
        c_name = sanitize_name(chara.get("character") or f"character_{c_idx}", f"character_{c_idx}")
        c_dir = (out_base / c_name) if multi_chara else out_base

        av_ref = chara.get("avatar")
        if av_ref and av_ref in archive.lz.namelist():
            av_bytes = archive.decrypt_entry(av_ref)
            av_ext, _ = detect_file_type(av_bytes)
            c_dir.mkdir(parents=True, exist_ok=True)
            (c_dir / f"avatar{av_ext}").write_bytes(av_bytes)
            report.extracted_files += 1

        costumes = chara.get("costume") or []
        multi_cos = len(costumes) > 1
        for cos_idx, cos in enumerate(costumes):
            cos_path = str(cos.get("path") or "")
            if not cos_path:
                continue
            cos_name = sanitize_name(cos.get("name") or f"costume_{cos_idx}", f"costume_{cos_idx}")
            t_dir = (c_dir / cos_name) if multi_cos else c_dir
            t_dir.mkdir(parents=True, exist_ok=True)
            stem = "model" if (multi_chara or multi_cos) else title
            _normalize_model(archive, cos_path, stem, t_dir, report)

    return report
