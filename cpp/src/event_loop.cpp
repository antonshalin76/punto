/**
 * @file event_loop.cpp
 * @brief Реализация главного цикла обработки событий
 */

#include "punto/event_loop.hpp"
#include "punto/accessible_context.hpp"

#include "punto/key_entry_text.hpp"
#include "punto/logger.hpp"
#include "punto/scancode_map.hpp"
#include "punto/sound_manager.hpp"
#include "punto/undo_detector.hpp"
#include <glib.h>

#include <glib.h>

#include <algorithm>
#include <cctype>
#include <cerrno>
#include <condition_variable>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <fcntl.h>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <limits>
#include <mutex>
#include <poll.h>
#include <sys/random.h>
#include <system_error>
#include <thread>
#include <unistd.h>

namespace punto {

namespace {

#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
extern "C" void punto_e2e_after_x11_session_commit(const char *session_id);
extern "C" bool punto_e2e_hold_word_result(bool contextual);
#endif

constexpr std::uint64_t kTaskIdFenceStride = 1024;
constexpr auto kControlPlanePollInterval = std::chrono::seconds{2};
constexpr auto kRuntimeShutdownDeadline = std::chrono::seconds{3};
constexpr auto kOutputWriteTimeout = std::chrono::seconds{2};
constexpr std::size_t kMacroEventCapacity = 4096;
constexpr auto kFrameCoalesceBudget = std::chrono::milliseconds{4};
constexpr auto kAutoInputQuiet = std::chrono::milliseconds{30};
constexpr auto kTabReleaseReserve = std::chrono::milliseconds{50};
constexpr auto kUndoWindow = std::chrono::milliseconds{2500};

#if defined(PUNTO_DELIVERED_TRIGGER_PROTOTYPE)
bool is_source_private_control(const input_event &event) noexcept {
  return event.type == EV_MSC && event.code == MSC_SERIAL &&
         (static_cast<std::uint32_t>(event.value) & 0xffff0000U) == 0x50550000U;
}
#endif

std::string word_exclusion_key(std::span<const KeyEntry> word) {
  std::string key;
  key.reserve(word.size());
  for (const auto &entry : word) {
    if (entry.code >= kScancodeToChar.size())
      return {};
    const char character = kScancodeToChar[entry.code];
    if (character == '\0')
      return {};
    key += character;
  }
  return key;
}

bool same_typing_context(const X11Session::KeyboardObservation &history,
                         const X11Session::KeyboardObservation &current) {
  return history.session_generation == current.session_generation &&
         history.focus_window == current.focus_window &&
         history.pointer_x == current.pointer_x &&
         history.pointer_y == current.pointer_y &&
         history.pointer_buttons == current.pointer_buttons;
}

KeyEntry normalize_caps(KeyEntry key, int layout, bool caps) {
  if (caps) {
    const KeyEntry unshifted{key.code, false};
    const auto text =
        key_entries_to_visible_text_checked(std::span{&unshifted, 1}, layout);
    if (text && count_letters(*text).second != 0)
      key.shifted = !key.shifted;
  }
  return key;
}

bool exact_modifier_active(const ModifierState &state,
                           ScanCode configured) noexcept {
  const unsigned int active = static_cast<unsigned int>(state.left_shift) +
                              static_cast<unsigned int>(state.right_shift) +
                              static_cast<unsigned int>(state.left_ctrl) +
                              static_cast<unsigned int>(state.right_ctrl) +
                              static_cast<unsigned int>(state.left_alt) +
                              static_cast<unsigned int>(state.right_alt) +
                              static_cast<unsigned int>(state.left_meta) +
                              static_cast<unsigned int>(state.right_meta);
  if (active != 1U) {
    return false;
  }
  switch (configured) {
  case KEY_LEFTSHIFT:
    return state.left_shift;
  case KEY_RIGHTSHIFT:
    return state.right_shift;
  case KEY_LEFTCTRL:
    return state.left_ctrl;
  case KEY_RIGHTCTRL:
    return state.right_ctrl;
  case KEY_LEFTALT:
    return state.left_alt;
  case KEY_RIGHTALT:
    return state.right_alt;
  case KEY_LEFTMETA:
    return state.left_meta;
  case KEY_RIGHTMETA:
    return state.right_meta;
  default:
    return false;
  }
}

void apply_modifier_state(ModifierState &state, ScanCode code,
                          bool pressed) noexcept {
  switch (code) {
  case KEY_LEFTSHIFT:
    state.left_shift = pressed;
    break;
  case KEY_RIGHTSHIFT:
    state.right_shift = pressed;
    break;
  case KEY_LEFTCTRL:
    state.left_ctrl = pressed;
    break;
  case KEY_RIGHTCTRL:
    state.right_ctrl = pressed;
    break;
  case KEY_LEFTALT:
    state.left_alt = pressed;
    break;
  case KEY_RIGHTALT:
    state.right_alt = pressed;
    break;
  case KEY_LEFTMETA:
    state.left_meta = pressed;
    break;
  case KEY_RIGHTMETA:
    state.right_meta = pressed;
    break;
  default:
    break;
  }
}

bool plain_ctrl(const ModifierState &state) noexcept {
  return state.any_ctrl() && !state.any_shift() && !state.any_alt() &&
         !state.any_meta();
}

void track_protected_ctrl(std::bitset<2> &owned, const input_event &event,
                          bool protected_capture) noexcept {
  if (event.code != KEY_LEFTCTRL && event.code != KEY_RIGHTCTRL)
    return;
  const bool right = event.code == KEY_RIGHTCTRL;
  if (event.value == 0)
    owned.reset(right);
  else if (protected_capture && event.value == 1)
    owned.set(right);
}

std::uint64_t make_daemon_epoch() noexcept {
  std::uint64_t epoch = 0;
  ssize_t count = 0;
  do {
    count = ::getrandom(&epoch, sizeof(epoch), GRND_NONBLOCK);
  } while (count < 0 && errno == EINTR);
  if (count == static_cast<ssize_t>(sizeof(epoch)) && epoch != 0) {
    return epoch;
  }
  static std::atomic<std::uint64_t> sequence{0};
  const auto tick = std::chrono::steady_clock::now().time_since_epoch().count();
  epoch = static_cast<std::uint64_t>(tick) ^
          (static_cast<std::uint64_t>(::getpid()) << 32U) ^
          sequence.fetch_add(1, std::memory_order_relaxed);
  return epoch == 0 ? 1 : epoch;
}

class ShutdownDeadlineGuard {
public:
  ShutdownDeadlineGuard(std::chrono::milliseconds timeout, const char *phase)
      : state_{std::make_shared<State>()}, watcher_{[state = state_, timeout] {
          std::unique_lock<std::mutex> lock{state->mutex};
          if (state->cv.wait_for(lock, timeout,
                                 [&state] { return state->complete; })) {
            return;
          }
          // The timed-out phase may own every runtime lock, including an
          // iostream or a full stderr pipe. _Exit is the only bounded action.
          std::_Exit(3);
        }} {}

  ShutdownDeadlineGuard(const ShutdownDeadlineGuard &) = delete;
  ShutdownDeadlineGuard &operator=(const ShutdownDeadlineGuard &) = delete;

  ~ShutdownDeadlineGuard() { complete(); }

  void complete() noexcept {
    if (!state_) {
      return;
    }
    {
      std::lock_guard<std::mutex> lock{state_->mutex};
      state_->complete = true;
    }
    state_->cv.notify_all();
    if (watcher_.joinable()) {
      watcher_.join();
    }
    state_.reset();
  }

private:
  struct State {
    std::mutex mutex;
    std::condition_variable cv;
    bool complete = false;
  };

  std::shared_ptr<State> state_;
  std::thread watcher_;
};

template <typename Function>
bool run_shutdown_phase(const char *name, Function &&function) noexcept {
  try {
    ShutdownDeadlineGuard deadline{kRuntimeShutdownDeadline, name};
    try {
      std::forward<Function>(function)();
      deadline.complete();
      return true;
    } catch (...) {
      deadline.complete();
      return false;
    }
  } catch (...) {
    // Diagnostics are deliberately omitted here: even write(2) can block on
    // a full pipe, defeating the shutdown guarantee.
    std::_Exit(3);
  }
}

enum class ReadEventStatus {
  Ok,
  Eof,
  Again,
  Truncated,
  Error,
};

ReadEventStatus
read_input_event(int fd, input_event &ev,
                 std::span<std::uint8_t, sizeof(input_event)> frame,
                 std::size_t &frame_size) {
  if (frame_size >= frame.size()) {
    frame_size = 0;
    errno = EOVERFLOW;
    return ReadEventStatus::Error;
  }

  const ssize_t n =
      ::read(fd, frame.data() + frame_size, frame.size() - frame_size);
  if (n > 0) {
    frame_size += static_cast<std::size_t>(n);
    if (frame_size != frame.size()) {
      return ReadEventStatus::Again;
    }
    std::memcpy(&ev, frame.data(), sizeof(ev));
    frame_size = 0;
    return ReadEventStatus::Ok;
  }
  if (n == 0) {
    if (frame_size == 0) {
      return ReadEventStatus::Eof;
    }
    frame_size = 0;
    return ReadEventStatus::Truncated;
  }
  if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK) {
    return ReadEventStatus::Again;
  }
  return ReadEventStatus::Error;
}

void drain_fd(int fd) {
  if (fd < 0) {
    return;
  }

  std::array<char, 32> buffer{};
  while (true) {
    const ssize_t n = ::read(fd, buffer.data(), buffer.size());
    if (n > 0) {
      continue;
    }
    if (n < 0 && errno == EINTR) {
      continue;
    }
    break;
  }
}

std::string trim_newline(std::string value) {
  while (!value.empty() && (value.back() == '\n' || value.back() == '\r' ||
                            value.back() == '\0')) {
    value.pop_back();
  }
  return value;
}

bool is_numeric_component(std::string_view value) {
  return !value.empty() &&
         std::all_of(value.begin(), value.end(),
                     [](unsigned char ch) { return std::isdigit(ch) != 0; });
}

std::string read_proc_comm_bounded(const std::filesystem::path &path) {
  const int fd =
      ::open(path.c_str(), O_RDONLY | O_CLOEXEC | O_NONBLOCK | O_NOFOLLOW);
  if (fd < 0) {
    return {};
  }
  std::array<char, 64> bytes{};
  const ssize_t count = ::read(fd, bytes.data(), bytes.size());
  const int saved_errno = errno;
  ::close(fd);
  errno = saved_errno;
  if (count <= 0 || static_cast<std::size_t>(count) == bytes.size()) {
    return {};
  }
  return trim_newline(
      std::string{bytes.data(), static_cast<std::size_t>(count)});
}

ConfigLoadOutcome config_load_failure(std::filesystem::path path,
                                      ConfigResult result,
                                      std::string message) {
  ConfigLoadOutcome outcome;
  outcome.used_path = std::move(path);
  outcome.result = result;
  outcome.error = std::move(message);
  return outcome;
}

ConfigLoadOutcome load_config_from_authorized_roots(
    const std::filesystem::path &system_root,
    const std::optional<std::filesystem::path> &user_root,
    const std::string &requested_path) {
  const std::filesystem::path system_path{std::string{kConfigPath}};
  if (!requested_path.empty()) {
    const std::filesystem::path requested{requested_path};
    const std::array<std::optional<std::filesystem::path>, 2> roots{system_root,
                                                                    user_root};
    for (const auto &root : roots) {
      if (!root) {
        continue;
      }
      RestrictedConfigLoadOutcome candidate =
          load_config_beneath_checked(*root, requested);
      if (!candidate.path_allowed) {
        continue;
      }
      if (candidate.load.result == ConfigResult::FileNotFound) {
        return config_load_failure(requested, ConfigResult::InvalidValue,
                                   "Invalid path");
      }
      return std::move(candidate.load);
    }
    return config_load_failure(requested, ConfigResult::InvalidValue,
                               "Invalid path");
  }

  if (user_root) {
    RestrictedConfigLoadOutcome user =
        load_config_beneath_checked(*user_root, *user_root / "config.yaml");
    if (!user.path_allowed) {
      return config_load_failure(*user_root / "config.yaml",
                                 ConfigResult::InvalidValue, "Invalid path");
    }
    if (user.load.result != ConfigResult::FileNotFound) {
      return std::move(user.load);
    }
  }

  RestrictedConfigLoadOutcome system =
      load_config_beneath_checked(system_root, system_path);
  if (!system.path_allowed) {
    return config_load_failure(system_path, ConfigResult::InvalidValue,
                               "Invalid path");
  }
  return std::move(system.load);
}

bool path_is_beneath(const std::filesystem::path &path,
                     const std::filesystem::path &root) {
  const std::filesystem::path relative =
      path.lexically_normal().lexically_relative(root.lexically_normal());
  if (relative.empty()) {
    return false;
  }
  const auto first = relative.begin();
  return first != relative.end() && *first != "..";
}

bool same_config_authority(const X11SessionInfo &left,
                           const X11SessionInfo &right) noexcept {
  return left.session_id == right.session_id &&
         left.username == right.username && left.uid == right.uid &&
         left.gid == right.gid && left.home_dir == right.home_dir &&
         left.xdg_config_home == right.xdg_config_home;
}

DictionaryLoadOutcome load_system_dictionary() {
  DictionaryLoadOutcome outcome;
  auto dictionary = std::make_unique<Dictionary>();
  outcome.result =
      dictionary->initialize_bounded(DictionaryLoadSpec::system_default());
  if (outcome.result == DictionaryLoadResult::Ok) {
    outcome.dictionary = std::move(dictionary);
  }
  return outcome;
}

const char *dictionary_load_result_name(DictionaryLoadResult result) noexcept {
  switch (result) {
  case DictionaryLoadResult::Ok:
    return "ok";
  case DictionaryLoadResult::NoUsableSource:
    return "no-source";
  case DictionaryLoadResult::Oversize:
    return "oversize";
  case DictionaryLoadResult::Malformed:
    return "malformed";
  case DictionaryLoadResult::IoError:
    return "io-error";
  }
  return "unknown";
}

} // namespace

std::size_t event_loop_detail::count_running_punto_daemons(
    const std::filesystem::path &proc_root, std::size_t max_numeric_candidates,
    std::chrono::milliseconds time_budget) {
  const std::string self_comm = read_proc_comm_bounded(proc_root / "self/comm");
  const auto deadline = std::chrono::steady_clock::now() + time_budget;
  const std::size_t conservative_fallback = std::max<std::size_t>(
      std::thread::hardware_concurrency(), static_cast<unsigned int>(1));
  std::size_t candidates = 0;
  std::size_t count = 0;

  std::error_code error;
  for (const auto &entry :
       std::filesystem::directory_iterator(proc_root, error)) {
    if (error) {
      return std::max(count, conservative_fallback);
    }
    const std::string pid_name = entry.path().filename().string();
    if (!is_numeric_component(pid_name)) {
      continue;
    }
    if (candidates >= max_numeric_candidates ||
        std::chrono::steady_clock::now() >= deadline) {
      return std::max(count, conservative_fallback);
    }
    ++candidates;

    const std::string comm = read_proc_comm_bounded(entry.path() / "comm");
    if (comm == "punto-daemon" || (!self_comm.empty() && comm == self_comm)) {
      ++count;
    }
  }
  if (error) {
    return std::max(count, conservative_fallback);
  }
  return std::max<std::size_t>(count, 1);
}

EventLoop::EventLoop(Config config, X11Session::ProbeFunction x11_probe,
                     ConfigLoaderFunction config_loader,
                     DictionaryLoaderFunction dictionary_loader)
    : config_{std::make_shared<Config>(std::move(config))},
      x11_session_{std::make_unique<X11Session>(std::move(x11_probe))},
      config_loader_state_{std::make_shared<ConfigLoaderState>()},
      dictionary_loader_state_{std::make_shared<DictionaryLoaderState>()},
      daemon_epoch_{make_daemon_epoch()} {
  runtime_auto_enabled_ = config_->auto_switch.enabled;
  config_loader_state_->loader =
      config_loader ? std::move(config_loader)
                    : ConfigLoaderFunction{load_config_from_authorized_roots};
  dictionary_loader_state_->loader =
      dictionary_loader ? std::move(dictionary_loader)
                        : DictionaryLoaderFunction{load_system_dictionary};
}

EventLoop::~EventLoop() { shutdown_runtime(); }

void EventLoop::set_stop_signal_fd(int fd) noexcept { stop_signal_fd_ = fd; }

bool EventLoop::set_ingress_transport(
    std::unique_ptr<XorgInputTransport> transport, int ready_fd,
    std::string display, std::uint32_t desktop_uid) noexcept {
  if (!transport || ready_fd < 0 ||
      !x11_session_->constrain_to_target(std::move(display), desktop_uid)) {
    return false;
  }
  ingress_transport_ = std::move(transport);
  ingress_ready_fd_ = ready_fd;
  return true;
}

EventLoop::CapturedEvent EventLoop::capture_event(
    const input_event &event, std::chrono::steady_clock::time_point deadline) {
  CapturedEvent captured{};
  static_cast<input_event &>(captured) = event;
  captured.source_index = next_capture_source_index_;
  captured.captured_during_protected_undo = protected_undo_active_;
  if (event.type == EV_KEY && event.code == KEY_PAUSE && event.value == 1) {
    // Frame dispatch and a held Tab can both outlive the original target.
    captured.pause_deadline =
        std::chrono::steady_clock::now() + kEditorOriginWindow;
    const bool pending_paste = word_editor_ && word_editor_->has_pending_paste();
    if (macro_active_ || protected_undo_active_ || pending_paste) {
      auto &origin = captured.protected_pause_origin.emplace();
      if (word_editor_) {
        if (macro_active_)
          origin.editor_token = word_editor_->active_editor_token();
        // A new macro waiting for retirement has not observed its own editor yet.
        if (origin.editor_token.empty() && pending_paste)
          origin.editor_token = pending_paste_editor_token_;
        if (!origin.editor_token.empty())
          origin.selection = word_editor_->selection_origin(deadline);
      }
    } else if (word_editor_ && !ingress_transport_) {
      // The preceding Ctrl+A can still be queued. Preserve the original
      // observation here and resolve the forwarded chord in dispatch order.
      captured.selection_watch = word_editor_->watch_selection_for_select_all();
      captured.primary_empty =
          captured.selection_watch && !word_editor_->watch_selection();
    }
  }
  if (next_capture_source_index_ == UINT32_MAX) {
    fail_input_pipeline();
  } else if (event.type == EV_SYN && event.code == SYN_REPORT) {
    next_capture_source_index_ = 0;
  } else {
    ++next_capture_source_index_;
  }
  return captured;
}

void EventLoop::handle_captured_event(const CapturedEvent &event) {
  const auto previous = current_source_index_;
  current_source_index_ = event.source_index;
  handle_event(event);
  current_source_index_ = previous;
}

void EventLoop::emit_captured_event(const CapturedEvent &event) {
  const auto previous = current_source_index_;
  current_source_index_ = event.source_index;
  emit_passthrough_event(event);
  current_source_index_ = previous;
}

bool EventLoop::start_config_loader() noexcept {
  if (config_loader_thread_.joinable()) {
    return true;
  }
  try {
    const auto state = config_loader_state_;
    config_loader_thread_ = std::thread{[state] {
      while (true) {
        ConfigLoadTask task;
        {
          std::unique_lock<std::mutex> lock{state->mutex};
          state->condition.wait(lock, [&] {
            return state->stop_requested || state->request.has_value();
          });
          if (state->stop_requested) {
            state->exited = true;
            state->condition.notify_all();
            return;
          }
          task = std::move(*state->request);
          state->request.reset();
        }

        ConfigLoadOutcome outcome;
        bool used_promotion_fallback = false;
        try {
          outcome = state->loader(task.system_root, task.user_root,
                                  task.requested_path);
          if (task.promotion_reconciliation && !task.requested_path.empty() &&
              outcome.result != ConfigResult::Ok) {
            used_promotion_fallback = true;
            outcome = state->loader(task.system_root, task.user_root, {});
          }
        } catch (...) {
          outcome =
              config_load_failure(task.requested_path, ConfigResult::IoError,
                                  "Config loader failure");
        }

        {
          std::lock_guard<std::mutex> lock{state->mutex};
          if (state->stop_requested) {
            state->exited = true;
            state->condition.notify_all();
            return;
          }
          state->completion = ConfigLoadCompletion{
              std::move(task), std::move(outcome), used_promotion_fallback};
        }
        state->condition.notify_all();
      }
    }};
    return true;
  } catch (...) {
    return false;
  }
}

bool EventLoop::stop_config_loader(std::chrono::milliseconds timeout) noexcept {
  const auto state = config_loader_state_;
  if (!state || !config_loader_thread_.joinable()) {
    return true;
  }
  {
    std::lock_guard<std::mutex> lock{state->mutex};
    state->stop_requested = true;
    state->request.reset();
  }
  state->condition.notify_all();

  bool exited = false;
  {
    std::unique_lock<std::mutex> lock{state->mutex};
    exited =
        state->condition.wait_for(lock, timeout, [&] { return state->exited; });
  }
  if (exited) {
    config_loader_thread_.join();
  } else {
    config_loader_thread_.detach();
  }
  return exited;
}

bool EventLoop::start_dictionary_loader() noexcept {
  if (dictionary_loader_thread_.joinable()) {
    return true;
  }
  try {
    const auto state = dictionary_loader_state_;
    dictionary_load_pending_ = true;
    dictionary_loader_thread_ = std::thread{[state] {
      DictionaryLoadOutcome outcome;
      try {
        outcome = state->loader();
      } catch (...) {
        outcome.result = DictionaryLoadResult::IoError;
      }

      {
        std::lock_guard<std::mutex> lock{state->mutex};
        if (!state->stop_requested) {
          state->completion = std::move(outcome);
        }
        state->exited = true;
      }
      state->condition.notify_all();
    }};
    return true;
  } catch (...) {
    dictionary_load_pending_ = false;
    return false;
  }
}

bool EventLoop::stop_dictionary_loader(
    std::chrono::milliseconds timeout) noexcept {
  const auto state = dictionary_loader_state_;
  if (!state || !dictionary_loader_thread_.joinable()) {
    return true;
  }
  {
    std::lock_guard<std::mutex> lock{state->mutex};
    state->stop_requested = true;
  }
  state->condition.notify_all();

  bool exited = false;
  {
    std::unique_lock<std::mutex> lock{state->mutex};
    exited =
        state->condition.wait_for(lock, timeout, [&] { return state->exited; });
  }
  if (exited) {
    dictionary_loader_thread_.join();
  } else {
    dictionary_loader_thread_.detach();
  }
  return exited;
}

void EventLoop::poll_dictionary_load_completion() {
  std::optional<DictionaryLoadOutcome> completion;
  {
    std::lock_guard<std::mutex> lock{dictionary_loader_state_->mutex};
    if (dictionary_loader_state_->completion) {
      completion = std::move(dictionary_loader_state_->completion);
      dictionary_loader_state_->completion.reset();
    }
  }
  if (!completion) {
    return;
  }

  dictionary_load_pending_ = false;
  if (completion->result != DictionaryLoadResult::Ok ||
      !completion->dictionary || !completion->dictionary->is_ready()) {
    const DictionaryLoadResult failure =
        completion->result == DictionaryLoadResult::Ok
            ? DictionaryLoadResult::IoError
            : completion->result;
    analysis_health_.fail();
    exit_code_ = exit_code_ == 0 ? 2 : exit_code_;
    std::cerr << "[punto] FATAL: dictionary initialization failed: "
              << dictionary_load_result_name(failure) << "\n";
    request_stop();
    return;
  }

  dictionary_ =
      std::shared_ptr<const Dictionary>{std::move(completion->dictionary)};
  analysis_pool_ = std::make_unique<AnalysisWorkerPool>(*dictionary_);
  analysis_pool_->start(analysis_thread_budget_.worker_threads);
  analysis_health_.mark_progress();
  std::cerr << "[punto] Analysis pool ready with dictionary\n";
}

bool EventLoop::initialize() {
  if (initialized_) {
    return true;
  }

  undo_detector_ = std::make_unique<UndoDetector>();

  if (!start_config_loader()) {
    exit_code_ = 2;
    return false;
  }

  if (!start_dictionary_loader()) {
    exit_code_ = 2;
    analysis_health_.fail();
    return false;
  }

  const int output_flags = ::fcntl(STDOUT_FILENO, F_GETFL);
  if (output_flags < 0 ||
      (!(output_flags & O_NONBLOCK) &&
       ::fcntl(STDOUT_FILENO, F_SETFL, output_flags | O_NONBLOCK) != 0)) {
    exit_code_ = 3;
    return false;
  }

  // Session/account discovery may enter NSS. It always starts on the bounded
  // background refresh lane; keyboard passthrough and shutdown stay live.
  if (ingress_transport_) {
    // The authenticated producer can be ready on a private fixture server.
    // No desktop observation or write lease is inferred from that transport.
    x11_health_.degrade();
  } else {
    x11_refresh_pending_ = x11_session_->start_background_refresh();
    x11_health_.degrade();
  }

  const bool control_plane_lease_acquired = control_plane_lease_.try_acquire();
  const bool control_plane_ready = control_plane_lease_acquired &&
                                   reconcile_control_plane_before_promotion();
  control_plane_primary_.store(control_plane_ready, std::memory_order_release);
  if (control_plane_ready) {
    std::cerr << "[punto] Control plane role: primary\n";
  } else if (control_plane_lease_acquired) {
    std::cerr << "[punto] Control plane role: promotion pending authoritative "
                 "state\n";
  } else {
    std::cerr << "[punto] Control plane role: secondary\n";
    sync_control_plane_from_shared_state(/*force=*/true);
  }

  // Compute the worker budget now; the pool starts only after the immutable
  // dictionary snapshot reaches the event-loop thread.
  {
    auto cfg = std::atomic_load(&config_);
    analysis_thread_budget_ = compute_analysis_thread_budget(
        std::thread::hardware_concurrency(),
        event_loop_detail::count_running_punto_daemons(),
        cfg->runtime.analysis_threads,
        cfg->runtime.max_analysis_threads_per_daemon);

    std::cerr << "[punto] Analysis pool budget: "
              << analysis_thread_budget_.worker_threads << " threads ("
              << (analysis_thread_budget_.manual_override ? "fixed" : "auto")
              << ", daemons=" << analysis_thread_budget_.daemon_count
              << ", max_per_daemon="
              << cfg->runtime.max_analysis_threads_per_daemon << ")\n";
  }

  std::cerr << "[punto] Предупреждение: X11-наблюдение пока недоступно "
               "(нет активной user-сессии или недоступен "
               "DISPLAY/XAUTHORITY).\n"
            << "[punto] Наблюдение автоматически перепривяжется после "
               "появления user-сессии.\n";
  const X11SessionInfo info = x11_session_->info();
  if (!wayland_warning_emitted_ && !info.wayland_display.empty()) {
    wayland_warning_emitted_ = true;
    std::cerr << "[punto] WARN: Wayland session detected, X11 layout "
                 "observation unavailable until X11 appears.\n";
  }

  if (control_plane_primary_.load(std::memory_order_acquire)) {
    if (!start_primary_ipc_server()) {
      std::cerr << "[punto] Warning: primary IPC server failed to start. "
                   "Tray control will be unavailable.\n";
    } else {
      publish_control_plane_state(/*bump_config_generation=*/true,
                                  /*bump_status_generation=*/true, *config_,
                                  runtime_auto_enabled_);
    }
  } else if (!start_primary_ipc_server()) {
    std::cerr << "[punto] Warning: secondary diagnostic IPC server failed "
                 "to start\n";
  } else {
    std::cerr << "[punto] Secondary daemon: primary control plus "
                 "instance-local diagnostic IPC available\n";
  }

  initialized_ = true;
  return true;
}

void EventLoop::request_stop() noexcept {
  stop_requested_.store(true, std::memory_order_relaxed);
}

int EventLoop::run() {
  if (!initialize()) {
    if (ingress_ready_fd_ >= 0) {
      ::close(ingress_ready_fd_);
      ingress_ready_fd_ = -1;
    }
    std::cerr << "[punto] Failed to initialize event loop\n";
    return exit_code_ != 0 ? exit_code_ : 2;
  }

  if (ingress_transport_) {
    constexpr char kReady = 'R';
    const bool ready =
        ingress_ready_fd_ >= 0 && ::write(ingress_ready_fd_, &kReady, 1) == 1;
    if (ingress_ready_fd_ >= 0)
      ::close(ingress_ready_fd_);
    ingress_ready_fd_ = -1;
    if (!ready) {
      fail_input_pipeline();
      shutdown_runtime();
      return 3;
    }
  }

  std::cerr << "[punto] Startup layout group: " << current_layout_ << "\n";

  input_event ev{};

  pollfd pfd{STDIN_FILENO, POLLIN, 0};

  // Время последней проверки/обновления X11-сессии.
  // Нужен для фикса "прилипание к GDM" на буте и корректной работы после
  // logout/login.
  auto last_x11_check_time = std::chrono::steady_clock::now();
  constexpr auto kX11CheckInterval = std::chrono::seconds{3};

  bool x11_wait_log_emitted = false;

  auto rebuild_x11_deps = [&]() {
    reset_async_state();
    buffer_.reset_all();
    word_editor_ = std::make_unique<WordEditor>(
        *x11_session_,
        [this](auto deadline) { return wait_and_buffer(deadline); },
        [this](auto deadline) { return macro_input_idle(deadline); },
        [this](const PrintableKeys &printable) {
          return macro_can_complete_space(printable);
        },
        [this](auto deadline, int peer_fd, short peer_events) {
          return wait_and_buffer(deadline, peer_fd, peer_events);
        });
    sound_manager_ =
        std::make_unique<SoundManager>(*x11_session_, config_->sound);
    // A GUI-session change may alter the authorized ~/.config source. Keep a
    // generation-owned intent when another load is still in flight so the
    // latest session is re-read after that obsolete work completes.
    request_x11_config_reload();

    const X11SessionInfo info = x11_session_->info();
    if (info.observed_keyboard_layout == 0 ||
        info.observed_keyboard_layout == 1) {
      current_layout_ = info.observed_keyboard_layout;
    }
    std::cerr << "[punto] X11 session: id=" << info.session_id
              << " user=" << info.username << " display=" << info.display
              << "\n";

    std::cerr << "[punto] X11 observation refreshed, layout: "
              << (current_layout_ == 0 ? "EN" : "RU") << "\n";
    x11_dependencies_ready_ = true;
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    punto_e2e_after_x11_session_commit(info.session_id.c_str());
#endif
    wayland_warning_emitted_ = false;
  };

  auto teardown_x11_deps = [&]() {
    reset_async_state();
    buffer_.reset_all();
    if (word_editor_)
      word_editor_->reset();
    sound_manager_.reset();
    x11_dependencies_ready_ = false;
    ++x11_config_generation_;
    pending_x11_config_generation_.reset();
    // Keep the last observed layout only for diagnostic analysis.
  };

  // Главный цикл: проверяем флаг остановки на каждой итерации
  while (!stop_requested_.load(std::memory_order_relaxed)) {
    if (ingress_transport_ && ingress_transport_->terminal_failure()) {
      std::cerr << "[punto] ingress server terminal outcome or disconnect\n";
      fail_input_pipeline();
      break;
    }
    drain_pending_events();
    poll_dictionary_load_completion();
    poll_config_load_completion();
    service_ipc_commands();
    poll_config_load_completion();
    observe_ipc_fatal();
    if (stop_requested_.load(std::memory_order_relaxed)) {
      break;
    }

    // Периодически проверяем, не сменилась ли активная user-сессия.
    // Используем фоновый refresh чтобы не блокировать обработку клавиатуры.
    {
      const auto now = std::chrono::steady_clock::now();

      if (last_control_plane_poll_.time_since_epoch().count() == 0 ||
          now - last_control_plane_poll_ >= kControlPlanePollInterval) {
        last_control_plane_poll_ = now;
        if (undo_detector_)
          undo_detector_->load_from_file();
        if (!control_plane_primary_.load(std::memory_order_acquire)) {
          maybe_promote_to_control_plane_primary();
          if (!control_plane_primary_.load(std::memory_order_acquire)) {
            sync_control_plane_from_shared_state(/*force=*/false);
          }
        } else if ((!ipc_server_ || !ipc_server_->is_running()) &&
                   (!ipc_server_ || !ipc_server_->fatal_reason().has_value())) {
          // Primary без IPC (например, при промоушене сокет ещё держал
          // умирающий процесс) — иначе управление из трея потеряно навсегда.
          if (start_primary_ipc_server()) {
            std::cerr << "[punto] Primary IPC server recovered\n";
            publish_control_plane_state(/*bump_config_generation=*/true,
                                        /*bump_status_generation=*/true,
                                        *config_, runtime_auto_enabled_);
          }
        }
      }

      // Запускаем фоновый refresh если пришло время и нет активного
      if (!ingress_transport_ && !x11_refresh_pending_ &&
          now - last_x11_check_time >= kX11CheckInterval) {
        x11_refresh_pending_ = x11_session_->start_background_refresh();
      }

      // Проверяем результат фонового refresh (неблокирующий poll)
      if (x11_refresh_pending_) {
        // A transient probe failure retains the last known-good snapshot.
        // Only terminal retry exhaustion invalidates it; a later healthy
        // commit publishes a fresh immutable observation snapshot.
        if (!x11_session_->is_valid() && x11_dependencies_ready_) {
          x11_health_.degrade();
          teardown_x11_deps();
        }
        auto result = x11_session_->poll_refresh_result();
        if (result.has_value()) {
          x11_refresh_pending_ = false;
          last_x11_check_time = now;

          if (*result == X11Session::RefreshResult::HealthyUpdated) {
            x11_health_.ready();
            x11_health_.mark_progress();
            rebuild_x11_deps();
          } else if (*result == X11Session::RefreshResult::HealthyUnchanged) {
            x11_health_.ready();
            x11_health_.mark_progress();
            const int observed = x11_session_->info().observed_keyboard_layout;
            if ((observed == 0 || observed == 1) &&
                observed != current_layout_) {
              current_layout_ = observed;
              std::cerr << "[punto] X11 observation refreshed, layout: "
                        << (observed == 0 ? "EN" : "RU") << "\n";
            }
            if (!x11_dependencies_ready_) {
              rebuild_x11_deps();
            }
          } else if (*result == X11Session::RefreshResult::SessionAbsent) {
            x11_health_.degrade();
            teardown_x11_deps();
            std::cerr
                << "[punto] X11 session invalidated (no active user session)\n";
          } else {
            x11_health_.degrade();
            teardown_x11_deps();
            std::cerr << "[punto] X11 session probe failed; observation "
                         "remains unavailable until a healthy refresh\n";
          }
        }
      }
    }

    // Одноразовый лог "ждём user-сессию" (чтобы не спамить в journalctl).
    // На экране логина активна greeter-сессия (Class=greeter) и X11 контекст
    // пользователя ещё недоступен.
    if (!x11_session_->is_valid()) {
      if (!x11_wait_log_emitted) {
        x11_wait_log_emitted = true;
        std::cerr
            << "[punto] X11: активная пользовательская сессия не обнаружена "
               "(возможно экран логина). Ожидаю входа пользователя...\n";
      }
      const X11SessionInfo info = x11_session_->info();
      if (!wayland_warning_emitted_ && !info.wayland_display.empty()) {
        wayland_warning_emitted_ = true;
        std::cerr << "[punto] WARN: Wayland session detected, X11 layout "
                     "observation unavailable; analysis remains read-only.\n";
      }
    } else {
      x11_wait_log_emitted = false;
      wayland_warning_emitted_ = false;
    }

    process_word_observation();

    // Drain completed analysis even while input is idle so health and
    // diagnostic counters stay current.
    process_ready_results();
    flush_unfinished_read_frame();
    process_held_tab();
    if (stop_requested_.load(std::memory_order_relaxed)) {
      break;
    }
    // Drain the captured prefix before admitting new stdin bytes after a macro.
    if (!held_tab_ && !pending_events_.empty()) {
      continue;
    }

    std::array<pollfd, 2> pfds{};
    nfds_t nfds = 1;
    pfds[0] = pollfd{STDIN_FILENO, POLLIN, 0};
    if (macro_input_eof_ ||
        (held_tab_ && pending_events_.size() >= kMacroEventCapacity)) {
      // Stop accepting upstream bytes until the held frame is released.
      // The kernel pipe provides bounded backpressure; do not drop a frame.
      pfds[0].fd = -1;
      pfds[0].events = 0;
    }
    if (stop_signal_fd_ >= 0) {
      pfds[1] = pollfd{stop_signal_fd_, POLLIN, 0};
      nfds = 2;
    }

    int ret = poll(pfds.data(), nfds, 1); // 1ms тик
    if (word_editor_ && ret >= 0) {
      const bool input_idle = ret == 0 && !held_tab_ && pending_events_.empty() &&
                              read_frame_events_.empty() && input_frame_size_ == 0 &&
                              input_frame_accepts_.empty();
      word_editor_->pump(input_idle);
    }

    if (ret > 0) {
      if (stop_signal_fd_ >= 0 && (pfds[1].revents & POLLIN)) {
        drain_fd(stop_signal_fd_);
        request_stop();
        continue;
      }

      pfd = pfds[0];

      // Проверяем флаги закрытия канала или ошибки.
      // POLLHUP возникает когда udevmon закрывает пайп (остановка сервиса).
      // Если установлен POLLIN вместе с POLLHUP, сначала читаем оставшиеся
      // данные.
      if ((pfd.revents & (POLLERR | POLLNVAL)) && !(pfd.revents & POLLIN)) {
        fail_input_pipeline();
        exit_code_ = (exit_code_ == 0) ? 3 : exit_code_;
        if (held_tab_)
          release_held_tab();
        drain_pending_events();
        std::cerr << "[punto] stdin poll failure (revents=0x" << std::hex
                  << pfd.revents << std::dec << ")\n";
        break;
      }
      if ((pfd.revents & POLLHUP) && !(pfd.revents & POLLIN)) {
        macro_input_eof_ = true;
        if (held_tab_) {
          release_held_tab();
          reset_async_state();
          buffer_.reset_all();
        }
        drain_pending_events();
        continue;
      }

      if (pfd.revents & POLLIN) {
        switch (read_input_event(STDIN_FILENO, ev, input_frame_bytes_,
                                 input_frame_size_)) {
        case ReadEventStatus::Ok: {
#if defined(PUNTO_DELIVERED_TRIGGER_PROTOTYPE)
          if (is_source_private_control(ev))
            continue;
#endif
          note_input_event_accepted(ev);
          auto captured = capture_event(ev);
          if (held_tab_) {
            pending_events_.push_back(std::move(captured));
          } else if (read_frame_passthrough_) {
            handle_captured_event(captured);
            if (ev.type == EV_SYN && ev.code == SYN_REPORT) {
              ++input_frame_sequence_;
              note_input_event_committed(ev);
              read_frame_passthrough_ = false;
            }
          } else {
            if (read_frame_events_.empty()) {
              read_frame_started_at_ = std::chrono::steady_clock::now();
            }
            read_frame_events_.push_back(std::move(captured));
            if (read_frame_events_.size() > kMacroEventCapacity) {
              fail_input_pipeline();
              request_stop();
              break;
            }
            if (ev.type == EV_SYN && ev.code == SYN_REPORT) {
              dispatch_read_frame();
            }
          }
          process_ready_results();
          continue;
        }
        case ReadEventStatus::Again:
          continue;
        case ReadEventStatus::Eof:
          macro_input_eof_ = true;
          if (held_tab_) {
            release_held_tab();
            reset_async_state();
            buffer_.reset_all();
          }
          drain_pending_events();
          continue;
        case ReadEventStatus::Truncated:
          fail_input_pipeline();
          exit_code_ = (exit_code_ == 0) ? 3 : exit_code_;
          if (held_tab_)
            release_held_tab();
          drain_pending_events();
          std::cerr << "[punto] stdin closed with an incomplete input_event\n";
          stop_requested_.store(true, std::memory_order_relaxed);
          continue;
        case ReadEventStatus::Error:
        default:
          fail_input_pipeline();
          exit_code_ = (exit_code_ == 0) ? 3 : exit_code_;
          if (held_tab_)
            release_held_tab();
          drain_pending_events();
          std::cerr << "[punto] stdin read failed: " << std::strerror(errno)
                    << "\n";
          stop_requested_.store(true, std::memory_order_relaxed);
          continue;
        }
      }
    }

    if (ret == 0) {
      flush_unfinished_read_frame();
      process_word_observation(/*input_idle=*/true);
      process_held_tab();
      process_pending_word_edit();
      warm_editor_context();
      continue; // timeout
    }

    if (ret < 0) {
      if (errno == EINTR) {
        // Сигнал прервал poll — проверяем флаг остановки на следующей итерации
        continue;
      }
      exit_code_ = (exit_code_ == 0) ? 3 : exit_code_;
      fail_input_pipeline();
      std::cerr << "[punto] poll failed: " << std::strerror(errno) << "\n";
      break;
    }
  }

  shutdown_runtime();
  std::cerr << "[punto] Event loop terminated gracefully\n";
  return exit_code_;
}

void EventLoop::emit_passthrough_event(const input_event &ev) {
  // Pause controls Punto and must never reach the virtual keyboard, even
  // while another edit owns the input window.
  if (ev.type == EV_KEY && ev.code == KEY_PAUSE) {
    return;
  }
  if (defer_frame_output_) {
    return;
  }
  if (ingress_transport_) {
    if (!current_source_index_ || !ingress_frame_sequence_) {
      fail_input_pipeline();
      return;
    }
    if (!ingress_frame_)
      ingress_frame_.emplace(ingress_transport_->stream_epoch(),
                             ingress_frame_sequence_);
    if (!ingress_frame_->append_input(ev, *current_source_index_)) {
      std::cerr << "[punto] ingress rejected an unencodable source event\n";
      fail_input_pipeline();
      return;
    }
    if (ev.type == EV_SYN && ev.code == SYN_REPORT) {
      auto packet = ingress_frame_->finish();
      ingress_frame_.reset();
      if (!packet ||
          !ingress_transport_->submit(*packet, std::chrono::milliseconds{50})) {
        std::cerr << "[punto] ingress frame outcome is not accepted\n";
        fail_input_pipeline();
        return;
      }
      if (ingress_frame_sequence_ == UINT64_MAX) {
        fail_input_pipeline();
        return;
      }
      ++ingress_frame_sequence_;
    }
    return;
  }
  const auto *next = reinterpret_cast<const std::uint8_t *>(&ev);
  std::size_t remaining = sizeof(ev);
  const auto deadline = std::chrono::steady_clock::now() + kOutputWriteTimeout;

  while (remaining > 0) {
    const ssize_t written = ::write(STDOUT_FILENO, next, remaining);
    if (written > 0) {
      next += static_cast<std::size_t>(written);
      remaining -= static_cast<std::size_t>(written);
      continue;
    }
    if (written < 0 && errno == EINTR) {
      continue;
    }
    if (written < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
      const auto now = std::chrono::steady_clock::now();
      if (now < deadline) {
        auto timeout = std::chrono::duration_cast<std::chrono::milliseconds>(
            deadline - now);
        if (timeout.count() == 0) {
          timeout = std::chrono::milliseconds{1};
        }
        pollfd descriptor{STDOUT_FILENO, POLLOUT, 0};
        const int ready =
            ::poll(&descriptor, 1,
                   static_cast<int>(std::min<std::int64_t>(
                       timeout.count(), std::numeric_limits<int>::max())));
        if (ready > 0 && (descriptor.revents & POLLOUT)) {
          continue;
        }
        if (ready < 0 && errno == EINTR) {
          continue;
        }
      }
    }

    fail_input_pipeline();
    exit_code_ = exit_code_ == 0 ? 3 : exit_code_;
    request_stop();
    return;
  }
}

void EventLoop::emit_private_pause(int value) {
  if (!ingress_transport_)
    return;
  if (!current_source_index_ || defer_frame_output_) {
    fail_input_pipeline();
    return;
  }
  if (value == 1 && !pause_down_) {
    if (ingress_request_sequence_ == UINT64_MAX) {
      fail_input_pipeline();
      return;
    }
    const auto action = determine_hotkey_action();
    switch (action) {
    case HotkeyAction::InvertLayoutWord:
      ingress_pause_action_ = PUNTO_ACTION_LAYOUT_WORD;
      break;
    case HotkeyAction::InvertLayoutSelection:
      ingress_pause_action_ = PUNTO_ACTION_LAYOUT_SELECTION;
      break;
    case HotkeyAction::InvertCaseWord:
      ingress_pause_action_ = PUNTO_ACTION_CASE_WORD;
      break;
    case HotkeyAction::InvertCaseSelection:
      ingress_pause_action_ = PUNTO_ACTION_CASE_SELECTION;
      break;
    case HotkeyAction::TranslitSelection:
      ingress_pause_action_ = PUNTO_ACTION_TRANSLIT_SELECTION;
      break;
    case HotkeyAction::NoAction:
      fail_input_pipeline();
      return;
    }
    ingress_pause_request_ = ++ingress_request_sequence_;
    const auto deadline =
        std::chrono::steady_clock::now() + std::chrono::milliseconds{1000};
    ingress_pause_deadline_ns_ = static_cast<std::uint64_t>(
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            deadline.time_since_epoch())
            .count());
    ingress_pause_modifiers_ =
        (held_keys_.test(KEY_LEFTSHIFT)
             ? static_cast<std::uint32_t>(PUNTO_MOD_LEFT_SHIFT)
             : 0U) |
        (held_keys_.test(KEY_RIGHTSHIFT)
             ? static_cast<std::uint32_t>(PUNTO_MOD_RIGHT_SHIFT)
             : 0U) |
        (held_keys_.test(KEY_LEFTCTRL)
             ? static_cast<std::uint32_t>(PUNTO_MOD_LEFT_CTRL)
             : 0U) |
        (held_keys_.test(KEY_RIGHTCTRL)
             ? static_cast<std::uint32_t>(PUNTO_MOD_RIGHT_CTRL)
             : 0U) |
        (held_keys_.test(KEY_LEFTALT)
             ? static_cast<std::uint32_t>(PUNTO_MOD_LEFT_ALT)
             : 0U) |
        (held_keys_.test(KEY_RIGHTALT)
             ? static_cast<std::uint32_t>(PUNTO_MOD_RIGHT_ALT)
             : 0U) |
        (held_keys_.test(KEY_LEFTMETA)
             ? static_cast<std::uint32_t>(PUNTO_MOD_LEFT_META)
             : 0U) |
        (held_keys_.test(KEY_RIGHTMETA)
             ? static_cast<std::uint32_t>(PUNTO_MOD_RIGHT_META)
             : 0U);
  } else if (!ingress_pause_request_ || (value != 0 && value != 2)) {
    return;
  }
  if (!ingress_frame_)
    ingress_frame_.emplace(ingress_transport_->stream_epoch(),
                           ingress_frame_sequence_);
  if (!ingress_frame_->append_pause(
          *current_source_index_, value, ingress_pause_action_,
          ingress_pause_modifiers_, ingress_pause_request_,
          ingress_pause_deadline_ns_)) {
    std::cerr << "[punto] ingress rejected a private Pause record\n";
    fail_input_pipeline();
  }
  if (value == 0) {
    ingress_pause_request_ = 0;
    ingress_pause_deadline_ns_ = 0;
  }
}

void EventLoop::dispatch_read_frame() {
  if (read_frame_events_.empty()) {
    return;
  }
  ++input_frame_sequence_;
  read_frame_started_at_ = {};
  const auto trigger =
      std::find_if(read_frame_events_.begin(), read_frame_events_.end(),
                   [](const input_event &event) {
                     return event.type == EV_KEY && event.code == KEY_TAB &&
                            event.value == 1;
                   });
  const bool single_tab_press =
      trigger != read_frame_events_.end() &&
      std::count_if(
          read_frame_events_.begin(), read_frame_events_.end(),
          [](const input_event &event) { return event.type == EV_KEY; }) == 1;
  const bool eligible =
      !ingress_transport_ && single_tab_press && !held_tab_ &&
      !held_keys_.any() && !modifiers_.any_ctrl() && !modifiers_.any_alt() &&
      !modifiers_.any_meta() && !modifiers_.any_shift() &&
      runtime_auto_enabled_ && analysis_pool_ && word_editor_ &&
      !buffer_.current_word().empty() && x11_session_->is_valid() &&
      !x11_session_->is_wayland_session() && !config_load_pending_;
  if (trigger != read_frame_events_.end()) {
    std::cerr << "[punto] r37_tab_frame eligible=" << eligible
              << " keys=" << held_keys_.any()
              << " word_size=" << buffer_.current_word().size()
              << " auto=" << runtime_auto_enabled_ << '\n';
  }
  if (!eligible) {
    for (const auto &event : read_frame_events_) {
      handle_captured_event(event);
    }
    note_input_event_committed(read_frame_events_.back());
    read_frame_events_.clear();
    protected_undo_buffered_guard_ = false;
    return;
  }
  const auto accepted = input_frame_accepts_.empty()
                            ? std::chrono::steady_clock::now()
                            : input_frame_accepts_.front();
  HeldTabFrame held;
  held.accepted_at = accepted;
  // The one-second limit includes returning the original key after the edit.
  held.deadline = accepted + std::chrono::seconds{1} - kTabReleaseReserve;
  held.events = std::move(read_frame_events_);
  read_frame_events_.clear();
  const auto previous_word_id = next_word_id_;
  defer_frame_output_ = true;
  for (const auto &event : held.events) {
    handle_captured_event(event);
  }
  defer_frame_output_ = false;
  protected_undo_buffered_guard_ = false;
  held.word_id = next_word_id_;
  held_tab_ = std::move(held);
  std::cerr << "[punto] r37_tab_held word_id=" << held_tab_->word_id
            << " previous=" << previous_word_id << '\n';
  if (held_tab_->word_id == previous_word_id) {
    release_held_tab();
  }
}

void EventLoop::flush_unfinished_read_frame() {
  if (held_tab_ || read_frame_passthrough_ || read_frame_events_.empty() ||
      read_frame_started_at_.time_since_epoch().count() == 0 ||
      std::chrono::steady_clock::now() - read_frame_started_at_ <
          (ingress_transport_ ? std::chrono::seconds{2}
                              : kFrameCoalesceBudget)) {
    return;
  }
  if (ingress_transport_) {
    std::cerr << "[punto] ingress source frame ended without SYN_REPORT\n";
    fail_input_pipeline();
    return;
  }
  // A stream may pause before SYN indefinitely. Release accepted events
  // promptly, but deny Tab correction once part of that frame has escaped.
  read_frame_passthrough_ = true;
  for (const auto &event : read_frame_events_) {
    handle_captured_event(event);
  }
  read_frame_events_.clear();
  read_frame_started_at_ = {};
  protected_undo_buffered_guard_ = false;
}

void EventLoop::release_held_tab() {
  if (!held_tab_) {
    return;
  }
  auto events = std::move(held_tab_->events);
  std::cerr << "[punto] r37_tab_release event_count=" << events.size() << '\n';
  held_tab_.reset();
  for (const auto &event : events) {
    emit_captured_event(event);
    if (stop_requested_.load(std::memory_order_relaxed)) {
      break;
    }
  }
  if (!events.empty() && !stop_requested_.load(std::memory_order_relaxed)) {
    note_input_event_committed(events.back());
  }
}

void EventLoop::finish_uncorrected_tab() {
  // Only a native range in this same editor can prove that Tab was literal.
  // Keep its physical keys for Pause, never for deferred autocorrection.
  auto origin = std::move(input_history_editor_token_);
  reset_async_state();
  if (origin.empty() || buffer_.trailing().empty() ||
      buffer_.trailing().back() != KEY_TAB) {
    buffer_.reset_all();
    return;
  }
  input_history_editor_token_ = std::move(origin);
}

void EventLoop::note_input_event_accepted(const input_event &event) {
  if (!input_read_frame_started_) {
    const auto accepted_at = std::chrono::steady_clock::now();
    input_frame_accepts_.push_back(accepted_at);
    if (input_frame_accepts_.size() == 1) {
      input_health_.begin(accepted_at);
    }
    input_read_frame_started_ = true;
  }

  if (event.type == EV_SYN && event.code == SYN_REPORT) {
    input_read_frame_started_ = false;
  }
}

void EventLoop::note_input_event_committed(const input_event &event) {
  if (event.type != EV_SYN || event.code != SYN_REPORT) {
    return;
  }
  if (input_frame_accepts_.empty()) {
    fail_input_pipeline();
    return;
  }

  input_frame_accepts_.pop_front();
  input_health_.mark_progress();
  if (input_frame_accepts_.empty()) {
    input_health_.clear_in_flight();
  } else {
    input_health_.begin(input_frame_accepts_.front());
  }
}

void EventLoop::fail_input_pipeline() noexcept {
  input_health_.fail();
  if (exit_code_ == 0)
    exit_code_ = 3;
  if (ingress_transport_)
    request_stop();
}

void EventLoop::handle_event(const CapturedEvent &ev) {
  if (ev.type != EV_KEY) {
    emit_passthrough_event(ev);
    return;
  }

  const ScanCode code = ev.code;
  const bool is_release = ev.value == 0;
  const bool is_repeat = ev.value == 2;
  last_key_event_at_ = std::chrono::steady_clock::now();
  if (!is_release && code != KEY_PAUSE && !is_modifier(code))
    select_all_watch_.reset();
  if (code < held_keys_.size()) {
    held_keys_.set(code, !is_release);
  }

  // Consume the entire hotkey lifecycle, but queue only an initial press.
  // Execution is deferred until all modifiers and physical frames are released.
  if (code == KEY_PAUSE) {
    if (ev.value == 1 && !pause_down_) {
      if (ingress_transport_) {
        emit_private_pause(ev.value);
      } else {
#if defined(PUNTO_DELIVERED_TRIGGER_PROTOTYPE)
        // Only the private relay understands this record. The installed uinput
        // stream is compiled without this branch and never receives it.
        input_event request{};
        request.type = EV_MSC;
        request.code = MSC_SERIAL;
        request.value =
            0x50550000 | static_cast<int>(determine_hotkey_action());
        emit_passthrough_event(request);
#else
        queue_manual_word_edit(determine_hotkey_action(), ev);
#endif
      }
      pause_down_ = true;
    } else if (is_repeat && pause_down_) {
      emit_private_pause(ev.value);
    } else if (is_release) {
      emit_private_pause(ev.value);
      pause_down_ = false;
    }
    return;
  }

  const bool draining_protected_undo =
      protected_undo_active_ ||
      (protected_undo_buffered_guard_ && ev.captured_during_protected_undo);
  const auto cfg = std::atomic_load(&config_);
  if (is_modifier(code)) {
    const bool layout_hotkey =
        !is_release && !is_repeat && code == cfg->hotkey.key &&
        exact_modifier_active(modifiers_, cfg->hotkey.modifier);
    if (!is_release && !is_repeat) {
      for (auto &word : word_history_)
        word.correction_eligible = false;
      if (raw_word_candidate_ &&
          raw_word_candidate_->kind == RawWordCandidate::Kind::Automatic) {
        raw_word_candidate_->allow_correction = false;
      }
      for (auto &candidate : queued_word_candidates_) {
        if (candidate.kind == RawWordCandidate::Kind::Automatic) {
          candidate.allow_correction = false;
        }
      }
    }
    track_protected_ctrl(protected_undo_ctrl_, ev,
                         ev.captured_during_protected_undo);
    apply_modifier_state(modifiers_, code, !is_release);
    if (!modifiers_.any_ctrl() || !modifiers_.any_shift() ||
        modifiers_.any_alt() || modifiers_.any_meta())
      learning_gesture_ = LearningGesture::None;
    if (layout_hotkey) {
      reset_async_state();
      buffer_.reset_all();
    }
    emit_passthrough_event(ev);
    return;
  }

  if (code == KEY_BACKSPACE && swallow_backspace_until_release_) {
    if (is_release)
      swallow_backspace_until_release_ = false;
    return;
  }
  const auto clear_protected_undo = [&]() noexcept {
    protected_undo_active_ = false;
    protected_undo_buffered_guard_ = false;
  };
  if (code == KEY_BACKSPACE && !is_release && !is_repeat &&
      modifiers_.any_ctrl() && modifiers_.any_shift() &&
      !modifiers_.any_alt() && !modifiers_.any_meta() && !ingress_transport_) {
    if (learning_gesture_ == LearningGesture::Finished) {
      clear_protected_undo();
      swallow_backspace_until_release_ = true;
      return;
    }
    if (undo_request_ && !undo_exclusion_key_.empty() &&
        user_input_sequence_ == undo_input_sequence_ && !raw_word_candidate_ &&
        !pending_word_edit_ && queued_word_candidates_.empty() &&
        word_editor_ &&
        std::chrono::steady_clock::now() - undo_applied_at_ <= kUndoWindow) {
      const auto token = undo_request_->expected_editor_token;
      macro_active_ = true;
      const auto proof = word_editor_->editor_context(
          std::chrono::steady_clock::now() + std::chrono::milliseconds{100},
          token, [this](auto until) {
            std::this_thread::sleep_until(until);
            return !stop_requested_.load(std::memory_order_relaxed);
          });
      macro_active_ = false;
      if (proof && undo_request_ && *proof == token &&
          !undo_exclusion_key_.empty() &&
          user_input_sequence_ == undo_input_sequence_ &&
          std::chrono::steady_clock::now() - undo_applied_at_ <= kUndoWindow) {
        clear_protected_undo();
        swallow_backspace_until_release_ = true;
        if (learning_gesture_ == LearningGesture::FirstPress)
          queue_undo(true);
        else
          learning_gesture_ = LearningGesture::FirstPress;
        return;
      }
    }
    if (learning_gesture_ == LearningGesture::FirstPress) {
      // A started gesture must not become deletion in a different editor.
      clear_protected_undo();
      swallow_backspace_until_release_ = true;
      learning_gesture_ = LearningGesture::Finished;
      undo_exclusion_key_.clear();
      return;
    }
  }

  if (code == KEY_Z && swallow_z_until_release_) {
    if (is_release)
      swallow_z_until_release_ = false;
    return;
  }
  if (code == KEY_Z && is_repeat && protected_undo_ctrl_.any())
    return;
  const bool pending_protected_undo =
      pending_is_undo_ && pending_word_edit_ &&
      pending_word_edit_->protected_space_inverse();
  const bool raw_protected_undo =
      raw_word_candidate_ &&
      (raw_word_candidate_->kind == RawWordCandidate::Kind::Undo ||
       raw_word_candidate_->kind == RawWordCandidate::Kind::LearnUndo) &&
      undo_request_ && undo_request_->protected_space_inverse();
  const WordEditRequest *active_undo =
      pending_protected_undo ? &*pending_word_edit_
                             : (undo_request_ ? &*undo_request_ : nullptr);
  if (ev.value == 1 && code == KEY_Z) {
    const bool undo_chord = plain_ctrl(modifiers_) &&
                            user_input_sequence_ == undo_input_sequence_;
    const bool within_undo_window =
        std::chrono::steady_clock::now() - undo_applied_at_ <= kUndoWindow;
    const bool ordinary_undo =
        undo_chord && within_undo_window && word_editor_ &&
        (terminal_insert_only_ ||
         (active_undo && (!word_editor_->has_pending_paste() ||
                          !active_undo->expected_editor_token.empty())));
    if (protected_undo_ctrl_.any() || ordinary_undo ||
        (undo_chord && draining_protected_undo)) {
      // A terminal paste receipt proves delivery, not insertion at a known
      // caret. Never turn this undo into blind Backspaces or native SIGTSTP.
      if (ordinary_undo && undo_request_ && !pending_protected_undo &&
          !raw_protected_undo && !draining_protected_undo)
        queue_undo(false);
      terminal_insert_only_ = false;
      swallow_z_until_release_ = true;
      return;
    }
  }
  if (is_release) {
    emit_passthrough_event(ev);
    return;
  }

  ++user_input_sequence_;
  clear_protected_undo();
  terminal_insert_only_ = false;
  undo_request_.reset();
  undo_exclusion_key_.clear();
  pending_learning_word_.clear();
  if (learning_gesture_ != LearningGesture::None)
    learning_gesture_ = LearningGesture::Finished;
  if (raw_word_candidate_ &&
      raw_word_candidate_->kind != RawWordCandidate::Kind::Automatic) {
    raw_word_candidate_.reset();
  }
  pending_word_edit_.reset();
  pending_is_undo_ = false;

  const bool layout_hotkey =
      code == cfg->hotkey.key &&
      exact_modifier_active(modifiers_, cfg->hotkey.modifier);
  if (layout_hotkey) {
    reset_async_state();
    buffer_.reset_all();
    emit_passthrough_event(ev);
    return;
  }

  if (modifiers_.any_ctrl() || modifiers_.any_alt() || modifiers_.any_meta()) {
    reset_async_state();
    buffer_.reset_all();
    emit_passthrough_event(ev);
    if (code == KEY_A && !is_repeat && plain_ctrl(modifiers_) && word_editor_) {
      select_all_watch_ = word_editor_->watch_selection_for_select_all();
      select_all_deadline_ = last_key_event_at_ + kEditorOriginWindow;
    }
    return;
  }

  if (code == KEY_BACKSPACE || code == KEY_SPACE || code == KEY_TAB ||
      code == KEY_DOT || code == KEY_COMMA || code == KEY_SEMICOLON ||
      code == KEY_APOSTROPHE || code == KEY_SLASH || code == KEY_MINUS ||
      is_letter_key(code)) {
    ++text_input_sequence_;
    last_text_input_at_ = last_key_event_at_;
  }

  if (code == KEY_BACKSPACE) {
    const bool removed_char = buffer_.pop_char();
    auto visible = std::move(active_word_visible_);
    auto origin = std::move(input_history_editor_token_);
    bool manually_edited = active_word_manually_edited_;
    const bool returned_to_spaces =
        removed_char && buffer_.trailing_length() > 0;
    const auto retained_origin =
        returned_to_spaces ? RetainedWordOrigin::None : retained_word_origin_;
    // pop_space consumes the preceding word and its context together.
    if (!removed_char || returned_to_spaces) {
      const auto &previous = buffer_.last_context();
      visible = previous.visible;
      if (!previous.editor_token.empty())
        origin = previous.editor_token;
      manually_edited = previous.manually_edited;
    }
    const bool removed_space =
        !removed_char && input_history_observation_ && buffer_.pop_space();
    finalize_queued_words();
    clear_word_history();
    if (!removed_space && !returned_to_spaces &&
        (!removed_char || buffer_.current_word().empty())) {
      buffer_.reset_all();
    } else {
      input_history_editor_token_ = std::move(origin);
      if (removed_char && !returned_to_spaces && visible && !visible->empty()) {
        std::size_t last = visible->size() - 1;
        while (last > 0 && (static_cast<unsigned char>((*visible)[last]) &
                            0xc0U) == 0x80U) {
          --last;
        }
        visible->resize(last);
      }
      active_word_visible_ = std::move(visible);
      active_word_manually_edited_ = manually_edited;
      retained_word_origin_ = retained_origin;
    }
    emit_passthrough_event(ev);
    return;
  }

  if (code == KEY_TAB && (is_release || is_repeat)) {
    emit_passthrough_event(ev);
    return;
  }

  if (code == KEY_SPACE || code == KEY_TAB) {
    const auto full_word = buffer_.current_word();

    // Physical input is committed before all analysis bookkeeping and never
    // waits on X11 or configuration I/O.
    emit_passthrough_event(ev);
    const bool passthrough_tab =
        code == KEY_TAB && (read_frame_passthrough_ || !defer_frame_output_);
    if (passthrough_tab && (read_frame_passthrough_ || modifiers_.any_shift() ||
                            full_word.empty())) {
      buffer_.reset_all();
      finish_uncorrected_tab();
      return;
    }
    // Backspace cancels pending analyses, not the preceding physical word.
    std::vector<KeyEntry> preceding;
    const auto &left = buffer_.last_context();
    if (code == KEY_SPACE && full_word.size() == 1 &&
        !active_word_manually_edited_ && !input_history_editor_token_.empty() &&
        buffer_.has_stored_separator() && buffer_.last_length() >= 2 &&
        !left.manually_edited &&
        left.editor_token == input_history_editor_token_) {
      const auto keys = buffer_.last_word();
      preceding.assign(keys.begin(), keys.end());
    }
    buffer_.commit_word({active_word_visible_, input_history_editor_token_,
                         active_word_manually_edited_});
    if (!buffer_.push_trailing(code)) {
      reset_async_state();
    }
    if (passthrough_tab) {
      finish_uncorrected_tab();
      return;
    }
    if (full_word.empty()) {
      if (!word_history_.empty()) {
        auto &trailing = word_history_.back().trailing;
        if (trailing.size() < kMaxWordLen)
          trailing += code == KEY_SPACE ? ' ' : '\t';
        else
          clear_word_history();
      }
      return;
    }

    const auto word_id = ++next_word_id_;
    const std::string trailing = code == KEY_SPACE ? " " : "\t";
    word_history_.push_back(TrackedWord{
        word_id, std::vector<KeyEntry>{full_word.begin(), full_word.end()},
        trailing, active_word_visible_});
    word_history_.back().editor_token = input_history_editor_token_;
    word_history_.back().preceding_word = std::move(preceding);
    word_history_.back().manually_edited = active_word_manually_edited_;
    RawWordCandidate candidate{
        RawWordCandidate::Kind::Automatic,
        ++next_word_observation_id_,
        std::vector<KeyEntry>{full_word.begin(), full_word.end()},
        trailing,
        full_word.size(),
        current_layout_,
        std::move(cfg)};
    candidate.word_id = word_id;
    candidate.visible = std::move(active_word_visible_);
    candidate.input_sequence = user_input_sequence_;
    candidate.history_context = input_history_observation_;
    candidate.editor_token = input_history_editor_token_;
    candidate.analyze =
        analysis_pool_ && runtime_auto_enabled_ &&
        full_word.size() >= candidate.config->auto_switch.min_word_len;
    candidate.allow_correction = !active_word_manually_edited_;
    active_word_visible_.reset();
    active_word_manually_edited_ = false;
    const auto limit =
        std::max<std::size_t>(1, config_->auto_switch.max_rollback_words);
    if (!raw_word_candidate_) {
      raw_word_candidate_ = std::move(candidate);
    } else {
      queued_word_candidates_.push_back(std::move(candidate));
      while (queued_word_candidates_.size() > limit) {
        queued_word_candidates_.pop_front();
      }
    }
    // Raw candidates own observation/analysis completion independently. The
    // rollback history therefore keeps the newest words only; dropping an old
    // in-flight record makes its late result a harmless no-op while preserving
    // the current (limit + 1)th candidate.
    while (word_history_.size() > limit) {
      word_history_.pop_front();
    }
    max_word_history_size_ =
        std::max(max_word_history_size_, word_history_.size());
    return;
  }

  const bool punctuation = code == KEY_DOT || code == KEY_COMMA ||
                           code == KEY_SEMICOLON || code == KEY_APOSTROPHE ||
                           code == KEY_SLASH || code == KEY_MINUS;
  if ((punctuation || is_letter_key(code)) &&
      (buffer_.current_word().empty() ||
       retained_word_origin_ == RetainedWordOrigin::Recheck)) {
    capture_typing_context();
    if (buffer_.current_word().empty()) {
      active_word_visible_ = input_history_observation_
                                 ? std::optional{std::string{}}
                                 : std::nullopt;
      active_word_manually_edited_ = false;
      retained_word_origin_ = RetainedWordOrigin::None;
    }
  }

  if (punctuation) {
    emit_passthrough_event(ev);
    const bool was_overflowed = buffer_.current_overflowed();
    if (!buffer_.push_char(code, modifiers_.any_shift()) && !was_overflowed) {
      reset_async_state();
    }
    if (active_word_visible_) {
      const KeyEntry key{code, modifiers_.any_shift()};
      const auto text = key_entries_to_visible_text_checked(
          std::span{&key, 1}, current_layout_,
          keyboard_observation_ && (keyboard_observation_->locked_mods & 2U));
      if (text)
        *active_word_visible_ += *text;
      else
        active_word_visible_.reset();
    }
    return;
  }

  if (code == KEY_ENTER || code == KEY_KPENTER || code == KEY_CAPSLOCK) {
    buffer_.reset_all();
    reset_async_state();
    emit_passthrough_event(ev);
    return;
  }

  if (is_letter_key(code)) {
    if (is_keypad_numeric(code) &&
        (modifiers_.any_shift() || !input_history_observation_ ||
         !keyboard_observation_ || keyboard_observation_->num_lock_mask == 0 ||
         (keyboard_observation_->locked_mods &
          keyboard_observation_->num_lock_mask) == 0)) {
      buffer_.reset_all();
      reset_async_state();
      emit_passthrough_event(ev);
      return;
    }
    const bool was_overflowed = buffer_.current_overflowed();
    if (!buffer_.push_char(code, modifiers_.any_shift()) && !was_overflowed) {
      reset_async_state();
    }
    if (active_word_visible_) {
      const bool caps =
          keyboard_observation_ && (keyboard_observation_->locked_mods & 2U);
      const KeyEntry key{code, modifiers_.any_shift()};
      const auto text = key_entries_to_visible_text_checked(
          std::span{&key, 1}, current_layout_, caps);
      if (text)
        *active_word_visible_ += *text;
      else
        active_word_visible_.reset();
    }
    emit_passthrough_event(ev);
    return;
  }

  buffer_.reset_all();
  reset_async_state();
  emit_passthrough_event(ev);
}
void EventLoop::reset_async_state(bool bump_task_barrier) {
  select_all_watch_.reset();
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
  if (!input_history_editor_token_.empty() || !buffer_.current_word().empty()) {
    std::cerr << "[punto-e2e] origin_reset sequence=" << user_input_sequence_
              << " present=" << !input_history_editor_token_.empty()
              << " word_size=" << buffer_.current_word().size()
              << " bump=" << bump_task_barrier << '\n';
  }
#endif
  pending_word_edit_.reset();
  pending_is_undo_ = false;
  protected_undo_active_ = false;
  protected_undo_buffered_guard_ = false;
  terminal_insert_only_ = false;
  undo_request_.reset();
  undo_exclusion_key_.clear();
  pending_learning_word_.clear();
  if (learning_gesture_ != LearningGesture::None)
    learning_gesture_ = LearningGesture::Finished;
  if (word_editor_ && !macro_active_) {
    word_editor_->reset();
  }
  if (analysis_pool_) {
    analysis_pool_->begin_new_epoch();
  }
  ready_results_.clear();
  analysis_accepted_at_.clear();
  analysis_health_.clear_in_flight();
  analysis_health_.mark_progress();

  if (bump_task_barrier) {
    const std::uint64_t fence =
        std::max(next_task_id_, next_apply_task_id_) + kTaskIdFenceStride;
    next_task_id_ = fence;
    next_apply_task_id_ = fence;
  } else {
    next_apply_task_id_ = next_task_id_;
  }

  lifetime_telemetry_.ready_results.store(0, std::memory_order_relaxed);
  finalize_queued_words();
  clear_word_history();
}

void EventLoop::clear_word_history() {
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
  if (!input_history_editor_token_.empty() || !buffer_.current_word().empty()) {
    std::cerr << "[punto-e2e] origin_clear sequence=" << user_input_sequence_
              << " present=" << !input_history_editor_token_.empty()
              << " word_size=" << buffer_.current_word().size() << '\n';
  }
#endif
  word_history_.clear();
  active_word_visible_.reset();
  active_word_manually_edited_ = false;
  retained_word_origin_ = RetainedWordOrigin::None;
  input_history_editor_token_.clear();
}

void EventLoop::finalize_queued_words() {
  finish_word_candidate();
  while (!queued_word_candidates_.empty()) {
    raw_word_candidate_ = std::move(queued_word_candidates_.front());
    queued_word_candidates_.pop_front();
    finish_word_candidate();
  }
}

void EventLoop::refresh_analysis_health_head() {
  if (analysis_pool_failed_) {
    analysis_health_.fail();
    return;
  }
  if (!analysis_pool_) {
    analysis_health_.clear_in_flight();
    return;
  }

  const auto head = analysis_accepted_at_.find(next_apply_task_id_);
  if (head == analysis_accepted_at_.end()) {
    analysis_health_.clear_in_flight();
    return;
  }
  analysis_health_.begin(head->second);
}

void EventLoop::commit_analysis_terminal(std::uint64_t task_id) {
  analysis_accepted_at_.erase(task_id);
  ++next_apply_task_id_;
  analysis_health_.mark_progress();
  refresh_analysis_health_head();
}

bool EventLoop::start_primary_ipc_server() {
  const bool primary = control_plane_primary_.load(std::memory_order_acquire);
  if (ipc_server_) {
    if (ipc_server_->is_running()) {
      if (!primary || !ipc_server_is_fallback_) {
        return true;
      }
      ipc_server_->stop();
      ipc_server_.reset();
      ipc_server_is_fallback_ = false;
    }
    if (ipc_server_ && ipc_server_->fatal_reason().has_value()) {
      return false;
    }
    if (ipc_server_) {
      return ipc_server_->start();
    }
  }

  IpcServerOptions options;
  if (primary) {
    options.primary_socket_path = kIpcSocketPath;
  } else {
    const std::filesystem::path primary_path{kIpcSocketPath};
    options.primary_socket_path =
        (primary_path.parent_path() /
         (primary_path.stem().string() + "-" + std::to_string(::getpid()) +
          primary_path.extension().string()))
            .string();
    ipc_server_is_fallback_ = true;
    options.endpoint_mode = IpcEndpointMode::DiagnosticReadOnly;
  }
  options.allow_fallback_sockets = false;
  ipc_server_ = std::make_unique<IpcServer>(ipc_mailbox_, std::move(options));

  return ipc_server_->start();
}

IpcResult EventLoop::execute_ipc_command(const IpcRequest &request) {
  switch (request.verb) {
  case IpcVerb::GetStatus:
    return {true, runtime_auto_enabled_ ? "ENABLED" : "DISABLED"};
  case IpcVerb::SetStatus: {
    if (request.argument != "0" && request.argument != "1") {
      return {false, "Invalid status"};
    }
    const bool next_enabled = request.argument == "1";
    const auto publication =
        publish_control_plane_state(false, true, *config_, next_enabled);
    if (publication == ControlPlanePublicationResult::NotPublished) {
      return {false, "Status not published"};
    }
    const bool status_changed = runtime_auto_enabled_ != next_enabled;
    runtime_auto_enabled_ = next_enabled;
    runtime_status_established_ = true;
    if (status_changed)
      reset_async_state();
    if (publication == ControlPlanePublicationResult::PublishedNotDurable) {
      return {false, "Status published but durability not confirmed"};
    }
    return {true, runtime_auto_enabled_ ? "ENABLED" : "DISABLED"};
  }
  case IpcVerb::Reload:
    return reload_config(request.argument);
  case IpcVerb::Stats:
    return stats_report();
  case IpcVerb::ClearExclusions: {
    if (!undo_detector_) {
      return {false, "Learning unavailable"};
    }
    reset_async_state();
    const std::uint64_t generation = undo_detector_->clear_exclusions();
    if (generation == 0) {
      return {false, "Learning unavailable"};
    }
    return {true, "EXCLUSIONS SCHEDULED " + std::to_string(daemon_epoch_) +
                      " " + std::to_string(generation)};
  }
  case IpcVerb::Shutdown:
    return {false, "Shutdown not allowed via IPC"};
  }
  return {false, "Unknown command"};
}

void EventLoop::service_ipc_commands() noexcept {
  if (!ipc_mailbox_) {
    return;
  }

  while (auto pending = ipc_mailbox_->try_dequeue()) {
    IpcResult response;
    try {
      response = execute_ipc_command(pending->request);
    } catch (...) {
      response = {false, "Internal failure"};
      exit_code_ = (exit_code_ == 0) ? 3 : exit_code_;
      request_stop();
    }

    try {
      pending->complete(std::move(response));
    } catch (...) {
      exit_code_ = (exit_code_ == 0) ? 3 : exit_code_;
      request_stop();
    }
  }
}

void EventLoop::cancel_ipc_commands_for_shutdown() noexcept {
  if (!ipc_mailbox_) {
    return;
  }
  while (auto pending = ipc_mailbox_->try_dequeue()) {
    try {
      pending->complete({false, "Shutting down"});
    } catch (...) {
      exit_code_ = (exit_code_ == 0) ? 3 : exit_code_;
    }
  }
}

void EventLoop::observe_ipc_fatal() noexcept {
  if (!ipc_server_) {
    return;
  }
  const auto fatal = ipc_server_->fatal_reason();
  if (!fatal.has_value()) {
    return;
  }
  if (!ipc_fatal_reported_) {
    ipc_fatal_reported_ = true;
    std::cerr << "[punto] Fatal IPC server failure: reason="
              << static_cast<int>(*fatal) << "\n";
  }
  exit_code_ = (exit_code_ == 0) ? 3 : exit_code_;
  request_stop();
}

void EventLoop::shutdown_runtime() noexcept {
  if (runtime_shutdown_started_) {
    return;
  }
  runtime_shutdown_started_ = true;
  try {
    if (analysis_pool_) {
      analysis_pool_->close_admission();
    }
  } catch (...) {
    exit_code_ = (exit_code_ == 0) ? 3 : exit_code_;
  }

  if (ipc_mailbox_ && !run_shutdown_phase("ipc-admission", [this] {
        if (!ipc_mailbox_->close(std::chrono::milliseconds{2800})) {
          std::_Exit(3);
        }
        // Do not execute state-changing commands after shutdown owns
        // admission. Complete the bounded mailbox with an explicit terminal
        // response so the poller can finish its response/descriptor barrier.
        cancel_ipc_commands_for_shutdown();
      })) {
    std::_Exit(3);
  }

  if (ipc_server_ &&
      !run_shutdown_phase("ipc-poller", [this] { ipc_server_->stop(); })) {
    std::_Exit(3);
  }
  observe_ipc_fatal();

  if (!run_shutdown_phase("editor-sound", [this] {
        word_editor_.reset();
        sound_manager_.reset();
      }))
    std::_Exit(3);

  if (!run_shutdown_phase("undo-learning", [this] {
        if (undo_detector_ &&
            !undo_detector_->shutdown(std::chrono::milliseconds{2800})) {
          std::_Exit(3);
        }
        undo_detector_.reset();
      }))
    std::_Exit(3);

  if (!run_shutdown_phase("config-loader", [this] {
        if (!stop_config_loader(std::chrono::milliseconds{2800})) {
          // The loader may be blocked in a filesystem implementation and can
          // still execute yaml-cpp/libc code. Avoid concurrent static teardown.
          std::_Exit(3);
        }
      })) {
    std::_Exit(3);
  }

  if (!run_shutdown_phase("dictionary-loader", [this] {
        if (!stop_dictionary_loader(std::chrono::milliseconds{2800})) {
          std::_Exit(3);
        }
      })) {
    std::_Exit(3);
  }

  if (x11_session_ && !run_shutdown_phase("x11-refresh", [this] {
        if (!x11_session_->shutdown_background_refresh(
                std::chrono::milliseconds{2800})) {
          // A timed-out probe was detached and may still run process-static
          // library code. Do not execute destructors concurrently with it.
          std::_Exit(3);
        }
      })) {
    std::_Exit(3);
  }

  if (analysis_pool_ && !run_shutdown_phase("analysis-workers", [this] {
        analysis_pool_->stop();
      })) {
    std::_Exit(3);
  }
  try {
    WordResult terminal;
    if (analysis_pool_) {
      while (analysis_pool_->try_pop_result(terminal)) {
        analysis_accepted_at_.erase(terminal.task_id);
      }
    }
    analysis_accepted_at_.clear();
    analysis_health_.clear_in_flight();
  } catch (...) {
    exit_code_ = (exit_code_ == 0) ? 3 : exit_code_;
  }
  ipc_server_.reset();
}

ControlPlanePublicationResult EventLoop::publish_control_plane_state(
    bool bump_config_generation, bool bump_status_generation,
    const Config &config, bool auto_enabled) {
  if (!control_plane_primary_.load(std::memory_order_acquire)) {
    return ControlPlanePublicationResult::NotPublished;
  }
  // Мьютекс обязателен: publish вызывается и из main-потока (initialize,
  // failover, X11 refresh -> reload_config), и из IPC-потока
  // (RELOAD/SET_STATUS callbacks).
  std::lock_guard<std::mutex> lock(control_plane_mutex_);

  SharedControlPlaneState next = shared_control_plane_state_;
  next.enabled = auto_enabled;
  next.config_path = config.config_path.string();

  if ((bump_config_generation &&
       next.config_generation == std::numeric_limits<std::uint64_t>::max()) ||
      (bump_status_generation &&
       next.status_generation == std::numeric_limits<std::uint64_t>::max())) {
    std::cerr << "[punto] Warning: control-plane generation exhausted\n";
    return ControlPlanePublicationResult::NotPublished;
  }
  if (bump_config_generation) {
    next.config_generation += 1;
  }
  if (bump_status_generation) {
    next.status_generation += 1;
  }

  const auto publication = publish_shared_control_plane_state(next);
  if (publication == ControlPlanePublicationResult::NotPublished) {
    std::cerr << "[punto] Warning: failed to publish control-plane state\n";
    return publication;
  }
  if (publication == ControlPlanePublicationResult::PublishedNotDurable) {
    std::cerr << "[punto] Warning: control-plane state published without "
                 "confirmed durability\n";
  }

  shared_control_plane_state_ = next;
  applied_config_generation_ = next.config_generation;
  applied_status_generation_ = next.status_generation;
  return publication;
}

bool EventLoop::reconcile_control_plane_before_promotion() {
  // The lease is already held here, so a previous primary can no longer
  // publish. Keep the externally visible role secondary until its last safe
  // snapshot has actually been applied; otherwise a stale daemon can reuse the
  // same generation and permanently split its peers.
  if (config_load_pending_) {
    return false;
  }

  SharedControlPlaneState authoritative;
  if (!read_shared_control_plane_state(authoritative)) {
    return true;
  }

  std::uint64_t applied_config = 0;
  {
    std::lock_guard<std::mutex> lock(control_plane_mutex_);
    shared_control_plane_state_ = authoritative;
    applied_config = applied_config_generation_;
    applied_status_generation_ = authoritative.status_generation;
  }
  if (runtime_auto_enabled_ != authoritative.enabled) {
    reset_async_state();
  }
  runtime_auto_enabled_ = authoritative.enabled;
  runtime_status_established_ = true;

  const auto cfg = std::atomic_load(&config_);
  const std::string current_config_path =
      cfg ? cfg->config_path.string() : std::string{};
  const std::filesystem::path system_root{"/etc/punto"};
  std::optional<std::filesystem::path> user_root;
  if (x11_session_) {
    auto session_lease = x11_session_->acquire_write_lease();
    if (session_lease) {
      const X11SessionInfo &info = session_lease->info();
      if (!info.xdg_config_home.empty()) {
        user_root = std::filesystem::path{info.xdg_config_home} / "punto";
      } else if (!info.home_dir.empty()) {
        user_root = std::filesystem::path{info.home_dir} / ".config" / "punto";
      }
    }
  }
  const auto path_allowed = [&system_root,
                             &user_root](const std::string &raw_path) {
    if (raw_path.empty()) {
      return true;
    }
    const std::filesystem::path path{raw_path};
    if (!path.is_absolute()) {
      return false;
    }
    const std::filesystem::path normalized = path.lexically_normal();
    return path_is_beneath(normalized, system_root) ||
           (user_root && path_is_beneath(normalized, *user_root));
  };
  const bool authoritative_path_allowed =
      path_allowed(authoritative.config_path);
  const bool current_path_allowed =
      !current_config_path.empty() && path_allowed(current_config_path);
  const bool authority_fallback_applied =
      promotion_fallback_applied_generation_ &&
      *promotion_fallback_applied_generation_ ==
          authoritative.config_generation;
  const ControlPlanePromotionAction action = plan_control_plane_promotion(
      authoritative, applied_config, current_config_path,
      authoritative_path_allowed, current_path_allowed,
      authority_fallback_applied);
  if (action == ControlPlanePromotionAction::Ready) {
    return true;
  }

  const std::string reload_path =
      action == ControlPlanePromotionAction::ReloadAuthoritativePath
          ? authoritative.config_path
          : std::string{};
  const IpcResult reload =
      reload_config(reload_path, authoritative.config_generation, std::nullopt,
                    /*promotion_reconciliation=*/true);
  if (!reload.success) {
    std::cerr << "[punto] Warning: control-plane promotion reconciliation "
                 "deferred: "
              << reload.message << "\n";
  }
  return false;
}

void EventLoop::sync_control_plane_from_shared_state(bool force) {
  if (control_plane_primary_.load(std::memory_order_acquire)) {
    return;
  }

  SharedControlPlaneState next;
  if (!read_shared_control_plane_state(next)) {
    return;
  }

  std::uint64_t applied_config = 0;
  std::uint64_t applied_status = 0;
  {
    std::lock_guard<std::mutex> lock(control_plane_mutex_);
    applied_config = applied_config_generation_;
    applied_status = applied_status_generation_;
  }

  // Сравнение через != (а не >): после рестарта primary нумерация может
  // начаться заново, и «меньшее» поколение — это тоже изменение, которое
  // нужно применить, иначе демоны разных клавиатур разойдутся по настройкам.
  const bool config_changed = force || next.config_generation != applied_config;
  const bool status_changed = force || next.status_generation != applied_status;

  // A bad config path must not prevent a peer from applying an OFF command.
  if (status_changed) {
    if (force || runtime_auto_enabled_ != next.enabled)
      reset_async_state();
    runtime_auto_enabled_ = next.enabled;
    runtime_status_established_ = true;
    std::lock_guard<std::mutex> lock(control_plane_mutex_);
    applied_status_generation_ = next.status_generation;
    shared_control_plane_state_ = next;
  }

  if (config_changed) {
    IpcResult res = reload_config(next.config_path, next.config_generation);
    if (!res.success) {
      std::cerr << "[punto] Warning: shared control-plane config sync failed: "
                << res.message << "\n";
      return;
    }
  }

  std::lock_guard<std::mutex> lock(control_plane_mutex_);
  if (status_changed) {
    applied_status_generation_ = next.status_generation;
  }
  shared_control_plane_state_ = next;
}

void EventLoop::maybe_promote_to_control_plane_primary() {
  if (control_plane_primary_.load(std::memory_order_acquire)) {
    return;
  }

  if (!control_plane_lease_.try_acquire()) {
    return;
  }

  if (!reconcile_control_plane_before_promotion()) {
    return;
  }

  control_plane_primary_.store(true, std::memory_order_release);
  std::cerr << "[punto] Control plane failover: promoted to primary\n";
  if (!start_primary_ipc_server()) {
    // Не фатально: main loop будет ретраить запуск IPC в control-plane poll.
    std::cerr
        << "[punto] Warning: promoted primary failed to start IPC server\n";
    return;
  }
  publish_control_plane_state(/*bump_config_generation=*/true,
                              /*bump_status_generation=*/true, *config_,
                              runtime_auto_enabled_);
}

void EventLoop::process_ready_results() {
  const auto now = std::chrono::steady_clock::now();
  if (telemetry_.last_report_at.time_since_epoch().count() == 0) {
    telemetry_.last_report_at = now;
  }

  WordResult result;
  while (analysis_pool_ && analysis_pool_->try_pop_result(result)) {
    if (result.task_id < next_apply_task_id_) {
      continue;
    }

    if (result.terminal_status == WordTerminalStatus::Completed) {
      ++telemetry_.analyzed_words;
      lifetime_telemetry_.analyzed_words.fetch_add(1,
                                                   std::memory_order_relaxed);
      if (result.need_switch) {
        ++telemetry_.need_switch_words;
        lifetime_telemetry_.need_switch_words.fetch_add(
            1, std::memory_order_relaxed);
      }
    }
    telemetry_.analysis_us_sum += result.analysis_us;
    telemetry_.queue_us_sum += result.queue_us;
    telemetry_.analysis_us_max =
        std::max(telemetry_.analysis_us_max, result.analysis_us);
    telemetry_.queue_us_max =
        std::max(telemetry_.queue_us_max, result.queue_us);
    lifetime_telemetry_.analysis_us_sum.fetch_add(result.analysis_us,
                                                  std::memory_order_relaxed);
    lifetime_telemetry_.queue_us_sum.fetch_add(result.queue_us,
                                               std::memory_order_relaxed);
    ready_results_[result.task_id] = std::move(result);
  }

  if (analysis_pool_ && !analysis_pool_failed_ &&
      analysis_pool_->has_fatal_error()) {
    analysis_pool_failed_ = true;
    analysis_health_.fail();
  }

  for (auto ready = ready_results_.find(next_apply_task_id_);
       ready != ready_results_.end();
       ready = ready_results_.find(next_apply_task_id_)) {
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    if (punto_e2e_hold_word_result(ready->second.requires_editor &&
                                   ready->second.analysis_len == 1))
      break;
#endif
    queue_auto_word_edit(ready->second);
    ready_results_.erase(ready);
    commit_analysis_terminal(next_apply_task_id_);
  }
  lifetime_telemetry_.ready_results.store(ready_results_.size(),
                                          std::memory_order_relaxed);

  if (now - telemetry_.last_report_at < std::chrono::seconds{1}) {
    return;
  }

  const std::uint64_t words = telemetry_.analyzed_words;
  const std::uint64_t avg_queue =
      words > 0 ? telemetry_.queue_us_sum / words : 0;
  const std::uint64_t avg_analysis =
      words > 0 ? telemetry_.analysis_us_sum / words : 0;
  std::cerr << "[punto] Telemetry: words=" << words
            << " need_switch=" << telemetry_.need_switch_words
            << " avg_queue_us=" << avg_queue
            << " max_queue_us=" << telemetry_.queue_us_max
            << " avg_analysis_us=" << avg_analysis
            << " max_analysis_us=" << telemetry_.analysis_us_max
            << " word_dispatches=" << word_dispatches_
            << " text_mutation=x11\n";

  telemetry_.last_report_at = now;
  telemetry_.analyzed_words = 0;
  telemetry_.need_switch_words = 0;
  telemetry_.analysis_us_sum = 0;
  telemetry_.analysis_us_max = 0;
  telemetry_.queue_us_sum = 0;
  telemetry_.queue_us_max = 0;
}

HotkeyAction EventLoop::determine_hotkey_action() const {
  if (modifiers_.left_ctrl && modifiers_.left_alt)
    return HotkeyAction::TranslitSelection;
  if (modifiers_.any_shift())
    return HotkeyAction::InvertLayoutSelection;
  if (modifiers_.any_alt())
    return HotkeyAction::InvertCaseSelection;
  if (modifiers_.any_ctrl())
    return HotkeyAction::InvertCaseWord;
  return HotkeyAction::InvertLayoutWord;
}

void EventLoop::queue_undo(bool learn) {
  finalize_queued_words();
  if (!learn && (!undo_request_ || !undo_request_->protected_space_inverse()))
    undo_exclusion_key_.clear();
  learning_gesture_ = learn ? LearningGesture::Finished : LearningGesture::None;
  raw_word_candidate_ = RawWordCandidate{
      learn ? RawWordCandidate::Kind::LearnUndo : RawWordCandidate::Kind::Undo,
      ++next_word_observation_id_,
      {},
      {},
      0,
      current_layout_,
      config_};
}

void EventLoop::queue_manual_word_edit(HotkeyAction action,
                                       const CapturedEvent &press) {
  if (ingress_transport_)
    return;
  const auto &protected_pause_origin = press.protected_pause_origin;
  const bool pending_select_all =
      select_all_watch_ && select_all_watch_ == press.selection_watch;
  select_all_watch_.reset();
  using Kind = RawWordCandidate::Kind;
  const auto word = buffer_.get_active_word();
  const bool word_action = action == HotkeyAction::InvertLayoutWord ||
                           action == HotkeyAction::InvertCaseWord;
  const bool selection_action =
      action == HotkeyAction::InvertLayoutSelection ||
      action == HotkeyAction::InvertCaseSelection ||
      action == HotkeyAction::TranslitSelection;
  const auto retained_origin = retained_word_origin_;
  std::string trailing;
  if (!selection_action && buffer_.current_word().empty()) {
    for (const ScanCode code : buffer_.trailing()) {
      if (code != KEY_SPACE && code != KEY_TAB)
        return;
      trailing += code == KEY_SPACE ? ' ' : '\t';
    }
  }
  std::optional<std::string> visible = active_word_visible_;
  const auto history_context = input_history_observation_;
  const auto editor_token = input_history_editor_token_;
  const bool manually_edited = active_word_manually_edited_;
  const bool preserve_active_word =
      !buffer_.current_word().empty() && word_action;
  const bool preserve_committed_origin =
      buffer_.current_word().empty() && !buffer_.last_word().empty() &&
      word_action;
  if (buffer_.current_word().empty() && !buffer_.last_word().empty()) {
    visible = buffer_.last_context().visible;
  }
  // Queue replacement cancels pending analysis, not the completed editor edit.
  reset_async_state();
  if (protected_pause_origin &&
      (protected_pause_origin->editor_token.empty() ||
       (selection_action && !protected_pause_origin->selection))) {
    return;
  }
  if (preserve_active_word) {
    input_history_editor_token_ = editor_token;
    active_word_visible_ = visible;
    active_word_manually_edited_ = manually_edited;
    retained_word_origin_ = retained_origin;
  } else if (preserve_committed_origin) {
    input_history_editor_token_ = editor_token;
  }
  const Kind kind =
      action == HotkeyAction::InvertLayoutSelection ? Kind::SelectionLayout
      : action == HotkeyAction::InvertCaseSelection ? Kind::SelectionCase
      : action == HotkeyAction::TranslitSelection   ? Kind::SelectionTranslit
      : action == HotkeyAction::InvertCaseWord      ? Kind::ManualCase
                                                    : Kind::ManualLayout;
  RawWordCandidate candidate{
      kind,
      ++next_word_observation_id_,
      selection_action ? std::vector<KeyEntry>{}
                       : std::vector<KeyEntry>{word.begin(), word.end()},
      selection_action ? std::string{} : std::move(trailing),
      selection_action ? 0U : word.size(),
      current_layout_,
      std::atomic_load(&config_)};
  if (!selection_action)
    candidate.visible = std::move(visible);
  candidate.input_sequence = user_input_sequence_;
  if (word_action && !word.empty() && !editor_token.empty()) {
    candidate.history_context = history_context;
    candidate.editor_token = editor_token;
  }
  if (protected_pause_origin) {
    candidate.editor_token = protected_pause_origin->editor_token;
    if (selection_action)
      candidate.selection_origin = protected_pause_origin->selection;
  } else if (candidate.editor_token.empty()) {
    if (!word_editor_ ||
        std::chrono::steady_clock::now() >= press.pause_deadline)
      return;
    candidate.origin_deadline = press.pause_deadline;
    if (selection_action) {
      candidate.selection_watch = press.selection_watch;
      if (!candidate.selection_watch)
        return;
      if (press.primary_empty && !pending_select_all) {
        std::cerr << "[punto] Word edit admission rejection_stage=selection_range_empty\n";
        return;
      }
      if (press.primary_empty) {
        candidate.select_all_window = std::pair{
            select_all_deadline_ - kEditorOriginWindow,
            std::min(press.pause_deadline, select_all_deadline_)};
      }
    }
  }
  raw_word_candidate_ = std::move(candidate);
}

void EventLoop::finish_word_candidate(
    const X11Session::KeyboardObservation *observation) {
  if (!raw_word_candidate_) {
    return;
  }
  auto candidate = std::move(*raw_word_candidate_);
  raw_word_candidate_.reset();
  const bool fresh =
      observation && observation->request_id == candidate.request_id &&
      (observation->group == 0 || observation->group == 1) &&
      candidate.config == std::atomic_load(&config_) && !config_load_pending_;
  const int layout = fresh ? observation->group : candidate.diagnostic_layout;
  std::vector<KeyEntry> source_keys = candidate.word;
  if (fresh && (observation->locked_mods & 2U)) {
    for (auto &key : candidate.word) {
      key = normalize_caps(key, layout, true);
    }
  }
  if (candidate.kind != RawWordCandidate::Kind::Automatic) {
    if (candidate.kind == RawWordCandidate::Kind::Undo ||
        candidate.kind == RawWordCandidate::Kind::LearnUndo) {
      const bool learn = candidate.kind == RawWordCandidate::Kind::LearnUndo;
      if (fresh && observation->focus_window > 1 && undo_request_ &&
          (!learn || (!undo_exclusion_key_.empty() &&
                      std::chrono::steady_clock::now() - undo_applied_at_ <=
                          kUndoWindow))) {
        pending_word_edit_ = std::move(undo_request_);
        pending_is_undo_ = true;
        pending_learning_word_ =
            learn ? std::move(undo_exclusion_key_) : std::string{};
        if (pending_word_edit_->protected_space_inverse()) {
          undo_request_.reset();
          return;
        }
      }
      undo_request_.reset();
      undo_exclusion_key_.clear();
      return;
    }
    if (!fresh)
      return;
    if (candidate.kind == RawWordCandidate::Kind::Tail) {
      active_word_visible_ =
          candidate.visible
              ? std::move(candidate.visible)
              : key_entries_to_visible_text_checked(candidate.word, layout);
      return;
    }
    if (observation->focus_window <= 1)
      return;
    WordEditOperation operation = WordEditOperation::Word;
    if (candidate.kind == RawWordCandidate::Kind::SelectionLayout)
      operation = WordEditOperation::SelectionLayout;
    if (candidate.kind == RawWordCandidate::Kind::SelectionCase)
      operation = WordEditOperation::SelectionCase;
    if (candidate.kind == RawWordCandidate::Kind::SelectionTranslit)
      operation = WordEditOperation::SelectionTranslit;
    if (operation != WordEditOperation::Word) {
      const int target =
          operation == WordEditOperation::SelectionLayout ? 1 - layout : -1;
      pending_word_edit_ = WordEditRequest{{},
                                           {},
                                           target,
                                           layout,
                                           observation->session_generation,
                                           operation,
                                           observation->focus_window,
                                           observation->locked_mods,
                                           true,
                                           0,
                                           std::nullopt};
      pending_word_edit_->expected_editor_token =
          std::move(candidate.editor_token);
      pending_word_edit_->expected_selection_origin =
          candidate.selection_origin;
      pending_word_edit_->require_full_selection = candidate.select_all_window.has_value();
      return;
    }
    const auto source =
        candidate.visible
            ? candidate.visible
            : key_entries_to_visible_text_checked(candidate.word, layout);
    const bool change_case =
        candidate.kind == RawWordCandidate::Kind::ManualCase;
    const auto &history = candidate.history_context;
    const bool terminal_history =
        history && same_typing_context(*history, *observation) &&
        history->locked_mods == observation->locked_mods &&
        history->num_lock_mask == observation->num_lock_mask;
    pending_word_edit_ =
        WordEditRequest{source.value_or("") + candidate.trailing,
                        {},
                        change_case ? layout : 1 - layout,
                        layout,
                        observation->session_generation,
                        change_case ? WordEditOperation::CurrentWordCase
                                    : WordEditOperation::CurrentWordLayout,
                        observation->focus_window,
                        observation->locked_mods,
                        terminal_history,
                        0,
                        std::nullopt};
    pending_word_edit_->expected_editor_token = std::move(candidate.editor_token);
    if (terminal_history) {
      for (const char character : candidate.trailing)
        source_keys.emplace_back(character == '\t' ? KEY_TAB : KEY_SPACE,
                                 false);
      pending_word_edit_->source_keys = std::move(source_keys);
    }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    std::cerr << "[punto-e2e] manual_prepared id=" << candidate.request_id
              << "\n";
#endif
    return;
  }

  auto record = std::find_if(word_history_.begin(), word_history_.end(),
                             [&candidate](const auto &entry) {
                               return entry.id == candidate.word_id;
                             });
  if (record != word_history_.end()) {
    record->lifecycle = TrackedWord::Lifecycle::AwaitingAnalysis;
    record->correction_eligible =
        fresh && observation->focus_window > 1 && candidate.analyze &&
        candidate.allow_correction && runtime_auto_enabled_;
    if (fresh) {
      record->visible =
          candidate.visible
              ? candidate.visible
              : key_entries_to_visible_text_checked(candidate.word, layout);
      record->word = candidate.word;
      record->source_keys = std::move(source_keys);
      if (std::next(record) == word_history_.end() &&
          buffer_.has_stored_separator() && !buffer_.last_context().visible)
        buffer_.set_last_word(
            buffer_.last_word(),
            {record->visible, candidate.editor_token, record->manually_edited});
      record->source_caps = (observation->locked_mods & 2U) != 0;
      record->source_layout = layout;
      record->session_generation = observation->session_generation;
      record->focus_window = observation->focus_window;
      record->editor_token = candidate.editor_token;
      const auto &history = candidate.history_context;
      record->allow_terminal =
          candidate.input_sequence == user_input_sequence_ && history &&
          same_typing_context(*history, *observation);
    }
  }
  if (!candidate.analyze || !analysis_pool_) {
    WordResult result;
    result.task_id = next_task_id_;
    result.word_len = candidate.word.size();
    result.analysis_len = candidate.analysis_len;
    result.layout_at_boundary = layout;
    ready_results_[next_task_id_] = result;
    analysis_accepted_at_[next_task_id_] = std::chrono::steady_clock::now();
    if (record != word_history_.end())
      record->task_id = next_task_id_;
    ++next_task_id_;
    refresh_analysis_health_head();
  } else {
    WordTask task;
    task.task_id = next_task_id_;
    task.word = candidate.word;
    task.analysis_len = candidate.analysis_len;
    task.layout_at_boundary = layout;
    task.cfg = candidate.config->auto_switch;
    const AnalysisAdmission admission = analysis_pool_->submit(std::move(task));
    if (!admission.accepted) {
      if (record != word_history_.end()) {
        record->lifecycle = TrackedWord::Lifecycle::Complete;
        record->correction_eligible = false;
      }
      return;
    }
    analysis_accepted_at_[next_task_id_] = admission.accepted_at;
    if (record != word_history_.end())
      record->task_id = next_task_id_;
    ++next_task_id_;
    refresh_analysis_health_head();
  }

  // Reuse the ordered analysis lane for a single-letter word once both
  // neighbors exist; retaining its left neighbor does not enlarge rollback.
  if (record == word_history_.end() || record == word_history_.begin() ||
      !analysis_pool_ || !fresh || observation->focus_window <= 1 ||
      !candidate.allow_correction || !runtime_auto_enabled_ ||
      candidate.trailing != " ")
    return;
  auto &short_word = *std::prev(record);
  if (short_word.word.size() != 1 || short_word.preceding_word.empty() ||
      !short_word.visible || short_word.editor_token.empty() ||
      short_word.editor_token != record->editor_token ||
      short_word.session_generation != record->session_generation ||
      short_word.focus_window != record->focus_window ||
      short_word.trailing.empty() ||
      short_word.trailing.find_first_not_of(' ') != std::string::npos)
    return;
  // A later layout observation cannot reinterpret the glyph already typed.
  const auto english = key_entries_to_visible_text_checked(short_word.word, 0);
  const auto russian = key_entries_to_visible_text_checked(short_word.word, 1);
  const bool was_english = english && *english == *short_word.visible;
  const bool was_russian = russian && *russian == *short_word.visible;
  if (was_english == was_russian)
    return;
  WordTask context;
  context.task_id = next_task_id_;
  context.word = short_word.word;
  context.analysis_len = 1;
  context.layout_at_boundary = was_english ? 0 : 1;
  context.cfg = candidate.config->auto_switch;
  context.preceding_word = std::move(short_word.preceding_word);
  context.following_word = candidate.word;
  const auto contextual = analysis_pool_->submit(std::move(context));
  if (contextual.accepted) {
    analysis_accepted_at_[next_task_id_] = contextual.accepted_at;
    short_word.task_id = next_task_id_++;
    short_word.lifecycle = TrackedWord::Lifecycle::AwaitingAnalysis;
    short_word.correction_eligible = true;
    short_word.allow_terminal = false;
    short_word.source_layout = was_english ? 0 : 1;
    refresh_analysis_health_head();
  }
}

void EventLoop::capture_typing_context() {
  const bool rechecking = !buffer_.current_word().empty() &&
                          retained_word_origin_ == RetainedWordOrigin::Recheck;
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
  std::cerr << "[punto-e2e] origin_capture_entry sequence="
            << user_input_sequence_
            << " present=" << !input_history_editor_token_.empty() << '\n';
#endif
  const auto previous_observation = input_history_observation_;
  auto previous_origin = std::move(input_history_editor_token_);
  input_history_observation_.reset();
  input_history_editor_token_.clear();
  const bool session_valid = x11_session_->is_valid();
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
  std::cerr << "[punto-e2e] origin_capture_gate sequence="
            << user_input_sequence_ << " session_valid=" << session_valid
            << " config_pending=" << config_load_pending_ << '\n';
#endif
  if (!session_valid || config_load_pending_) {
    if (rechecking) {
      reset_async_state();
      buffer_.reset_all();
    }
    buffer_.reset_trailing();
    return;
  }
  // Observe before forwarding the first character. Slow desktop providers get
  // a bounded admission window; an unproved origin never authorizes a GUI edit.
  const auto deadline = std::chrono::steady_clock::now() + kEditorOriginWindow;
  process_word_observation(false);
  const auto id = ++next_word_observation_id_;
  bool started = x11_session_->start_background_keyboard_observation(id);
  const auto origin =
      word_editor_ ? word_editor_->editor_context(deadline) : std::nullopt;
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
  std::cerr << "[punto-e2e] origin_capture_result sequence="
            << user_input_sequence_ << " present=" << origin.has_value()
            << '\n';
#endif
  std::optional<X11Session::KeyboardObservation> observation;
  for (;;) {
    // Child identity does not depend on a free keyboard worker. Harvest once
    // even if that independent read used the remaining admission budget.
    process_word_observation(false);
    if (started && keyboard_observation_ &&
        keyboard_observation_->request_id == id) {
      observation = keyboard_observation_;
      break;
    }
    if (std::chrono::steady_clock::now() >= deadline)
      break;
    if (!started)
      started = x11_session_->start_background_keyboard_observation(id);
    std::this_thread::sleep_for(std::chrono::milliseconds{1});
  }
  if (rechecking) {
    if (origin && observation && *origin == previous_origin &&
        previous_observation &&
        same_typing_context(*previous_observation, *observation) &&
        previous_observation->locked_mods == observation->locked_mods &&
        previous_observation->num_lock_mask == observation->num_lock_mask) {
      retained_word_origin_ = RetainedWordOrigin::Checked;
    } else {
      // Never append to stale physical keys. A fresh hotkey can still
      // verify the entire visible word after the provider recovers.
      reset_async_state();
      buffer_.reset_all();
    }
  } else if (origin && !word_history_.empty() &&
             word_history_.back().editor_token != *origin) {
    reset_async_state();
    buffer_.reset_all();
  }
  if (!previous_observation || !observation ||
      !same_typing_context(*previous_observation, *observation) ||
      (origin ? *origin != previous_origin : !previous_origin.empty()))
    buffer_.reset_trailing();
  input_history_observation_ = std::move(observation);
  if (origin)
    input_history_editor_token_ = *origin;
}

void EventLoop::warm_editor_context() {
  const auto now = std::chrono::steady_clock::now();
  if (!word_editor_ || macro_active_ || held_tab_ || raw_word_candidate_ ||
      pending_word_edit_ || !queued_word_candidates_.empty() ||
      !pending_events_.empty() || !word_history_.empty() ||
      !buffer_.current_word().empty() || input_frame_size_ != 0 ||
      !read_frame_events_.empty() || held_keys_.any() || config_load_pending_ ||
      !keyboard_observation_ ||
      now - last_editor_warm_at_ < std::chrono::milliseconds{100})
    return;
  pollfd input{STDIN_FILENO, POLLIN, 0};
  if (::poll(&input, 1, 0) != 0)
    return;
  last_editor_warm_at_ = now;
  // Preparation only: no idle reply may populate an already started word.
  // Incoming input cancels the read instead of waiting for its hard deadline.
  const auto warmed = word_editor_->editor_context(
      now + std::chrono::milliseconds{100}, {},
      [this](auto deadline) {
        if (stop_requested_.load(std::memory_order_relaxed) ||
            std::chrono::steady_clock::now() >= deadline)
          return false;
        pollfd input{STDIN_FILENO, POLLIN, 0};
        return ::poll(&input, 1, 1) == 0;
      },
      true);
  if (warmed) {
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    std::cerr << "[punto-e2e] editor_warmed\n";
#endif
  }
}

void EventLoop::process_word_observation(bool input_idle) {
  if (const auto observation = x11_session_->poll_keyboard_observation()) {
    if (idle_observation_id_ == observation->request_id)
      idle_observation_id_.reset();
    if (observation->live_current &&
        (observation->group == 0 || observation->group == 1)) {
      last_keyboard_observation_at_ = std::chrono::steady_clock::now();
      if (input_history_observation_ &&
          (!same_typing_context(*input_history_observation_, *observation) ||
           input_history_observation_->locked_mods !=
               observation->locked_mods ||
           input_history_observation_->num_lock_mask !=
               observation->num_lock_mask)) {
        clear_word_history();
        buffer_.reset_all();
        input_history_observation_.reset();
        terminal_insert_only_ = false;
        undo_request_.reset();
        undo_exclusion_key_.clear();
        if (learning_gesture_ != LearningGesture::None)
          learning_gesture_ = LearningGesture::Finished;
      }
      current_layout_ = observation->group;
      keyboard_observation_ = *observation;
    }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    std::cerr << "[punto-e2e] keyboard_completed id=" << observation->request_id
              << " group=" << observation->group
              << " current=" << current_layout_ << "\n";
#endif
    if (raw_word_candidate_ &&
        raw_word_candidate_->request_id == observation->request_id) {
      finish_word_candidate(&*observation);
    }
  }
  if (!raw_word_candidate_ && !queued_word_candidates_.empty()) {
    raw_word_candidate_ = std::move(queued_word_candidates_.front());
    queued_word_candidates_.pop_front();
  }
  if (!raw_word_candidate_ && input_idle && !active_word_visible_ &&
      !buffer_.current_word().empty() && !word_history_.empty()) {
    const auto word = buffer_.current_word();
    raw_word_candidate_ = RawWordCandidate{RawWordCandidate::Kind::Tail,
                                           ++next_word_observation_id_,
                                           {word.begin(), word.end()},
                                           {},
                                           word.size(),
                                           current_layout_,
                                           config_};
  }
  if (!raw_word_candidate_ || raw_word_candidate_->observing) {
    if (!raw_word_candidate_ && input_idle && !idle_observation_id_ &&
        x11_session_->is_valid() && !config_load_pending_ &&
        std::chrono::steady_clock::now() - last_keyboard_observation_at_ >=
            std::chrono::milliseconds{100}) {
      const auto id = ++next_word_observation_id_;
      if (x11_session_->start_background_keyboard_observation(id))
        idle_observation_id_ = id;
    }
    return;
  }
  if (!x11_session_->is_valid() || x11_session_->is_wayland_session() ||
      config_load_pending_) {
    finish_word_candidate();
    return;
  }
  auto &candidate = *raw_word_candidate_;
  if (candidate.origin_deadline) {
    // A cancelled read may occupy the slot, never the next press's identity
    // or deadline. Releases remain on the input thread throughout.
    if (press_observation_.valid() &&
        press_observation_.wait_for(std::chrono::milliseconds{0}) !=
            std::future_status::ready)
      return;
    const auto deadline = *candidate.origin_deadline;
    if (!press_observation_.valid() ||
        press_request_id_ != candidate.request_id) {
      if (std::chrono::steady_clock::now() >= deadline) {
        raw_word_candidate_.reset();
        return;
      }
      try {
        press_observation_ = std::async(
            std::launch::async, [session = x11_session_.get(), deadline] {
              WordEditor reader{*session};
              return reader.editor_context(deadline);
            });
        press_request_id_ = candidate.request_id;
      } catch (const std::system_error &) {
        raw_word_candidate_.reset();
      }
      return;
    }
  }
  if (input_idle && input_frame_size_ == 0 &&
      (input_frame_accepts_.empty() || held_tab_)) {
    if (candidate.origin_deadline) {
      candidate.origin_deadline.reset();
      auto child = press_observation_.get();
      if (!child || child->empty() || !word_editor_) {
        std::cerr << "[punto] Word edit admission rejection_stage=editor_origin_unavailable\n";
        raw_word_candidate_.reset();
        return;
      }
      candidate.editor_token = std::move(*child);
    }
    if (candidate.selection_watch && !candidate.selection_origin) {
      if (!word_editor_ || candidate.input_sequence != user_input_sequence_) {
        raw_word_candidate_.reset();
        return;
      }
      if (candidate.select_all_window &&
          word_editor_->watch_selection_for_select_all() == candidate.selection_watch &&
          !word_editor_->watch_selection()) {
        if (std::chrono::steady_clock::now() >= candidate.select_all_window->second)
          raw_word_candidate_.reset();
        return;
      }
      candidate.selection_origin = word_editor_->confirm_selection_for_press(
          *candidate.selection_watch, candidate.select_all_window);
      if (!candidate.selection_origin) {
        raw_word_candidate_.reset();
        return;
      }
    }
    raw_word_candidate_->observing =
        x11_session_->start_background_keyboard_observation(
            raw_word_candidate_->request_id);
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    if (raw_word_candidate_->observing &&
        raw_word_candidate_->kind == RawWordCandidate::Kind::Automatic)
      std::cerr << "[punto-e2e] automatic_boundary id="
                << raw_word_candidate_->request_id << "\n";
#endif
  }
}

void EventLoop::queue_auto_word_edit(const WordResult &result) {
  if (ingress_transport_)
    return;
  auto found = std::find_if(
      word_history_.begin(), word_history_.end(),
      [&result](const auto &word) { return word.task_id == result.task_id; });
  if (found == word_history_.end()) {
    return;
  }
  auto &candidate = *found;
  candidate.lifecycle = TrackedWord::Lifecycle::Complete;
  candidate.allow_terminal =
      candidate.allow_terminal && !result.requires_editor;
  if (!candidate.correction_eligible ||
      result.terminal_status != WordTerminalStatus::Completed ||
      result.correction_type == CorrectionType::NoCorrection ||
      !runtime_auto_enabled_) {
    candidate.correction_eligible = false;
    return;
  }
  if (result.analysis_len == 0 || result.analysis_len > candidate.word.size() ||
      candidate.source_keys.size() != candidate.word.size()) {
    return;
  }
  const int target_layout = result.need_switch ? 1 - result.layout_at_boundary
                                               : result.layout_at_boundary;
  const auto expected = key_entries_to_visible_text_checked(
      candidate.source_keys, result.layout_at_boundary, candidate.source_caps);
  const auto physical = std::span<const KeyEntry>{candidate.source_keys};
  const auto suffix =
      key_entries_to_visible_text_checked(physical.subspan(result.analysis_len),
                                          target_layout, candidate.source_caps);
  const auto replacement = result.correction
                               ? key_entries_to_visible_text_checked(
                                     *result.correction, target_layout)
                               : key_entries_to_visible_text_checked(
                                     physical.first(result.analysis_len),
                                     target_layout, candidate.source_caps);
  if (expected && replacement && suffix &&
      *expected != *replacement + *suffix) {
    candidate.correction = *replacement + *suffix;
    // The analysis prefix uses logical case. Store physical Shift levels for
    // the corrected word independently of the layout of any following text.
    if (result.correction) {
      for (auto key : *result.correction)
        candidate.correction_keys.push_back(
            normalize_caps(key, target_layout, candidate.source_caps));
      const auto ending = physical.subspan(result.analysis_len);
      candidate.correction_keys.insert(candidate.correction_keys.end(),
                                       ending.begin(), ending.end());
    } else {
      candidate.correction_keys = candidate.source_keys;
    }
    candidate.target_layout = target_layout;
  }
}

void EventLoop::process_held_tab() {
  if (!held_tab_) {
    return;
  }
  if (ingress_transport_ || stop_requested_.load(std::memory_order_relaxed) ||
      !word_editor_ || !runtime_auto_enabled_ ||
      std::chrono::steady_clock::now() >= held_tab_->deadline ||
      pending_events_.size() >= kMacroEventCapacity) {
    std::cerr << "[punto] r37_tab_fallback deadline_or_capacity\n";
    release_held_tab();
    reset_async_state();
    buffer_.reset_all();
    return;
  }
  auto word = std::find_if(word_history_.begin(), word_history_.end(),
                           [this](const TrackedWord &candidate) {
                             return candidate.id == held_tab_->word_id;
                           });
  if (word == word_history_.end()) {
    std::cerr << "[punto] r37_tab_fallback word_missing\n";
    release_held_tab();
    return;
  }
  if (raw_word_candidate_ || !queued_word_candidates_.empty() ||
      word->lifecycle != TrackedWord::Lifecycle::Complete) {
    return;
  }
  const auto &correction = word->correction;
  const auto &visible = word->visible;
  if (!word->correction_eligible || !correction || !visible ||
      word->source_layout < 0 || word->target_layout < 0 ||
      word->session_generation == 0 || word->focus_window <= 1 ||
      !keyboard_observation_ ||
      keyboard_observation_->session_generation != word->session_generation ||
      keyboard_observation_->focus_window != word->focus_window) {
    std::cerr << "[punto] r37_tab_fallback no_correction lifecycle="
              << static_cast<int>(word->lifecycle)
              << " eligible=" << word->correction_eligible
              << " correction=" << word->correction.has_value()
              << " visible=" << word->visible.has_value() << '\n';
    release_held_tab();
    finish_uncorrected_tab();
    return;
  }
  if (!undo_detector_ || !undo_detector_->ready() ||
      undo_detector_->is_excluded(word_exclusion_key(word->word))) {
    release_held_tab();
    finish_uncorrected_tab();
    return;
  }
  WordEditRequest request;
  request.expected = *visible;
  request.replacement = *correction;
  request.target_layout = word->target_layout;
  request.source_layout = word->source_layout;
  request.session_generation = word->session_generation;
  request.operation = WordEditOperation::Word;
  request.expected_focus = word->focus_window;
  request.source_locked_mods = keyboard_observation_->locked_mods;
  request.allow_terminal = false;
  request.text_input_sequence = text_input_sequence_;
  request.held_tab_deadline = held_tab_->deadline;
  request.expected_editor_token = word->editor_token;
  const auto corrected_task = word->task_id;
  const auto corrected_key = word_exclusion_key(word->word);
  macro_active_ = true;
  WordEditOutcome outcome = word_editor_->execute(request);
  macro_active_ = false;
  std::cerr << "[punto] r37_tab_edit status="
            << static_cast<int>(outcome.status)
            << " stage=" << outcome.rejection_stage << '\n';
  // All replay strokes are submitted before the original Tab. No asynchronous
  // editor command may outlive this return and authorize a destination edit.
  release_held_tab();
  // Discard old analysis/history; WordEditor separately owns PRIMARY identity.
  reset_async_state();
  buffer_.reset_all();
  complete_word_edit(request, outcome, false, corrected_task, corrected_key);
  if (outcome.status == WordEditStatus::Dispatched && undo_request_) {
    // The original Tab can be literal only in this same child. Field movement
    // revokes the opaque token before this counted inverse is admitted.
    undo_request_->expected += '\t';
    undo_request_->replacement += '\t';
    if (undo_request_->expected_position)
      ++undo_request_->expected_position->caret;
  }
}

void EventLoop::complete_word_edit(const WordEditRequest &request,
                                   const WordEditOutcome &outcome, bool undo,
                                   std::optional<std::uint64_t> task_id,
                                   const std::string &exclusion_key,
                                   bool exact_inverse,
                                   std::string_view learned_word) {
  if (!word_editor_->has_pending_paste()) {
    pending_paste_editor_token_.clear();
  } else if (outcome.rejection_stage != "busy") {
    // The active token is cleared on return. Keep the proof for buffered input
    // while the clipboard transaction remains pending.
    pending_paste_editor_token_ = outcome.editor_token;
  }
  const int layout_before_edit = current_layout_;
  const int observed_layout =
      outcome.observed_layout >= 0                   ? outcome.observed_layout
      : outcome.status == WordEditStatus::Dispatched ? outcome.target_layout
                                                     : -1;
  if (x11_session_->publish_keyboard_layout(observed_layout,
                                            outcome.session_generation)) {
    current_layout_ = observed_layout;
    if (keyboard_observation_ &&
        keyboard_observation_->session_generation ==
            outcome.session_generation &&
        keyboard_observation_->focus_window == outcome.focused_window) {
      keyboard_observation_->group = observed_layout;
    }
  }
  if (outcome.status != WordEditStatus::Dispatched)
    return;
  ++word_dispatches_;
  if (undo && exact_inverse && !outcome.unverified_paste_extent &&
      !learned_word.empty() && undo_detector_)
    undo_detector_->add_exclusion(std::string{learned_word});
  if (sound_manager_ && current_layout_ != layout_before_edit)
    sound_manager_->play_for_layout(current_layout_);
  if (!undo) {
    undo_applied_at_ = std::chrono::steady_clock::now();
    undo_input_sequence_ = user_input_sequence_;
    terminal_insert_only_ = outcome.terminal_insert;
    const bool valid_gui_position =
        outcome.replacement_position &&
        !outcome.replacement_position->object.empty() &&
        outcome.replacement_position->object != "/" &&
        outcome.replacement_position->caret >= 0 &&
        outcome.replacement_position->caret <=
            std::numeric_limits<std::int32_t>::max();
    if (terminal_insert_only_ ||
        (!outcome.terminal_history && !valid_gui_position)) {
      undo_request_.reset();
      undo_exclusion_key_.clear();
      return;
    }
    undo_request_ = WordEditRequest{outcome.replacement,
                                    outcome.original,
                                    outcome.source_layout,
                                    outcome.target_layout,
                                    outcome.session_generation,
                                    WordEditOperation::Inverse,
                                    outcome.focused_window,
                                    request.source_locked_mods,
                                    true,
                                    0,
                                    std::nullopt,
                                    outcome.editor_token,
                                    outcome.replacement_keys,
                                    outcome.replacement_position};
    undo_request_->single_paste_selection = outcome.single_paste_selection;
    undo_request_->layout_word_pasted = outcome.layout_word_pasted;
    undo_request_->repaired_trimmed_space = outcome.repaired_trimmed_space;
    undo_request_->trimmed_space_unrepaired = outcome.trimmed_space_unrepaired;
    undo_exclusion_key_ =
        task_id && !outcome.terminal_history && !outcome.editor_token.empty()
            ? exclusion_key
            : std::string{};
  }
}

void EventLoop::process_pending_word_edit() {
  // Private ingress occurrences require native editor admission. The legacy
  // socket editor cannot establish that boundary, even with matching text.
  if (ingress_transport_) {
    pending_word_edit_.reset();
    pending_is_undo_ = false;
    return;
  }
  // Let the renderer publish the separator before the first AUTO caret read.
  // Stay in the input loop so new keys update the candidate during this time.
  const auto quiet =
      pending_word_edit_ ? std::chrono::milliseconds{6} : kAutoInputQuiet;
  const bool pinned_selection =
      pending_word_edit_ && pending_word_edit_->expected_selection_origin;
  if (!word_editor_ || word_editor_->busy() ||
      ((pending_is_undo_ || pinned_selection) &&
       word_editor_->has_pending_paste()) ||
      pause_down_ || modifiers_.any_ctrl() || modifiers_.any_shift() ||
      modifiers_.any_alt() || modifiers_.any_meta() || held_keys_.any() ||
      input_frame_size_ != 0 || !input_frame_accepts_.empty() ||
      stop_requested_.load(std::memory_order_relaxed) ||
      std::chrono::steady_clock::now() - last_key_event_at_ < quiet) {
    return;
  }
  // A poll timeout alone is not an admission fence: input may arrive between
  // that timeout and this call. Drain it on the next loop before preparation.
  pollfd input{STDIN_FILENO, POLLIN, 0};
  if (::poll(&input, 1, 0) != 0) {
    return;
  }
  std::optional<std::uint64_t> corrected_word;
  std::string corrected_original_key;
  if (!pending_word_edit_) {
    if (!undo_detector_ || !undo_detector_->ready())
      return;
    if (raw_word_candidate_ || !queued_word_candidates_.empty() ||
        !keyboard_observation_ ||
        (!buffer_.current_word().empty() && !active_word_visible_))
      return;
    auto candidate = std::find_if(
        word_history_.begin(), word_history_.end(), [&](const auto &word) {
          return word.lifecycle == TrackedWord::Lifecycle::Complete &&
                 word.correction_eligible && word.correction &&
                 (!word.retry_after_input_sequence ||
                  (text_input_sequence_ > *word.retry_after_input_sequence &&
                   word.retry_after_word_id &&
                   next_word_id_ > *word.retry_after_word_id &&
                   buffer_.current_word().empty()));
        });
    if (candidate == word_history_.end())
      return;
    corrected_original_key = word_exclusion_key(candidate->word);
    if (undo_detector_->is_excluded(corrected_original_key)) {
      candidate->correction_eligible = false;
      return;
    }
    std::string expected, replacement;
    std::vector<KeyEntry> source_keys;
    bool complete_source = true;
    const auto &correction = candidate->correction;
    if (!correction)
      return;
    bool allow_terminal = candidate->allow_terminal;
    int final_layout = candidate->target_layout;
    for (auto word = candidate; word != word_history_.end(); ++word) {
      const auto &visible = word->visible;
      if (!visible ||
          word->session_generation != candidate->session_generation ||
          word->focus_window != candidate->focus_window ||
          word->editor_token != candidate->editor_token)
        return;
      expected += *visible + word->trailing;
      replacement +=
          (word == candidate ? *correction : *visible) + word->trailing;
      complete_source &= word->source_keys.size() == word->word.size();
      source_keys.insert(source_keys.end(), word->source_keys.begin(),
                         word->source_keys.end());
      for (const char separator : word->trailing)
        source_keys.emplace_back(separator == '\t' ? KEY_TAB : KEY_SPACE,
                                 false);
      allow_terminal = allow_terminal && word->allow_terminal;
      if (word != candidate && word->source_layout >= 0)
        final_layout = word->source_layout;
    }
    if (!buffer_.current_word().empty()) {
      const auto &visible = active_word_visible_;
      if (!visible || input_history_editor_token_ != candidate->editor_token)
        return;
      expected += *visible;
      replacement += *visible;
      const auto tail = buffer_.current_word();
      source_keys.insert(source_keys.end(), tail.begin(), tail.end());
      allow_terminal =
          allow_terminal && input_history_observation_ &&
          same_typing_context(*input_history_observation_,
                              *keyboard_observation_) &&
          input_history_observation_->session_generation ==
              candidate->session_generation &&
          input_history_observation_->focus_window == candidate->focus_window;
    }
    pending_word_edit_ = WordEditRequest{
        std::move(expected),
        std::move(replacement),
        final_layout,
        keyboard_observation_->group,
        candidate->session_generation,
        WordEditOperation::Word,
        candidate->focus_window,
        keyboard_observation_->locked_mods,
        allow_terminal,
        0,
        std::nullopt,
        candidate->editor_token,
        complete_source ? std::move(source_keys) : std::vector<KeyEntry>{}};
    corrected_word = candidate->id;
  }
  if (!pending_word_edit_)
    return;
  WordEditRequest request = std::move(*pending_word_edit_);
  pending_word_edit_.reset();
  request.text_input_sequence = text_input_sequence_;
  request.last_text_input_at = last_text_input_at_;
  const bool undo = pending_is_undo_;
  pending_is_undo_ = false;
  const auto learned_word = std::move(pending_learning_word_);
  pending_learning_word_.clear();
  if (undo && std::chrono::steady_clock::now() - undo_applied_at_ > kUndoWindow) {
    undo_exclusion_key_.clear();
    return;
  }
  const bool protected_undo = undo && request.protected_space_inverse();
  macro_active_ = true;
  protected_undo_active_ = protected_undo;
  protected_undo_buffered_guard_ = false;
  const auto macro_started_at = std::chrono::steady_clock::now();
  WordEditOutcome outcome = word_editor_->execute(request);
  bool exact_inverse = true;
  const auto macro_us = std::chrono::duration_cast<std::chrono::microseconds>(
                            std::chrono::steady_clock::now() - macro_started_at)
                            .count();
  lifetime_telemetry_.macro_count.fetch_add(1, std::memory_order_relaxed);
  lifetime_telemetry_.macro_us_sum.fetch_add(
      static_cast<std::uint64_t>(std::max<std::int64_t>(0, macro_us)),
      std::memory_order_relaxed);
  lifetime_telemetry_.tail_len_sum.fetch_add(request.expected.size(),
                                             std::memory_order_relaxed);
  if (undo && learned_word.empty() &&
      outcome.status == WordEditStatus::Rejected &&
      !request.protected_space_inverse() &&
      outcome.allow_native_undo_fallback &&
      outcome.rejection_stage != "inverse_editor_changed" &&
      request.expected_position &&
      !request.expected_position->object.empty() &&
      request.expected_position->object != "/" &&
      request.expected_position->caret >= 0 &&
      request.expected_position->caret <=
          std::numeric_limits<std::int32_t>::max() &&
      !request.expected_editor_token.empty() && keyboard_observation_ &&
      keyboard_observation_->session_generation == request.session_generation &&
      (request.expected_focus == 0 ||
       keyboard_observation_->focus_window == request.expected_focus)) {
    WordEditRequest fallback{
        {},
        {},
        -1,
        keyboard_observation_->group,
        request.session_generation,
        WordEditOperation::NativeUndo,
        request.expected_focus != 0 ? request.expected_focus
                                    : keyboard_observation_->focus_window,
        keyboard_observation_->locked_mods,
        true,
        0,
        std::nullopt};
    fallback.expected_editor_token = request.expected_editor_token;
    fallback.expected_position = request.expected_position;
    outcome = word_editor_->execute(fallback);
    exact_inverse = false;
  }
  macro_active_ = false;
  const auto record =
      corrected_word ? std::find_if(word_history_.begin(), word_history_.end(),
                                    [&](const auto &word) {
                                      return word.id == *corrected_word;
                                    })
                     : word_history_.end();
  const auto corrected_task =
      record != word_history_.end() ? record->task_id : std::nullopt;
  complete_word_edit(request, outcome, undo, corrected_task,
                     corrected_original_key, exact_inverse, learned_word);
  if (outcome.status == WordEditStatus::Dispatched &&
      (outcome.trimmed_space_unrepaired || outcome.unverified_paste_extent)) {
    // A proven short body can still authorize undo without separator history.
    clear_word_history();
    buffer_.reset_all();
  } else if (outcome.status == WordEditStatus::Dispatched &&
             record != word_history_.end()) {
    // Apply AUTO to its own word, never to the live tail. Only the newest
    // record owns the predecessor retained by the physical input buffer.
    const bool latest = std::next(record) == word_history_.end() &&
                        buffer_.has_stored_separator();
    const auto &previous = buffer_.last_context();
    if (undo_request_ && buffer_.has_stored_separator() &&
        !buffer_.last_word().empty() && !outcome.editor_token.empty() &&
        previous.editor_token == outcome.editor_token &&
        outcome.original == request.expected) {
      const auto keys = buffer_.last_word();
      undo_request_->before_auto =
          WordEditRequest::AutoHistory{{keys.begin(), keys.end()},
                                       previous.visible,
                                       latest || previous.manually_edited};
    }
    record->visible = std::move(record->correction);
    record->source_keys = std::move(record->correction_keys);
    if (outcome.replacement != request.replacement) {
      record->visible = outcome.replacement.substr(
          0, outcome.replacement.find_first_of(" \t"));
      if (outcome.replacement_keys.size() >= record->source_keys.size())
        std::copy_n(outcome.replacement_keys.begin(),
                    record->source_keys.size(), record->source_keys.begin());
    }
    record->source_layout = record->target_layout;
    record->correction.reset();
    record->correction_eligible = false;
    if (key_entries_to_visible_text_checked(
            record->source_keys, record->source_layout, record->source_caps) !=
        record->visible)
      record->source_keys.clear();
    if (latest)
      buffer_.set_last_word(
          record->source_keys,
          {record->visible, record->editor_token, record->manually_edited});
  } else if (outcome.status == WordEditStatus::Dispatched && undo &&
             exact_inverse && request.before_auto &&
             outcome.editor_token == request.expected_editor_token &&
             !outcome.editor_token.empty() && buffer_.has_stored_separator()) {
    // AUTO can span several words. Only the committed slot can change.
    // Input invalidates pending undo, so the separators and live tail still
    // belong to this exact edit. Native undo cannot provide this guarantee.
    const auto &saved = *request.before_auto;
    buffer_.set_last_word(saved.keys, {saved.visible, outcome.editor_token,
                                       saved.manually_edited});
    word_history_.clear();
    input_history_editor_token_ = outcome.editor_token;
    retained_word_origin_ = buffer_.current_word().empty()
                                ? RetainedWordOrigin::None
                                : RetainedWordOrigin::Recheck;
  } else if (outcome.status == WordEditStatus::Dispatched) {
    const auto word_size = buffer_.get_active_word().size();
    const auto trailing = buffer_.current_word().empty()
                              ? buffer_.trailing()
                              : std::span<const ScanCode>{};
    const bool preserve_physical_history =
        word_size != 0 &&
        outcome.replacement_keys.size() == word_size + trailing.size() &&
        std::equal(trailing.begin(), trailing.end(),
                   outcome.replacement_keys.data() + word_size,
                   [](ScanCode code, const KeyEntry &key) {
                     return key.code == code && !key.shifted;
                   }) &&
        buffer_.replace_active_word(
            std::span{outcome.replacement_keys}.first(word_size));
    const bool retain_history =
        preserve_physical_history ||
        (outcome.terminal_history &&
         request.operation != WordEditOperation::CurrentWordCase);
    if (retain_history ||
        (!undo && request.operation == WordEditOperation::Word)) {
      if (undo)
        clear_word_history();
      std::string visible = outcome.replacement;
      const auto trailing =
          buffer_.current_word().empty() ? buffer_.trailing_length() : 0;
      if (visible.size() >= trailing)
        visible.resize(visible.size() - trailing);
      if (undo && outcome.terminal_history) {
        const auto characters =
            g_utf8_strlen(visible.data(), static_cast<gssize>(visible.size()));
        const auto wanted =
            static_cast<glong>(buffer_.get_active_word().size());
        if (characters > wanted)
          visible.erase(0, static_cast<std::size_t>(
                               g_utf8_offset_to_pointer(visible.data(),
                                                        characters - wanted) -
                               visible.data()));
      }
      active_word_visible_ = std::move(visible);
      active_word_manually_edited_ = true;
      if (retain_history) {
        input_history_editor_token_ = outcome.editor_token;
        if (trailing && !buffer_.last_word().empty())
          buffer_.set_last_word(
              buffer_.last_word(),
              {active_word_visible_, outcome.editor_token, true});
        if (!buffer_.current_word().empty() && !outcome.editor_token.empty())
          retained_word_origin_ = RetainedWordOrigin::Recheck;
      }
    } else {
      clear_word_history();
      buffer_.reset_all();
      active_word_manually_edited_ =
          request.operation == WordEditOperation::CurrentWordLayout ||
          request.operation == WordEditOperation::CurrentWordCase;
    }
  } else {
    if ((corrected_word || outcome.stale_word_origin) &&
        outcome.status == WordEditStatus::Rejected &&
        outcome.retry_policy == WordEditRetryPolicy::Never &&
        !outcome.terminal_history) {
      // Late analysis results require a matching history entry. Drop the
      // stale burst, but keep the last committed edit's independent undo.
      clear_word_history();
      buffer_.reset_all();
      if (undo_request_)
        undo_request_->before_auto.reset();
    } else if (corrected_word) {
      for (auto &word : word_history_)
        if (word.id == *corrected_word) {
          if (outcome.status == WordEditStatus::Rejected &&
              outcome.retry_policy == WordEditRetryPolicy::AfterFreshInput &&
              word.retry_attempts_remaining > 0) {
            --word.retry_attempts_remaining;
            word.retry_after_input_sequence = text_input_sequence_;
            word.retry_after_word_id = next_word_id_;
          } else {
            word.correction_eligible = false;
          }
        }
    }
    if (outcome.status != WordEditStatus::Rejected) {
      clear_word_history();
      terminal_insert_only_ = false;
      undo_request_.reset();
      buffer_.reset_all();
    }
  }
  std::string dispatch_log = "[punto] Word edit dispatch status=" +
                             std::to_string(static_cast<int>(outcome.status));
  if (outcome.status != WordEditStatus::Dispatched) {
    dispatch_log += " rejection_stage=";
    dispatch_log += outcome.rejection_stage;
    dispatch_log += " retry_policy=";
    dispatch_log += std::to_string(static_cast<int>(outcome.retry_policy));
  }
  std::cerr << dispatch_log + '\n';
  // The original deadline limits rearm. The physical Ctrl press carries
  // duplicate suppression until its gesture ends, even on refusal.
  const bool clean_protected_undo_refusal =
      protected_undo && outcome.status == WordEditStatus::Rejected &&
      (outcome.rejection_stage == "xinput" ||
       outcome.rejection_stage == "inverse_prepared_clean") &&
      user_input_sequence_ == undo_input_sequence_;
  // A buffered gesture belongs to the inverse even when its target is lost.
  protected_undo_active_ = protected_undo;
  protected_undo_buffered_guard_ = false;
  if (protected_undo_active_ && !ingress_transport_) {
    // Capture already-readable evdev events before releasing protection or
    // re-arming a clean refusal, regardless of the inverse outcome.
    for (std::size_t reads = 0;
         reads < kMacroEventCapacity &&
         pending_events_.size() < kMacroEventCapacity && !macro_input_eof_ &&
         !held_tab_ && !stop_requested_.load(std::memory_order_relaxed);
         ++reads) {
      std::array<pollfd, 2> descriptors{
          {{STDIN_FILENO, POLLIN, 0}, {stop_signal_fd_, POLLIN, 0}}};
      const int ready = ::poll(descriptors.data(), descriptors.size(), 0);
      if (ready < 0) {
        if (errno == EINTR)
          continue;
        fail_input_pipeline();
        break;
      }
      if (descriptors[1].revents & POLLIN) {
        drain_fd(stop_signal_fd_);
        request_stop();
        break;
      }
      if (ready == 0 || descriptors[1].revents != 0)
        break;
      if (descriptors[0].revents & (POLLIN | POLLHUP)) {
        const auto before_events = pending_events_.size();
        const auto status = read_and_buffer_input_event();
        if (status == MacroReadStatus::Closed)
          break;
        if (status == MacroReadStatus::Ignored)
          continue;
        if (input_frame_size_ != 0 || pending_events_.size() == before_events)
          break;
      } else if (descriptors[0].revents & (POLLERR | POLLNVAL)) {
        fail_input_pipeline();
        break;
      } else {
        break;
      }
    }
  }
  const bool protected_undo_capacity_reached =
      protected_undo_active_ && pending_events_.size() >= kMacroEventCapacity;
  drain_pending_events();
  const bool rearm_clean_protected_undo =
      clean_protected_undo_refusal && protected_undo_active_ &&
      !protected_undo_capacity_reached && !undo_request_ &&
      !raw_word_candidate_ && queued_word_candidates_.empty() &&
      !pending_word_edit_ && !pending_is_undo_ && !held_tab_ && !pause_down_ &&
      pending_events_.empty() && !read_frame_passthrough_ &&
      !macro_input_eof_ && !stop_requested_.load(std::memory_order_relaxed) &&
      exit_code_ == 0 && !config_load_pending_ &&
      (!ipc_mailbox_ || !ipc_mailbox_->has_pending_mutation()) &&
      user_input_sequence_ == undo_input_sequence_ &&
      std::chrono::steady_clock::now() - undo_applied_at_ <= kUndoWindow;
  if (undo) {
    if (rearm_clean_protected_undo) {
      // Refused cleanly before any paste. Keep the original inverse for the
      // next physical gesture, including its position and original deadline.
      undo_request_ = std::move(request);
      if (!learned_word.empty())
        undo_exclusion_key_ = learned_word;
    } else {
      undo_exclusion_key_.clear();
    }
  }
  const bool has_captured_protected_frame = std::any_of(
      read_frame_events_.begin(), read_frame_events_.end(),
      [](const CapturedEvent &event) {
        return event.captured_during_protected_undo;
      });
  protected_undo_buffered_guard_ =
      protected_undo_active_ && has_captured_protected_frame &&
      user_input_sequence_ == undo_input_sequence_;
  protected_undo_active_ = false;
}

bool EventLoop::macro_queue_admissible() const noexcept {
  return !macro_input_eof_ && pending_events_.size() < kMacroEventCapacity &&
         input_frame_size_ == 0 && read_frame_events_.empty() &&
         !read_frame_passthrough_ && !pause_down_ && !modifiers_.any_ctrl() &&
         !modifiers_.any_shift() && !modifiers_.any_alt() &&
         !modifiers_.any_meta() &&
         !stop_requested_.load(std::memory_order_relaxed) &&
         (!ipc_mailbox_ || !ipc_mailbox_->has_pending_mutation());
}

bool EventLoop::macro_input_idle(
    std::chrono::steady_clock::time_point deadline) {
  if (std::chrono::steady_clock::now() >= deadline || !macro_queue_admissible())
    return false;

  const bool held_tab_macro = held_tab_ && macro_active_;
  const bool protected_undo_macro =
      !ingress_transport_ && !held_tab_ && macro_active_ &&
      protected_undo_active_;
  if (protected_undo_macro) {
    if (held_keys_.any())
      return false;
    ScanCode ctrl_code = 0;
    bool z_down = false;
    bool ctrl_seen_z = false;
    bool frame_has_key = false;
    bool pending_msc = false;
    std::size_t next_event = 0;
    while (std::chrono::steady_clock::now() < deadline) {
      if (next_event == pending_events_.size()) {
        std::array<pollfd, 2> descriptors{
            {{STDIN_FILENO, POLLIN, 0}, {stop_signal_fd_, POLLIN, 0}}};
        const int ready = ::poll(descriptors.data(), descriptors.size(), 0);
        if (std::chrono::steady_clock::now() >= deadline ||
            stop_requested_.load(std::memory_order_relaxed) ||
            descriptors[1].revents != 0 ||
            (ipc_mailbox_ && ipc_mailbox_->has_pending_mutation()))
          return false;
        if (ready == 0)
          return (ctrl_code == 0 || ctrl_seen_z) && !frame_has_key &&
                 !pending_msc && input_frame_size_ == 0;
        if (ready < 0 || descriptors[0].revents != POLLIN ||
            pending_events_.size() >= kMacroEventCapacity ||
            read_and_buffer_input_event(deadline) != MacroReadStatus::Ready ||
            input_frame_size_ != 0 || next_event == pending_events_.size() ||
            pending_events_.size() >= kMacroEventCapacity)
          return false;
      }

      const auto &event = pending_events_[next_event++];
      if (event.type == EV_MSC && event.code == MSC_SCAN) {
        if (pending_msc || frame_has_key)
          return false;
        pending_msc = true;
      } else if (event.type == EV_KEY) {
        if (frame_has_key)
          return false;
        if (event.code == KEY_LEFTCTRL || event.code == KEY_RIGHTCTRL) {
          if (event.value == 1) {
            if (ctrl_code != 0 || z_down)
              return false;
            ctrl_code = event.code;
            ctrl_seen_z = false;
          } else if (event.value == 2) {
            if (ctrl_code != event.code)
              return false;
          } else if (event.value == 0) {
            if (ctrl_code != event.code || !ctrl_seen_z)
              return false;
            ctrl_code = 0;
            ctrl_seen_z = false;
          } else {
            return false;
          }
        } else if (event.code == KEY_Z) {
          if (event.value == 1) {
            if (ctrl_code == 0 || z_down)
              return false;
            z_down = true;
            ctrl_seen_z = true;
          } else if (event.value == 2) {
            if (ctrl_code == 0 || !z_down)
              return false;
          } else if (event.value == 0) {
            if (!z_down)
              return false;
            z_down = false;
          } else {
            return false;
          }
        } else {
          return false;
        }
        frame_has_key = true;
        pending_msc = false;
      } else if (event.type == EV_SYN && event.code == SYN_REPORT &&
                 event.value == 0) {
        if (!frame_has_key || pending_msc)
          return false;
        frame_has_key = false;
      } else {
        return false;
      }
    }
    return false;
  }
  if (held_tab_macro) {
    if (!held_keys_.test(KEY_TAB) || held_keys_.count() != 1U)
      return false;
  } else if (!pending_events_.empty() || held_keys_.any()) {
    return false;
  }

  std::size_t next_event = 0;
  bool saw_release = false;
  bool saw_syn = false;
  while (std::chrono::steady_clock::now() < deadline) {
    if (next_event == pending_events_.size()) {
      std::array<pollfd, 2> descriptors{
          {{STDIN_FILENO, POLLIN, 0}, {stop_signal_fd_, POLLIN, 0}}};
      const int ready = ::poll(descriptors.data(), descriptors.size(), 0);
      if (std::chrono::steady_clock::now() >= deadline ||
          stop_requested_.load(std::memory_order_relaxed) ||
          descriptors[1].revents != 0 ||
          (ipc_mailbox_ && ipc_mailbox_->has_pending_mutation()))
        return false;
      if (ready == 0)
        return pending_events_.empty() || saw_syn;
      if (ready < 0 || !held_tab_macro || saw_syn ||
          descriptors[0].revents != POLLIN ||
          read_and_buffer_input_event(deadline) != MacroReadStatus::Ready ||
          input_frame_size_ != 0 || next_event == pending_events_.size())
        return false;
    }

    const auto &event = pending_events_[next_event++];
    if (saw_syn)
      return false;
    if (next_event == 1 && event.type == EV_MSC && event.code == MSC_SCAN)
      continue;
    if (!saw_release && event.type == EV_KEY && event.code == KEY_TAB &&
        event.value == 0) {
      saw_release = true;
    } else if (saw_release && event.type == EV_SYN &&
               event.code == SYN_REPORT && event.value == 0) {
      saw_syn = true;
    } else {
      return false;
    }
  }
  return false;
}

bool EventLoop::macro_can_complete_space(const PrintableKeys &printable) {
  if (!macro_active_ || ingress_transport_ || held_tab_ || !x11_session_ ||
      !x11_session_->is_valid())
    return false;
  if (macro_input_idle(std::chrono::steady_clock::time_point::max()))
    return true;
  if (!macro_queue_admissible() || held_keys_.any())
    return false;

  const bool num_lock_on =
      keyboard_observation_ && keyboard_observation_->num_lock_mask != 0 &&
      (keyboard_observation_->locked_mods &
       keyboard_observation_->num_lock_mask) != 0;
  const auto cfg = std::atomic_load(&config_);
  std::optional<ScanCode> shift;
  bool shifted_text = false;
  const auto printable_key = [&](ScanCode code) noexcept {
    if (code >= KEY_CNT || !printable.levels[shift.has_value()].test(code))
      return false;
    if (shift && *shift == cfg->hotkey.modifier && code == cfg->hotkey.key)
      return false;
    if (code == KEY_SPACE)
      return !shift;
    if (!is_letter_key(code))
      return false;
    return !is_keypad_numeric(code) || (num_lock_on && !shift);
  };

  std::bitset<KEY_CNT> pending_pressed{};
  std::size_t next_event = 0;
  bool frame_has_key = false;
  bool pending_msc = false;
  for (;;) {
    if (next_event == pending_events_.size()) {
      std::array<pollfd, 2> descriptors{
          {{STDIN_FILENO, POLLIN, 0}, {stop_signal_fd_, POLLIN, 0}}};
      const int ready = ::poll(descriptors.data(), descriptors.size(), 0);
      if (stop_requested_.load(std::memory_order_relaxed) ||
          descriptors[1].revents != 0 ||
          (ipc_mailbox_ && ipc_mailbox_->has_pending_mutation()))
        return false;
      if (ready == 0)
        return !shift && !frame_has_key && !pending_msc && input_frame_size_ == 0;
      if (ready < 0 || descriptors[0].revents != POLLIN ||
          pending_events_.size() >= kMacroEventCapacity ||
          read_and_buffer_input_event() != MacroReadStatus::Ready ||
          input_frame_size_ != 0 || next_event == pending_events_.size() ||
          pending_events_.size() >= kMacroEventCapacity)
        return false;
    }

    const auto &event = pending_events_[next_event++];
    if (event.type == EV_MSC && event.code == MSC_SCAN) {
      if (pending_msc)
        return false;
      pending_msc = true;
    } else if (event.type == EV_KEY && event.code < KEY_CNT) {
      // Only a complete mapped Shift chord containing printable input can
      // follow a repaired separator. A lone modifier is still a cancellation.
      if (printable.shifts.test(event.code)) {
        if (event.value == 1 && !shift) {
          shift = event.code;
          shifted_text = false;
        } else if (event.value == 0 && shift == event.code && shifted_text) {
          shift.reset();
        } else {
          return false;
        }
      } else if (event.value == 1 && printable_key(event.code)) {
        shifted_text |= shift.has_value();
        pending_pressed.set(event.code);
      } else if (event.value == 2) {
        if (!pending_pressed.test(event.code) || !printable_key(event.code))
          return false;
      } else if (event.value == 0) {
        if (!pending_pressed.test(event.code))
          return false;
        pending_pressed.reset(event.code);
      } else {
        return false;
      }
      frame_has_key = true;
      pending_msc = false;
    } else if (event.type == EV_SYN && event.code == SYN_REPORT &&
               event.value == 0) {
      if (!frame_has_key || pending_msc)
        return false;
      frame_has_key = false;
    } else {
      return false;
    }
  }
}

EventLoop::MacroReadStatus EventLoop::read_and_buffer_input_event(
    std::chrono::steady_clock::time_point deadline) {
  input_event event{};
  const auto status = read_input_event(
      STDIN_FILENO, event, input_frame_bytes_, input_frame_size_);
  if (status == ReadEventStatus::Again)
    return MacroReadStatus::Ready;
  if (status != ReadEventStatus::Ok) {
    macro_input_eof_ = true;
    if (status != ReadEventStatus::Eof)
      fail_input_pipeline();
    return MacroReadStatus::Closed;
  }
#if defined(PUNTO_DELIVERED_TRIGGER_PROTOTYPE)
  if (is_source_private_control(event))
    return MacroReadStatus::Ignored;
#endif
  note_input_event_accepted(event);
  pending_events_.push_back(capture_event(event, deadline));
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
  if (pending_events_.size() == kMacroEventCapacity) {
    std::cerr << "[punto-e2e] macro_event_capacity reached=4096\n";
  }
#endif
  return MacroReadStatus::Ready;
}

bool EventLoop::wait_and_buffer(std::chrono::steady_clock::time_point deadline,
                                int peer_fd, short peer_events) {
  const bool has_peer = peer_fd >= 0 && peer_fd != STDIN_FILENO &&
                        peer_fd != stop_signal_fd_ && peer_events != 0;
  for (;;) {
    const auto now = std::chrono::steady_clock::now();
    if (now >= deadline)
      break;
    if (stop_requested_.load(std::memory_order_relaxed) ||
        (ipc_mailbox_ && ipc_mailbox_->has_pending_mutation()) ||
        pending_events_.size() >= kMacroEventCapacity || macro_input_eof_)
      return false;
    std::array<pollfd, 3> descriptors{{{STDIN_FILENO, POLLIN, 0},
                                       {stop_signal_fd_, POLLIN, 0},
                                       {peer_fd, peer_events, 0}}};
    int result = 0;
    if (has_peer) {
      const auto remaining = std::min(
          std::chrono::duration_cast<std::chrono::nanoseconds>(deadline - now),
          std::chrono::nanoseconds{1'000'000});
      timespec timeout{};
      timeout.tv_sec =
          static_cast<time_t>(remaining.count() / 1'000'000'000LL);
      timeout.tv_nsec =
          static_cast<long>(remaining.count() % 1'000'000'000LL);
      result =
          ::ppoll(descriptors.data(), descriptors.size(), &timeout, nullptr);
    } else {
      const auto remaining =
          std::chrono::duration_cast<std::chrono::milliseconds>(deadline - now);
      result = ::poll(
          descriptors.data(), 2U,
          static_cast<int>(std::clamp<long long>(remaining.count(), 0, 5)));
    }
    if (result < 0) {
      if (errno == EINTR)
        continue;
      fail_input_pipeline();
      return false;
    }
    if (descriptors[1].revents & POLLIN) {
      drain_fd(stop_signal_fd_);
      request_stop();
      return false;
    }
    if (descriptors[0].revents & (POLLIN | POLLHUP)) {
      const auto status = read_and_buffer_input_event(deadline);
      if (status == MacroReadStatus::Closed)
        return false;
      if (status == MacroReadStatus::Ignored) {
        if (has_peer && descriptors[2].revents != 0)
          break;
        continue;
      }
    } else if (descriptors[0].revents & (POLLERR | POLLNVAL)) {
      fail_input_pipeline();
      return false;
    }
    if (word_editor_)
      word_editor_->pump();
    if (has_peer && descriptors[2].revents != 0)
      break;
  }
  return !stop_requested_.load(std::memory_order_relaxed) &&
         !macro_input_eof_ && pending_events_.size() < kMacroEventCapacity &&
         (!ipc_mailbox_ || !ipc_mailbox_->has_pending_mutation());
}

void EventLoop::drain_pending_events() {
  if (macro_active_ || held_tab_)
    return;
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
  const bool capacity_drain = pending_events_.size() == kMacroEventCapacity;
#endif
  while (!pending_events_.empty()) {
    auto event = std::move(pending_events_.front());
    pending_events_.pop_front();
    if (read_frame_passthrough_) {
      handle_captured_event(event);
      if (event.type == EV_SYN && event.code == SYN_REPORT) {
        ++input_frame_sequence_;
        note_input_event_committed(event);
        read_frame_passthrough_ = false;
      }
      if (exit_code_ != 0 && stop_requested_.load(std::memory_order_relaxed)) {
        break;
      }
      continue;
    }
    if (read_frame_events_.empty()) {
      read_frame_started_at_ = std::chrono::steady_clock::now();
    }
    const bool is_syn_report =
        event.type == EV_SYN && event.code == SYN_REPORT;
    read_frame_events_.push_back(std::move(event));
    if (read_frame_events_.size() > kMacroEventCapacity) {
      fail_input_pipeline();
      request_stop();
      break;
    }
    if (is_syn_report) {
      dispatch_read_frame();
    }
    if (exit_code_ != 0 && stop_requested_.load(std::memory_order_relaxed)) {
      break;
    }
    if (held_tab_) {
      break;
    }
  }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
  if (capacity_drain) {
    std::cerr << "[punto-e2e] macro_capacity_drained retained_frame_events="
              << read_frame_events_.size() << '\n';
  }
#endif
  if (macro_input_eof_ && !held_tab_ && pending_events_.empty()) {
    const bool incomplete = input_frame_size_ != 0 ||
                            !input_frame_accepts_.empty() ||
                            !read_frame_events_.empty();
    if (!ingress_transport_) {
      ModifierState eof_modifiers = modifiers_;
      bool eof_swallow_z = swallow_z_until_release_;
      auto eof_owned_ctrl = protected_undo_ctrl_;
      bool eof_protected_undo =
          (protected_undo_active_ || protected_undo_buffered_guard_) &&
          user_input_sequence_ == undo_input_sequence_;
      const auto cfg = std::atomic_load(&config_);
      for (const auto &event : read_frame_events_) {
        if (event.type == EV_KEY) {
          const ScanCode code = event.code;
          const bool is_release = event.value == 0;
          const bool is_repeat = event.value == 2;
          if (code == KEY_PAUSE) {
            if (event.value == 1)
              eof_protected_undo = false;
            continue;
          }
          if (is_modifier(code)) {
            const bool layout_hotkey =
                !is_release && !is_repeat && code == cfg->hotkey.key &&
                exact_modifier_active(eof_modifiers, cfg->hotkey.modifier);
            if (layout_hotkey)
              eof_protected_undo = false;
            track_protected_ctrl(eof_owned_ctrl, event,
                                 event.captured_during_protected_undo);
            apply_modifier_state(eof_modifiers, code, !is_release);
            emit_captured_event(event);
            continue;
          }
          if (code == KEY_Z && eof_swallow_z) {
            if (is_release)
              eof_swallow_z = false;
            continue;
          }
          if (code == KEY_Z && is_repeat && eof_owned_ctrl.any())
            continue;
          if (event.value == 1 && code == KEY_Z &&
              (eof_owned_ctrl.any() ||
               (plain_ctrl(eof_modifiers) && eof_protected_undo &&
                event.captured_during_protected_undo))) {
            eof_swallow_z = true;
            continue;
          }
          if (!is_release)
            eof_protected_undo = false;
        }
        emit_captured_event(event);
      }
      protected_undo_buffered_guard_ = false;
    }
    read_frame_events_.clear();
    if (incomplete) {
      fail_input_pipeline();
      std::cerr << "[punto] stdin closed with an incomplete input frame\n";
    } else {
      std::cerr << "[punto] stdin closed, exiting gracefully\n";
    }
    request_stop();
  }
}
IpcResult EventLoop::stats_report() const {
  const StallHealthSnapshot x11_health = x11_health_.snapshot();
  StallHealthSnapshot analysis_health = analysis_health_.snapshot();
  if (!analysis_pool_ && analysis_health.health != ComponentHealth::Failed) {
    analysis_health.health = ComponentHealth::Degraded;
    analysis_health.in_flight = dictionary_load_pending_;
  }
  const StallHealthSnapshot input_health = input_health_.snapshot();
  const std::uint64_t analyzed =
      lifetime_telemetry_.analyzed_words.load(std::memory_order_relaxed);
  const std::uint64_t queue_sum =
      lifetime_telemetry_.queue_us_sum.load(std::memory_order_relaxed);
  const std::uint64_t analysis_sum =
      lifetime_telemetry_.analysis_us_sum.load(std::memory_order_relaxed);
  const std::uint64_t macro_count =
      lifetime_telemetry_.macro_count.load(std::memory_order_relaxed);
  const std::uint64_t macro_sum =
      lifetime_telemetry_.macro_us_sum.load(std::memory_order_relaxed);
  const std::uint64_t tail_sum =
      lifetime_telemetry_.tail_len_sum.load(std::memory_order_relaxed);

  std::string stats;
  stats.reserve(512);
  stats += "x11_health=";
  stats += component_health_name(x11_health.health);
  stats += " analysis_health=";
  stats += component_health_name(analysis_health.health);
  stats += " input_health=";
  stats += component_health_name(input_health.health);
  stats +=
      " x11_last_progress_ms=" + std::to_string(x11_health.last_progress_ms);
  stats += " analysis_last_progress_ms=" +
           std::to_string(analysis_health.last_progress_ms);
  stats += " input_last_progress_ms=" +
           std::to_string(input_health.last_progress_ms);
  stats +=
      " analysis_outstanding=" + std::to_string(analysis_accepted_at_.size());
  stats += " input_in_flight=";
  stats += input_health.in_flight ? "1" : "0";
  stats += " log_dropped=" + std::to_string(dropped_log_records());
  stats += " text_mutation=x11";
  stats += " enabled=";
  stats += runtime_auto_enabled_ ? "1" : "0";
  stats += " configured_enabled=";
  const auto configured = std::atomic_load(&config_);
  stats += configured && configured->auto_switch.enabled ? "1" : "0";
  stats += " config_pending=";
  stats += config_load_pending_ ? "1" : "0";
  stats += " config_generation=" + std::to_string(config_load_generation_);
  stats += " config_result=";
  switch (config_load_status_) {
  case ConfigLoadStatus::None:
    stats += "none";
    break;
  case ConfigLoadStatus::Ok:
    stats += "ok";
    break;
  case ConfigLoadStatus::Error:
    stats += "error";
    break;
  }
  stats += " analyzed=" + std::to_string(analyzed);
  stats += " need_switch=" +
           std::to_string(lifetime_telemetry_.need_switch_words.load(
               std::memory_order_relaxed));
  stats += " corrections=" + std::to_string(word_dispatches_);
  stats += " word_dispatches=" + std::to_string(word_dispatches_);
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
  stats += " history_words=" + std::to_string(word_history_.size());
  stats += " history_max_words=" + std::to_string(max_word_history_size_);
  stats +=
      " raw_candidates=" +
      std::to_string(raw_word_candidate_ ? queued_word_candidates_.size() + 1U
                                         : queued_word_candidates_.size());
  stats += " raw_queued_candidates=" +
           std::to_string(queued_word_candidates_.size());
#endif
  stats += " pending_words=";
  stats += raw_word_candidate_ || !queued_word_candidates_.empty() ||
                   pending_word_edit_ ||
                   std::any_of(word_history_.begin(), word_history_.end(),
                               [](const auto &word) {
                                 return word.lifecycle ==
                                            TrackedWord::Lifecycle::Complete &&
                                        word.correction_eligible &&
                                        word.correction;
                               })
               ? "1"
               : "0";
  stats +=
      " ready_results=" + std::to_string(lifetime_telemetry_.ready_results.load(
                              std::memory_order_relaxed));
  stats += " worker_threads=" +
           std::to_string(analysis_pool_ ? analysis_pool_->worker_count() : 0);
  stats +=
      " daemon_peers=" + std::to_string(analysis_thread_budget_.daemon_count);
  stats += " analysis_mode=";
  stats += analysis_thread_budget_.manual_override ? "fixed" : "auto";
  stats += " control_plane=";
  stats += control_plane_primary_.load(std::memory_order_acquire) ? "primary"
                                                                  : "secondary";
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
  stats += " status_generation=" + std::to_string(applied_status_generation_);
  stats += " applied_config_generation=" +
           std::to_string(applied_config_generation_);
#endif
  stats +=
      " queued_tasks=" +
      std::to_string(analysis_pool_ ? analysis_pool_->pending_task_count() : 0);
  stats += " avg_queue_us=" +
           std::to_string(analyzed > 0 ? queue_sum / analyzed : 0);
  stats += " avg_analysis_us=" +
           std::to_string(analyzed > 0 ? analysis_sum / analyzed : 0);
  stats += " avg_macro_us=" +
           std::to_string(macro_count > 0 ? macro_sum / macro_count : 0);
  stats += " avg_macro_payload_bytes=" +
           std::to_string(macro_count > 0 ? tail_sum / macro_count : 0);
  const auto learning = undo_detector_ ? undo_detector_->persistence_snapshot()
                                       : UndoDetector::PersistenceSnapshot{};
  stats += " learning_ready=";
  stats += learning.ready ? "1" : "0";
  stats += " learning_pending=";
  stats += learning.pending ? "1" : "0";
  stats += " learning_failed=";
  stats += learning.failed ? "1" : "0";
  stats += " exclusions=" + std::to_string(learning.exclusions);
  stats += " learning_generation=" + std::to_string(learning.generation);
  stats += " learning_completed_generation=" +
           std::to_string(learning.completed_generation);
  stats += " learning_failed_generation=" +
           std::to_string(learning.failed_generation);
  stats += " daemon_epoch=" + std::to_string(daemon_epoch_);

  return {true, std::move(stats)};
}

IpcResult
EventLoop::reload_config(const std::string &config_path,
                         std::optional<std::uint64_t> control_plane_generation,
                         std::optional<std::uint64_t> x11_config_generation,
                         bool promotion_reconciliation) {
  if (config_load_pending_) {
    return {false, "Config reload in progress"};
  }

  const std::filesystem::path system_root{"/etc/punto"};
  std::optional<std::filesystem::path> user_root;
  std::optional<X11SessionInfo> session_authority;
  auto session_lease = [this]() -> std::optional<X11Session::WriteLease> {
    if (!x11_session_) {
      return std::nullopt;
    }
    return x11_session_->acquire_write_lease();
  }();
  if (session_lease) {
    const X11SessionInfo &info = session_lease->info();
    session_authority = info;
    if (!info.xdg_config_home.empty()) {
      user_root = std::filesystem::path{info.xdg_config_home} / "punto";
    } else if (!info.home_dir.empty()) {
      user_root = std::filesystem::path{info.home_dir} / ".config" / "punto";
    }
  }

  std::string normalized_requested_path;
  if (!config_path.empty()) {
    const std::filesystem::path requested{config_path};
    if (!requested.is_absolute()) {
      return {false, "Invalid path"};
    }
    const std::filesystem::path normalized = requested.lexically_normal();
    const bool allowed = path_is_beneath(normalized, system_root) ||
                         (user_root && path_is_beneath(normalized, *user_root));
    if (!allowed) {
      return {false, "Invalid path"};
    }
    normalized_requested_path = normalized.string();
  }

  ConfigLoadTask task;
  task.generation = ++config_load_generation_;
  task.status_generation_at_admission = applied_status_generation_;
  task.system_root = system_root;
  task.user_root = std::move(user_root);
  task.session_authority = std::move(session_authority);
  task.control_plane_generation = control_plane_generation;
  task.x11_config_generation = x11_config_generation;
  task.requested_path = std::move(normalized_requested_path);
  task.promotion_reconciliation = promotion_reconciliation;
  {
    std::lock_guard<std::mutex> lock{config_loader_state_->mutex};
    if (config_loader_state_->stop_requested ||
        config_loader_state_->request.has_value() ||
        config_loader_state_->completion.has_value()) {
      return {false, "Config loader unavailable"};
    }
    config_loader_state_->request = std::move(task);
  }
  config_load_pending_ = true;
  reset_async_state();
  config_load_status_ = ConfigLoadStatus::None;
  config_loader_state_->condition.notify_all();
  return {true, "Scheduled"};
}

void EventLoop::request_x11_config_reload() {
  const std::uint64_t generation = ++x11_config_generation_;
  if (config_load_pending_) {
    pending_x11_config_generation_ = generation;
    return;
  }

  IpcResult result = reload_config({}, std::nullopt, generation);
  if (!result.success) {
    pending_x11_config_generation_ = generation;
    std::cerr << "[punto] Warning: config reload after X11 refresh deferred: "
              << result.message << "\n";
  }
}

void EventLoop::retry_pending_x11_config_reload() {
  if (!pending_x11_config_generation_ || config_load_pending_ ||
      !x11_session_ || !x11_session_->is_valid()) {
    return;
  }

  const std::uint64_t generation = *pending_x11_config_generation_;
  pending_x11_config_generation_.reset();
  if (generation != x11_config_generation_) {
    return;
  }

  IpcResult result = reload_config({}, std::nullopt, generation);
  if (!result.success) {
    if (generation == x11_config_generation_) {
      pending_x11_config_generation_ = generation;
    }
    std::cerr << "[punto] Warning: deferred X11 config reload failed: "
              << result.message << "\n";
  }
}

void EventLoop::poll_config_load_completion() {
  std::optional<ConfigLoadCompletion> completion;
  {
    std::lock_guard<std::mutex> lock{config_loader_state_->mutex};
    if (config_loader_state_->completion) {
      completion = std::move(config_loader_state_->completion);
      config_loader_state_->completion.reset();
    }
  }
  if (!completion) {
    return;
  }

  config_load_pending_ = false;
  const auto finish = [this]() { retry_pending_x11_config_reload(); };
  if (completion->task.generation != config_load_generation_ ||
      (completion->task.x11_config_generation &&
       *completion->task.x11_config_generation != x11_config_generation_)) {
    config_load_status_ = pending_x11_config_generation_
                              ? ConfigLoadStatus::None
                              : ConfigLoadStatus::Error;
    std::cerr << "[punto] Config reload superseded by newer session\n";
    finish();
    return;
  }

  ConfigLoadOutcome &loaded = completion->outcome;
  if (loaded.result != ConfigResult::Ok) {
    config_load_status_ = ConfigLoadStatus::Error;
    std::cerr << "[punto] Config reload failed: " << loaded.error << "\n";
    finish();
    return;
  }

  auto authority_lease =
      [this, &completion]() -> std::optional<X11Session::WriteLease> {
    const auto &task = completion->task;
    if (!task.user_root ||
        !path_is_beneath(completion->outcome.used_path, *task.user_root)) {
      return std::nullopt;
    }
    if (!task.session_authority || !x11_session_) {
      return std::nullopt;
    }
    auto lease = x11_session_->acquire_write_lease();
    if (!lease ||
        !same_config_authority(lease->info(), *task.session_authority)) {
      return std::nullopt;
    }
    return lease;
  }();
  const bool user_config =
      completion->task.user_root &&
      path_is_beneath(loaded.used_path, *completion->task.user_root);
  if (user_config && !authority_lease) {
    config_load_status_ = ConfigLoadStatus::Error;
    std::cerr << "[punto] Config reload discarded after session change\n";
    finish();
    return;
  }

  try {
    auto old_cfg = std::atomic_load(&config_);
    auto new_cfg = std::make_shared<Config>(std::move(loaded.config));

    std::shared_ptr<const Config> cfg_const = new_cfg;

    // A peer reload carries authoritative runtime state, and a newer SET must
    // win over an older asynchronous primary reload. Session refreshes apply
    // defaults once, then preserve the established runtime intent.
    bool next_enabled = runtime_auto_enabled_;
    if (control_plane_primary_.load(std::memory_order_acquire) &&
        !completion->task.control_plane_generation &&
        (!completion->task.x11_config_generation ||
         !runtime_status_established_) &&
        completion->task.status_generation_at_admission ==
            applied_status_generation_) {
      next_enabled = new_cfg->auto_switch.enabled;
    }
    const auto publication =
        control_plane_primary_.load(std::memory_order_acquire)
            ? publish_control_plane_state(true, true, *new_cfg, next_enabled)
            : ControlPlanePublicationResult::Durable;
    if (publication == ControlPlanePublicationResult::NotPublished) {
      config_load_status_ = ConfigLoadStatus::Error;
      finish();
      return;
    }
    std::atomic_store(&config_, std::move(cfg_const));
    runtime_auto_enabled_ = next_enabled;
    runtime_status_established_ = true;
    // Admission already fenced the previous epoch. Keep diagnostics submitted
    // during this load while discarding any remaining editor candidate.
    finalize_queued_words();
    clear_word_history();
    terminal_insert_only_ = false;
    undo_request_.reset();
    undo_exclusion_key_.clear();
    pending_learning_word_.clear();
    if (learning_gesture_ != LearningGesture::None)
      learning_gesture_ = LearningGesture::Finished;
    if (undo_detector_) {
      undo_detector_->load_from_file();
    }
    pending_word_edit_.reset();
    buffer_.reset_all();
    if (word_editor_)
      word_editor_->reset();
    if (sound_manager_)
      sound_manager_->set_enabled(new_cfg->sound.enabled);
    update_log_level(new_cfg->logging.level);

    if (old_cfg && (old_cfg->runtime.analysis_threads !=
                        new_cfg->runtime.analysis_threads ||
                    old_cfg->runtime.max_analysis_threads_per_daemon !=
                        new_cfg->runtime.max_analysis_threads_per_daemon)) {
      std::cerr << "[punto] runtime thread settings changed; restart "
                   "punto/udevmon to apply\n";
    }

    std::cerr << "[punto] Configuration reloaded: " << loaded.used_path << "\n";
    std::cerr << "[punto] auto_switch: enabled=" << new_cfg->auto_switch.enabled
              << ", threshold=" << new_cfg->auto_switch.threshold
              << ", min_word_len=" << new_cfg->auto_switch.min_word_len
              << ", min_score=" << new_cfg->auto_switch.min_score
              << ", max_rollback_words="
              << new_cfg->auto_switch.max_rollback_words << '\n';

    if (completion->task.control_plane_generation) {
      std::lock_guard<std::mutex> lock(control_plane_mutex_);
      applied_config_generation_ = *completion->task.control_plane_generation;
      if (completion->task.promotion_reconciliation &&
          completion->used_promotion_fallback) {
        promotion_fallback_applied_generation_ =
            completion->task.control_plane_generation;
      }
    }

    config_load_status_ = publication == ControlPlanePublicationResult::Durable
                              ? ConfigLoadStatus::Ok
                              : ConfigLoadStatus::Error;
  } catch (...) {
    config_load_status_ = ConfigLoadStatus::Error;
    std::cerr << "[punto] Config commit failed\n";
  }
  finish();
}

} // namespace punto
