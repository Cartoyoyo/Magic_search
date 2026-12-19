"""
Cadastre Provider - Recherche d'une parcelle "AB 12" (section + numero) via le
WFS de la Geoplateforme IGN (couche PARCELLAIRE_EXPRESS:parcelle).
Utilise QgsNetworkAccessManager (pas de fenetre parasite SSL/proxy).

Sans commune tapee : le numero exact dans un rayon de 20 km autour du centre de
la carte ; avec une commune ("AB 12 Cusset") : dans cette commune, partout en
France. Les resultats portent le contour de la parcelle (Lambert 93) pour la
surbrillance et le zoom. La logique de la requete est dans core/parcel_query.py.
"""

import json
import urllib.parse
from functools import partial
from qgis.PyQt.QtCore import QObject, QUrl, QTimer, pyqtSignal
from qgis.PyQt.QtNetwork import QNetworkRequest
from qgis.core import (
    QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsCsException, QgsMessageLog,
    QgsNetworkAccessManager, QgsPointXY, QgsProject, Qgis
)

from . import net_errors
from ..core import parcel_query

WFS_URL = 'https://data.geopf.fr/wfs/ows'
LAYER = 'CADASTRALPARCELS.PARCELLAIRE_EXPRESS:parcelle'
DEBOUNCE_MS = 500
TAG = 'Magic Search'
_PROPS = 'idu,section,numero,contenance,nom_com,code_insee,geom'


def _wfs_url(cql, count, props=_PROPS):
    params = {
        'SERVICE': 'WFS', 'VERSION': '2.0.0', 'REQUEST': 'GetFeature',
        'TYPENAMES': LAYER, 'SRSNAME': 'EPSG:2154',
        'OUTPUTFORMAT': 'application/json', 'CQL_FILTER': cql,
        'COUNT': str(count), 'PROPERTYNAME': props,
    }
    return WFS_URL + '?' + urllib.parse.urlencode(params)


class CadastreProvider(QObject):
    results_ready = pyqtSignal(list)
    failed = pyqtSignal(str, int)      # cause (net_errors), statut HTTP ou 0
    none_found = pyqtSignal(dict)      # aucune parcelle : {label, commune, radius_km, sections}

    def __init__(self, parent=None):
        super().__init__(parent)
        self._nam = QgsNetworkAccessManager.instance()
        self._reply = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._do_request)
        self._pending = None
        self._enabled = True
        self._focus_provider = None
        self._to_l93 = None
        self._from_l93 = None

    def set_focus_provider(self, provider):
        """`provider()` rend (lon, lat) ou None : le centre de la carte."""
        self._focus_provider = provider

    def set_enabled(self, enabled):
        self._enabled = enabled
        if not enabled:
            self.cancel()

    def search(self, text):
        """Programme une requete ; False si la saisie n'a pas la forme
        "section + numero" (ou si le cadastre est desactive) : rien n'est alors
        demande a l'IGN."""
        query = parcel_query.parse_query(text) if self._enabled else None
        if not query:
            self.cancel()
            return False
        self._pending = query
        self._timer.start(DEBOUNCE_MS)
        return True

    def cancel(self):
        self._timer.stop()
        net_errors.abort_superseded(self._reply)
        self._reply = None

    # ---- Reperes ----

    def _transforms(self):
        if self._to_l93 is None:
            wgs = QgsCoordinateReferenceSystem('EPSG:4326')
            l93 = QgsCoordinateReferenceSystem('EPSG:2154')
            self._to_l93 = QgsCoordinateTransform(wgs, l93, QgsProject.instance())
            self._from_l93 = QgsCoordinateTransform(l93, wgs, QgsProject.instance())
        return self._to_l93, self._from_l93

    def _center_l93(self):
        focus = self._focus_provider() if self._focus_provider else None
        if not focus:
            return None
        try:
            p = self._transforms()[0].transform(QgsPointXY(focus[0], focus[1]))
        except QgsCsException as e:   # transformation impossible (hors zone de definition)
            QgsMessageLog.logMessage(f"Cadastre transform error: {e}", TAG, Qgis.MessageLevel.Warning)
            return None
        return (p.x(), p.y())

    # ---- Requete ----

    def _do_request(self):
        net_errors.abort_superseded(self._reply)
        query = self._pending
        center = self._center_l93()
        try:
            cql, radius_km, name_flat, count = parcel_query.build_cql(query, center)
        except ValueError:
            self.results_ready.emit([])
            self.none_found.emit({'label': parcel_query.label(query['section'], query['numero']),
                                  'commune': query['commune'], 'radius_km': None, 'sections': []})
            return
        ctx = {'query': query, 'center': center, 'name': name_flat, 'radius': radius_km, 'cql': cql}
        reply = self._nam.get(QNetworkRequest(QUrl(_wfs_url(cql, count))))
        self._reply = reply
        net_errors.arm_timeout(reply)
        reply.finished.connect(partial(self._on_finished, reply, ctx))

    def _read(self, reply):
        """(donnees, '') ou (None, cause) ; cause '' quand la reponse est abandonnee."""
        if reply is self._reply:
            self._reply = None
        reply.deleteLater()
        reason = net_errors.classify(reply)
        if reason == net_errors.SUPERSEDED:
            return None, ''
        if reason:
            QgsMessageLog.logMessage(
                f"Cadastre error ({reason}): {reply.error()} - {reply.errorString()}",
                TAG, Qgis.MessageLevel.Warning)
            self.failed.emit(reason, net_errors.http_status(reply))
            return None, reason
        try:
            return json.loads(reply.readAll().data().decode('utf-8')), ''
        except (ValueError, UnicodeDecodeError) as e:
            QgsMessageLog.logMessage(f"Cadastre parse error: {e}", TAG, Qgis.MessageLevel.Warning)
            self.failed.emit(net_errors.SERVICE, net_errors.http_status(reply))
            return None, net_errors.SERVICE

    def _on_finished(self, reply, ctx):
        data, _reason = self._read(reply)
        if data is None:
            return
        found = parcel_query.parse_features(data, ctx['query'], ctx['name'], ctx['center'])
        if not found:
            self.results_ready.emit([])
            if ctx['name'] or ctx['query']['commune']:
                self._ask_sections(ctx)
            else:
                self.none_found.emit(self._none_info(ctx, []))
            return
        from_l93 = self._transforms()[1]
        for r in found:
            r['lon'] = r['lat'] = None
            if r['x'] is not None:
                try:
                    p = from_l93.transform(QgsPointXY(r['x'], r['y']))
                    r['lon'], r['lat'] = p.x(), p.y()
                except QgsCsException:   # centre hors zone de definition : pas de distance affichee
                    r['lon'] = r['lat'] = None
        self.results_ready.emit(found)

    def _none_info(self, ctx, sections):
        q = ctx['query']
        return {'label': parcel_query.label(q['section'], q['numero']),
                'commune': q['commune'], 'radius_km': ctx['radius'], 'sections': sections,
                'numero': q['numero'], 'section': q['section']}

    def _ask_sections(self, ctx):
        """Rien dans la commune : quelles sections portent ce numero ? ("A 212"
        n'existe pas a Vichy, dont les sections sont AB, AC, AD...)"""
        cql = parcel_query.sections_cql(ctx['cql'])
        reply = self._nam.get(QNetworkRequest(QUrl(_wfs_url(cql, 80, 'idu,section,nom_com'))))
        self._reply = reply
        net_errors.arm_timeout(reply)
        reply.finished.connect(partial(self._on_sections, reply, ctx))

    def _on_sections(self, reply, ctx):
        data, _reason = self._read(reply)
        if data is None:   # panne (deja signalee par failed) ou requete abandonnee
            return
        self.none_found.emit(self._none_info(ctx, parcel_query.other_sections(data, ctx['name'])))
