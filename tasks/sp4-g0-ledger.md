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
- Task 1: implemented (`53ad8bd..HEAD`, awaiting review) · `test_font_registry.py` 5/5 passed; deterministik 2× identik; 7 `.ttf` lama dihapus, 15 `.ttf` baru + 9 lisensi + `fonts.json`.
- Task 2: pending
- Task 3: pending
- Task 4: pending
- Task 5: pending
- Task 6: pending
