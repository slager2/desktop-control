"""Which character keys a keyboard layout keeps where a US keyboard has them (pure, COSMIC only).

uinput, dotool and ydotool send key POSITIONS, counted on a US layout. On AZERTY the position of "a" is "q",
so ctrl+a would arrive as ctrl+q. The table comes from the symbols of xkeyboard-config 2.x: for a layout, the
characters whose US position gives something else. A layout that is not here is refused for characters."""
from __future__ import annotations

import re

_DIGITS = "0123456789"
_ALL = "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"
_EURO = "\"#$&'()*+-/:;<=>?@[\\]^_`{|}~"  # Nordic, Iberian, Italian...: letters, digits and , . stay
_MOVED = {
    "us us(euro) us(altgr-intl) us(mac) us(symbolic) au nz za cm cn id kr kr(kr104) ph pl pl(legacy) ro ke tw bw md"
    " ca(eng) in(eng) nl(us) de(us) fr(us) it(us) se(us) ee(us) hr(us) lt(us)": "",
    "us(intl) us(alt-intl) lv lv(apostrophe) lv(tilde)": "\"'^`~",
    "gb ie": "\"#@\\`|~",
    "gh ng": "$",
    "es es(deadtilde) es(winkeys) es(cat) it it(winkeys) pt nl is latam latam(deadtilde) dk dk(winkeys) no no(winkeys)"
    " se fi fi(winkeys) fi(classic) ee fo de(qwerty)": _EURO,
    "de de(deadacute) de(deadgraveacute) de(deadtilde) de(e1) de(e2) de(T3) de(mac) at at(mac) ba hr me si"
    " rs(latin) al ro(winkeys) pl(qwertz)": _EURO + "yz",
    "ch ch(fr) ch(legacy) ch(de_mac) ch(fr_mac)": _EURO + "!yz",
    "hu hu(standard)": _EURO + "!0yz",
    "hu(qwerty)": _EURO + "!0",
    "cz cz(winkeys) cz(bksl) sk sk(bksl)": _EURO + "!%yz" + _DIGITS,
    "cz(qwerty) cz(qwerty_bksl) cz(winkeys-qwerty) sk(qwerty) sk(qwerty_bksl)": _EURO + "!%" + _DIGITS,
    "fr fr(oss) fr(latin9) fr(oss_latin9) fr(azerty) fr(mac) fr(afnor) be be(oss) be(oss_latin9) be(iso-alternate)"
    " be(wang)": _ALL + _DIGITS + "amqwz",
    "ca ca(fr-legacy) ca(multix)": "\"#'/<>?@[\\]^`{|}~",
    "br br(thinkpad)": "\"'/:;?[\\]^`{|}~",
    "jp jp(OADG109A)": "\"&'()*+:=@[\\]^_`{|}~",
    "tr tr(intl)": _ALL + "i",
    "lt vn": _ALL + _DIGITS,
}
MOVED = {name: frozenset(chars) for names, chars in _MOVED.items() for name in names.split()}
# Letters of another script. Toolkits look a shortcut up in the first Latin layout of the list then.
NON_LATIN = frozenset("af am ara bd bg bt by eg et ge gr il in iq ir kg kh kz la lk ma mk mm mn mv my np pk rs ru sy"
                      " th tj ua uz".split())
_LATIN_VARIANT = re.compile(r"latin|eng|iipa|ku|us|crh|cv_latin|ruchey_en|mess|si2")


def layouts(config: str) -> list[str]:
    """xkb_config of cosmic-comp (RON) -> ["us", "de(nodeadkeys)"]; ["us"] when it names none."""
    def field(name: str) -> list[str]:
        m = re.search(r'\b' + name + r'\s*:\s*"([^"]*)"', config)
        return [part.strip() for part in m.group(1).split(",")] if m else []
    names, variants = field("layout"), field("variant")
    out = []
    for i, name in enumerate(names):
        variant = variants[i] if i < len(variants) else ""
        if name:
            out.append(f"{name}({variant})" if variant else name)
    return out or ["us"]


def _moved(layout: str, char: str) -> bool | None:
    """Is char not where the US layout has it? None: a layout without Latin letters."""
    base, _, variant = layout.rstrip(")").partition("(")
    if variant == "nodeadkeys":
        layout = base
    if layout in MOVED:
        return char in MOVED[layout]
    if base in NON_LATIN and not _LATIN_VARIANT.match(variant):
        return None
    return True


def layout_moving(names: list[str], char: str) -> str:
    """The layout that makes the US position of char unsafe, "" when it is safe. Which layout is active is
    not known, so every Latin one must have char in place, and there must be one."""
    char, found = char.lower(), False
    for name in names:
        moved = _moved(name, char)
        if moved:
            return name
        found = found or moved is False
    return "" if found else names[0]
