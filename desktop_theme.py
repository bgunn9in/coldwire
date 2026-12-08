"""System appearance and the two WINTERMUTE palettes."""

from dataclasses import dataclass
import os
import re
import subprocess
import sys


@dataclass(frozen=True)
class Palette:
    canvas: str
    surface: str
    hover: str
    edge: str
    text: str
    muted: str
    highlight: str
    highlight_hover: str
    green: str
    blue: str
    red: str
    amber: str

    @property
    def ink(self):
        return {'#': self.green, '+': self.blue, '!': self.amber, 'x': self.red}


DARK = Palette(
    canvas='#070d13', surface='#0e1922', hover='#142631', edge='#2d4653',
    text='#e6f1f5', muted='#a5bac5', highlight='#15535d', highlight_hover='#1d6975',
    green='#66dbb2', blue='#67b7ff', red='#ff929c', amber='#ffc675',
)
LIGHT = Palette(
    canvas='#edf3f6', surface='#fafcfd', hover='#dceaf0', edge='#91aab8',
    text='#142a36', muted='#486271', highlight='#17616b', highlight_hover='#124e58',
    green='#086851', blue='#1b629c', red='#a02a3b', amber='#815218',
)
ON_HIGHLIGHT = '#f1faff'
WINDOWS_APPEARANCE = r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize'
PORTAL_APPEARANCE = ('gdbus', 'call', '--session', '--dest', 'org.freedesktop.portal.Desktop',
                     '--object-path', '/org/freedesktop/portal/desktop',
                     '--method', 'org.freedesktop.portal.Settings.Read',
                     'org.freedesktop.appearance', 'color-scheme')


def setting(*command):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=1, check=False)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ''
    return result.stdout.strip() if result.returncode == 0 else ''


def system_dark():
    if sys.platform == 'win32':
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WINDOWS_APPEARANCE) as key:
                return winreg.QueryValueEx(key, 'AppsUseLightTheme')[0] == 0
        except OSError:
            return False
    if sys.platform == 'darwin':
        return setting('/usr/bin/defaults', 'read', '-g', 'AppleInterfaceStyle').lower() == 'dark'
    if sys.platform.startswith('linux'):
        explicit = os.environ.get('GTK_THEME', '')
        if explicit:
            return 'dark' in explicit.lower()
        match = re.search(r'\buint32 ([012])\b', setting(*PORTAL_APPEARANCE))
        if match and match[1] != '0':
            return match[1] == '1'
        desktop = os.environ.get('XDG_CURRENT_DESKTOP', '').lower()
        if 'kde' in desktop:
            for executable in ('kreadconfig6', 'kreadconfig5'):
                color = setting(executable, '--group', 'Colors:Window', '--key', 'BackgroundNormal')
                if re.fullmatch(r'\d{1,3},\d{1,3},\d{1,3}', color):
                    red, green, blue = map(int, color.split(','))
                    return 0.213 * red + 0.715 * green + 0.072 * blue < 128
                scheme = setting(executable, '--group', 'General', '--key', 'ColorScheme')
                if scheme:
                    return 'dark' in scheme.lower()
        if 'xfce' in desktop:
            theme = setting('xfconf-query', '-c', 'xsettings', '-p', '/Net/ThemeName')
            if theme:
                return 'dark' in theme.lower()
        preference = setting('gsettings', 'get', 'org.gnome.desktop.interface', 'color-scheme')
        if 'prefer-dark' in preference or 'prefer-light' in preference:
            return 'prefer-dark' in preference
        return 'dark' in setting('gsettings', 'get', 'org.gnome.desktop.interface', 'gtk-theme').lower()
    return False


def native_title_bar(window, dark):
    if sys.platform != 'win32':
        return
    import ctypes
    from ctypes import wintypes

    try:
        get_ancestor = ctypes.windll.user32.GetAncestor
        get_ancestor.argtypes = (wintypes.HWND, wintypes.UINT)
        get_ancestor.restype = wintypes.HWND
        handle = get_ancestor(window.winfo_id(), 2)
        use_dark = wintypes.BOOL(dark)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            wintypes.HWND(handle), 20, ctypes.byref(use_dark), ctypes.sizeof(use_dark))
    except (AttributeError, OSError):
        pass
