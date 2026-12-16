# osrs-datasets

Data files used by Flipping Utilities. For the full parsed game data, have a look at
https://github.com/Flipping-Utilities/parsed-osrs instead.

| file | what |
|---|---|
| `recipes.json` | upstream recipes (from parsed-osrs, refreshed with `update.ts`) |
| `potions.json` | potion dose groups |
| `curated.json` | owner-curated recipes and fixes on top of `recipes.json` |
| `catalog.json` | **the recipe catalog**, built from the three files above by `build_catalog.py` |

## Recipe catalog

`catalog.json` is the recipe catalog of the Flipping Utilities RuneLite plugin (2.0). The plugin downloads it from

```
https://raw.githubusercontent.com/Flipping-Utilities/osrs-datasets/master/catalog.json
```

at most every 6 hours (conditional request, ETag), and ships a copy compiled in as the first-run / offline fallback.
**Merging to `master` publishes it**: plugins pick it up within about 6 hours (GitHub raw caches for 5 minutes).

Format, ids and how the plugin validates the file: see the plugin's
[`docs/v2/recipes.md`](https://github.com/Flipping-Utilities/rl-plugin/blob/v2/main/docs/v2/recipes.md).
In short:

- Recipe ids come from the item sets, not the quantities (`r:<sorted input ids>><sorted output ids>`, e.g.
  `r:1734.1745>1135`), so fixing an amount keeps the id and users' recorded recipe flips keep pointing at it.
- `version` goes up by one whenever the content (`hash`) changes. The plugin never replaces a catalog with a lower
  version, so never edit `version` by hand.
- `sources` names the git blob ids of `recipes.json`, `potions.json` and `curated.json` that built it
  (`git log --all --find-object=<id>` finds the commits).

### Refreshing the upstream data

1. `node --experimental-strip-types update.ts` writes `newRecipes.json` (old + brand-new recipes) and `brandnew.json`
   (only the new ones, for review). It reads parsed-osrs on GitHub.
2. Only when the script finished without an error (it can fail after writing `brandnew.json`, leaving an older
   `newRecipes.json` behind): review `brandnew.json`, then replace `recipes.json` with `newRecipes.json`.
3. Edit `potions.json` by hand when a potion is added.
4. Rebuild (below).

### Editing curated.json

- `recipes`: curated recipes. A curated recipe **replaces** every upstream recipe with the same id (same input and
  output item sets). Quantities may be integers, decimals or `"a/b"` strings. Fields: `name`, `family`, `in`, `out`
  (`{id, q, name?, byproduct?}`), optional `id`, `flexible`, `note`. Item `name`s are documentation; `--mapping` checks them.
- `drop`: upstream recipe ids to leave out (e.g. a reversed take-apart).
- `aliases`: `{"old id": "new id" | null}` for every id that leaves the catalog. **Aliases are permanent**: never
  remove one (unless its id is back in the catalog, then it must go).
- `divine`: divine potion group -> base potion group, for the generated divine potion recipes.

### Building

```sh
git fetch origin
python build_catalog.py --baseline-ref origin/master [--mapping mapping.json] [--allow-removals] [--check]
python -m unittest -v test_build_catalog
```

Python 3 stdlib only. `--baseline-ref` (or `--baseline <file>`) names the published catalog: ids and aliases are
checked against it as well as against the committed `catalog.json`, and a content change always gets a version above
both. CI passes the PR's target branch. `--mapping` takes a wiki `/mapping` JSON to check the item names in
`curated.json`.

What the builder does on top of `recipes.json`:

| issue | fix |
|---|---|
| #35 | thread counts 1/5 per craft |
| #43 | potions from the unfinished potion and from the herb (3- and 4-dose, with vials), generated for every potion |
| #70 | fish-offcut recipes mark the other outputs as by-products |
| #80 | coins allowed as an input or an output (a row with coins on both sides is skipped, like any item on both sides) |
| — | elemental runes dropped only from spell recipes; zero-quantity components dropped; rows with no component left or an item on both sides skipped (listed on stderr) |

Generated: decants for every ordered dose pair, potion chains, divine potions. Recipes with the same item sets collapse
into one (curated wins, then the cheapest coin variant, then the smallest proportional variant; other ratios keep the
first and become `flexible` with a note).

It **fails** (exit 2, nothing written) when:

- an id of the committed or published catalog disappears without an alias in `curated.json` (unless
  `--allow-removals`, which CI never passes);
- an alias was dropped, points to an id that isn't in the catalog, or names an id that is still in the catalog;
- a curated recipe has a missing or non-positive quantity, a by-product input, or only by-product outputs;
- two curated recipes share an id.

It **warns** (`REVIEW ...`) about upstream take-apart recipes that look reversed: a `dismantle`/`set` recipe whose outputs
are only part of what another recipe uses to assemble its input (e.g. an attached sigil, a used-up ornament kit). Check
each one by hand: keep it when it's real, or add its id to `drop` (with an alias if it was already published).

### Publishing

1. Change `recipes.json` / `potions.json` / `curated.json`, run `python build_catalog.py --baseline-ref origin/master`,
   commit `catalog.json` with them.
2. Open a PR. CI (`.github/workflows/catalog.yml`) runs the tests and `build_catalog.py --check` against the target
   branch's catalog. It fails when the committed `catalog.json` is not what the sources produce, drops a published id
   or alias, or doesn't move the version above the published one. If `master` moved meanwhile, merge it and rebuild.
   To roll back, revert the inputs and rebuild: the old content comes back under a new, higher version.
3. Merge to `master`: that's the release. Plugins download it within about 6 hours.
4. The next plugin release compiles in the new copy: `./gradlew refreshRecipeCatalog` in the plugin repo.
