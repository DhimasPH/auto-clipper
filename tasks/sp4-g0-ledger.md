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
- Task 5: **Approved** (`812f38b..20ac8e0`, reviewer `8d569c50`) · `test_subtitle_render.py` 16/16 passed (+2 karaoke zoom tests), Vitest 553 passed (82 file). Catatan perilaku: konfigurasi tersimpan tidak dimigrasi otomatis (pengguna tekan Podcast lagi atau nyalakan "Efek membesar"). Minor (deferred): tes tombol preset Podcast langsung pada DOM `<SubtitleConfigControls />` di `SubtitleConfigControls.test.tsx`.
- Task 6: **Approved** (`20ac8e0..85df932`, tercakup di whole-G0 review `b521dfc3`) · `.agents/AGENTS.md` (D.13, G.6, bagian 3), `CHANGELOG.md` (`## Belum dirilis`), verifikasi penuh, dan cek browser Edge headless.

## Rulings
- **Label saklar zoom di `CHANGELOG.md`**: Plan menulis `"Efek membesar"`, sedangkan label nyata di `src/locales/id.json:311` (`subtitle_custom.animation_pop`) adalah `"Kata membesar sesaat"`. CHANGELOG memakai label nyata di UI agar pengguna menemukannya langsung; rencana tidak diubah.

## Verifikasi penuh & cek browser (Task 6)
- `pytest backend/tests` (dengan `NO_PROXY=127.0.0.1,localhost`): **1173 passed, 7 skipped**.
- `npx vitest run` (dari `C:\Users\dhima\projects\auto-clipper`): **553 passed** (82 file).
- `npx oxlint src`: **0 error** (19 warning lama).
- `npm run build` & `npm run build:cloud`: sukses (`dist/assets` memuat 15 `.ttf`).
- `npm audit --omit=dev`: **0 kerentanan**.
- `docs/panduan-penggunaan-awam.md`: `git grep` 0 rujukan nama font (tidak diubah).
- Browser (Edge headless lewat CDP pada `backend.main --web` + `dist/`, lebar 360×800, 768×1024, 1280×800, tema gelap & terang):
  - Preset **Podcast** mengaktifkan `.animate-karaoke-pop` (`animationName: karaoke-pop`) dan saklar `"Kata membesar sesaat"` (`aria-checked="true"`).
  - Seluruh 9 tombol font tampil sesuai urutan registri dengan `fontFamily` `"AC <keluarga>"` dan seluruh 15 wajah font berstatus `loaded` di `document.fonts`.
  - Memilih **Anton** menyembunyikan pilihan ketebalan (`-weight`), menampilkan `"Huruf ini hanya punya satu ketebalan."`, dan mengganti font pratinjau ke `"AC Anton"`.
  - 0 scroll ke samping (`scrollWidth <= innerWidth`), seluruh tombol terlihat ≥ 44 px, 0 console error, 0 uncaught exception.

## Daftar cek untuk pemilik (tidak bisa diverifikasi di mesin ini)
1. **Colab**: jalankan notebook dengan `BRANCH = fix/g0-subtitle-fonts`, buat satu klip dengan font bawaan dan satu dengan Montserrat tebal; huruf di hasil sama dengan pratinjau.
2. **Desktop (installer dari CI PR)**: klip dengan Bebas Neue dan Poppins tebal tampil dengan huruf itu di komputer yang tidak memasang font tersebut.
3. **Auto Clipper Web (zip dari CI PR)**: sama seperti nomor 2.

## Whole-G0 review
- **Approved** (`53ad8bd..85df932`, reviewer `b521dfc3`): 0 Critical, 0 Important. Minor (deferred): unit test `ass_fontsdir_value()` untuk spasi/tanda kutip, `encoding="utf-8"` & `returncode == 0` di `test_font_render.py`, normalisasi nilai `font_weight` selain `"bold"`/`"normal"` di `crop_utils.py`, pembersihan lisensi yatim di `build_fonts.py` + asersi `reg["source"]` di `test_font_registry.py`, dan klik DOM tombol preset Podcast di `SubtitleConfigControls.test.tsx`.
