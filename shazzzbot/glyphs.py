"""Status glyphs for Discord output, kept as escapes so source files stay ASCII.

A status column lines up only if every row's slot is an emoji: emoji and monospace text come from different
fonts, so two spaces miss the emoji width by a device-dependent fraction of a pixel. OK defaults to a small square
that is near-invisible on the dark theme. The bare U+25AA (no U+FE0F) renders as one text cell.
"""
import re

OK = "\u25aa\ufe0f"
GREEN = "\U0001F7E2"
WARN = "\U0001F7E1"
CRIT = "\U0001F534"
BLUE = "\U0001F535"
UNRAID = {"green": GREEN, "yellow": WARN, "red": CRIT, "blue": BLUE}
UNRAID_COLOR = re.compile(r"(green|yellow|red|blue)-(on|blink|off)")
DOWN = "\u2b07\ufe0f"
UP = "\u2b06\ufe0f"
PLAY = "\u25b6"
STOP = "\u25a0"
PAUSE = "\u23f8"

BRAILLE = "\u2800"

NO_DATA = "\u2840"
BLOCKS = "\u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"
