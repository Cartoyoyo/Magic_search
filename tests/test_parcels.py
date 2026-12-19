"""
Tests de la recherche de parcelle du cadastre (core/parcel_query.py).
Logique pure, sans QGIS : python -m unittest discover -s tests -v
"""

import importlib.util
import os
import unittest

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     'core', 'parcel_query.py')
_spec = importlib.util.spec_from_file_location('parcel_query', _PATH)
pq = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pq)


def _feat(idu, commune, section='AB', numero='0012', area=100, x=0.0, y=0.0, size=10.0):
    ring = [[x, y], [x + size, y], [x + size, y + size], [x, y + size], [x, y]]
    return {'type': 'Feature',
            'properties': {'idu': idu, 'section': section, 'numero': numero,
                           'contenance': area, 'nom_com': commune, 'code_insee': idu[:5]},
            'geometry': {'type': 'MultiPolygon', 'coordinates': [[ring]]}}


class ParseQueryTest(unittest.TestCase):
    def test_forms(self):
        for text in ('AB 12', 'ab12', 'AB0012', 'AB 0012', ' ab  12 '):
            self.assertEqual(pq.parse_query(text),
                             {'section': 'AB', 'numero': 12, 'commune': ''}, text)

    def test_single_letter_section_with_zero(self):
        self.assertEqual(pq.parse_query('0D0208'), {'section': 'D', 'numero': 208, 'commune': ''})
        self.assertEqual(pq.parse_query('D 208')['section'], 'D')

    def test_commune_before_or_after(self):
        self.assertEqual(pq.parse_query('Cusset AB 12'), {'section': 'AB', 'numero': 12, 'commune': 'Cusset'})
        self.assertEqual(pq.parse_query('AB 12 Le Mayet'), {'section': 'AB', 'numero': 12, 'commune': 'Le Mayet'})
        self.assertEqual(pq.parse_query('AB 12, Cusset')['commune'], 'Cusset')

    def test_not_a_parcel(self):
        # Un numero de regard, d'objet ou d'adresse n'interroge jamais l'IGN
        for text in ('', 'AAA005', 'REG 12', 'ABA010', 'rue de la paix', '12 rue', 'AB', 'AB 0',
                     'AB 12345', 'AAA006_20261219_C1', '45.1 3.2'):
            self.assertIsNone(pq.parse_query(text), text)


class PatternTest(unittest.TestCase):
    def test_accents_and_punctuation_are_wildcards(self):
        self.assertEqual(pq.commune_pattern('cusset'), '__ss_t')
        self.assertEqual(pq.commune_pattern("Saint-Étienne"), 's__nt__t__nn_')
        self.assertEqual(pq.commune_pattern('1'), '')
        self.assertEqual(pq.commune_pattern('e'), '')

    def test_no_raw_input_in_pattern(self):
        p = pq.commune_pattern("x'; DROP TABLE--%")
        self.assertRegex(p, r'^[a-z0-9_]*$')

    def test_flat(self):
        self.assertEqual(pq.flat('Saint-Étienne-de-Vicq'), 'saintetiennedevicq')


class CqlTest(unittest.TestCase):
    def test_with_commune_is_france_wide(self):
        cql, radius, name, count = pq.build_cql(pq.parse_query('AB 12 Cusset'))
        self.assertIn("section IN ('AB')", cql)
        self.assertIn("numero='0012'", cql)
        self.assertIn("nom_com ILIKE '%__ss_t%'", cql)
        self.assertNotIn('BBOX', cql)
        self.assertIsNone(radius)
        self.assertEqual((name, count), ('cusset', pq.MAX_FEATURES_COMMUNE))

    def test_insee_code(self):
        cql, radius, name, _ = pq.build_cql(pq.parse_query('AB 12 03095'))
        self.assertIn("code_insee='03095'", cql)
        self.assertEqual(name, '')

    def test_without_commune_uses_radius(self):
        cql, radius, name, count = pq.build_cql(pq.parse_query('a212'), (732000.0, 6560000.0))
        self.assertTrue(cql.startswith("BBOX(geom,712000.0,6540000.0,752000.0,6580000.0,'EPSG:2154')"))
        self.assertIn("section IN ('A','0A')", cql)   # "0A" : section d'une lettre
        self.assertIn("numero='0212'", cql)
        self.assertEqual((radius, count), (20.0, pq.MAX_FEATURES))

    def test_without_commune_and_center_is_refused(self):
        with self.assertRaises(ValueError):
            pq.build_cql(pq.parse_query('AB 12'), None)

    def test_short_commune_is_refused(self):
        with self.assertRaises(ValueError):
            pq.build_cql(pq.parse_query('AB 12 e'))

    def test_sections_query_drops_the_section(self):
        cql, *_ = pq.build_cql(pq.parse_query('A 212 vichy'))
        self.assertNotIn('section', pq.sections_cql(cql))


class FeaturesTest(unittest.TestCase):
    Q = {'section': 'AB', 'numero': 12, 'commune': ''}

    def test_sorted_by_distance(self):
        data = {'features': [_feat('03095000AB0012', 'Cusset', x=20000, y=0),
                             _feat('03310000AB0012', 'Vichy', x=1000, y=0)]}
        res = pq.parse_features(data, self.Q, '', (0.0, 0.0))
        self.assertEqual([r['commune'] for r in res], ['Vichy', 'Cusset'])
        self.assertTrue(res[0]['distance_m'] < res[1]['distance_m'])
        self.assertEqual(res[0]['label'], 'AB 12')

    def test_name_start_comes_first_and_false_matches_are_dropped(self):
        data = {'features': [_feat('03023000AB0012', 'Busset', x=10),
                             _feat('03095000AB0012', 'Cusset', x=500),
                             _feat('03271000AB0012', 'Serbannes', x=5)]}
        res = pq.parse_features(data, self.Q, 'cusset', (0.0, 0.0))
        self.assertEqual([r['commune'] for r in res], ['Cusset'])
        res = pq.parse_features(data, self.Q, 'sset', (0.0, 0.0))
        self.assertEqual({r['commune'] for r in res}, {'Busset', 'Cusset'})

    def test_start_of_name_before_distance(self):
        data = {'features': [_feat('03023000AB0012', 'Le Mayet-d\'Ecole', x=10),
                             _feat('03165000AB0012', 'Mayet', x=9000)]}
        res = pq.parse_features(data, self.Q, 'mayet', (0.0, 0.0))
        self.assertEqual(res[0]['commune'], 'Mayet')

    def test_invalid_idu_is_ignored_and_limit(self):
        data = {'features': [_feat('xx', 'Vichy')] +
                [_feat('03310%03dAB0012' % i, 'C%d' % i, x=i) for i in range(20)]}
        res = pq.parse_features(data, self.Q, '', (0.0, 0.0))
        self.assertEqual(len(res), pq.MAX_RESULTS)

    def test_area_and_centroid(self):
        res = pq.parse_features({'features': [_feat('03310000AB0012', 'Vichy', area=1750, x=100, y=200, size=10)]},
                                self.Q, '', None)
        self.assertEqual(res[0]['area'], 1750)
        self.assertAlmostEqual(res[0]['x'], 105.0)
        self.assertAlmostEqual(res[0]['y'], 205.0)
        self.assertIsNone(res[0]['distance_m'])

    def test_single_letter_section_idu(self):
        idu = '031650000D0208'   # 14 caracteres : "0D" = section D
        res = pq.parse_features({'features': [_feat(idu, 'Le Mayet-de-Montagne', section='0D', numero='0208')]},
                                {'section': 'D', 'numero': 208, 'commune': ''}, '', None)
        self.assertEqual(res[0]['idu'], idu)
        self.assertEqual(res[0]['label'], 'D 208')

    def test_other_sections(self):
        data = {'features': [{'properties': {'section': 'AC', 'nom_com': 'Vichy'}},
                             {'properties': {'section': 'AD', 'nom_com': 'Vichy'}},
                             {'properties': {'section': '0A', 'nom_com': 'Vichyssois'}},
                             {'properties': {'section': 'AB', 'nom_com': 'Cusset'}}]}
        res = pq.other_sections(data, 'vichy')
        self.assertEqual(res[0], ('Vichy', ['AC', 'AD']))
        self.assertEqual(res[1], ('Vichyssois', ['A']))
        self.assertEqual(len(res), 2)


if __name__ == '__main__':
    unittest.main()
