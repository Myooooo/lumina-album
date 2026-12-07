"""Executable contracts keeping README.md in sync with runtime code.

Instead of relying on manual prose reviews, this suite checks every
mechanically verifiable claim in README.md (environment variables & defaults,
persisted vs env-only config fields, frontend script load order, UI tabs,
search modes, themes, and operational limits) directly against the source of
truth in Python and static/index.html.
"""

from __future__ import annotations

import ast
import os
import re
import unittest
from pathlib import Path
from unittest import mock

from photo_reviewer.backup import BACKUP_KEEP, BACKUP_MIN_INTERVAL
from photo_reviewer.config import (
    EDITABLE_FIELDS,
    FOOTPRINT_VIEW_MODES,
    MAP_TILE_PROVIDERS,
    PERSISTED_FIELDS,
    PREVIEW_MODES,
    VIDEO_PROCESSING,
    Config,
)
from photo_reviewer.web.constants import (
    MAX_EXPORT_PHOTOS,
    SEARCH_MODES,
    VISUAL_SEARCH_MAX,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
README_PATH = REPO_ROOT / "README.md"
INDEX_HTML_PATH = REPO_ROOT / "static" / "index.html"
CONFIG_PY_PATH = REPO_ROOT / "photo_reviewer" / "config.py"
APP_PY_PATH = REPO_ROOT / "app.py"
DOM_TEST_PATH = REPO_ROOT / "tests" / "frontend_dom.test.js"


def _parse_readme_env_table(readme: str) -> dict[str, tuple[str, str]]:
    """Return ``{env_var: (default_str, description)}`` from README's config table."""
    rows: dict[str, tuple[str, str]] = {}
    pattern = re.compile(
        r"^\|\s*`(PHOTO_[A-Z0-9_]+)`\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|$",
        re.MULTILINE,
    )
    for match in pattern.finditer(readme):
        var = match.group(1)
        default_raw = match.group(2).strip().strip("`")
        desc = match.group(3).strip()
        if var in rows:
            raise AssertionError(f"Duplicate env var row in README.md: {var}")
        rows[var] = (default_raw, desc)
    return rows


def _extract_config_field_env_map() -> dict[str, str]:
    """Map ``Config`` dataclass field names to the ``PHOTO_*`` env var they read."""
    tree = ast.parse(CONFIG_PY_PATH.read_text(encoding="utf-8"))
    mapping: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "Config":
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    field_name = stmt.target.id
                    for sub in ast.walk(stmt.value):
                        if (
                            isinstance(sub, ast.Constant)
                            and isinstance(sub.value, str)
                            and sub.value.startswith("PHOTO_")
                        ):
                            mapping[field_name] = sub.value
                            break
    return mapping


def _extract_code_env_vars() -> set[str]:
    """Collect every ``PHOTO_*`` variable read via getenv/_env_bool in config.py & app.py."""
    found: set[str] = set()
    for path in (CONFIG_PY_PATH, APP_PY_PATH):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            func = node.func
            is_env_call = (
                (isinstance(func, ast.Name) and func.id == "_env_bool")
                or (isinstance(func, ast.Attribute) and func.attr == "getenv")
            )
            if not is_env_call:
                continue
            first = node.args[0]
            if (
                isinstance(first, ast.Constant)
                and isinstance(first.value, str)
                and first.value.startswith("PHOTO_")
            ):
                found.add(first.value)
    return found


def _format_runtime_default(var: str, value: object) -> str:
    if var == "PHOTO_DATA_DIR":
        return Path(str(value)).name
    if isinstance(value, bool):
        return "true" if value else "false"
    if value in ("", (), []):
        return "空"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


class ReadmeContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.readme = README_PATH.read_text(encoding="utf-8")
        cls.index_html = INDEX_HTML_PATH.read_text(encoding="utf-8")

    def test_env_var_table_matches_code_1_to_1(self) -> None:
        readme_rows = _parse_readme_env_table(self.readme)
        code_vars = _extract_code_env_vars()
        self.assertEqual(
            set(readme_rows.keys()),
            code_vars,
            msg=(
                f"README vs code PHOTO_* mismatch: "
                f"missing_in_readme={sorted(code_vars - set(readme_rows))}, "
                f"extra_in_readme={sorted(set(readme_rows) - code_vars)}"
            ),
        )

    def test_env_var_defaults_match_config_runtime_defaults(self) -> None:
        readme_rows = _parse_readme_env_table(self.readme)
        field_env_map = _extract_config_field_env_map()

        with mock.patch.dict(os.environ, {}, clear=True):
            for field_name, var in field_env_map.items():
                field_obj = Config.__dataclass_fields__[field_name]
                if callable(field_obj.default_factory):
                    runtime_val = field_obj.default_factory()
                else:
                    runtime_val = field_obj.default

                expected = _format_runtime_default(var, runtime_val)
                documented, _ = readme_rows[var]
                if isinstance(runtime_val, float):
                    self.assertAlmostEqual(
                        float(documented),
                        runtime_val,
                        msg=f"Default drift for {var}: README={documented!r}, Config={runtime_val!r}",
                    )
                else:
                    self.assertEqual(
                        documented,
                        expected,
                        msg=f"Default drift for {var}: README={documented!r}, Config={expected!r}",
                    )

        # PHOTO_OPEN_BROWSER lives in app.py and defaults to enabled ("1")
        self.assertEqual(readme_rows["PHOTO_OPEN_BROWSER"][0], "1")

    def test_env_only_and_persisted_fields_match_readme(self) -> None:
        field_env_map = _extract_config_field_env_map()
        persisted = set(PERSISTED_FIELDS)

        env_only_config_vars = {
            var for fname, var in field_env_map.items() if fname not in persisted
        }
        expected_env_only = {
            "PHOTO_HOST",
            "PHOTO_PORT",
            "PHOTO_DEBUG",
            "PHOTO_DATA_DIR",
            "PHOTO_DB_PATH",
            "PHOTO_ALLOWED_ORIGINS",
            "PHOTO_LAN_READONLY_PIN",
        }
        self.assertEqual(env_only_config_vars, expected_env_only)
        self.assertIn("ffmpeg_path", persisted)
        self.assertIn("ffmpeg_path", EDITABLE_FIELDS)

        env_only_line = next(
            (line for line in self.readme.splitlines() if "只从环境变量读取" in line),
            None,
        )
        self.assertIsNotNone(env_only_line, "README missing env-only summary sentence")
        env_only_sentence_vars = set(
            re.findall(r"`(PHOTO_[A-Z0-9_]+)`", env_only_line.split("；", 1)[0])
        )
        self.assertEqual(
            env_only_sentence_vars,
            expected_env_only | {"PHOTO_OPEN_BROWSER"},
        )

        # Enum options documented in README config rows match config.py constants.
        readme_rows = _parse_readme_env_table(self.readme)
        for option in VIDEO_PROCESSING:
            self.assertIn(f"`{option}`", readme_rows["PHOTO_VIDEO_PROCESSING"][1])
        for option in PREVIEW_MODES:
            self.assertIn(f"`{option}`", readme_rows["PHOTO_VIDEO_PREVIEW_MODE"][1])
        for option in MAP_TILE_PROVIDERS:
            self.assertIn(f"`{option}`", readme_rows["PHOTO_MAP_TILE_PROVIDER"][1])
        for option in FOOTPRINT_VIEW_MODES:
            self.assertIn(f"`{option}`", readme_rows["PHOTO_FOOTPRINT_DEFAULT_VIEW"][1])

    def test_frontend_script_load_order_matches_readme_and_dom_test(self) -> None:
        html_scripts = [
            Path(src).stem
            for src in re.findall(r'<script src="/static/([^"]+)"></script>', self.index_html)
        ]
        self.assertGreater(len(html_scripts), 0)

        match = re.search(
            r"`static/index\.html`\s*按顺序加载普通脚本（([^）]+)）",
            self.readme,
        )
        self.assertIsNotNone(match, "README missing ordered script list")
        readme_scripts = re.findall(r"`([^`]+)`", match.group(1))
        self.assertEqual(readme_scripts, html_scripts)
        self.assertFalse(
            "这六个脚本" in self.readme,
            "README still contains stale '这六个脚本' wording",
        )

        dom_test_src = DOM_TEST_PATH.read_text(encoding="utf-8")
        self.assertIn('<script src="\\/static\\/([^"]+)"><\\/script>', dom_test_src)

    def test_ui_views_settings_tabs_themes_and_search_modes_match_readme(self) -> None:
        # Top-level view tabs inside .view-switcher
        switcher_match = re.search(
            r'<div class="view-switcher"[\s\S]*?</div>',
            self.index_html,
        )
        self.assertIsNotNone(switcher_match)
        view_labels = [
            label.strip()
            for label in re.findall(
                r'<button[^>]*class="view-tab"[^>]*>(?:<span[^>]*></span>)?([^<]+)</button>',
                switcher_match.group(0),
            )
        ]
        self.assertEqual(view_labels, ["相册", "人物", "足迹", "那年今日", "相似回忆"])
        for label in view_labels:
            self.assertIn(f"**{label}**", self.readme)

        # Settings modal tabs
        settings_tabs = re.findall(
            r'class="settings-tab[^"]*"[\s\S]{0,200}?<span class="tab-label">([^<]+)</span>',
            self.index_html,
        )
        self.assertEqual(settings_tabs, ["模型", "图片", "视频", "人物", "地点", "系统"])
        for tab in settings_tabs:
            self.assertIn(f"- **{tab}**", self.readme)

        # Themes in menu and settings picker
        menu_themes = re.findall(
            r'class="theme-menu-item[^"]*"[^>]*data-theme-choice="([^"]+)"',
            self.index_html,
        )
        picker_themes = re.findall(
            r'class="theme-option[^"]*"[^>]*data-theme-choice="([^"]+)"',
            self.index_html,
        )
        self.assertEqual(menu_themes, ["paper", "classic", "vintage"])
        self.assertEqual(picker_themes, menu_themes)
        for theme_label in ("纸质手账", "经典画册", "复古胶片"):
            self.assertIn(f"**{theme_label}**", self.readme)

        # Search modes in index.html match backend SEARCH_MODES and README
        search_select = re.search(r'<select id="searchMode">([\s\S]*?)</select>', self.index_html)
        self.assertIsNotNone(search_select)
        html_modes = tuple(re.findall(r'<option value="([^"]+)">', search_select.group(1)))
        self.assertEqual(html_modes, SEARCH_MODES)
        for mode_label in ("探索回忆", "关键词", "看图搜索"):
            self.assertIn(f"**{mode_label}**", self.readme)

    def test_operational_limits_match_backend_constants(self) -> None:
        self.assertIn(f"最多收 {MAX_EXPORT_PHOTOS} 张", self.readme)
        self.assertIn(f"最多看 {VISUAL_SEARCH_MAX} 张", self.readme)
        self.assertEqual(BACKUP_MIN_INTERVAL % 3600, 0)
        hours = BACKUP_MIN_INTERVAL // 3600
        self.assertIn(f"每 {hours} 小时一次，保留最近 {BACKUP_KEEP} 份", self.readme)


if __name__ == "__main__":
    unittest.main()
