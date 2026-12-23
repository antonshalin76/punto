# RU/EN key levels

- [x] Pin current2.8.17 source, isolate old dirty checkout and inspect all mapping callers.
- [x] Independent design/coverage review: preserve physical Shift, use bounded XKB,
  admit raw hints only for a complete matching current-word source.
- [x] Capture native RED for shifted punctuation, Caps-dependent letters and keypad aliases.
- [x] Convert through actual source/target key types; retain Caps/Num locks and map identity.
- [x] Keep main digits and keypad digits/operators/decimal distinct; navigation clears history.
- [x] Exercise finite XKB state oracle and real private GTK/Chromium correction/recovery.
- [x] Run affected sanitizers/static checks and final integrated review.
- [x] Prepare the package and verify a recoverable Punto-only host update.

Evidence (all paths relative to this checkout's parent):

| Gate | Result | Log |
| --- | --- | --- |
| Baseline native counterexamples | Expected failures, Caps and punctuation | `key-levels-20261101-red-native-verified.log` |
| Finite independent libxkbcommon oracle | 992 states, PASS | `key-levels-20261101-unit.log` |
| Integrated Release build | PASS, no warnings | `key-levels-20261101-build-integrated.log` |
| New GTK scenarios | 12 PASS, including 28 physical-key subcases | `key-levels-20261101-gtk-final.log` |
| New Chromium scenarios | 3 PASS | `key-levels-20261101-chromium-final.log` |
| Existing safety/hotkey/terminal scenarios | 17 PASS | `key-levels-20261101-safety.log` |

The first integrated GTK run found dormant XKB selectors on top-row symbols
and keypad divide. `key-levels-20261101-gtk-green.log` retains all five failures.
The final run proves the corrected behavior; mandatory control-key restrictions
and exact keyboard-map identity checks are retained. No test expects target text
from Punto's own conversion table: native cases use the private XKB fixture.

Contract: changing layout preserves the physical key and Shift under the current
locks. Thus RU comma-key states with Caps off are `б/Б`→`,/<`; with Caps on
they are `Б/б`→`,/<`. The top row and keypad use their own key types. NumLock-off
or Shift+NumLock keypad navigation is not buffered as text on the default PC map.
Existing numeric-word AUTO bypass remains unchanged.

Current-word physical hints must reproduce the complete native source, not merely
a suffix. Arbitrary selected text has no hardware provenance; it uses canonical
main-keyboard mapping under current locks. Letter content selects direction;
punctuation/digit-only text uses the current group. No generic keyboard framework,
new dependency, C2C, editor extension or GNOME/IBus/GDM restart is introduced.
Unsupported/nontext levels fail before mutation; clipboard/range/deadline guards stay.

Final-review scope also includes locale-specific keypad decimal, externally
changed locks while a manual observation is pending, repeated terminal Pause,
and mixed EN/RU selections. A strict terminal raw-source check refuses a
history/keymap mismatch rather than guessing. A successful Punto group change
does not invalidate otherwise verified physical history. Selection conversion
inverts both letter groups; the preferred group only disambiguates shared glyphs.

Review counterexamples are retained in `key-levels-20261101-review-red.log`
and `key-levels-20261101-mixed{,-chromium}-red.log`. The first final aggregate
(`accepted-{release,asan}-gtk.log`) caught a repeated-terminal-Pause regression;
its failed output is retained. The correction removes only the overly strict
captured-group equality; context, locks, NumLock mask and complete actual-XKB
raw-source checks remain required. Source review accepted this final boundary.

## Final acceptance

- Final Release and ASan/LSan/UBSan: GTK/VTE **34/34** (36.272/38.613s),
  Chromium **4/4** (9.551/9.334s), zero skips and no sanitizer diagnostics.
  Logs: `key-levels-20261101-terminal-{release,asan}-gtk.log`,
  `key-levels-20261101-delivery-{release,asan}-chromium.log`.
- Shared contracts **8/8** and sanitizer unit **1/1** passed. The finite oracle
  covers **992 states** (62 keys × two groups × Shift × Caps × Num) using
  libxkbcommon1.6.0, without a new dependency or randomized framework.
- Independent source review PASS. Final affected-owner clang-tidy PASS using
  repository CI checks; clang-format, py_compile and diff-check PASS.
  Source/test/binary fingerprints and exact selectors are retained in
  `key-levels-20261101-evidence.json` and `key-levels-selectors.json`.
- Final package **2.8.18** SHA256
  `c4e583237387cdb1f447d8a696cc050057e00b330c37b77cec61ccaa3142b59f`.
  Existing lifecycle-only contract **107 checks, 0 failures** against this DEB.
  Lintian reports only the four existing manual-page/changelog warnings.
  The overbroad full packaging contract was stopped (exit143); its partial
  `package-contract.log` is retained and is not represented as a completed gate.
- Root recovery packet `/var/lib/punto-key-levels-update-20261101-2818` holds
  the exact2.8.17 rollback archive and a fresh quiescent backup of four mutable
  config/learning files. Transaction receipt0; all23 immutable payload paths,
  config bytes/metadata/ACL/xattrs and unchanged GNOME/protocol payload verified.
  No GNOME Shell, IBus, GDM or session restart. Only Punto components updated.
- Installed primary938749/start28278745/stdin`pipe:[149772443]`, daemon SHA256
  `4113c761aadbfd235705ec1290b1f993f5913095e04048d8e5fdf45ba0fdcb18`.
  Typed readiness ready/on. All **three** existing user exclusions preserved;
  no reset or test learning was performed. Desktop PID/start identities match
  the fresh pre-update snapshot.
- Installed owned GTK acceptance: four RU comma/Caps/Shift combinations,
  keypad decimal, keypad divide with/without Shift, main slash with Shift,
  selected RU punctuation, next glyphs, locks and clipboard PASS.
  Log `deploy-key-levels-2818/host-final.log`; initial no-DISPLAY fixture failure
  is retained separately in `host.log`. The corrected launcher takes only
  DISPLAY/XAUTHORITY/GDK_BACKEND from the verified running user bridge.
  Nonportable host clipboard targets were preserved; portable-paste coverage
  is supplied by isolated tests, not claimed for this host smoke.

No GitHub release or push was performed for this task. Source changes remain
on `feat/punto-key-levels-20261101`; the old dirty checkout is untouched.
Runtime surface: seven existing files, +339/-77 lines; zero runtime files added
or removed. Growth implements the requested key levels and provenance checks;
no new generic parser, scheduler, framework or external dependency was added.
Arbitrary selections use canonical main-keyboard origin; extended AltGr/Compose,
non-PC keypad variants and Wayland behavior are not newly claimed.

Base `a23caffe6b079db3da5a282758ccdd429623e207`, branch
`feat/punto-key-levels-20261101`. Repowise ensure is ready for this exact checkout
(218 vectors); MCP risk lookup needs catalog reload, so live source/AST is used.
