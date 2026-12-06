"""Pure-stdlib OOXML (.pptx/.ppsx/.potx) slide parser for SessionBoard preview.

Extracts slide dimensions, backgrounds, shapes, rich text runs (including
highlights, colors, alignment, spacing, bullets), tables, embedded images,
and speaker notes into a compact JSON-serializable structure rendered by
the web preview modal (compatible with both local mode and strict-CSP relay).
"""
import base64
import colorsys
import posixpath
import re
import zipfile
import xml.etree.ElementTree as ET

EMU_PER_PX = 9525.0  # 914400 EMU/inch / 96 px/inch
PT_TO_PX = 96.0 / 72.0

MAX_PPTX_SLIDES = 200
MAX_XML_ENTRY_BYTES = 16 * 1024 * 1024
MAX_MEDIA_ITEM_BYTES = 4 * 1024 * 1024
MAX_MEDIA_TOTAL_BYTES = 12 * 1024 * 1024

NS_P = 'http://schemas.openxmlformats.org/presentationml/2006/main'
NS_A = 'http://schemas.openxmlformats.org/drawingml/2006/main'
NS_R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
NS_REL = 'http://schemas.openxmlformats.org/package/2006/relationships'

_SLIDE_NUM_RE = re.compile(r'slide(\d+)\.xml$', re.IGNORECASE)

_MEDIA_MIME = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.gif': 'image/gif',
    '.webp': 'image/webp',
    '.bmp': 'image/bmp',
    '.svg': 'image/svg+xml',
}

_PRESET_COLORS = {
    'black': '000000',
    'white': 'FFFFFF',
    'red': 'FF0000',
    'green': '008000',
    'blue': '0000FF',
    'yellow': 'FFFF00',
    'cyan': '00FFFF',
    'magenta': 'FF00FF',
    'gray': '808080',
    'grey': '808080',
    'dkgray': 'A9A9A9',
    'ltgray': 'D3D3D3',
    'orange': 'FFA500',
    'purple': '800080',
    'navy': '000080',
    'teal': '008080',
    'maroon': '800000',
    'olive': '808000',
    'silver': 'C0C0C0',
    'gold': 'FFD700',
}

_DEFAULT_THEME_COLORS = {
    'dk1': '000000',
    'lt1': 'FFFFFF',
    'dk2': '1F2937',
    'lt2': 'F3F4F6',
    'accent1': '2563EB',
    'accent2': 'EA580C',
    'accent3': '64748B',
    'accent4': 'D97706',
    'accent5': '0891B2',
    'accent6': '16A34A',
    'hlink': '2563EB',
    'folHlink': '7C3AED',
}

_DEFAULT_CLR_MAP = {
    'bg1': 'lt1',
    'tx1': 'dk1',
    'bg2': 'lt2',
    'tx2': 'dk2',
    'accent1': 'accent1',
    'accent2': 'accent2',
    'accent3': 'accent3',
    'accent4': 'accent4',
    'accent5': 'accent5',
    'accent6': 'accent6',
    'hlink': 'hlink',
    'folHlink': 'folHlink',
}


def _tag(ns, local):
    return f'{{{ns}}}{local}'


def _local(tag):
    return tag.rsplit('}', 1)[-1] if '}' in tag else tag


def _round(val, digits=2):
    return round(val, digits)


def _emu_px(val, default=0.0):
    if val is None:
        return default
    try:
        return float(val) / EMU_PER_PX
    except (TypeError, ValueError):
        return default


def _int_attr(el, name, default=None):
    if el is None:
        return default
    raw = el.attrib.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _read_xml(zf, entry_name):
    try:
        info = zf.getinfo(entry_name)
    except KeyError:
        return None
    if info.file_size > MAX_XML_ENTRY_BYTES:
        return None
    try:
        data = zf.read(info)
        return ET.fromstring(data)
    except (KeyError, OSError, zipfile.BadZipFile, ET.ParseError):
        return None


def _resolve_rel_target(base_part, target):
    if not target:
        return None
    if target.startswith('/'):
        return posixpath.normpath(target.lstrip('/'))
    base_dir = posixpath.dirname(base_part)
    joined = posixpath.normpath(posixpath.join(base_dir, target))
    if joined.startswith('../') or joined == '..':
        return None
    return joined


def _read_rels(zf, part_path):
    """Return `{rId: (type_suffix, resolved_target_path)}` for `part_path`."""
    part_dir = posixpath.dirname(part_path)
    part_name = posixpath.basename(part_path)
    rels_path = posixpath.join(part_dir, '_rels', f'{part_name}.rels') if part_dir else f'_rels/{part_name}.rels'
    root = _read_xml(zf, rels_path)
    if root is None:
        return {}
    out = {}
    for rel in root.findall(_tag(NS_REL, 'Relationship')):
        rid = rel.attrib.get('Id')
        target = rel.attrib.get('Target')
        rtype = rel.attrib.get('Type', '')
        mode = rel.attrib.get('TargetMode', '')
        if not rid or not target or mode.lower() == 'external':
            continue
        resolved = _resolve_rel_target(part_path, target)
        if resolved:
            out[rid] = (rtype.rsplit('/', 1)[-1], resolved)
    return out


def _hex_to_rgb(hex_str):
    clean = (hex_str or '').strip().lstrip('#')
    if len(clean) != 6:
        return None
    try:
        return int(clean[0:2], 16), int(clean[2:4], 16), int(clean[4:6], 16)
    except ValueError:
        return None


def _apply_color_transforms(rgb, clr_el):
    r, g, b = rgb
    alpha = 1.0
    for child in clr_el:
        name = _local(child.tag)
        val = _int_attr(child, 'val')
        if val is None:
            continue
        frac = val / 100000.0
        if name == 'alpha':
            alpha = max(0.0, min(1.0, frac))
        elif name == 'tint':
            r = round(r * frac + 255.0 * (1.0 - frac))
            g = round(g * frac + 255.0 * (1.0 - frac))
            b = round(b * frac + 255.0 * (1.0 - frac))
        elif name == 'shade':
            r = round(r * frac)
            g = round(g * frac)
            b = round(b * frac)
        elif name == 'lumMod':
            h, l, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
            l = max(0.0, min(1.0, l * frac))
            nr, ng, nb = colorsys.hls_to_rgb(h, l, s)
            r, g, b = round(nr * 255.0), round(ng * 255.0), round(nb * 255.0)
        elif name == 'lumOff':
            h, l, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
            l = max(0.0, min(1.0, l + frac))
            nr, ng, nb = colorsys.hls_to_rgb(h, l, s)
            r, g, b = round(nr * 255.0), round(ng * 255.0), round(nb * 255.0)
    r = max(0, min(255, int(r)))
    g = max(0, min(255, int(g)))
    b = max(0, min(255, int(b)))
    if alpha < 0.999:
        return f'rgba({r},{g},{b},{alpha:.3f})'
    return f'#{r:02X}{g:02X}{b:02X}'


def _parse_color(parent_el, theme):
    if parent_el is None:
        return None
    for child in parent_el:
        name = _local(child.tag)
        hex_val = None
        if name == 'srgbClr':
            hex_val = child.attrib.get('val')
        elif name == 'schemeClr':
            key = child.attrib.get('val', '')
            mapped = theme['clr_map'].get(key, key)
            hex_val = theme['colors'].get(mapped) or theme['colors'].get(key)
        elif name == 'sysClr':
            hex_val = child.attrib.get('lastClr') or child.attrib.get('val')
        elif name == 'prstClr':
            hex_val = _PRESET_COLORS.get(child.attrib.get('val', '').lower())
        else:
            continue
        rgb = _hex_to_rgb(hex_val)
        if rgb is not None:
            return _apply_color_transforms(rgb, child)
    return None


def _load_theme(zf):
    colors = dict(_DEFAULT_THEME_COLORS)
    clr_map = dict(_DEFAULT_CLR_MAP)
    fonts = {'major': '', 'minor': ''}

    # Find theme XML
    theme_root = _read_xml(zf, 'ppt/theme/theme1.xml')
    if theme_root is None:
        for name in zf.namelist():
            if name.startswith('ppt/theme/') and name.endswith('.xml'):
                theme_root = _read_xml(zf, name)
                if theme_root is not None:
                    break

    if theme_root is not None:
        clr_scheme = theme_root.find(f'.//{_tag(NS_A, "clrScheme")}')
        if clr_scheme is not None:
            for item in clr_scheme:
                key = _local(item.tag)
                srgb = item.find(_tag(NS_A, 'srgbClr'))
                sys_clr = item.find(_tag(NS_A, 'sysClr'))
                if srgb is not None and srgb.attrib.get('val'):
                    colors[key] = srgb.attrib['val']
                elif sys_clr is not None and sys_clr.attrib.get('lastClr'):
                    colors[key] = sys_clr.attrib['lastClr']
        font_scheme = theme_root.find(f'.//{_tag(NS_A, "fontScheme")}')
        if font_scheme is not None:
            for kind, tag_name in (('major', 'majorFont'), ('minor', 'minorFont')):
                fnode = font_scheme.find(_tag(NS_A, tag_name))
                if fnode is not None:
                    latin = fnode.find(_tag(NS_A, 'latin'))
                    if latin is not None and latin.attrib.get('typeface'):
                        fonts[kind] = latin.attrib['typeface']

    # Read slideMaster clrMap if available
    master_root = _read_xml(zf, 'ppt/slideMasters/slideMaster1.xml')
    if master_root is not None:
        cm = master_root.find(_tag(NS_P, 'clrMap'))
        if cm is not None:
            for k, v in cm.attrib.items():
                clr_map[k] = v

    return {'colors': colors, 'clr_map': clr_map, 'fonts': fonts}


def _parse_fill(container_el, theme, rels=None, media_store=None):
    """Parse `solidFill`, `gradFill`, `blipFill`, or `noFill` inside `container_el`."""
    if container_el is None:
        return None
    if container_el.find(_tag(NS_A, 'noFill')) is not None:
        return {'type': 'none'}
    solid = container_el.find(_tag(NS_A, 'solidFill'))
    if solid is not None:
        color = _parse_color(solid, theme)
        if color:
            return {'type': 'solid', 'color': color}
    grad = container_el.find(_tag(NS_A, 'gradFill'))
    if grad is not None:
        gs_lst = grad.find(_tag(NS_A, 'gsLst'))
        stops = []
        if gs_lst is not None:
            for gs in gs_lst.findall(_tag(NS_A, 'gs')):
                pos = (_int_attr(gs, 'pos', 0) or 0) / 1000.0
                c = _parse_color(gs, theme)
                if c:
                    stops.append((pos, c))
        if stops:
            stops.sort(key=lambda item: item[0])
            lin = grad.find(_tag(NS_A, 'lin'))
            ang_raw = _int_attr(lin, 'ang', 5400000) if lin is not None else 5400000
            css_deg = round(((ang_raw / 60000.0) + 90.0) % 360.0, 1)
            stop_str = ', '.join(f'{c} {pos:.1f}%' for pos, c in stops)
            return {'type': 'gradient', 'css': f'linear-gradient({css_deg}deg, {stop_str})'}
    if rels is not None and media_store is not None:
        blip_fill = container_el.find(_tag(NS_A, 'blipFill'))
        if blip_fill is None:
            blip_fill = container_el.find(_tag(NS_P, 'blipFill'))
        if blip_fill is not None:
            blip = blip_fill.find(_tag(NS_A, 'blip'))
            if blip is not None:
                rid = blip.attrib.get(_tag(NS_R, 'embed'))
                if rid and rid in rels:
                    _, target = rels[rid]
                    media_key = media_store.load(target)
                    if media_key:
                        return {'type': 'image', 'media': media_key}
    return None


def _parse_line(ln_el, theme):
    if ln_el is None:
        return None
    if ln_el.find(_tag(NS_A, 'noFill')) is not None:
        return None
    color = None
    solid = ln_el.find(_tag(NS_A, 'solidFill'))
    if solid is not None:
        color = _parse_color(solid, theme)
    if not color:
        return None
    w_emu = _int_attr(ln_el, 'w', 12700)
    width_px = max(0.75, _emu_px(w_emu, 1.0))
    dash_el = ln_el.find(_tag(NS_A, 'prstDash'))
    dash_val = (dash_el.attrib.get('val', 'solid') if dash_el is not None else 'solid').lower()
    if 'dot' in dash_val and 'dash' not in dash_val:
        style = 'dotted'
    elif dash_val != 'solid':
        style = 'dashed'
    else:
        style = 'solid'
    return {'w': _round(width_px, 2), 'c': color, 's': style}


class _MediaStore:
    def __init__(self, zf):
        self._zf = zf
        self.items = {}
        self._bytes = 0

    def load(self, entry_name):
        if entry_name in self.items:
            return entry_name
        ext = posixpath.splitext(entry_name)[1].lower()
        mime = _MEDIA_MIME.get(ext)
        if not mime:
            return None
        try:
            info = self._zf.getinfo(entry_name)
        except KeyError:
            return None
        if info.file_size <= 0 or info.file_size > MAX_MEDIA_ITEM_BYTES:
            return None
        if self._bytes + info.file_size > MAX_MEDIA_TOTAL_BYTES:
            return None
        try:
            raw = self._zf.read(info)
        except (OSError, zipfile.BadZipFile):
            return None
        if len(raw) > MAX_MEDIA_ITEM_BYTES or self._bytes + len(raw) > MAX_MEDIA_TOTAL_BYTES:
            return None
        self._bytes += len(raw)
        b64 = base64.b64encode(raw).decode('ascii')
        self.items[entry_name] = f'data:{mime};base64,{b64}'
        return entry_name


def _parse_xfrm(xfrm_el):
    if xfrm_el is None:
        return None
    off = xfrm_el.find(_tag(NS_A, 'off'))
    ext = xfrm_el.find(_tag(NS_A, 'ext'))
    if off is None or ext is None:
        return None
    x = _emu_px(_int_attr(off, 'x', 0))
    y = _emu_px(_int_attr(off, 'y', 0))
    w = _emu_px(_int_attr(ext, 'cx', 0))
    h = _emu_px(_int_attr(ext, 'cy', 0))
    rot = _int_attr(xfrm_el, 'rot', 0) or 0
    flip_h = xfrm_el.attrib.get('flipH') in {'1', 'true'}
    flip_v = xfrm_el.attrib.get('flipV') in {'1', 'true'}
    return {
        'x': x,
        'y': y,
        'w': w,
        'h': h,
        'rot': round(rot / 60000.0, 2) if rot else 0,
        'flipH': flip_h,
        'flipV': flip_v,
    }


def _resolve_font_family(rpr_el, theme):
    if rpr_el is None:
        return ''
    for tag_name in ('ea', 'latin'):
        fnode = rpr_el.find(_tag(NS_A, tag_name))
        if fnode is not None:
            tf = (fnode.attrib.get('typeface') or '').strip()
            if tf == '+mj-lt' or tf == '+mj-ea':
                tf = theme['fonts'].get('major', '')
            elif tf == '+mn-lt' or tf == '+mn-ea':
                tf = theme['fonts'].get('minor', '')
            if tf and not tf.startswith('+'):
                return tf
    return ''


def _parse_text_body(tx_body, theme, *, default_color=None, default_size_pt=14.0, slide_num=None):
    if tx_body is None:
        return None
    body_pr = tx_body.find(_tag(NS_A, 'bodyPr'))
    anchor = 't'
    l_ins = _emu_px(91440)
    r_ins = _emu_px(91440)
    t_ins = _emu_px(45720)
    b_ins = _emu_px(45720)
    wrap = True
    font_scale = 1.0
    if body_pr is not None:
        anchor = body_pr.attrib.get('anchor', 't')
        if 'lIns' in body_pr.attrib:
            l_ins = _emu_px(_int_attr(body_pr, 'lIns', 91440))
        if 'rIns' in body_pr.attrib:
            r_ins = _emu_px(_int_attr(body_pr, 'rIns', 91440))
        if 'tIns' in body_pr.attrib:
            t_ins = _emu_px(_int_attr(body_pr, 'tIns', 45720))
        if 'bIns' in body_pr.attrib:
            b_ins = _emu_px(_int_attr(body_pr, 'bIns', 45720))
        if body_pr.attrib.get('wrap') == 'none':
            wrap = False
        norm_af = body_pr.find(_tag(NS_A, 'normAutofit'))
        if norm_af is not None:
            fs = _int_attr(norm_af, 'fontScale')
            if fs and fs > 0:
                font_scale = max(0.4, min(1.0, fs / 100000.0))

    # Extract level default run props from lstStyle if present
    lvl_defaults = {}
    lst_style = tx_body.find(_tag(NS_A, 'lstStyle'))
    if lst_style is not None:
        for lvl in range(1, 10):
            lp = lst_style.find(_tag(NS_A, f'lvl{lvl}pPr'))
            if lp is not None:
                def_rpr = lp.find(_tag(NS_A, 'defRPr'))
                if def_rpr is not None:
                    lvl_defaults[lvl - 1] = def_rpr

    paragraphs = []
    auto_num_counter = 0
    for p_el in tx_body.findall(_tag(NS_A, 'p')):
        p_pr = p_el.find(_tag(NS_A, 'pPr'))
        lvl = _int_attr(p_pr, 'lvl', 0) or 0
        algn = p_pr.attrib.get('algn', 'l') if p_pr is not None else 'l'
        mar_l = _emu_px(_int_attr(p_pr, 'marL', 0)) if p_pr is not None else 0.0
        indent = _emu_px(_int_attr(p_pr, 'indent', 0)) if p_pr is not None else 0.0

        line_height = None
        spc_bef = 0.0
        spc_aft = 0.0
        bullet = ''
        p_def_rpr = None

        if p_pr is not None:
            p_def_rpr = p_pr.find(_tag(NS_A, 'defRPr'))
            ln_spc = p_pr.find(_tag(NS_A, 'lnSpc'))
            if ln_spc is not None:
                spc_pct = ln_spc.find(_tag(NS_A, 'spcPct'))
                spc_pts = ln_spc.find(_tag(NS_A, 'spcPts'))
                if spc_pct is not None:
                    val = _int_attr(spc_pct, 'val')
                    if val and val > 0:
                        line_height = round(val / 100000.0, 2)
                elif spc_pts is not None:
                    val = _int_attr(spc_pts, 'val')
                    if val and val > 0:
                        line_height = f'{round(val / 100.0 * PT_TO_PX, 1)}px'
            sb = p_pr.find(_tag(NS_A, 'spcBef'))
            if sb is not None:
                sp = sb.find(_tag(NS_A, 'spcPts'))
                if sp is not None:
                    val = _int_attr(sp, 'val', 0) or 0
                    spc_bef = round(val / 100.0 * PT_TO_PX, 1)
            sa = p_pr.find(_tag(NS_A, 'spcAft'))
            if sa is not None:
                sp = sa.find(_tag(NS_A, 'spcPts'))
                if sp is not None:
                    val = _int_attr(sp, 'val', 0) or 0
                    spc_aft = round(val / 100.0 * PT_TO_PX, 1)

            if p_pr.find(_tag(NS_A, 'buNone')) is None:
                bu_char = p_pr.find(_tag(NS_A, 'buChar'))
                bu_auto = p_pr.find(_tag(NS_A, 'buAutoNum'))
                if bu_char is not None:
                    bullet = bu_char.attrib.get('char', '•')
                elif bu_auto is not None:
                    auto_num_counter += 1
                    bullet = f'{auto_num_counter}.'

        fallback_rpr = p_def_rpr if p_def_rpr is not None else lvl_defaults.get(lvl)

        runs = []
        for child in p_el:
            cname = _local(child.tag)
            if cname == 'br':
                runs.append({'br': True})
                continue
            if cname not in {'r', 'fld'}:
                continue
            t_el = child.find(_tag(NS_A, 't'))
            text = t_el.text if (t_el is not None and t_el.text is not None) else ''
            if cname == 'fld' and child.attrib.get('type') == 'slidenum' and slide_num is not None:
                text = str(slide_num)
            if not text:
                continue
            rpr = child.find(_tag(NS_A, 'rPr'))
            sz_raw = _int_attr(rpr, 'sz')
            if sz_raw is None and fallback_rpr is not None:
                sz_raw = _int_attr(fallback_rpr, 'sz')
            size_pt = (sz_raw / 100.0) if sz_raw else default_size_pt
            size_px = round(size_pt * PT_TO_PX * font_scale, 2)

            bold = (rpr.attrib.get('b') in {'1', 'true'}) if (rpr is not None and 'b' in rpr.attrib) else (
                fallback_rpr is not None and fallback_rpr.attrib.get('b') in {'1', 'true'}
            )
            italic = (rpr.attrib.get('i') in {'1', 'true'}) if (rpr is not None and 'i' in rpr.attrib) else (
                fallback_rpr is not None and fallback_rpr.attrib.get('i') in {'1', 'true'}
            )
            underline = (rpr is not None and rpr.attrib.get('u', 'none') not in {'none', ''})
            strike = (rpr is not None and rpr.attrib.get('strike', 'noStrike') not in {'noStrike', ''})

            color = None
            if rpr is not None:
                solid = rpr.find(_tag(NS_A, 'solidFill'))
                if solid is not None:
                    color = _parse_color(solid, theme)
            if not color and fallback_rpr is not None:
                solid = fallback_rpr.find(_tag(NS_A, 'solidFill'))
                if solid is not None:
                    color = _parse_color(solid, theme)
            if not color:
                color = default_color

            highlight = None
            if rpr is not None:
                hl = rpr.find(_tag(NS_A, 'highlight'))
                if hl is not None:
                    highlight = _parse_color(hl, theme)

            run_obj = {'t': text, 'sz': size_px}
            if bold:
                run_obj['b'] = 1
            if italic:
                run_obj['i'] = 1
            if underline:
                run_obj['u'] = 1
            if strike:
                run_obj['s'] = 1
            if color:
                run_obj['c'] = color
            if highlight:
                run_obj['hl'] = highlight
            spc_raw = _int_attr(rpr, 'spc') if rpr is not None else None
            if spc_raw:
                run_obj['ls'] = round(spc_raw / 100.0 * PT_TO_PX, 2)
            font_fam = _resolve_font_family(rpr, theme)
            if font_fam:
                run_obj['f'] = font_fam
            runs.append(run_obj)

        p_obj = {'r': runs}
        if algn and algn != 'l':
            p_obj['a'] = algn
        if line_height is not None:
            p_obj['lh'] = line_height
        if spc_bef:
            p_obj['sb'] = spc_bef
        if spc_aft:
            p_obj['sa'] = spc_aft
        if mar_l:
            p_obj['ml'] = _round(mar_l, 1)
        if indent:
            p_obj['in'] = _round(indent, 1)
        if bullet:
            p_obj['bu'] = bullet
        paragraphs.append(p_obj)

    has_any_text = any(
        any(not r.get('br') and r.get('t') for r in p['r'])
        for p in paragraphs
    )
    if not has_any_text:
        return None

    return {
        'v': anchor,
        'pad': [_round(t_ins, 1), _round(r_ins, 1), _round(b_ins, 1), _round(l_ins, 1)],
        'wrap': wrap,
        'p': paragraphs,
    }


def _parse_table(tbl_el, box, theme, slide_num=None):
    tbl_grid = tbl_el.find(_tag(NS_A, 'tblGrid'))
    col_widths = []
    if tbl_grid is not None:
        for col in tbl_grid.findall(_tag(NS_A, 'gridCol')):
            col_widths.append(_emu_px(_int_attr(col, 'w', 0)))
    total_cw = sum(col_widths)
    if total_cw > 0 and box['w'] > 0:
        scale_x = box['w'] / total_cw
        col_widths = [_round(w * scale_x, 2) for w in col_widths]

    rows = []
    for tr in tbl_el.findall(_tag(NS_A, 'tr')):
        row_h = _round(_emu_px(_int_attr(tr, 'h', 0)), 2)
        cells = []
        for tc in tr.findall(_tag(NS_A, 'tc')):
            if tc.attrib.get('hMerge') in {'1', 'true'} or tc.attrib.get('vMerge') in {'1', 'true'}:
                continue
            col_span = _int_attr(tc, 'gridSpan', 1) or 1
            row_span = _int_attr(tc, 'rowSpan', 1) or 1
            tc_pr = tc.find(_tag(NS_A, 'tcPr'))
            bg = None
            valign = 'ctr'
            pad = None
            borders = {}
            if tc_pr is not None:
                fill = _parse_fill(tc_pr, theme)
                if fill and fill.get('type') == 'solid':
                    bg = fill['color']
                elif fill and fill.get('type') == 'gradient':
                    bg = fill['css']
                valign = tc_pr.attrib.get('anchor', 'ctr')
                ml = _emu_px(_int_attr(tc_pr, 'marL', 91440))
                mr = _emu_px(_int_attr(tc_pr, 'marR', 91440))
                mt = _emu_px(_int_attr(tc_pr, 'marT', 45720))
                mb = _emu_px(_int_attr(tc_pr, 'marB', 45720))
                pad = [_round(mt, 1), _round(mr, 1), _round(mb, 1), _round(ml, 1)]
                for side_key, tag_name in (('t', 'lnT'), ('r', 'lnR'), ('b', 'lnB'), ('l', 'lnL')):
                    ln = _parse_line(tc_pr.find(_tag(NS_A, tag_name)), theme)
                    if ln:
                        borders[side_key] = ln

            tx = _parse_text_body(
                tc.find(_tag(NS_A, 'txBody')),
                theme,
                default_color='#1F2937',
                default_size_pt=11.0,
                slide_num=slide_num,
            )
            cell_obj = {}
            if col_span > 1:
                cell_obj['cs'] = col_span
            if row_span > 1:
                cell_obj['rs'] = row_span
            if bg:
                cell_obj['bg'] = bg
            if valign and valign != 'ctr':
                cell_obj['v'] = valign
            if pad:
                cell_obj['pad'] = pad
            if borders:
                cell_obj['bd'] = borders
            if tx:
                cell_obj['tx'] = tx
            cells.append(cell_obj)
        rows.append({'h': row_h, 'c': cells})

    return {
        'k': 'table',
        'x': _round(box['x']),
        'y': _round(box['y']),
        'w': _round(box['w']),
        'h': _round(box['h']),
        'cols': col_widths,
        'rows': rows,
    }


def _parse_sp_tree(sp_tree, theme, rels, media_store, *, slide_num=None, tx_offset=(0.0, 0.0), scale=(1.0, 1.0)):
    items = []
    if sp_tree is None:
        return items
    ox, oy = tx_offset
    sx, sy = scale

    def _map_box(box):
        return {
            'x': ox + box['x'] * sx,
            'y': oy + box['y'] * sy,
            'w': box['w'] * sx,
            'h': box['h'] * sy,
            'rot': box['rot'],
            'flipH': box['flipH'],
            'flipV': box['flipV'],
        }

    for child in sp_tree:
        cname = _local(child.tag)

        if cname == 'grpSp':
            grp_pr = child.find(_tag(NS_P, 'grpSpPr'))
            xfrm = grp_pr.find(_tag(NS_A, 'xfrm')) if grp_pr is not None else None
            if xfrm is None:
                continue
            gbox = _parse_xfrm(xfrm)
            ch_off = xfrm.find(_tag(NS_A, 'chOff'))
            ch_ext = xfrm.find(_tag(NS_A, 'chExt'))
            if gbox is None:
                continue
            ch_x = _emu_px(_int_attr(ch_off, 'x', 0)) if ch_off is not None else 0.0
            ch_y = _emu_px(_int_attr(ch_off, 'y', 0)) if ch_off is not None else 0.0
            ch_w = _emu_px(_int_attr(ch_ext, 'cx', 0)) if ch_ext is not None else gbox['w']
            ch_h = _emu_px(_int_attr(ch_ext, 'cy', 0)) if ch_ext is not None else gbox['h']
            nsx = sx * (gbox['w'] / ch_w if ch_w > 0 else 1.0)
            nsy = sy * (gbox['h'] / ch_h if ch_h > 0 else 1.0)
            nox = ox + gbox['x'] * sx - ch_x * nsx
            noy = oy + gbox['y'] * sy - ch_y * nsy
            items.extend(_parse_sp_tree(
                child, theme, rels, media_store,
                slide_num=slide_num, tx_offset=(nox, noy), scale=(nsx, nsy),
            ))
            continue

        if cname == 'pic':
            sp_pr = child.find(_tag(NS_P, 'spPr'))
            xfrm = sp_pr.find(_tag(NS_A, 'xfrm')) if sp_pr is not None else None
            box = _parse_xfrm(xfrm)
            if box is None:
                continue
            box = _map_box(box)
            blip_fill = child.find(_tag(NS_P, 'blipFill'))
            blip = blip_fill.find(_tag(NS_A, 'blip')) if blip_fill is not None else None
            rid = blip.attrib.get(_tag(NS_R, 'embed')) if blip is not None else None
            media_key = None
            if rid and rid in rels:
                _, target = rels[rid]
                media_key = media_store.load(target)
            if media_key:
                pic_obj = {
                    'k': 'image',
                    'x': _round(box['x']),
                    'y': _round(box['y']),
                    'w': _round(box['w']),
                    'h': _round(box['h']),
                    'media': media_key,
                }
                if box['rot']:
                    pic_obj['rot'] = box['rot']
                items.append(pic_obj)
            continue

        if cname == 'graphicFrame':
            xfrm = child.find(_tag(NS_P, 'xfrm'))
            box = _parse_xfrm(xfrm)
            if box is None:
                continue
            box = _map_box(box)
            tbl = child.find(f'.//{_tag(NS_A, "tbl")}')
            if tbl is not None:
                items.append(_parse_table(tbl, box, theme, slide_num=slide_num))
            continue

        if cname in {'sp', 'cxnSp'}:
            sp_pr = child.find(_tag(NS_P, 'spPr'))
            xfrm = sp_pr.find(_tag(NS_A, 'xfrm')) if sp_pr is not None else None
            box = _parse_xfrm(xfrm)
            if box is None:
                continue
            box = _map_box(box)

            geom = 'rect'
            radius = None
            if sp_pr is not None:
                prst = sp_pr.find(_tag(NS_A, 'prstGeom'))
                if prst is not None and prst.attrib.get('prst'):
                    geom = prst.attrib['prst']
                    if geom == 'roundRect':
                        adj = 16667
                        av_lst = prst.find(_tag(NS_A, 'avLst'))
                        if av_lst is not None:
                            for gd in av_lst.findall(_tag(NS_A, 'gd')):
                                if gd.attrib.get('name') == 'adj':
                                    fmla = gd.attrib.get('fmla', '')
                                    if fmla.startswith('val '):
                                        try:
                                            adj = int(fmla.split()[1])
                                        except ValueError:
                                            pass
                        radius = _round(min(box['w'], box['h']) * max(0.0, min(0.5, adj / 100000.0)), 1)

            fill = _parse_fill(sp_pr, theme, rels=rels, media_store=media_store)
            style_el = child.find(_tag(NS_P, 'style'))
            if fill is None and style_el is not None:
                fill_ref = style_el.find(_tag(NS_A, 'fillRef'))
                if fill_ref is not None and fill_ref.attrib.get('idx', '0') != '0':
                    fc = _parse_color(fill_ref, theme)
                    if fc:
                        fill = {'type': 'solid', 'color': fc}
            if fill and fill.get('type') == 'none':
                fill = None

            line = _parse_line(sp_pr.find(_tag(NS_A, 'ln')) if sp_pr is not None else None, theme)

            # Default text color from fontRef or theme tx1
            def_text_color = None
            if style_el is not None:
                font_ref = style_el.find(_tag(NS_A, 'fontRef'))
                if font_ref is not None:
                    def_text_color = _parse_color(font_ref, theme)
            if not def_text_color:
                tx1_key = theme['clr_map'].get('tx1', 'dk1')
                tx1_hex = theme['colors'].get(tx1_key, '111827')
                def_text_color = f'#{tx1_hex}'

            tx = _parse_text_body(
                child.find(_tag(NS_P, 'txBody')),
                theme,
                default_color=def_text_color,
                slide_num=slide_num,
            )

            if fill is None and line is None and tx is None:
                continue

            item = {
                'k': 'line' if (cname == 'cxnSp' or geom in {'line', 'straightConnector1'}) else 'shape',
                'x': _round(box['x']),
                'y': _round(box['y']),
                'w': _round(box['w']),
                'h': _round(box['h']),
            }
            if geom != 'rect' and item['k'] == 'shape':
                item['g'] = geom
            if radius is not None:
                item['rad'] = radius
            if box['rot']:
                item['rot'] = box['rot']
            if box['flipH']:
                item['fh'] = 1
            if box['flipV']:
                item['fv'] = 1
            if fill:
                item['fill'] = fill
            if line:
                item['ln'] = line
            if tx:
                item['tx'] = tx
            items.append(item)

    return items


def _parse_slide_bg(slide_root, zf, rels, theme, media_store):
    def _extract_bg(root, part_rels):
        if root is None:
            return None
        c_sld = root.find(_tag(NS_P, 'cSld'))
        if c_sld is None:
            return None
        bg = c_sld.find(_tag(NS_P, 'bg'))
        if bg is None:
            return None
        bg_pr = bg.find(_tag(NS_P, 'bgPr'))
        if bg_pr is not None:
            fill = _parse_fill(bg_pr, theme, rels=part_rels, media_store=media_store)
            if fill and fill.get('type') != 'none':
                return fill
        bg_ref = bg.find(_tag(NS_P, 'bgRef'))
        if bg_ref is not None:
            c = _parse_color(bg_ref, theme)
            if c:
                return {'type': 'solid', 'color': c}
        return None

    bg = _extract_bg(slide_root, rels)
    if bg:
        return bg

    # Fallback to slideLayout -> slideMaster
    for _, (rtype, target) in rels.items():
        if rtype == 'slideLayout':
            layout_root = _read_xml(zf, target)
            layout_rels = _read_rels(zf, target)
            bg = _extract_bg(layout_root, layout_rels)
            if bg:
                return bg
            for _, (lrtype, ltarget) in layout_rels.items():
                if lrtype == 'slideMaster':
                    master_root = _read_xml(zf, ltarget)
                    master_rels = _read_rels(zf, ltarget)
                    bg = _extract_bg(master_root, master_rels)
                    if bg:
                        return bg
    return {'type': 'solid', 'color': '#FFFFFF'}


def _parse_notes(zf, slide_rels):
    for _, (rtype, target) in slide_rels.items():
        if rtype != 'notesSlide':
            continue
        root = _read_xml(zf, target)
        if root is None:
            continue
        lines = []
        for sp in root.findall(f'.//{_tag(NS_P, "sp")}'):
            # Skip slide number placeholder in notes
            ph = sp.find(f'.//{_tag(NS_P, "ph")}')
            if ph is not None and ph.attrib.get('type') == 'sldNum':
                continue
            tx_body = sp.find(_tag(NS_P, 'txBody'))
            if tx_body is None:
                continue
            for p_el in tx_body.findall(_tag(NS_A, 'p')):
                parts = []
                for t_el in p_el.findall(f'.//{_tag(NS_A, "t")}'):
                    if t_el.text:
                        parts.append(t_el.text)
                line = ''.join(parts).strip()
                if line:
                    lines.append(line)
        return '\n'.join(lines)
    return ''


def _extract_slide_text(items):
    """Return `(title, plain_text)` extracted from parsed slide items."""
    chunks = []
    best_title = ''
    best_score = -1.0
    for item in items:
        if item.get('k') == 'table':
            for row in item.get('rows') or ():
                row_texts = []
                for cell in row.get('c') or ():
                    tx = cell.get('tx')
                    if not tx:
                        continue
                    cell_txt = ' '.join(
                        ''.join(r.get('t', '') for r in p.get('r') or () if not r.get('br')).strip()
                        for p in tx.get('p') or ()
                    ).strip()
                    if cell_txt:
                        row_texts.append(cell_txt)
                if row_texts:
                    chunks.append(' | '.join(row_texts))
            continue
        tx = item.get('tx')
        if not tx:
            continue
        for p in tx.get('p') or ():
            line = ''.join(r.get('t', '') for r in p.get('r') or () if not r.get('br')).strip()
            if not line:
                continue
            chunks.append(line)
            max_sz = max((r.get('sz', 0) for r in p.get('r') or () if not r.get('br')), default=0)
            # Favor larger text near the top of the slide for the slide title
            score = max_sz - (item.get('y', 0) / 80.0)
            if len(line) >= 2 and score > best_score:
                best_score = score
                best_title = line
    clean_title = re.sub(r'\s+', ' ', best_title).strip() if best_title else ''
    title = clean_title[:60] + ('…' if len(clean_title) > 60 else '') if clean_title else ''
    return title, '\n'.join(chunks)


def _slide_entry_order(zf):
    pres_root = _read_xml(zf, 'ppt/presentation.xml')
    pres_rels = _read_rels(zf, 'ppt/presentation.xml')
    ordered = []
    seen = set()
    if pres_root is not None:
        sld_lst = pres_root.find(_tag(NS_P, 'sldIdLst'))
        if sld_lst is not None:
            for sld_id in sld_lst.findall(_tag(NS_P, 'sldId')):
                rid = sld_id.attrib.get(_tag(NS_R, 'id'))
                if rid and rid in pres_rels:
                    _, target = pres_rels[rid]
                    if target not in seen:
                        seen.add(target)
                        ordered.append(target)
    if ordered:
        return ordered
    # Fallback: natural sort ppt/slides/slideN.xml
    candidates = [
        name for name in zf.namelist()
        if name.startswith('ppt/slides/slide') and name.endswith('.xml')
    ]
    def _sort_key(name):
        m = _SLIDE_NUM_RE.search(name)
        return (int(m.group(1)) if m else 10**9, name)
    candidates.sort(key=_sort_key)
    return candidates


def parse_pptx(path, *, max_slides=MAX_PPTX_SLIDES):
    """Parse a `.pptx` file into a structured preview dictionary.

    Raises `ValueError` when the file is not a valid PPTX archive.
    """
    try:
        zf_ctx = zipfile.ZipFile(path, 'r')
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValueError('无法解析 PPTX 文件（格式损坏或不是有效的压缩包）') from exc

    with zf_ctx as zf:
        slide_entries = _slide_entry_order(zf)
        if not slide_entries:
            raise ValueError('未在 PPTX 中找到任何幻灯片页面')

        pres_root = _read_xml(zf, 'ppt/presentation.xml')
        width_px = 1280.0
        height_px = 720.0
        if pres_root is not None:
            sld_sz = pres_root.find(_tag(NS_P, 'sldSz'))
            if sld_sz is not None:
                cx = _int_attr(sld_sz, 'cx')
                cy = _int_attr(sld_sz, 'cy')
                if cx and cy and cx > 0 and cy > 0:
                    width_px = _round(_emu_px(cx), 2)
                    height_px = _round(_emu_px(cy), 2)

        theme = _load_theme(zf)
        media_store = _MediaStore(zf)
        total_slides = len(slide_entries)
        truncated = total_slides > max_slides
        slides = []
        plain_sections = []

        for idx, entry in enumerate(slide_entries[:max_slides], start=1):
            slide_root = _read_xml(zf, entry)
            if slide_root is None:
                continue
            slide_rels = _read_rels(zf, entry)
            bg = _parse_slide_bg(slide_root, zf, slide_rels, theme, media_store)
            sp_tree = slide_root.find(f'.//{_tag(NS_P, "cSld")}/{_tag(NS_P, "spTree")}')
            items = _parse_sp_tree(sp_tree, theme, slide_rels, media_store, slide_num=idx)
            notes = _parse_notes(zf, slide_rels)
            title, slide_text = _extract_slide_text(items)
            slide_obj = {
                'index': idx,
                'title': title,
                'bg': bg,
                'items': items,
            }
            if notes:
                slide_obj['notes'] = notes
            slides.append(slide_obj)
            header = f'--- Slide {idx}' + (f': {title}' if title else '') + ' ---'
            body_parts = [header]
            if slide_text:
                body_parts.append(slide_text)
            if notes:
                body_parts.append(f'[备注] {notes}')
            plain_sections.append('\n'.join(body_parts))

        if not slides:
            raise ValueError('PPTX 中的幻灯片页面为空或无法读取')

        return {
            'width': width_px,
            'height': height_px,
            'total_slides': total_slides,
            'truncated': truncated,
            'slides': slides,
            'media': media_store.items,
            'content': '\n\n'.join(plain_sections),
        }
