# ducks-devtools

Small, focused tools pulled out of the tooling behind **Ducks**, a community app
built with Flutter, React Native and Supabase. Each one exists because it caught
a real problem in production work, and each one is useful on its own.

| Tool | What it does | Needs |
|---|---|---|
| [`check-migration-filenames`](#check-migration-filenames) | New migrations use a UTC timestamp prefix and never collide | Python 3.10+, stdlib only |
| [`check-rls-initplan`](#check-rls-initplan) | RLS policies call `auth.uid()` through `(select …)` so Postgres evaluates it once per query | Python 3.10+, stdlib only |
| [`check-swallowed-errors`](#check-swallowed-errors) | New migrations do not hide failures in `EXCEPTION WHEN OTHERS` | Python 3.10+, stdlib only |
| [`lottie-downscale`](#lottie-downscale) | Shrinks the bitmaps embedded in a Lottie file to the size they are shown at | Python, numpy, Pillow |
| [`lottie-compare`](#lottie-compare) | Proves, pixel by pixel in Skottie, that a rewritten Lottie still draws the same | Node 20+, canvaskit-wasm |
| [`mobile-preview`](#mobile-preview) | PNG of an HTML mock at a real phone width (360 px), at 2× | Node 20+, Playwright |

## Install

```bash
pip install "git+https://github.com/Siieg-bit/ducks-devtools"            # the three migration lints
pip install "ducks-devtools[lottie] @ git+https://github.com/Siieg-bit/ducks-devtools"  # + lottie-downscale
```

For the Node tools: `cd js && npm install`.

## Migration lints (Supabase / Postgres)

The three lints read plain `.sql` migration files, so they run in pre-commit and
CI without a database. Defaults follow the Supabase CLI layout
(`supabase/migrations/`); pass `--dir` / `--migrations-dir` for anything else.
Every lint exits `0` when clean, `1` on a violation (one line per problem on
stderr) and `2` on a runtime error.

### pre-commit

```yaml
repos:
  - repo: https://github.com/Siieg-bit/ducks-devtools
    rev: v0.1.0
    hooks:
      - id: check-migration-filenames
      - id: check-rls-initplan
      - id: check-swallowed-errors
```

### CI (GitHub Actions)

```yaml
- run: pip install "git+https://github.com/Siieg-bit/ducks-devtools"
- run: check-migration-filenames --added-since origin/${{ github.base_ref }}
- run: check-rls-initplan --baseline .rls_initplan_baseline.json
- run: check-swallowed-errors --added-since origin/${{ github.base_ref }}
```

### check-migration-filenames

With several people or coding agents adding migrations in parallel, sequential
numbering (`0104_add_index.sql`) is a race: everyone writes `max + 1` and two of
them pick the same number. Timestamps (`20260731061500_add_index.sql`) cannot
collide because nobody has to read the directory to choose a name.

```bash
check-migration-filenames --suggest add_index   # prints the name to use (and its rollback/ twin)
check-migration-filenames --update-baseline     # once, when adopting: freezes existing files
check-migration-filenames --staged              # pre-commit
check-migration-filenames --added-since main    # CI: only files added by the branch
```

It checks that the name is `YYYYMMDDHHMMSS_snake_case.sql`, that the timestamp
is real, that the prefix is not used by any other file (legacy ones included),
and that optional rollback files in `rollback/` reuse their migration's prefix.
Existing files are frozen in a baseline: never rename a migration that shipped.

### check-rls-initplan

```sql
USING (user_id = auth.uid())             -- evaluated once per scanned row
USING (user_id = (select auth.uid()))    -- InitPlan: evaluated once per query
```

Bare `auth.uid()`, `auth.role()`, `auth.jwt()` or `auth.email()` inside a policy
makes Postgres call the function for every row it scans. Supabase's database
advisor reports this on a live project (`auth_rls_initplan`); this lint catches
it in the migration file, before it is applied.

It replays `CREATE POLICY`, `ALTER POLICY` (including `RENAME TO`) and
`DROP POLICY` across all migrations in file-name order and judges only the
**effective** definition of each policy. That matters because the usual way the
problem comes back is a later migration that drops and recreates a fixed policy
from an old copy. It accepts both `(select auth.uid())` and the form Postgres
renders back, `( SELECT auth.uid() AS uid)`.

```bash
check-rls-initplan                                       # supabase/migrations, schema public
check-rls-initplan --schema public --schema app          # more schemas
check-rls-initplan --emit-baseline .rls_initplan_baseline.json   # freeze today's violations
check-rls-initplan --baseline .rls_initplan_baseline.json        # fail only on new ones
```

### check-swallowed-errors

```sql
EXCEPTION WHEN OTHERS THEN
  RETURN NULL;   -- the failure is gone, and so is any way to know it happened
```

Every `WHEN ... OTHERS ... THEN` handler in a new migration (function bodies and
`DO` blocks) must re-raise (`RAISE;`, `RAISE EXCEPTION ...`), read the error
(`SQLERRM`, `SQLSTATE`, `GET STACKED DIAGNOSTICS`) to record it somewhere, or call
one of your logging functions (`--log-function log_failure`). `RAISE WARNING` /
`NOTICE` does not count: on most production settings nobody sees it. Catching an
exact condition (`WHEN unique_violation THEN`) is fine. To swallow on purpose,
add `-- swallow-ok: <reason>` in the handler.

```bash
check-swallowed-errors --staged
check-swallowed-errors --added-since main --log-function log_failure
check-swallowed-errors path/to/file.sql
```

Only new files are checked, and `rollback/` is skipped: a rollback restores the
old bytes on purpose, and old migrations are history.

## Lottie tools

### lottie-downscale

After Effects exports often embed artwork as bitmaps at the full composition
size. If your app never shows the animation larger than 300 px, a 1000 × 1000
bitmap is wasted download, decoded memory and texture sampling on every frame.

```bash
lottie-downscale in.json out.json --max-px 640 --report report.json
```

`--max-px` is the width of the whole composition at its largest use in your app,
in physical pixels. For each embedded image the tool finds the largest scale it
is drawn at (layer scale × parent chain × pre-compositions, at the worst
keyframe), resamples it to that size times a 1.5 margin (Lanczos in floating
point premultiplied alpha, so cut edges do not get light seams) and compensates
every layer that uses it (scale ÷ f, anchor × f), so the artwork stays where it
was in Flutter's `lottie`, Skottie and lottie-web. Lossless WebP stays lossless.

It leaves alone what it cannot rewrite safely: layers with masks, effects,
styles, skew, expressions, or that parent other layers. Unused assets are
dropped.

Why 1.5×: at exactly 1 texel per pixel the result is softer than the original,
because layers land on fractional positions and bilinear filtering mixes
neighbours. At 1.5× it measured closer to a supersampled reference than the
original itself.

### lottie-compare

```bash
cd js
echo "demo|original.json|out.json|200,300" > list.txt
node lottie-compare.mjs list.txt result.json
```

Renders both files with Skottie (the player behind react-native-skia) every 5th
frame and reports `psnr_db` (original × new) next to `psnr_ref_db`, the change
caused by shifting the original a quarter of a pixel. When `psnr_db` is above
the reference, the rewrite changes the frame less than a sub-pixel shift does.

## mobile-preview

```bash
cd js
node mobile-preview.mjs mock.html mock.png                 # 360 × 800 at 2× → 720 × 1600 PNG
node mobile-preview.mjs http://localhost:3000 home.png --width 390 --full-page
node mobile-preview.mjs mock.html mock.png --chrome        # use the installed Chrome
```

`chrome --headless --screenshot` on Windows will not go below about 500 px of
window width, so phone mocks come out too wide. Playwright sets the viewport for
real: the page sees `innerWidth === 360` and media queries behave like on a
phone. It waits for network idle and web fonts before the shot.

## Development

```bash
pip install -e ".[test]" && pytest -q
cd js && npm install && npx playwright install chromium && npm test
```

## License

[MIT](LICENSE)
