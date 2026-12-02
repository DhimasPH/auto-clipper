# SDD ledger — plan: docs/superpowers/plans/2026-11-27-sp4-g0-fonts.md

> Ledger resmi SP4 G0 (Perbaikan font dan efek subtitle). Diperbarui setelah setiap task, fix round, dan keputusan.

Spec: docs/superpowers/specs/2026-11-27-sp4-studio-motion-design.md (bagian 5: G0)
Plan: docs/superpowers/plans/2026-11-27-sp4-g0-fonts.md (6 task)
Branch: fix/g0-subtitle-fonts dari docs/sp4-studio-motion-spec (`53ad8bd`). Jangan push, merge, atau membuka PR kecuali pemilik meminta.

## Baseline
BASE: `53ad8bd`
- pytest: 1143 passed, 7 skipped (dengan `NO_PROXY=127.0.0.1,localhost` karena env sandbox menyetel `HTTP_PROXY`/`HTTPS_PROXY`; tanpa `NO_PROXY` satu tes `test_web_mode.py` gagal 1142/1/7)
- Vitest: 542 passed (80 file)

## Tasks
- Task 1: **Approved** (`53ad8bd..d59b1c2`, reviewer `09ab5194`) · `test_font_registry.py` 5/5 passed; deterministik 2× identik; 7 `.ttf` lama dihapus, 15 `.ttf` baru + 9 lisensi + `fonts.json`. Minor (deferred): `reg["source"]` assertion di `test_font_registry.py`, orphan license check & cleanup di `build_fonts.py`, `TTFont` context manager / hapus-setelah-fetch di `build_fonts.py`.
- Task 2: **Approved** (`d59b1c2..7a4f8f1`, reviewer `2d7d9859`) · `pytest` 1153 passed, 7 skipped (+5 di `test_font_registry.py`; `test_startup_lazy.py` 0 modul berat). Minor (deferred): unit test langsung `ass_fontsdir_value()`, letak import tengah file di `test_font_registry.py`, case-folding/clamping `font_weight` di `normalize_subtitle_config`.
- Task 3: **Approved** (`7a4f8f1..b29af6f`, reviewer `1fa35642`) · `test_font_render.py` 17/17 + `test_font_registry.py` 11/11 passed; penuh `pytest` 1171 passed, 7 skipped. Temuan nyata: `ass_fontsdir_value()` dengan `\\\\:` gagal di FFmpeg Windows saat berada di dalam `fontsdir='...'`; diperbaiki ke `\:` dan `'\\\''`. Minor (deferred): uji path bertanda kutip/spasi untuk `ass_fontsdir_value()`, `encoding="utf-8"` & `returncode == 0` di `test_font_render.py`.
- Task 4: **Approved** (`b29af6f..812f38b`, reviewer `00e56d90`) · Vitest 552 passed (82 file), `oxlint` 0 error (19 warning lama), `npm run build` & `build:cloud` OK, `dist/assets` 15 `.ttf`. Minor (deferred): runtime guard pada `FILE_URLS` di `src/lib/fonts.ts` (sudah dijaga `fonts.test.ts`).
- Task 5: implemented (`812f38b..HEAD`, awaiting review) · `test_subtitle_render.py` 16/16 passed (+2 karaoke zoom tests), Vitest 553 passed (82 file). Catatan perilaku: konfigurasi tersimpan tidak dimigrasi otomatis (pengguna tekan Podcast lagi atau nyalakan "Efek membesar").
- Task 6: pending
