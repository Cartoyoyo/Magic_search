"""
Recherche d'une parcelle du cadastre (France) : logique pure, sans QGIS.

La saisie "AB 12", "ab12", "0D0208", "Cusset AB 12" ou "AB 12 Cusset" se
decompose en section + numero (+ nom de commune facultatif). Le numero est
EXACT : cherche sans commune, il l'est dans un rayon de RADIUS_M autour du
centre de la carte ; avec une commune (debut ou milieu du nom, accents
ignores, ou code INSEE a 5 chiffres), partout en France.

Ce module construit le filtre CQL du WFS de la Geoplateforme IGN
(CADASTRALPARCELS.PARCELLAIRE_EXPRESS:parcelle, Lambert 93) et lit sa reponse.
Il ne fait aucun acces reseau : providers/cadastre_provider.py s'en charge.
"""

import math
import re
import unicodedata

RADIUS_M = 20000.0       # sans commune : rayon autour du centre de la carte
MAX_FEATURES = 60        # parcelles lues sans commune
MAX_FEATURES_COMMUNE = 200   # avec commune : le motif WFS est large, le tri exact se fait ici
MAX_RESULTS = 6          # parcelles proposees dans la liste

_RE_QUERY = re.compile(r'(^|[\s,;])0*([A-Za-z]{1,2})\s*0*([0-9]{1,4})(?=$|[\s,;])')
_RE_SECTION = re.compile(r'^[A-Z]{1,2}$')
_RE_IDU = re.compile(r'^[0-9][0-9AB][0-9]{3}[0-9]{3}[0-9A-Z]{2}[0-9]{4}$')
_LIKE_WILD = "aeiouycàâäçéèêëîïôöùûüÿœæ- '’"


def parse_query(text):
    """'AB 12 Cusset' -> {'section': 'AB', 'numero': 12, 'commune': 'Cusset'} ;
    None si la saisie n'a pas la forme section (1-2 lettres) + numero (1-4 chiffres).
    Un numero de filiere ou de regard a presque toujours 3 lettres ou plus : il ne passe pas."""
    t = unicodedata.normalize('NFC', str(text or '')).strip()
    m = _RE_QUERY.search(t)
    if not m:
        return None
    numero = int(m.group(3))
    if numero < 1:
        return None
    rest = (t[:m.start()] + ' ' + t[m.end():]).replace(',', ' ').replace(';', ' ')
    return {'section': m.group(2).upper(), 'numero': numero,
            'commune': ' '.join(rest.split())}


def label(section, numero):
    return '%s %d' % (section, numero)


def flat(text):
    """Minuscules sans accent ni ponctuation (comparaison de noms de commune)."""
    s = unicodedata.normalize('NFD', str(text or '').lower())
    return ''.join(c for c in s if c.isalnum() and not unicodedata.combining(c))


def commune_pattern(text):
    """Motif ILIKE d'un nom de commune tape. Accents, voyelles, tirets, espaces et
    apostrophes deviennent "un caractere quelconque" ('cusset' trouve 'Cusset' meme
    sans accent) ; seuls des lettres/chiffres et '_' entrent dans la requete.
    '' si le nom est trop court (moins de deux caracteres utiles)."""
    out = []
    for c in str(text or '').lower():
        if c in _LIKE_WILD:
            out.append('_')
        elif c.isalnum():
            out.append(c)
    pattern = ''.join(out)
    return pattern if len(pattern.replace('_', '')) >= 2 else ''


def build_cql(query, center=None):
    """(cql, rayon_km, nom_plat, nb_max) pour une saisie analysee. `center` = (x, y)
    en Lambert 93, ou None. Leve ValueError si la saisie ne peut pas etre interrogee
    (ni commune ni centre de carte, ou nom de commune trop court)."""
    section = query['section']
    if not _RE_SECTION.match(section):
        raise ValueError('section')
    values = "'%s','0%s'" % (section, section) if len(section) == 1 else "'%s'" % section   # "0D" dans le cadastre
    cql = "section IN (%s) AND numero='%04d'" % (values, query['numero'])
    commune = (query.get('commune') or '').strip()[:60]
    if re.match(r'^[0-9]{5}$', commune):
        return cql + " AND code_insee='%s'" % commune, None, '', MAX_FEATURES
    if commune:
        pattern = commune_pattern(commune)
        if not pattern:
            raise ValueError('commune')
        return (cql + " AND nom_com ILIKE '%%%s%%'" % pattern, None, flat(commune),
                MAX_FEATURES_COMMUNE)
    if center is None:
        raise ValueError('centre')
    cx, cy = center
    bbox = "BBOX(geom,%.1f,%.1f,%.1f,%.1f,'EPSG:2154')" % (
        cx - RADIUS_M, cy - RADIUS_M, cx + RADIUS_M, cy + RADIUS_M)
    return bbox + ' AND ' + cql, RADIUS_M / 1000.0, '', MAX_FEATURES


def sections_cql(cql_commune_part):
    """Filtre pour savoir quelles sections portent ce numero dans la commune
    (la meme requete, sans la section)."""
    return re.sub(r"section IN \([^)]*\) AND ", '', cql_commune_part)


def _polygons(geometry):
    if not geometry:
        return []
    if geometry.get('type') == 'MultiPolygon':
        return geometry.get('coordinates') or []
    if geometry.get('type') == 'Polygon':
        return [geometry.get('coordinates') or []]
    return []


def _centroid(polygons):
    """Centre de gravite (x, y) du plus grand polygone ; moyenne des sommets en repli."""
    best, best_area = None, -1.0
    for poly in polygons:
        if not poly or len(poly[0]) < 3:
            continue
        ring = poly[0]
        a = cx = cy = 0.0
        for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
            k = x0 * y1 - x1 * y0
            a += k
            cx += (x0 + x1) * k
            cy += (y0 + y1) * k
        if abs(a) > best_area:
            best_area = abs(a)
            best = (cx / (3 * a), cy / (3 * a)) if a else (ring[0][0], ring[0][1])
    return best


def parse_features(data, query, name_flat='', center=None):
    """Reponse WFS (GeoJSON) -> liste de parcelles triees, a raison de MAX_RESULTS
    au plus : [{label, section, numero, commune, idu, code_insee, area, x, y,
    distance_m, polygons}] (x, y et polygons en Lambert 93). Les communes dont
    le nom COMMENCE par la saisie passent d'abord, puis les plus proches."""
    out = []
    for f in (data or {}).get('features') or []:
        p = f.get('properties') or {}
        idu = str(p.get('idu') or '')
        if not _RE_IDU.match(idu):
            continue
        commune = str(p.get('nom_com') or '')
        if name_flat and name_flat not in flat(commune):
            continue   # le motif WFS ignore les accents en etant large : on ne garde que les vrais noms
        polys = _polygons(f.get('geometry'))
        c = _centroid(polys)
        try:
            area = int(float(p.get('contenance') or 0))
        except (TypeError, ValueError):
            area = 0
        dist = None
        if c and center:
            dist = int(round(math.hypot(c[0] - center[0], c[1] - center[1])))
        out.append({'label': label(query['section'], query['numero']),
                    'section': query['section'], 'numero': query['numero'],
                    'commune': commune, 'idu': idu,
                    'code_insee': str(p.get('code_insee') or idu[:5]),
                    'area': area if area > 0 else 0,
                    'x': c[0] if c else None, 'y': c[1] if c else None,
                    'distance_m': dist, 'polygons': polys})
    out.sort(key=lambda r: (0 if name_flat and flat(r['commune']).startswith(name_flat) else 1,
                            r['distance_m'] if r['distance_m'] is not None else 10 ** 9,
                            r['commune']))
    return out[:MAX_RESULTS]


def other_sections(data, name_flat=''):
    """Reponse WFS (sans section) -> [(commune, [sections])] : ou ce numero existe-t-il ?"""
    seen = {}
    for f in (data or {}).get('features') or []:
        p = f.get('properties') or {}
        commune = str(p.get('nom_com') or '')
        if name_flat and name_flat not in flat(commune):
            continue
        s = str(p.get('section') or '')
        s = s.lstrip('0') or s
        seen.setdefault(commune, set()).add(s)
    return [(c, sorted(v)[:12]) for c, v in sorted(seen.items())[:3]]
