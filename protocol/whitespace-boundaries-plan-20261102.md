# Whitespace token boundaries

- [x] Inspect installed2.8.18 and preserve its existing source changes.
- [x] Confirm AUTO retains the complete token; identify manual native-word truncation.
- [x] Combined design/coverage review of exact native whitespace-boundary proof.
- [x] Record causal GTK/Chromium counterexamples.
- [x] Replace punctuation-prefix exceptions with bounded full-token selection.
- [x] Validate punctuation, hyphens, untracked prefixes, whitespace, limits and recovery.
- [x] Run affected static/sanitizer checks and one final integrated review.
- [x] Package and install a recoverable Punto-only update; accept on owned host scratch.

Manual Pause and Ctrl+Pause use the complete token before the caret, bounded
by whitespace or the beginning of the editor. Internal punctuation and hyphens
do not create an earlier stopping point. Existing trailing separators are retained;
sentence punctuation is not treated as an NLP boundary without whitespace.

The existing native selection path supplies independent child/range/SHA proof.
Each additional step must be one adjacent character, with a fresh PRIMARY
generation, stable owner/connection and original end offset. A known whitespace
prefix may be trimmed only to its recorded native boundary. Replay remains
limited to128 characters and the existing hard deadline. Unsupported grapheme
movement, unavailable/stale range or excessive input refuses without text mutation.
No new helper method, GNOME payload, dependency, C2C or desktop restart.

Baseline source: `feat/punto-key-levels-20261101`, HEAD `a23caffe` plus verified
dirty2.8.18 changes. Current branch: `fix/punto-whitespace-boundaries-20261102`.
Task logs/baseline hashes: `../token-boundaries-20261102/`.

## Source acceptance

| Gate | Result | Log |
| --- | --- | --- |
| Installed2.8.18 counterexamples | Expected failures; only suffix converted | `red-{gtk,chromium}.log` |
| Release GTK/VTE | 18/18 PASS,53.263s | `final-release-gtk.log` |
| Deterministic late-reply fixtures, Release | 2/2 PASS,3.325s | `release-timeout-direct.log` |
| ASan/LSan/UBSan GTK/VTE, isolated consumer | 18/18 PASS,51.753s | `final-asan-serial-gtk.log` |
| Release Chromium | 6/6 PASS,14.799s | `release-chromium-direct.log` |
| ASan/LSan/UBSan Chromium | 6/6 PASS,18.718s | `asan-chromium.log` |
| Independent integrated source review | PASS, including sticky foreign cleanup | Agent `token_range_review` |
| Repository CI clang-tidy, format, py_compile, diff-check | PASS | `tidy-final.log` |

Sanitizers: `ASAN_OPTIONS=detect_leaks=1:halt_on_error=1`,
`UBSAN_OPTIONS=halt_on_error=1:print_stacktrace=1`. No skips or sanitizer errors
in the accepted runs. Earlier failing outputs are retained, not relabeled.
The source/test fingerprints are in `current-evidence.json`.

The first15-test Release run found a late-foreign cleanup bypass and an old
test policy that required refusing native text after a stale punctuation hint.
The bypass is fixed before fallback cleanup. The obsolete policy test now
requires conversion of the complete independently proven native token.
Two old timeout tests used an absolute450ms publication delay; they now gate
late delivery on observed operation completion, retaining all refusal/recovery
assertions and the original >=300ms timeout check. Product timeouts are unchanged.

Concurrent instrumented consumers initially hit transport-budget refusals;
the isolated native key-level test passed28 physical subcases, and the final
isolated18-test ASan run passed. A separate zero-test Xvfb setup failure is kept
in `release-timeout.log`; it is not acceptance evidence.

The unchanged2.8.18 analysis/key-rendering owners, dependency set and unit source
retain their992-state oracle and shared-contract evidence. The current task
changes only the native manual range owner; it does not broaden AUTO dictionaries
or N-gram acceptance. Terminal handling, selection hotkeys and GNOME wire remain.

## Rejected first installed candidate

- DEB2.8.19 SHA256
  `c3b4f7047bcb507e3752bad1204889f9fe10c98fda810ea2b10667d87a1f9124`.
  Lifecycle107/107 PASS; only four existing lintian warnings remain.
- Recovery packet `/var/lib/punto-token-boundaries-update-20261102-2819`
  contains exact2.8.18 rollback, fresh quiescent config/learning backup and
  transaction receipt0. All23 installed immutable paths and four mutable files
  are verified. Three existing exclusions remain; no reset or test learning.
  GNOME/IBus/GDM PID/start identities and GNOME/protocol bytes are unchanged.
- Installed primary1477250/start865987/stdin`pipe:[6394171]`, daemon SHA256
  `272d59da10c0e8b6f601cb5079827c71e0c6c0269e37359653016c0e10341649`.
  Ready/on. Host compound conversion, reverse Pause, repeat Pause and next
  RU glyph passed through this exact daemon/uinput (`host-settled.log`).
- Earlier host scenarios were refused before mutation because the pointer
  moved (`context_result=6`, PointerChanged). This guard is unchanged. Failed
  outputs `deploy-token-boundaries-2819/host{,-settled}.log` are retained;
  a quiet-input window is requested before completing the host checklist.
- Task runtime delta relative to2.8.18: one existing file, +88/-88 lines;
  zero runtime files added or removed. Source revision and fingerprints are
  recorded in `current-evidence.json`. No GitHub push/release in this task.

## Quiet host acceptance and rollback

The quiet-input run then exposed `PartialFailure` during `replacement_replay`
(`host-quiet-final.log`). This is a real rejected candidate, not PointerChanged.
The exact failure cause was not available in the original replay diagnostic.
The sealed previous2.8.18 package was restored; `rollback.result=0`, ready/on,
three exclusions and config preserved. The c3b4 package is archived under
`rejected-c3b4f704/`; the first source archive and installed receipt are historical.

- [x] Add a slow native-read regression; rejected source reads one intermediate
      exact PRIMARY snapshot three times instead of once (causal RED).
- [x] Carry exact native proof within one PRIMARY observation only; retain fresh
      post-layout/source and per-stroke child/context guards.
- [x] Reserve planning/replay/cleanup time before text mutation without increasing
      the existing3.5s hard deadline; repeat affected native/sanitizer proof.
- [x] Prepare a separate recoverable r2 candidate and complete owned host proof.

X11 key replay is not an atomic editor transaction. Failures after queued writes
remain PartialFailure; no deadline reserve is claimed to guarantee completion
under arbitrary editor stalls or external input.

## r2 source gate

Release GTK19/19 PASS38.080s and isolated ASan/LSan/UBSan GTK19/19
PASS40.669s, including the new15ms native-provider regression. Its causal
RED was3reads of one intermediate snapshot; GREEN requires1read and complete
conversion. Source review by `token_range_review` PASS: proof is sample-local,
reserves precede mutation, per-stroke child/context and foreign cleanup remain.
This fixes measured duplicate reads; the rejected host failure is not relabeled.

Release Chromium6/6 PASS12.972s; sanitizer Chromium6/6 PASS13.664s.
CI clang-tidy, format, Python compilation and diff-check pass. r2 package lifecycle
107/107 PASS; lintian has only the four prior warnings. r2 DEB SHA256:
`9cb710c9fd1c6d74a022899d180d3252dcb03082a81ed8aa809d1e23eef02806`.

Installed r2 transaction0 and all23 immutable paths are verified against its
separate recovery packet `/var/lib/punto-token-boundaries-update-20261102-2819-r2`.
Ready/on primary2756084/start1387461/stdin`pipe:[8845087]`, daemon SHA256
`d8a2f9811d882419ad210525865ec398e253c525b0cdd0bbdb50414e11f2607e`.
Config/learning bytes, metadata and three exclusions are preserved;
GNOME/IBus/GDM identities unchanged. Host acceptance awaits quiet input.

## Final installed acceptance

`deploy-token-boundaries-2819-r2/host-actual.log` PASS through the exact pinned
installed daemon/uinput and real GTK scratch: complete typed compound, repeated
Pause both directions, native prefix plus tracked suffix, dot/semicolon, case,
mid-caret suffix preservation, NBSP/trailing spaces and next glyph. All modifiers
released and CLIPBOARD representations retained. Nonportable clipboard formats
were preserved; their paste compatibility is outside this task's host proof.

The initial r2 host launcher incorrectly required exported GDK_BACKEND and failed
before input. The launcher now explicitly selects x11 from the verified local
bridge DISPLAY/XAUTHORITY; product code and guards were unchanged. Subsequent
host run completed successfully. GNOME Shell/IBus/GDM were not restarted.

Post-host package/payload/config/learning/desktop readback PASS; same primary
PID/start/ELF/pipe survived, ready/on, three exclusions. First c3b4 candidate
remains rejected and archived. Final r2 evidence/source archive is separate.
Runtime delta from preserved2.8.18: one existing file,+135/-96 lines, zero new
runtime files/dependencies/protocol operations. No GitHub publication this task.
