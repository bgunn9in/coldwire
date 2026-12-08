import os
import sys
import unittest
from unittest.mock import MagicMock, patch

import desktop_theme as theme


class SystemThemeTests(unittest.TestCase):
    def test_windows_uses_app_appearance(self):
        registry = MagicMock()
        with patch.object(theme.sys, 'platform', 'win32'), patch.dict(sys.modules, {'winreg': registry}):
            for value, dark in ((0, True), (1, False)):
                registry.QueryValueEx.return_value = (value, 4)
                self.assertIs(theme.system_dark(), dark)
            registry.QueryValueEx.assert_called_with(
                registry.OpenKey.return_value.__enter__.return_value, 'AppsUseLightTheme')

    def test_macos_defaults_to_light_when_appearance_is_unset(self):
        with patch.object(theme.sys, 'platform', 'darwin'), patch.object(theme, 'setting') as setting:
            setting.return_value = 'Dark'
            self.assertTrue(theme.system_dark())
            setting.return_value = ''
            self.assertFalse(theme.system_dark())
            setting.assert_called_with('/usr/bin/defaults', 'read', '-g', 'AppleInterfaceStyle')

    def test_linux_portal_preferences_and_gnome_fallback(self):
        with (patch.object(theme.sys, 'platform', 'linux'), patch.dict(os.environ, {}, clear=True),
              patch.object(theme, 'setting') as setting):
            for preference, dark in ((1, True), (2, False)):
                setting.return_value = f'(<uint32 {preference}>,)'
                self.assertIs(theme.system_dark(), dark)
            setting.side_effect = ['(<uint32 0>,)', "'prefer-dark'"]
            self.assertTrue(theme.system_dark())

    def test_kde_custom_theme_uses_window_color_when_portal_is_unavailable(self):
        with (patch.object(theme.sys, 'platform', 'linux'),
              patch.dict(os.environ, {'XDG_CURRENT_DESKTOP': 'KDE'}, clear=True),
              patch.object(theme, 'setting', side_effect=['', '35,38,41'])):
            self.assertTrue(theme.system_dark())
