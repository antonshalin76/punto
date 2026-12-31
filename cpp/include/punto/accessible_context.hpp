#pragma once

#include <gio/gio.h>

#include <chrono>
#include <cstdint>
#include <functional>
#include <memory>
#include <optional>
#include <string>
#include <string_view>

namespace punto {

// Unpinned origin requests carry the end of this fixed CLOCK_MONOTONIC
// interval, including queueing and transport time.
inline constexpr std::chrono::microseconds kEditorOriginWindow =
    std::chrono::milliseconds{100};

inline constexpr int kAccessibleRangeCharacters = 4096;
inline constexpr int kAccessibleRangeBytes = 4096;
inline constexpr int kAccessibleWordSelectionCharacters = 128 + 1;

enum class AccessibleStatus : std::uint32_t {
  Observed,
  Unavailable,
  Stale,
  Expired,
  Unknown
};

enum class AccessibleScope {
  Child = 0,
  Range = 1,
  Selection = 2,
  Word = 3,
  Terminal = 4,
  InsertedBody = 5,
  TypingPosition = 6,
  PlainSelection = 7,
  WordPosition = 8
};

struct AccessibleRange {
  std::int32_t start = -1, end = -1;
  std::string sha256;
  std::string identity{};
  bool at_word_start = false;
};

inline std::string accessible_flat_selection_identity(
    const std::string &provider, const std::string &object,
    gint start, gint end, gint count, const std::string &hash) {
  auto *proof = g_variant_ref_sink(g_variant_new(
      "(soiiis)", provider.c_str(), object.c_str(), start, end, count, hash.c_str()));
  auto *checksum = g_compute_checksum_for_data(
      G_CHECKSUM_SHA256, static_cast<const guchar *>(g_variant_get_data(proof)),
      g_variant_get_size(proof));
  std::string identity{checksum};
  g_free(checksum);
  g_variant_unref(proof);
  return identity;
}

struct AccessibleRequest {
  std::uint32_t provider_pid =
      0; // Caller proves the active application/session.
  std::uint64_t deadline_us = 0; // Original CLOCK_MONOTONIC deadline.
  std::string expected_token;
  std::optional<AccessibleRange> expected_range;
  AccessibleScope scope = AccessibleScope::Range;
  bool preparation = false;
  bool include_selection_position = false;
  bool include_typing_span = false;
  std::optional<gint> terminal_max_caret = std::nullopt;
  std::optional<AccessibleRange> terminal_prior_range = std::nullopt;
};

struct TypingTrajectory {
  enum class State { Initial, Growing, GapOpened, Settled };
  State state = State::Initial;
  bool gap_opened = false;

  bool gap_open() const noexcept { return state == State::GapOpened; }

  bool step(std::int32_t from_caret, std::int32_t from_count,
            std::int32_t to_caret, std::int32_t to_count, bool allow_growth,
            bool allow_opening, bool allow_settle) noexcept {
    if (from_caret < 0 || from_count < 0 || from_caret > from_count ||
        to_caret < 0 || to_count < 0 || to_caret > to_count)
      return false;
    const std::int64_t caret_delta =
        static_cast<std::int64_t>(to_caret) - from_caret;
    const std::int64_t count_delta =
        static_cast<std::int64_t>(to_count) - from_count;
    if (caret_delta == 0 && count_delta == 0)
      return true;
    if (state == State::Settled)
      return false;
    if (state == State::GapOpened) {
      if (allow_settle && caret_delta == 1 && count_delta == 0 &&
          to_caret == to_count && to_count > 0) {
        state = State::Settled;
        return true;
      }
      return false;
    }
    if (allow_growth && caret_delta > 0 && count_delta == caret_delta) {
      state = State::Growing;
      return true;
    }
    if (allow_opening && caret_delta == 0 && count_delta == 1 &&
        from_caret == from_count) {
      state = State::GapOpened;
      gap_opened = true;
      return true;
    }
    if (state == State::Initial && allow_settle && caret_delta == 1 &&
        count_delta == 0 && to_caret == to_count && to_count > 0) {
      state = State::Settled;
      return true;
    }
    return false;
  }

  bool apply_summary(std::int32_t initial_caret, std::int32_t initial_count,
                     std::int32_t final_caret, std::int32_t final_count,
                     bool witnessed_gap_opening, bool allow_gap) noexcept {
    if (initial_caret < 0 || initial_count < 0 ||
        initial_caret > initial_count || final_caret < 0 || final_count < 0 ||
        final_caret > final_count)
      return false;
    if (!witnessed_gap_opening)
      return step(initial_caret, initial_count, final_caret, final_count, true,
                  false, allow_gap);
    if (!allow_gap || final_count <= 0)
      return false;
    const std::int32_t n = final_count - 1;
    if (initial_caret != initial_count || initial_caret > n ||
        (final_caret != n && final_caret != final_count))
      return false;
    return step(initial_caret, initial_count, n, n, true, false, false) &&
           step(n, n, n, final_count, false, true, false) &&
           step(n, final_count, final_caret, final_count, false, false, true);
  }
};

inline std::string terminal_editor_token(const char *helper, std::uint64_t epoch,
                                         const char *registry, const char *provider,
                                         const char *object, std::uint64_t focus,
                                         std::uint32_t pid) {
  auto *identity = g_variant_ref_sink(g_variant_new(
      "(stssotuu)", helper, epoch, registry, provider, object, focus, pid, 60U));
  auto *hash = g_compute_checksum_for_data(
      G_CHECKSUM_SHA256, static_cast<const guchar *>(g_variant_get_data(identity)),
      g_variant_get_size(identity));
  std::string token{hash};
  g_free(hash);
  g_variant_unref(identity);
  return token;
}

struct AccessibleObservation {
  AccessibleObservation() = default;
  explicit AccessibleObservation(AccessibleStatus value) : status(value) {}
  AccessibleStatus status = AccessibleStatus::Unavailable;
  std::uint64_t bus_epoch = 0, focus_generation = 0, observed_us = 0;
  std::uint32_t provider_pid = 0;
  std::string registry_owner, provider, object = "/", token;
  std::int32_t caret = -1, selection_start = -1, selection_end = -1;
  std::int32_t character_count = -1, initial_caret = -1;
  std::int32_t initial_character_count = -1;
  bool typing_gap_opened = false;
  bool terminal_child = false;
  std::string selection_object = "/";
  std::int32_t selection_start_offset = -1;
  AccessibleRange range;
  GVariant *wire(std::string_view helper, AccessibleScope scope,
                 bool include_selection_position = false,
                 bool include_typing_span = false) const;
};

// Desktop-user GMainContext only; never initializes libatspi or mutates text.
class AccessibleContext {
public:
  using Completion = std::function<void(AccessibleObservation)>;
  AccessibleContext(GDBusConnection *session, std::string helper,
                    std::uint32_t uid);
  ~AccessibleContext();
  AccessibleContext(const AccessibleContext &) = delete;
  AccessibleContext &operator=(const AccessibleContext &) = delete;
  void observe(AccessibleRequest request, Completion completion);
  void cancel();
  void cancel_observation();

private:
  struct State;
  std::shared_ptr<State> state_;
};

} // namespace punto
