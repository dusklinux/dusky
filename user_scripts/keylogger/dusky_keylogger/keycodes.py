"""Linux evdev key codes, classification, and US-layout character maps.

Canonical codes: include/uapi/linux/input-event-codes.h
Character resolution is US QWERTY plus the ISO 102nd key and the
keypad (NumLock-aware). No layout daemon, no XKB, no Wayland.
"""

from enum import StrEnum

# ---------------------------------------------------------------------------
# Event / LED codes (linux/input-event-codes.h)
# ---------------------------------------------------------------------------
EV_SYN = 0x00
EV_KEY = 0x01
EV_REL = 0x02
EV_ABS = 0x03
EV_MSC = 0x04
EV_LED = 0x11

SYN_REPORT = 0x00
SYN_CONFIG = 0x01
SYN_MT_REPORT = 0x02
SYN_DROPPED = 0x03

LED_NUML = 0x00
LED_CAPSL = 0x01
LED_SCROLLL = 0x02

KEY_MAX = 0x2FF

# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------
KEY_ESC = 1
KEY_1 = 2
KEY_2 = 3
KEY_3 = 4
KEY_4 = 5
KEY_5 = 6
KEY_6 = 7
KEY_7 = 8
KEY_8 = 9
KEY_9 = 10
KEY_0 = 11
KEY_MINUS = 12
KEY_EQUAL = 13
KEY_BACKSPACE = 14
KEY_TAB = 15
KEY_Q = 16
KEY_W = 17
KEY_E = 18
KEY_R = 19
KEY_T = 20
KEY_Y = 21
KEY_U = 22
KEY_I = 23
KEY_O = 24
KEY_P = 25
KEY_LEFTBRACE = 26
KEY_RIGHTBRACE = 27
KEY_ENTER = 28
KEY_LEFTCTRL = 29
KEY_A = 30
KEY_S = 31
KEY_D = 32
KEY_F = 33
KEY_G = 34
KEY_H = 35
KEY_J = 36
KEY_K = 37
KEY_L = 38
KEY_SEMICOLON = 39
KEY_APOSTROPHE = 40
KEY_GRAVE = 41
KEY_LEFTSHIFT = 42
KEY_BACKSLASH = 43
KEY_Z = 44
KEY_X = 45
KEY_C = 46
KEY_V = 47
KEY_B = 48
KEY_N = 49
KEY_M = 50
KEY_COMMA = 51
KEY_DOT = 52
KEY_SLASH = 53
KEY_RIGHTSHIFT = 54
KEY_KPASTERISK = 55
KEY_LEFTALT = 56
KEY_SPACE = 57
KEY_CAPSLOCK = 58
KEY_F1 = 59
KEY_F2 = 60
KEY_F3 = 61
KEY_F4 = 62
KEY_F5 = 63
KEY_F6 = 64
KEY_F7 = 65
KEY_F8 = 66
KEY_F9 = 67
KEY_F10 = 68
KEY_NUMLOCK = 69
KEY_SCROLLLOCK = 70
KEY_KP7 = 71
KEY_KP8 = 72
KEY_KP9 = 73
KEY_KPMINUS = 74
KEY_KP4 = 75
KEY_KP5 = 76
KEY_KP6 = 77
KEY_KPPLUS = 78
KEY_KP1 = 79
KEY_KP2 = 80
KEY_KP3 = 81
KEY_KP0 = 82
KEY_KPDOT = 83
KEY_ZENKAKUHANKAKU = 85
KEY_102ND = 86
KEY_F11 = 87
KEY_F12 = 88
KEY_RO = 89
KEY_KATAKANA = 90
KEY_HIRAGANA = 91
KEY_HENKAN = 92
KEY_KATAKANAHIRAGANA = 93
KEY_MUHENKAN = 94
KEY_KPJPCOMMA = 95
KEY_KPENTER = 96
KEY_RIGHTCTRL = 97
KEY_KPSLASH = 98
KEY_SYSRQ = 99
KEY_RIGHTALT = 100
KEY_LINEFEED = 101
KEY_HOME = 102
KEY_UP = 103
KEY_PAGEUP = 104
KEY_LEFT = 105
KEY_RIGHT = 106
KEY_END = 107
KEY_DOWN = 108
KEY_PAGEDOWN = 109
KEY_INSERT = 110
KEY_DELETE = 111
KEY_MACRO = 112
KEY_MUTE = 113
KEY_VOLUMEDOWN = 114
KEY_VOLUMEUP = 115
KEY_POWER = 116
KEY_KPEQUAL = 117
KEY_KPPLUSMINUS = 118
KEY_PAUSE = 119
KEY_SCALE = 120
KEY_KPCOMMA = 121
KEY_HANGEUL = 122
KEY_HANJA = 123
KEY_YEN = 124
KEY_LEFTMETA = 125
KEY_RIGHTMETA = 126
KEY_COMPOSE = 127
KEY_STOP = 128
KEY_AGAIN = 129
KEY_PROPS = 130
KEY_UNDO = 131
KEY_FRONT = 132
KEY_COPY = 133
KEY_OPEN = 134
KEY_PASTE = 135
KEY_FIND = 136
KEY_CUT = 137
KEY_HELP = 138
KEY_MENU = 139
KEY_CALC = 140
KEY_SETUP = 141
KEY_SLEEP = 142
KEY_WAKEUP = 143
KEY_FILE = 144
KEY_SENDFILE = 145
KEY_DELETEFILE = 146
KEY_XFER = 147
KEY_PROG1 = 148
KEY_PROG2 = 149
KEY_WWW = 150
KEY_MSDOS = 151
KEY_COFFEE = 152
KEY_ROTATE_DISPLAY = 153
KEY_CYCLEWINDOWS = 154
KEY_MAIL = 155
KEY_BOOKMARKS = 156
KEY_COMPUTER = 157
KEY_BACK = 158
KEY_FORWARD = 159
KEY_CLOSECD = 160
KEY_EJECTCD = 161
KEY_EJECTCLOSECD = 162
KEY_NEXTSONG = 163
KEY_PLAYPAUSE = 164
KEY_PREVIOUSSONG = 165
KEY_STOPCD = 166
KEY_RECORD = 167
KEY_REWIND = 168
KEY_PHONE = 169
KEY_ISO = 170
KEY_CONFIG = 171
KEY_HOMEPAGE = 172
KEY_REFRESH = 173
KEY_EXIT = 174
KEY_MOVE = 175
KEY_EDIT = 176
KEY_SCROLLUP = 177
KEY_SCROLLDOWN = 178
KEY_KPLEFTPAREN = 179
KEY_KPRIGHTPAREN = 180
KEY_NEW = 181
KEY_REDO = 182
KEY_F13 = 183
KEY_F14 = 184
KEY_F15 = 185
KEY_F16 = 186
KEY_F17 = 187
KEY_F18 = 188
KEY_F19 = 189
KEY_F20 = 190
KEY_F21 = 191
KEY_F22 = 192
KEY_F23 = 193
KEY_F24 = 194
KEY_PLAYCD = 200
KEY_PAUSECD = 201
KEY_PROG3 = 202
KEY_PROG4 = 203
KEY_DASHBOARD = 204
KEY_SUSPEND = 205
KEY_CLOSE = 206
KEY_PLAY = 207
KEY_FASTFORWARD = 208
KEY_BASSBOOST = 209
KEY_PRINT = 210
KEY_HP = 211
KEY_CAMERA = 212
KEY_SOUND = 213
KEY_QUESTION = 214
KEY_EMAIL = 215
KEY_CHAT = 216
KEY_SEARCH = 217
KEY_CONNECT = 218
KEY_FINANCE = 219
KEY_SPORT = 220
KEY_SHOP = 221
KEY_ALTERASE = 222
KEY_CANCEL = 223
KEY_BRIGHTNESSDOWN = 224
KEY_BRIGHTNESSUP = 225
KEY_MEDIA = 226
KEY_SWITCHVIDEOMODE = 227
KEY_KBDILLUMTOGGLE = 228
KEY_KBDILLUMDOWN = 229
KEY_KBDILLUMUP = 230
KEY_SEND = 231
KEY_REPLY = 232
KEY_FORWARDMAIL = 233
KEY_SAVE = 234
KEY_DOCUMENTS = 235
KEY_BATTERY = 236
KEY_BLUETOOTH = 237
KEY_WLAN = 238
KEY_UWB = 239
KEY_UNKNOWN = 240
KEY_VIDEO_NEXT = 241
KEY_VIDEO_PREV = 242
KEY_BRIGHTNESS_CYCLE = 243
KEY_BRIGHTNESS_AUTO = 244
KEY_DISPLAY_OFF = 245
KEY_WWAN = 246
KEY_RFKILL = 247
KEY_MICMUTE = 248

# Names for the extended KEY_* namespace (0x160 onward).  The constants above
# stay explicit for the common keys; this table keeps key_name() in sync with
# input-event-codes.h without 270 more module-level globals.  Aliases resolve
# to the name python-evdev reports first.
_EXTRA_KEY_NAMES: dict[int, str] = {
    0x160: "KEY_OK",
    0x161: "KEY_SELECT",
    0x162: "KEY_GOTO",
    0x163: "KEY_CLEAR",
    0x164: "KEY_POWER2",
    0x165: "KEY_OPTION",
    0x166: "KEY_INFO",
    0x167: "KEY_TIME",
    0x168: "KEY_VENDOR",
    0x169: "KEY_ARCHIVE",
    0x16A: "KEY_PROGRAM",
    0x16B: "KEY_CHANNEL",
    0x16C: "KEY_FAVORITES",
    0x16D: "KEY_EPG",
    0x16E: "KEY_PVR",
    0x16F: "KEY_MHP",
    0x170: "KEY_LANGUAGE",
    0x171: "KEY_TITLE",
    0x172: "KEY_SUBTITLE",
    0x173: "KEY_ANGLE",
    0x174: "KEY_FULL_SCREEN",
    0x175: "KEY_MODE",
    0x176: "KEY_KEYBOARD",
    0x177: "KEY_ASPECT_RATIO",
    0x178: "KEY_PC",
    0x179: "KEY_TV",
    0x17A: "KEY_TV2",
    0x17B: "KEY_VCR",
    0x17C: "KEY_VCR2",
    0x17D: "KEY_SAT",
    0x17E: "KEY_SAT2",
    0x17F: "KEY_CD",
    0x180: "KEY_TAPE",
    0x181: "KEY_RADIO",
    0x182: "KEY_TUNER",
    0x183: "KEY_PLAYER",
    0x184: "KEY_TEXT",
    0x185: "KEY_DVD",
    0x186: "KEY_AUX",
    0x187: "KEY_MP3",
    0x188: "KEY_AUDIO",
    0x189: "KEY_VIDEO",
    0x18A: "KEY_DIRECTORY",
    0x18B: "KEY_LIST",
    0x18C: "KEY_MEMO",
    0x18D: "KEY_CALENDAR",
    0x18E: "KEY_RED",
    0x18F: "KEY_GREEN",
    0x190: "KEY_YELLOW",
    0x191: "KEY_BLUE",
    0x192: "KEY_CHANNELUP",
    0x193: "KEY_CHANNELDOWN",
    0x194: "KEY_FIRST",
    0x195: "KEY_LAST",
    0x196: "KEY_AB",
    0x197: "KEY_NEXT",
    0x198: "KEY_RESTART",
    0x199: "KEY_SLOW",
    0x19A: "KEY_SHUFFLE",
    0x19B: "KEY_BREAK",
    0x19C: "KEY_PREVIOUS",
    0x19D: "KEY_DIGITS",
    0x19E: "KEY_TEEN",
    0x19F: "KEY_TWEN",
    0x1A0: "KEY_VIDEOPHONE",
    0x1A1: "KEY_GAMES",
    0x1A2: "KEY_ZOOMIN",
    0x1A3: "KEY_ZOOMOUT",
    0x1A4: "KEY_ZOOMRESET",
    0x1A5: "KEY_WORDPROCESSOR",
    0x1A6: "KEY_EDITOR",
    0x1A7: "KEY_SPREADSHEET",
    0x1A8: "KEY_GRAPHICSEDITOR",
    0x1A9: "KEY_PRESENTATION",
    0x1AA: "KEY_DATABASE",
    0x1AB: "KEY_NEWS",
    0x1AC: "KEY_VOICEMAIL",
    0x1AD: "KEY_ADDRESSBOOK",
    0x1AE: "KEY_MESSENGER",
    0x1AF: "KEY_BRIGHTNESS_TOGGLE",
    0x1B0: "KEY_SPELLCHECK",
    0x1B1: "KEY_LOGOFF",
    0x1B2: "KEY_DOLLAR",
    0x1B3: "KEY_EURO",
    0x1B4: "KEY_FRAMEBACK",
    0x1B5: "KEY_FRAMEFORWARD",
    0x1B6: "KEY_CONTEXT_MENU",
    0x1B7: "KEY_MEDIA_REPEAT",
    0x1B8: "KEY_10CHANNELSUP",
    0x1B9: "KEY_10CHANNELSDOWN",
    0x1BA: "KEY_IMAGES",
    0x1BC: "KEY_NOTIFICATION_CENTER",
    0x1BD: "KEY_PICKUP_PHONE",
    0x1BE: "KEY_HANGUP_PHONE",
    0x1BF: "KEY_LINK_PHONE",
    0x1C0: "KEY_DEL_EOL",
    0x1C1: "KEY_DEL_EOS",
    0x1C2: "KEY_INS_LINE",
    0x1C3: "KEY_DEL_LINE",
    0x1D0: "KEY_FN",
    0x1D1: "KEY_FN_ESC",
    0x1D2: "KEY_FN_F1",
    0x1D3: "KEY_FN_F2",
    0x1D4: "KEY_FN_F3",
    0x1D5: "KEY_FN_F4",
    0x1D6: "KEY_FN_F5",
    0x1D7: "KEY_FN_F6",
    0x1D8: "KEY_FN_F7",
    0x1D9: "KEY_FN_F8",
    0x1DA: "KEY_FN_F9",
    0x1DB: "KEY_FN_F10",
    0x1DC: "KEY_FN_F11",
    0x1DD: "KEY_FN_F12",
    0x1DE: "KEY_FN_1",
    0x1DF: "KEY_FN_2",
    0x1E0: "KEY_FN_D",
    0x1E1: "KEY_FN_E",
    0x1E2: "KEY_FN_F",
    0x1E3: "KEY_FN_S",
    0x1E4: "KEY_FN_B",
    0x1E5: "KEY_FN_RIGHT_SHIFT",
    0x1F1: "KEY_BRL_DOT1",
    0x1F2: "KEY_BRL_DOT2",
    0x1F3: "KEY_BRL_DOT3",
    0x1F4: "KEY_BRL_DOT4",
    0x1F5: "KEY_BRL_DOT5",
    0x1F6: "KEY_BRL_DOT6",
    0x1F7: "KEY_BRL_DOT7",
    0x1F8: "KEY_BRL_DOT8",
    0x1F9: "KEY_BRL_DOT9",
    0x1FA: "KEY_BRL_DOT10",
    0x200: "KEY_NUMERIC_0",
    0x201: "KEY_NUMERIC_1",
    0x202: "KEY_NUMERIC_2",
    0x203: "KEY_NUMERIC_3",
    0x204: "KEY_NUMERIC_4",
    0x205: "KEY_NUMERIC_5",
    0x206: "KEY_NUMERIC_6",
    0x207: "KEY_NUMERIC_7",
    0x208: "KEY_NUMERIC_8",
    0x209: "KEY_NUMERIC_9",
    0x20A: "KEY_NUMERIC_STAR",
    0x20B: "KEY_NUMERIC_POUND",
    0x20C: "KEY_NUMERIC_A",
    0x20D: "KEY_NUMERIC_B",
    0x20E: "KEY_NUMERIC_C",
    0x20F: "KEY_NUMERIC_D",
    0x210: "KEY_CAMERA_FOCUS",
    0x211: "KEY_WPS_BUTTON",
    0x212: "KEY_TOUCHPAD_TOGGLE",
    0x213: "KEY_TOUCHPAD_ON",
    0x214: "KEY_TOUCHPAD_OFF",
    0x215: "KEY_CAMERA_ZOOMIN",
    0x216: "KEY_CAMERA_ZOOMOUT",
    0x217: "KEY_CAMERA_UP",
    0x218: "KEY_CAMERA_DOWN",
    0x219: "KEY_CAMERA_LEFT",
    0x21A: "KEY_CAMERA_RIGHT",
    0x21B: "KEY_ATTENDANT_ON",
    0x21C: "KEY_ATTENDANT_OFF",
    0x21D: "KEY_ATTENDANT_TOGGLE",
    0x21E: "KEY_LIGHTS_TOGGLE",
    0x230: "KEY_ALS_TOGGLE",
    0x231: "KEY_ROTATE_LOCK_TOGGLE",
    0x232: "KEY_REFRESH_RATE_TOGGLE",
    0x240: "KEY_BUTTONCONFIG",
    0x241: "KEY_TASKMANAGER",
    0x242: "KEY_JOURNAL",
    0x243: "KEY_CONTROLPANEL",
    0x244: "KEY_APPSELECT",
    0x245: "KEY_SCREENSAVER",
    0x246: "KEY_VOICECOMMAND",
    0x247: "KEY_ASSISTANT",
    0x248: "KEY_KBD_LAYOUT_NEXT",
    0x249: "KEY_EMOJI_PICKER",
    0x24A: "KEY_DICTATE",
    0x24B: "KEY_CAMERA_ACCESS_ENABLE",
    0x24C: "KEY_CAMERA_ACCESS_DISABLE",
    0x24D: "KEY_CAMERA_ACCESS_TOGGLE",
    0x24E: "KEY_ACCESSIBILITY",
    0x24F: "KEY_DO_NOT_DISTURB",
    0x250: "KEY_BRIGHTNESS_MIN",
    0x251: "KEY_BRIGHTNESS_MAX",
    0x252: "KEY_EPRIVACY_SCREEN_ON",
    0x253: "KEY_EPRIVACY_SCREEN_OFF",
    0x254: "KEY_ACTION_ON_SELECTION",
    0x255: "KEY_CONTEXTUAL_INSERT",
    0x256: "KEY_CONTEXTUAL_QUERY",
    0x260: "KEY_KBDINPUTASSIST_PREV",
    0x261: "KEY_KBDINPUTASSIST_NEXT",
    0x262: "KEY_KBDINPUTASSIST_PREVGROUP",
    0x263: "KEY_KBDINPUTASSIST_NEXTGROUP",
    0x264: "KEY_KBDINPUTASSIST_ACCEPT",
    0x265: "KEY_KBDINPUTASSIST_CANCEL",
    0x266: "KEY_RIGHT_UP",
    0x267: "KEY_RIGHT_DOWN",
    0x268: "KEY_LEFT_UP",
    0x269: "KEY_LEFT_DOWN",
    0x26A: "KEY_ROOT_MENU",
    0x26B: "KEY_MEDIA_TOP_MENU",
    0x26C: "KEY_NUMERIC_11",
    0x26D: "KEY_NUMERIC_12",
    0x26E: "KEY_AUDIO_DESC",
    0x26F: "KEY_3D_MODE",
    0x270: "KEY_NEXT_FAVORITE",
    0x271: "KEY_STOP_RECORD",
    0x272: "KEY_PAUSE_RECORD",
    0x273: "KEY_VOD",
    0x274: "KEY_UNMUTE",
    0x275: "KEY_FASTREVERSE",
    0x276: "KEY_SLOWREVERSE",
    0x277: "KEY_DATA",
    0x278: "KEY_ONSCREEN_KEYBOARD",
    0x279: "KEY_PRIVACY_SCREEN_TOGGLE",
    0x27A: "KEY_SELECTIVE_SCREENSHOT",
    0x27B: "KEY_NEXT_ELEMENT",
    0x27C: "KEY_PREVIOUS_ELEMENT",
    0x27D: "KEY_AUTOPILOT_ENGAGE_TOGGLE",
    0x27E: "KEY_MARK_WAYPOINT",
    0x27F: "KEY_SOS",
    0x280: "KEY_NAV_CHART",
    0x281: "KEY_FISHING_CHART",
    0x282: "KEY_SINGLE_RANGE_RADAR",
    0x283: "KEY_DUAL_RANGE_RADAR",
    0x284: "KEY_RADAR_OVERLAY",
    0x285: "KEY_TRADITIONAL_SONAR",
    0x286: "KEY_CLEARVU_SONAR",
    0x287: "KEY_SIDEVU_SONAR",
    0x288: "KEY_NAV_INFO",
    0x289: "KEY_BRIGHTNESS_MENU",
    0x290: "KEY_MACRO1",
    0x291: "KEY_MACRO2",
    0x292: "KEY_MACRO3",
    0x293: "KEY_MACRO4",
    0x294: "KEY_MACRO5",
    0x295: "KEY_MACRO6",
    0x296: "KEY_MACRO7",
    0x297: "KEY_MACRO8",
    0x298: "KEY_MACRO9",
    0x299: "KEY_MACRO10",
    0x29A: "KEY_MACRO11",
    0x29B: "KEY_MACRO12",
    0x29C: "KEY_MACRO13",
    0x29D: "KEY_MACRO14",
    0x29E: "KEY_MACRO15",
    0x29F: "KEY_MACRO16",
    0x2A0: "KEY_MACRO17",
    0x2A1: "KEY_MACRO18",
    0x2A2: "KEY_MACRO19",
    0x2A3: "KEY_MACRO20",
    0x2A4: "KEY_MACRO21",
    0x2A5: "KEY_MACRO22",
    0x2A6: "KEY_MACRO23",
    0x2A7: "KEY_MACRO24",
    0x2A8: "KEY_MACRO25",
    0x2A9: "KEY_MACRO26",
    0x2AA: "KEY_MACRO27",
    0x2AB: "KEY_MACRO28",
    0x2AC: "KEY_MACRO29",
    0x2AD: "KEY_MACRO30",
    0x2B0: "KEY_MACRO_RECORD_START",
    0x2B1: "KEY_MACRO_RECORD_STOP",
    0x2B2: "KEY_MACRO_PRESET_CYCLE",
    0x2B3: "KEY_MACRO_PRESET1",
    0x2B4: "KEY_MACRO_PRESET2",
    0x2B5: "KEY_MACRO_PRESET3",
    0x2B8: "KEY_KBD_LCD_MENU1",
    0x2B9: "KEY_KBD_LCD_MENU2",
    0x2BA: "KEY_KBD_LCD_MENU3",
    0x2BB: "KEY_KBD_LCD_MENU4",
    0x2BC: "KEY_KBD_LCD_MENU5",
    0x2BD: "KEY_PERFORMANCE",
}

# ---------------------------------------------------------------------------
# Groups
# ---------------------------------------------------------------------------
BACKSPACE_KEYS = frozenset({KEY_BACKSPACE})

SHIFT_KEYS = frozenset({KEY_LEFTSHIFT, KEY_RIGHTSHIFT})

SHORTCUT_MODIFIER_KEYS = frozenset(
    {KEY_LEFTCTRL, KEY_RIGHTCTRL, KEY_LEFTMETA, KEY_RIGHTMETA}
)

MODIFIER_KEYS = frozenset(
    {
        KEY_LEFTCTRL,
        KEY_RIGHTCTRL,
        KEY_LEFTSHIFT,
        KEY_RIGHTSHIFT,
        KEY_LEFTALT,
        KEY_RIGHTALT,
        KEY_LEFTMETA,
        KEY_RIGHTMETA,
        KEY_CAPSLOCK,
        KEY_COMPOSE,
        KEY_NUMLOCK,
        KEY_SCROLLLOCK,
    }
)

NAVIGATION_KEYS = frozenset(
    {
        KEY_HOME,
        KEY_UP,
        KEY_PAGEUP,
        KEY_LEFT,
        KEY_RIGHT,
        KEY_END,
        KEY_DOWN,
        KEY_PAGEDOWN,
        KEY_INSERT,
        KEY_DELETE,
    }
)

FUNCTION_KEYS = frozenset(
    {
        KEY_F1,
        KEY_F2,
        KEY_F3,
        KEY_F4,
        KEY_F5,
        KEY_F6,
        KEY_F7,
        KEY_F8,
        KEY_F9,
        KEY_F10,
        KEY_F11,
        KEY_F12,
        KEY_F13,
        KEY_F14,
        KEY_F15,
        KEY_F16,
        KEY_F17,
        KEY_F18,
        KEY_F19,
        KEY_F20,
        KEY_F21,
        KEY_F22,
        KEY_F23,
        KEY_F24,
    }
)

# Keypad keys that become navigation when NumLock is off.
KEYPAD_NAV_KEYS = frozenset(
    {
        KEY_KP0,
        KEY_KP1,
        KEY_KP2,
        KEY_KP3,
        KEY_KP4,
        KEY_KP5,
        KEY_KP6,
        KEY_KP7,
        KEY_KP8,
        KEY_KP9,
        KEY_KPDOT,
    }
)

KEYPAD_KEYS = KEYPAD_NAV_KEYS | frozenset(
    {
        KEY_KPASTERISK,
        KEY_KPMINUS,
        KEY_KPPLUS,
        KEY_KPENTER,
        KEY_KPSLASH,
        KEY_KPEQUAL,
        KEY_KPPLUSMINUS,
        KEY_KPCOMMA,
        KEY_KPLEFTPAREN,
        KEY_KPRIGHTPAREN,
    }
)


# Exact BTN_* ranges from include/uapi/linux/input-event-codes.h.  The gaps
# between these ranges are reserved, not buttons, and must not be swallowed by
# a loose range test on combo keyboard/mouse devices.
_BUTTON_RANGES: tuple[tuple[int, int], ...] = (
    (0x100, 0x109),  # BTN_MISC / BTN_0 .. BTN_9
    (0x110, 0x117),  # BTN_MOUSE / BTN_LEFT .. BTN_TASK
    (0x120, 0x12B),  # BTN_JOYSTICK / BTN_TRIGGER .. BTN_BASE6
    (0x12F, 0x12F),  # BTN_DEAD
    (0x130, 0x13E),  # BTN_GAMEPAD / BTN_SOUTH .. BTN_THUMBR
    (0x140, 0x151),  # BTN_DIGI + BTN_WHEEL (incl. BTN_TOOL_*)
    (0x220, 0x227),  # BTN_DPAD_* + BTN_GRIPL/GRIPR/GRIPL2/GRIPR2
    (0x2C0, 0x2E7),  # BTN_TRIGGER_HAPPY1 .. BTN_TRIGGER_HAPPY40
)

_BUTTON_CODES: frozenset[int] = frozenset(
    {*range(lo, hi + 1) for lo, hi in _BUTTON_RANGES}
)


def is_button(key_code: int) -> bool:
    """Return True only for defined BTN_* codes, not reserved gaps."""
    return key_code in _BUTTON_CODES


def is_backspace(key_code: int) -> bool:
    return key_code in BACKSPACE_KEYS


def is_delete(key_code: int) -> bool:
    return key_code == KEY_DELETE


def is_modifier(key_code: int) -> bool:
    return key_code in MODIFIER_KEYS


def is_shift(key_code: int) -> bool:
    return key_code in SHIFT_KEYS


def is_navigation(key_code: int) -> bool:
    return key_code in NAVIGATION_KEYS


def is_shortcut_modifier(key_code: int) -> bool:
    return key_code in SHORTCUT_MODIFIER_KEYS


def is_enter(key_code: int) -> bool:
    return key_code in {KEY_ENTER, KEY_KPENTER}


def is_tab(key_code: int) -> bool:
    return key_code == KEY_TAB


def is_function(key_code: int) -> bool:
    return key_code in FUNCTION_KEYS


def is_keypad(key_code: int) -> bool:
    return key_code in KEYPAD_KEYS


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------
class Kind(StrEnum):
    PRINTABLE = "printable"
    BACKSPACE = "backspace"
    DELETE = "delete"
    ENTER = "enter"
    TAB = "tab"
    ESCAPE = "escape"
    MODIFIER = "modifier"
    NAVIGATION = "navigation"
    FUNCTION = "function"
    OTHER = "other"


# Stable aliases so existing queries / tests keep working.
KIND_PRINTABLE = Kind.PRINTABLE
KIND_BACKSPACE = Kind.BACKSPACE
KIND_DELETE = Kind.DELETE
KIND_ENTER = Kind.ENTER
KIND_TAB = Kind.TAB
KIND_ESCAPE = Kind.ESCAPE
KIND_MODIFIER = Kind.MODIFIER
KIND_NAVIGATION = Kind.NAVIGATION
KIND_FUNCTION = Kind.FUNCTION
KIND_OTHER = Kind.OTHER


def classify_key(key_code: int) -> Kind:
    """Classify an evdev key code into a stats-friendly category.

    Keypad digits are printable here; the listener rewrites them to
    navigation when NumLock is off (that state is per-device).
    """
    if is_backspace(key_code):
        return Kind.BACKSPACE
    if is_delete(key_code):
        return Kind.DELETE
    if is_enter(key_code):
        return Kind.ENTER
    if is_tab(key_code):
        return Kind.TAB
    if key_code == KEY_ESC:
        return Kind.ESCAPE
    if is_modifier(key_code):
        return Kind.MODIFIER
    if is_function(key_code):
        return Kind.FUNCTION
    if is_navigation(key_code):
        return Kind.NAVIGATION
    if key_code in KEY_CHARS:
        return Kind.PRINTABLE
    return Kind.OTHER


# ---------------------------------------------------------------------------
# US English + keypad character maps
# ---------------------------------------------------------------------------
_BASE: frozendict[int, str] = frozendict({
    KEY_1: "1",
    KEY_2: "2",
    KEY_3: "3",
    KEY_4: "4",
    KEY_5: "5",
    KEY_6: "6",
    KEY_7: "7",
    KEY_8: "8",
    KEY_9: "9",
    KEY_0: "0",
    KEY_MINUS: "-",
    KEY_EQUAL: "=",
    KEY_LEFTBRACE: "[",
    KEY_RIGHTBRACE: "]",
    KEY_SEMICOLON: ";",
    KEY_APOSTROPHE: "'",
    KEY_GRAVE: "`",
    KEY_BACKSLASH: "\\",
    KEY_COMMA: ",",
    KEY_DOT: ".",
    KEY_SLASH: "/",
    KEY_SPACE: " ",
    KEY_102ND: "\\",
})

_SHIFTED: frozendict[int, str] = frozendict({
    KEY_1: "!",
    KEY_2: "@",
    KEY_3: "#",
    KEY_4: "$",
    KEY_5: "%",
    KEY_6: "^",
    KEY_7: "&",
    KEY_8: "*",
    KEY_9: "(",
    KEY_0: ")",
    KEY_MINUS: "_",
    KEY_EQUAL: "+",
    KEY_LEFTBRACE: "{",
    KEY_RIGHTBRACE: "}",
    KEY_SEMICOLON: ":",
    KEY_APOSTROPHE: '"',
    KEY_GRAVE: "~",
    KEY_BACKSLASH: "|",
    KEY_COMMA: "<",
    KEY_DOT: ">",
    KEY_SLASH: "?",
    KEY_SPACE: " ",
    KEY_102ND: "|",
})

_LETTERS: frozendict[int, str] = frozendict({
    KEY_Q: "q",
    KEY_W: "w",
    KEY_E: "e",
    KEY_R: "r",
    KEY_T: "t",
    KEY_Y: "y",
    KEY_U: "u",
    KEY_I: "i",
    KEY_O: "o",
    KEY_P: "p",
    KEY_A: "a",
    KEY_S: "s",
    KEY_D: "d",
    KEY_F: "f",
    KEY_G: "g",
    KEY_H: "h",
    KEY_J: "j",
    KEY_K: "k",
    KEY_L: "l",
    KEY_Z: "z",
    KEY_X: "x",
    KEY_C: "c",
    KEY_V: "v",
    KEY_B: "b",
    KEY_N: "n",
    KEY_M: "m",
})

# Produced when NumLock is on. Operators are always produced.
_KP_NUM: frozendict[int, str] = frozendict({
    KEY_KP0: "0",
    KEY_KP1: "1",
    KEY_KP2: "2",
    KEY_KP3: "3",
    KEY_KP4: "4",
    KEY_KP5: "5",
    KEY_KP6: "6",
    KEY_KP7: "7",
    KEY_KP8: "8",
    KEY_KP9: "9",
    KEY_KPDOT: ".",
    KEY_KPPLUS: "+",
    KEY_KPMINUS: "-",
    KEY_KPASTERISK: "*",
    KEY_KPSLASH: "/",
    KEY_KPEQUAL: "=",
    KEY_KPCOMMA: ",",
    KEY_KPLEFTPAREN: "(",
    KEY_KPRIGHTPAREN: ")",
})

_KP_ALWAYS: frozenset[int] = frozenset(
    {
        KEY_KPPLUS,
        KEY_KPMINUS,
        KEY_KPASTERISK,
        KEY_KPSLASH,
        KEY_KPEQUAL,
        KEY_KPCOMMA,
        KEY_KPLEFTPAREN,
        KEY_KPRIGHTPAREN,
    }
)

KEY_CHARS: frozendict[int, str] = frozendict({**_BASE, **_LETTERS, **_KP_NUM})


def base_char(key_code: int) -> str | None:
    return KEY_CHARS.get(key_code)


def shifted_char(key_code: int) -> str | None:
    if key_code in _SHIFTED:
        return _SHIFTED[key_code]
    letter = _LETTERS.get(key_code)
    return letter.upper() if letter else None


def char_for(
    key_code: int,
    shift: bool,
    caps: bool,
    numlock: bool = True,
) -> str | None:
    """Return the character a physical key produces, or None.

    Letters honour Shift XOR Caps Lock. Digits/punctuation honour Shift
    only. Keypad digits honour NumLock; keypad operators always emit.
    """
    if key_code in _KP_NUM:
        if key_code in _KP_ALWAYS:
            return _KP_NUM[key_code]
        return _KP_NUM[key_code] if numlock else None
    if key_code not in KEY_CHARS:
        return None
    if key_code in _LETTERS:
        return _LETTERS[key_code].upper() if (shift != caps) else _LETTERS[key_code]
    return _SHIFTED[key_code] if shift else _BASE[key_code]


def _build_names() -> dict[int, str]:
    names: dict[int, str] = {}
    for name, value in globals().items():
        if name.startswith("KEY_") and isinstance(value, int):
            names.setdefault(value, name)
    for code, name in _EXTRA_KEY_NAMES.items():
        names.setdefault(code, name)
    return names


KEY_NAMES: frozendict[int, str] = frozendict(_build_names())


def key_name(keycode: int) -> str:
    """Return the canonical evdev name (KEY_A) or KEY_<code>."""
    return KEY_NAMES.get(keycode, f"KEY_{keycode}")
