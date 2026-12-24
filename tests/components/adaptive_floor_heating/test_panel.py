"""Check shared registration and recoverable setup failures; related: panel.py."""

from pathlib import Path
from hashlib import sha256
from types import ModuleType, SimpleNamespace
import sys
import unittest
from unittest.mock import AsyncMock, patch

from custom_components.adaptive_floor_heating.panel import async_setup_panel, ENGLISH_URL, MODULE_URL
from custom_components.adaptive_floor_heating.const import DOMAIN


class PanelTests(unittest.IsolatedAsyncioTestCase):
    # Check shared registration both directly and after a retry. Related: panel.py.
    async def test_shared_panel_registration(self):
        for fail_first in (False, True):
            with self.subTest(fail_first=fail_first):
                await self.check_registration(fail_first=fail_first)

    async def check_registration(self, fail_first):
        register = AsyncMock(side_effect=[ValueError("temporary failure"), None] if fail_first else None)
        components = ModuleType("homeassistant.components")
        components.panel_custom = SimpleNamespace(async_register_panel=register)
        http = ModuleType("homeassistant.components.http")
        http.StaticPathConfig = lambda url, path, cache: SimpleNamespace(url=url, path=path, cache=cache)
        hass = SimpleNamespace(data={}, http=SimpleNamespace(async_register_static_paths=AsyncMock()))
        hass.async_add_executor_job = AsyncMock(side_effect=lambda job: job())
        with patch.dict(sys.modules, {"homeassistant.components": components, "homeassistant.components.http": http}), patch("custom_components.adaptive_floor_heating.curve_api.register_curve_api"):
            if fail_first:
                with self.assertRaises(ValueError):
                    await async_setup_panel(hass)
                self.assertFalse(hass.data[DOMAIN].get("panel_registered", False))
            await async_setup_panel(hass)
            await async_setup_panel(hass)
        hass.http.async_register_static_paths.assert_awaited_once()
        config, english = hass.http.async_register_static_paths.call_args.args[0]
        self.assertEqual(english.url, ENGLISH_URL)
        self.assertTrue(Path(english.path).is_file())
        self.assertEqual(config.url, MODULE_URL)
        self.assertTrue(Path(config.path).is_file())
        expected_version = sha256(Path(config.path).read_bytes()).hexdigest()[:16]
        self.assertEqual(register.call_args.kwargs["module_url"], f"{MODULE_URL}?v={expected_version}")
        self.assertFalse(config.cache)
        self.assertEqual(register.await_count, 2 if fail_first else 1)
        self.assertEqual(register.call_args.kwargs["webcomponent_name"], "adaptive-floor-heating-panel")
        self.assertEqual(register.call_args.kwargs["sidebar_title"], "바닥난방")
