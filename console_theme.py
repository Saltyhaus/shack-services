"""
Console theme (graphite) for Shack Services -- the same look as OffGrid Comms
and HBlinkX: a graphite case, dark-glass screens with glowing readouts,
hardware buttons with a light along the top when they're on, and quiet until
something's wrong. Colours and sizes follow OffGrid's THEME.md.

Readouts, tags, captions and hardware buttons use Share Tech Mono (SIL OFL,
assets/fonts); ensure_font() puts it in ~/.local/share/fonts the first time.
"""

import shutil
import subprocess
from pathlib import Path

FONT_FILE = Path(__file__).resolve().parent / "assets" / "fonts" / "ShareTechMono-Regular.ttf"
USER_FONTS = Path.home() / ".local" / "share" / "fonts"

# OffGrid's tokens
BG, PANEL, VIEW, BORDER = "#0C0D0F", "#16181B", "#101215", "#26292E"
FG, MUTED, GRAY = "#E4E6EA", "#8E949C", "#5C6168"
GREEN, GREEN_BG, WARM, RED, TEAL = "#33D17A", "#1F5136", "#F5B942", "#FF4D4D", "#4FD8F0"
READOUT, SCREEN_FG, INFO, INFO_HI, GHOST = "#C8F6FF", "#E8F4F8", "#6F8D99", "#8FE6F5", "#1E2A31"
MONO = '"Share Tech Mono", monospace'

# what the rest of the app calls its colours
COLORS = ("dim", "green", "red", "amber", "teal")


def ensure_font():
    """Install Share Tech Mono for this user if fontconfig doesn't have it.
    Quiet: a missing font only means a plainer monospace."""
    try:
        r = subprocess.run(["fc-list", "Share Tech Mono"], capture_output=True, text=True, timeout=5)
        if r.stdout.strip() or not FONT_FILE.exists():
            return
        USER_FONTS.mkdir(parents=True, exist_ok=True)
        shutil.copy2(FONT_FILE, USER_FONTS / FONT_FILE.name)
        subprocess.run(["fc-cache", "-f", str(USER_FONTS)], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


CSS = f"""
@define-color accent_color {GREEN};
@define-color accent_bg_color {GREEN_BG};
@define-color accent_fg_color #ffffff;
@define-color window_bg_color {BG};
@define-color window_fg_color {FG};
@define-color view_bg_color {VIEW};
@define-color view_fg_color {FG};
@define-color headerbar_bg_color {VIEW};
@define-color headerbar_fg_color {FG};
@define-color headerbar_border_color {BORDER};
@define-color card_bg_color {PANEL};
@define-color card_fg_color {FG};
@define-color popover_bg_color {PANEL};
@define-color dialog_bg_color {PANEL};
@define-color destructive_bg_color #B3262B;
@define-color error_color {RED};
@define-color warning_color {WARM};
@define-color success_color {GREEN};

headerbar {{ border-bottom: 1px solid {BORDER}; box-shadow: none; }}

.ssm-title {{ color: {MUTED}; font-family: {MONO}; letter-spacing: 3px; font-size: 0.95em; }}
.mono {{ font-family: {MONO}; }}
.dim {{ color: {MUTED}; }}
.c-dim   {{ color: {GRAY}; }}
.c-green {{ color: #7CE8AC; }}
.c-red   {{ color: #FF8A8E; }}
.c-amber {{ color: #F5C76A; }}
.c-teal  {{ color: {INFO_HI}; }}

/* small caps section titles and teal captions */
.section {{ font-size: 0.8em; letter-spacing: 2px; color: {MUTED}; font-weight: 600; }}
.cap {{ font-family: {MONO}; font-size: 0.8em; letter-spacing: 3px; color: {TEAL}; }}

/* lamps (the old .light dots), glowing when lit */
.light {{ min-width: 9px; min-height: 9px; border-radius: 99px; background: {GRAY}; }}
.light.green {{ background: {GREEN}; box-shadow: 0 0 6px {GREEN}; }}
.light.red   {{ background: {RED};   box-shadow: 0 0 6px {RED}; }}
.light.amber {{ background: {WARM};  box-shadow: 0 0 6px {WARM}; }}
.light.teal  {{ background: {TEAL};  box-shadow: 0 0 6px {TEAL}; }}

/* bezel + screen */
.rig-bezel {{ background-image: linear-gradient(#1E2125, #16181B); border: 1px solid #2E3238;
              border-radius: 14px; padding: 9px; box-shadow: inset 0 1px rgba(255,255,255,0.05), 0 6px 20px rgba(0,0,0,0.4); }}
.rig-screen {{ background-image: radial-gradient(ellipse at 30% 0%, #0B1116 0%, #05070A 60%);
               border: 1px solid #1B2630; border-radius: 9px; padding: 12px 16px;
               box-shadow: inset 0 0 30px rgba(0,0,0,0.8); font-family: {MONO}; color: {SCREEN_FG}; }}
.readout {{ font-family: {MONO}; color: {READOUT};
            text-shadow: 0 0 10px rgba(79,216,240,0.55), 0 0 24px rgba(79,216,240,0.2); }}
.readout.big {{ font-size: 2.5em; text-shadow: 0 0 14px rgba(79,216,240,0.6), 0 0 34px rgba(79,216,240,0.25); }}
.readout.off {{ color: {GHOST}; text-shadow: none; }}
.cinfo {{ font-family: {MONO}; color: {INFO}; letter-spacing: 1px; font-size: 0.9em; }}
.cinfo.hi {{ color: {INFO_HI}; }}
.cinfo.warn {{ color: #F5C76A; }}
.cinfo.bad {{ color: #FF8A8E; }}

/* tags on a screen */
.ctag {{ font-family: {MONO}; letter-spacing: 1px; padding: 2px 8px; border-radius: 5px;
         border: 1px solid #26343D; color: {SCREEN_FG}; background: rgba(255,255,255,0.02); }}
.ctag.ghost {{ color: {GHOST}; border-color: #121A20; background: transparent; }}
.ctag.lit-amber {{ border-color: #6B5320; color: #F5C76A; }}
.ctag.lit-cyan {{ border-color: #2B8FA3; color: {INFO_HI}; background: #08202A; }}
.ctag.lit-green {{ border-color: #2E7D52; color: #7CE8AC; }}
.ctag.lit-red {{ border-color: #7A2A2E; color: #FF8A8E; }}
.ctag.rx {{ background: #12301F; border-color: {GREEN}; color: #9EF0C2; box-shadow: 0 0 10px rgba(51,209,122,0.35); }}
.ctag.tx {{ background: {RED}; border-color: #FF8A8E; color: #fff; box-shadow: 0 0 14px rgba(255,77,77,0.6); }}

/* segment meter */
.mseg {{ min-height: 12px; min-width: 6px; border-radius: 1px; background: #0D2A33; }}
.mseg.on {{ background: #2FC4E0; box-shadow: 0 0 6px rgba(47,196,224,0.6); }}
.mseg.over {{ background: #3A1214; }}
.mseg.over.on {{ background: {RED}; box-shadow: 0 0 6px rgba(255,77,77,0.6); }}
.them .mseg.on {{ background: {GREEN}; box-shadow: 0 0 6px rgba(51,209,122,0.6); }}
.meter-label {{ font-family: {MONO}; color: {INFO}; font-size: 0.8em; letter-spacing: 2px; min-width: 34px; }}

/* hardware buttons */
button.hw {{ font-family: {MONO}; letter-spacing: 2px; padding: 7px 12px; border-radius: 7px;
             background-color: transparent; background-image: linear-gradient(#2D3137, #24272C);
             border: 1px solid #363A41; color: #D7DBE0; box-shadow: inset 0 1px rgba(255,255,255,0.06); }}
button.hw:hover {{ background-image: linear-gradient(#33373D, #2A2D33); }}
button.hw:active {{ background-image: linear-gradient(#202328, #25282D); box-shadow: inset 0 2px 4px rgba(0,0,0,0.5); }}
button.hw:disabled {{ color: {GRAY}; background-image: linear-gradient(#202328, #1C1F23); }}
button.hw.current {{ background-image: linear-gradient(#26332B, #1F2923); color: #fff; border-color: #3F5A48;
                     box-shadow: inset 0 3px 0 -1px {GREEN}, 0 0 8px rgba(51,209,122,0.15); }}
button.hw.current:disabled {{ color: #9EF0C2; }}
button.hw.keyed {{ color: #fff; border-color: #FF8A8E;
                   box-shadow: inset 0 3px 0 -1px {RED}, 0 0 10px rgba(255,77,77,0.35); }}
button.hw.small {{ padding: 3px 8px; letter-spacing: 1px; font-size: 0.85em; }}
.hwswitch > button.hw {{ border-radius: 0; }}
.hwswitch > button.hw:not(:first-child) {{ border-left-width: 0; }}
.hwswitch > button.hw:first-child {{ border-radius: 7px 0 0 7px; }}
.hwswitch > button.hw:last-child {{ border-radius: 0 7px 7px 0; }}

/* the LCD in the header bar */
.lcd {{ background-image: linear-gradient(#0B1116, #05070A); border: 1px solid #1B2630; border-radius: 8px;
        padding: 2px 6px 2px 10px; box-shadow: inset 0 0 14px rgba(0,0,0,0.8); font-family: {MONO}; }}
.lcd .lsep {{ min-width: 1px; min-height: 16px; background: {GHOST}; }}
.lcd .clock {{ color: {READOUT}; letter-spacing: 1px; text-shadow: 0 0 8px rgba(79,216,240,0.45); }}
.lcd .state {{ letter-spacing: 1px; }}
.lcd .state.green {{ color: #7CE8AC; text-shadow: 0 0 8px rgba(51,209,122,0.5); }}
.lcd .state.amber {{ color: #F5C76A; text-shadow: 0 0 8px rgba(245,185,66,0.5); }}
.lcd .state.red {{ color: #FF8A8E; text-shadow: 0 0 8px rgba(255,77,77,0.6); }}
.lcd .state.dim {{ color: {INFO}; }}
.lcd .lamp {{ border: 1px solid #26343D; padding: 0 7px; color: #2C4048; letter-spacing: 2px; font-weight: bold; }}
.lcd .lamp.rx {{ border-color: #2E7D52; color: #7CE8AC; text-shadow: 0 0 8px rgba(51,209,122,0.6); }}
.lcd .lamp.tx {{ background: #FF5A5F; border-color: #FF8A8E; color: #fff; box-shadow: 0 0 12px rgba(255,90,95,0.6); }}

/* cards and the service list */
.radio-card {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: 12px; padding: 12px 14px; }}
list.boxed-list {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: 12px; box-shadow: none; }}
list.boxed-list > row {{ border-color: {BORDER}; }}
row.svc .title {{ font-family: {MONO}; letter-spacing: 1px; }}
row.svc .subtitle {{ font-family: {MONO}; color: {INFO}; font-size: 0.85em; }}
row.svc.error .subtitle {{ color: #FF8A8E; }}
row.svc.error {{ background: rgba(255,77,77,0.06); }}
.owner {{ font-family: {MONO}; letter-spacing: 1px; }}
.mem-ch {{ font-family: {MONO}; }}
textview.log {{ font-family: monospace; font-size: 0.9em; }}
textview.log text {{ background: #05070A; color: {SCREEN_FG}; }}
"""
