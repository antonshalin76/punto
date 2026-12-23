# Key-level conversion roundtrip

- [x] Inspect current2.8.19 input capture, native XKB conversion and successful-edit history.
- [x] Identify the missing inverse sequence in existing native tests.
- [x] Reproduce keypad/shifted-symbol cycles with the independent native XKB oracle.
- [x] Preserve only positively verified complete physical provenance after a successful edit.
- [x] Validate inverse, appended input, context/foreign-selection refusal and affected existing modes.
- [x] Finish combined review, source/static/sanitizer and package checks.
- [x] Install a recoverable Punto-only update and accept on an owned host field.

Scope: current-word Pause retains physical key/Shift origin across its successful
layout conversion when the complete actual source was independently verified.
Arbitrary selections continue using canonical main-keyboard origin. Numeric-only
unchanged text remains a no-op. AUTO endings now use the target key levels,
as explicitly requested during this task. Keep all range, child,
clipboard, lock/keymap and deadline guards. No GNOME Shell/IBus/GDM restart,
C2C, new dependency or generic input framework.

Baseline and task evidence: `../key-roundtrip-20261102/`. Existing2.8.19 and its
accepted recovery packet remain immutable. Existing dirty feature changes stay.

Causal RED:6keypad inverse failures plus terminal case→layout refusal against
unchanged2.8.19 driver, `red-gtk.log` (3tests/7failed subcases). Shifted main-row
symbols passed; they remain characterization rather than an invented defect.
Final focused GREEN5/5,14.868s (`green-final-gtk.log`) includes every top-row
number/Shift state in both groups, native keypad source/target/inverse,
appended input, undo, trailing whitespace and stale-child recovery.

The single next-history vector is proved by WordEditor against actual XKB key
codes, glyphs, types and locks. EventLoop installs it only after Dispatched,
with exact complete extent/trailing checks and the proven child token. Case/undo
resolve next Shift through XKB; no case-table guessing. InputBuffer updates only
the same-sized active word, retaining current/last/trailing structure. No new
PBT dependency: existing native runner enumerates the bounded key/state domain
and compares both directions with the independent XKB oracle.

Combined design/source review `token_range_review` PASS; final runtime review
awaits integrated native results. Failed first GREEN was a fixture assertion:
GTK selected all in the newly focused field. The corrected negative snapshots
and preserves the actual native selection/caret while retaining zero mutation,
zero dispatch and fresh-input recovery assertions.

User examples received during validation: `pyftim&` does not switch and `фаеук,`
becomes `after,`. Manual native physical roundtrips of both exact examples PASS
(`reported-examples-gtk.log`,1test/2cases,1.932s). Mode and desired AUTO punctuation
are awaiting clarification: existing AUTO rejects shifted-number tails and
preserves trimmed punctuation in the source layout. No AUTO policy change is
silently included in the manual provenance fix.

Integrated Release55/55 PASS78.862s; exact-example Release1/1 PASS. Instrumented
unit test PASS with ASan/UBSan linked; includes existing992-state native XKB oracle.

Integrated sanitizer GTK/VTE56/56 PASS88.936s; Chromium9/9 Release22.362s and
9/9 sanitizer27.566s. Both test binaries link ASan/UBSan; no skips or sanitizer
findings. Source/runtime delta from2.8.19 is five existing files,+105/-17 lines,
zero new runtime files/dependencies. All native tests use isolated private display,
network, mount/PID namespaces; host desktop and installed19 remain running.

## Confirmed AUTO scope

The user confirmed AUTO after Space and explicitly required every ending key to
use its target value, including main DOT→RUю. This supersedes source-punctuation
preservation. The source fixes capture raw keys/Caps with the same word before
analysis normalization, classify source-visible terminal symbols after longest
known-word lookup, and render the entire ending in the target group. Existing
internal invalid-character/unshifted-digit and numeric-only guards remain.

Causal extended unit RED uses seeded after/знаешь words; native main-DOT policy
RED uses existing привет. The first Chrome example RED and14 failed native
matrix subcases lacked after/знаешь in the deterministic e2e catalog; those are
fixture-incomplete outputs, not evidence against product source. The catalog
is enriched explicitly before final acceptance; no assertions are weakened.

## Final AUTO source gate

Release16/16 PASS37.757s and ASan/UBSan/LSan16/16 PASS43.177s. Cohort includes
25 native-XKB AUTO endings, exact user examples, both layout directions,
main DOT versus keypad decimal, operators, Caps and combined correction.
It also covers Tab release/read deadline/hard expiry/recovery, undo and the
manual provenance transitions. Unit PASS in both builds: existing992-state
XKB oracle plus156 classifier cases (64 original and92 additional).

Core analysis remains free of GLib build requirements. Symbol classification
uses its existing Unicode letter count and standard cctype on supported rendered
key glyphs. Full-word dictionary precedence and unshifted-digit/internal-invalid
character protections remain unchanged. No new runtime dependency is added.

## Installed checkpoint

Final2.8.20 DEB SHA256 `7b8b62c9f875bc71da6dfa94cf206ab2f531f70ff0965f643c057bd0529efd75`.
Lifecycle107/107 PASS, lintian only4 existing warnings. CI clang-tidy passes on
all affected runtime translation units; the last explicit optional guard and
aggregate initialization were checked with fresh4/4 Release+4/4 sanitizer native
runs including AUTO25-case matrix, DOT, Tab deadline and undo/trailing space.
Formatting/Python compilation/diff-check pass. No runtime dependency added.

Installed with exact19 rollback in `/var/lib/punto-key-roundtrip-update-20261102-2820`,
transaction0. All23 immutable paths, four mutable config/learning files and
unchanged GNOME/IBus/GDM identities verified. Ready/on primary3552074/start1821576,
stdin`pipe:[10827966]`, ELF`df84ee8c1b6348684b47ca7d07b48c42491bbde849327de26e284b560187700e`.
Three user exclusions preserved. Awaiting owned host acceptance; no GitHub publish.

## Installed host acceptance completed

`deploy-key-roundtrip-2820/host-final2.log` PASS through exact installed20 primary
and real uinput/GTK field: both actual AUTO examples plus Pause inverse, main
DOT→RUю versus keypad decimal→comma, keypad divide/digits, full20-state numeric
row token in both directions, Caps-dependent comma, appended input, caret,
released modifiers and unchanged CLIPBOARD representations. Nonportable formats
were retained; their paste compatibility is not claimed. The first host script
refused main DOT because its exact-key sender omitted code52; the fixture now
admits that declared key while retaining every process/pipe/focus/frame guard.
No product/package change was needed; the failed initial log is preserved.

Post-host exact payload/config/learning/desktop readback PASS. Same installed
primary remains ready/on, three prior exclusions intact. No GNOME/IBus/GDM restart,
no GitHub publication. Final source/evidence archive is sealed independently.

## Additional hotkey coverage requested after host acceptance

- [x] Recheck documented selection/case/transliteration/undo/learning chords and
      report the canonical-origin limit for arbitrary selected numpad text.

### Supplemental Shift+Pause defect and bounded correction

The additional hotkey audit first passed24 existing tests, then causally found
2symbol-only failures: correct replacement but incorrect final group when the
desktop was already the intended target. The shared WordEditor source selector
now preserves letter-majority behavior, otherwise counts exclusive actual-XKB
source glyphs once per codepoint. Whitespace/control/alias duplicates confer no
votes; ties/no anchors retain the active-group fallback. No new RPC/state/dependency.
New RCtrl+LAlt case alias also passes. Final Release29/29 PASS36.335s.
Evidence: `../selection-direction-20261102/`. Installed20 remains accepted;
this bounded direction correction is prepared as21 with exact20 rollback.

- [x] Verify supplemental direction correction in sanitizer/browser/static checks.
- [x] Package/install21 recoverably and accept selection/case/translit on owned host.

Supplemental sanitizer GTK29/29 PASS40.069s; Release Chromium18/18 PASS34.823s,
including multiline selection/case/transliteration. Sanitizer Chromium6/6
PASS13.523s checks actual key levels, both source groups, Caps and mixed text.
No skips or sanitizer findings. CI clang-tidy WordEditor PASS; clang-format,
Python compilation and diff-check PASS. Runtime delta versus accepted20 is
one existing file,+31/-5 lines, zero runtime files/dependencies added.

Final integrated read-only review `token_range_review` PASS. Candidate21 SHA256
`54c0c6fbe7f874ceff7537b3b2a6e280db63a9fbc778e428b6952d100b18e972`;
package lifecycle107/107 PASS; lintian4 prior warnings only. Installed21 with
exact20 rollback at `/var/lib/punto-selection-direction-update-20261102-2821`,
transaction0;23 immutable paths,4 mutable state files and unchanged desktop
identities verified. Ready/on primary226021/start2419569,
stdin`pipe:[14092598]`, ELF`10e52ca8479e55e07a5548a46faff4dccfcef50eb843fa494d6bdb051a63ddca`.
All3 prior exclusions preserved.

Supplemental installed21 acceptance `deploy-selection-direction-2821/host.log`
PASS through the pinned primary and owned GTK field: Shift+Pause exclusive
EN/RU symbols with an already-target desktop, Alt+Pause/RCtrl+Alt+Pause case,
LCtrl+LAlt+Pause transliteration, Ctrl+Pause and immediate Ctrl+Z. Each selected
case also verifies the next ordinary glyph, final group, caret, cleared
selection, released modifiers and unchanged clipboard snapshot. Existing
nonportable clipboard formats were retained; paste compatibility of those
formats is not claimed. No test-learning entry was added to the host.

Post-host readback PASS: same primary/ELF/stdin,23 exact payload paths,4 config
and learning files,3 prior exclusions and unchanged GNOME/IBus/GDM identities.
All additional checkboxes are closed. This is local installed acceptance;
no GitHub publication was performed.
