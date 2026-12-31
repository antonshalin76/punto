#include "punto/accessible_context.hpp"

#include <algorithm>
#include <array>
#include <set>
#include <unordered_map>
#include <utility>
#include <vector>
#if defined(PUNTO_SESSION_BRIDGE_APP_E2E)
#include <unistd.h>
#endif

namespace punto {
namespace {
constexpr char kDBus[] = "org.freedesktop.DBus";
constexpr char kDBusPath[] = "/org/freedesktop/DBus";
constexpr char kRegistry[] = "org.a11y.atspi.Registry";
constexpr char kRegistryPath[] = "/org/a11y/atspi/registry";
constexpr char kRoot[] = "/org/a11y/atspi/accessible/root";
constexpr char kAccessible[] = "org.a11y.atspi.Accessible";
constexpr char kText[] = "org.a11y.atspi.Text";
constexpr char kCollection[] = "org.a11y.atspi.Collection";
constexpr char kDocument[] = "org.a11y.atspi.Document";
constexpr char kProperties[] = "org.freedesktop.DBus.Properties";
constexpr std::size_t kReplyBytes = 8192;
constexpr std::size_t kTreeWalkConcurrency = 8;
constexpr guint64 kPreparationSuppressionUs = 1000000;
guint64 now() { return static_cast<guint64>(g_get_monotonic_time()); }
std::string digest(const void *data, gsize size) {
  gchar *value = g_compute_checksum_for_data(
      G_CHECKSUM_SHA256, static_cast<const guchar *>(data), size);
  std::string result = value;
  g_free(value);
  return result;
}
bool focused(GVariant *reply, bool terminal) {
  GVariant *bits = g_variant_get_child_value(reply, 0);
  gsize count = 0;
  const auto *values = static_cast<const guint32 *>(
      g_variant_get_fixed_array(bits, &count, sizeof(guint32)));
  // AT-SPI state bits: defunct=6, editable=7, focused=12.
  const bool result = count > 0 && count <= 2 &&
                      (terminal || (values[0] & (1U << 7))) &&
                      (values[0] & (1U << 12)) && !(values[0] & (1U << 6));
  g_variant_unref(bits);
  return result;
}
GVariant *focus_rule(gint32 required = (1 << 7) | (1 << 12),
                     const char *interface = nullptr, bool terminal = false) {
  const std::array<gint32, 2> states{required, 0};
  std::array<gint32, 4> roles{};
  if (terminal)
    roles[60 / 32] = 1 << (60 % 32);
  const std::array<const gchar *, 1> interfaces{interface};
  return g_variant_new(
      "(@aii@a{ss}i@aii@asib)",
      g_variant_new_fixed_array(G_VARIANT_TYPE_INT32, states.data(), 2, 4), 1,
      g_variant_new_array(G_VARIANT_TYPE("{ss}"), nullptr, 0), 1,
      g_variant_new_fixed_array(G_VARIANT_TYPE_INT32, roles.data(), 4, 4), 1,
      g_variant_new_strv(interface ? interfaces.data() : nullptr,
                         interface ? 1 : 0),
      1, FALSE);
}
} // namespace
GVariant *AccessibleObservation::wire(std::string_view helper,
                                      AccessibleScope scope,
                                      bool include_selection_position,
                                      bool include_typing_span) const {
  const std::string identity(helper);
  if (scope == AccessibleScope::Selection) {
    if (include_selection_position)
      return g_variant_new(
          "(ustssottuiiiiisssoi)", static_cast<guint>(status), identity.c_str(),
          bus_epoch, registry_owner.c_str(), provider.c_str(), object.c_str(),
          focus_generation, observed_us, provider_pid, caret, selection_start,
          selection_end, range.start, range.end, range.sha256.c_str(),
          token.c_str(), range.identity.c_str(),
          selection_object.empty() ? "/" : selection_object.c_str(),
          selection_start_offset);
    return g_variant_new(
        "(ustssottuiiiiisss)", static_cast<guint>(status), identity.c_str(),
        bus_epoch, registry_owner.c_str(), provider.c_str(), object.c_str(),
        focus_generation, observed_us, provider_pid, caret, selection_start,
        selection_end, range.start, range.end, range.sha256.c_str(),
        token.c_str(), range.identity.c_str());
  }
  if (scope == AccessibleScope::WordPosition)
    return g_variant_new(
        "(ustssottuiiiiissyi)", static_cast<guint>(status), identity.c_str(),
        bus_epoch, registry_owner.c_str(), provider.c_str(), object.c_str(),
        focus_generation, observed_us, provider_pid, caret, selection_start,
        selection_end, range.start, range.end, range.sha256.c_str(),
        token.c_str(), static_cast<guchar>(range.at_word_start), character_count);
  if (scope == AccessibleScope::Word)
    return g_variant_new(
        "(ustssottuiiiiissy)", static_cast<guint>(status), identity.c_str(),
        bus_epoch, registry_owner.c_str(), provider.c_str(), object.c_str(),
        focus_generation, observed_us, provider_pid, caret, selection_start,
        selection_end, range.start, range.end, range.sha256.c_str(),
        token.c_str(), static_cast<guchar>(range.at_word_start));
  if (scope == AccessibleScope::TypingPosition) {
    if (include_typing_span)
      return g_variant_new(
          "(ustssottuiiiiissiiiy)", static_cast<guint>(status),
          identity.c_str(), bus_epoch, registry_owner.c_str(), provider.c_str(),
          object.c_str(), focus_generation, observed_us, provider_pid, caret,
          selection_start, selection_end, range.start, range.end,
          range.sha256.c_str(), token.c_str(), character_count, initial_caret,
          initial_character_count, static_cast<guchar>(typing_gap_opened));
    return g_variant_new(
        "(ustssottuiiiiissii)", static_cast<guint>(status), identity.c_str(),
        bus_epoch, registry_owner.c_str(), provider.c_str(), object.c_str(),
        focus_generation, observed_us, provider_pid, caret, selection_start,
        selection_end, range.start, range.end, range.sha256.c_str(),
        token.c_str(), character_count, initial_caret);
  }
  return g_variant_new("(ustssottuiiiiiss)", static_cast<guint>(status),
                       identity.c_str(), bus_epoch, registry_owner.c_str(),
                       provider.c_str(), object.c_str(), focus_generation,
                       observed_us, provider_pid, caret, selection_start,
                       selection_end, range.start, range.end,
                       range.sha256.c_str(), token.c_str());
}

struct AccessibleContext::State : std::enable_shared_from_this<State> {
  struct Job;
  GDBusConnection *session, *bus = nullptr;
  std::string helper, registry, watched_provider, watched_object;
  std::vector<std::string> range_objects;
  guint uid, session_subscription = 0, object_subscription = 0;
  guint window_subscription = 0, focus_subscription = 0;
  guint cache_subscription = 0, owner_subscription = 0;
  guint64 epoch = 0, focus_generation = 1, range_generation = 1;
  guint64 focus_known_since_us = 0;
  void focus_changed();
  bool ready = false;
  std::unordered_map<std::string, guint> provider_pids;
  guint prepared_pid = 0;
  guint64 prepared_epoch = 0, prepared_focus_generation = 0, prepared_until = 0;
  std::weak_ptr<Job> active;
  State(GDBusConnection *value, std::string id, guint user)
      : session(G_DBUS_CONNECTION(g_object_ref(value))), helper(std::move(id)),
        uid(user) {}
  ~State();
  void clear_prepared() {
    prepared_pid = 0;
    prepared_epoch = 0;
    prepared_focus_generation = 0;
    prepared_until = 0;
  }
  void reset();
  void invalidate_editor();
  void drop_bus();
  void watch();
  static void event(GDBusConnection *, const gchar *, const gchar *,
                    const gchar *, const gchar *, GVariant *, gpointer);
};

struct AccessibleContext::State::Job : std::enable_shared_from_this<Job> {
  struct Meta {
    gint caret = -1, count = -1, start = -1, end = -1, selections = -1;
    bool operator==(const Meta &b) const {
      return caret == b.caret && count == b.count && start == b.start &&
             end == b.end && selections == b.selections;
    }
  };
  struct NativePart {
    std::string object, text;
    gint begin = 0, end = 0, count = -1;
  };
  std::shared_ptr<State> state;
  AccessibleRequest request;
  Completion completion;
  GCancellable *cancel = g_cancellable_new();
  GSource *timer = nullptr, *discovery_timer = nullptr;
  AccessibleObservation observation;
  std::vector<std::pair<std::string, std::string>> applications;
  std::vector<std::pair<std::string, std::string>> providers;
  std::vector<std::vector<std::string>> provider_interfaces;
  std::set<std::pair<std::string, std::string>> discovered;
  std::set<std::string> tree_seen;
  std::vector<std::string> tree;
  std::size_t tree_index = 0, tree_pending = 0;
  std::pair<std::string, std::string> tree_focus;
  std::size_t application_index = 0;
  guint64 focus = 0, range = 0, epoch = 0;
  unsigned range_attempts = 0;
  bool activation_attempted = false;
  std::vector<std::string> document_paths;
  bool done = false;
  GVariant *native_endpoints = nullptr, *native_children = nullptr;
  std::vector<NativePart> native_parts;
  std::string word_block;
  Meta block_parent;
  std::optional<Meta> pinned_meta;
  std::optional<Meta> settled_typing_meta;
  TypingTrajectory typing_trajectory;
  std::string pinned_path;
  std::optional<bool> pinned_native_selection;
  std::vector<Meta> pinned_native_part_meta;
  gint native_begin = 0, native_end = 0;
  std::size_t native_bytes = 0;
  bool terminal_metadata_pending = false;
  bool terminal_echo_waiting = false;
  bool terminal_echo_signaled = false;
  std::optional<gint> terminal_pending_caret;
  bool word_proof() const {
    return request.scope == AccessibleScope::Word ||
           request.scope == AccessibleScope::WordPosition;
  }
  bool terminal_position() const {
    return request.scope == AccessibleScope::Terminal && request.expected_range &&
           request.expected_range->start > 0;
  }
  std::size_t terminal_digest_count() const {
    const auto &expected = request.expected_range;
    return expected && terminal_position() && expected->end > expected->start
               ? expected->sha256.size() / 64 : 1;
  }
  static std::string_view terminal_prefix_digest(const AccessibleRange &range,
                                                 gint caret) {
    if (range.end < 0 || caret < range.end)
      return {};
    const auto index = static_cast<std::size_t>(caret - range.end);
    return index < range.sha256.size() / 64
               ? std::string_view{range.sha256}.substr(index * 64, 64)
               : std::string_view{};
  }
  std::string_view terminal_expected_digest(gint caret) const {
    if (!request.expected_range)
      return {};
    const auto &expected = *request.expected_range;
    if (terminal_digest_count() <= 1)
      return expected.sha256;
    return terminal_prefix_digest(expected, caret);
  }
  bool accept_terminal_caret(const Meta &sample) {
    if (!request.expected_range || sample.selections != 0 ||
        sample.caret < request.expected_range->end ||
        (request.terminal_max_caret && sample.caret > *request.terminal_max_caret) ||
        (terminal_pending_caret && sample.caret > *terminal_pending_caret) ||
        (terminal_digest_count() > 1 && terminal_expected_digest(sample.caret).empty()))
      return false;
    terminal_pending_caret = sample.caret;
    return true;
  }
  bool terminal_proof_torn() const {
    return terminal_metadata_pending && terminal_echo_signaled &&
           range != state->range_generation && epoch == state->epoch &&
           focus == state->focus_generation && state->ready;
  }
  bool collapsed_typing_meta(const Meta &meta) const {
    return meta.selections == 0 && meta.caret >= 0 && meta.count >= 0 &&
           meta.caret <= meta.count && meta.start == meta.caret &&
           meta.end == meta.caret;
  }
  bool accept_typing_transition(const Meta &from, const Meta &to) {
    if (from == to)
      return true;
    if (request.scope != AccessibleScope::TypingPosition ||
        request.expected_range || !collapsed_typing_meta(from) ||
        !collapsed_typing_meta(to))
      return false;
    const bool allow_span = request.include_typing_span;
    return typing_trajectory.step(from.caret, from.count, to.caret, to.count,
                                  allow_span, allow_span, true);
  }
  bool pinned_flat_nonempty_range() const {
    return request.scope == AccessibleScope::Range && !request.expected_range &&
           word_block.empty() && pinned_meta &&
           pinned_path == observation.object &&
           pinned_meta->selections == 1 && pinned_meta->start >= 0 &&
           pinned_meta->end > pinned_meta->start &&
           pinned_meta->end - pinned_meta->start <= kAccessibleRangeCharacters;
  }
  bool transient_flat_range_meta(const Meta &candidate) const {
    return pinned_flat_nonempty_range() && pinned_meta &&
           candidate.selections == 1 &&
           candidate.caret == pinned_meta->caret &&
           candidate.count == pinned_meta->count &&
           candidate.end == pinned_meta->end && candidate.start >= 0 &&
           candidate.start < candidate.end &&
           candidate.end - candidate.start <= kAccessibleRangeCharacters;
  }
#if defined(PUNTO_SESSION_BRIDGE_APP_E2E)
  const char *last_rpc = "none";
  unsigned rpc_count = 0;
#endif
  Job(std::shared_ptr<State> owner, AccessibleRequest input,
      Completion callback)
      : state(std::move(owner)), request(std::move(input)),
        completion(std::move(callback)) {}
  ~Job() {
    g_object_unref(cancel);
    if (native_endpoints)
      g_variant_unref(native_endpoints);
    if (native_children)
      g_variant_unref(native_children);
  }
  void finish(AccessibleStatus status) {
    if (done)
      return;
    done = true;
    if (timer) {
      g_source_destroy(timer);
      g_source_unref(timer);
      timer = nullptr;
    }
    if (discovery_timer) {
      g_source_destroy(discovery_timer);
      g_source_unref(discovery_timer);
      discovery_timer = nullptr;
    }
    g_cancellable_cancel(cancel);
    if (now() >= request.deadline_us)
      status = AccessibleStatus::Expired;
#if defined(PUNTO_SESSION_BRIDGE_APP_E2E)
    g_printerr(
        "[punto-e2e] accessible_done scope=%u status=%u rpc=%s "
        "calls=%u applications=%zu activated=%u "
        "epoch=%llu/%llu focus=%llu/%llu range=%llu/%llu "
        "range_attempts=%u ready=%u token_ready=%u token_match=%u\n",
        static_cast<unsigned>(request.scope), static_cast<unsigned>(status),
        last_rpc, rpc_count, applications.size(),
        static_cast<unsigned>(activation_attempted),
        static_cast<unsigned long long>(epoch),
        static_cast<unsigned long long>(state->epoch),
        static_cast<unsigned long long>(focus),
        static_cast<unsigned long long>(state->focus_generation),
        static_cast<unsigned long long>(range),
        static_cast<unsigned long long>(state->range_generation),
        range_attempts, static_cast<unsigned>(state->ready),
        static_cast<unsigned>(!observation.token.empty()),
        static_cast<unsigned>(!observation.token.empty() &&
                              request.expected_token == observation.token));
#endif
    observation.status = status;
    if (status != AccessibleStatus::Observed)
      observation = AccessibleObservation{status};
    if (request.preparation && status == AccessibleStatus::Observed &&
        state->ready && epoch == state->epoch &&
        focus == state->focus_generation) {
      state->prepared_pid = request.provider_pid;
      state->prepared_epoch = epoch;
      state->prepared_focus_generation = focus;
      state->prepared_until = now() + kPreparationSuppressionUs;
    }
    if (!state->ready)
      state->drop_bus();
    state->active.reset();
    auto callback = std::move(completion);
    callback(std::move(observation));
  }
  using Reply = std::function<void(GVariant *)>;
  void call(GDBusConnection *connection, const std::string &destination,
            const char *path, const char *interface, const char *method,
            GVariant *parameters, const char *type, Reply reply) {
    const auto started = now();
    if (done || started >= request.deadline_us) {
      if (parameters)
        g_variant_unref(g_variant_ref_sink(parameters));
      finish(AccessibleStatus::Expired);
      return;
    }
    auto self = shared_from_this();
    using Callback = std::function<void(GObject *, GAsyncResult *)>;
    auto *callback = new Callback([self, reply = std::move(reply)](
                                      GObject *source, GAsyncResult *result) {
      GError *error = nullptr;
      GVariant *value = g_dbus_connection_call_finish(G_DBUS_CONNECTION(source),
                                                      result, &error);
      if (!self->done) {
        if (!value)
          self->finish(AccessibleStatus::Unavailable);
        else if (g_variant_get_size(value) > kReplyBytes)
          self->finish(AccessibleStatus::Unknown);
        else if (now() >= self->request.deadline_us)
          self->finish(AccessibleStatus::Expired);
        else
          reply(value);
      }
      if (value)
        g_variant_unref(value);
      g_clear_error(&error);
    });
    const auto timeout =
        static_cast<gint>((request.deadline_us - started + 999) / 1000);
    g_dbus_connection_call(
        connection, destination.c_str(), path, interface, method, parameters,
        G_VARIANT_TYPE(type), G_DBUS_CALL_FLAGS_NO_AUTO_START,
        std::max(timeout, 1), cancel,
        [](GObject *source, GAsyncResult *result, gpointer data) {
          std::unique_ptr<Callback> callback(static_cast<Callback *>(data));
          (*callback)(source, result);
        },
        callback);
#if defined(PUNTO_SESSION_BRIDGE_APP_E2E)
    last_rpc = method;
    ++rpc_count;
#endif
  }
  void initialize() {
    if (state->bus && !g_dbus_connection_is_closed(state->bus) &&
        state->ready) {
      bootstrap();
      return;
    }
    state->drop_bus();
    auto self = shared_from_this();
    call(
        state->session, kDBus, kDBusPath, kDBus, "GetNameOwner",
        g_variant_new("(s)", "org.a11y.Bus"), "(s)", [self](GVariant *value) {
          const gchar *owner = nullptr;
          g_variant_get(value, "(&s)", &owner);
          self->call(
              self->state->session, owner, "/org/a11y/bus", "org.a11y.Bus",
              "GetAddress", nullptr, "(s)", [self](GVariant *address) {
                const gchar *text = nullptr;
                g_variant_get(address, "(&s)", &text);
                if (!g_str_has_prefix(text, "unix:")) {
                  self->finish(AccessibleStatus::Unavailable);
                  return;
                }
                auto *holder = new std::shared_ptr<Job>(self);
                g_dbus_connection_new_for_address(
                    text,
                    // GLib flags are combinable; Clang requires an upstream
                    // flag_enum annotation.
                    // NOLINTNEXTLINE(clang-analyzer-optin.core.EnumCastOutOfRange)
                    GDBusConnectionFlags(
                        G_DBUS_CONNECTION_FLAGS_AUTHENTICATION_CLIENT |
                        G_DBUS_CONNECTION_FLAGS_MESSAGE_BUS_CONNECTION),
                    nullptr, self->cancel,
                    [](GObject *, GAsyncResult *result, gpointer data) {
                      std::unique_ptr<std::shared_ptr<Job>> holder(
                          static_cast<std::shared_ptr<Job> *>(data));
                      auto job = *holder;
                      GError *error = nullptr;
                      GDBusConnection *bus =
                          g_dbus_connection_new_for_address_finish(result,
                                                                   &error);
                      g_clear_error(&error);
                      if (job->done) {
                        if (bus)
                          g_object_unref(bus);
                        return;
                      }
                      if (!bus) {
                        job->finish(AccessibleStatus::Unavailable);
                        return;
                      }
                      GIOStream *stream = g_dbus_connection_get_stream(bus);
                      GCredentials *credentials =
                          G_IS_SOCKET_CONNECTION(stream)
                              ? g_socket_get_credentials(
                                    g_socket_connection_get_socket(
                                        G_SOCKET_CONNECTION(stream)),
                                    &error)
                              : nullptr;
                      const bool owned =
                          credentials &&
                          g_credentials_get_unix_user(credentials, &error) ==
                              job->state->uid;
                      if (credentials)
                        g_object_unref(credentials);
                      g_clear_error(&error);
                      if (!owned) {
                        g_object_unref(bus);
                        job->finish(AccessibleStatus::Unavailable);
                        return;
                      }
                      job->state->bus = bus;
                      ++job->state->epoch;
                      g_dbus_connection_set_exit_on_close(bus, FALSE);
                      g_signal_connect(
                          bus, "closed",
                          G_CALLBACK(+[](GDBusConnection *, gboolean, GError *,
                                         gpointer data) {
                            static_cast<State *>(data)->reset();
                          }),
                          job->state.get());
                      job->state->watch();
                      job->register_events(0);
                    },
                    holder);
              });
        });
  }
  void register_events(std::size_t index) {
    auto self = shared_from_this();
    if (index == 0) {
      call(state->bus, kDBus, kDBusPath, kDBus, "GetNameOwner",
           g_variant_new("(s)", kRegistry), "(s)", [self](GVariant *value) {
             const gchar *owner = nullptr;
             g_variant_get(value, "(&s)", &owner);
             self->state->registry = owner;
             self->register_events(1);
           });
      return;
    }
    constexpr std::array<const char *, 3> events{
        "object:", "window:", "focus:"};
    if (index > events.size()) {
      // This connection cannot vouch for focus before all watches were live.
      state->focus_changed();
      state->ready = true;
      bootstrap();
      return;
    }
    call(state->bus, state->registry, kRegistryPath, kRegistry, "RegisterEvent",
         g_variant_new("(s@ass)", events[index - 1],
                       g_variant_new_strv(nullptr, 0), ""),
         "()", [self, index](GVariant *) { self->register_events(index + 1); });
  }
  void bootstrap() {
    focus = state->focus_generation;
    epoch = state->epoch;
    auto self = shared_from_this();
    call(state->bus, state->registry, kRoot, kAccessible, "GetChildren",
         nullptr, "(a(so))", [self](GVariant *value) {
           GVariant *children = g_variant_get_child_value(value, 0);
           GVariantIter iter;
           g_variant_iter_init(&iter, children);
           const gchar *provider = nullptr, *object = nullptr;
           while (g_variant_iter_loop(&iter, "(&s&o)", &provider, &object)) {
             if (!g_dbus_is_unique_name(provider)) {
               g_variant_unref(children);
               self->finish(AccessibleStatus::Unknown);
               return;
             }
             self->applications.emplace_back(provider, object);
           }
           g_variant_unref(children);
           if (self->epoch == self->state->epoch && self->state->ready) {
             std::set<std::string_view> roster;
             for (const auto &app : self->applications)
               roster.insert(app.first);
             std::erase_if(self->state->provider_pids, [&](const auto &entry) {
               return !roster.contains(entry.first);
             });
           }
           self->find_application();
         });
  }
  void verify_application_user(
      const std::pair<std::string, std::string> &application) {
    auto self = shared_from_this();
    call(state->bus, kDBus, kDBusPath, kDBus, "GetConnectionUnixUser",
         g_variant_new("(s)", application.first.c_str()), "(u)",
         [self, application](GVariant *owner) {
           guint uid = 0;
           g_variant_get(owner, "(u)", &uid);
           if (uid != self->state->uid) {
             self->finish(AccessibleStatus::Unavailable);
             return;
           }
           self->providers.push_back(application);
           self->find_application();
         });
  }
  void find_application() {
    auto self = shared_from_this();
    while (application_index < applications.size()) {
      if (epoch != state->epoch || !state->ready) {
        finish(AccessibleStatus::Stale);
        return;
      }
      const auto application = applications[application_index++];
      const auto cached = state->provider_pids.find(application.first);
      if (cached != state->provider_pids.end()) {
        if (cached->second == request.provider_pid) {
          verify_application_user(application);
          return;
        }
        continue;
      }
      call(state->bus, kDBus, kDBusPath, kDBus, "GetConnectionUnixProcessID",
           g_variant_new("(s)", application.first.c_str()), "(u)",
           [self, application](GVariant *value) {
             guint pid = 0;
             g_variant_get(value, "(u)", &pid);
             if (self->epoch != self->state->epoch || !self->state->ready) {
               self->finish(AccessibleStatus::Stale);
               return;
             }
             if (pid > 0 && g_dbus_is_unique_name(application.first.c_str()))
               self->state->provider_pids[application.first] = pid;
             if (pid == self->request.provider_pid) {
               self->verify_application_user(application);
               return;
             }
             self->find_application();
           });
      return;
    }
    if (providers.empty()) {
      finish(AccessibleStatus::Unavailable);
      return;
    }
    provider_interfaces.resize(providers.size());
    matches(false);
  }
  bool terminal_search = false;
  void matches(bool final) {
    if (!final)
      terminal_search = request.scope == AccessibleScope::Terminal;
    match_application(final, 0, {});
  }
  void match_application(bool final, std::size_t index,
                         std::pair<std::string, std::string> found) {
    auto self = shared_from_this();
    if (index == providers.size()) {
      if (found.first.empty()) {
        // A browser may focus both its toolbar and an editable descendant.
        // Never mix those results with the non-editable terminal role.
        if (!final && !terminal_search &&
            request.scope == AccessibleScope::Child) {
          terminal_search = true;
          match_application(false, 0, {});
          return;
        }
        // Only the single-provider browser path may activate its lazy tree.
        if (!final && providers.size() == 1 &&
            std::binary_search(provider_interfaces[0].begin(),
                               provider_interfaces[0].end(), kCollection)) {
          observation.provider = providers[0].first;
          if (!activation_attempted) {
            activate_documents();
            return;
          }
          if (!document_paths.empty()) {
            wait_for_document();
            return;
          }
        }
        finish(AccessibleStatus::Unavailable);
        return;
      }
      if (final && (found.first != observation.provider ||
                    found.second != observation.object)) {
        finish(AccessibleStatus::Stale);
        return;
      }
      observation.provider = found.first;
      observation.object = found.second;
      verify_editor(final);
      return;
    }
    const auto application = providers[index];
    call(state->bus, application.first, application.second.c_str(), kAccessible,
         "GetInterfaces", nullptr, "(as)",
         [self, final, index, application, found](GVariant *value) {
           GVariant *names = g_variant_get_child_value(value, 0);
           GVariantIter iter;
           g_variant_iter_init(&iter, names);
           const gchar *name = nullptr;
           std::vector<std::string> interfaces;
           while (g_variant_iter_loop(&iter, "&s", &name)) {
             if (!g_dbus_is_interface_name(name)) {
               g_variant_unref(names);
               self->finish(AccessibleStatus::Unknown);
               return;
             }
             interfaces.emplace_back(name);
           }
           g_variant_unref(names);
           std::sort(interfaces.begin(), interfaces.end());
           if (!std::binary_search(interfaces.begin(), interfaces.end(),
                                   kAccessible) ||
               std::adjacent_find(interfaces.begin(), interfaces.end()) !=
                   interfaces.end() ||
               (final && interfaces != self->provider_interfaces[index])) {
             self->finish(AccessibleStatus::Stale);
             return;
           }
           if (!final)
             self->provider_interfaces[index] = interfaces;
           if (std::find(interfaces.begin(), interfaces.end(), kCollection) !=
               interfaces.end()) {
             self->match_collection(final, index, found);
             return;
           }
           self->tree = {application.second};
           self->tree_index = 0;
           self->tree_pending = 0;
           self->tree_focus = found;
           self->tree_seen = {application.second};
           self->discovered.insert(application);
           if (self->discovered.size() > 128) {
             self->finish(AccessibleStatus::Unknown);
             return;
           }
           self->walk_application(final, index);
         });
  }
  void match_collection(bool final, std::size_t index,
                        std::pair<std::string, std::string> found) {
    auto self = shared_from_this();
    const auto application = providers[index];
    call(state->bus, application.first, application.second.c_str(), kCollection,
         "GetMatches",
         g_variant_new("(@(aiia{ss}iaiiasib)uib)",
                       terminal_search ? focus_rule(1 << 12, nullptr, true)
                                       : focus_rule(),
                       1U, 2, TRUE),
         "(a(so))",
         [self, final, index, application, found](GVariant *value) mutable {
           GVariant *children = g_variant_get_child_value(value, 0);
           const auto count = g_variant_n_children(children);
           if (count > 1 || (count == 1 && !found.first.empty())) {
             g_variant_unref(children);
             self->finish(AccessibleStatus::Unavailable);
             return;
           }
           if (count == 1) {
             const gchar *provider = nullptr, *object = nullptr;
             g_variant_get_child(children, 0, "(&s&o)", &provider, &object);
             if (application.first != provider) {
               g_variant_unref(children);
               self->finish(AccessibleStatus::Stale);
               return;
             }
             found = {provider, object};
           }
           g_variant_unref(children);
           self->match_application(final, index + 1, std::move(found));
         });
  }
  void walk_application(bool final, std::size_t index) {
    if (done)
      return;
    auto self = shared_from_this();
    const auto provider = providers[index].first;
    while (!done && tree_pending < kTreeWalkConcurrency &&
           tree_index < tree.size()) {
      const auto path = tree[tree_index++];
      ++tree_pending;
      call(state->bus, provider, path.c_str(), kAccessible, "GetState", nullptr,
           "(au)", [self, final, index, provider, path](GVariant *value) {
             GVariant *bits = g_variant_get_child_value(value, 0);
             const bool valid_state = g_variant_n_children(bits) <= 2;
             g_variant_unref(bits);
             if (!valid_state) {
               self->finish(AccessibleStatus::Unknown);
               return;
             }
             if (focused(value, self->terminal_search)) {
               if (!self->tree_focus.first.empty()) {
                 self->finish(AccessibleStatus::Unavailable);
                 return;
               }
               self->tree_focus = {provider, path};
             }
             self->call(
                 self->state->bus, provider, path.c_str(), kAccessible,
                 "GetChildren", nullptr, "(a(so))",
                 [self, final, index, provider](GVariant *value) {
                   GVariant *children = g_variant_get_child_value(value, 0);
                   GVariantIter iter;
                   g_variant_iter_init(&iter, children);
                   const gchar *owner = nullptr, *object = nullptr;
                   while (
                       g_variant_iter_loop(&iter, "(&s&o)", &owner, &object)) {
                     if (provider != owner ||
                         !self->tree_seen.insert(object).second) {
                       g_variant_unref(children);
                       self->finish(AccessibleStatus::Unknown);
                       return;
                     }
                     self->discovered.emplace(owner, object);
                     if (self->discovered.size() > 128) {
                       g_variant_unref(children);
                       self->finish(AccessibleStatus::Unknown);
                       return;
                     }
                     self->tree.emplace_back(object);
                   }
                   g_variant_unref(children);
                   --self->tree_pending;
                   self->walk_application(final, index);
                 });
           });
    }
    if (!done && tree_pending == 0 && tree_index == tree.size())
      match_application(final, index + 1, std::exchange(tree_focus, {}));
  }
  void verify_editor(bool final) {
    auto self = shared_from_this();
    call(state->bus, observation.provider, observation.object.c_str(),
         kAccessible, "GetRole", nullptr, "(u)",
         [self, final](GVariant *value) {
           guint role = 0;
           g_variant_get(value, "(u)", &role);
           // AT-SPI PASSWORD_TEXT must never reach any Text method.
           // Some terminals also advertise EDITABLE. Bind only their identity
           // in Child and revalidate the terminal role without reading text.
           if (!final && role == 60 &&
               self->request.scope == AccessibleScope::Child)
             self->terminal_search = true;
           if (role == 40 || (role == 60) != self->terminal_search) {
             self->finish(AccessibleStatus::Unavailable);
             return;
           }
           const auto path = self->observation.object;
           if (final) {
             self->call(self->state->bus, self->observation.provider,
                        path.c_str(), kAccessible, "GetState", nullptr, "(au)",
                        [self, role](GVariant *value) {
                          if (!focused(value, role == 60)) {
                            self->finish(AccessibleStatus::Stale);
                            return;
                          }
                          self->verify_roster();
                        });
             return;
           }
           if (self->request.expected_token.empty() &&
               !self->request.expected_range)
             self->focus = self->state->focus_generation;
           if (!self->state->watched_provider.empty() &&
               (self->state->watched_provider != self->observation.provider ||
                self->state->watched_object != path)) {
             const bool uninterrupted =
                 self->focus == self->state->focus_generation;
             ++self->state->focus_generation;
             if (uninterrupted)
               self->focus = self->state->focus_generation;
           }
           self->state->watched_provider = self->observation.provider;
           self->state->watched_object = path;
           self->state->range_objects.clear();
           self->range = self->state->range_generation;
           self->call(self->state->bus, self->observation.provider,
                      path.c_str(), kAccessible, "GetState", nullptr, "(au)",
                      [self, role](GVariant *state) {
                        if (!focused(state, role == 60)) {
                          self->finish(AccessibleStatus::Stale);
                          return;
                        }
                        if (self->request.scope == AccessibleScope::Child) {
                          self->matches(true);
                          return;
                        }
                        if (self->terminal_position()) {
                          self->read_terminal_metadata();
                          return;
                        }
                        self->metadata([self, role](Meta meta) {
                          // Chromium exposes rich editors as ENTRY (79) or
                          // editable COMBO_BOX (11) when suggestions are enabled.
                          if ((role == 79 || role == 11) && meta.count > 0 &&
                              (self->word_proof() ||
                               self->request.scope == AccessibleScope::Range ||
                               self->request.scope ==
                                   AccessibleScope::TypingPosition ||
                               self->request.scope ==
                                   AccessibleScope::InsertedBody))
                            self->read_entry(meta);
                          else
                            self->read_range(meta);
                        });
                      });
         });
  }
  void verify_roster() {
    auto self = shared_from_this();
    call(state->bus, state->registry, kRoot, kAccessible, "GetChildren",
         nullptr, "(a(so))", [self](GVariant *value) {
           GVariant *children = g_variant_get_child_value(value, 0);
           bool equal =
               g_variant_n_children(children) == self->applications.size();
           for (std::size_t i = 0; equal && i < self->applications.size();
                ++i) {
             const gchar *provider = nullptr, *object = nullptr;
             g_variant_get_child(children, i, "(&s&o)", &provider, &object);
             equal = self->applications[i] ==
                     std::make_pair(std::string(provider), std::string(object));
           }
           g_variant_unref(children);
           if (!equal) {
             self->finish(AccessibleStatus::Stale);
             return;
           }
           self->complete();
         });
  }
  void activate_documents() {
    activation_attempted = true;
    auto self = shared_from_this();
    const char *app_path = nullptr;
    for (const auto &app : applications)
      if (app.first == observation.provider) {
        app_path = app.second.c_str();
        break;
      }
    call(state->bus, observation.provider, app_path, kCollection, "GetMatches",
         g_variant_new("(@(aiia{ss}iaiiasib)uib)", focus_rule(0, "Document"),
                       1U, 4, TRUE),
         "(a(so))", [self](GVariant *value) {
           GVariant *children = g_variant_get_child_value(value, 0);
           if (g_variant_n_children(children) == 0 ||
               g_variant_n_children(children) > 4) {
             g_variant_unref(children);
             self->finish(AccessibleStatus::Unavailable);
             return;
           }
           GVariantIter iter;
           g_variant_iter_init(&iter, children);
           const gchar *provider = nullptr, *object = nullptr;
           while (g_variant_iter_loop(&iter, "(&s&o)", &provider, &object)) {
             if (self->observation.provider != provider) {
               g_variant_unref(children);
               self->finish(AccessibleStatus::Stale);
               return;
             }
             self->document_paths.emplace_back(object);
           }
           g_variant_unref(children);
           self->activate_document(0);
         });
  }
  void activate_document(std::size_t index) {
    if (index == document_paths.size()) {
      matches(false);
      return;
    }
    auto self = shared_from_this();
    // Read standard extended properties on browser documents. This requests
    // their lazy editable tree, not text mutation or screen-reader activation.
    call(state->bus, observation.provider, document_paths[index].c_str(),
         kAccessible, "GetAttributes", nullptr, "(a{ss})",
         [self, index](GVariant *) { self->activate_document(index + 1); });
  }
  void wait_for_document(bool range_only = false) {
    if (epoch != state->epoch || !state->ready ||
        ((range_only || !request.expected_token.empty() ||
          request.expected_range) &&
         focus != state->focus_generation)) {
      finish(AccessibleStatus::Stale);
      return;
    }
    // Renderer accessibility is asynchronous. GLib owns the short readiness
    // wait; the original hard timer remains the only observation deadline.
    discovery_timer = g_timeout_source_new(10);
    using Readiness = std::pair<std::shared_ptr<Job>, bool>;
    auto *holder = new Readiness(shared_from_this(), range_only);
    g_source_set_callback(
        discovery_timer,
        [](gpointer data) {
          const auto [job, range_only] = *static_cast<Readiness *>(data);
          GSource *source = job->discovery_timer;
          job->discovery_timer = nullptr;
          g_source_unref(source);
          if (range_only)
            job->reobserve_range();
          else
            job->matches(false);
          return G_SOURCE_REMOVE;
        },
        holder, [](gpointer data) { delete static_cast<Readiness *>(data); });
    g_source_attach(discovery_timer, nullptr);
  }
  void text_property(const std::string &path, const char *name,
                     std::function<void(gint)> callback) {
    auto self = shared_from_this();
    call(state->bus, observation.provider, path.c_str(), kProperties, "Get",
         g_variant_new("(ss)", kText, name), "(v)",
         [self, callback = std::move(callback)](GVariant *value) {
           GVariant *boxed = g_variant_get_child_value(value, 0);
           GVariant *property = g_variant_get_variant(boxed);
           const bool valid =
               g_variant_is_of_type(property, G_VARIANT_TYPE_INT32);
           const auto number = valid ? g_variant_get_int32(property) : -1;
           g_variant_unref(property);
           g_variant_unref(boxed);
           if (!valid) {
             self->finish(AccessibleStatus::Unknown);
             return;
           }
           callback(number);
         });
  }
  void text_position(const std::string &path,
                     const std::function<void(gint, gint)> &callback) {
    auto self = shared_from_this();
    if (request.scope == AccessibleScope::Terminal ||
        (request.scope == AccessibleScope::TypingPosition &&
         request.include_typing_span && !request.expected_range)) {
      // Qt 5 cannot handle Properties.GetAll on Text. Queue both Get calls
      // together so rendering can progress without an extra round trip.
      struct Position {
        std::optional<gint> count, caret;
      };
      auto position = std::make_shared<Position>();
      const auto generation = state->range_generation;
      auto join = [self, path, position, generation, callback]() {
        if (!position->caret || !position->count)
          return;
        const gint caret = *position->caret;
        const gint count = *position->count;
        if (self->request.scope == AccessibleScope::TypingPosition &&
            count >= 0 && caret > count &&
            self->state->range_generation != generation &&
            self->epoch == self->state->epoch &&
            self->focus == self->state->focus_generation &&
            self->state->ready) {
          self->text_property(path, "CharacterCount",
                              [caret, callback](gint confirmed) {
                                callback(caret, confirmed);
                              });
          return;
        }
        callback(caret, count);
      };
      text_property(path, "CharacterCount", [position, join](gint count) {
        position->count = count;
        join();
      });
      text_property(path, "CaretOffset", [position, join](gint caret) {
        position->caret = caret;
        join();
      });
      return;
    }
    text_property(
        path, "CaretOffset",
        [self, path, callback](gint caret) {
          self->text_property(
              path, "CharacterCount",
              [caret, callback](gint count) { callback(caret, count); });
        });
  }
  void metadata(std::function<void(Meta)> callback, std::string path = {}) {
    auto self = shared_from_this();
    if (path.empty())
      path = observation.object;
    text_position(
        path,
        [self, path, callback = std::move(callback)](gint caret, gint count) {
          Meta meta;
          meta.caret = caret;
          meta.count = count;
          const bool valid =
              meta.count >= 0 &&
              meta.caret >= (path == self->observation.object ? 0 : -1) &&
              meta.count >= meta.caret;
          if (!valid) {
            self->finish(AccessibleStatus::Unknown);
            return;
          }
          self->call(
              self->state->bus, self->observation.provider, path.c_str(), kText,
              "GetNSelections", nullptr, "(i)",
              [self, path, meta, callback](GVariant *value) mutable {
                g_variant_get(value, "(i)", &meta.selections);
                if (meta.selections == 0) {
#if defined(PUNTO_SESSION_BRIDGE_APP_E2E)
                  if (self->terminal_position() && self->terminal_digest_count() == 5 &&
                      self->terminal_pending_caret == meta.caret &&
                      meta.caret - self->request.expected_range->end == 4 &&
                      self->range == self->state->range_generation &&
                      ::unlink("/run/punto-e2e-torn-terminal-caret") == 0) {
                    // Deliver a reduced after-caret followed by a real lagged read.
                    meta.caret -= 2;
                    ++self->state->range_generation;
                    self->terminal_range_event(false);
                  }
#endif
                  meta.start = meta.end = meta.caret;
                  callback(meta);
                  return;
                }
                if (meta.selections != 1) {
                  self->finish(AccessibleStatus::Unavailable);
                  return;
                }
                self->call(
                    self->state->bus, self->observation.provider, path.c_str(),
                    kText, "GetSelection", g_variant_new("(i)", 0), "(ii)",
                    [self, path, meta, callback](GVariant *value) mutable {
                      g_variant_get(value, "(ii)", &meta.start, &meta.end);
                      if (meta.start < 0 || meta.end < meta.start ||
                          meta.end > meta.count) {
                        self->finish(AccessibleStatus::Unknown);
                        return;
                      }
                      if (self->request.scope == AccessibleScope::Selection &&
                          self->request.expected_token.empty() &&
                          !self->request.expected_range && !self->pinned_meta &&
                          path == self->observation.object &&
                          self->range != self->state->range_generation &&
                          self->epoch == self->state->epoch &&
                          self->focus == self->state->focus_generation &&
                          self->state->ready && meta.end > meta.start &&
                          (meta.caret < meta.start || meta.caret > meta.end)) {
                        self->text_property(
                            path, "CaretOffset",
                            [self, meta, callback](gint confirmed) {
                              if (confirmed != meta.start &&
                                  confirmed != meta.end) {
                                self->finish(AccessibleStatus::Stale);
                                return;
                              }
                              Meta updated = meta;
                              updated.caret = confirmed;
                              callback(updated);
                            });
                        return;
                      }
                      callback(meta);
                    });
              });
        });
  }
  // Chromium represents each paragraph in a rich entry as one embedded
  // object. Its parent caret is a block index, not a character offset.
  void read_entry(Meta parent) {
    auto self = shared_from_this();
    call(state->bus, observation.provider, observation.object.c_str(),
         kAccessible, "GetChildren", nullptr, "(a(so))",
         [self, parent](GVariant *value) {
           auto *children = g_variant_get_child_value(value, 0);
           const auto count = g_variant_n_children(children);
           if (count != static_cast<gsize>(parent.count)) {
             g_variant_unref(children);
             self->read_range(parent);
             return;
           }
           const auto index = std::min(parent.start, parent.count - 1);
           self->native_children = children;
           self->call(self->state->bus, self->observation.provider,
                      self->observation.object.c_str(), kText, "GetText",
                      g_variant_new("(ii)", index, index + 1), "(s)",
                      [self, parent, index](GVariant *value) {
                        const gchar *text = nullptr;
                        g_variant_get(value, "(&s)", &text);
                        if (std::string_view{text} != "\xef\xbf\xbc")
                          self->read_range(parent);
                        else
                          self->read_entry_block(parent, index);
                      });
         });
  }
  void read_entry_block(Meta parent, gint index) {
    if (parent.count > 128 || parent.end - parent.start > 1) {
      finish(AccessibleStatus::Unavailable);
      return;
    }
    const gchar *owner = nullptr, *object = nullptr;
    g_variant_get_child(native_children, static_cast<gsize>(index), "(&s&o)",
                        &owner, &object);
    if (observation.provider != owner || observation.object == object) {
      finish(AccessibleStatus::Stale);
      return;
    }
    word_block = object;
    block_parent = parent;
    state->range_objects.emplace_back(object);
    native_parts.push_back(NativePart{object, {}});
    read_native_part(parent, 0);
  }
  void read_range(Meta before) {
    ++range_attempts;
    const auto &path = word_block.empty() ? observation.object : word_block;
    const bool pin_scope = request.scope == AccessibleScope::Range ||
                           request.scope == AccessibleScope::Selection ||
                           request.scope == AccessibleScope::TypingPosition;
    if (pin_scope && pinned_meta) {
      if (pinned_path != path ||
          (request.scope == AccessibleScope::TypingPosition &&
           before.selections != 0)) {
        finish(AccessibleStatus::Stale);
        return;
      }
      const Meta &expected_meta =
          settled_typing_meta ? *settled_typing_meta : *pinned_meta;
      if (!(before == expected_meta)) {
        if (accept_typing_transition(expected_meta, before)) {
          settled_typing_meta = before;
        } else if (!transient_flat_range_meta(before)) {
          finish(AccessibleStatus::Stale);
          return;
        }
      }
    }
    const bool word = word_proof();
    const bool word_position = request.scope == AccessibleScope::WordPosition;
    const bool terminal = request.scope == AccessibleScope::Terminal;
    const bool legacy_inserted_body =
        request.scope == AccessibleScope::InsertedBody;
    const bool inserted_body =
        legacy_inserted_body ||
        (request.scope == AccessibleScope::TypingPosition &&
         request.include_typing_span && request.expected_range &&
         request.expected_range->start < request.expected_range->end);
    const bool terminal_pinned = terminal_position();
    if (terminal &&
        (!request.expected_range ||
         request.expected_range->start < 0 || request.expected_range->end <= 0 ||
         request.expected_range->end < request.expected_range->start ||
         request.expected_range->end - request.expected_range->start >
             kAccessibleWordSelectionCharacters ||
         (!terminal_pinned &&
          (before.caret <= request.expected_range->end || before.selections != 0 ||
           range != state->range_generation ||
           (request.terminal_max_caret && before.caret > *request.terminal_max_caret))) ||
         epoch != state->epoch ||
         focus != state->focus_generation ||
         !state->ready || request.expected_token != editor_token())) {
      finish(AccessibleStatus::Stale);
      return;
    }
    if (terminal_pinned) {
      const auto target = request.expected_range->end;
      if ((request.expected_range->start == target &&
           request.expected_range->sha256 != digest("", 0)) ||
          !accept_terminal_caret(before)) {
        finish(AccessibleStatus::Stale);
        return;
      }
      if (range != state->range_generation) {
        if (terminal_proof_torn())
          read_terminal_metadata();
        else
          finish(AccessibleStatus::Stale);
        return;
      }
    }
    const bool wait_for_terminal_echo =
        terminal_pinned && terminal_digest_count() == 1 &&
        before.caret > request.expected_range->end;
    std::string_view expected_terminal_digest;
    if (wait_for_terminal_echo) {
      const auto &prior = request.terminal_prior_range;
      if (prior && prior->start == request.expected_range->start &&
          before.caret - prior->start <= kAccessibleWordSelectionCharacters)
        expected_terminal_digest = terminal_prefix_digest(*prior, before.caret);
      if (expected_terminal_digest.empty()) {
        finish(AccessibleStatus::Stale);
        return;
      }
    } else if (terminal) {
      expected_terminal_digest = terminal_expected_digest(before.caret);
    }
    if (inserted_body &&
        (!request.expected_range || request.expected_range->start < 0 ||
         request.expected_range->end <= request.expected_range->start ||
         request.expected_range->end - request.expected_range->start >
             (legacy_inserted_body ? kAccessibleWordSelectionCharacters
                                   : kAccessibleRangeCharacters) ||
         request.expected_range->sha256.empty() || before.selections != 0 ||
         !collapsed_typing_meta(before) ||
         (legacy_inserted_body && before.caret != before.count) ||
         before.caret != request.expected_range->end ||
         epoch != state->epoch || focus != state->focus_generation ||
         range != state->range_generation || !state->ready ||
         request.expected_token.empty() ||
         request.expected_token != editor_token())) {
      finish(AccessibleStatus::Stale);
      return;
    }
    if (word &&
        (before.selections != 1 || before.start == before.end ||
         before.end - before.start > kAccessibleWordSelectionCharacters ||
         (word_position && before.caret != before.start &&
          before.caret != before.end) ||
         epoch != state->epoch || focus != state->focus_generation ||
         range != state->range_generation || !state->ready ||
         request.expected_token != editor_token())) {
      finish(AccessibleStatus::Stale);
      return;
    }
    if (request.scope == AccessibleScope::Selection &&
        request.expected_token.empty() && !request.expected_range &&
        before.start == before.end && range_attempts <= 3) {
      // Pending renderer selection updates keep this exact child and deadline.
      wait_for_document(true);
      return;
    }
    if (pin_scope && !pinned_meta) {
      pinned_meta = before;
      pinned_path = path;
    }
    observation.range = AccessibleRange{};
    observation.selection_object = "/";
    observation.selection_start_offset = -1;
    auto self = shared_from_this();
    observation.caret = before.caret;
    observation.selection_start = before.start;
    observation.selection_end = before.end;
    observation.character_count =
        (word_position || request.scope == AccessibleScope::TypingPosition)
            ? before.count
            : -1;
    observation.initial_caret =
        request.scope == AccessibleScope::TypingPosition && pinned_meta
            ? pinned_meta->caret
            : -1;
    observation.initial_character_count =
        request.scope == AccessibleScope::TypingPosition &&
                request.include_typing_span && pinned_meta
            ? pinned_meta->count
            : -1;
    observation.typing_gap_opened =
        request.scope == AccessibleScope::TypingPosition &&
        request.include_typing_span && !request.expected_range &&
        typing_trajectory.gap_opened;
    if (before.end - before.start > kAccessibleRangeCharacters) {
      if (!word_block.empty() || request.expected_range ||
          request.scope == AccessibleScope::Selection) {
        finish(AccessibleStatus::Stale);
        return;
      }
      // Child-only observation remains usable; no bounded range proof is
      // returned.
      metadata([self, before](Meta after) {
        if (!(before == after)) {
          self->finish(AccessibleStatus::Stale);
          return;
        }
        self->matches(true);
      });
      return;
    }
    const bool include_prefix = terminal || (word && before.start > 0);
    const gint read_start = terminal_pinned ? request.expected_range->start - 1
                            : terminal
                                ? before.caret - request.expected_range->end - 1
                            : inserted_body  ? request.expected_range->start
                            : include_prefix ? before.start - 1
                                             : before.start;
    call(
        state->bus, observation.provider, path.c_str(), kText, "GetText",
        g_variant_new("(ii)", read_start, before.end), "(s)",
        [self, before, word, terminal, terminal_pinned, inserted_body,
         include_prefix, read_start, wait_for_terminal_echo,
         expected_terminal_digest](GVariant *value) {
          if (terminal_pinned && self->terminal_proof_torn()) {
            self->read_terminal_metadata();
            return;
          }
          const gchar *text = nullptr;
          g_variant_get(value, "(&s)", &text);
          const gsize bytes = std::char_traits<char>::length(text);
          const bool typing_position =
              self->request.scope == AccessibleScope::TypingPosition;
          if (bytes > kAccessibleRangeBytes ||
              ((word || terminal || inserted_body || typing_position) &&
               !g_utf8_validate(text, -1, nullptr))) {
            self->finish(AccessibleStatus::Unknown);
            return;
          }
          if (g_utf8_strlen(text, -1) != before.end - read_start) {
            if (typing_position && !self->request.expected_range &&
                self->range != self->state->range_generation) {
              self->reobserve_range();
              return;
            }
            self->finish(AccessibleStatus::Unknown);
            return;
          }
          if (self->request.scope == AccessibleScope::Selection) {
            const bool has_embedded =
                std::string_view{text}.find("\xef\xbf\xbc") !=
                std::string_view::npos;
            if (self->pinned_native_selection &&
                *self->pinned_native_selection != has_embedded) {
              self->finish(AccessibleStatus::Stale);
              return;
            }
            self->pinned_native_selection = has_embedded;
            if (has_embedded) {
              self->read_native_selection(before);
              return;
            }
          }
          const auto *selected = include_prefix ? g_utf8_next_char(text) : text;
          const auto selected_bytes =
              bytes - static_cast<gsize>(selected - text);
          const auto hash = digest(selected, selected_bytes);
          if (terminal) {
            // Only confirm the caller's bounded suffix. No terminal contents
            // or hashes for mismatched text leave the session helper.
            if (!g_unichar_isspace(g_utf8_get_char(text)) ||
                hash != expected_terminal_digest) {
              self->finish(AccessibleStatus::Stale);
              return;
            }
            if (!wait_for_terminal_echo)
              self->observation.range = {
                  self->request.expected_range->start,
                  terminal_pinned ? before.caret : self->request.expected_range->end,
                  hash};
          } else if (inserted_body) {
            // Only confirm the caller's bounded body span; never expose
            // mismatched digests or adjacent text.
            if (hash != self->request.expected_range->sha256) {
              self->finish(AccessibleStatus::Stale);
              return;
            }
            self->observation.range = *self->request.expected_range;
          } else {
            self->observation.range = {before.start, before.end, hash};
          }
          if (word)
            self->observation.range.at_word_start =
                !include_prefix || g_unichar_isspace(g_utf8_get_char(text));
          if (self->request.scope == AccessibleScope::Selection) {
            if (before.count < 0 || before.start < 0 ||
                before.end < before.start || before.end > before.count) {
              self->finish(AccessibleStatus::Stale);
              return;
            }
            self->observation.range.identity = accessible_flat_selection_identity(
                self->observation.provider, self->observation.object, before.start,
                before.end, before.count, self->observation.range.sha256);
            if (before.start >= 0 && before.end > before.start &&
                !self->observation.object.empty() &&
                self->observation.object != "/") {
              self->observation.selection_object = self->observation.object;
              self->observation.selection_start_offset = before.start;
            }
          }
          const auto verify_metadata = [self, before, wait_for_terminal_echo] {
            self->metadata(
              [self, before, wait_for_terminal_echo](Meta after) {
                if (self->terminal_position() && !self->accept_terminal_caret(after)) {
                  self->finish(AccessibleStatus::Stale);
                  return;
                }
                if (self->terminal_proof_torn()) {
                  self->read_terminal_metadata();
                  return;
                }
                if (!(before == after)) {
                  if (self->pinned_meta &&
                      self->accept_typing_transition(before, after)) {
                    self->settled_typing_meta = after;
                    self->reobserve_range();
                  } else if (self->transient_flat_range_meta(after)) {
                    self->reobserve_range();
                  } else {
                    self->finish(AccessibleStatus::Stale);
                  }
                  return;
                }
                if (self->pinned_flat_nonempty_range() && self->pinned_meta &&
                    !(after == *self->pinned_meta)) {
                  self->finish(AccessibleStatus::Stale);
                  return;
                }
                if (wait_for_terminal_echo) {
                  // A prior digest only permits waiting for the exact caret.
                  self->terminal_echo_waiting = true;
                  return;
                }
                if (self->word_block.empty()) {
                  self->matches(true);
                  return;
                }
                self->call(
                    self->state->bus, self->observation.provider,
                    self->observation.object.c_str(), kAccessible,
                    "GetChildren", nullptr, "(a(so))", [self](GVariant *value) {
                      auto *children = g_variant_get_child_value(value, 0);
                      const bool same =
                          g_variant_equal(children, self->native_children);
                      g_variant_unref(children);
                      if (same)
                        self->matches(true);
                      else
                        self->finish(AccessibleStatus::Stale);
                    });
              },
                self->word_block);
          };
          // ObserveSelection with only a token is the flat-field proof.
          // Keep position and exact-range reads available for selection cleanup.
          if (self->request.scope == AccessibleScope::Selection &&
              !self->request.include_selection_position &&
              !self->request.expected_token.empty() &&
              !self->request.expected_range) {
            if (!self->word_block.empty() || bytes <= 0 || !g_utf8_validate(text, -1, nullptr)) {
              self->finish(AccessibleStatus::Stale);
              return;
            }
            self->call(
                self->state->bus, self->observation.provider,
                self->observation.object.c_str(), kAccessible,
                "GetAttributes", nullptr, "(a{ss})",
                [self, verify_metadata](GVariant *value) {
                  auto *attributes = g_variant_get_child_value(value, 0);
                  const gchar *tag = nullptr;
                  const gchar *toolkit = nullptr;
                  const bool plain =
                      g_variant_lookup(attributes, "tag", "&s", &tag)
                          ? (std::string_view{tag} == "input" ||
                             std::string_view{tag} == "textarea")
                          : g_variant_lookup(attributes, "toolkit", "&s",
                                             &toolkit) &&
                                (std::string_view{toolkit} == "gtk" ||
                                 std::string_view{toolkit} == "Qt");
                  g_variant_unref(attributes);
                  if (plain)
                    verify_metadata();
                  else
                    self->finish(AccessibleStatus::Stale);
                });
            return;
          }
          verify_metadata();
        });
  }

  void read_native_selection(Meta before) {
    auto self = shared_from_this();
    call(state->bus, observation.provider, observation.object.c_str(),
         kDocument, "GetTextSelections", nullptr, "(a((so)i(so)ib))",
         [self, before](GVariant *value) {
           auto *endpoints = g_variant_get_child_value(value, 0);
           if (self->native_endpoints) {
             const bool same =
                 g_variant_equal(endpoints, self->native_endpoints);
             g_variant_unref(endpoints);
             if (!same) {
               self->finish(AccessibleStatus::Stale);
               return;
             }
           } else {
             if (g_variant_n_children(endpoints) != 1) {
               g_variant_unref(endpoints);
               self->finish(AccessibleStatus::Unavailable);
               return;
             }
             self->native_endpoints = endpoints;
           }
           const gchar *first_provider = nullptr, *last_provider = nullptr;
           const gchar *first = nullptr, *last = nullptr;
           gboolean active = FALSE;
           g_variant_get_child(self->native_endpoints, 0, "((&s&o)i(&s&o)ib)",
                               &first_provider, &first, &self->native_begin,
                               &last_provider, &last, &self->native_end,
                               &active);
           if (self->observation.provider != first_provider ||
               self->observation.provider != last_provider ||
               self->native_begin < 0 || self->native_end < 0) {
             self->finish(AccessibleStatus::Unavailable);
             return;
           }
           const std::string first_path(first), last_path(last);
           self->call(
               self->state->bus, self->observation.provider,
               self->observation.object.c_str(), kAccessible, "GetChildren",
               nullptr, "(a(so))",
               [self, before, first_path, last_path](GVariant *children) {
                 auto *next_children = g_variant_get_child_value(children, 0);
                 if (self->native_children) {
                   const bool same =
                       g_variant_equal(next_children, self->native_children);
                   g_variant_unref(next_children);
                   if (!same) {
                     self->finish(AccessibleStatus::Stale);
                     return;
                   }
                 } else {
                   self->native_children = next_children;
                 }
                 const auto count = g_variant_n_children(self->native_children);
                 if (count == 0 || count > 128) {
                   self->finish(AccessibleStatus::Unavailable);
                   return;
                 }
                 self->native_parts.clear();
                 self->native_bytes = 0;
                 self->state->range_objects.clear();
                 bool collecting = false, ended = false;
                 for (gsize i = 0; i < count; ++i) {
                   const gchar *provider = nullptr, *object = nullptr;
                   g_variant_get_child(self->native_children, i, "(&s&o)",
                                       &provider, &object);
                   if (ended)
                     continue;
                   if (self->observation.provider != provider) {
                     if (collecting) {
                       self->finish(AccessibleStatus::Unavailable);
                       return;
                     }
                     continue;
                   }
                   if (first_path == object) {
                     if (collecting) {
                       self->finish(AccessibleStatus::Unknown);
                       return;
                     }
                     collecting = true;
                   }
                   if (collecting) {
                     self->native_parts.push_back(NativePart{object, {}});
                     self->state->range_objects.emplace_back(object);
                   }
                   if (collecting && last_path == object)
                     ended = true;
                 }
                 if (!ended || self->native_parts.empty()) {
                   self->finish(AccessibleStatus::Unavailable);
                   return;
                 }
                 self->read_native_part(before, 0);
               });
         });
  }

  void read_native_part(Meta before, std::size_t index) {
    if (index == native_parts.size()) {
      finish_native_selection(before);
      return;
    }
    auto self = shared_from_this();
    const auto path = native_parts[index].object;
    call(state->bus, observation.provider, path.c_str(), kAccessible, "GetRole",
         nullptr, "(u)", [self, before, index, path](GVariant *value) {
           guint role = 0;
           g_variant_get(value, "(u)", &role);
           // A flat entry can have one static text child for its newline.
           // STATIC (116) shares the entry's offsets and owns no paragraph.
           if (role == 116 && !self->word_block.empty()) {
             if (self->pinned_meta) {
               self->finish(AccessibleStatus::Stale);
               return;
             }
             self->word_block.clear();
             self->state->range_objects.clear();
             self->read_range(before);
             return;
           }
           // AT-SPI paragraph=73 and section=85 are Chromium block text owners.
           if (role != 73 && role != 85) {
             self->finish(AccessibleStatus::Unavailable);
             return;
           }
           self->call(
               self->state->bus, self->observation.provider, path.c_str(),
               kProperties, "Get", g_variant_new("(ss)", kAccessible, "Parent"),
               "(v)", [self, before, index, path](GVariant *parent) {
                 GVariant *boxed = g_variant_get_child_value(parent, 0);
                 GVariant *reference = g_variant_get_variant(boxed);
                 const gchar *provider = nullptr, *object = nullptr;
                 const bool typed =
                     g_variant_is_of_type(reference, G_VARIANT_TYPE("(so)"));
                 if (typed)
                   g_variant_get(reference, "(&s&o)", &provider, &object);
                 const bool owned = typed &&
                                    self->observation.provider == provider &&
                                    self->observation.object == object;
                 g_variant_unref(reference);
                 g_variant_unref(boxed);
                 if (!owned) {
                   self->finish(AccessibleStatus::Stale);
                   return;
                 }
                 self->metadata(
                     [self, before, index, path](Meta meta) {
                       if (!self->word_block.empty()) {
                         if (meta.caret < 0 ||
                             meta.selections != before.selections)
                           self->finish(AccessibleStatus::Stale);
                         else
                           self->read_range(meta);
                         return;
                       }
                       if (index < self->pinned_native_part_meta.size()) {
                         if (!(meta == self->pinned_native_part_meta[index])) {
                           self->finish(AccessibleStatus::Stale);
                           return;
                         }
                       } else if (index ==
                                  self->pinned_native_part_meta.size()) {
                         self->pinned_native_part_meta.push_back(meta);
                       }
                       auto &part = self->native_parts[index];
                       part.begin = index == 0 ? self->native_begin : 0;
                       part.end = index + 1 == self->native_parts.size()
                                      ? self->native_end
                                      : meta.count;
                       part.count = meta.count;
                       if (part.count < 0 || part.begin < 0 ||
                           part.end < part.begin || part.end > part.count ||
                           part.end - part.begin > kAccessibleRangeCharacters ||
                           meta.start != part.begin || meta.end != part.end) {
                         self->finish(AccessibleStatus::Stale);
                         return;
                       }
                       self->call(
                           self->state->bus, self->observation.provider,
                           path.c_str(), kText, "GetText",
                           g_variant_new("(ii)", part.begin, part.end), "(s)",
                           [self, before, index, path, meta](GVariant *text) {
                             const gchar *bytes = nullptr;
                             g_variant_get(text, "(&s)", &bytes);
                             auto &part = self->native_parts[index];
                             part.text = bytes;
                             self->native_bytes +=
                                 part.text.size() + (index == 0 ? 0 : 1);
                             if (part.text.size() > kAccessibleRangeBytes ||
                                 self->native_bytes > kAccessibleRangeBytes ||
                                 g_utf8_strlen(bytes, -1) !=
                                     part.end - part.begin ||
                                 part.text.find("\xef\xbf\xbc") !=
                                     std::string::npos) {
                               self->finish(AccessibleStatus::Unavailable);
                               return;
                             }
                             self->metadata(
                                 [self, before, index, meta](Meta after) {
                                   if (!(meta == after)) {
                                     self->finish(AccessibleStatus::Stale);
                                     return;
                                   }
                                   self->read_native_part(before, index + 1);
                                 },
                                 path);
                           });
                     },
                     path);
               });
         });
  }

  void finish_native_selection(Meta before) {
    auto self = shared_from_this();
    call(state->bus, observation.provider, observation.object.c_str(),
         kDocument, "GetTextSelections", nullptr, "(a((so)i(so)ib))",
         [self, before](GVariant *value) {
           auto *endpoints = g_variant_get_child_value(value, 0);
           const bool same = g_variant_equal(endpoints, self->native_endpoints);
           g_variant_unref(endpoints);
           if (!same) {
             self->finish(AccessibleStatus::Stale);
             return;
           }
           self->call(
               self->state->bus, self->observation.provider,
               self->observation.object.c_str(), kAccessible, "GetChildren",
               nullptr, "(a(so))", [self, before](GVariant *value) {
                 auto *children = g_variant_get_child_value(value, 0);
                 const bool same =
                     g_variant_equal(children, self->native_children);
                 g_variant_unref(children);
                 if (!same) {
                   self->finish(AccessibleStatus::Stale);
                   return;
                 }
                 std::string text;
                 GVariantBuilder parts;
                 g_variant_builder_init(&parts, G_VARIANT_TYPE("a(soiiis)"));
                 bool first = true;
                 for (const auto &part : self->native_parts) {
                   if (part.count < 0 || part.begin < 0 ||
                       part.end < part.begin || part.end > part.count) {
                     g_variant_builder_clear(&parts);
                     self->finish(AccessibleStatus::Stale);
                     return;
                   }
                   if (!first)
                     text += '\n';
                   first = false;
                   text += part.text;
                   const auto hash = digest(part.text.data(), part.text.size());
                   g_variant_builder_add(
                       &parts, "(soiiis)", self->observation.provider.c_str(),
                       part.object.c_str(), part.begin, part.end, part.count,
                       hash.c_str());
                 }
                 const auto characters = g_utf8_strlen(
                     text.data(), static_cast<gssize>(text.size()));
                 if (text.size() > kAccessibleRangeBytes ||
                     characters > kAccessibleRangeCharacters) {
                   g_variant_builder_clear(&parts);
                   self->finish(AccessibleStatus::Unavailable);
                   return;
                 }
                 auto *proof = g_variant_ref_sink(g_variant_new(
                     "(so@a((so)i(so)ib)@a(soiiis))",
                     self->observation.provider.c_str(),
                     self->observation.object.c_str(), self->native_endpoints,
                     g_variant_builder_end(&parts)));
                 self->observation.range = {0, static_cast<gint>(characters),
                                            digest(text.data(), text.size()),
                                            digest(g_variant_get_data(proof),
                                                   g_variant_get_size(proof))};
                 g_variant_unref(proof);
                 self->observation.selection_object = "/";
                 self->observation.selection_start_offset = -1;
                 if (self->native_parts.size() == 1) {
                   const auto &part = self->native_parts.front();
                   if (part.begin >= 0 && part.end > part.begin &&
                       !part.object.empty() && part.object != "/") {
                     self->observation.selection_object = part.object;
                     self->observation.selection_start_offset = part.begin;
                   }
                 }
                 self->metadata([self, before](Meta after) {
                   if (!(before == after)) {
                     self->finish(AccessibleStatus::Stale);
                     return;
                   }
                   self->matches(true);
                 });
               });
         });
  }
  void read_terminal_metadata() {
    terminal_metadata_pending = true;
    terminal_echo_waiting = false;
    terminal_echo_signaled = false;
    range = state->range_generation;
    auto self = shared_from_this();
    metadata([self](Meta value) { self->read_range(value); });
  }
  void terminal_range_event(bool selection_changed) {
    if (!terminal_metadata_pending)
      return;
    if (selection_changed)
      finish(AccessibleStatus::Stale);
    else if (terminal_echo_waiting)
      read_terminal_metadata();
    else
      terminal_echo_signaled = true;
  }
  void reobserve_range() {
    // A rich editor may deliver the typed character's caret signal while
    // reading the paragraph. Keep the original parent, child and roster.
    const bool same_block =
        (request.scope == AccessibleScope::Range ||
         request.scope == AccessibleScope::TypingPosition) &&
        !request.expected_range && !word_block.empty() &&
        block_parent.selections == 0 && range_attempts <= 3;
    const bool flat_retry =
        word_block.empty() &&
        (pinned_flat_nonempty_range() || range_attempts <= 3) &&
        (request.scope != AccessibleScope::TypingPosition ||
         !request.expected_range);
    if ((flat_retry || same_block) &&
        !word_proof() &&
        request.scope != AccessibleScope::Terminal &&
        request.scope != AccessibleScope::InsertedBody &&
        epoch == state->epoch && focus == state->focus_generation &&
        state->ready) {
      // Let queued caret/selection signals settle within the original deadline
      // and this Job's authority; never retry an editor mutation.
      range = state->range_generation;
      auto self = shared_from_this();
      metadata([self](Meta value) {
        if (self->word_block.empty())
          self->read_range(value);
        else if (value == self->block_parent)
          self->read_native_part(value, 0);
        else
          self->finish(AccessibleStatus::Stale);
      });
      return;
    }
    finish(AccessibleStatus::Stale);
  }
  std::string editor_token() const {
    if (terminal_search)
      return terminal_editor_token(state->helper.c_str(), epoch,
                                   state->registry.c_str(),
                                   observation.provider.c_str(),
                                   observation.object.c_str(), focus,
                                   request.provider_pid);
    GVariant *identity = g_variant_ref_sink(
        g_variant_new("(stssotu)", state->helper.c_str(), epoch,
                      state->registry.c_str(), observation.provider.c_str(),
                      observation.object.c_str(), focus, request.provider_pid));
    auto token =
        digest(g_variant_get_data(identity), g_variant_get_size(identity));
    g_variant_unref(identity);
    return token;
  }
  void complete() {
    // An unpinned lookup can discover a sibling that acquired focus while
    // the request was queued. Its current token alone cannot prove origin.
    if (request.scope == AccessibleScope::Child && !request.preparation &&
        request.expected_token.empty() &&
        state->focus_known_since_us + kEditorOriginWindow.count() >=
            request.deadline_us) {
      finish(AccessibleStatus::Stale);
      return;
    }
    if (request.scope != AccessibleScope::Child &&
        range != state->range_generation) {
      if (terminal_proof_torn())
        read_terminal_metadata();
      else
        reobserve_range();
      return;
    }
    if (epoch != state->epoch || focus != state->focus_generation ||
        (request.scope != AccessibleScope::Child &&
         range != state->range_generation) ||
        !state->ready) {
      finish(AccessibleStatus::Stale);
      return;
    }
    if (pinned_flat_nonempty_range() && pinned_meta &&
        (observation.caret != pinned_meta->caret ||
         observation.selection_start != pinned_meta->start ||
         observation.selection_end != pinned_meta->end ||
         observation.range.start != pinned_meta->start ||
         observation.range.end != pinned_meta->end)) {
      finish(AccessibleStatus::Stale);
      return;
    }
    observation.bus_epoch = epoch;
    observation.focus_generation = focus;
    observation.registry_owner = state->registry;
    observation.provider_pid = request.provider_pid;
    observation.observed_us = now();
    observation.token = editor_token();
    if (!word_block.empty())
      observation.object = word_block;
    const auto &expected = request.expected_range;
    if ((!request.expected_token.empty() &&
         request.expected_token != observation.token) ||
        (expected && (expected->start != observation.range.start ||
                      (terminal_digest_count() > 1
                           ? (observation.range.end < expected->end ||
                              terminal_expected_digest(observation.range.end) != observation.range.sha256)
                           : (expected->end != observation.range.end ||
                              expected->sha256 != observation.range.sha256)) ||
                      expected->identity != observation.range.identity))) {
      finish(AccessibleStatus::Stale);
      return;
    }
    GVariant *reply = g_variant_ref_sink(observation.wire(
        state->helper, request.scope, request.include_selection_position,
        request.include_typing_span));
    const bool bounded = g_variant_get_size(reply) <= 1024;
    g_variant_unref(reply);
    finish(bounded ? AccessibleStatus::Observed
                   : AccessibleStatus::Unavailable);
  }
};

void AccessibleContext::State::reset() {
  drop_bus();
  invalidate_editor();
}
void AccessibleContext::State::focus_changed() {
  ++focus_generation;
  focus_known_since_us = now();
  if (auto job = active.lock(); job && job->terminal_metadata_pending)
    job->finish(AccessibleStatus::Stale);
}
void AccessibleContext::State::invalidate_editor() {
  clear_prepared();
  focus_changed();
  ++range_generation;
  watched_provider.clear();
  watched_object.clear();
  range_objects.clear();
  if (auto job = active.lock())
    job->finish(AccessibleStatus::Stale);
}
void AccessibleContext::State::drop_bus() {
  ready = false;
  clear_prepared();
  provider_pids.clear();
  if (!bus)
    return;
  for (guint subscription :
       {object_subscription, window_subscription, focus_subscription,
        cache_subscription, owner_subscription})
    if (subscription)
      g_dbus_connection_signal_unsubscribe(bus, subscription);
  object_subscription = window_subscription = focus_subscription = 0;
  cache_subscription = owner_subscription = 0;
  g_signal_handlers_disconnect_by_data(bus, this);
  g_dbus_connection_close(bus, nullptr, nullptr, nullptr);
  g_object_unref(bus);
  bus = nullptr;
  registry.clear();
  watched_provider.clear();
  watched_object.clear();
  range_objects.clear();
}
AccessibleContext::State::~State() {
  reset();
  if (session_subscription)
    g_dbus_connection_signal_unsubscribe(session, session_subscription);
  g_object_unref(session);
}
void AccessibleContext::State::event(GDBusConnection *connection,
                                     const gchar *sender, const gchar *path,
                                     const gchar *interface,
                                     const gchar *member, GVariant *parameters,
                                     gpointer data) {
  auto *state = static_cast<State *>(data);
  if (g_str_equal(member, "NameOwnerChanged")) {
    const gchar *name = nullptr, *old_owner = nullptr, *new_owner = nullptr;
    g_variant_get(parameters, "(&s&s&s)", &name, &old_owner, &new_owner);
    if (old_owner[0] &&
        (connection == state->session
             ? g_str_equal(name, "org.a11y.Bus")
             : (name == state->registry || g_str_equal(name, kRegistry))))
      state->reset();
    else if (old_owner[0] && connection == state->bus) {
      state->provider_pids.erase(old_owner);
      if (name != old_owner)
        state->provider_pids.erase(name);
      if (name == state->watched_provider)
        state->invalidate_editor();
    }
    return;
  }
  if (g_str_equal(member, "StateChanged")) {
    if (g_variant_n_children(parameters) < 1) {
      state->focus_changed();
      return;
    }
    GVariant *detail = g_variant_get_child_value(parameters, 0);
    if (g_variant_is_of_type(detail, G_VARIANT_TYPE_STRING)) {
      const gchar *name = g_variant_get_string(detail, nullptr);
      bool repeated_focus = false;
      if (g_str_equal(name, "focused") && state->watched_provider == sender &&
          state->watched_object == path &&
          g_variant_n_children(parameters) > 1) {
        GVariant *value = g_variant_get_child_value(parameters, 1);
        repeated_focus = g_variant_is_of_type(value, G_VARIANT_TYPE_INT32) &&
                         g_variant_get_int32(value) != 0;
        g_variant_unref(value);
      }
      if ((g_str_equal(name, "focused") && !repeated_focus) ||
          (g_str_equal(name, "defunct") && state->watched_provider == sender &&
           (state->watched_object == path ||
            std::find(state->range_objects.begin(), state->range_objects.end(),
                      path) != state->range_objects.end())))
        state->focus_changed();
    } else
      state->focus_changed();
    g_variant_unref(detail);
  } else if ((g_str_equal(interface, "org.a11y.atspi.Event.Window") &&
              (g_str_equal(member, "Activate") ||
               g_str_equal(member, "Deactivate"))) ||
             (g_str_equal(interface, "org.a11y.atspi.Event.Focus") &&
              (state->watched_provider != sender ||
               state->watched_object != path)))
    state->focus_changed();
  else if (g_str_equal(member, "RemoveAccessible") ||
           g_str_equal(member, "ChildrenChanged") ||
           g_str_equal(member, "ActiveDescendantChanged")) {
    const gsize index = g_str_equal(member, "RemoveAccessible") ? 0 : 3;
    if (g_variant_n_children(parameters) <= index)
      return;
    GVariant *value = g_variant_get_child_value(parameters, index);
    GVariant *reference = g_variant_is_of_type(value, G_VARIANT_TYPE_VARIANT)
                              ? g_variant_get_variant(value)
                              : g_variant_ref(value);
    if (g_variant_is_of_type(reference, G_VARIANT_TYPE("(so)"))) {
      const gchar *provider = nullptr, *object = nullptr;
      g_variant_get(reference, "(&s&o)", &provider, &object);
      if (state->watched_provider == provider &&
          (state->watched_object == object ||
           std::find(state->range_objects.begin(), state->range_objects.end(),
                     object) != state->range_objects.end()))
        state->focus_changed();
    }
    g_variant_unref(reference);
    g_variant_unref(value);
  } else if (state->watched_provider == sender &&
             (state->watched_object == path ||
              std::find(state->range_objects.begin(),
                        state->range_objects.end(),
                        path) != state->range_objects.end()) &&
             (g_str_equal(member, "TextChanged") ||
              g_str_equal(member, "TextSelectionChanged") ||
              g_str_equal(member, "TextCaretMoved"))) {
    ++state->range_generation;
    if (state->watched_object == path) {
      if (auto job = state->active.lock())
        job->terminal_range_event(g_str_equal(member, "TextSelectionChanged"));
    }
  }
}
void AccessibleContext::State::watch() {
  auto subscribe = [this](const char *interface, const char *member) {
    return g_dbus_connection_signal_subscribe(
        bus, nullptr, interface, member, nullptr, nullptr,
        G_DBUS_SIGNAL_FLAGS_NONE, &State::event, this, nullptr);
  };
  object_subscription = subscribe("org.a11y.atspi.Event.Object", nullptr);
  window_subscription = subscribe("org.a11y.atspi.Event.Window", nullptr);
  focus_subscription = subscribe("org.a11y.atspi.Event.Focus", nullptr);
  cache_subscription = subscribe("org.a11y.atspi.Cache", "RemoveAccessible");
  owner_subscription = subscribe(kDBus, "NameOwnerChanged");
}
AccessibleContext::AccessibleContext(GDBusConnection *session,
                                     std::string helper, std::uint32_t uid)
    : state_(std::make_shared<State>(session, std::move(helper), uid)) {
  state_->session_subscription = g_dbus_connection_signal_subscribe(
      session, kDBus, kDBus, "NameOwnerChanged", kDBusPath, "org.a11y.Bus",
      G_DBUS_SIGNAL_FLAGS_NONE, &State::event, state_.get(), nullptr);
}
AccessibleContext::~AccessibleContext() { cancel(); }
void AccessibleContext::cancel() { state_->reset(); }
void AccessibleContext::cancel_observation() {
  state_->clear_prepared();
  if (auto job = state_->active.lock())
    job->finish(AccessibleStatus::Stale);
}
void AccessibleContext::observe(AccessibleRequest request,
                                Completion completion) {
  if (now() >= request.deadline_us) {
    completion(AccessibleObservation{AccessibleStatus::Expired});
    return;
  }
  if (!request.preparation)
    state_->clear_prepared();
  if (auto active = state_->active.lock()) {
    if (!active->request.preparation || request.preparation) {
      completion(AccessibleObservation{AccessibleStatus::Unavailable});
      return;
    }
    // Optional preparation must yield the slot to a real observation.
    active->finish(AccessibleStatus::Stale);
  }
  if (request.preparation && state_->ready && state_->bus &&
      !g_dbus_connection_is_closed(state_->bus) &&
      state_->prepared_until != 0 && now() < state_->prepared_until &&
      state_->prepared_pid == request.provider_pid &&
      state_->prepared_epoch == state_->epoch &&
      state_->prepared_focus_generation == state_->focus_generation) {
    completion(AccessibleObservation{AccessibleStatus::Unavailable});
    return;
  }
  auto job = std::make_shared<State::Job>(state_, std::move(request),
                                          std::move(completion));
  state_->active = job;
  job->timer = g_timeout_source_new(0);
  g_source_set_ready_time(job->timer,
                          static_cast<gint64>(job->request.deadline_us));
  auto *holder = new std::shared_ptr<State::Job>(job);
  g_source_set_callback(
      job->timer,
      [](gpointer data) {
        auto job = *static_cast<std::shared_ptr<State::Job> *>(data);
        job->finish(AccessibleStatus::Expired);
        return G_SOURCE_REMOVE;
      },
      holder,
      [](gpointer data) {
        delete static_cast<std::shared_ptr<State::Job> *>(data);
      });
  g_source_attach(job->timer, nullptr);
  job->initialize();
}
} // namespace punto
