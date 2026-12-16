#!/usr/bin/env python3
"""Builds the Flipping Utilities v2 recipe catalog (one versioned JSON).

Sources (all in this repository, Flipping-Utilities/osrs-datasets):
  recipes.json, potions.json   (upstream data, refreshed with update.ts)
  curated.json                 (owner-curated chains and fixes)

Output: catalog.json. The plugin downloads it from GitHub raw (master) and compiles a copy in as the offline fallback
(see README.md).

Stdlib only. Usage (from anywhere):
  python build_catalog.py [--mapping path/to/wiki-mapping.json] [--allow-removals] [--check]

--check exits 1 when the committed catalog is not what the sources produce (CI runs it on every push and PR).

Recipe ids are derived from the item sets, not the quantities: "r:<sorted input ids>><sorted output ids>", ids joined
with "." (e.g. "r:1734.1745>1135"). A quantity fix keeps the id, so ledger transactions keep pointing at the recipe.
Two recipes with the same item sets collapse into one (coin-only variants keep the cheapest; anything else must be
settled in curated.json, or the build fails). An id that disappears from the previous catalog must be mapped in
curated.json "aliases" (old id -> new id, or null), or the build fails, unless --allow-removals.
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
from collections import OrderedDict, defaultdict
from fractions import Fraction
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
UPSTREAM_FILES = ('recipes.json', 'potions.json')
CURATED_FILE = 'curated.json'
OUT_FILE = 'catalog.json'
FORMAT = 1
GAME = 'osrs'

COINS = 995
THREAD = 1734
VIAL_OF_WATER = 227
ELEMENTAL_RUNES = {556, 555, 557, 554}  # air, water, earth, fire
# A recipe that also uses one of these is a spell: its elemental runes come from a staff, so they are dropped (the
# v1 plugin dropped elemental runes from every recipe; combination-rune crafting keeps them now).
SPELL_RUNES = {558, 559, 560, 561, 562, 563, 564, 565, 566, 9075, 21880}
FISH_OFFCUTS = {11334, 32307}


def q_parse(v):
    if isinstance(v, str):
        return Fraction(v)
    if isinstance(v, float):
        return Fraction(str(v))
    return Fraction(v)


def q_json(f):
    f = Fraction(f)
    if f.denominator == 1:
        return f.numerator
    d = f.denominator
    while d % 2 == 0:
        d //= 2
    while d % 5 == 0:
        d //= 5
    if d == 1:  # terminating decimal
        s = format(float(f), '.10f').rstrip('0').rstrip('.')
        if Fraction(s) == f:
            return float(s) if '.' in s else int(s)
    return f'{f.numerator}/{f.denominator}'  # repeating, or too many decimals to round-trip (1/2048)


def recipe_id(inputs, outputs, prefix='r'):
    ins = '.'.join(str(i) for i in sorted({c['id'] for c in inputs}))
    outs = '.'.join(str(i) for i in sorted({c['id'] for c in outputs}))
    return f'{prefix}:{ins}>{outs}'


def v1_key(inputs, outputs):
    """The v1 RecipeHandler.createRecipeKey of a recipe (integer quantities)."""
    def part(cs):
        return ','.join(f'{c["id"]}:{c["q"]}' for c in sorted(cs, key=lambda c: (c['id'], c['q'])))
    return part(inputs) + '|' + part(outputs)


def upstream_v1_key(r):
    """v1 key of an upstream recipe as the v1 plugin stored it (every elemental rune dropped)."""
    ins = [{'id': c['id'], 'q': c['quantity']} for c in r['inputs'] if c['id'] not in ELEMENTAL_RUNES]
    outs = [{'id': c['id'], 'q': c['quantity']} for c in r['outputs']]
    return v1_key(ins, outs)


def comp(cid, q, **extra):
    c = OrderedDict([('id', cid), ('q', Fraction(q))])
    for k, v in extra.items():
        if v:
            c[k] = v
    return c


def family_of(name, outputs, dose_ids):
    n = name.lower()
    if n.startswith('creating') or n.startswith('breaking'):
        return 'set' if 'set' in n else 'dismantle'
    if n.startswith('repairing'):
        return 'repair'
    if n.startswith('dismantling') or n.startswith('uncharging'):
        return 'dismantle'
    if any(o['id'] in dose_ids for o in outputs) or '(unf)' in n:
        return 'potion'
    return 'make'


def load_json(path):
    with open(path, encoding='utf8') as f:
        return json.load(f)


def normalise_upstream(r, dose_ids, problems):
    """One osrs-datasets recipe -> catalog recipe (with Fractions), or None when unusable."""
    name = r.get('name') or 'Recipe'
    inputs, outputs, notes = [], [], []
    has_spell_rune = any(c['id'] in SPELL_RUNES for c in r['inputs'])
    offcut_recipe = any(c['id'] in FISH_OFFCUTS for c in r['outputs']) and len(r['outputs']) > 1
    for c in r['inputs']:
        q = q_parse(c.get('quantity', 1))
        if q <= 0:
            continue  # osrs-datasets lists some optional thread as quantity 0
        if c['id'] in ELEMENTAL_RUNES and has_spell_rune:
            continue
        if c['id'] == THREAD:
            q = q / 5  # one spool of thread crafts five items (#35)
        if c.get('notes'):
            notes.append(c['notes'])
        inputs.append(comp(c['id'], q))
    for c in r['outputs']:
        q = q_parse(c.get('quantity', 1))
        if q <= 0:
            continue
        if c.get('subText'):
            notes.append(c['subText'])
        # cutting fish always gives offcuts; roe, caviar, yellow fin... are a chance (#70)
        byproduct = offcut_recipe and c['id'] not in FISH_OFFCUTS
        outputs.append(comp(c['id'], q, byproduct=byproduct))
    if not inputs or not outputs:
        problems.append(f'skipped (no inputs or outputs): {name}')
        return None
    ins_ids = {c['id'] for c in inputs}
    if any(c['id'] in ins_ids for c in outputs):
        problems.append(f'skipped (item is both input and output): {name}')
        return None
    rec = OrderedDict()
    rec['id'] = recipe_id(inputs, outputs)
    rec['name'] = name
    rec['family'] = family_of(name, outputs, dose_ids)
    rec['in'] = inputs
    rec['out'] = outputs
    if notes:
        rec['note'] = '; '.join(OrderedDict.fromkeys(notes))
    rec['_legacy'] = {upstream_v1_key(r)}
    return rec


def curated_problems(c):
    """A curated recipe replaces upstream ones with the same id: refuse one the plugin would reject or misread."""
    name = c.get('name') or c.get('id') or '?'
    out = []
    for side in ('in', 'out'):
        if not c.get(side):
            out.append(f'ERROR curated {name}: no "{side}" components')
        for x in c.get(side) or []:
            try:
                q = q_parse(x['q'])
            except (KeyError, ValueError, ZeroDivisionError):
                out.append(f'ERROR curated {name}: item {x.get("id")} has no valid quantity')
                continue
            if q <= 0:
                out.append(f'ERROR curated {name}: item {x["id"]} has quantity {x["q"]} (must be > 0)')
            if side == 'in' and x.get('byproduct'):
                out.append(f'ERROR curated {name}: input {x["id"]} is marked byproduct (outputs only)')
    if c.get('out') and all(x.get('byproduct') for x in c['out']):
        out.append(f'ERROR curated {name}: every output is a byproduct')
    return out


def curated_recipe(c):
    inputs = [comp(x['id'], q_parse(x['q']), byproduct=x.get('byproduct')) for x in c['in']]
    outputs = [comp(x['id'], q_parse(x['q']), byproduct=x.get('byproduct')) for x in c['out']]
    rec = OrderedDict()
    rec['id'] = c.get('id') or recipe_id(inputs, outputs)
    rec['name'] = c['name']
    rec['family'] = c['family']
    rec['in'] = inputs
    rec['out'] = outputs
    if c.get('flexible'):
        rec['flexible'] = True
    if c.get('note'):
        rec['note'] = c['note']
    rec['_legacy'] = set()
    rec['_curated'] = True
    return rec


def decants(potions):
    out = []
    for g in potions:
        doses = sorted(g['doses'], key=lambda d: d['dose'])
        for a in doses:
            for b in doses:
                if a['id'] == b['id']:
                    continue
                lcm = a['dose'] * b['dose'] // _gcd(a['dose'], b['dose'])
                rec = OrderedDict()
                rec['id'] = recipe_id([a], [b])
                rec['name'] = f'Decanting {g["name"]}({a["dose"]}) to ({b["dose"]})'
                rec['family'] = 'decant'
                rec['in'] = [comp(a['id'], lcm // a['dose'])]
                rec['out'] = [comp(b['id'], lcm // b['dose'])]
                rec['_legacy'] = set()
                out.append(rec)
    return out


def _gcd(a, b):
    while b:
        a, b = b, a % b
    return a


def potion_chains(recipes, potions):
    """#43: flippers buy herbs (or unfinished potions) + secondaries and sell 4-dose potions. osrs-datasets only has
    unf + secondary -> (3). Adds (3) from the herb, (4) from the unf and (4) from the herb (3 x (4) per 4 x (3))."""
    by_dose = {}
    for g in potions:
        for d in g['doses']:
            by_dose[d['id']] = (g, d['dose'])
    unf_from_herb = {}
    for r in recipes:
        if r['name'].endswith('(unf)') and len(r['out']) == 1:
            ins = {c['id']: c['q'] for c in r['in']}
            if VIAL_OF_WATER in ins and len(ins) == 2 and r['out'][0]['q'] == 1:
                herb = next(i for i in ins if i != VIAL_OF_WATER)
                unf_from_herb.setdefault(r['out'][0]['id'], herb)
    unf_ids = {r['out'][0]['id'] for r in recipes if r['name'].endswith('(unf)') and len(r['out']) == 1}
    out = []
    seen = set()
    for r in recipes:
        if r['family'] != 'potion' or len(r['out']) != 1 or len(r['in']) != 2:
            continue
        o = r['out'][0]
        if o['id'] not in by_dose or by_dose[o['id']][1] != 3 or o['q'] != 1:
            continue
        unf = next((c for c in r['in'] if c['id'] in unf_ids and c['q'] == 1), None)
        if not unf:
            continue
        sec = next(c for c in r['in'] if c is not unf)
        g = by_dose[o['id']][0]
        four = next((d['id'] for d in g['doses'] if d['dose'] == 4), None)
        herb = unf_from_herb.get(unf['id'])
        pname = g['name']
        variants = []
        if herb:
            variants.append((f'Making {pname}(3) from the herb', [comp(herb, 1), comp(VIAL_OF_WATER, 1), comp(sec['id'], sec['q'])],
                             [comp(o['id'], 1)]))
        if four:
            variants.append((f'Making {pname}(4) from the unfinished potion', [comp(unf['id'], 4), comp(sec['id'], 4 * sec['q'])],
                             [comp(four, 3)]))
            if herb:
                variants.append((f'Making {pname}(4) from the herb',
                                 [comp(herb, 4), comp(VIAL_OF_WATER, 4), comp(sec['id'], 4 * sec['q'])], [comp(four, 3)]))
        for name, ins, outs in variants:
            rid = recipe_id(ins, outs)
            if rid in seen:
                continue
            seen.add(rid)
            rec = OrderedDict([('id', rid), ('name', name), ('family', 'potion'), ('in', ins), ('out', outs)])
            rec['note'] = 'Chain: ' + r['name'] + (' then decant 4 x (3) into 3 x (4)' if outs[0]['id'] == four else '')
            rec['_legacy'] = set()
            out.append(rec)
    return out


def divine(potions, mapping_of_groups):
    groups = {g['name']: g for g in potions}
    out = []
    for dname, base in mapping_of_groups.items():
        if dname.startswith('_'):
            continue
        dg, bg = groups.get(dname), groups.get(base)
        if not dg or not bg:
            raise SystemExit(f'curated divine: unknown potion group {dname!r} or {base!r}')
        bdose = {d['dose']: d['id'] for d in bg['doses']}
        for d in dg['doses']:
            if d['dose'] not in bdose:
                continue
            ins = [comp(bdose[d['dose']], 1)]
            outs = [comp(d['id'], 1)]
            rec = OrderedDict([('id', recipe_id(ins, outs)), ('name', f'Making {dname}({d["dose"]})'), ('family', 'potion'),
                               ('in', ins), ('out', outs),
                               ('note', f'Plus {d["dose"]} crystal dust (untradeable, not listed)')])
            rec['_legacy'] = set()
            out.append(rec)
    return out


def coins_only_difference(a, b):
    def strip(r):
        return (tuple(sorted((c['id'], c['q']) for c in r['in'] if c['id'] != COINS)),
                tuple(sorted((c['id'], c['q']) for c in r['out'] if c['id'] != COINS)))
    return strip(a) == strip(b)


def coins_in(r):
    return sum((c['q'] for c in r['in'] if c['id'] == COINS), Fraction(0))


def same_content(a, b):
    def key(r):
        return (tuple(sorted((c['id'], c['q'], bool(c.get('byproduct'))) for c in r['in'])),
                tuple(sorted((c['id'], c['q'], bool(c.get('byproduct'))) for c in r['out'])))
    return key(a) == key(b)


def resolve_collisions(cands, problems):
    """All candidates share one id. Returns the recipe to keep or None (problem recorded)."""
    curated = [r for r in cands if r.get('_curated')]
    legacy = set().union(*[r['_legacy'] for r in cands])
    variants = []
    if curated:
        if len(curated) > 1:
            problems.append(f'ERROR two curated recipes with id {curated[0]["id"]}')
        keep = curated[0]
    else:
        keep = cands[0]
        for r in cands[1:]:
            if same_content(keep, r):
                continue
            if coins_only_difference(keep, r):
                if coins_in(r) < coins_in(keep):
                    keep = r
                continue
            if proportional(keep, r):
                if r['out'][0]['q'] < keep['out'][0]['q']:
                    keep = r
                continue
            # Same items, different ratios: the yield or the amount used varies in game (random yields, blast
            # furnace coal, binding necklace...). Keep the first variant as the typical ratio and let the user
            # deviate from it.
            variants.append(r)
    keep = OrderedDict(keep)
    if variants:
        keep['flexible'] = True
        extra = 'Amounts vary; also seen: ' + '; '.join(fmt_sides(v) for v in variants[:3])
        keep['note'] = (keep['note'] + '. ' if keep.get('note') else '') + extra
    keep['_legacy'] = legacy
    return keep


def proportional(a, b):
    def ratio(r):
        base = r['out'][0]['q']
        return (tuple(sorted((c['id'], c['q'] / base) for c in r['in'])),
                tuple(sorted((c['id'], c['q'] / base) for c in r['out'])))
    return ratio(a) == ratio(b)


def fmt_sides(r):
    f = lambda cs: ' + '.join(f'{q_json(c["q"])} x {c["id"]}' for c in cs)
    return f'{f(r["in"])} -> {f(r["out"])}'


def fmt_recipe(r):
    f = lambda cs: ' + '.join(f'{q_json(c["q"])}x{c["id"]}' for c in cs)
    return f'{r["name"]}: {f(r["in"])} -> {f(r["out"])}'


def finalise(r):
    """Fractions -> JSON numbers, legacy keys that differ from the recipe's own v1 key."""
    out = OrderedDict()
    out['id'] = r['id']
    out['name'] = r['name']
    out['family'] = r['family']
    for side in ('in', 'out'):
        out[side] = []
        for c in r[side]:
            cc = OrderedDict([('id', c['id']), ('q', q_json(c['q']))])
            if c.get('byproduct'):
                cc['byproduct'] = True
            out[side].append(cc)
    if r.get('flexible'):
        out['flexible'] = True
    if r.get('note'):
        out['note'] = r['note']
    legacy = sorted(r.get('_legacy') or ())
    own = None
    if all(Fraction(c['q']).denominator == 1 for c in r['in'] + r['out']):
        own = v1_key([{'id': c['id'], 'q': int(c['q'])} for c in r['in']], [{'id': c['id'], 'q': int(c['q'])} for c in r['out']])
    legacy = [k for k in legacy if k != own]
    if legacy:
        out['legacy'] = legacy
    return out


def content_hash(recipes, potions, aliases):
    body = json.dumps({'recipes': recipes, 'potions': potions, 'aliases': aliases}, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(body.encode('utf8')).hexdigest()[:16]


def dump(cat):
    """Stable, diff-friendly JSON: one recipe per line."""
    head = OrderedDict((k, v) for k, v in cat.items() if k not in ('potions', 'recipes', 'aliases'))
    lines = ['{']
    for k, v in head.items():
        lines.append(f'  {json.dumps(k)}: {json.dumps(v, ensure_ascii=False)},')
    lines.append(f'  "aliases": {json.dumps(cat["aliases"], ensure_ascii=False, sort_keys=True)},')
    lines.append('  "potions": [')
    lines.append(',\n'.join('    ' + json.dumps(p, ensure_ascii=False, separators=(',', ':')) for p in cat['potions']))
    lines.append('  ],')
    lines.append('  "recipes": [')
    lines.append(',\n'.join('    ' + json.dumps(r, ensure_ascii=False, separators=(',', ':')) for r in cat['recipes']))
    lines.append('  ]')
    lines.append('}')
    return '\n'.join(lines) + '\n'


def check_names(curated, mapping_path, problems):
    m = {x['id']: x['name'] for x in load_json(mapping_path)}
    for c in curated['recipes']:
        for x in c['in'] + c['out']:
            if x['id'] == COINS:
                continue
            if x['id'] not in m:
                problems.append(f'WARN curated {c["name"]}: item {x["id"]} not in the wiki mapping')
            elif x.get('name') and m[x['id']] != x['name']:
                problems.append(f'ERROR curated {c["name"]}: item {x["id"]} is {m[x["id"]]!r}, not {x["name"]!r}')


def build(args, root=ROOT):
    upstream = load_json(os.path.join(root, 'recipes.json'))
    potions_raw = load_json(os.path.join(root, 'potions.json'))
    curated = load_json(os.path.join(root, CURATED_FILE))
    out = os.path.join(root, OUT_FILE)
    problems = []
    if args.mapping:
        check_names(curated, args.mapping, problems)

    potions = [OrderedDict([('name', g['name']), ('doses', [OrderedDict([('id', d['id']), ('dose', d['dose'])])
                                                           for d in sorted(g['doses'], key=lambda d: d['dose'])])])
               for g in potions_raw]
    dose_ids = {d['id'] for g in potions for d in g['doses']}

    recipes = [r for r in (normalise_upstream(r, dose_ids, problems) for r in upstream) if r]
    dropped = {d['id'] if isinstance(d, dict) else d for d in curated.get('drop', [])}
    recipes = [r for r in recipes if r['id'] not in dropped]
    generated = decants(potions) + potion_chains(recipes, potions) + divine(potions, curated.get('divine', {}))
    for c in curated['recipes']:
        problems.extend(curated_problems(c))
    if any(p.startswith('ERROR') for p in problems):
        return None, problems
    cur = [curated_recipe(c) for c in curated['recipes']]

    by_id = defaultdict(list)
    order = []
    for r in recipes + generated + cur:
        if r['id'] not in by_id:
            order.append(r['id'])
        by_id[r['id']].append(r)
    final = []
    for rid in order:
        keep = resolve_collisions(by_id[rid], problems)
        if keep:
            final.append(finalise(keep))
    final.sort(key=lambda r: (r['family'], r['name'], r['id']))

    aliases = OrderedDict(sorted(curated.get('aliases', {}).items()))
    ids = {r['id'] for r in final}
    for old, new in aliases.items():
        if new is not None and new not in ids:
            problems.append(f'ERROR alias {old} -> {new}: target not in the catalog')

    previous = load_json(out) if os.path.exists(out) else None
    # the published catalog (--baseline / --baseline-ref, CI passes the target branch's): ids and aliases are checked
    # against it too, so a branch built on an older catalog can't drop what was published since
    published = load_baseline(args, root, problems)
    for label, ref in (('committed', previous), ('published', published)):
        if not ref:
            continue
        gone = {r['id'] for r in ref['recipes']} - ids - set(aliases)
        if gone and not args.allow_removals:
            problems.append(f'ERROR ids of the {label} catalog removed without an alias in curated.json: ' +
                            ', '.join(sorted(gone)[:20]) + (f' (+{len(gone) - 20})' if len(gone) > 20 else ''))
        for old in ref.get('aliases', {}):
            # an id back in the catalog resolves by itself: its alias may go (a retired id's alias never does)
            if old not in aliases and old not in ids:
                problems.append(f'ERROR alias {old} of the {label} catalog was dropped from curated.json '
                                f'(aliases are permanent)')
    for old in aliases:
        if old in ids:
            problems.append(f'ERROR alias {old} names a recipe that is in the catalog: remove the alias')

    h = content_hash(final, potions, aliases)
    # unchanged content keeps its version; changed content goes above both the committed and the published version
    # (a branch built on an older catalog, or a revert, must never publish a version plugins already passed)
    if published and published.get('hash') == h:
        version, built = published['version'], published['builtAt']
    elif previous and previous.get('hash') == h and (not published or previous['version'] > published['version']):
        version, built = previous['version'], previous['builtAt']
    else:
        version = max([c['version'] for c in (previous, published) if c] or [0]) + 1
        built = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    problems.extend(direction_warnings(final, {r['id'] for r in cur}))
    families = defaultdict(int)
    for r in final:
        families[r['family']] += 1
    cat = OrderedDict()
    cat['format'] = FORMAT
    cat['game'] = GAME
    cat['version'] = version
    cat['builtAt'] = built
    cat['hash'] = h
    cat['sources'] = source_ids(root)
    cat['counts'] = OrderedDict(sorted(families.items()))
    cat['aliases'] = aliases
    cat['potions'] = potions
    cat['recipes'] = final
    return cat, problems


def direction_warnings(final, curated_ids=frozenset()):
    """Upstream take-apart recipes that look reversed (review of v2.0: "Creating Arcane sigil" from the shield).

    A dismantle/set recipe A -> outputs is suspicious when some recipe assembles A from those outputs plus other items
    that the take-apart doesn't give back, and no other take-apart of that kind exists for the same family of items:
    the game usually doesn't allow it (an attached sigil, a used-up ornament kit). Each one must be checked by hand and
    either kept (it is real: cleaning a poisoned weapon) or listed in curated.json "drop". Warnings only. Curated
    recipes were checked by hand and are never flagged: Abbot Langley really does remove a sigil from its shield (the
    blessed spirit shield is destroyed), so "Creating Arcane sigil" (shield -> sigil) is real although the assembly uses more.
    """
    out = []
    makers = defaultdict(list)
    for r in final:
        for o in r['out']:
            makers[o['id']].append(r)
    for r in final:
        if r['family'] not in ('dismantle', 'set') or len(r['in']) != 1 or r['id'] in curated_ids:
            continue
        whole = r['in'][0]['id']
        parts = {o['id'] for o in r['out']}
        for m in makers[whole]:
            if m is r or m['family'] in ('dismantle', 'set', 'decant'):
                continue
            used = {c['id'] for c in m['in'] if c['id'] != COINS}
            if parts < used:
                out.append(f'REVIEW {r["id"]} ({r["name"]}) gives back only {sorted(parts)} of what {m["id"]} uses '
                           f'{sorted(used)}: real, or a reversed upstream recipe?')
                break
    return out


def load_baseline(args, root, problems):
    if args.baseline:
        return load_json(args.baseline)
    if not args.baseline_ref:
        return None
    try:
        text = subprocess.run(['git', 'show', f'{args.baseline_ref}:{OUT_FILE}'], cwd=root, check=True,
                              capture_output=True).stdout.decode('utf8')
    except subprocess.CalledProcessError as e:
        problems.append(f'no {OUT_FILE} at {args.baseline_ref} ({e.stderr.decode("utf8", "replace").strip()}): '
                        f'no published catalog to compare with')
        return None
    return json.loads(text)


def git_blob_id(path):
    """The git blob id of a file as committed (LF line endings, see .gitattributes), like `git hash-object`."""
    with open(path, 'rb') as f:
        data = f.read().replace(b'\r\n', b'\n')
    return hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()


def source_ids(root):
    """Which osrs-datasets inputs built the catalog: "osrs-datasets/<file>@<git blob id, 12 chars>".

    A commit sha can't be used: the catalog is committed together with its sources, so the commit that holds them
    doesn't exist yet when the builder runs (and a squash merge would change it). Blob ids are stable across merges and
    lead to the commits: `git log --all --find-object=<id>`.
    """
    return [f'osrs-datasets/{name}@{git_blob_id(os.path.join(root, name))[:12]}'
            for name in UPSTREAM_FILES + (CURATED_FILE,)]


def main(argv=None, root=ROOT):
    ap = argparse.ArgumentParser()
    ap.add_argument('--mapping', help='wiki /mapping JSON, to check curated item names')
    ap.add_argument('--allow-removals', action='store_true')
    ap.add_argument('--check', action='store_true', help='fail if the committed catalog is stale')
    ap.add_argument('--baseline', help='the published catalog.json, to check ids, aliases and version against')
    ap.add_argument('--baseline-ref', help='git ref of the published catalog (e.g. origin/master), instead of --baseline')
    args = ap.parse_args(argv)
    out = os.path.join(root, OUT_FILE)
    cat, problems = build(args, root)
    for p in problems:
        print(p, file=sys.stderr)
    if any(p.startswith('ERROR') for p in problems):
        sys.exit(2)
    text = dump(cat)
    if args.check:
        cur = ''
        if os.path.exists(out):
            with open(out, encoding='utf8') as f:
                cur = f.read()
        if cur != text:
            print('catalog.json is stale: run python build_catalog.py and commit catalog.json', file=sys.stderr)
            sys.exit(1)
        print('catalog.json is up to date')
        return
    tmp = out + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf8', newline='\n') as f:
            f.write(text)
        os.replace(tmp, out)  # the old catalog stays until the new one is complete
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    print(f'wrote {OUT_FILE}: version {cat["version"]}, {len(cat["recipes"])} recipes, '
          f'{len(cat["potions"])} potion groups, families {dict(cat["counts"])}')


if __name__ == '__main__':
    main()
