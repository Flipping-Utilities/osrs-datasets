"""Tests for build_catalog.py on small fixtures (stdlib unittest): python -m unittest -v test_build_catalog"""
import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest

import build_catalog

# 1 + 2 -> 3, and a dismantle 4 -> 1 of an item assembled from 1 + 5
UPSTREAM = [
    {'name': 'Making Widget', 'inputs': [{'id': 1, 'quantity': 1}, {'id': 2, 'quantity': 2}], 'outputs': [{'id': 3, 'quantity': 1}]},
    {'name': 'Making Gadget', 'inputs': [{'id': 1, 'quantity': 1}, {'id': 5, 'quantity': 1}], 'outputs': [{'id': 4, 'quantity': 1}]},
    {'name': 'Dismantling Gadget', 'inputs': [{'id': 4, 'quantity': 1}], 'outputs': [{'id': 1, 'quantity': 1}]},
]
POTIONS = [{'name': 'Test potion', 'doses': [{'id': 100, 'dose': 1}, {'id': 101, 'dose': 2}]}]
CURATED = {'drop': [], 'aliases': {}, 'recipes': []}


class BuilderTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='catalog-test')
        self.write('recipes.json', UPSTREAM)
        self.write('potions.json', POTIONS)
        self.write('curated.json', CURATED)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, name, obj):
        with open(os.path.join(self.root, name), 'w', encoding='utf8', newline='\n') as f:
            json.dump(obj, f)

    def run_builder(self, *argv):
        """(exit code, stderr)"""
        err = io.StringIO()
        code = 0
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            try:
                build_catalog.main(list(argv), root=self.root)
            except SystemExit as e:
                code = e.code or 0
        return code, err.getvalue()

    def text(self):
        with open(os.path.join(self.root, 'catalog.json'), encoding='utf8') as f:
            return f.read()

    def catalog(self):
        with open(os.path.join(self.root, 'catalog.json'), encoding='utf8') as f:
            return json.load(f)

    def ids(self):
        return {r['id'] for r in self.catalog()['recipes']}

    def test_builds_stable_ids_and_generated_decants(self):
        self.assertEqual(self.run_builder()[0], 0)
        cat = self.catalog()
        self.assertEqual(cat['version'], 1)
        self.assertEqual(self.ids(), {'r:1.2>3', 'r:1.5>4', 'r:4>1', 'r:100>101', 'r:101>100'})
        self.assertEqual(cat['counts'], {'decant': 2, 'dismantle': 1, 'make': 2})

    def test_a_quantity_fix_keeps_the_id_and_bumps_the_version(self):
        self.run_builder()
        changed = json.loads(json.dumps(UPSTREAM))
        changed[0]['inputs'][1]['quantity'] = 3
        self.write('recipes.json', changed)
        self.assertEqual(self.run_builder()[0], 0)
        cat = self.catalog()
        widget = next(r for r in cat['recipes'] if r['id'] == 'r:1.2>3')
        self.assertEqual(widget['in'][1]['q'], 3)
        self.assertNotIn('legacy', widget)  # the upstream key is the recipe's own key
        self.assertEqual(cat['version'], 2)

    def test_an_unchanged_build_keeps_version_and_date(self):
        self.run_builder()
        before = self.text()
        self.run_builder()
        self.assertEqual(self.text(), before)

    def test_refuses_a_silent_id_removal(self):
        self.run_builder()
        self.write('recipes.json', UPSTREAM[1:])
        code, err = self.run_builder()
        self.assertEqual(code, 2)
        self.assertIn('removed without an alias', err)
        self.assertIn('r:1.2>3', self.ids())  # nothing written

        self.assertEqual(self.run_builder('--allow-removals')[0], 0)
        self.assertNotIn('r:1.2>3', self.ids())

    def test_an_alias_allows_the_removal_and_is_permanent(self):
        self.run_builder()
        self.write('recipes.json', UPSTREAM[1:])
        self.write('curated.json', dict(CURATED, aliases={'r:1.2>3': None}))
        self.assertEqual(self.run_builder()[0], 0)
        self.assertEqual(self.catalog()['aliases'], {'r:1.2>3': None})

        self.write('curated.json', CURATED)
        code, err = self.run_builder()
        self.assertEqual(code, 2)
        self.assertIn('aliases are permanent', err)

    def test_an_alias_must_point_into_the_catalog_and_not_name_a_live_recipe(self):
        self.write('curated.json', dict(CURATED, aliases={'r:9>9': 'r:8>8'}))
        self.assertIn('target not in the catalog', self.run_builder()[1])
        self.write('curated.json', dict(CURATED, aliases={'r:1.2>3': None}))
        self.assertIn('names a recipe that is in the catalog', self.run_builder()[1])

    def test_warns_about_a_take_apart_that_looks_reversed(self):
        code, err = self.run_builder()
        self.assertEqual(code, 0)  # a warning, not an error
        self.assertIn('REVIEW r:4>1 (Dismantling Gadget)', err)

        self.write('curated.json', dict(CURATED, drop=['r:4>1']))
        os.remove(os.path.join(self.root, 'catalog.json'))  # fresh build: the dropped id was never published
        code, err = self.run_builder()
        self.assertNotIn('REVIEW', err)
        self.assertNotIn('r:4>1', self.ids())

    def test_check_fails_on_a_stale_catalog(self):
        code, err = self.run_builder('--check')
        self.assertEqual(code, 1)
        self.assertIn('stale', err)
        self.run_builder()
        self.assertEqual(self.run_builder('--check')[0], 0)
        changed = json.loads(json.dumps(UPSTREAM))
        changed[0]['name'] = 'Making Better widget'
        self.write('recipes.json', changed)
        self.assertEqual(self.run_builder('--check')[0], 1)

    def published(self):
        """Copies the current catalog.json aside, as the published one."""
        path = os.path.join(self.root, 'published.json')
        shutil.copy(os.path.join(self.root, 'catalog.json'), path)
        return path

    def test_a_branch_cannot_drop_what_was_published_since(self):
        # the branch started from a catalog without Gadget; master has published it since
        self.write('recipes.json', UPSTREAM[:1])
        self.run_builder()
        branch = self.text()
        self.write('recipes.json', UPSTREAM)
        self.run_builder()
        published = self.published()
        with open(os.path.join(self.root, 'catalog.json'), 'w', encoding='utf8', newline='\n') as f:
            f.write(branch)
        self.write('recipes.json', UPSTREAM[:1])
        self.assertEqual(self.run_builder('--check')[0], 0)  # consistent with itself
        code, err = self.run_builder('--check', '--baseline', published)
        self.assertEqual(code, 2)
        self.assertIn('ids of the published catalog removed without an alias', err)
        self.assertIn('r:1.5>4', err)

    def test_a_revert_goes_above_the_published_version(self):
        self.run_builder()  # v1
        old = self.text()
        changed = json.loads(json.dumps(UPSTREAM))
        changed[0]['inputs'][1]['quantity'] = 3
        self.write('recipes.json', changed)
        self.run_builder()  # v2, published
        published = self.published()
        # revert both the inputs and catalog.json to v1
        self.write('recipes.json', UPSTREAM)
        with open(os.path.join(self.root, 'catalog.json'), 'w', encoding='utf8', newline='\n') as f:
            f.write(old)
        self.assertEqual(self.run_builder('--check')[0], 0)
        self.assertEqual(self.run_builder('--check', '--baseline', published)[0], 1)
        self.assertEqual(self.run_builder('--baseline', published)[0], 0)
        self.assertEqual(self.catalog()['version'], 3)
        self.assertEqual(self.run_builder('--check', '--baseline', published)[0], 0)

    def test_a_hand_lowered_version_fails_the_check_against_the_published_one(self):
        self.run_builder()
        changed = json.loads(json.dumps(UPSTREAM))
        changed[0]['inputs'][1]['quantity'] = 3
        self.write('recipes.json', changed)
        self.run_builder()  # v2
        published = self.published()
        cat = self.catalog()
        lowered = self.text().replace('"version": 2,', '"version": 1,')
        with open(os.path.join(self.root, 'catalog.json'), 'w', encoding='utf8', newline='\n') as f:
            f.write(lowered)
        self.assertEqual(self.run_builder('--check', '--baseline', published)[0], 1)
        self.assertEqual(cat['version'], 2)

    def test_an_unchanged_branch_keeps_the_published_version(self):
        self.run_builder()
        published = self.published()
        self.assertEqual(self.run_builder('--check', '--baseline', published)[0], 0)

    def test_a_branch_bump_survives_until_the_published_catalog_catches_up(self):
        self.run_builder()
        published = self.published()  # v1
        changed = json.loads(json.dumps(UPSTREAM))
        changed[0]['inputs'][1]['quantity'] = 3
        self.write('recipes.json', changed)
        self.run_builder('--baseline', published)
        self.assertEqual(self.catalog()['version'], 2)
        self.assertEqual(self.run_builder('--check', '--baseline', published)[0], 0)

    def test_quantities_that_do_not_round_trip_as_decimals_stay_fractions(self):
        self.assertEqual(build_catalog.q_json(build_catalog.Fraction(1, 2048)), '1/2048')
        self.assertEqual(build_catalog.q_json(build_catalog.Fraction(1, 5)), 0.2)
        self.assertEqual(build_catalog.q_json(build_catalog.Fraction(2, 3)), '2/3')

    def test_rejects_invalid_curated_recipes(self):
        bad = [
            {'name': 'Zero', 'family': 'make', 'in': [{'id': 1, 'q': 0}], 'out': [{'id': 3, 'q': 1}]},
            {'name': 'ByIn', 'family': 'make', 'in': [{'id': 1, 'q': 1, 'byproduct': True}], 'out': [{'id': 3, 'q': 1}]},
            {'name': 'AllBy', 'family': 'make', 'in': [{'id': 1, 'q': 1}], 'out': [{'id': 3, 'q': 1, 'byproduct': True}]},
            {'name': 'NoOut', 'family': 'make', 'in': [{'id': 1, 'q': 1}], 'out': []},
        ]
        for r in bad:
            self.write('curated.json', dict(CURATED, recipes=[r]))
            code, err = self.run_builder()
            self.assertEqual(code, 2, r['name'])
            self.assertIn(f'ERROR curated {r["name"]}', err)
        self.assertFalse(os.path.exists(os.path.join(self.root, 'catalog.json')))

    def test_sources_are_git_blob_ids(self):
        self.run_builder()
        sources = self.catalog()['sources']
        self.assertEqual([s.split('@')[0] for s in sources],
                         ['osrs-datasets/recipes.json', 'osrs-datasets/potions.json', 'osrs-datasets/curated.json'])
        # the empty blob has a well-known id
        empty = os.path.join(self.root, 'empty')
        open(empty, 'wb').close()
        self.assertEqual(build_catalog.git_blob_id(empty), 'e69de29bb2d1d6434b8b29ae775ad8c2e48c5391')
        # CRLF checkouts hash like the committed LF blob
        with open(os.path.join(self.root, 'a'), 'wb') as f:
            f.write(b'x\ny\n')
        with open(os.path.join(self.root, 'b'), 'wb') as f:
            f.write(b'x\r\ny\r\n')
        self.assertEqual(build_catalog.git_blob_id(os.path.join(self.root, 'a')),
                         build_catalog.git_blob_id(os.path.join(self.root, 'b')))


class RepositoryCatalogTest(unittest.TestCase):
    def test_committed_catalog_is_valid(self):
        root = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(root, 'catalog.json'), encoding='utf8') as f:
            cat = json.load(f)
        self.assertEqual((cat['format'], cat['game']), (1, 'osrs'))
        ids = [r['id'] for r in cat['recipes']]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(sum(cat['counts'].values()), len(ids))


if __name__ == '__main__':
    unittest.main()
