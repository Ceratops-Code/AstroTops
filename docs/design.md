# AstroTops software design

```design-document
{
  "contract_version": 1,
  "document": "docs/design.md",
  "owners": ["AstroTops maintainers"],
  "source_of_truth": [
    {"path": "project.godot", "role": "Godot runtime identity, entry scene, display, input, audio, and renderer configuration"},
    {"path": "main.tscn", "role": "Executable scene entry and script attachment"},
    {"path": "scripts/main.gd", "role": "Implemented game state machine, modes, controls, target orchestration, tractor beam, persistence, and UI"},
    {"path": "scripts/audio_controller.gd", "role": "Implemented generated cues and capture poof, sound-effect playback, and native text-to-speech requests"},
    {"path": "addons/bobo_board/README.md", "role": "Reusable Android board-library API, Godot adapter, calibration provenance, and output ownership"},
    {"path": "scripts/build_board_module.py", "role": "Standalone BoBo library build, JVM behavior checks, bounded build diagnostics, and AAR publication"},
    {"path": "scripts/player_ship.gd", "role": "Implemented ship movement, rendering, styles, and pilot presentation"},
    {"path": "scripts/planet.gd", "role": "Implemented celestial-body rendering, capture, collision extent, and explosion behavior"},
    {"path": "scripts/meteor.gd", "role": "Implemented meteor-flight and impact behavior"},
    {"path": "export_presets.cfg", "role": "Android package identity, architecture, and launcher-icon export configuration"},
    {"path": ".ceratops/sdlc/sdlc.yml", "role": "Repository build, validation, delivery, and Android installation workflow"},
    {"path": "docs/feature-acceptance.json", "role": "Current requirement-to-observable-test contract"},
    {"path": "scripts/godot_toolchain.py", "role": "Pinned Godot editor and Android source-template provisioning, project-template installation, JDK and SDK preflight, validation, export, and Gradle lint"},
    {"path": "scripts/run-tests.py", "role": "Grouped regression orchestration and shipping-lifecycle acceptance tests"},
    {"path": "scripts/result_records.py", "role": "Runtime owner of bounded validation, test, build, and deployment result records"},
    {"path": "docs/result_records.py.tmpl", "role": "Reusable adoption seed; never runtime authority for this repository"},
    {"path": "docs/design.md", "role": "Architectural rationale, boundaries, quality goals, and maintenance policy"}
  ],
  "update_triggers": [
    "Gameplay state, input, persistence, rendering, speech, or tractor-beam behavior changes",
    "Android identity, packaging, signing, launcher icon, build, deployment, or supported runtime changes",
    "Test-result schema, evidence retention, qualification, or delivery-gate changes",
    "A new external integration, trust boundary, persistent data item, or architectural decision is introduced",
    "The reusable result-record template changes its users, adoption process, or lifecycle"
  ],
  "coverage": {
    "purpose": {"heading": "1 Purpose and goals", "status": "documented"},
    "constraints": {"heading": "2 Constraints and assumptions", "status": "documented"},
    "context": {"heading": "3 System context", "status": "documented"},
    "strategy": {"heading": "4 Solution strategy", "status": "documented"},
    "building_blocks": {"heading": "5 Building blocks", "status": "documented"},
    "runtime": {"heading": "6 Runtime behavior", "status": "documented"},
    "deployment": {"heading": "7 Deployment and operations", "status": "documented"},
    "data": {"heading": "8.1 Data and persistence", "status": "documented"},
    "interfaces": {"heading": "8.2 APIs and integrations", "status": "documented"},
    "protection": {"heading": "8.3 Security and resilience", "status": "documented"},
    "decisions": {"heading": "9 Decisions and alternatives", "status": "documented"},
    "quality": {"heading": "10 Quality scenarios", "status": "documented"},
    "risks": {"heading": "11 Risks and limitations", "status": "documented"},
    "glossary": {"heading": "12 Glossary and references", "status": "documented"},
    "verification": {"heading": "13 Testing and verification", "status": "documented"},
    "governance": {"heading": "14 Ownership and maintenance", "status": "documented"}
  }
}
```

## 1 Purpose and goals

AstroTops is a small, single-player, top-down arcade game for Android and
desktop development. A player chooses a ship, pilot, and color, then flies
through visible celestial targets. Captured targets adopt the ship color. The
run ends after all targets are captured and a meteor finale destroys them; the
game records elapsed and best time.

This document is for gameplay developers, maintainers of the Ceratops delivery
workflow, reviewers, and future asset contributors. Readers should know basic
Godot scenes and GDScript; Python knowledge is needed only for repository
automation.

The priorities, in order, are observable input parity across touch, keyboard,
and gamepad; responsive and readable play on a tablet; deterministic,
artifact-bound qualification; and low operational complexity. Online play,
accounts, telemetry, procedural multi-screen worlds, and proportional
astronomical simulation are non-goals. A future field larger than the viewport
is anticipated, so targeting logic already treats viewport visibility as an
eligibility boundary.

## 2 Constraints and assumptions

Imposed constraints are Godot 4.7.2, the GL Compatibility renderer, a 1280 by
720 logical viewport, ARM64 Android export, the package identity
`com.ceratopscode.astrotops`, and repository tooling below `scripts/`. Android
updates must reuse the established signing key because Android rejects a
same-package update signed by a different key.

The current implementation assumes one local player, one scene tree, all
targets initially visible, native English text-to-speech availability when
spoken names are desired, and sufficient tablet performance for procedural
2D drawing. The grouped tests verify behavior without requiring text-to-speech
audio output. Maintainers must recheck viewport eligibility and performance
when a camera or off-screen world is introduced.

## 3 System context

The player supplies touch, keyboard, or gamepad input and sees the Godot-rendered
game and hears local audio. Godot supplies rendering, input, configuration,
audio playback, and the host operating system's text-to-speech queue. The game
does not call a network service at runtime and does not hold an account,
credential, or personal profile.

During development and delivery, maintainers use Git, uv, Godot, and Android
Debug Bridge (ADB). GitHub Actions runs the repository-owned validation path.
ADB over USB or Wi-Fi is a deployment boundary, not a game runtime dependency.
The single executable and these simple external boundaries are clearer in
prose than in C4 diagrams, so no C4 view is maintained.

## 4 Solution strategy

One Godot scene hosts a small explicit state machine and composes specialized
Node2D scripts for the ship, celestial bodies, and meteors. Most visual content
is drawn procedurally, while four ship sprites, Trixie, Traxy's six-frame atlas,
the dimmed Milky Way, and a few effects are repository assets. This keeps
iteration fast and avoids a large scene hierarchy, at the cost of a sizeable
central game script.

Gameplay settings use Godot `ConfigFile`; no database or service is necessary.
Automated tests instantiate the real scene, drive controls and state, and use
the Godot renderer for visual evidence. Python owns grouped result reuse,
bounded evidence, artifact identity, and deterministic Android deployment.

## 5 Building blocks

- [`main.tscn`](../main.tscn) and
  [`scripts/main.gd`](../scripts/main.gd) form the application shell. They own
  menu and HUD drawing, the game-state machine, input routing, randomized target
  placement, target contact, mode progression, tractor selection, scores, and
  the rescue and meteor finale.
- [`scripts/audio_controller.gd`](../scripts/audio_controller.gd) owns generated
  interface tones, the nonverbal capture poof, one-shot effects, delayed English
  voice discovery, and native speech queue submission.
- [`addons/bobo_board`](../addons/bobo_board/README.md) owns direct Android BLE
  input, packet parsing, calibration and the engine adapter. Its Android library
  has no dependency on AstroTops or Godot. The facade supplies screen-coordinate
  X/Y values to the same movement path used by the menu-accessible board test and
  active flight. Shizuku and a virtual controller are unnecessary for this path.
- [`scripts/build_board_module.py`](../scripts/build_board_module.py) builds the
  reusable libraries before Android export and runs their JVM behavior group.
- [`scripts/player_ship.gd`](../scripts/player_ship.gd) owns movement bounds,
  velocity, eight ship styles, cockpit placement, four pilots, and the bounded
  exception that lets the scripted rescue fly offscreen.
- [`scripts/space_target.gd`](../scripts/space_target.gd) defines the common
  capture, extent, and tractor-pull contract shared by stationary and moving
  targets.
- [`scripts/planet.gd`](../scripts/planet.gd) owns each target's recognizable
  rendering, capture radius, paint transition, black-hole treatment, Solar Tour
  marker and timed arrow cue, and explosion animation.
- [`scripts/traxy.gd`](../scripts/traxy.gd) owns Traxy's single-frame overhead
  chair rotation, independent steering-thruster rendering, flee and
  corner-escape steering, planet avoidance, captured float and blink, collision
  bounce, suit-accent recoloring, capture cloud, and progressive hook and tow
  cable rendering.
- [`scripts/meteor.gd`](../scripts/meteor.gd) owns one curved meteor flight and
  reports impact to the game shell.
- [`scripts/regression_tests.gd`](../scripts/regression_tests.gd) is the Godot
  behavior and rendered-surface harness.
- [`scripts/godot_toolchain.py`](../scripts/godot_toolchain.py) resolves or
  atomically provisions the pinned Godot editor and Android source template,
  installs a missing project build template, and owns project validation,
  Android toolchain preflight, export, and Gradle lint commands.
- [`scripts/run-tests.py`](../scripts/run-tests.py) selects test groups, isolates
  settings, exercises the shipping lifecycle, and assembles applicable results.
- [`scripts/check-repository-contract.py`](../scripts/check-repository-contract.py)
  checks repository structure and contracts independently from gameplay tests.
- [`scripts/result_records.py`](../scripts/result_records.py) is the only
  storage owner for portable result records and bounded ignored evidence.
- [`.ceratops/sdlc/sdlc.yml`](../.ceratops/sdlc/sdlc.yml) declares
  bootstrap, validation, testing,
  packaging, delivery verification, and ADB installation.

## 6 Runtime behavior

The normal state order is Menu, Ready, Countdown, Playing, optional Rescue,
Finale, and Results. Pause temporarily replaces Playing and resumes the prior
state. Any supported input starts a five-step countdown. During play, the ship
moves within bounds, the game checks contact with uncaptured targets, and native
speech requests are submitted in capture order without an application-side
delay.

Space Rush remains the default mode and adds Traxy as a sixteenth target that can
be captured in any order. While uncaptured he steers away from the ship, skims
edges instead of pressing into them, locks a safe corner escape when necessary,
and avoids celestial bodies. Captured Traxy loses the chair, floats with the
approved shocked blink, and reflects from bodies and playfield edges while
rotating slowly clockwise. Capture emits a white cloud and a generated nonverbal
poof; the device speaks his name after that sound completes. His label, suit
fabric, and suit panels adopt the exact ship color, while Traxy, his helmet
glass, tail, and gold hardware retain their source colors. Solar Tour is an
additive menu choice: it keeps the fifteen-body roster,
accepts only the highlighted next body from smallest body radius to largest,
starts the first inward-arrow cue one second after the countdown ends, shows the
arrows for 2.5 seconds, cues later targets immediately, and records a separate
best time.
Completing the ordered roster adds a Tour Medal to the results panel.
Both modes derive their result layout from the fallback font's actual bounds;
the Solar Tour medal occupies its own row above the elapsed and best times.

The tractor beam selects at most one visible, uncaptured target whose bearing is
eligible for its course-aligned pear-shaped field. It moves that body toward
the ship; it never changes ship heading. The persisted Power setting controls
both range and pull, with diminishing strength growth. Its diagnostic outline
is hidden. Back, Reset, Pause/Resume, and Exit in that order within the unlock
window toggles the outline and consumes the sequence; an unmatched Back is
resolved to its normal menu action after the short window.

Marking the last planet in Space Rush leaves the run active while Traxy remains
uncaught. Traxy must be captured by normal ship contact; only after every planet
and Traxy are marked does the game freeze the run time, update the best score,
and enter Rescue. The ship stages between him and the farthest screen corner,
launches a curved cable backward with a rotating hook, visibly latches his
harness, then
tows him toward and beyond that corner at 70% of its normal maximum speed. Only
after both are offscreen does the Finale create one meteor per planet;
Traxy is never a meteor target. Solar Tour proceeds directly from its final body
to the planet-only finale. Each impact starts that body's explosion. After all
impacts, the results view hides the ship and offers replay or menu recovery.
Reset returns the current run to Ready; Back returns to Menu.
The planet pilot draws its far ring arc before the planet body and its near arc
after the face, so the ring visibly wraps around rather than sitting behind it.

## 7 Deployment and operations

Desktop development runs the project directly in Godot. During a Ceratops
package build, Godot writes `AstroTops-<version>.apk` to the allocated artifact
directory. The package command reports that filename to Ceratops. Once its checks
pass, Ceratops keeps the APK in Git's common artifact store and commits the build
receipt and check summary. The same package’s install action passes its accepted
APK to ADB, including when a different checkout performs the installation.
A standalone Godot export writes to the requested path.
`.ceratops/build/builds/` retains historical source-tag reports. The Gradle export
uses separate adaptive background, foreground, and monochrome launcher layers.
Every SDLC step that needs Godot calls the repository helper, which honors an
explicit executable or a matching `PATH` installation and otherwise provisions
the pinned official x86_64 archive before the step runs. It never installs a
system package or changes persistent `PATH` state.
The Android package’s pre-build source check declares its JDK and Android SDK,
rejects an incomplete toolchain before export, performs a real disposable debug
export, and runs Gradle lint through the installed source template.

Delivery first verifies saved validation and complete grouped test outcomes
against the exact APK path, length, and SHA-256. ADB installation reuses a
ready USB, network, or secure-mDNS serial and connects only a missing network
endpoint. It compares the installed base APK hash, installs only changed bytes,
verifies the installed hash, and launches the declared activity. Failed or
semantically empty ADB responses are failures. There is no production
service to monitor; validation JSON, grouped results, build receipts, deployment
receipts, screenshots, and logs provide operational evidence.

## 8 Cross-cutting design

### 8.1 Data and persistence

`user://astrotops.cfg` stores the best time plus tractor-beam enabled and Power
values. [`project.godot`](../project.godot) assigns the `AstroTops` custom user
directory identity. The main scene owns load, validation, update, reset, and
save. Tests replace the path with an isolated runner-owned file. There is no
cloud synchronization, backup contract, or legacy-score migration; changing
the storage identity intentionally starts a distinct store.

Tracked `.ceratops/results/groups/*.json` and
`.ceratops/results/tests.json` describe the
source and environment tested. SDLC records each current source check in Git
metadata. The tracked `.ceratops/results/validation.json` retains earlier results.
The runner owns one current outcome per group in the Git metadata file
`<git-common-dir>/ceratops/results/repository-checks/<worktree-id>/check_results.json`,
capped at 64 MiB. Repository-check results also obey the shared executor's
per-record limit. This includes dirty candidate inputs and leaves portable records
untouched with `--no-record`. The repository-owned writer is deliberately adopted
from the maintained Ceratops reference and shares the exact current-store envelope.
Original work/check versions and execution identities survive reuse. The reported
outcome remains `status: passed`; `execution: reused` says this call used that
original pass. Build completion can therefore consume it as a passing check.
The declared check-only input list separates check versions from product
versions; both must match for current-candidate reuse. A check edit does not
rewrite historical artifact acceptance. Current failed/running outcomes block
an older pass.
Each shared runner writes its running attempt before calling the check, so an
interrupted worker cannot leave a previous pass current throughout execution.
SDLC declares product/check inputs, dependency files, tools and environment.
Its executor supplies the five result arguments and the requested alpha/beta/rc/
final level. Runners record actual outcomes before returning success; original
levels are retained rather than promoted by reuse. Both expose the supported
controlled-command protocol probe. Calls in one worktree are serialized; each
replacement removes its fixed in-process file, and startup removes that orphan.
Worktree retirement removes
these local outcomes. Raw `.test-results/evidence/<run-id>/` content is ignored
and retains current group runs plus two unreferenced runs, at most fifteen
folders with twelve groups. One `astrotops-android-export.v1` entry per worktree
binds the completed APK to its source digest. It is published after export
succeeds with unchanged source; identical source/bytes keep the original identity.
The package-result command and installer compare current source and bytes before
any ADB effect. Missing records or mismatches block installation. Atomic shared
replacement preserves a complete prior/current record after interruption, and a
fresh call inspects actual state. There is no extra export-history file.
The external editor and Android-template caches are owned by
`scripts/godot_toolchain.py`, separated by artifact purpose, grouped by version,
cleaned at every provision attempt, and each bounded to the current version plus
two predecessors. Interrupted downloads and extractions are helper-owned
orphans and are removed while holding the applicable cache lock. On Windows,
cache staging inherits the cache root's ACL so atomic publication cannot leave
an administrator-owned entry that the invoking user cannot later rotate or
remove. The ignored project `android` directory is created only when absent;
valid matching content is reused, while unexpected existing content is
preserved and blocks export.
The same helper owns the disposable build-check APK in a unique
`astrotops-android-*` child of the caller's `--temporary-root` task directory.
It removes that child at the end, including failure and Python-interruption
paths. Grouped tests similarly own unique `astrotops-*` children there.
The caller preserves unrelated contents and retires the outer task directory
after its workers stop, including abandoned children after a forced process
termination. The package build owns
the separate retained `build/artifacts/android/AstroTops.apk`.

### 8.2 APIs and integrations

The direct board path requires Android 12/API 31 and the standard Nearby devices
permissions. Connect is explicit; Disconnect clears movement and stops discovery,
then reports completion after closing the local GATT client. Release cleanup
keeps Connect disabled until its terminal callback, even while the interface
preserves the original tilt error. Failed or stale
streams clear input and pause active play; reconnecting does not resume a mission
automatically. Leaving the foreground releases the board. Another application's
connection cannot be forcibly released through the ordinary Bluetooth API.

The default calibration is an imported five-pose WobblePad profile containing 84
samples, directional sensitivity 1.43 and dead zone 0.11, without its Bluetooth
address. It lives in the native library's assets and is independent of WobblePad
installation. A collapsible sidebar uses Godot containers to keep status, four
actions, and profile source separated; its expansion preference is stored in
the existing game configuration. The reusable module owns the five-pose capture
controller and optional Godot wizard. Captures stay in bounded memory until all
poses pass and the user saves. Cancellation or a lost connection discards the
draft. Saved profiles are scoped to the board, and Restore affects only that
board. Four WobblePad-style direction sensitivities (50–200%) and center dead zone
(0–30%) use module-owned metadata and mapping. A live preview uses draft controls
without moving the game ship. Separate Save sensitivity preserves accepted poses
and pending captures; Save calibration includes new poses and draft controls.
Save Center fits the new neutral samples with the existing directional poses
and persists the resulting profile with the saved sensitivity values.
Changing controls reuses fitted geometry. Cancel discards unsaved changes,
capture freezes edits, and Restore resets both poses and controls.
The imported poses are already usable: sensitivity saving needs no pose capture.
The module applies the radial dead zone to calibrated tilt before directional
sensitivity and clears smoothing history on entry, giving exact neutral input
even immediately after a large tilt. Godot mouse emulation delivers touch to
the standard GUI controls; the game skips those mouse copies of raw touch.
Board testing uses a single top row of Back, Connect BoBo and Disconnect BoBo,
all 50 pixels tall. Exit appears on the menu and mission screens.
Android AtomicFile owns complete replacement and recovery under the
application-private `filesDir/bobo_board/calibrations` directory, with one
current file per board named by an address digest. The store serializes clients
inside one app process and writes no operational logs. Gradle
owns its local native caches; the build helper owns four current AARs, exact
temporary siblings, and one bounded last-build log under the ignored addon
`.artifacts` directory, as described in the module README.

Godot Input and `InputEvent` are the player-control interface. `DisplayServer`
owns the native text-to-speech queue. The audio controller retries English
voice discovery at mission setup and again when a capture finds no cached voice,
then submits the name, voice, volume, pitch, rate, utterance identifier, and
`interrupt=false`. Ordinary target names enter the native queue immediately;
Traxy's capture waits only for its generated poof to finish. Missing voice
support still degrades to silent names without
blocking capture. `ConfigFile` is the local persistence interface.

The SDLC contract is [`.ceratops/sdlc/sdlc.yml`](../.ceratops/sdlc/sdlc.yml).
Repository helpers
use subprocess argument arrays rather than shell strings. The Android install
interface accepts an ADB executable, device, package, activity, and artifact;
it returns the declared structured receipt or a bounded error.

### 8.3 Security and resilience

AstroTops collects no personal data and has no runtime network trust boundary.
Signing keys and credentials are never committed. The debug keystore is an
external operator-owned secret whose continuity is necessary for in-place
Android upgrades. ADB access is restricted to a user-selected development
device.

Gameplay failure is contained locally: absent settings use safe defaults,
missing text-to-speech remains nonfatal, target placement enforces separation,
and reset reconstructs the run. Result recording rejects dirty portable source,
keeps writes inside the repository, uses atomic replacement, and bounds ignored
evidence. Artifact delivery fails closed when source, export record, bytes, package,
activity, installed hash, or launch confirmation differs.
Godot provisioning downloads only the platform archive declared for the pinned
version, verifies its exact byte length and SHA-256 before allowlisted
extraction, verifies every cached member and the reported editor version, and
publishes a cache entry only after all checks pass. Unsupported platforms and
offline or integrity failures stop before remote shipping mutation with an
explicit executable-override path.
Android provisioning uses HTTP ranges against Godot's official template mirror
to retrieve only the pinned source member, verifies that member's exact length
and SHA-256, and stages extraction before publishing either cache or project
content. A matching locally installed template or explicit offline override is
reused only after the same verification.
Android build validation accepts a JDK from `JAVA_HOME` or `PATH`, accepts an
SDK from `ANDROID_HOME` or `ANDROID_SDK_ROOT`, verifies the SDK's build-tools and
platforms before doing expensive work, and reports bounded Godot or Gradle
failure output.

## 9 Decisions and alternatives

1. **Accepted: one Godot scene with focused responsibility nodes.** Multiple
   levels or a data-driven scene graph would add ceremony before the prototype
   needs it. Audio and speech are split into `scripts/audio_controller.gd`; the
   application shell retains mode, input, orchestration, persistence, and UI.
2. **Accepted: procedural celestial bodies.** Downloaded planet images could be
   more photographic, but procedural drawing supports capture recoloring,
   consistent scaling, and licensing clarity.
3. **Accepted: native queued text-to-speech.** Pre-rendered names would sound
   consistent but add asset and localization lifecycle. The native queue keeps
   names ordered and non-overlapping; only Traxy's name waits for his short
   capture poof to complete.
4. **Accepted: pull targets rather than steer the ship.** Course correction
   would weaken direct control; moving one eligible target provides assistance
   while preserving player heading.
5. **Accepted: evidence reuse bound to source and artifact identity.** Rerunning
   tests during delivery is slower and can test different bytes. Saved results
   are reusable only while their bindings remain applicable.
6. **Accepted: local steering with locked escape directions for Traxy.** A pure
   away vector predictably pins a fleeing target against edges; a navigation
   grid or pathfinder would add world data and replanning for a small open arena.
   Direct flee, obstacle repulsion, edge tangents, short corner locks, and a
   displacement watchdog keep motion responsive without that lifecycle cost.
7. **Accepted: one smoothly rotated overhead Traxy chair.** Larger directional
   atlases retain switching thresholds, while two mirrored frames fail for
   vertical escape. Angular interpolation turns one approved overhead frame
   continuously; code-rendered rear thrusters rotate with it and bias on turns.

## 10 Quality scenarios

| Quality | Stimulus and condition | Expected response and threshold | Verification |
| --- | --- | --- | --- |
| Input parity | A player uses keyboard, gamepad, or touch from Ready and Playing | Each starts or controls the same state transition without an input-specific gameplay advantage | `controls-countdown`, `gameplay-flow` |
| Responsiveness | A visible eligible target enters the tractor field during play | At most one target moves closer in the same update; the ship course is unchanged | `tractor-beam` |
| Escape reliability | Traxy reaches an edge, corner, or nearby planet while fleeing | He chooses a traversable direction, remains in bounds, and continues moving rather than settling in place | `targets` |
| Readability | The game renders at the 1280 by 720 logical viewport | Menu selectors, HUD, labels, pause, results, and countdown remain legible and non-overlapping | `rendered-ui` |
| Icon survival | Android composes adaptive icon layers under a circular launcher mask | Dark space, the diagonal rocket, and the gold ringed planet remain visible; clipped corners are transparent | `rendered-ui` adaptive-icon capture |
| Determinism | Delivery receives a completed APK export | Current source, recorded export and installed APK must match the source digest and SHA-256, or delivery stops | `delivery-lifecycle` |
| Recovery | A run is reset or an unmatched diagnostic Back times out | The normal Ready or Menu state is restored without leaving the hidden field enabled accidentally | `pause-results`, `tractor-beam` |

These are desired thresholds. A passing result applies only to the source,
tools, environment, and optional artifact identity recorded by that run.

## 11 Risks and limitations

- The central game script is still sizeable; new unrelated responsibilities
  should move to focused nodes rather than rebuilding audio or mode logic there.
- Traxy's steering is tuned for the fixed open playfield and stationary bodies;
  moving obstacles or a camera-driven world would require a navigation review.
- Native text-to-speech voice, pronunciation, and latency vary by device. Tests
  verify requests and ordering, not speaker acoustics.
- The fixed logical viewport and all-visible target roster have not yet proven
  camera or large-world behavior. Visibility eligibility is prepared, but a
  future camera needs dedicated behavior and rendered tests.
- The Milky Way image is a generated project asset. Maintainers must preserve
  its generation provenance when replacing or redistributing it.
- Debug signing is appropriate for direct testing, not store release. Losing
  the key prevents updating the installed package without uninstalling it.
- A simulated circular adaptive-icon mask cannot cover every manufacturer mask;
  it is the conservative automated landmark check, not a promise of identical
  launcher presentation on every device.

## 12 Glossary and references

- **Capture:** first ship contact that changes a target toward the selected ship
  color and queues its spoken name; Traxy's name follows his capture poof.
- **Target:** a capturable celestial body or Traxy in Space Rush.
- **Rescue:** the timed-score-frozen sequence that hooks captured Traxy, tows
  him offscreen, and hands off to the planet-only meteor finale.
- **Tractor field:** the course-aligned pear-shaped eligibility region that can
  pull one visible uncaptured target toward the ship.
- **Qualification:** binding passing validation and grouped tests to exact
  source and, for a candidate, exact package bytes.
- **ResultStore:** the storage owner implemented by
  [`scripts/result_records.py`](../scripts/result_records.py).
- **Adaptive icon:** Android launcher composition from separate background,
  foreground, and optional monochrome layers declared in
  [`export_presets.cfg`](../export_presets.cfg).

The current user-visible requirement map is
[`docs/feature-acceptance.json`](feature-acceptance.json). Asset attributions
and licenses are recorded in
[`THIRD_PARTY_NOTICES.txt`](../THIRD_PARTY_NOTICES.txt).

## 13 Testing and verification

The acceptance map assigns every supported requirement to one or more of twelve
groups. Headless Godot groups observe menu, controls, audio requests, tractor
behavior, target models, ship and pilot models, gameplay flow, pause, results,
and persistence. The rendered group captures actual Godot output for menu,
play, pause, countdown, results, cockpit, targets, the hidden tractor field,
the golden star pilot, Traxy's smoothly turned overhead chair, independent
thrusters, capture-cloud, shocked, progressive-hook, and cable-tow states, the
standalone icon, and the
layered adaptive icon under a circular mask.
Python tests cover result lifecycle, automatic editor and Android-template
provisioning, tamper repair, bounded cache retention, safe project-template
installation, project validation, Android toolchain preflight, real export and
Gradle-lint command composition, temporary-output cleanup, asset-import
bootstrapping, and ADB behavior.
The BoBo groups add JVM packet/calibration and interrupted-connection checks,
interrupted AAR publication checks, and a rendered menu and preview that exercise
the same ship movement used during flight. Sensitivity cases cover ranges,
directional response, preview isolation, discarded drafts, separate saves,
per-board persistence and interruption before/after replacement. Result-store
cases cover original identity, changed inputs, newer failure, repeated writes,
interrupted replacement and corrupt evidence.

Repository checks are separate from tests. SDLC consumes applicable original
passes, then builds and installs the APK under the checked source commit. The
completed-export guard reads current source and APK bytes against its saved
descriptor; it does not consult old tracked test reports. Tests cover repeated
exports, missing records, changed bytes/source and interruption around record
publication. Native
speaker acoustics, manufacturer-specific launcher masks, and future off-screen
camera behavior remain explicit verification gaps.

The Ceratops design draft's methodology informs independent owners, declared
affected inputs, original result identity, bounded outputs, and fresh calls after
interruptions. Shared check-result production, the current-results envelope,
qualification levels and SDLC scheduling are implemented. AstroTops supplies the
current builder-output format to Ceratops Build and reads current tagged member
and bundle check summaries. Its ADB installation still consumes the native export
and the repository-owned completed-export record, with shared SDLC check outcomes.
A native export record is not a completed versioned artifact receipt.

## 14 Ownership and maintenance

This file at `docs/design.md` is the authoritative design document and is owned
by AstroTops maintainers. Implemented code and configuration outrank this prose
when reconstructing current behavior; `docs/feature-acceptance.json` owns the
testable requirement map. Review this document for every metadata trigger at
the top, and update code, acceptance mapping, tests, delivery contracts, and
design together when one architectural decision changes.

[`docs/result_records.py.tmpl`](result_records.py.tmpl) is for maintainers who
are creating or migrating a Ceratops-compatible repository. It is a reusable
starting point, not imported or executed by AstroTops and not an automatic
source for [`scripts/result_records.py`](../scripts/result_records.py). Its
lifecycle is deliberate adoption, including the shared result protocol and its
locked `packaging` dependency: compare the target repository's existing
`scripts/result_records.py` and callers, copy the template into that runtime
path only when appropriate, customize project schemas and integrations, add
behavior tests, and review the change. Each repository must be assessed
separately; never bulk-overwrite existing record owners. After adoption, that
repository's runtime helper is authoritative. Update this template only for a
general reusable contract change, then review adopters individually rather than
silently synchronizing them.
