import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def contrast(first, second):
    def luminance(value):
        channels = [int(value[index:index + 2], 16) / 255 for index in (1, 3, 5)]
        linear = [channel / 12.92 if channel <= 0.04045
                  else ((channel + 0.055) / 1.055) ** 2.4 for channel in channels]
        return sum(channel * weight for channel, weight in zip(linear, (0.2126, 0.7152, 0.0722)))

    values = sorted((luminance(first), luminance(second)))
    return (values[1] + 0.05) / (values[0] + 0.05)


class LightThemeTests(unittest.TestCase):
    def test_theme_tokens_and_text_contrast(self):
        css = (ROOT / "static/css/control-room.css").read_text()
        tokens = dict(re.findall(r"^\s*--([\w-]+):\s*(#[0-9a-f]{6});", css, re.M | re.I))
        for name, value in {
            "page": "#faf9f6", "surface": "#ffffff", "accent": "#e86946",
            "ink": "#171717", "muted": "#666666", "line": "#e5e5e5",
        }.items():
            self.assertEqual(tokens[name].lower(), value)
        for foreground, background in (
            ("ink", "page"), ("muted", "page"), ("accent-text", "surface"),
            ("ink", "accent"), ("ink", "accent-hover"),
        ):
            with self.subTest(foreground=foreground, background=background):
                self.assertGreaterEqual(contrast(tokens[foreground], tokens[background]), 4.5)

    def test_chart_palette_and_tooltip(self):
        script = (ROOT / "static/js/expenses.js").read_text()
        css = (ROOT / "static/css/expenses.css").read_text()
        self.assertIn('const COLORS = ["#e86946"', script)
        self.assertIn(".fa-tip[hidden] { display: none; }", css)
        self.assertNotIn("#101522", script.lower())
