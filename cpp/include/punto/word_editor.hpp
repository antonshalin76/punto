#pragma once

#include <linux/input.h>

#include <array>
#include <bitset>
#include <chrono>
#include <cstdint>
#include <functional>
#include <future>
#include <memory>
#include <optional>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

#include "punto/clipboard_manager.hpp"
#include "punto/types.hpp"

namespace punto {

class X11Session;
class DesktopLayoutClient;

struct PrintableKeys {
  std::array<std::bitset<KEY_CNT>, 2> levels;
  std::bitset<KEY_CNT> shifts;
};

enum class WordEditOperation {
  // Automatic corrections must also start at a native word boundary.
  Word,
  // Undo may restore an explicit selection inside a word.
  Inverse,
  // GUI range comes from the application; terminals use admitted typing
  // history.
  CurrentWordLayout,
  CurrentWordCase,
  SelectionLayout,
  SelectionCase,
  SelectionTranslit,
  NativeUndo,
};

struct WordEditPosition {
  std::string object;
  std::int64_t caret;
};

struct WordEditRequest {
  std::string expected;
  std::string replacement;
  int target_layout = -1;
  int source_layout = -1;
  std::uint64_t session_generation = 0;
  WordEditOperation operation = WordEditOperation::Word;
  std::uint32_t expected_focus = 0;
  int source_locked_mods = -1;
  bool allow_terminal = true;
  std::uint64_t text_input_sequence = 0;
  std::optional<std::chrono::steady_clock::time_point> held_tab_deadline;
  std::string expected_editor_token = {};
  // Optional raw history; usable only when it reproduces the complete source.
  std::vector<KeyEntry> source_keys = {};
  std::optional<WordEditPosition> expected_position = {};
  struct AutoHistory {
    std::vector<KeyEntry> keys;
    std::optional<std::string> visible;
    bool manually_edited;
  };
  std::optional<AutoHistory> before_auto = {};
  // True only when this Inverse undoes a single-paste Selection* operation.
  bool single_paste_selection = false;
  // Desktop groups can be equal when correcting pre-existing text.
  bool layout_word_pasted = false;
  // True when the edit may have submitted a separate trailing Space tap.
  bool repaired_trimmed_space = false;
  // Last physical text input for terminal echo and rendered GUI text.
  std::chrono::steady_clock::time_point last_text_input_at{};
  // True only when a confirmed trimEnd paste skipped separate trailing Space.
  bool trimmed_space_unrepaired = false;
  std::optional<SelectionIdentity> expected_selection_origin = {};
  bool require_full_selection = false;

  [[nodiscard]] bool protected_space_inverse() const noexcept {
    return repaired_trimmed_space || trimmed_space_unrepaired;
  }
};

enum class WordEditStatus {
  Rejected,
  PreparedNotReplayed,
  Dispatched,
  PartialFailure,
};

enum class WordEditRetryPolicy {
  Never,
  AfterFreshInput,
};

enum class DesktopLayoutTransitionState {
  NotRequested,
  RequestedUnresolved,
  TargetObserved,
};

struct WordEditOutcome {
  WordEditStatus status = WordEditStatus::Rejected;
  std::string original;
  std::string replacement;
  int source_layout = -1;
  int target_layout = -1;
  std::uint64_t session_generation = 0;
  std::uint32_t focused_window = 0;
  bool terminal_insert = false;
  bool terminal_history = false;
  bool stale_word_origin = false;
  std::string editor_token;
  WordEditRetryPolicy retry_policy = WordEditRetryPolicy::Never;
  DesktopLayoutTransitionState layout_transition =
      DesktopLayoutTransitionState::NotRequested;
  // Last layout observed under the same session/focus/pointer/lock context.
  int observed_layout = -1;
  // Static check-group label only; never editor or clipboard content.
  std::string_view rejection_stage = "invalid_request";
  // Complete next history, proved against the actual XKB keys and locks.
  std::vector<KeyEntry> replacement_keys;
  // A focused entry can contain duplicate words and multiple paragraphs.
  std::optional<WordEditPosition> replacement_position;
  // Only explicit non-stale Inverse refusals may fall back to NativeUndo.
  bool allow_native_undo_fallback = false;
  // True only when a non-terminal Selection* edit completed via a single paste.
  bool single_paste_selection = false;
  bool layout_word_pasted = false;
  // True when a verified short paste was completed by a trailing Space.
  bool repaired_trimmed_space = false;
  // True when a verified short paste remained one Space short.
  bool trimmed_space_unrepaired = false;
  // Delivery was observed but the resulting span could not authorize history.
  bool unverified_paste_extent = false;
};

// Bounded X11 executor. Dispatched means the server accepted the
// sequence, not that the application acknowledged the resulting editor text.
class WordEditor {
public:
  using WaitFunction =
      std::function<bool(std::chrono::steady_clock::time_point)>;
  using InputIdleFunction =
      std::function<bool(std::chrono::steady_clock::time_point)>;
  explicit WordEditor(
      X11Session &session, WaitFunction wait = {},
      InputIdleFunction input_idle = {},
      std::function<bool(const PrintableKeys &)> can_complete_space = {},
      std::function<bool(std::chrono::steady_clock::time_point, int, short)>
          wait_peer = {});
  ~WordEditor();
  [[nodiscard]] WordEditOutcome execute(const WordEditRequest &request);
  // Nested waits service clipboard clients. Only an idle input poll may
  // resume a restore handed back to the outer loop.
  void pump(bool input_idle = false);
  // Cancel intent, retaining completed identity but never an old edit range.
  void reset();
  // Short admission fence after a queued paste. The retained payload may
  // outlive it until the application requests it or clipboard ownership ends.
  [[nodiscard]] bool busy() const noexcept;
  [[nodiscard]] bool has_pending_paste() const noexcept;
  [[nodiscard]] std::string_view active_editor_token() const noexcept {
    return active_editor_token_;
  }
  [[nodiscard]] std::optional<SelectionIdentity>
  selection_origin(std::chrono::steady_clock::time_point deadline) const;
  [[nodiscard]] std::optional<std::uint64_t> watch_selection() const noexcept;
  [[nodiscard]] std::optional<SelectionIdentity>
  confirm_selection(std::uint64_t watch);
  [[nodiscard]] std::optional<std::string>
  editor_context(std::chrono::steady_clock::time_point deadline,
                 std::string_view expected_token = {}, WaitFunction wait = {},
                 bool preparation = false);

private:
  friend class EventLoop;
  [[nodiscard]] std::optional<SelectionIdentity>
  confirm_selection_for_press(
      std::uint64_t watch,
      std::optional<std::pair<std::chrono::steady_clock::time_point,
                              std::chrono::steady_clock::time_point>> select_all_window);
  [[nodiscard]] std::optional<std::uint64_t> watch_selection_for_select_all() const noexcept;
  [[nodiscard]] bool ensure_clipboard(std::uint64_t generation);
  void start_selection_watch();
  struct PendingPaste;
  struct RetainedWordSelection;
  struct RevokedWordContext;
  X11Session &session_;
  WaitFunction wait_;
  InputIdleFunction input_idle_;
  std::function<bool(const PrintableKeys &)> can_complete_space_;
  std::function<bool(std::chrono::steady_clock::time_point, int, short)>
      wait_peer_;
  std::unique_ptr<ClipboardManager> clipboard_;
  std::unique_ptr<DesktopLayoutClient> desktop_layout_;
  std::unique_ptr<PendingPaste> pending_;
  // Retained bytes do not confer restoration authority after proof is lost.
  std::shared_ptr<const std::vector<SelectionData>> retired_clipboard_data_;
  std::unique_ptr<RetainedWordSelection> retained_word_selection_;
  // Negative provenance only: it cannot authorize an old selection or replay.
  std::unique_ptr<RevokedWordContext> revoked_word_context_;
  std::string active_editor_token_;
  std::uint64_t clipboard_session_ = 0;
  std::chrono::steady_clock::time_point next_watch_attempt_{};
  using PreparedWatch =
      std::pair<std::uint64_t, std::unique_ptr<ClipboardManager>>;
  std::future<PreparedWatch> preparing_watch_;
  bool watch_ready_ = false;
};

} // namespace punto
