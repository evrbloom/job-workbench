"""Fixed synthetic configuration generation after the original isolation bootstrap."""

from __future__ import annotations

import hashlib
import tomllib
from pathlib import Path


def write_demo_config() -> Path:
    from app.offline_safety import require_database_path

    root = require_database_path().parent / "flow-config"
    root.mkdir()
    default = Path(__file__).resolve().parents[1] / "backend/config"
    names = (
        "sites.toml",
        "protocols.toml",
        "policy_templates.toml",
        "profile.toml",
        "unit_values.toml",
        "run_plans.toml",
        "match_rules.toml",
        "guardrails.toml",
        "rules.toml",
    )
    for name in names:
        (root / name).write_bytes((default / name).read_bytes())
    changes = {
        "sites.toml": ("[sites.liepin]\nenabled = true", "[sites.liepin]\nenabled = false"),
        "policy_templates.toml": (
            "[templates.flow.boss]\nautomation_enabled = false",
            "[templates.flow.boss]\nautomation_enabled = true",
        ),
        "profile.toml": ('p1 = ["后端开发"]', "p1 = []"),
        "protocols.toml": (
            'search_base_url = "https://www.zhipin.com/web/geek/jobs"',
            'search_base_url = "https://flow.example.invalid/search"',
        ),
    }
    for name, (old, new) in changes.items():
        text = (root / name).read_text()
        if text.count(old) != 1:
            raise ValueError("Reviewed default configuration changed")
        (root / name).write_text(text.replace(old, new))
    path = root / "unit_values.toml"
    text = path.read_text()
    path.write_text(text[: text.index("\n[sources.liepin]")].rstrip() + "\n")
    refs = [
        line for line in (default / "README.md").read_text().splitlines() if "config-ref:" in line
    ]
    (root / "README.md").write_text(
        "# 本次隔离 Flow 合成配置\n\n"
        "仅当前隔离worker允许boss automation；默认配置仍全部关闭。\n"
        "通用合成输入；列表完成后只进入原JD等待，不称整个Flow完成。\n"
        "保留原完整校验及固定原decisions文件，不授权在线动作。\n\n" + "\n".join(refs) + "\n"
    )
    return root


def structural_diff(old, new, prefix=""):
    if isinstance(old, dict) and isinstance(new, dict):
        rows = []
        for key in sorted(set(old) | set(new)):
            path = f"{prefix}.{key}" if prefix else key
            if key not in old:
                rows.append({"path": path, "old": "<absent>", "new": new[key]})
            elif key not in new:
                rows.append({"path": path, "old": old[key], "new": "<absent>"})
            else:
                rows.extend(structural_diff(old[key], new[key], path))
        return rows
    return [] if old == new else [{"path": prefix, "old": old, "new": new}]


def configuration_receipt(bundle):
    default = Path(__file__).resolve().parents[1] / "backend/config"
    differences = {}
    resources = {}
    for path in sorted(bundle.config_dir.iterdir()):
        resources[path.name] = {
            "path": str(path),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
        if path.suffix == ".toml":
            rows = structural_diff(
                tomllib.loads((default / path.name).read_text()), tomllib.loads(path.read_text())
            )
            if rows:
                differences[path.name] = rows
    return {
        "config_dir": str(bundle.config_dir),
        "raw_count": len(bundle.raw),
        "company_rules_separate": True,
        "differences": differences,
        "resources": resources,
    }
